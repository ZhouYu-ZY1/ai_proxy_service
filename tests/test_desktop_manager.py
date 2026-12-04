"""Permanent regression coverage for desktop monitoring and local replay."""
import asyncio
import copy
import json
import tempfile
import unittest
from pathlib import Path
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import queue
import socket
import subprocess
import sys
import threading
import time
from unittest.mock import patch

import httpx

from desktop.store import HistoryStore
from desktop.payloads import display_messages, replay_body
from desktop.monitor import RequestMonitor, upstream_hooks, current_record
from desktop.events import merge_update


def expand_events(emit):
    """Assert on reconstructed records while exercising the compact wire protocol."""
    records = {}
    def receive(event):
        if event['type'] == 'request':
            records[event['data']['id']] = copy.deepcopy(event['data'])
        elif event['type'] == 'request-update':
            record = records[event['data']['id']]
            merge_update(record, event['data'])
            event = {'type': 'request', 'data': copy.deepcopy(record)}
        emit(event)
    return receive


def free_port():
    with socket.socket() as connection:
        connection.bind(('127.0.0.1', 0))
        return connection.getsockname()[1]


@contextmanager
def upstream_server():
    received = []
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            received.append(body)
            if self.path == '/v1/messages':
                if self.headers.get('anthropic-version') != '2023-06-01' or self.headers.get('anthropic-beta') != 'test-beta':
                    self.send_response(400)
                    self.send_header('Content-Type', 'application/json')
                    self.end_headers()
                    self.wfile.write(b'{"error":"missing protocol headers"}')
                    return
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.end_headers()
                self.wfile.write(b'{"content":[{"type":"text","text":"anthropic reply"}],"usage":{"input_tokens":5,"output_tokens":4}}')
                return
            if len(received) == 1:
                self.send_response(429)
                self.send_header('Content-Type', 'application/json')
                self.end_headers()
                self.wfile.write(b'{"error":"retry test"}')
                return
            if body.get('stream'):
                self.send_response(200)
                self.send_header('Content-Type', 'text/event-stream')
                self.end_headers()
                for chunk in [b'data: {"choices":[{"delta":{"content":"hello "}}]}\n\n',
                              b'data: {"choices":[{"delta":{"content":"desktop"}}]}\n\n',
                              b'data: {"choices":[],"usage":{"prompt_tokens":5,"completion_tokens":9,"total_tokens":14}}\n\n', b'data: [DONE]\n\n']:
                    self.wfile.write(chunk)
                    self.wfile.flush()
                    time.sleep(.08)
            else:
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.end_headers()
                self.wfile.write(b'{"choices":[{"message":{"content":"hello desktop"}}],"usage":{"prompt_tokens":5,"completion_tokens":9,"total_tokens":14}}')
    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server.server_port, received
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)


def seed_service_data(directory, port):
    from core import storage
    with patch.multiple(storage, DATA_DIR=directory, DATABASE_PATH=directory/'ai_proxy.db',
                        CONFIG_JSON_PATH=directory/'config.json', USAGE_JSON_PATH=directory/'usage.json'):
        storage.initialize_storage()
        config = storage.load_config()
        config['providers'] = [{'id': 'test', 'name': 'Local test provider', 'base_url': f'http://127.0.0.1:{port}',
                                'keys': [{'key': 'sk-desktop-test-only', 'remark': 'Test key'}]}]
        config['active_openai_providers'] = [{'provider_id': 'test', 'model': 'actual-model', 'retry_attempts': 2, 'timeout_seconds': 5}]
        config['active_anthropic_providers'] = [{'provider_id': 'test', 'model': 'actual-model', 'retry_attempts': 1, 'timeout_seconds': 5}]
        config['message_concurrent_enabled'] = False
        config['message_non_stream_enabled'] = True
        storage.save_config(config)


class HistoryTests(unittest.TestCase):
    def test_disabled_by_default_retention_and_no_backfill(self):
        with tempfile.TemporaryDirectory() as directory:
            store = HistoryStore(Path(directory) / 'history.db')
            self.assertFalse(store.load()['config']['enabled'])
            record = {'id': 'one', 'status': 'running', 'messages': [], 'tokens': 0}
            store.capture(record, now=1000)
            self.assertEqual(store.load(now=1000)['records'], [])
            store.configure({'enabled': True, 'value': 1, 'unit': 'hours'}, now=1000)
            store.capture(record, now=1000)
            store.capture({**record, 'tokens': 20}, now=2000)
            records = store.load(now=2000)['records']
            self.assertEqual(records[0]['capturedAt'], 1000)
            self.assertEqual(records[0]['snapshot']['tokens'], 20)
            store.configure({'enabled': False, 'value': 1, 'unit': 'hours'}, now=2000)
            store.capture({**record, 'id': 'two'}, now=3000)
            self.assertEqual(len(store.load(now=3000)['records']), 1)
            self.assertEqual(store.load(now=3601000)['records'], [])

    def test_shorter_retention_applies_to_existing_and_persists(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'history.db'
            store = HistoryStore(path)
            store.configure({'enabled': True, 'value': 7, 'unit': 'days'}, now=0)
            store.capture({'id': 'one', 'status': 'completed'}, now=0)
            store.configure({'enabled': False, 'value': 1, 'unit': 'hours'}, now=3600001)
            self.assertEqual(HistoryStore(path).load(now=3600001)['records'], [])
            with self.assertRaises(ValueError):
                store.configure({'enabled': True, 'value': 366, 'unit': 'days'})

    def test_running_request_does_not_resurrect_after_expiry(self):
        with tempfile.TemporaryDirectory() as directory:
            store = HistoryStore(Path(directory) / 'history.db')
            store.configure({'enabled': True, 'value': 1, 'unit': 'hours'}, now=0)
            record = {'id': 'long-running', 'status': 'running'}
            store.capture(record, now=1000, captured_at=1000)
            self.assertEqual(store.load(now=3601001)['records'], [])
            store.capture(record, now=3601002, captured_at=1000)
            self.assertEqual(store.load(now=3601003)['records'], [])


class PayloadTests(unittest.TestCase):
    def test_concurrent_provider_selection_distinguishes_slot_and_provider(self):
        from desktop.worker import select_attempt
        record = {'attempts': [
            {'id': 'winner', 'baseUrl': 'https://shared', 'actualModel': 'x', 'providerId': 'p1', 'slot': 1, 'status': 'running',
             'provider': 'first', 'keyName': 'first-key', 'keyMasked': 'first-mask', 'routeName': '直连'},
            {'id': 'loser', 'baseUrl': 'https://shared', 'actualModel': 'x', 'providerId': 'p2', 'slot': 2, 'status': 'running',
             'provider': 'second', 'keyName': 'second-key', 'keyMasked': 'second-mask', 'routeName': '备用代理'},
        ]}
        select_attempt(record, base_url='https://shared', model='x', provider_id='p1', slot=1)
        self.assertEqual(record['_selected'], 'winner')
        self.assertEqual(record['keyName'], 'first-key')
        self.assertEqual(record['routeName'], '直连')

    def test_replay_preserves_tools_structured_parts_and_original(self):
        body = {'model': 'openai-high', 'stream': True, 'tools': [{'type': 'function'}],
                'messages': [{'role': 'system', 'content': 'keep hidden'},
                             {'role': 'user', 'content': [{'type': 'text', 'text': 'hello'}, {'type': 'image_url', 'image_url': {'url': 'data:x'}}]},
                             {'role': 'assistant', 'content': None, 'tool_calls': [{'id': 'call-1'}]},
                             {'role': 'tool', 'content': 'result', 'tool_call_id': 'call-1'},
                             {'role': 'user', 'content': 'last'}]}
        original = copy.deepcopy(body)
        messages = display_messages(body)
        messages[-1]['content'] = 'edited'
        edited = replay_body(body, messages)
        self.assertEqual(edited['messages'][0]['content'], 'keep hidden')
        self.assertEqual(edited['messages'][1], body['messages'][1])
        self.assertEqual(edited['messages'][2], body['messages'][2])
        self.assertEqual(edited['messages'][-1]['content'], 'edited')
        self.assertEqual(edited['tools'], body['tools'])
        self.assertEqual(body, original)
        deleted = replay_body(body, messages[1:])
        self.assertEqual(len(deleted['messages']), 4)

    def test_responses_and_anthropic_system_round_trip(self):
        for body in [
            {'model': 'x', 'instructions': 'hidden', 'input': [{'role': 'user', 'content': 'hello'}, {'type': 'function_call_output', 'call_id': 'x', 'output': 'done'}]},
            {'model': 'x', 'system': [{'type': 'text', 'text': 'hidden'}], 'messages': [{'role': 'user', 'content': 'hello'}], 'max_tokens': 100},
        ]:
            self.assertEqual(replay_body(body, display_messages(body)), body)


class MonitorTests(unittest.IsolatedAsyncioTestCase):
    async def test_large_context_monitor_limit_does_not_change_successful_response(self):
        events = []
        async def application(scope, receive, send):
            while (await receive()).get('more_body'):
                pass
            await send({'type': 'http.response.start', 'status': 200, 'headers': [(b'content-type', b'text/event-stream')]})
            await send({'type': 'http.response.body', 'body': b'data: [DONE]\n\n'})
        monitor = RequestMonitor(application, expand_events(events.append))
        with patch('desktop.monitor.MAX_BODY', 20):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=monitor), base_url='http://local') as client:
                response = await client.post('/v1/chat/completions', json={'messages': [{'role': 'user', 'content': 'large test'}]})
        record = events[-1]['data']
        self.assertEqual(response.content, b'data: [DONE]\n\n')
        self.assertEqual(record['status'], 'completed')
        self.assertFalse(record['replayable'])

    async def test_shared_base_url_uses_actual_provider_key(self):
        providers = [
            {'name': 'First', 'base_url': 'https://shared.test', 'keys': ['sk-first-key-0001']},
            {'name': 'Second', 'base_url': 'https://shared.test', 'keys': [{'key': 'sk-second-key-0002', 'remark': 'Second account'}]},
        ]
        record = {'model': 'x', 'attempts': [], '_emit': lambda: None}
        token = current_record.set(record)
        try:
            hooks = upstream_hooks(lambda: {'providers': providers})
            request = httpx.Request('POST', 'https://shared.test/v1/chat/completions', json={'model': 'mapped'}, headers={'authorization': 'Bearer sk-second-key-0002'})
            await hooks['request'][0](request)
            self.assertEqual(record['provider'], 'Second')
            self.assertEqual(record['keyName'], 'Second account')
        finally:
            current_record.reset(token)

    async def test_monitor_records_actual_network_route_name_without_proxy_credentials(self):
        from core.forward.proxy_manager import ProxyRoute
        record = {'model': 'x', 'attempts': [], '_emit': lambda: None, '_scope': {'state': {}}}
        token = current_record.set(record)
        try:
            hooks = upstream_hooks(lambda: {'providers': []})
            routes = [ProxyRoute('direct', '直连', None),
                      ProxyRoute('socks', '备用 SOCKS5', 'socks5h://private-user:private-password@proxy.test:1080'),
                      ProxyRoute('gateway', 'URL 网关', None, url_gateway='https://gateway.test', url_auth_token='private-token')]
            for route in routes:
                with self.subTest(route=route.name):
                    record['_scope']['state']['proxy_route'] = route
                    request = httpx.Request('POST', 'https://upstream.test/v1/chat/completions', json={'model': 'x'})
                    await hooks['request'][0](request)
                    self.assertEqual(record['routeName'], route.name)
                    self.assertEqual(record['attempts'][-1]['routeName'], route.name)
                    self.assertNotIn('private-', json.dumps(record['attempts']))
        finally:
            current_record.reset(token)

    async def test_sse_bytes_unchanged_and_live_updates(self):
        events = []
        chunks = [b'data: {"choices":[{"delta":{"content":"he', b'llo"}}]}\n\n',
                  b'data: {"choices":[],"usage":{"completion_tokens":3,"prompt_tokens":5}}\n\n', b'data: [DONE]\n\n']
        async def application(scope, receive, send):
            while (await receive()).get('more_body'):
                pass
            await send({'type': 'http.response.start', 'status': 200, 'headers': [(b'content-type', b'text/event-stream')]})
            for chunk in chunks:
                await send({'type': 'http.response.body', 'body': chunk, 'more_body': True})
                await asyncio.sleep(.01)
            await send({'type': 'http.response.body', 'body': b'', 'more_body': False})
        monitor = RequestMonitor(application, expand_events(events.append))
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=monitor), base_url='http://local') as client:
            response = await client.post('/v1/chat/completions', json={'model': 'x', 'messages': [{'role': 'user', 'content': 'title'}], 'stream': True})
        self.assertEqual(response.content, b''.join(chunks))
        records = [event['data'] for event in events if event['type'] == 'request']
        self.assertTrue(any(record['status'] == 'running' and record['response'] == 'hello' for record in records))
        self.assertEqual(records[-1]['status'], 'completed')
        self.assertEqual(records[-1]['tokens'], 3)
        self.assertEqual(records[-1]['messages'][-1]['content'], 'title')

    async def test_failed_auth_is_not_replayable_and_header_id_not_trusted(self):
        events = []
        async def application(scope, receive, send):
            await receive()
            await send({'type': 'http.response.start', 'status': 401, 'headers': []})
            await send({'type': 'http.response.body', 'body': b'{"detail":"Unauthorized"}'})
        monitor = RequestMonitor(application, expand_events(events.append))
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=monitor), base_url='http://local') as client:
            for _ in range(2):
                await client.post('/v1/chat/completions', headers={'x-request-id': 'same', 'anthropic-version': '2023-06-01', 'anthropic-beta': 'test-beta', 'authorization': 'Bearer secret-do-not-retain'}, json={'messages': []})
        completed = [event['data'] for event in events if event['type'] == 'request' and event['data']['status'] == 'failed']
        self.assertEqual(len({item['id'] for item in completed}), 2)
        self.assertFalse(completed[0]['replayable'])
        self.assertEqual(completed[0]['protocolHeaders'], {'anthropic-version': '2023-06-01', 'anthropic-beta': 'test-beta'})
        self.assertNotIn('secret-do-not-retain', json.dumps(completed))


class WorkerIntegrationTests(unittest.TestCase):
    def test_anthropic_replay_preserves_required_protocol_headers(self):
        from core.config import PROXY_API_KEY
        with tempfile.TemporaryDirectory() as directory, upstream_server() as (upstream_port, received):
            seed_service_data(Path(directory), upstream_port)
            port = free_port()
            process = subprocess.Popen([sys.executable, '-u', '-m', 'desktop.worker', '--host', '127.0.0.1', '--port', str(port), '--service-data-dir', directory],
                                       cwd=Path(__file__).resolve().parents[1], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                       stderr=subprocess.PIPE, text=True, encoding='utf-8')
            events = queue.Queue()
            def read():
                emit = expand_events(events.put)
                for line in process.stdout:
                    emit(json.loads(line))
            thread = threading.Thread(target=read, daemon=True)
            thread.start()
            def until(predicate):
                deadline = time.monotonic() + 15
                while time.monotonic() < deadline:
                    try:
                        event = events.get(timeout=.1)
                    except queue.Empty:
                        continue
                    if predicate(event):
                        return event
                self.fail('Timed out waiting for Anthropic replay')
            try:
                until(lambda event: event['type'] == 'ready')
                body = {'model': 'claude-high', 'system': 'keep system', 'max_tokens': 100, 'messages': [{'role': 'user', 'content': 'original'}]}
                response = httpx.post(f'http://127.0.0.1:{port}/v1/messages', headers={'x-api-key': PROXY_API_KEY, 'anthropic-version': '2023-06-01', 'anthropic-beta': 'test-beta'},
                                      json=body, timeout=10, trust_env=False)
                self.assertEqual(response.status_code, 200)
                source = until(lambda event: event['type'] == 'request' and event['data']['status'] == 'completed')['data']
                edited = copy.deepcopy(source['messages'])
                edited[-1]['content'] = 'edited'
                process.stdin.write(json.dumps({'id': 'anthropic-replay', 'command': 'replay', 'source': source, 'messages': edited}) + '\n')
                process.stdin.flush()
                result = until(lambda event: event['type'] == 'request' and event['data'].get('sourceRequestId') == source['id'] and event['data']['status'] != 'running')['data']
                self.assertEqual(result['status'], 'completed', result['error'])
                self.assertEqual(result['response'], 'anthropic reply')
                self.assertEqual(received[-1]['system'], 'keep system')
                self.assertEqual(received[-1]['messages'][-1]['content'], 'edited')
            finally:
                if process.poll() is None:
                    process.stdin.write('{"command":"stop"}\n')
                    process.stdin.flush()
                    try:
                        process.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait(timeout=5)
                process.stdin.close()
                process.stdout.close()
                process.stderr.close()
                thread.join(timeout=2)

    def test_real_service_retry_stream_and_independent_replay(self):
        from core.config import PROXY_API_KEY
        with tempfile.TemporaryDirectory() as directory, upstream_server() as (upstream_port, received):
            path = Path(directory)
            seed_service_data(path, upstream_port)
            port = free_port()
            process = subprocess.Popen([sys.executable, '-u', '-m', 'desktop.worker', '--host', '127.0.0.1', '--port', str(port), '--service-data-dir', directory],
                                       cwd=Path(__file__).resolve().parents[1], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                       stderr=subprocess.PIPE, text=True, encoding='utf-8')
            events = queue.Queue()
            def read():
                emit = expand_events(events.put)
                for line in process.stdout:
                    emit(json.loads(line))
            thread = threading.Thread(target=read, daemon=True)
            thread.start()
            seen = []
            def until(predicate, timeout=20):
                deadline = time.monotonic() + timeout
                while time.monotonic() < deadline:
                    try:
                        event = events.get(timeout=.1)
                    except queue.Empty:
                        if process.poll() is not None:
                            self.fail('Worker exited: ' + process.stderr.read())
                        continue
                    seen.append(event)
                    if predicate(event):
                        return event
                self.fail('Timed out waiting for worker event')
            try:
                until(lambda event: event['type'] == 'ready')
                body = {'model': 'openai-high', 'messages': [{'role': 'system', 'content': 'keep hidden'}, {'role': 'user', 'content': 'original title'}], 'stream': True}
                with httpx.Client(base_url=f'http://127.0.0.1:{port}', trust_env=False, timeout=15) as client:
                    response = client.post('/v1/chat/completions', headers={'authorization': f'Bearer {PROXY_API_KEY}'}, json=body)
                self.assertEqual(response.status_code, 200)
                self.assertIn('hello ', response.text)
                source = until(lambda event: event['type'] == 'request' and event['data']['status'] == 'completed')['data']
                self.assertEqual(source['retries'], 1)
                self.assertEqual(source['actualModel'], 'actual-model')
                self.assertEqual(source['provider'], 'Local test provider')
                self.assertEqual(source['tokens'], 9)
                self.assertNotIn('sk-desktop-test-only', json.dumps(source))
                self.assertEqual(source['response'], 'hello desktop')
                self.assertEqual([item['status'] for item in source['attempts']], ['failed', 'completed'])
                edited = copy.deepcopy(source['messages'])
                edited[-1]['content'] = 'edited title'
                process.stdin.write(json.dumps({'id': 'replay-1', 'command': 'replay', 'source': source, 'messages': edited}) + '\n')
                process.stdin.flush()
                replay = until(lambda event: event['type'] == 'request' and event['data'].get('sourceRequestId') == source['id'] and event['data']['status'] == 'completed')['data']
                self.assertNotEqual(replay['id'], source['id'])
                self.assertEqual(replay['messages'][0]['content'], 'keep hidden')
                self.assertEqual(replay['messages'][-1]['content'], 'edited title')
                self.assertEqual(source['messages'][-1]['content'], 'original title')
                self.assertEqual(received[-1]['messages'][-1]['content'], 'edited title')
                self.assertTrue(any(event['type'] == 'request' and event['data']['status'] == 'running' and event['data']['response'] for event in seen))
            finally:
                if process.poll() is None:
                    process.stdin.write('{"command":"stop"}\n')
                    process.stdin.flush()
                    try:
                        process.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait(timeout=5)
                process.stdin.close()
                process.stdout.close()
                process.stderr.close()
                thread.join(timeout=2)


if __name__ == '__main__':
    unittest.main()
