"""Permanent coverage for replacing an in-flight request on its original connection."""
import asyncio
import json
import unittest
from unittest.mock import AsyncMock, patch
from types import SimpleNamespace

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse

from desktop.monitor import RequestMonitor
from desktop.payloads import display_messages


class LiveEditTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.events = []
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.cancelled = asyncio.Event()
        self.received = []
        self.app = FastAPI()
        self.monitor = RequestMonitor(self.app, self.events.append)
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=self.monitor), base_url='http://local')
        self.requests = []

    async def asyncTearDown(self):
        for task in self.requests:
            if not task.done():
                task.cancel()
        await asyncio.gather(*self.requests, return_exceptions=True)
        await self.client.aclose()

    def route(self, operation):
        @self.app.post('/v1/chat/completions')
        async def endpoint(request: Request):
            request.state.audit_access_key_id = 'general'
            control = getattr(request.state, 'desktop_edit', None)
            if control is None:
                return await operation(request)
            return await control.run(operation, request)

    def start_request(self, content='original'):
        self.body = {'model': 'openai-high', 'messages': [{'role': 'system', 'content': 'keep'},
                                                       {'role': 'user', 'content': content}]}
        task = asyncio.create_task(self.client.post('/v1/chat/completions', json=self.body))
        self.requests.append(task)
        return task

    def source_id(self):
        return next(event['data']['id'] for event in self.events if event['type'] == 'request')

    async def replace(self, content='edited'):
        self.assertTrue(hasattr(self.monitor, 'replay'), 'Monitor must replace the active request, not create a detached request')
        messages = display_messages(self.body)
        messages[-1]['content'] = content
        return await self.monitor.replay(self.source_id(), messages)

    async def test_replacement_cancels_old_execution_and_returns_result_on_original_connection(self):
        async def operation(request):
            body = await request.json()
            self.received.append(body)
            if body['messages'][-1]['content'] == 'original':
                self.started.set()
                try:
                    await self.release.wait()
                finally:
                    self.cancelled.set()
            return JSONResponse({'choices': [{'message': {'content': body['messages'][-1]['content']}}]})
        self.route(operation)
        original = self.start_request()
        await asyncio.wait_for(self.started.wait(), 2)
        result = await self.replace()
        response = await asyncio.wait_for(original, 2)
        self.assertEqual(result['id'], self.source_id())
        self.assertTrue(self.cancelled.is_set())
        self.assertEqual(response.json()['choices'][0]['message']['content'], 'edited')
        self.assertEqual(self.received[-1]['messages'][0]['content'], 'keep')
        self.assertEqual(len([event for event in self.events if event['type'] == 'request']), 1)

    async def test_invalid_context_does_not_cancel_original(self):
        async def operation(request):
            await request.json()
            self.started.set()
            try:
                await self.release.wait()
            except asyncio.CancelledError:
                self.cancelled.set()
                raise
            return JSONResponse({'ok': True})
        self.route(operation)
        original = self.start_request()
        await asyncio.wait_for(self.started.wait(), 2)
        with self.assertRaisesRegex(ValueError, '用户消息'):
            await self.replace('')
        self.assertFalse(self.cancelled.is_set())
        self.release.set()
        self.assertEqual((await original).status_code, 200)

    async def test_second_replacement_is_rejected_while_first_is_stopping_old_attempts(self):
        async def operation(request):
            body = await request.json()
            if body['messages'][-1]['content'] == 'original':
                self.started.set()
                try:
                    await asyncio.Future()
                except asyncio.CancelledError:
                    self.cancelled.set()
                    await self.release.wait()
                    raise
            return JSONResponse({'ok': True})
        self.route(operation)
        original = self.start_request()
        await self.started.wait()
        first = asyncio.create_task(self.replace('first'))
        self.requests.append(first)
        await self.cancelled.wait()
        try:
            with self.assertRaisesRegex(ValueError, '正在|稍候'):
                await asyncio.wait_for(self.replace('second'), .2)
        finally:
            self.release.set()
            await first
            await original

    async def test_finished_request_cannot_be_replaced(self):
        async def operation(request):
            await request.json()
            return JSONResponse({'ok': True})
        self.route(operation)
        await self.start_request()
        with self.assertRaisesRegex(ValueError, '结束|不存在'):
            await self.replace()

    async def test_streaming_response_body_disables_replacement(self):
        async def operation(request):
            await request.json()
            async def chunks():
                yield b'data: {"choices":[{"delta":{"content":"old"}}]}\n\n'
                self.started.set()
                await self.release.wait()
                yield b'data: [DONE]\n\n'
            return StreamingResponse(chunks(), media_type='text/event-stream')
        self.route(operation)
        original = self.start_request()
        await asyncio.wait_for(self.started.wait(), 2)
        with self.assertRaisesRegex(ValueError, '输出|返回'):
            await self.replace()
        self.release.set()
        self.assertIn('old', (await original).text)

    async def test_replacement_resets_partial_internal_reply_and_preserves_attempts(self):
        from desktop.monitor import current_record
        async def operation(request):
            body = await request.json()
            record = current_record.get()
            if body['messages'][-1]['content'] == 'original':
                record.update(tokens=12, response='internal old reply', _selected='old')
                record['attempts'].append({'id': 'old', 'status': 'running', 'elapsed': 0, 'reason': '', '_started': record['_started']})
                request.state.audit_output_tokens = 12
                self.started.set()
                await self.release.wait()
            self.assertEqual(record['tokens'], 0)
            self.assertEqual(record['response'], '')
            self.assertNotIn('_selected', record)
            self.assertEqual(record['attempts'][0]['status'], 'interrupted')
            self.assertIn('人工编辑重发终止', record['attempts'][0]['reason'])
            return JSONResponse({'choices': [{'message': {'content': 'new reply'}}]})
        self.route(operation)
        original = self.start_request()
        await asyncio.wait_for(self.started.wait(), 2)
        await self.replace()
        self.assertIn('new reply', (await original).text)

    async def test_client_disconnect_cancels_upstream_and_rejects_replacement(self):
        async def operation(request):
            await request.json()
            self.started.set()
            try:
                await self.release.wait()
            finally:
                self.cancelled.set()
            return JSONResponse({'ok': True})
        self.route(operation)
        self.body = {'messages': [{'role': 'user', 'content': 'original'}]}
        inbound = asyncio.Queue()
        await inbound.put({'type': 'http.request', 'body': json.dumps(self.body).encode(), 'more_body': False})
        scope = {'type': 'http', 'asgi': {'version': '3.0'}, 'http_version': '1.1', 'method': 'POST',
                 'scheme': 'http', 'path': '/v1/chat/completions', 'query_string': b'', 'headers': [],
                 'server': ('local', 80), 'client': ('local', 1)}
        sent = []
        async def send(message):
            sent.append(message)
        task = asyncio.create_task(self.monitor(scope, inbound.get, send))
        self.requests.append(task)
        await asyncio.wait_for(self.started.wait(), 2)
        await inbound.put({'type': 'http.disconnect'})
        await asyncio.wait_for(self.cancelled.wait(), 2)
        with self.assertRaisesRegex(ValueError, '断开|结束|不存在'):
            await self.replace()
        await asyncio.gather(task, return_exceptions=True)

    async def test_interrupt_stops_current_request_and_leaves_other_request_running(self):
        active = {name: asyncio.Event() for name in ('one', 'two')}
        stopped = {name: asyncio.Event() for name in ('one', 'two')}
        async def operation(request):
            name = (await request.json())['messages'][-1]['content']
            active[name].set()
            try:
                await self.release.wait()
            except asyncio.CancelledError:
                stopped[name].set()
                raise
            return JSONResponse({'reply': name})
        self.route(operation)
        one = self.start_request('one')
        await asyncio.wait_for(active['one'].wait(), 2)
        one_id = self.source_id()
        two = self.start_request('two')
        await asyncio.wait_for(active['two'].wait(), 2)
        self.assertTrue(hasattr(self.monitor, 'interrupt'), 'The monitor must cancel only the selected request')
        await self.monitor.interrupt(one_id)
        response = await asyncio.wait_for(one, 2)
        self.assertEqual(response.status_code, 499)
        self.assertEqual(response.json()['error']['code'], 'request_interrupted')
        self.assertTrue(stopped['one'].is_set())
        self.assertFalse(stopped['two'].is_set())
        self.assertFalse(two.done())
        self.release.set()
        self.assertEqual((await two).json(), {'reply': 'two'})

    async def test_interrupt_after_stream_output_ends_stream_and_closes_upstream(self):
        async def operation(request):
            await request.json()
            async def chunks():
                try:
                    yield b'data: {"choices":[{"delta":{"content":"partial"}}]}\n\n'
                    self.started.set()
                    await self.release.wait()
                    yield b'data: [DONE]\n\n'
                finally:
                    self.cancelled.set()
            return StreamingResponse(chunks(), media_type='text/event-stream')
        self.route(operation)
        original = self.start_request()
        await asyncio.wait_for(self.started.wait(), 2)
        self.assertTrue(hasattr(self.monitor, 'interrupt'))
        await self.monitor.interrupt(self.source_id())
        response = await asyncio.wait_for(original, 2)
        self.assertTrue(self.cancelled.is_set())
        self.assertIn('partial', response.text)
        self.assertIn('request_interrupted', response.text)
        self.assertNotIn('[DONE]', response.text)

    async def test_interrupt_through_middleware_closes_real_upstream_and_preserves_other_stream(self):
        from core.forward import message

        active = {name: asyncio.Event() for name in ('one', 'two')}
        closed = {name: asyncio.Event() for name in ('one', 'two')}

        class UpstreamStream(httpx.AsyncByteStream):
            def __init__(stream, name):
                stream.name = name

            async def __aiter__(stream):
                yield b'data: {"choices":[{"delta":{"content":"partial"}}]}\n\n'
                active[stream.name].set()
                await self.release.wait()
                yield b'data: [DONE]\n\n'

            async def aclose(stream):
                await asyncio.sleep(0)
                closed[stream.name].set()

        def upstream(request):
            name = json.loads(request.content)['messages'][-1]['content']
            return httpx.Response(200, stream=UpstreamStream(name))

        @self.app.middleware('http')
        async def middleware(request, call_next):
            return await call_next(request)

        async def operation(request):
            payload = await request.json()
            request.state.audit_started_at = asyncio.get_running_loop().time()
            return await message.forward_message_stream(request, [payload], '/v1/chat/completions', [{
                'slot': 1, 'base_url': 'https://upstream.test', 'api_key': 'test', 'retry_attempts': 1,
            }])

        self.route(operation)
        async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
            with patch.object(message, 'get_http_client', return_value=client), \
                 patch('core.forward.http_client.record_usage', new_callable=AsyncMock):
                one = self.start_request('one')
                await asyncio.wait_for(active['one'].wait(), 2)
                one_id = self.source_id()
                two = self.start_request('two')
                await asyncio.wait_for(active['two'].wait(), 2)
                await asyncio.wait_for(self.monitor.interrupt(one_id), 2)
                self.assertTrue(closed['one'].is_set(), 'Manual interruption must await actual HTTP stream closure')
                self.assertFalse(closed['two'].is_set())
                self.assertFalse(two.done())
                self.assertIn('request_interrupted', (await one).text)
                self.release.set()
                self.assertIn('[DONE]', (await asyncio.wait_for(two, 2)).text)
                self.assertTrue(closed['two'].is_set())

    async def test_disconnect_after_complete_content_length_is_not_an_interruption(self):
        async def application(scope, receive, send):
            await receive()
            await send({'type': 'http.response.start', 'status': 200, 'headers': [(b'content-length', b'2')]})
            await send({'type': 'http.response.body', 'body': b'{}', 'more_body': True})
            self.started.set()
            await self.release.wait()
            await send({'type': 'http.response.body', 'body': b'', 'more_body': False})
        inbound = asyncio.Queue()
        await inbound.put({'type': 'http.request', 'body': b'{}'})
        async def send(message):
            pass
        scope = {'type': 'http', 'method': 'POST', 'path': '/v1/chat/completions', 'headers': []}
        monitor = RequestMonitor(application, self.events.append)
        task = asyncio.create_task(monitor(scope, inbound.get, send))
        self.requests.append(task)
        await asyncio.wait_for(self.started.wait(), 2)
        await inbound.put({'type': 'http.disconnect'})
        await asyncio.sleep(0)
        self.release.set()
        await task
        self.assertEqual(self.events[-1]['data']['status'], 'completed')

    async def test_disconnect_during_edit_waits_for_old_attempt_cleanup(self):
        cleanup_finished = asyncio.Event()
        async def operation(request):
            await request.json()
            self.started.set()
            try:
                await asyncio.Future()
            finally:
                self.cancelled.set()
                await self.release.wait()
                cleanup_finished.set()
        self.route(operation)
        self.body = {'messages': [{'role': 'user', 'content': 'original'}]}
        inbound = asyncio.Queue()
        await inbound.put({'type': 'http.request', 'body': json.dumps(self.body).encode(), 'more_body': False})
        async def send(message):
            pass
        scope = {'type': 'http', 'asgi': {'version': '3.0'}, 'http_version': '1.1', 'method': 'POST',
                 'scheme': 'http', 'path': '/v1/chat/completions', 'query_string': b'', 'headers': [],
                 'server': ('local', 80), 'client': ('local', 1)}
        original = asyncio.create_task(self.monitor(scope, inbound.get, send))
        self.requests.append(original)
        await self.started.wait()
        replacement = asyncio.create_task(self.replace())
        self.requests.append(replacement)
        await self.cancelled.wait()
        await inbound.put({'type': 'http.disconnect'})
        await asyncio.sleep(0)
        self.release.set()
        results = await asyncio.gather(original, replacement, return_exceptions=True)
        self.assertTrue(cleanup_finished.is_set(), 'A disconnect must not cancel old-attempt cleanup a second time')
        self.assertIsInstance(results[1], ValueError)


class StreamCancellationTests(unittest.IsolatedAsyncioTestCase):
    async def test_cancel_normal_race_during_loser_cleanup_still_cancels_parent(self):
        from core.forward import message
        winner_ready, loser_closing, finish_close = asyncio.Event(), asyncio.Event(), asyncio.Event()
        async def normal(request, payload, path, config):
            if config['slot'] == 1:
                await winner_ready.wait()
                return SimpleNamespace(model='x', slot=1, provider_id='p', base_url='https://upstream', response=httpx.Response(200)), None
            winner_ready.set()
            try:
                await asyncio.Future()
            finally:
                loser_closing.set()
                await finish_close.wait()
        request = SimpleNamespace(state=SimpleNamespace())
        with patch.object(message, '_message_single_normal_result', new=normal), patch.object(message, '_log_selected_provider'):
            task = asyncio.create_task(message._strategy_concurrent_normal(request, [{}, {}], '/v1/chat/completions', [{'slot': 1}, {'slot': 2}]))
            await asyncio.wait_for(loser_closing.wait(), 2)
            task.cancel()
            finish_close.set()
            result = (await asyncio.gather(task, return_exceptions=True))[0]
        self.assertIsInstance(result, asyncio.CancelledError, 'A race must not swallow cancellation and return the old winner')

    async def test_cancel_while_loser_is_closing_also_closes_winner(self):
        from core.forward import message
        winner_ready, loser_closing, finish_close = asyncio.Event(), asyncio.Event(), asyncio.Event()
        closed = []
        class Context:
            async def __aexit__(self, *args):
                closed.append(self)
        winner_cm = Context()
        async def open_stream(request, payload, path, config):
            if config['slot'] == 1:
                await winner_ready.wait()
                return message.StreamResult(winner_cm, object(), 200, 1, 'p', 'https://upstream', 'x')
            winner_ready.set()
            try:
                await asyncio.Future()
            finally:
                loser_closing.set()
                await finish_close.wait()
        request = SimpleNamespace(state=SimpleNamespace())
        with patch.object(message, '_message_single_stream_open', new=open_stream):
            task = asyncio.create_task(message._strategy_concurrent_stream(request, [{}, {}], '/v1/chat/completions', [{'slot': 1}, {'slot': 2}]))
            await asyncio.wait_for(loser_closing.wait(), 2)
            task.cancel()
            finish_close.set()
            results = await asyncio.gather(task, return_exceptions=True)
            self.assertIsInstance(results[0], asyncio.CancelledError)
        self.assertEqual(closed, [winner_cm])

    async def test_concurrent_stream_closes_completed_loser(self):
        from core.forward import message
        ready = asyncio.Event()
        entered = []
        closed = []

        class Context:
            async def __aexit__(self, *args):
                closed.append(self)

        contexts = [Context(), Context()]
        async def open_stream(request, payload, path, config):
            entered.append(config['slot'])
            if len(entered) == 2:
                ready.set()
            await ready.wait()
            return message.StreamResult(contexts[config['slot'] - 1], object(), 200, config['slot'], 'provider', 'https://upstream', 'model')

        request = SimpleNamespace(state=SimpleNamespace())
        with patch.object(message, '_message_single_stream_open', new=open_stream), \
             patch.object(message, 'stream_generator', side_effect=lambda cm, *args, **kwargs: cm):
            winner = await message._strategy_concurrent_stream(request, [{}, {}], '/v1/chat/completions', [{'slot': 1}, {'slot': 2}])
        self.assertEqual(closed, [next(cm for cm in contexts if cm is not winner)])

    async def test_cancel_before_first_output_closes_open_stream(self):
        from core.forward import base, message
        for module in (base, message):
            with self.subTest(module=module.__name__):
                started, closed = asyncio.Event(), asyncio.Event()

                class WaitingStream(httpx.AsyncByteStream):
                    def __init__(self, ready, done):
                        self.ready, self.done = ready, done

                    async def __aiter__(self):
                        self.ready.set()
                        await asyncio.Future()
                        yield b''

                    async def aclose(self):
                        self.done.set()

                async def upstream(request):
                    return httpx.Response(200, headers={'content-type': 'text/event-stream'}, stream=WaitingStream(started, closed))

                request = Request({'type': 'http', 'headers': [], 'state': {}})
                async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
                    with patch.object(module, 'get_http_client', return_value=client):
                        if module is base:
                            operation = base.forward_stream(request, {'model': 'x'}, '/v1/chat/completions', getter=lambda: ('https://upstream.test', 'key'))
                        else:
                            operation = message._message_single_stream_open(request, {'model': 'x'}, '/v1/messages',
                                                                            {'base_url': 'https://upstream.test', 'api_key': 'key', 'retry_attempts': 1})
                        task = asyncio.create_task(operation)
                        await asyncio.wait_for(started.wait(), 2)
                        task.cancel()
                        await asyncio.gather(task, return_exceptions=True)
                        self.assertTrue(closed.is_set(), 'Cancelling prefetch must close its upstream HTTP stream')


class ImageCancellationTests(unittest.IsolatedAsyncioTestCase):
    async def test_cancelling_one_image_waiter_does_not_cancel_other_waiters(self):
        from core.forward import image
        state = image.ImageTaskState('shared-image', asyncio.get_running_loop().create_future())
        request = SimpleNamespace(state=SimpleNamespace())
        first = asyncio.create_task(image._image_task_response(request, state))
        second = asyncio.create_task(image._image_task_response(request, state))
        await asyncio.sleep(0)
        first.cancel()
        await asyncio.gather(first, return_exceptions=True)
        try:
            self.assertFalse(state.future.cancelled(), 'A waiter must not cancel a shared upstream result')
            state.future.set_result((200, b'image response', 'application/json'))
            self.assertEqual((await second).body, b'image response')
        finally:
            second.cancel()
            await asyncio.gather(second, return_exceptions=True)

    async def test_cancelling_image_owner_finishes_shared_result_instead_of_leaving_it_pending(self):
        from core.forward import image
        started = asyncio.Event()
        async def upstream(*args, **kwargs):
            started.set()
            await asyncio.Future()
        state = image.ImageTaskState('owner-image', asyncio.get_running_loop().create_future())
        with patch.object(image, '_try_dual_configs', new=upstream):
            task = asyncio.create_task(image._forward_dual_image_normal(SimpleNamespace(), {'task_id': 'owner-image'}, '/v1/images/generations', [], state=state))
            await started.wait()
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        self.assertTrue(state.future.done(), 'Cancelling the owner must resolve waiting callers')
        self.assertEqual(state.future.exception().status_code, 499)


if __name__ == '__main__':
    unittest.main()
