"""Regression coverage for bounded desktop stream traffic and detail rendering."""
import json
import os
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

import httpx

from desktop.monitor import RequestMonitor
from desktop.events import RequestPublisher, merge_update


class StreamTrafficTests(unittest.IsolatedAsyncioTestCase):
    def test_reply_suffixes_preserve_unicode_reset_and_attempt_mutations(self):
        record = {'id': 'one', 'messages': [{'role': 'user', 'content': '原文'}], 'response': '',
                  'attempts': [{'id': 'a', 'status': 'running', '_started': 1}]}
        publisher = RequestPublisher()
        reconstructed = publisher.update(record)['data']
        for reply in ['你好😀', '你好😀继续', '重试后的回复🚀', '重试后的回复🚀完成']:
            record['response'] = reply
            update = publisher.update(record)['data']
            self.assertNotIn('messages', update)
            merge_update(reconstructed, update)
            self.assertEqual(reconstructed['response'], reply)
        record['attempts'][0]['status'] = 'completed'
        merge_update(reconstructed, publisher.update(record)['data'])
        self.assertEqual(reconstructed['attempts'][0]['status'], 'completed')
        self.assertNotIn('_started', reconstructed['attempts'][0])
        self.assertIsNone(publisher.update(record))

    async def test_stream_updates_do_not_resend_prompt_and_can_reconstruct_record(self):
        events = []
        prompt = '长上下文' * 32768
        chunks = [b'data: {"choices":[{"delta":{"content":"hello "}}]}\n\n'] * 80

        async def application(scope, receive, send):
            while (await receive()).get('more_body'):
                pass
            scope['state']['audit_access_key_id'] = 'general'
            await send({'type': 'http.response.start', 'status': 200,
                        'headers': [(b'content-type', b'text/event-stream')]})
            for chunk in chunks:
                await send({'type': 'http.response.body', 'body': chunk, 'more_body': True})
            await send({'type': 'http.response.body', 'body': b'data: [DONE]\n\n'})

        clock = iter(i * .06 for i in range(1000))
        with patch('desktop.monitor.time.perf_counter', side_effect=lambda: next(clock)):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=RequestMonitor(application, events.append)), base_url='http://local') as client:
                response = await client.post('/v1/chat/completions', json={
                    'model': 'x', 'messages': [{'role': 'system', 'content': prompt}, {'role': 'user', 'content': '标题'}]})
        self.assertEqual(response.content, b''.join(chunks) + b'data: [DONE]\n\n')
        wire = sum(len(json.dumps(event, ensure_ascii=False).encode()) for event in events)
        self.assertLess(wire, len(prompt.encode()) * 4, 'Streaming must not resend the prompt on every update')
        record = {}
        for event in events:
            if event['type'] == 'request':
                record = event['data']
            elif event['type'] == 'request-update':
                merge_update(record, event['data'])
        self.assertEqual(record['response'], 'hello ' * 80)
        self.assertEqual(record['messages'][0]['content'], prompt)
        self.assertEqual(record['status'], 'completed')
        self.assertGreater(record['startedAt'], 0)
        self.assertFalse(record['replayable'], 'A completed request cannot be edited and resent')


try:
    os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
    os.environ.setdefault('QTWEBENGINE_CHROMIUM_FLAGS', '--disable-gpu')
    from PySide6.QtCore import QEventLoop, QObject, QTimer, QUrl
    from PySide6.QtWidgets import QApplication
    from PySide6.QtWebEngineCore import QWebEngineProfile, QWebEnginePage
    from PySide6.QtWebEngineWidgets import QWebEngineView
except ImportError:
    QWebEngineView = None


@unittest.skipIf(QWebEngineView is None, 'Install requirements-desktop.txt for WebEngine regression tests')
class ControllerFeedTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def wait_for(self, condition):
        deadline = time.monotonic() + 10
        while not condition() and time.monotonic() < deadline:
            loop = QEventLoop()
            QTimer.singleShot(10, loop.quit)
            loop.exec()
        self.assertTrue(condition(), 'History operation did not finish')

    def test_clear_history_keeps_gui_and_live_feed_responsive_during_database_lock(self):
        import sqlite3
        from desktop.controller import ServiceController
        from desktop.window import Bridge
        with tempfile.TemporaryDirectory() as directory:
            controller = ServiceController(directory, host='127.0.0.1', port=1)
            controller.configure_history({'enabled': True, 'value': 1, 'unit': 'days'})
            controller.receive_record({'id': 'old', 'status': 'running', 'response': ''})
            window = QObject()
            window.controller = controller
            bridge = Bridge(window)
            replies, ticks = [], []
            bridge.reply.connect(lambda value: replies.append(json.loads(value)))
            locked, release = threading.Event(), threading.Event()

            def hold_database():
                db = sqlite3.connect(controller.store.path)
                try:
                    db.execute('BEGIN IMMEDIATE')
                    locked.set()
                    release.wait(5)
                    db.rollback()
                finally:
                    db.close()

            lock_thread = threading.Thread(target=hold_database)
            lock_thread.start()
            self.assertTrue(locked.wait(5))
            # Safety release also makes this regression fail promptly with the old code.
            safety = threading.Timer(1, release.set)
            safety.start()
            heartbeat = QTimer()
            heartbeat.setInterval(10)
            heartbeat.timeout.connect(lambda: ticks.append(time.perf_counter()))
            heartbeat.start()
            try:
                started = time.perf_counter()
                bridge.invoke(json.dumps({'id': 'clear', 'method': 'history.clear'}))
                dispatch = time.perf_counter() - started
                self.assertLess(dispatch, .1, 'Database deletion must not run on the GUI thread')
                self.assertFalse(replies)
                bridge.invoke(json.dumps({'id': 'duplicate', 'method': 'history.clear'}))
                self.assertTrue(next(item for item in replies if item['id'] == 'duplicate')['error'])
                started = time.perf_counter()
                controller.receive_record({'id': 'old', 'status': 'completed', 'response': 'old done'})
                controller.receive_record({'id': 'new', 'status': 'running', 'response': 'first'})
                controller.receive_record({'id': 'new', 'status': 'completed', 'response': 'new done'})
                controller.expire_history()
                bridge.invoke(json.dumps({'id': 'load', 'method': 'history.load'}))
                self.assertLess(time.perf_counter() - started, .1, 'Concurrent history work must not wait for the delete lock')
                self.wait_for(lambda: len(ticks) >= 5)
                self.assertFalse(any(item['id'] == 'clear' for item in replies))
                release.set()
                self.wait_for(lambda: any(item['id'] == 'load' for item in replies))
                result = next(item for item in replies if item['id'] == 'clear')
                self.assertEqual(result['error'], '')
                self.assertEqual(result['data']['deletedCount'], 1)
                loaded = next(item for item in replies if item['id'] == 'load')['data']['records']
                self.assertEqual([item['id'] for item in loaded], ['new'])
                self.assertEqual(controller.store.find('new')['response'], 'new done')
                self.assertEqual(set(controller.records), {'old', 'new'})
                print(f'\nLocked history clear: dispatch {dispatch * 1000:.1f} ms, GUI heartbeats {len(ticks)}', flush=True)
            finally:
                release.set()
                safety.cancel()
                lock_thread.join(5)
                heartbeat.stop()
                controller.deleteLater()
                self.app.processEvents()

    def test_clear_all_history_keeps_live_requests_without_saving_them_again(self):
        from desktop.controller import ServiceController
        from desktop.window import Bridge
        with tempfile.TemporaryDirectory() as directory:
            controller = ServiceController(directory, host='127.0.0.1', port=1)
            config = {'enabled': True, 'value': 1, 'unit': 'days'}
            controller.configure_history(config)
            records = {key: {'id': key, 'status': 'running', 'response': '', 'messages': []}
                       for key in ['one', 'two']}
            for record in records.values():
                controller.receive_record(record)
            controller.store.capture({'id': 'archive-only', 'status': 'completed'})
            window = QObject()
            window.controller = controller
            bridge = Bridge(window)
            replies = []
            bridge.reply.connect(lambda value: replies.append(json.loads(value)))
            bridge.invoke(json.dumps({'id': 'clear-command', 'method': 'history.clear'}))
            self.wait_for(lambda: bool(replies))
            self.assertEqual(replies[0]['id'], 'clear-command')
            self.assertEqual(replies[0]['error'], '')
            result = replies[0]['data']
            self.assertEqual(result, {'config': config, 'records': [], 'deletedCount': 3})
            self.assertEqual(set(controller.records), {'one', 'two'})
            self.assertEqual(controller.tracked, {})
            self.assertEqual(controller.saved_at, {})
            for record in records.values():
                controller.receive_record({**record, 'status': 'completed', 'response': 'done'})
            self.assertEqual(controller.store.load()['records'], [])
            controller.receive_record({**records['one'], 'id': 'new-request'})
            self.assertEqual([record['id'] for record in controller.store.load()['records']], ['new-request'])
            controller.deleteLater()
            self.app.processEvents()

    def test_failed_history_clear_preserves_tracking_and_can_be_retried(self):
        from desktop.controller import ServiceController
        with tempfile.TemporaryDirectory() as directory:
            controller = ServiceController(directory, host='127.0.0.1', port=1)
            controller.configure_history({'enabled': True, 'value': 1, 'unit': 'days'})
            controller.receive_record({'id': 'one', 'status': 'running', 'response': '', 'messages': []})
            saved_at = dict(controller.saved_at)
            replies = []
            controller.command_result.connect(lambda request_id, data, error: replies.append((request_id, json.loads(data), error)))
            with patch.object(controller.store, 'clear', side_effect=OSError('database unavailable'), create=True):
                controller.clear_history('failed')
                self.wait_for(lambda: bool(replies))
            self.assertEqual(replies[0], ('failed', None, 'database unavailable'))
            self.assertIn('one', controller.tracked)
            self.assertEqual(controller.saved_at, saved_at)
            self.assertEqual(len(controller.store.load()['records']), 1)
            controller.clear_history('retry')
            self.wait_for(lambda: len(replies) == 2)
            self.assertEqual(replies[1][1]['deletedCount'], 1)
            controller.deleteLater()
            self.app.processEvents()

    def test_failed_background_clear_preserves_updates_and_new_requests(self):
        from desktop.controller import ServiceController
        with tempfile.TemporaryDirectory() as directory:
            controller = ServiceController(directory, host='127.0.0.1', port=1)
            controller.configure_history({'enabled': True, 'value': 1, 'unit': 'days'})
            controller.receive_record({'id': 'old', 'status': 'running', 'response': ''})
            replies, started, release = [], threading.Event(), threading.Event()
            controller.command_result.connect(lambda request_id, data, error: replies.append((request_id, json.loads(data), error)))

            def fail_clear():
                started.set()
                release.wait(5)
                raise OSError('delete failed')

            try:
                with patch.object(controller.store, 'clear', side_effect=fail_clear):
                    controller.clear_history('failed')
                    self.wait_for(started.is_set)
                    controller.receive_record({'id': 'old', 'status': 'completed', 'response': 'old final'})
                    controller.receive_record({'id': 'new', 'status': 'running', 'response': 'first'})
                    controller.receive_record({'id': 'new', 'status': 'completed', 'response': 'new final'})
                    release.set()
                    self.wait_for(lambda: bool(replies))
                self.assertEqual(replies[0], ('failed', None, 'delete failed'))
                self.assertEqual(controller.store.find('old')['response'], 'old final')
                self.assertEqual(controller.store.find('new')['response'], 'new final')
                self.assertEqual(set(controller.tracked), {'old', 'new'})
                controller.clear_history('retry')
                self.wait_for(lambda: len(replies) == 2)
                self.assertEqual(replies[1][1]['deletedCount'], 2)
                self.assertEqual(controller.store.load()['records'], [])
            finally:
                release.set()
                self.wait_for(lambda: controller.history_clear is None)
                controller.deleteLater()
                self.app.processEvents()

    def test_deleted_active_history_is_not_saved_again_by_stream_updates(self):
        from desktop.controller import ServiceController
        with tempfile.TemporaryDirectory() as directory:
            controller = ServiceController(directory, host='127.0.0.1', port=1)
            controller.configure_history({'enabled': True, 'value': 1, 'unit': 'days'})
            records = {key: {'id': key, 'status': 'running', 'response': '', 'messages': [],
                             'rawBody': {'secret': True}, 'accessKeyId': 'private'} for key in ['one', 'two', 'other']}
            for record in records.values():
                controller.receive_record(record)
            result = controller.delete_history({'ids': ['one', 'two']})
            self.assertEqual(result['deletedCount'], 2)
            self.assertEqual([record['id'] for record in result['records']], ['other'])
            self.assertNotIn('rawBody', result['records'][0]['snapshot'])
            self.assertNotIn('accessKeyId', result['records'][0]['snapshot'])
            self.assertEqual(set(controller.records), {'one', 'two', 'other'})
            for key in ['one', 'two']:
                controller.receive_record({**records[key], 'status': 'completed', 'response': 'done'})
            self.assertEqual([record['id'] for record in controller.store.load()['records']], ['other'])
            controller.receive_record({**records['one'], 'id': 'new-request'})
            self.assertEqual({record['id'] for record in controller.store.load()['records']}, {'other', 'new-request'})
            controller.deleteLater()
            self.app.processEvents()

    def test_failed_history_delete_preserves_tracking_and_saved_records(self):
        from desktop.controller import ServiceController
        with tempfile.TemporaryDirectory() as directory:
            controller = ServiceController(directory, host='127.0.0.1', port=1)
            controller.configure_history({'enabled': True, 'value': 1, 'unit': 'days'})
            controller.receive_record({'id': 'one', 'status': 'running', 'response': '', 'messages': []})
            with patch.object(controller.store, 'delete', side_effect=OSError('database unavailable')):
                with self.assertRaises(OSError):
                    controller.delete_history({'ids': ['one']})
            self.assertIn('one', controller.tracked)
            self.assertEqual(len(controller.store.load()['records']), 1)
            controller.deleteLater()
            self.app.processEvents()

    def test_controller_coalesces_updates_keeps_final_state_and_excludes_private_body(self):
        from desktop.controller import ServiceController
        with tempfile.TemporaryDirectory() as directory:
            controller = ServiceController(directory, host='127.0.0.1', port=1)
            events = []
            controller.event.connect(lambda value: events.append(json.loads(value)))
            record = {'id': 'one', 'status': 'running', 'response': '', 'messages': [],
                      'rawBody': {'messages': ['private']}, 'accessKeyId': 'private'}
            controller.receive_record(record)
            controller.flush_records()
            self.assertNotIn('rawBody', events[0]['data'])
            self.assertNotIn('accessKeyId', events[0]['data'])
            first_order = events[0]['data']['updateSequence']
            for i in range(100):
                controller.receive_record({**record, 'response': '你好😀' * i, 'tokens': i})
            self.assertEqual(len(events), 1)
            controller.flush_records()
            self.assertEqual(len(events), 2)
            self.assertEqual(events[1]['type'], 'request-update')
            self.assertEqual(events[1]['data']['tokens'], 99)
            self.assertGreater(events[1]['data']['updateSequence'], first_order)
            record.update(status='completed', response='完整回复')
            controller.receive_record(record)
            controller.flush_records()
            self.assertEqual(events[-1]['data']['status'], 'completed')
            controller.deleteLater()
            self.app.processEvents()

    def test_evicted_request_is_not_republished_after_pending_batch(self):
        from desktop.controller import ServiceController
        with tempfile.TemporaryDirectory() as directory:
            controller = ServiceController(directory, host='127.0.0.1', port=1)
            for i in range(201):
                controller.receive_record({'id': str(i), 'status': 'running', 'response': ''})
            controller.receive_record({'id': '0', 'status': 'completed', 'response': 'done'})
            self.assertNotIn('0', controller.records)
            self.assertNotIn('0', controller.pending_records)
            controller.deleteLater()
            self.app.processEvents()

    def test_worker_crash_interrupts_attempts_and_captures_final_elapsed(self):
        from desktop.controller import ServiceController
        from PySide6.QtCore import QProcess
        with tempfile.TemporaryDirectory() as directory:
            controller = ServiceController(directory, host='127.0.0.1', port=1)
            record = {'id': 'crash', 'status': 'running', 'elapsed': 7, 'startedAt': 100000,
                      'attempts': [{'id': 'active', 'status': 'running', 'elapsed': 2, 'startedAt': 105000},
                                   {'id': 'done', 'status': 'failed', 'elapsed': 1.234}]}
            controller.receive_record(record)
            with patch('desktop.controller.milliseconds', return_value=110000):
                controller.finished(1, QProcess.ExitStatus.CrashExit)
            self.assertEqual(record['status'], 'interrupted')
            self.assertEqual(record['elapsed'], 10)
            self.assertEqual(record['attempts'][0]['status'], 'interrupted')
            self.assertEqual(record['attempts'][0]['elapsed'], 5)
            self.assertIn('中断', record['attempts'][0]['reason'])
            self.assertEqual(record['attempts'][1], {'id': 'done', 'status': 'failed', 'elapsed': 1.234})
            controller.deleteLater()
            self.app.processEvents()


@unittest.skipIf(QWebEngineView is None, 'Install requirements-desktop.txt for WebEngine regression tests')
class DesktopRenderingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.view = QWebEngineView()
        self.profile = QWebEngineProfile(self.view)
        self.page = QWebEnginePage(self.profile, self.view)
        self.view.setPage(self.page)
        self.view.resize(1120, 780)
        self.view.show()
        root = Path(__file__).resolve().parents[1] / 'desktop' / 'web'
        html = (root / 'index.html').read_text(encoding='utf-8')
        fixture = '''<script>
        window.testCopies=[];window.testCommands=[];window.testInterrupts=[];window.testHistory=[];window.testDeletes=[];window.testDeleteFailure=false;window.testHistoryDetailCalls=[];
        window.testClears=0;window.testHoldClear=false;
        window.testClockOffset=0;
        const realNow=performance.now.bind(performance);performance.now=()=>realNow()+testClockOffset;
        const realInterval=window.setInterval;window.setInterval=(fn,ms)=>{if(ms===1000){window.testTick=fn;window.testClockPeriod=ms;return 0;}return realInterval(fn,ms);};
        const info={service:'running',healthy:true,address:'http://local',listenAddress:'local:8888',uptime:1,pid:1};
        window.Native={on(fn){window.testEmit=fn;},async call(method,payload){
          if(method==='snapshot')return {service:info,requests:[],logs:[],trayEnabled:true};
          if(method==='history.load')return {config:{enabled:false,value:7,unit:'days'},records:structuredClone(testHistory)};
          if(method==='history.detail'){
            testHistoryDetailCalls.push(payload.id);const record=testHistory.find(item=>item.id===payload.id);
            return record?{...structuredClone(record),summary:false,snapshot:structuredClone(record.fullSnapshot||record.snapshot)}:null;
          }
          if(method==='history.delete'){
            testDeletes.push(payload.ids);
            if(testDeleteFailure)throw new Error('test delete failed');
            const before=testHistory.length;testHistory=testHistory.filter(record=>!payload.ids.includes(record.id));
            return {config:{enabled:false,value:7,unit:'days'},records:structuredClone(testHistory),deletedCount:before-testHistory.length};
          }
          if(method==='history.clear'){
            testClears++;
            if(testDeleteFailure)throw new Error('test clear failed');
            if(testHoldClear)await new Promise(resolve=>{window.testReleaseClear=resolve;});
            const deletedCount=testHistory.length;testHistory=[];
            return {config:{enabled:false,value:7,unit:'days'},records:[],deletedCount};
          }
          if(method==='copy')testCopies.push(payload.text);
          if(method==='replay'){testCommands.push(payload);return {id:payload.sourceId};}
          if(method==='interrupt'){testInterrupts.push(payload);return {id:payload.requestId};}
        }};
        window.makeRecord=(id='test')=>({id,model:'x',actualModel:'y',provider:'test',baseUrl:'https://test',keyName:'test',keyMasked:'masked',
          status:'running',tokens:0,elapsed:0,retries:0,messages:[],response:'',attempts:[],error:'',replayable:true});
        window.mutationStats={unrelated:0};new MutationObserver(items=>{for(const m of items){const row=m.target.closest?.('.request-item')||m.target.parentElement?.closest('.request-item');if(row&&row.dataset.id!=='0')mutationStats.unrelated++;}}).observe(document,{subtree:true,childList:true,characterData:true});
        </script>'''
        html = html.replace('<script src="native.js"></script>', fixture)
        self.page.setHtml(html, QUrl.fromLocalFile(str(root / 'index.html')))
        self.until('Boolean(window.testEmit)')
        self.wait(100)

    def tearDown(self):
        self.view.close()
        self.page.deleteLater()
        self.profile.deleteLater()
        self.view.deleteLater()
        self.app.processEvents()

    def js(self, code):
        result = []
        loop = QEventLoop()
        self.page.runJavaScript(code, lambda value: (result.append(value), loop.quit()))
        QTimer.singleShot(10000, loop.quit)
        loop.exec()
        self.assertTrue(result, 'WebEngine JavaScript did not respond')
        return result[0]

    def wait(self, milliseconds):
        loop = QEventLoop()
        QTimer.singleShot(milliseconds, loop.quit)
        loop.exec()

    def until(self, condition):
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if self.js(condition):
                return
            self.wait(20)
        self.fail('Timed out: ' + condition)

    def test_browser_context_menu_is_suppressed(self):
        self.assertTrue(self.js('''(()=>{const event=new MouseEvent('contextmenu',{bubbles:true,cancelable:true});
          return !document.body.dispatchEvent(event)&&event.defaultPrevented;})()'''))

    def test_history_summaries_load_full_context_only_when_detail_is_opened(self):
        self.js('''const now=Date.now(),full={...makeRecord('summary'),status:'completed',messages:[
          {role:'system',content:'full system context'},{role:'user',content:'the title'},{role:'assistant',content:'full prior reply'}],response:'full answer'};
          testHistory.push({id:'summary',capturedAt:now,savedAt:now,expiresAt:now+60000,summary:true,
          snapshot:{...full,messages:[full.messages[1]],response:undefined},fullSnapshot:full});
          document.querySelector('[data-nav="historyPage"]').click();''')
        self.until('Boolean(document.querySelector(".history-open"))')
        self.assertEqual(self.js('testHistoryDetailCalls.length'), 0)
        self.js('document.querySelector(".history-open").click()')
        self.until('document.getElementById("requestDetailDialog").open')
        self.assertEqual(self.js('document.querySelectorAll(".context-message").length'), 3)
        self.assertEqual(self.js('document.getElementById("detailReply").textContent'), 'full answer')
        self.assertEqual(json.loads(self.js('JSON.stringify(testHistoryDetailCalls)')), ['summary'])

    def test_delete_history_group_confirms_all_members_and_keeps_live_monitor(self):
        self.js('''const now=Date.now();for(const id of ['one','two','other']){
          const record={...makeRecord(id),messages:[{role:'user',content:id==='other'?'different':'same'}]};
          testEmit({type:'request',data:record});testHistory.push({id,capturedAt:now,savedAt:now,expiresAt:now+60000,snapshot:record});
          }document.querySelector('[data-nav="historyPage"]').click();''')
        self.until('Boolean(document.querySelector("#historyRows .request-group-header .history-delete"))')
        self.js('document.querySelector("#historyRows .request-group-header .history-delete").click()')
        self.assertTrue(self.js('document.getElementById("historyDeleteDialog").open'))
        self.assertEqual(self.js('testDeletes.length'), 0)
        self.assertTrue(self.js('document.getElementById("historyDeleteDescription").textContent.includes("2")'))
        self.js('document.getElementById("cancelHistoryDelete").click()')
        self.assertEqual(self.js('testHistory.length'), 3)
        self.js('document.querySelector("#historyRows .request-group-header .history-delete").click();document.getElementById("acceptHistoryDelete").click()')
        self.until('!document.getElementById("historyDeleteDialog").open')
        self.assertEqual(set(json.loads(self.js('JSON.stringify(testDeletes[0])'))), {'one', 'two'})
        self.assertEqual(self.js('testHistory.length'), 1)
        self.assertEqual(self.js('document.querySelector("#historyRows .history-item").dataset.id'), 'other')
        self.assertFalse(self.js('document.getElementById("requestDetailDialog").open'))
        self.js('document.querySelector("[data-nav=requests]").click()')
        self.assertEqual(self.js('document.querySelectorAll("#requestRows .request-group").length'), 1)
        self.assertEqual(self.js('document.querySelectorAll("#requestRows .history-delete").length'), 0)

    def test_single_history_delete_failure_preserves_card_and_supports_retry(self):
        self.js('''const now=Date.now();testHistory.push({id:'one',capturedAt:now,savedAt:now,expiresAt:now+60000,
          snapshot:{...makeRecord('one'),status:'completed'}});testDeleteFailure=true;
          document.querySelector('[data-nav="historyPage"]').click();''')
        self.until('Boolean(document.querySelector("#historyRows .history-delete"))')
        self.js('document.querySelector("#historyRows .history-delete").click();document.getElementById("acceptHistoryDelete").click()')
        self.until('!document.getElementById("historyDeleteError").hidden')
        self.assertEqual(self.js('testHistory.length'), 1)
        self.assertTrue(self.js('document.getElementById("historyDeleteDialog").open'))
        self.assertFalse(self.js('document.getElementById("acceptHistoryDelete").disabled'))
        self.js('testDeleteFailure=false;document.getElementById("acceptHistoryDelete").click()')
        self.until('!document.getElementById("historyDeleteDialog").open')
        self.assertEqual(self.js('document.querySelectorAll("#historyRows .history-item").length'), 0)
        self.until('document.activeElement.id === "historySearch"')

    def test_clear_all_history_confirms_then_clears_search_hidden_records_and_keeps_monitor(self):
        self.assertTrue(self.js('Boolean(document.getElementById("clearHistory"))'))
        self.assertTrue(self.js('document.getElementById("clearHistory").disabled'))
        self.js('''const now=Date.now();for(const [id,status,title] of [
          ['one','running','match running'],['two','completed','match complete'],['other','failed','different']]){
          const record={...makeRecord(id),status,messages:[{role:'user',content:title}]};
          testEmit({type:'request',data:record});testHistory.push({id,capturedAt:now,savedAt:now,expiresAt:now+60000,snapshot:record});
          }document.querySelector('[data-nav="historyPage"]').click();''')
        self.until('!document.getElementById("clearHistory").disabled')
        self.js('''const search=document.getElementById('historySearch');search.value='match';search.dispatchEvent(new Event('input'));
          document.getElementById('clearHistory').click();''')
        self.assertEqual(self.js('document.getElementById("historyDeleteTitle").textContent'), '清空全部历史请求？')
        self.assertTrue(self.js('document.getElementById("historyDeleteDescription").textContent.includes("3")'))
        self.assertEqual(self.js('testClears'), 0)
        self.js('''window.testClearCanceled=false;document.getElementById('historyDeleteDialog').addEventListener('close',()=>{testClearCanceled=true;},{once:true});
          document.getElementById('cancelHistoryDelete').click();''')
        self.until('testClearCanceled')
        self.assertEqual(self.js('testHistory.length'), 3)
        self.js('''const unmatchedSearch=document.getElementById('historySearch');unmatchedSearch.value='no matches';unmatchedSearch.dispatchEvent(new Event('input'));
          document.getElementById('clearHistory').click();
          testHistory.push({id:'arrived-later',capturedAt:now,savedAt:now,expiresAt:now+60000,snapshot:makeRecord('arrived-later')});
          document.getElementById('acceptHistoryDelete').click();''')
        self.until('!document.getElementById("historyDeleteDialog").open')
        self.assertEqual(self.js('testClears'), 1)
        self.assertEqual(self.js('testHistory.length'), 0)
        self.assertEqual(self.js('testDeletes.length'), 0)
        self.assertEqual(self.js('document.querySelectorAll("#historyRows .history-item").length'), 0)
        self.assertTrue(self.js('document.getElementById("clearHistory").disabled'))
        self.assertIn('4', self.js('document.getElementById("toastText").textContent'))
        self.js('document.querySelector("[data-nav=requests]").click()')
        self.until('document.querySelectorAll("#requestRows .request-item,#finishedRequestRows .request-item").length === 3')
        self.assertEqual(self.js('testInterrupts.length'), 0)

    def test_clear_all_history_failure_supports_retry_and_blocks_duplicate_submissions(self):
        self.assertTrue(self.js('Boolean(document.getElementById("clearHistory"))'))
        self.js('''const now=Date.now();testHistory.push({id:'one',capturedAt:now,savedAt:now,expiresAt:now+60000,
          snapshot:{...makeRecord('one'),status:'completed'}});testDeleteFailure=true;
          document.querySelector('[data-nav="historyPage"]').click();''')
        self.until('!document.getElementById("clearHistory").disabled')
        self.js('document.getElementById("clearHistory").click();document.getElementById("acceptHistoryDelete").click()')
        self.until('!document.getElementById("historyDeleteError").hidden')
        self.assertEqual(self.js('testHistory.length'), 1)
        self.assertTrue(self.js('document.getElementById("historyDeleteDialog").open'))
        self.js('''testDeleteFailure=false;testHoldClear=true;document.getElementById('acceptHistoryDelete').click();
          document.getElementById('acceptHistoryDelete').click();''')
        self.until('Boolean(window.testReleaseClear)')
        self.assertEqual(self.js('testClears'), 2)
        self.assertTrue(self.js('document.getElementById("acceptHistoryDelete").disabled'))
        self.assertTrue(self.js('document.getElementById("cancelHistoryDelete").disabled'))
        self.assertTrue(self.js('document.getElementById("clearHistory").disabled'))
        self.js('testReleaseClear()')
        self.until('!document.getElementById("historyDeleteDialog").open')
        self.assertEqual(self.js('testHistory.length'), 0)

    def test_bulk_history_clear_does_not_repaint_old_rows_and_removes_them_together(self):
        self.js('''const now=Date.now();for(let i=0;i<1500;i++)testHistory.push({
          id:String(i),capturedAt:now,savedAt:now,expiresAt:now+60000,
          snapshot:{...makeRecord(String(i)),status:'completed',messages:[{role:'user',content:'history '+i}]}});
          document.querySelector('[data-nav="historyPage"]').click();''')
        self.until('document.querySelectorAll("#historyRows .history-item").length===1500')
        self.js('''window.historyMutations=[];
          window.historyObserver=new MutationObserver(items=>historyMutations.push(...items));
          historyObserver.observe(document.getElementById('historyRows'),{subtree:true,childList:true,attributes:true,
            attributeFilter:['title','datetime','aria-label','aria-expanded']});
          testHoldClear=true;document.getElementById('clearHistory').click();
          performance.mark('clear-start');document.getElementById('acceptHistoryDelete').click();performance.mark('clear-dispatched');''')
        self.until('Boolean(window.testReleaseClear)')
        dispatch = self.js('performance.measure("clear-dispatch","clear-start","clear-dispatched").duration')
        self.assertLess(dispatch, 100, 'Submitting clear must not force layout of the background list')
        self.assertEqual(self.js('historyMutations.length'), 0, 'Busy state must not render the entire old list again')
        self.js('historyMutations=[];performance.mark("clear-finish-start");testReleaseClear()')
        self.until('!document.getElementById("historyDeleteDialog").open')
        self.assertEqual(self.js('document.getElementById("historyRows").childElementCount'), 0)
        self.assertEqual(self.js('historyMutations.filter(item=>item.type==="childList").length'), 1,
                         'Clearing must remove the list in one operation')
        print(f'\nDesktop history clear (1500 cards): dispatch {dispatch:.1f} ms', flush=True)

    def test_collapsed_context_and_editors_load_text_only_when_expanded(self):
        self.js('''window.large=makeRecord();large.messages=Array.from({length:600},(_,i)=>({role:i%2?'user':'assistant',content:'message-'+i+' '+ '上下文内容'.repeat(800)}));
          testEmit({type:'request',data:large});document.querySelector('[data-nav="requests"]').click();''')
        self.wait(150)
        self.js('performance.mark("detail-start");document.querySelector(".request-detail-trigger").click();performance.mark("detail-end");')
        duration = self.js('performance.measure("detail","detail-start","detail-end").duration')
        print(f'\nDesktop detail open (600 messages): {duration:.1f} ms', flush=True)
        self.assertEqual(self.js('document.querySelectorAll(".message-content:not([hidden])").length'), 1)
        self.assertEqual(self.js('document.querySelector(".message-content[hidden]").textContent'), '',
                         'Collapsed messages must not eagerly build all context text nodes')
        self.js('document.querySelector("[data-message-toggle=\\"0\\"]").click()')
        self.assertEqual(self.js('document.getElementById("contextMessage0").textContent'), self.js('large.messages[0].content'))
        self.js('document.getElementById("detailEditTab").click()')
        self.assertEqual(self.js('document.querySelectorAll("textarea.replay-editor").length'), 1)
        self.js('document.getElementById("copyRequestDetail").click()')
        self.wait(30)
        self.assertTrue(self.js('testCopies.at(-1).includes(large.messages[0].content)'))
        self.js('''const editor=document.querySelector('textarea.replay-editor');editor.value='edited in draft';editor.dispatchEvent(new Event('input',{bubbles:true}));
          document.querySelector('[data-message-category="assistant"]').click();
          document.getElementById('copyRequestDetail').click();''')
        self.wait(30)
        self.assertTrue(self.js('!testCopies.at(-1).includes(large.messages[0].content)'))
        self.js('''window.contextNode=document.querySelector('.context-message');
          testEmit({type:'request-update',data:{id:'test',responseAppend:'你好😀',tokens:99,elapsed:1}});''')
        self.wait(150)
        self.assertTrue(self.js('contextNode.isConnected'))
        self.assertEqual(self.js('document.getElementById("replayReply").textContent'), '你好😀')
        self.assertEqual(self.js('document.querySelector("textarea.replay-editor").value'), 'edited in draft')
        self.js('document.getElementById("sendReplay").click()')
        self.wait(30)
        self.assertTrue(self.js('testCommands.at(-1).messages.length===600&&testCommands.at(-1).messages[0].content===large.messages[0].content'))
        self.assertEqual(self.js('testCommands.at(-1).messages.at(-1).content'), 'edited in draft')
        self.assertNotEqual(self.js('large.messages.at(-1).content'), 'edited in draft')

    def test_stream_burst_updates_only_changed_card_and_preserves_log_nodes(self):
        self.js('''for(let i=0;i<200;i++)testEmit({type:'request',data:makeRecord(String(i))});
          document.querySelector('[data-nav="requests"]').click();''')
        self.wait(200)
        self.js('mutationStats.unrelated=0;performance.mark("burst-start");for(let i=0;i<80;i++)testEmit({type:"request",data:{...makeRecord("0"),tokens:i,elapsed:i/10}});performance.mark("burst-end");')
        duration = self.js('performance.measure("burst","burst-start","burst-end").duration')
        self.wait(150)
        changes = self.js('mutationStats.unrelated')
        print(f'\nDesktop burst (200 cards, 80 updates): {duration:.1f} ms, unrelated mutations={changes}', flush=True)
        self.assertEqual(changes, 0, 'Unchanged cards must not be rewritten for every stream tick')
        self.assertEqual(self.js('document.querySelector("[data-id=\\"0\\"] .token-value").textContent'), '79')
        self.js('''document.querySelector('[data-nav="logs"]').click();for(let i=0;i<100;i++)testEmit({type:'log',data:{time:'12:00:00',level:'INFO',message:'line '+i}});''')
        self.wait(150)
        self.js('window.firstLog=document.querySelector(".log-line");testEmit({type:"log",data:{time:"12:00:01",level:"ERROR",message:"new"}})')
        self.wait(150)
        self.assertTrue(self.js('firstLog.isConnected'), 'Appending a log must preserve existing log DOM nodes')
        self.js('document.getElementById("errorOnly").click()')
        self.assertEqual(self.js('document.querySelectorAll(".log-line").length'), 1)
        self.js('document.getElementById("errorOnly").click()')
        self.assertEqual(self.js('document.querySelector(".log-message").textContent'), 'line 0')
        self.assertEqual(self.js('document.querySelector(".log-line:last-child .log-message").textContent'), 'new')

    def test_source_link_loads_archive_on_demand_without_opening_history_page(self):
        self.js('''const source={...makeRecord('source'),status:'completed',response:'original reply'};
          testHistory.push({id:'source',capturedAt:Date.now(),savedAt:Date.now(),expiresAt:Date.now()+60000,snapshot:source});
          testEmit({type:'request',data:{...makeRecord('replay'),sourceRequestId:'source',sourceTitle:'source title'}});
          testEmit({type:'history-changed'});
          document.querySelector('[data-nav="requests"]').click();''')
        self.wait(100)
        self.js('document.querySelector(".request-detail-trigger").click();document.getElementById("viewSourceRequest").click()')
        self.wait(150)
        self.assertEqual(self.js('document.getElementById("detailId").textContent'), 'source')

    def test_monitor_has_plain_half_width_message_under_url_with_route_and_keeps_history_title(self):
        self.js('''window.messageTitle='这是一条需要在详情中显示的用户消息标题，'.repeat(30);
          window.recordId='1234567890abcdef1234567890abcdef';
          window.titleRecord={...makeRecord(recordId),routeName:'直连',messages:[{role:'user',content:messageTitle}]};
          testEmit({type:'request',data:titleRecord});document.querySelector('[data-nav="requests"]').click();''')
        self.assertTrue(self.js('!document.querySelector(".request-title")&&!document.querySelector(".request-item").innerText.includes(recordId)'))
        self.assertEqual(self.js('document.querySelector(".request-route").textContent'), '请求线路：直连')
        self.assertEqual(self.js('document.querySelector(".request-message-preview").textContent'), self.js('messageTitle'))
        self.assertTrue(self.js('''(()=>{const item=document.querySelector('.request-item'),preview=item.querySelector('.request-message-preview'),style=getComputedStyle(preview);
          return style.textOverflow==='ellipsis'&&style.whiteSpace==='nowrap'&&Number(style.fontWeight)===400&&
            preview.scrollWidth>preview.clientWidth&&preview.getBoundingClientRect().width<=item.getBoundingClientRect().width/2&&
            preview.getBoundingClientRect().top>=item.querySelector('.request-url').getBoundingClientRect().bottom;})()'''))
        self.js('testEmit({type:"request-update",data:{id:recordId,tokens:50,routeName:"备用代理",responseAppend:"流式回复"}})')
        self.wait(100)
        self.assertEqual(self.js('document.querySelector(".request-route").textContent'), '请求线路：备用代理')
        self.js('document.querySelector(".request-detail-trigger").click()')
        self.assertTrue(self.js('!document.getElementById("detailMessageTitle")'))
        self.js('''document.getElementById('closeRequestDetail').click();
          const now=Date.now();testHistory.push({id:recordId,capturedAt:now,savedAt:now,expiresAt:now+60000,snapshot:titleRecord});
          document.querySelector('[data-nav="historyPage"]').click();''')
        self.wait(100)
        self.assertEqual(self.js('document.querySelector(".history-title").textContent'), self.js('messageTitle'))

    def test_replay_send_state_tracks_service_changes_while_background_stays_deferred(self):
        self.js('''testEmit({type:'request',data:{...makeRecord(),messages:[{role:'user',content:'valid message',source:'messages:0'}]}});
          document.querySelector('[data-nav="requests"]').click();document.querySelector('.request-detail-trigger').click();
          document.getElementById('detailEditTab').click();
          window.serviceEvent={service:'stopped',healthy:false,address:'http://local',listenAddress:'local:8888',uptime:0,pid:null};
          testEmit({type:'service',data:serviceEvent});''')
        self.wait(100)
        self.assertTrue(self.js('document.getElementById("sendReplay").disabled&&!document.getElementById("replayValidation").hidden'))
        self.js('testEmit({type:"service",data:{...serviceEvent,service:"running",healthy:true}})')
        self.wait(100)
        self.assertTrue(self.js('!document.getElementById("sendReplay").disabled&&document.getElementById("replayValidation").hidden'))

    def test_edit_entry_is_hidden_for_terminal_and_archived_requests(self):
        for status in ('completed', 'failed', 'interrupted'):
            with self.subTest(status=status):
                self.js('''testEmit({type:'request',data:{...makeRecord(),status:%s,replayable:true}});
                  document.querySelector('[data-nav="requests"]').click();document.querySelector('.request-detail-trigger').click();''' % json.dumps(status))
                self.assertTrue(self.js('document.getElementById("detailEditTab").hidden&&document.getElementById("editAndReplay").hidden'))
                self.js('document.getElementById("closeRequestDetail").click()')
        self.js('''const now=Date.now();testHistory.push({id:'archived',capturedAt:now,savedAt:now,expiresAt:now+60000,
          snapshot:{...makeRecord('archived'),replayable:true}});document.querySelector('[data-nav="historyPage"]').click();''')
        self.wait(150)
        self.js('document.querySelector(".history-open").click()')
        self.assertTrue(self.js('document.getElementById("detailEditTab").hidden&&document.getElementById("editAndReplay").hidden'))

    def test_edit_draft_cannot_submit_after_original_starts_returning(self):
        self.js('''testEmit({type:'request',data:{...makeRecord(),messages:[{role:'user',content:'valid',source:'messages:0'}]}});
          document.querySelector('[data-nav="requests"]').click();document.querySelector('.request-detail-trigger').click();
          document.getElementById('detailEditTab').click();
          testEmit({type:'request-update',data:{id:'test',replayable:false,replayReason:'已开始向调用方输出正文，无法编辑重发。'}});''')
        self.wait(100)
        self.assertTrue(self.js('document.getElementById("sendReplay").disabled&&document.getElementById("detailEditTab").hidden'))
        self.assertTrue(self.js('document.getElementById("replayValidation").textContent.includes("输出正文")'))
        self.js('document.getElementById("sendReplay").click()')
        self.assertEqual(self.js('testCommands.length'), 0)

    def test_interrupt_button_targets_only_open_live_request_and_hides_when_finished(self):
        self.js('''testEmit({type:'request',data:makeRecord()});
          document.querySelector('[data-nav="requests"]').click();document.querySelector('.request-detail-trigger').click();''')
        self.assertTrue(self.js('!document.getElementById("interruptRequest").hidden&&!document.getElementById("interruptRequest").disabled'))
        self.js('document.getElementById("interruptRequest").click()')
        self.wait(100)
        self.assertEqual(json.loads(self.js('JSON.stringify(testInterrupts)')), [{'requestId': 'test'}])
        self.js('testEmit({type:"request-update",data:{id:"test",status:"interrupted",replayable:false}})')
        self.wait(100)
        self.assertTrue(self.js('document.getElementById("interruptRequest").hidden'))

    def test_stream_updates_only_detail_fields_and_defers_background_rendering(self):
        self.js('''testEmit({type:'request',data:{...makeRecord(),messages:[{role:'user',content:'stable context'}],response:'start'}});
          document.querySelector('[data-nav="requests"]').click();document.querySelector('.request-detail-trigger').click();''')
        self.wait(100)
        self.js('''window.staticMutations=[];window.backgroundMutations=[];
          window.contextCard=document.querySelector('.context-message');window.replyNode=document.getElementById('detailReply').firstChild;
          window.originalScroll=document.getElementById('contextPanel').scrollTop;
          new MutationObserver(items=>staticMutations.push(...items.filter(m=>{
            const element=m.target.nodeType===Node.ELEMENT_NODE?m.target:m.target.parentElement;
            return !element.closest('#detailReply,#detailTokens,#detailElapsed');
          }))).observe(document.getElementById('requestDetailDialog'),{subtree:true,attributes:true,childList:true,characterData:true});
          new MutationObserver(items=>backgroundMutations.push(...items))
            .observe(document.querySelector('main'),{subtree:true,attributes:true,childList:true,characterData:true});
          testEmit({type:'request-update',data:{id:'test',tokens:10,responseAppend:' first',elapsed:1}});''')
        self.wait(100)
        self.js('testEmit({type:"request-update",data:{id:"test",tokens:20,responseAppend:" second",elapsed:2}});testTick()')
        self.wait(100)
        self.assertEqual(self.js('staticMutations.length'), 0)
        self.assertEqual(self.js('backgroundMutations.length'), 0)
        self.assertTrue(self.js('contextCard===document.querySelector(".context-message")&&replyNode===document.getElementById("detailReply").firstChild'))
        self.assertEqual(self.js('document.getElementById("detailReply").textContent'), 'start first second')
        self.assertEqual(self.js('document.getElementById("detailTokens").textContent'), '20')
        self.assertTrue(self.js('originalScroll===document.getElementById("contextPanel").scrollTop'))
        self.js('document.getElementById("closeRequestDetail").click()')
        self.wait(100)
        self.assertEqual(self.js('document.querySelector(".request-item .token-value").textContent'), '20')

    def request_ids(self):
        return json.loads(self.js('JSON.stringify(Array.from(document.querySelectorAll("#requestRows .request-item"),row=>row.dataset.id))'))

    def test_monitor_splits_whole_groups_and_moves_them_after_last_running_request_finishes(self):
        self.js('''for(const [id,status] of [['run','running'],['done','completed'],['error','failed'],['stop','interrupted']])
          testEmit({type:'request',data:{...makeRecord(id),status,messages:[{role:'user',content:['run','done'].includes(id)?'active group':'ended group'}]}});
          document.querySelector('[data-nav="requests"]').click();''')
        self.assertEqual(self.js('document.getElementById("runningRequestHeading")?.textContent'), '运行记录')
        self.assertEqual(self.js('document.getElementById("finishedRequestHeading")?.textContent'), '历史记录')
        self.assertEqual(self.js('document.querySelectorAll("#runningRequestRows .request-item").length'), 1)
        self.assertEqual(self.js('document.querySelectorAll("#finishedRequestRows .request-item").length'), 1)
        self.assertEqual(self.js('document.querySelectorAll("[data-filter]").length'), 0)
        self.js('document.querySelector("#runningRequestRows .request-group-toggle").click();document.querySelector("#finishedRequestRows .request-group-toggle").click()')
        self.assertEqual(self.request_ids(), ['run', 'done', 'stop', 'error'])
        self.js('testEmit({type:"request-update",data:{id:"run",status:"completed",replayable:false}})')
        self.wait(100)
        self.assertEqual(self.js('document.querySelectorAll("#runningRequestRows .request-item").length'), 0)
        self.assertEqual(self.js('document.querySelectorAll("#finishedRequestRows .request-item").length'), 4)
        self.assertTrue(self.js('!document.getElementById("requestEmpty").hidden'))

    def test_requests_prioritize_running_then_latest_update_in_history(self):
        self.js('''for(const [id,status] of [['a','running'],['b','completed'],['c','running'],['d','failed'],['e','interrupted']])
          testEmit({type:'request',data:{...makeRecord(id),status}});
          document.querySelector('[data-nav="requests"]').click();''')
        self.assertEqual(self.request_ids(), ['c', 'a', 'e', 'd', 'b'])
        self.js('''window.originalCard=document.querySelector('[data-id="a"]');
          testEmit({type:'request-update',data:{id:'a',tokens:5}});
          testEmit({type:'request-update',data:{id:'b',tokens:10}});''')
        self.wait(100)
        self.assertEqual(self.request_ids(), ['c', 'a', 'b', 'e', 'd'])
        self.assertTrue(self.js('originalCard===document.querySelector(\'[data-id="a"]\')'))
        self.js('testEmit({type:"request-update",data:{id:"d",error:"latest"}})')
        self.wait(100)
        self.assertEqual(self.request_ids(), ['c', 'a', 'd', 'b', 'e'])
        self.js('testEmit({type:"request-update",data:{id:"c",tokens:20}})')
        self.wait(100)
        self.assertEqual(self.request_ids(), ['c', 'a', 'd', 'b', 'e'])
        self.js('''testEmit({type:'request',data:{...makeRecord('f'),status:'completed'}});
          testEmit({type:'request-update',data:{id:'b',elapsed:10}});''')
        self.wait(100)
        self.assertEqual(self.request_ids(), ['c', 'a', 'b', 'f', 'd', 'e'])

    def test_batched_records_use_controller_update_order(self):
        self.js('''testEmit({type:'request',data:{...makeRecord('latest'),status:'completed',updateSequence:20}});
          testEmit({type:'request',data:{...makeRecord('earlier'),status:'completed',updateSequence:19}});
          document.querySelector('[data-nav="requests"]').click();''')
        self.assertEqual(self.request_ids(), ['latest', 'earlier'])

    def test_mixed_status_group_keeps_running_request_time_for_group_position(self):
        self.js('''const messages=[{role:'user',content:'group one'}];
          testEmit({type:'request',data:{...makeRecord('old-running'),messages,updateSequence:1}});
          testEmit({type:'request',data:{...makeRecord('other-running'),updateSequence:3}});
          testEmit({type:'request',data:{...makeRecord('latest-completed'),status:'completed',messages,updateSequence:4}});
          document.querySelector('[data-nav="requests"]').click();''')
        self.assertEqual(self.request_ids(), ['other-running', 'old-running'])
        self.js('document.querySelector(".request-group-toggle").click()')
        self.assertEqual(self.request_ids(), ['other-running', 'old-running', 'latest-completed'])

    def test_running_order_uses_start_time_and_never_moves_for_token_updates(self):
        self.js('''const now=Date.now();
          testEmit({type:'request',data:{...makeRecord('newer'),startedAt:now-1000}});
          testEmit({type:'request',data:{...makeRecord('older'),startedAt:now-2000}});
          document.querySelector('[data-nav="requests"]').click();window.cardMoves=0;
          new MutationObserver(items=>cardMoves+=items.length).observe(document.getElementById('requestRows'),{childList:true});
          testEmit({type:'request-update',data:{id:'older',tokens:100}});''')
        self.wait(100)
        self.assertEqual(self.request_ids(), ['newer', 'older'])
        self.assertEqual(self.js('cardMoves'), 0)
        self.js('testEmit({type:"request-update",data:{id:"older",tokens:200}})')
        self.wait(100)
        self.assertEqual(self.request_ids(), ['newer', 'older'])

    def test_attempts_show_latest_first_with_original_retry_numbers_and_copy_order(self):
        self.js('''const attempts=Array.from({length:3},(_,i)=>({id:'try'+i,time:'12:00:0'+i,elapsed:i,
          status:'failed',provider:'provider'+i,baseUrl:'https://test',actualModel:'x',keyMasked:'mask',keyName:'key',reason:'test'}));
          testEmit({type:'request',data:{...makeRecord(),attempts,retries:2}});
          document.querySelector('[data-nav="requests"]').click();document.querySelector('.request-detail-trigger').click();
          document.getElementById('detailAttemptsTab').click();''')
        self.assertEqual(json.loads(self.js('JSON.stringify(Array.from(document.querySelectorAll(".attempt-provider"),row=>row.textContent))')),
                         ['provider2', 'provider1', 'provider0'])
        self.assertTrue(self.js('document.querySelector(".attempt-title").textContent.startsWith("重试 2")'))
        self.assertTrue(self.js('document.querySelector(".attempt-item:last-child .attempt-title").textContent.startsWith("首次请求")'))
        self.js('document.getElementById("copyRequestDetail").click()')
        self.wait(30)
        self.assertTrue(self.js('testCopies.at(-1).startsWith("重试 2")'))

    def test_live_elapsed_ticks_without_events_and_stops_at_final_value(self):
        self.js('''testEmit({type:'request',data:{...makeRecord('older'),elapsed:10,attempts:[{
            id:'attempt',time:'12:00:00',elapsed:2,status:'running',provider:'test',baseUrl:'https://test',actualModel:'x',keyName:'key',keyMasked:'mask',reason:'waiting'}]}});
          testEmit({type:'request',data:makeRecord('newer')});
          document.querySelector('[data-nav="requests"]').click();
          document.querySelector('[data-id="older"] .request-detail-trigger').click();
          window.contextNode=document.getElementById('contextMessages');
          window.beforeElapsed=parseFloat(document.getElementById('detailElapsed').textContent);
          window.beforeListElapsed=document.querySelector('[data-id="older"] .duration').textContent;
          window.beforeFoot=document.getElementById('requestFoot').textContent;
          testClockOffset+=1100;testTick();''')
        self.assertGreaterEqual(self.js('parseFloat(document.getElementById("detailElapsed").textContent)-beforeElapsed'), 1)
        self.assertTrue(self.js('document.querySelector(\'[data-id="older"] .duration\').textContent===beforeListElapsed'),
                        'Background clocks stay still while the detail dialog is open')
        self.assertEqual(self.request_ids(), ['newer', 'older'])
        self.assertEqual(self.js('testClockPeriod'), 1000)
        self.assertTrue(self.js('contextNode===document.getElementById("contextMessages")&&beforeFoot===document.getElementById("requestFoot").textContent'))
        self.js('''document.getElementById('detailAttemptsTab').click();
          window.beforeAttempt=parseFloat(document.querySelector('.attempt-elapsed').textContent);testClockOffset+=1000;testTick();''')
        self.assertGreaterEqual(self.js('parseFloat(document.querySelector(".attempt-elapsed").textContent)-beforeAttempt'), 1)
        self.js('testEmit({type:"request-update",data:{id:"older",status:"completed",elapsed:12.345}})')
        self.wait(100)
        self.js('testClockOffset+=5000;testTick()')
        self.assertEqual(self.js('document.getElementById("detailElapsed").textContent'), '12.3 s')
        self.js('document.getElementById("closeRequestDetail").click()')
        self.until('document.querySelector(\'[data-id="older"] .duration\').textContent==="12.3 s"')
        self.assertEqual(self.js('document.querySelector(\'[data-id="older"] .duration\').textContent'), '12.3 s')

    def test_matching_last_two_user_messages_group_all_statuses_and_keep_details(self):
        self.js('''const messages=[{role:'user',content:'previous'},{role:'assistant',content:'reply'},{role:'user',content:'same'}];
          for(const [id,status] of [['a','running'],['b','completed'],['c','interrupted'],['d','failed']])
            testEmit({type:'request',data:{...makeRecord(id),messages:structuredClone(messages),status}});
          testEmit({type:'request',data:{...makeRecord('different'),messages:[{role:'user',content:'different'},{role:'user',content:'same'}]}});
          testEmit({type:'request',data:{...makeRecord('one'),messages:[{role:'user',content:'same'}]}});
          document.querySelector('[data-nav="requests"]').click();''')
        self.assertEqual(self.js('document.querySelectorAll("#requestRows .request-group-toggle").length'), 1)
        self.assertEqual(self.request_ids(), ['one', 'different', 'a'])
        self.assertTrue(self.js('document.querySelector(".request-group-summary").textContent.includes("4 次请求")'))
        self.assertEqual(self.js('document.getElementById("countAll").textContent'), '0')
        self.js('document.querySelector(".request-group-toggle").click()')
        self.assertEqual(self.request_ids(), ['one', 'different', 'a', 'd', 'c', 'b'])
        self.js('testEmit({type:"request-update",data:{id:"b",status:"running",tokens:20}})')
        self.wait(100)
        self.assertTrue(self.js('document.querySelector(".request-group-toggle").getAttribute("aria-expanded")==="true"'))
        self.assertEqual(self.request_ids(), ['one', 'different', 'b', 'a', 'd', 'c'])
        self.js('document.querySelector(\'[data-id="c"] .request-detail-trigger\').click()')
        self.assertEqual(self.js('document.getElementById("detailId").textContent'), 'c')
        self.js('document.getElementById("closeRequestDetail").click();document.querySelector(".request-group-toggle").click()')
        self.assertEqual(self.request_ids(), ['one', 'different', 'b'])
        self.js('document.querySelector(".request-group-toggle").click()')
        self.assertEqual(self.request_ids(), ['one', 'different', 'b', 'a', 'd', 'c'])

    def test_history_groups_exact_messages_and_keeps_running_snapshots_frozen(self):
        self.js('''const now=Date.now();for(const [id,status] of [['h1','completed'],['h2','running'],['h3','interrupted']]){
          testHistory.unshift({id,capturedAt:now,savedAt:now,expiresAt:now+60000,
            snapshot:{...makeRecord(id),status,elapsed:7,startedAt:now-100000,messages:[{role:'user',content:'identical'}]}});
          }document.querySelector('[data-nav="historyPage"]').click();''')
        self.wait(100)
        self.assertEqual(self.js('document.querySelectorAll("#historyRows .history-item").length'), 1)
        self.assertEqual(self.js('document.querySelectorAll("#historyRows .request-group-toggle").length'), 1)
        self.js('document.querySelector("#historyRows .request-group-toggle").click()')
        self.assertEqual(json.loads(self.js('JSON.stringify(Array.from(document.querySelectorAll("#historyRows .history-item"),row=>row.dataset.id))')), ['h3', 'h2', 'h1'])
        self.js('document.querySelector(\'[data-id="h2"] .history-open\').click();testClockOffset+=5000;testTick()')
        self.assertEqual(self.js('document.getElementById("detailElapsed").textContent'), '7.0 s')

    def test_grouping_compares_full_content_and_does_not_merge_empty_contexts(self):
        self.js('''const prefix='相同前缀'.repeat(500);
          for(const [id,content] of [['a',prefix+'A'],['b',prefix+'B'],['c',prefix+'A'],['d',prefix+'A ']])
            testEmit({type:'request',data:{...makeRecord(id),messages:[{role:'user',content}]}});
          testEmit({type:'request',data:makeRecord('empty1')});testEmit({type:'request',data:makeRecord('empty2')});
          document.querySelector('[data-nav="requests"]').click();''')
        self.assertEqual(self.js('document.querySelectorAll("#requestRows .request-group-toggle").length'), 1)
        self.assertEqual(self.request_ids(), ['empty2', 'empty1', 'd', 'c', 'b'])
        self.js('document.querySelector(".request-group-toggle").click()')
        self.assertEqual(self.request_ids(), ['empty2', 'empty1', 'd', 'c', 'a', 'b'])
        self.js('''const search=document.getElementById('requestSearch');search.value='empty';search.dispatchEvent(new Event('input',{bubbles:true}));''')
        self.assertEqual(self.request_ids(), ['empty2', 'empty1'])

    def test_hidden_clock_catches_up_without_rebuilding_cards(self):
        self.js('''testEmit({type:'request',data:{...makeRecord(),elapsed:10}});
          document.querySelector('[data-nav="requests"]').click();window.card=document.querySelector('.request-item');
          window.beforeClock=card.querySelector('.duration').textContent;
          window.testHidden=true;Object.defineProperty(document,'hidden',{configurable:true,get:()=>testHidden});
          testClockOffset+=5000;testTick();''')
        self.assertTrue(self.js('beforeClock===card.querySelector(".duration").textContent'))
        self.js('testHidden=false;testTick()')
        self.assertTrue(self.js('card===document.querySelector(".request-item")'))
        self.assertGreaterEqual(self.js('parseFloat(card.querySelector(".duration").textContent)'), 15)

    def test_terminal_parent_freezes_legacy_running_attempt_clock(self):
        self.js('''testEmit({type:'request',data:{...makeRecord(),status:'interrupted',elapsed:9,attempts:[{
          id:'legacy',time:'12:00:00',status:'running',elapsed:7,provider:'test',baseUrl:'https://test',actualModel:'x',keyName:'key',keyMasked:'mask',reason:'waiting'}]}});
          document.querySelector('[data-nav="requests"]').click();document.querySelector('.request-detail-trigger').click();
          document.getElementById('detailAttemptsTab').click();testClockOffset+=5000;testTick();''')
        self.assertEqual(self.js('document.querySelector(".attempt-elapsed").textContent'), '7.0 s')

    def test_large_group_renders_collapsed_then_preserves_nodes_during_updates(self):
        self.js('''const messages=[{role:'user',content:'same request'}];
          for(let i=0;i<200;i++)testEmit({type:'request',data:{...makeRecord(String(i)),messages}});
          document.querySelector('[data-nav="requests"]').click();''')
        self.assertEqual(self.js('document.querySelectorAll("#requestRows .request-item").length'), 1)
        self.js('''performance.mark('group-open-start');document.querySelector('.request-group-toggle').click();performance.mark('group-open-end');
          window.groupNode=document.querySelector('.request-group');window.recordNode=document.querySelector('[data-id="0"]');''')
        self.js('''mutationStats.unrelated=0;
          performance.mark('group-burst-start');for(let i=0;i<80;i++)testEmit({type:'request-update',data:{id:'0',tokens:i,elapsed:i/10}});performance.mark('group-burst-end');''')
        expand = self.js('performance.measure("group-open","group-open-start","group-open-end").duration')
        burst = self.js('performance.measure("group-burst","group-burst-start","group-burst-end").duration')
        self.wait(100)
        print(f'\nDesktop grouped feed (200 records): expand {expand:.1f} ms, 80 updates {burst:.1f} ms', flush=True)
        self.assertEqual(self.js('document.querySelectorAll("#requestRows .request-item").length'), 200)
        self.assertTrue(self.js('groupNode===document.querySelector(".request-group")&&recordNode===document.querySelector(\'[data-id="0"]\')'))
        self.assertEqual(self.js('mutationStats.unrelated'), 0)
        self.assertEqual(self.request_ids()[0], '199')
        self.js('''const running=document.querySelectorAll('#requestRows .duration');window.oldDuration=running[0];
          performance.mark('clock-start');testClockOffset+=1000;testTick();performance.mark('clock-end');''')
        clock = self.js('performance.measure("clock","clock-start","clock-end").duration')
        print(f'Desktop grouped clock (200 active records): {clock:.1f} ms', flush=True)
        self.assertTrue(self.js('oldDuration===document.querySelector("#requestRows .duration")'))


if __name__ == '__main__':
    unittest.main()
