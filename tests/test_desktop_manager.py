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
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import AsyncMock, patch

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
            if any(item['role'] == 'user' and item['content'] == 'wait for edit' for item in display_messages(body)):
                self.send_response(429)
                self.send_header('Content-Type', 'application/json')
                self.end_headers()
                self.wfile.write(b'{"error":"waiting for manual control"}')
                return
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
            if self.path == '/v1/responses':
                reply = {'id': 'resp-test', 'status': 'completed', 'output': [{'type': 'message', 'role': 'assistant',
                         'content': [{'type': 'output_text', 'text': 'hello desktop'}]}],
                         'usage': {'input_tokens': 5, 'output_tokens': 9, 'total_tokens': 14}}
                self.send_response(200)
                self.send_header('Content-Type', 'text/event-stream' if body.get('stream') else 'application/json')
                self.end_headers()
                raw = json.dumps({'type': 'response.completed', 'response': reply} if body.get('stream') else reply).encode()
                if body.get('stream'):
                    self.wfile.write(b'data: {"type":"response.output_text.delta","delta":"hello desktop"}\n\n')
                    self.wfile.write(b'data: ' + raw + b'\n\n')
                else:
                    self.wfile.write(raw)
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


def seed_service_data(directory, port, retry_attempts=2):
    from core import storage
    with patch.multiple(storage, DATA_DIR=directory, DATABASE_PATH=directory/'ai_proxy.db',
                        CONFIG_JSON_PATH=directory/'config.json', USAGE_JSON_PATH=directory/'usage.json'):
        storage.initialize_storage()
        config = storage.load_config()
        config['providers'] = [{'id': 'test', 'name': 'Local test provider', 'base_url': f'http://127.0.0.1:{port}',
                                'keys': [{'key': 'sk-desktop-test-only', 'remark': 'Test key'}]}]
        config['active_openai_providers'] = [{'provider_id': 'test', 'model': 'actual-model', 'retry_attempts': retry_attempts, 'timeout_seconds': 5}]
        config['active_anthropic_providers'] = [{'provider_id': 'test', 'model': 'actual-model', 'retry_attempts': retry_attempts, 'timeout_seconds': 5}]
        config['message_concurrent_enabled'] = False
        config['message_non_stream_enabled'] = True
        storage.save_config(config)


class HistoryTests(unittest.TestCase):
    def test_clear_all_history_removes_snapshots_and_summaries_and_keeps_settings(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'history.db'
            store = HistoryStore(path)
            config = {'enabled': True, 'value': 7, 'unit': 'days'}
            store.configure(config, now=1000)
            for status in ['running', 'completed', 'failed', 'interrupted']:
                store.capture({'id': status, 'status': status, 'response': 'saved reply'}, now=1000)
            self.assertEqual(store.clear(), 4)
            result = HistoryStore(path).load(now=2000, summary=True)
            self.assertEqual(result, {'config': config, 'records': []})
            with store.connect() as db:
                self.assertEqual(db.execute('SELECT COUNT(*) FROM requests').fetchone()[0], 0)
                self.assertEqual(db.execute('SELECT COUNT(*) FROM request_summaries').fetchone()[0], 0)
            self.assertEqual(store.clear(), 0)
            store.capture({'id': 'new-request', 'status': 'running'}, now=3000)
            self.assertEqual([record['id'] for record in store.load(now=3000)['records']], ['new-request'])

    def test_summary_history_excludes_bulk_context_and_detail_loads_one_full_record(self):
        with tempfile.TemporaryDirectory() as directory:
            store = HistoryStore(Path(directory) / 'history.db')
            store.configure({'enabled': True, 'value': 1, 'unit': 'days'}, now=1000)
            messages = [{'role': 'user', 'content': 'earlier'}, {'role': 'system', 'content': 'context' * 200000},
                        {'role': 'user', 'content': 'first'}, {'role': 'assistant', 'content': 'reply' * 100000},
                        {'role': 'user', 'content': 'latest'}]
            record = {'id': 'one', 'messages': messages, 'status': 'completed', 'response': 'result' * 100000,
                      'tokens': 10, 'elapsed': 2, 'retries': 0, 'model': 'x', 'actualModel': 'y', 'rawBody': {'private': 'data'}}
            store.capture(record, now=1000)
            result = store.load(now=2000, summary=True)
            self.assertLess(len(json.dumps(result)), 5000)
            self.assertTrue(result['records'][0]['summary'])
            self.assertEqual(result['records'][0]['snapshot']['messages'], [messages[2], messages[4]])
            self.assertNotIn('response', result['records'][0]['snapshot'])
            self.assertEqual(store.detail('one', now=2000)['snapshot'], record)
            self.assertIsNone(store.detail('one', now=86401000))
            self.assertIsNone(store.detail("one' OR 1=1 --", now=2000))

    def test_legacy_history_summary_migration_preserves_full_snapshot(self):
        import sqlite3
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'history.db'
            record = {'id': 'legacy', 'status': 'completed', 'messages': [{'role': 'user', 'content': 'original'}], 'response': 'full reply'}
            with sqlite3.connect(path) as db:
                db.execute('CREATE TABLE requests (id TEXT PRIMARY KEY,captured INTEGER NOT NULL,saved INTEGER NOT NULL,snapshot TEXT NOT NULL)')
                db.execute('INSERT INTO requests VALUES(?,?,?,?)', ('legacy', 1000, 1000, json.dumps(record)))
            db.close()
            store = HistoryStore(path)
            result = store.load(now=2000, summary=True)
            self.assertEqual(result['records'][0]['snapshot']['messages'], record['messages'])
            self.assertEqual(store.detail('legacy', now=2000)['snapshot'], record)
            self.assertEqual(HistoryStore(path).load(now=2000, summary=True), result)

    def test_delete_selected_history_persists_and_preserves_other_records_and_settings(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'history.db'
            store = HistoryStore(path)
            config = {'enabled': True, 'value': 7, 'unit': 'days'}
            store.configure(config, now=1000)
            for request_id in ['one', "two' OR 1=1 --", 'other']:
                store.capture({'id': request_id, 'status': 'completed'}, now=1000)
            self.assertEqual(store.delete(['one', "two' OR 1=1 --", 'one']), 2)
            result = HistoryStore(path).load(now=2000)
            self.assertEqual([record['id'] for record in result['records']], ['other'])
            self.assertEqual(result['config'], config)

    def test_delete_invalid_selection_leaves_history_intact(self):
        with tempfile.TemporaryDirectory() as directory:
            store = HistoryStore(Path(directory) / 'history.db')
            store.configure({'enabled': True, 'value': 1, 'unit': 'days'}, now=1000)
            store.capture({'id': 'one', 'status': 'completed'}, now=1000)
            for invalid in [None, [], 'one', ['one', 1], [''], [True]]:
                with self.subTest(selection=invalid), self.assertRaises(ValueError):
                    store.delete(invalid)
            self.assertEqual(len(store.load(now=2000)['records']), 1)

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

    async def test_monitor_honors_zero_audit_output_instead_of_retaining_reader_or_legacy_tokens(self):
        events, reset_counts = [], []

        async def application(scope, receive, send):
            await receive()
            await send({'type': 'http.response.start', 'status': 200,
                        'headers': [(b'content-type', b'text/event-stream')]})
            await send({'type': 'http.response.body', 'body': b'data: {"usage":{"completion_tokens":81}}\n\n', 'more_body': True})
            record = current_record.get()
            for output, legacy in [(0, 19), (0, 0), (None, 0)]:
                scope['state'].update(audit_output_tokens=output, audit_token_count=legacy)
                record['_emit'](True)
                reset_counts.append(events[-1]['data']['tokens'])
            await send({'type': 'http.response.body', 'body': b'data: [DONE]\n\n'})

        monitor = RequestMonitor(application, expand_events(events.append))
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=monitor), base_url='http://local') as client:
            await client.post('/v1/messages', json={'messages': [], 'stream': True})
        self.assertEqual(reset_counts, [0, 0, 0])
        self.assertEqual(events[-1]['data']['tokens'], 0)

    async def test_zero_output_slot_retries_keep_all_published_tokens_zero_until_real_output(self):
        from fastapi import Request
        from core.forward.message import forward_message_stream

        events, before_output, attempts = [], [], []
        real_frames = [b'data: {"type":"content_block_delta","delta":{"type":"text_delta","text":"hello"}}\n\n',
                       b'data: {"type":"message_delta","usage":{"output_tokens":7}}\n\n',
                       b'data: {"type":"message_stop"}\n\n']

        class UpstreamStream(httpx.AsyncByteStream):
            def __init__(self, number):
                self.number = number

            async def __aiter__(self):
                frames = [('data: ' + json.dumps({'type': 'message_start', 'message': {
                    'usage': {'input_tokens': 10, 'output_tokens': self.number * 37}}}) + '\n\n').encode()]
                if self.number < 12:
                    frames += [b'data: {"type":"message_delta","usage":{"output_tokens":0}}\n\n',
                               b'data: {"type":"message_stop"}\n\n']
                else:
                    frames += real_frames
                for frame in frames:
                    yield frame
                    if frame not in real_frames:
                        current_record.get()['_emit'](True)
                        before_output.append(events[-1]['data']['tokens'])

        def upstream(request):
            attempts.append(request)
            return httpx.Response(200, headers={'content-type': 'text/event-stream'}, stream=UpstreamStream(len(attempts)))

        async def application(scope, receive, send):
            request = Request(scope, receive)
            payload = await request.json()
            request.state.audit_started_at = time.perf_counter()
            response = await forward_message_stream(request, [payload], '/v1/messages', [{
                'slot': 1, 'base_url': 'https://upstream.test', 'api_key': 'test', 'retry_attempts': 50,
            }], api_type='anthropic', input_tokens=10)
            await response(scope, receive, send)

        monitor = RequestMonitor(application, expand_events(events.append))
        with patch('core.forward.message._retry_delay_seconds', return_value=0), \
             patch('core.forward.http_client.record_usage', new_callable=AsyncMock):
            async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as upstream_client:
                with patch('core.forward.message.get_http_client', return_value=upstream_client):
                    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=monitor), base_url='http://local') as client:
                        response = await client.post('/v1/messages', json={'messages': [], 'stream': True})
        self.assertEqual(len(attempts), 12)
        self.assertGreater(len(before_output), 11)
        self.assertEqual(set(before_output), {0})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(events[-1]['data']['tokens'], 7)
        self.assertEqual(events[-1]['data']['response'], 'hello')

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
    @contextmanager
    def live_worker(self, directory):
        port = free_port()
        process = subprocess.Popen([sys.executable, '-u', '-m', 'desktop.worker', '--host', '127.0.0.1', '--port', str(port), '--service-data-dir', directory],
                                   cwd=Path(__file__).resolve().parents[1], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE, text=True, encoding='utf-8')
        events, errors, seen = queue.Queue(), [], []
        def read_events():
            emit = expand_events(events.put)
            for line in process.stdout:
                emit(json.loads(line))
        def read_errors():
            errors.extend(process.stderr)
        readers = [threading.Thread(target=read_events, daemon=True), threading.Thread(target=read_errors, daemon=True)]
        for reader in readers:
            reader.start()
        def until(predicate):
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline:
                try:
                    event = events.get(timeout=.1)
                except queue.Empty:
                    if process.poll() is not None:
                        self.fail('Worker exited: ' + ''.join(errors))
                    continue
                seen.append(event)
                if predicate(event):
                    return event
            self.fail('Timed out waiting for live request event: ' + repr(seen[-5:]))
        def command(value):
            process.stdin.write(json.dumps(value) + '\n')
            process.stdin.flush()
        try:
            until(lambda event: event['type'] == 'ready')
            yield port, command, until, seen
        finally:
            if process.poll() is None:
                command({'command': 'stop'})
                try:
                    process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=5)
            for reader in readers:
                reader.join(timeout=2)
            process.stdin.close()
            process.stdout.close()
            process.stderr.close()

    def test_live_edit_openai_stream_normal_and_responses_return_on_original_connection(self):
        from core.config import PROXY_API_KEY
        for path in ('/v1/chat/completions', '/v1/responses'):
            for stream in (False, True):
                with self.subTest(path=path, stream=stream), tempfile.TemporaryDirectory() as directory, upstream_server() as (upstream_port, received):
                    seed_service_data(Path(directory), upstream_port, retry_attempts=50)
                    with self.live_worker(directory) as (port, command, until, seen), ThreadPoolExecutor(max_workers=1) as pool:
                        body = {'model': 'openai-high', 'stream': stream,
                                'messages' if path.endswith('completions') else 'input': [{'role': 'user', 'content': 'wait for edit'}]}
                        original = pool.submit(httpx.post, f'http://127.0.0.1:{port}{path}', headers={'authorization': f'Bearer {PROXY_API_KEY}'}, json=body, timeout=12, trust_env=False)
                        source = until(lambda event: event['type'] == 'request' and event['data'].get('replayable') and bool(event['data']['attempts']))['data']
                        edited = copy.deepcopy(source['messages'])
                        edited[-1]['content'] = 'edited title'
                        command({'id': 'live-edit', 'command': 'replay', 'sourceId': source['id'], 'messages': edited})
                        record = until(lambda event: event['type'] == 'request' and event['data']['status'] != 'running')['data']
                        response = original.result(timeout=12)
                        self.assertEqual(response.status_code, 200)
                        self.assertIn('hello', response.text)
                        self.assertEqual(record['id'], source['id'])
                        self.assertEqual(record['status'], 'completed', record['error'])
                        self.assertFalse(record['replayable'])
                        self.assertEqual(record['messages'][-1]['content'], 'edited title')
                        self.assertTrue(any('人工编辑重发终止' in attempt['reason'] for attempt in record['attempts']))
                        self.assertEqual({event['data']['id'] for event in seen if event['type'] == 'request'}, {source['id']})
                        self.assertEqual(display_messages(received[-1])[-1]['content'], 'edited title')

    def test_worker_interrupt_stops_retries_and_other_request_completes(self):
        from core.config import PROXY_API_KEY
        with tempfile.TemporaryDirectory() as directory, upstream_server() as (upstream_port, received):
            seed_service_data(Path(directory), upstream_port, retry_attempts=50)
            with self.live_worker(directory) as (port, command, until, seen), ThreadPoolExecutor(max_workers=1) as pool:
                body = {'model': 'openai-high', 'messages': [{'role': 'user', 'content': 'wait for edit'}]}
                headers = {'authorization': f'Bearer {PROXY_API_KEY}'}
                original = pool.submit(httpx.post, f'http://127.0.0.1:{port}/v1/chat/completions', headers=headers, json=body, timeout=12, trust_env=False)
                source = until(lambda event: event['type'] == 'request' and event['data'].get('replayable') and bool(event['data']['attempts']))['data']
                command({'id': 'stop-one', 'command': 'interrupt', 'requestId': source['id']})
                record = until(lambda event: event['type'] == 'request' and event['data']['status'] == 'interrupted')['data']
                response = original.result(timeout=12)
                self.assertEqual(response.status_code, 499)
                self.assertEqual(response.json()['error']['code'], 'request_interrupted')
                self.assertIn('手动中断', record['error'])
                count = len(received)
                command({'id': 'cannot-restart', 'command': 'replay', 'sourceId': source['id'], 'messages': source['messages']})
                result = until(lambda event: event['type'] == 'result' and event['id'] == 'cannot-restart')
                self.assertIn('结束', result['error'])
                self.assertEqual(len(received), count)
                followup = httpx.post(f'http://127.0.0.1:{port}/v1/chat/completions', headers=headers,
                                      json={'model': 'openai-high', 'messages': [{'role': 'user', 'content': 'another request'}]}, timeout=10, trust_env=False)
                self.assertEqual(followup.status_code, 200)

    def test_worker_interrupt_ends_original_stream_after_output_has_started(self):
        from core.config import PROXY_API_KEY
        with tempfile.TemporaryDirectory() as directory, upstream_server() as (upstream_port, received):
            seed_service_data(Path(directory), upstream_port)
            with self.live_worker(directory) as (port, command, until, seen), ThreadPoolExecutor(max_workers=1) as pool:
                original = pool.submit(httpx.post, f'http://127.0.0.1:{port}/v1/chat/completions',
                                       headers={'authorization': f'Bearer {PROXY_API_KEY}'},
                                       json={'model': 'openai-high', 'messages': [{'role': 'user', 'content': 'stream'}], 'stream': True}, timeout=12, trust_env=False)
                source = until(lambda event: event['type'] == 'request' and event['data']['status'] == 'running' and bool(event['data']['response']))['data']
                command({'id': 'stop-stream', 'command': 'interrupt', 'requestId': source['id']})
                record = until(lambda event: event['type'] == 'request' and event['data']['status'] == 'interrupted')['data']
                response = original.result(timeout=12)
                self.assertIn('hello', response.text)
                self.assertIn('request_interrupted', response.text)
                self.assertNotIn('[DONE]', response.text)
                self.assertEqual(record['id'], source['id'])

    def test_anthropic_live_replay_returns_to_original_client_and_preserves_protocol_headers(self):
        from core.config import PROXY_API_KEY
        with tempfile.TemporaryDirectory() as directory, upstream_server() as (upstream_port, received):
            seed_service_data(Path(directory), upstream_port, retry_attempts=50)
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
                body = {'model': 'claude-high', 'system': 'keep system', 'max_tokens': 100, 'messages': [{'role': 'user', 'content': 'wait for edit'}]}
                with ThreadPoolExecutor(max_workers=1) as pool:
                    original = pool.submit(httpx.post, f'http://127.0.0.1:{port}/v1/messages', headers={'x-api-key': PROXY_API_KEY, 'anthropic-version': '2023-06-01', 'anthropic-beta': 'test-beta'},
                                           json=body, timeout=10, trust_env=False)
                    source = until(lambda event: event['type'] == 'request' and event['data'].get('replayable') and len(event['data']['attempts']) >= 1)['data']
                    edited = copy.deepcopy(source['messages'])
                    edited[-1]['content'] = 'edited'
                    process.stdin.write(json.dumps({'id': 'anthropic-replay', 'command': 'replay', 'sourceId': source['id'], 'messages': edited}) + '\n')
                    process.stdin.flush()
                    result = until(lambda event: event['type'] == 'request' and event['data']['id'] == source['id'] and event['data']['status'] != 'running')['data']
                    response = original.result(timeout=10)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json()['content'][0]['text'], 'anthropic reply')
                self.assertEqual(result['id'], source['id'])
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

    def test_real_service_retry_stream_and_reject_replay_after_completion(self):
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
                self.assertFalse(source['replayable'])
                count = len(received)
                process.stdin.write(json.dumps({'id': 'replay-1', 'command': 'replay', 'sourceId': source['id'], 'messages': edited}) + '\n')
                process.stdin.flush()
                replay = until(lambda event: event['type'] == 'result' and event['id'] == 'replay-1')
                self.assertIn('结束', replay['error'])
                self.assertEqual(source['messages'][-1]['content'], 'original title')
                self.assertEqual(len(received), count)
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
