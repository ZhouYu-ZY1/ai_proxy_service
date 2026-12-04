"""ASGI observer. It tees bytes without changing the caller's request or response."""
import asyncio
import codecs
from contextvars import ContextVar
from datetime import datetime
import json
import time
import uuid
import httpx

from desktop.payloads import display_messages
from desktop.events import RequestPublisher

current_record = ContextVar('desktop_request', default=None)
current_upstream = ContextVar('desktop_upstream', default=None)
MAX_BODY = 8 * 1024 * 1024
MAX_REPLY = 2 * 1024 * 1024
PROTOCOL_HEADERS = ('anthropic-version', 'anthropic-beta', 'openai-beta')


def mask_key(value):
    return value[:6] + '••••••' + value[-4:] if len(value) >= 12 else '••••••' if value else '—'


class ResponseReader:
    def __init__(self, record):
        self.record = record
        self.decoder = codecs.getincrementaldecoder('utf-8')(errors='replace')
        self.buffer = ''
        self.raw = ''
        self.output = ''
        self.sse = False
        self.ended = False

    def data(self, value):
        if not isinstance(value, dict):
            return
        usage = value.get('usage') or (value.get('response') or {}).get('usage') or (value.get('message') or {}).get('usage') or {}
        output = usage.get('output_tokens', usage.get('completion_tokens'))
        if isinstance(output, (int, float)):
            self.record['tokens'] = max(0, int(output))
        parts = []
        for choice in value.get('choices') or []:
            message = choice.get('delta', choice.get('message', {}))
            if isinstance(message.get('content'), str):
                parts.append(message['content'])
            for call in message.get('tool_calls') or []:
                function = call.get('function') or {}
                parts.append(str(function.get('name', '')) + str(function.get('arguments', '')))
        delta = value.get('delta')
        if isinstance(delta, dict):
            parts.append(str(delta.get('text', delta.get('thinking', delta.get('partial_json', '')))))
        elif isinstance(delta, str) and str(value.get('type', '')).endswith('.delta'):
            parts.append(delta)
        for block in value.get('content') or []:
            if isinstance(block, dict):
                parts.append(str(block.get('text', '')))
                if block.get('type') == 'tool_use':
                    parts.append(json.dumps(block, ensure_ascii=False))
        if not self.sse and isinstance(value.get('output'), list):
            parts.append(json.dumps(value['output'], ensure_ascii=False, indent=2))
        if value.get('type') in ('error', 'response.failed') or value.get('error'):
            self.record['error'] = json.dumps(value.get('error', value), ensure_ascii=False)[:2000]
        if value.get('type') in ('message_stop', 'response.completed', 'response.failed'):
            self.ended = True
        if parts:
            self.output = (self.output + ''.join(parts))[:MAX_REPLY]
            self.record['response'] = self.output

    def feed(self, chunk, final=False):
        decoded = self.decoder.decode(chunk, final=final)
        if self.sse:
            self.buffer += decoded
            lines = self.buffer.split('\n')
            self.buffer = lines.pop()
            if final and self.buffer:
                lines.append(self.buffer)
                self.buffer = ''
            for line in lines:
                if not line.startswith('data:'):
                    continue
                content = line[5:].strip()
                if content == '[DONE]':
                    self.ended = True
                    continue
                try:
                    self.data(json.loads(content))
                except ValueError:
                    pass
        else:
            self.raw = (self.raw + decoded)[:MAX_REPLY]
            if final:
                try:
                    self.data(json.loads(self.raw))
                except ValueError:
                    self.record['response'] = self.raw


class RequestMonitor:
    def __init__(self, app, emit, replay_sources=None):
        self.app, self.emit = app, emit
        self.replay_sources = replay_sources if replay_sources is not None else {}

    async def __call__(self, scope, receive, send):
        path = scope.get('path', '')
        if scope['type'] != 'http' or scope.get('method') != 'POST' or not path.startswith('/v1/') or path.endswith('/count_tokens'):
            return await self.app(scope, receive, send)
        started = time.perf_counter()
        headers = dict(scope.get('headers', []))
        replay_token = headers.get(b'x-desktop-replay', b'').decode('ascii', 'ignore')
        lineage = self.replay_sources.pop(replay_token, {})
        record = {'id': uuid.uuid4().hex, 'path': path, 'model': '—', 'actualModel': '—', 'baseUrl': '等待上游连接',
                  'provider': '—', 'keyName': '', 'keyMasked': '—', 'routeName': '等待连接', 'tokens': 0, 'elapsed': 0, 'retries': 0,
                  'status': 'running', 'time': datetime.now().strftime('%H:%M:%S'), 'startedAt': time.time() * 1000, 'messages': [], 'response': '',
                  'attempts': [], 'error': '', 'replayable': False, **lineage}
        record['protocolHeaders'] = {name: headers[name.encode()].decode('latin-1') for name in PROTOCOL_HEADERS if name.encode() in headers}
        scope.setdefault('state', {})['audit_request_id'] = record['id']
        record['_scope'] = scope
        record['_emit'] = lambda: publish()
        record['_started'] = started
        reader = ResponseReader(record)
        body = bytearray()
        status = 500
        disconnected = False
        last_emit = 0
        publisher = RequestPublisher()

        def publish(force=False):
            nonlocal last_emit
            now = time.perf_counter()
            record['elapsed'] = round(now - started, 3)
            audit = scope['state']
            record['tokens'] = int(audit.get('audit_output_tokens') or audit.get('audit_token_count') or record['tokens'])
            record['accessKeyId'] = audit.get('audit_access_key_id', 'unauthenticated')
            record['replayable'] = bool(record.get('rawBody') and record['accessKeyId'] != 'unauthenticated' and path in ('/v1/messages', '/v1/responses', '/v1/chat/completions'))
            if force or now - last_emit >= .05:
                last_emit = now
                event = publisher.update(record)
                if event:
                    self.emit(event)

        async def observed_receive():
            nonlocal disconnected
            message = await receive()
            if message['type'] == 'http.disconnect':
                disconnected = True
            if message['type'] == 'http.request':
                if len(body) <= MAX_BODY:
                    body.extend(message.get('body', b'')[:MAX_BODY + 1 - len(body)])
                if not message.get('more_body'):
                    if len(body) <= MAX_BODY:
                        try:
                            payload = json.loads(body)
                            if isinstance(payload, dict):
                                record['rawBody'] = payload
                                record['model'] = str(payload.get('model', '—'))
                                record['messages'] = display_messages(payload)
                        except (ValueError, UnicodeError):
                            record['captureNote'] = '此请求不是 JSON 消息请求，仅展示运行信息。'
                    else:
                        record['captureNote'] = '上下文超过 8 MB，仅展示运行信息，无法编辑重发。'
                    publish(True)
            return message

        async def observed_send(message):
            nonlocal status
            if message['type'] == 'http.response.start':
                status = message['status']
                reader.sse = b'text/event-stream' in dict(message.get('headers', [])).get(b'content-type', b'')
            elif message['type'] == 'http.response.body':
                reader.feed(message.get('body', b''), final=not message.get('more_body'))
                publish()
            await send(message)

        token = current_record.set(record)
        publish(True)
        try:
            await self.app(scope, observed_receive, observed_send)
            if disconnected:
                record['status'], record['error'] = 'interrupted', '调用方已断开连接。'
            elif status >= 400 or record['error'] and reader.sse:
                record['status'] = 'failed'
                record['error'] = record['error'] or f'HTTP {status} · {reader.raw[:1500]}'
            elif reader.sse and not reader.ended:
                record['status'], record['error'] = 'interrupted', '上游连接结束，未收到完整结束标记。'
            else:
                record['status'] = 'completed'
        except asyncio.CancelledError:
            record['status'], record['error'] = 'interrupted', '请求已取消或服务正在停止。'
            raise
        except Exception as exc:
            record['status'], record['error'] = 'failed', str(exc)[:1500]
            raise
        finally:
            for attempt in record['attempts']:
                if attempt['status'] == 'running':
                    chosen = record.get('_selected')
                    attempt['status'] = 'interrupted' if chosen and chosen != attempt['id'] else record['status']
                    attempt['reason'] = '并发线路未被采用。' if chosen and chosen != attempt['id'] else record['error'] or '请求完成。'
                    attempt['elapsed'] = round(time.perf_counter() - attempt.pop('_started', started), 3)
            publish(True)
            current_record.reset(token)


def upstream_hooks(provider_loader):
    """HTTPX hooks also observe dynamically created HTTP/SOCKS route clients."""
    async def request_hook(request):
        record = current_record.get()
        if record is None or request.method != 'POST':
            return
        task_id = id(asyncio.current_task())
        for previous in record['attempts']:
            if previous.get('_task') == task_id and previous['status'] == 'running':
                previous['status'], previous['reason'] = 'failed', '本次上游结果未被采用，继续重试。'
                previous['elapsed'] = round(time.perf_counter() - previous['_started'], 3)
        try:
            payload = json.loads(request.content)
        except (ValueError, httpx.RequestNotRead):
            payload = {}
        key = request.headers.get('x-api-key') or request.headers.get('authorization', '').removeprefix('Bearer ')
        url = str(request.url)
        provider, base_url, key_name = '上游服务', url, ''
        context = current_upstream.get() or {}
        candidates = []
        for item in provider_loader().get('providers', []):
            matches_url = bool(item.get('base_url')) and url.startswith(item['base_url'].rstrip('/') + '/')
            matches_key = bool(key) and any((entry.get('key') if isinstance(entry, dict) else entry) == key for entry in item.get('keys', []))
            if matches_key or matches_url:
                candidates.append((int(matches_key) * 2 + int(matches_url), len(item.get('base_url', '')), item))
        if candidates:
            exact = [entry for entry in candidates if context.get('provider_id') and entry[2].get('id') == context['provider_id']]
            if exact:
                candidates = exact
            item = max(candidates, key=lambda entry: entry[:2])[2]
            provider, base_url = item.get('name', '上游服务'), item.get('base_url', url)
            for entry in item.get('keys', []):
                if isinstance(entry, dict) and entry.get('key') == key:
                    key_name = entry.get('name') or entry.get('remark') or ''
                    break
        base_url = context.get('base_url') or base_url
        route = record.get('_scope', {}).get('state', {}).get('proxy_route')
        route_name = route.name if route is not None else '直连'
        record.update(provider=provider, baseUrl=base_url, actualModel=str(payload.get('model', record['model'])), keyName=key_name, keyMasked=mask_key(key), routeName=route_name)
        attempt_id = uuid.uuid4().hex
        request.extensions['desktop_attempt_id'] = attempt_id
        record['attempts'].append({'id': attempt_id, 'time': datetime.now().strftime('%H:%M:%S'), 'startedAt': time.time() * 1000,
                                   **{field: record[field] for field in ('provider', 'baseUrl', 'actualModel', 'keyName', 'keyMasked', 'routeName')},
                                   'providerId': context.get('provider_id', ''), 'slot': context.get('slot'),
                                   'status': 'running', 'elapsed': 0, 'reason': '正在连接上游。', '_started': time.perf_counter(), '_task': task_id})
        record['retries'] = max(0, len(record['attempts']) - 1)
        record['_emit']()

    async def response_hook(response):
        record = current_record.get()
        if record is None:
            return
        attempt_id = response.request.extensions.get('desktop_attempt_id')
        for attempt in record['attempts']:
            if attempt['id'] == attempt_id:
                attempt['elapsed'] = round(time.perf_counter() - attempt['_started'], 3)
                attempt['reason'] = f'HTTP {response.status_code}'
                if response.status_code >= 400:
                    attempt['status'] = 'failed'
                record['_emit']()
                break
    return {'request': [request_hook], 'response': [response_hook]}
