"""Replace only the upstream execution while retaining the original HTTP response."""
import asyncio
import json
import time
from urllib.parse import parse_qsl, urlencode

from starlette.requests import Request

from core.forward.gemini import is_gemini_path
from desktop.payloads import display_messages, replay_body


def without_query_key(query):
    """Keep non-secret query parameters, including native SSE's alt=sse."""
    return urlencode([(name, value) for name, value in parse_qsl(query, keep_blank_values=True)
                      if name.lower() != 'key'])


class LiveRequest:
    def __init__(self, record, max_body):
        self.record = record
        self.max_body = max_body
        self.task = None
        self.pending = None
        self.lock = asyncio.Lock()
        self.connected = True
        self.finished = False
        self.output_started = False
        self.interrupted = False
        self.response_finished = False
        self.root_task = None
        self.closed = asyncio.Event()

    def unavailable_reason(self):
        if self.interrupted:
            return '请求已被手动中断，无法编辑重发。'
        if not self.connected:
            return '调用方已断开连接，无法编辑重发。'
        if self.output_started:
            return '已开始向调用方输出正文，无法编辑重发。'
        if self.finished or self.record['status'] != 'running' or self.task is not None and self.task.done():
            return '原请求已结束，无法编辑重发。'
        if self.pending is not None:
            return '正在停止旧尝试并重发，请稍候。'
        path = self.record['path']
        native = path.startswith(('/v1beta/models/', '/v1/models/')) and is_gemini_path(path)
        if path not in ('/v1/messages', '/v1/responses', '/v1/chat/completions') and not native:
            return '此协议不支持编辑重发。'
        if self.task is None or not self.record.get('rawBody'):
            return '请求尚未就绪、内容过大或协议不支持。'
        if self.record['_scope']['state'].get('audit_access_key_id', 'unauthenticated') == 'unauthenticated':
            return '未认证请求无法编辑重发。'
        return ''

    def disconnect(self):
        self.connected = False
        if self.task is not None and not self.task.done():
            if not self.task.cancelling():
                self.task.cancel()
        elif self.root_task is not None and not self.root_task.done():
            self.root_task.cancel()

    async def interrupt(self):
        if not self.connected:
            raise ValueError('调用方已断开连接。')
        if self.interrupted or self.response_finished or self.closed.is_set() or self.root_task is None or self.root_task.done():
            raise ValueError('原请求已结束或已中断。')
        self.interrupted = True
        self.record['_emit'](True)
        self.root_task.cancel()
        await self.closed.wait()
        return {'id': self.record['id']}

    async def replace(self, messages):
        if self.lock.locked():
            raise ValueError('正在停止旧尝试并重发，请稍候。')
        async with self.lock:
            reason = self.unavailable_reason()
            if reason:
                raise ValueError(reason)
            # Validate everything before cancellation; malformed edits leave the old request running.
            body = replay_body(self.record['rawBody'], messages)
            raw = json.dumps(body, ensure_ascii=False).encode('utf-8')
            if len(raw) > self.max_body:
                raise ValueError('编辑后的上下文超过 8 MB，无法重发。')
            reason = self.unavailable_reason()
            if reason:
                raise ValueError(reason)
            accepted = asyncio.get_running_loop().create_future()
            self.pending = (body, raw, accepted)
            self.task.cancel()
            self.record['_emit'](True)
            return await asyncio.shield(accepted)

    def reset_execution(self, body, first_attempt):
        now = time.perf_counter()
        attempts = self.record['attempts'][first_attempt:]
        active = [attempt for attempt in attempts if attempt['status'] == 'running']
        for attempt in active:
            attempt.update(status='interrupted', reason='人工编辑重发终止。',
                           elapsed=round(now - attempt.pop('_started', now), 3))
        if attempts and not active:
            attempts[-1]['reason'] = attempts[-1].get('reason', '') + '；人工编辑重发终止，停止后续重试。'
        self.record.update(rawBody=body, messages=display_messages(body), response='', tokens=0, error='')
        self.record.pop('_selected', None)
        audit = self.record['_scope']['state']
        for name in ('audit_input_tokens', 'audit_output_tokens', 'audit_total_tokens', 'audit_first_token_latency_ms'):
            audit[name] = None
        audit['audit_token_count'] = 0

    async def run(self, operation, request):
        accepted = None
        original_receive = request.receive
        try:
            while True:
                first_attempt = len(self.record['attempts'])
                self.task = asyncio.create_task(operation(request))
                if accepted is not None:
                    accepted.set_result({'id': self.record['id']})
                    accepted = None
                try:
                    result = await asyncio.shield(self.task)
                except asyncio.CancelledError:
                    # Cancellation of the caller/service must never become an edit restart.
                    if self.pending is None or not self.connected or asyncio.current_task().cancelling():
                        raise
                    body, raw, accepted = self.pending
                    self.pending = None
                    self.reset_execution(body, first_attempt)
                    request = self.replacement_request(request.scope, original_receive, raw)
                    self.record['_emit'](True)
                    continue
                return result
        finally:
            self.finished = True
            if self.task is not None and not self.task.done():
                if not self.task.cancelling():
                    self.task.cancel()
                await asyncio.gather(self.task, return_exceptions=True)
            if self.pending is not None:
                accepted = self.pending[2]
                self.pending = None
            if accepted is not None and not accepted.done():
                accepted.set_exception(ValueError(self.unavailable_reason()))
            self.record['_emit'](True)

    @staticmethod
    def replacement_request(scope, original_receive, raw):
        delivered = False

        async def receive():
            nonlocal delivered
            if not delivered:
                delivered = True
                return {'type': 'http.request', 'body': raw, 'more_body': False}
            return await original_receive()

        headers = [(name, value) for name, value in scope['headers'] if name != b'content-length']
        headers.append((b'content-length', str(len(raw)).encode()))
        replacement_scope = {**scope, 'headers': headers}
        if is_gemini_path(scope.get('path', '')):
            query = scope.get('query_string', b'').decode('latin-1')
            # The route authenticates again on replay. Move query-only credentials to a
            # private transport header rather than retaining them in the replay URL.
            if not any(name in (b'x-goog-api-key', b'authorization', b'x-api-key') for name, _ in headers):
                key = next((value for name, value in parse_qsl(query) if name.lower() == 'key'), '')
                if key:
                    headers.append((b'x-goog-api-key', key.encode('utf-8')))
            replacement_scope['query_string'] = without_query_key(query).encode('ascii')
        return Request(replacement_scope, receive)
