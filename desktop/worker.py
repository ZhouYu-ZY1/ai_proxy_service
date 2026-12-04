"""Service child process. The only control channel is its parent's stdin/stdout."""
import argparse
import asyncio
from contextlib import asynccontextmanager
from datetime import datetime
import json
import logging
from pathlib import Path
import sys
import threading
import uuid

from desktop.monitor import PROTOCOL_HEADERS, RequestMonitor, current_record, current_upstream, upstream_hooks
from desktop.payloads import replay_body


class Output:
    def __init__(self):
        self.stream = sys.stdout
        self.lock = threading.Lock()

    def __call__(self, event):
        with self.lock:
            self.stream.write(json.dumps(event, ensure_ascii=False, separators=(',', ':')) + '\n')
            self.stream.flush()


class EventLog(logging.Handler):
    def __init__(self, output):
        super().__init__()
        self.output = output

    def emit(self, entry):
        if getattr(entry, 'stream_progress', False):
            return  # Progress is updated on its existing request card.
        message = entry.getMessage()
        record = current_record.get()
        if record and entry.levelno >= logging.WARNING:
            try:
                task = asyncio.current_task()
            except RuntimeError:
                task = None
            for attempt in reversed(record['attempts']):
                if attempt.get('_task') == id(task) and attempt['status'] == 'running':
                    attempt['reason'] = message[:1500]
                    if '重试' in message or '失败' in message or '错误' in message:
                        attempt['status'] = 'failed'
                    break
        self.output({'type': 'log', 'data': {'time': datetime.fromtimestamp(entry.created).strftime('%H:%M:%S'),
                                           'level': 'WARN' if entry.levelname == 'WARNING' else entry.levelname,
                                           'message': message + ('\n' + logging.Formatter().formatException(entry.exc_info) if entry.exc_info else '')}})


def select_attempt(record, attempt_id=None, base_url=None, model=None, provider_id=None, slot=None):
    if record is None:
        return
    candidates = [item for item in record['attempts'] if item['id'] == attempt_id] if attempt_id else [
        item for item in record['attempts'] if item['baseUrl'] == base_url and item['actualModel'] == model and item['status'] != 'failed'
        and (provider_id is None or item.get('providerId') == provider_id) and (slot is None or item.get('slot') == slot)]
    if candidates:
        chosen = candidates[-1]
        record['_selected'] = chosen['id']
        record.update({field: chosen[field] for field in ('provider', 'baseUrl', 'actualModel', 'keyName', 'keyMasked')})
        record['routeName'] = chosen.get('routeName', record.get('routeName', '未知'))


def install_observer_hooks():
    """Install only inside this disposable worker; ordinary app.py is unaffected."""
    from core.forward import http_client, base, message
    from core.config_manager import load_config_data
    hooks = upstream_hooks(load_config_data)
    http_client.http_client.event_hooks = hooks
    http_client._client_options['event_hooks'] = hooks
    original_log = message._log_selected_provider

    def selected(mode, stream, config, payload):
        select_attempt(current_record.get(), base_url=config.get('base_url'), model=payload.get('model'), provider_id=config.get('provider_id'), slot=config.get('slot'))
        original_log(mode, stream, config, payload)
    message._log_selected_provider = selected

    def observe_config(operation):
        async def run(request, payload, path, config, *args, **kwargs):
            token = current_upstream.set(config)
            try:
                return await operation(request, payload, path, config, *args, **kwargs)
            finally:
                current_upstream.reset(token)
        return run
    message._message_single_normal = observe_config(message._message_single_normal)
    message._message_single_stream_open = observe_config(message._message_single_stream_open)
    original_stream = http_client.stream_generator

    def stream(*args, **kwargs):
        response = args[1] if len(args) > 1 else kwargs['response']
        select_attempt(current_record.get(), response.request.extensions.get('desktop_attempt_id'))
        return original_stream(*args, **kwargs)
    base.stream_generator = message.stream_generator = stream
    original_collect = message.collect_stream_as_json

    async def collect(upstream_cm, response, **kwargs):
        select_attempt(current_record.get(), response.request.extensions.get('desktop_attempt_id'))
        return await original_collect(upstream_cm, response, **kwargs)
    message.collect_stream_as_json = collect
    original_counts = http_client.StreamAuditTracker._update_counts

    def counts(tracker):
        result = original_counts(tracker)
        record = current_record.get()
        if record and record.get('_selected'):
            record['response'] = tracker.output_text[:2 * 1024 * 1024]
            record['_emit']()
        return result
    http_client.StreamAuditTracker._update_counts = counts


async def run(options, output):
    if options.service_data_dir:
        from core import storage
        directory = Path(options.service_data_dir).resolve()
        storage.DATA_DIR = directory
        storage.DATABASE_PATH = directory / 'ai_proxy.db'
        storage.CONFIG_JSON_PATH = directory / 'config_data.json'
        storage.USAGE_JSON_PATH = directory / 'usage_stats.json'
    import app as service
    from core.config import HOST, PORT, PROXY_API_KEY
    from core.access_keys import read_access_key_secret
    import httpx
    import uvicorn

    # Keep lifespan messages consistent with an explicit desktop host/port override.
    service.HOST, service.PORT = options.host or HOST, options.port or PORT

    # Send structured logs to the parent; never print secrets or progress lines to IPC.
    root = logging.getLogger()
    root.handlers[:] = [EventLog(output)]
    root.setLevel(logging.INFO)
    for name in ('uvicorn', 'uvicorn.error', 'uvicorn.access'):
        logger = logging.getLogger(name)
        logger.handlers.clear()
        logger.propagate = True
    original_lifespan = service.app.router.lifespan_context

    @asynccontextmanager
    async def lifespan(app):
        async with original_lifespan(app):
            install_observer_hooks()
            yield
    service.app.router.lifespan_context = lifespan
    sources = {}
    observed = RequestMonitor(service.app, output, sources)
    server = uvicorn.Server(uvicorn.Config(observed, host=options.host or HOST, port=options.port or PORT,
                                         log_config=None, access_log=False, timeout_graceful_shutdown=3))
    tasks = set()

    async def replay(command):
        source = command['source']
        if source.get('path') not in ('/v1/chat/completions', '/v1/responses', '/v1/messages') or not source.get('replayable'):
            raise ValueError('此请求无法独立重发。')
        body = replay_body(source['rawBody'], command['messages'])
        access_id = source.get('accessKeyId', 'unauthenticated')
        if access_id == 'unauthenticated':
            raise ValueError('未认证请求无法重发。')
        key = PROXY_API_KEY if access_id == 'general' else read_access_key_secret(access_id)
        replay_token, new_id = uuid.uuid4().hex, uuid.uuid4().hex
        title = next((item['content'] for item in reversed(source['messages']) if item['role'] == 'user'), '')
        sources[replay_token] = {'id': new_id, 'sourceRequestId': source['id'], 'sourceTitle': title[:500]}

        async def send():
            try:
                raw = json.dumps(body, ensure_ascii=False).encode('utf-8')
                scope = {'type': 'http', 'asgi': {'version': '3.0', 'spec_version': '2.4'}, 'http_version': '1.1',
                         'method': 'POST', 'scheme': 'http', 'path': source['path'], 'raw_path': source['path'].encode(),
                         'query_string': b'', 'root_path': '', 'server': ('desktop.local', 80), 'client': ('127.0.0.1', 0),
                         'headers': [(b'content-type', b'application/json'), (b'content-length', str(len(raw)).encode()),
                                     (b'authorization', ('Bearer ' + key).encode()), (b'x-api-key', key.encode()),
                                     (b'x-desktop-replay', replay_token.encode())]}
                scope['headers'].extend((name.encode(), value.encode('latin-1')) for name, value in source.get('protocolHeaders', {}).items() if name in PROTOCOL_HEADERS)
                delivered = False
                async def receive():
                    nonlocal delivered
                    if not delivered:
                        delivered = True
                        return {'type': 'http.request', 'body': raw, 'more_body': False}
                    await asyncio.Future()
                async def discard(message):
                    pass
                await observed(scope, receive, discard)
            except Exception as exc:
                logging.getLogger('ai_proxy_service').error('独立重发失败：%s', exc)
            finally:
                sources.pop(replay_token, None)
        task = asyncio.create_task(send())
        tasks.add(task)
        task.add_done_callback(tasks.discard)
        await asyncio.sleep(0)
        return {'id': new_id}

    async def command_received(command):
        try:
            if command.get('command') == 'stop':
                server.should_exit = True
                return
            if command.get('command') == 'replay':
                result = await replay(command)
            else:
                raise ValueError('未知控制操作。')
            output({'type': 'result', 'id': command['id'], 'data': result})
        except Exception as exc:
            output({'type': 'result', 'id': command.get('id'), 'error': str(exc)})

    loop = asyncio.get_running_loop()

    def read_commands():
        for line in sys.stdin:
            try:
                command = json.loads(line)
            except ValueError:
                continue
            asyncio.run_coroutine_threadsafe(command_received(command), loop)
        loop.call_soon_threadsafe(setattr, server, 'should_exit', True)
    threading.Thread(target=read_commands, daemon=True).start()

    async def ready():
        while not server.started and not server.should_exit:
            await asyncio.sleep(.05)
        if server.started:
            output({'type': 'ready', 'data': {}})
    ready_task = asyncio.create_task(ready())
    try:
        await server.serve()
    finally:
        ready_task.cancel()
        for task in list(tasks):
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


def main():
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        if hasattr(stream, 'reconfigure'):
            stream.reconfigure(encoding='utf-8')
    parser = argparse.ArgumentParser()
    parser.add_argument('--host')
    parser.add_argument('--port', type=int)
    parser.add_argument('--service-data-dir')
    options = parser.parse_args()
    output = Output()
    # Incidental print() output must never be mistaken for a control event.
    sys.stdout = sys.stderr
    try:
        asyncio.run(run(options, output))
    except BaseException as exc:
        output({'type': 'fatal', 'error': str(exc) or type(exc).__name__})
        raise


if __name__ == '__main__':
    main()
