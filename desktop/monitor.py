"""Desktop ASGI monitoring and controls for requests on their original connections."""
import asyncio
import codecs
from contextvars import ContextVar
from datetime import datetime
import json
import re
import time
import uuid
from urllib.parse import urlsplit, urlunsplit
import httpx

from core.forward.gemini import gemini_model_from_path, gemini_output_text, is_gemini_path, is_gemini_terminal
from desktop.payloads import display_messages
from desktop.events import RequestPublisher
from desktop.live_requests import LiveRequest, without_query_key

current_record = ContextVar('desktop_request', default=None)
current_upstream = ContextVar('desktop_upstream', default=None)
MAX_BODY = 8 * 1024 * 1024
MAX_REPLY = 2 * 1024 * 1024
PROTOCOL_HEADERS = ('anthropic-version', 'anthropic-beta', 'openai-beta')


def mask_key(value):
    return value[:6] + '••••••' + value[-4:] if len(value) >= 12 else '••••••' if value else '—'


def safe_url(value):
    parsed = urlsplit(str(value))
    return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, without_query_key(parsed.query), parsed.fragment))


def redact_credentials(message):
    """Sanitize native authentication in HTTPX messages, headers and tracebacks."""
    message = re.sub(r'''(?i)([?&]key=)[^&\s'"<>]+''', r'\1[REDACTED]', message)
    message = re.sub(r'''(?i)(["']x-goog-api-key["']\s*,\s*b?)(?:"[^"]*"|'[^']*')''',
                     r'\1"[REDACTED]"', message)
    return re.sub(r'''(?i)(x-goog-api-key["']?\s*[:=]\s*)(?:"[^"]*"|'[^']*'|[^\s,;}]+)''',
                  r'\1[REDACTED]', message)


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
        usage = value.get('usageMetadata') or value.get('usage') or (value.get('response') or {}).get('usage') or (value.get('message') or {}).get('usage') or {}
        output = usage.get('candidatesTokenCount', usage.get('output_tokens', usage.get('completion_tokens')))
        if isinstance(output, (int, float)):
            self.record['tokens'] = max(0, int(output))
        parts = [gemini_output_text(value)]
        if is_gemini_terminal(value):
            self.ended = True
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
    def __init__(self, app, emit):
        self.app, self.emit = app, emit
        self.active = {}

    async def replay(self, source_id, messages):
        control = self.active.get(source_id)
        if control is None:
            raise ValueError('原请求已结束或不存在，无法编辑重发。')
        return await control.replace(messages)

    async def interrupt(self, request_id):
        control = self.active.get(request_id)
        if control is None:
            raise ValueError('原请求已结束或不存在，无法中断。')
        return await control.interrupt()

    async def __call__(self, scope, receive, send):
        path = scope.get('path', '')
        native = path.startswith(('/v1beta/models/', '/v1/models/')) and is_gemini_path(path)
        if (scope['type'] != 'http' or scope.get('method') != 'POST'
                or not native and (not path.startswith('/v1/') or path.startswith('/v1/models/') or path.endswith('/count_tokens'))):
            return await self.app(scope, receive, send)
        started = time.perf_counter()
        headers = dict(scope.get('headers', []))
        record = {'id': uuid.uuid4().hex, 'path': path, 'model': gemini_model_from_path(path) or '—', 'actualModel': '—', 'baseUrl': '等待上游连接',
                  'provider': '—', 'keyName': '', 'keyMasked': '—', 'routeName': '等待连接', 'tokens': 0, 'elapsed': 0, 'retries': 0,
                  'status': 'running', 'time': datetime.now().strftime('%H:%M:%S'), 'startedAt': time.time() * 1000, 'messages': [], 'response': '',
                  'attempts': [], 'error': '', 'replayable': False}
        record['protocolHeaders'] = {name: headers[name.encode()].decode('latin-1') for name in PROTOCOL_HEADERS if name.encode() in headers}
        scope.setdefault('state', {})['audit_request_id'] = record['id']
        record['_scope'] = scope
        record['_emit'] = lambda force=False: publish(force)
        record['_started'] = started
        control = LiveRequest(record, MAX_BODY)
        scope['state']['desktop_edit'] = control
        self.active[record['id']] = control
        reader = ResponseReader(record)
        body = bytearray()
        status = 500
        disconnected = False
        response_finished = False
        response_started = False
        body_complete = False
        content_length = None
        body_sent = 0
        last_emit = 0
        publisher = RequestPublisher()

        def publish(force=False):
            nonlocal last_emit
            now = time.perf_counter()
            record['elapsed'] = round(now - started, 3)
            audit = scope['state']
            output_tokens = audit.get('audit_output_tokens')
            if output_tokens is None:
                output_tokens = audit.get('audit_token_count')
            if output_tokens is not None:
                record['tokens'] = int(output_tokens)
            record['accessKeyId'] = audit.get('audit_access_key_id', 'unauthenticated')
            record['replayReason'] = control.unavailable_reason() if control else '此协议不支持编辑重发。'
            record['replayable'] = not record['replayReason']
            if force or now - last_emit >= .05:
                last_emit = now
                event = publisher.update(record)
                if event:
                    self.emit(event)

        inbound = asyncio.Queue(maxsize=1)

        async def read_client():
            nonlocal disconnected
            while True:
                message = await receive()
                if message['type'] == 'http.disconnect':
                    if not response_finished and not body_complete:
                        disconnected = True
                        if control:
                            control.disconnect()
                        publish(True)
                    await inbound.put(message)
                    return
                await inbound.put(message)

        async def observed_receive():
            message = await inbound.get()
            if message['type'] == 'http.request':
                if len(body) <= MAX_BODY:
                    body.extend(message.get('body', b'')[:MAX_BODY + 1 - len(body)])
                if not message.get('more_body'):
                    if len(body) <= MAX_BODY:
                        try:
                            payload = json.loads(body)
                            if isinstance(payload, dict):
                                record['rawBody'] = payload
                                record['model'] = gemini_model_from_path(path) or str(payload.get('model', '—'))
                                record['messages'] = display_messages(payload)
                        except (ValueError, UnicodeError):
                            record['captureNote'] = '此请求不是 JSON 消息请求，仅展示运行信息。'
                    else:
                        record['captureNote'] = '上下文超过 8 MB，仅展示运行信息，无法编辑重发。'
                    publish(True)
            return message

        async def observed_send(message):
            nonlocal status, response_finished, response_started, body_complete, content_length, body_sent
            if message['type'] == 'http.response.start':
                response_started = True
                status = message['status']
                response_headers = dict(message.get('headers', []))
                reader.sse = b'text/event-stream' in response_headers.get(b'content-type', b'')
                try:
                    content_length = int(response_headers[b'content-length'])
                except (KeyError, ValueError):
                    content_length = None
            elif message['type'] == 'http.response.body':
                if control and not control.output_started and (message.get('body') or not message.get('more_body')):
                    control.output_started = True
                    publish(True)
                reader.feed(message.get('body', b''), final=not message.get('more_body'))
                body_sent += len(message.get('body', b''))
                body_complete = content_length is not None and body_sent >= content_length or reader.sse and reader.ended
                if body_complete:
                    control.response_finished = True
                publish()
                if not message.get('more_body'):
                    response_finished = True
                    if control:
                        control.response_finished = True
            await send(message)

        token = current_record.set(record)
        client_reader = asyncio.create_task(read_client())
        publish(True)
        try:
            app_task = asyncio.create_task(self.app(scope, observed_receive, observed_send))
            if control:
                control.root_task = app_task
            await app_task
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
            manual = control is not None and control.interrupted
            reason = '请求已被手动中断，所有上游尝试及后续重试已停止。' if manual else '调用方已断开连接。' if disconnected else '请求已取消或服务正在停止。'
            record['status'], record['error'] = 'interrupted', reason
            if not manual:
                raise
            if not disconnected and not response_finished:
                error = json.dumps({'error': {'code': 'request_interrupted', 'message': reason}}, ensure_ascii=False).encode('utf-8')
                if not response_started:
                    await send({'type': 'http.response.start', 'status': 499, 'headers': [(b'content-type', b'application/json')]})
                elif reader.sse:
                    error = b'event: error\ndata: ' + error + b'\n\n'
                else:
                    error = b''
                await send({'type': 'http.response.body', 'body': error, 'more_body': False})
                response_finished = True
        except Exception as exc:
            record['status'], record['error'] = 'failed', redact_credentials(str(exc))[:1500]
            raise
        finally:
            client_reader.cancel()
            await asyncio.gather(client_reader, return_exceptions=True)
            self.active.pop(record['id'], None)
            if control:
                control.finished = True
            for attempt in record['attempts']:
                if attempt['status'] == 'running':
                    chosen = record.get('_selected')
                    attempt['status'] = 'interrupted' if chosen and chosen != attempt['id'] else record['status']
                    attempt['reason'] = '并发线路未被采用。' if chosen and chosen != attempt['id'] else record['error'] or '请求完成。'
                    attempt['elapsed'] = round(time.perf_counter() - attempt.pop('_started', started), 3)
            publish(True)
            current_record.reset(token)
            if control:
                control.closed.set()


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
        key = request.headers.get('x-goog-api-key') or request.headers.get('x-api-key') or request.headers.get('authorization', '').removeprefix('Bearer ') or request.url.params.get('key', '')
        url = safe_url(request.url)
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
        base_url = safe_url(context.get('base_url') or base_url)
        route = record.get('_scope', {}).get('state', {}).get('proxy_route')
        route_name = route.name if route is not None else '直连'
        actual_model = gemini_model_from_path(request.url.path) or context.get('model') or payload.get('model', record['model'])
        record.update(provider=provider, baseUrl=base_url, actualModel=str(actual_model), keyName=key_name, keyMasked=mask_key(key), routeName=route_name)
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
