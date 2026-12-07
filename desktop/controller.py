"""Qt process supervisor and bounded in-memory live request feed."""
from collections import OrderedDict
from copy import deepcopy
import json
from pathlib import Path
import socket
import sys
import time
import uuid

from PySide6.QtCore import QObject, QProcess, QProcessEnvironment, QRunnable, QThreadPool, QTimer, QUrl, Signal, Slot
from PySide6.QtNetwork import QNetworkAccessManager, QNetworkProxy, QNetworkRequest

from desktop.store import HistoryStore, milliseconds
from desktop.events import RequestPublisher, merge_update

ROOT = Path(__file__).resolve().parents[1]


def public_record(record):
    return {key: value for key, value in record.items() if key not in ('rawBody', 'accessKeyId')}


def public_history(result):
    return {**result, 'records': [{**item, 'snapshot': public_record(item['snapshot'])} for item in result['records']]}


class _HistoryJobSignals(QObject):
    finished = Signal(object, object)


class _HistoryJob(QRunnable):
    def __init__(self, action):
        super().__init__()
        self.action = action
        self.signals = _HistoryJobSignals()

    def run(self):
        try:
            result = self.action()
        except Exception as exc:
            self.signals.finished.emit(None, exc)
        else:
            self.signals.finished.emit(result, None)


class ServiceController(QObject):
    event = Signal(str)
    command_result = Signal(str, str, str)
    stopped = Signal()
    service_changed = Signal(dict)
    history_idle = Signal()

    def __init__(self, data_dir, host=None, port=None, service_data_dir=None):
        super().__init__()
        from core.config import HOST, PORT
        self.host, self.port = host or HOST, port or PORT
        connect_host = '127.0.0.1' if self.host == '0.0.0.0' else '::1' if self.host == '::' else self.host
        self.address = f"http://{'[' + connect_host + ']' if ':' in connect_host else connect_host}:{self.port}"
        self.listen_address = f"{'[' + self.host + ']' if ':' in self.host else self.host}:{self.port}"
        self.service_data_dir = service_data_dir
        self.store = HistoryStore(Path(data_dir) / 'history.db')
        self.records = OrderedDict()
        self.record_sequence = 0
        self.pending_records = {}
        self.publishers = {}
        self.feed_timer = QTimer(self)
        self.feed_timer.setSingleShot(True)
        self.feed_timer.setInterval(50)
        self.feed_timer.timeout.connect(self.flush_records)
        self.output_timer = QTimer(self)
        self.output_timer.setSingleShot(True)
        self.output_timer.timeout.connect(self.read_output)
        self.logs = []
        self.tracked = {}
        self.saved_at = {}
        self.history_clear = None
        self.history_job = None
        self.history_enabled = self.store.load(summary=True)['config']['enabled']
        self.service = 'stopped'
        self.error = ''
        self.healthy = False
        self.started_at = None
        self.restart_pending = False
        self.pending_commands = set()
        self.process = QProcess(self)
        self.process.setWorkingDirectory(str(ROOT))
        env = QProcessEnvironment.systemEnvironment()
        env.insert('PYTHONUNBUFFERED', '1')
        env.insert('PYTHONIOENCODING', 'utf-8')
        self.process.setProcessEnvironment(env)
        self.process.readyReadStandardOutput.connect(self.read_output)
        self.process.readyReadStandardError.connect(self.read_error)
        self.process.finished.connect(self.finished)
        self.process.errorOccurred.connect(self.process_error)
        self.stderr_buffer = b''
        self.network = QNetworkAccessManager(self)
        self.network.setProxy(QNetworkProxy(QNetworkProxy.ProxyType.NoProxy))
        self.health_pending = False
        self.health_timer = QTimer(self)
        self.health_timer.setInterval(2000)
        self.health_timer.timeout.connect(self.check_health)
        self.health_timer.start()
        self.kill_timer = QTimer(self)
        self.kill_timer.setSingleShot(True)
        self.kill_timer.timeout.connect(self.force_stop)
        self.start_timer = QTimer(self)
        self.start_timer.setSingleShot(True)
        self.start_timer.timeout.connect(self.start_timeout)
        self.expiry_timer = QTimer(self)
        self.expiry_timer.setInterval(60000)
        self.expiry_timer.timeout.connect(self.expire_history)
        self.expiry_timer.start()

    def send_event(self, kind, data):
        self.event.emit(json.dumps({'type': kind, 'data': data}, ensure_ascii=False))

    def status(self):
        return {'service': self.service, 'healthy': self.healthy, 'address': self.address,
                'listenAddress': self.listen_address, 'pid': int(self.process.processId()) or None,
                'uptime': max(0, int(time.monotonic() - self.started_at)) if self.started_at else 0,
                'error': self.error, 'owned': self.process.state() != QProcess.ProcessState.NotRunning}

    def publish_status(self):
        status = self.status()
        self.service_changed.emit(status)
        self.send_event('service', status)

    def log(self, level, message):
        entry = {'time': time.strftime('%H:%M:%S'), 'level': level, 'message': message}
        self.add_log(entry)

    def add_log(self, entry):
        self.logs.append(entry)
        self.logs = self.logs[-2000:]
        self.send_event('log', entry)

    def port_available(self):
        family = socket.AF_INET6 if ':' in self.host else socket.AF_INET
        try:
            with socket.socket(family, socket.SOCK_STREAM) as probe:
                if hasattr(socket, 'SO_EXCLUSIVEADDRUSE'):
                    probe.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
                probe.bind((self.host, self.port))
            return True
        except OSError:
            return False

    def start(self):
        if self.process.state() != QProcess.ProcessState.NotRunning or self.service in ('starting', 'stopping', 'restarting'):
            raise ValueError('服务正在运行或切换状态，已阻止重复启动。')
        if not self.port_available():
            self.service = 'external'
            self.error = f'端口 {self.port} 已被其他进程占用。请先关闭该进程，再启动服务。'
            self.publish_status()
            raise ValueError(self.error)
        self.service, self.error, self.healthy = 'starting', '', False
        self.started_at = None
        executable = Path(sys.executable)
        if executable.name.lower() == 'pythonw.exe':
            executable = executable.with_name('python.exe')
        args = ['-u', '-m', 'desktop.worker', '--host', self.host, '--port', str(self.port)]
        if self.service_data_dir:
            args += ['--service-data-dir', str(self.service_data_dir)]
        self.process.start(str(executable), args)
        self.start_timer.start(30000)
        self.publish_status()

    def stop(self, restart=False):
        if self.process.state() == QProcess.ProcessState.NotRunning:
            if restart:
                self.start()
            return
        if self.service in ('stopping', 'restarting'):
            return
        self.restart_pending = restart
        self.service = 'restarting' if restart else 'stopping'
        self.start_timer.stop()
        self.process.write(b'{"command":"stop"}\n')
        self.kill_timer.start(8000)
        self.publish_status()

    def force_stop(self):
        if self.process.state() != QProcess.ProcessState.NotRunning:
            self.log('WARN', '服务未在 8 秒内退出，正在结束由管理器启动的进程。')
            self.process.kill()

    def start_timeout(self):
        if self.service == 'starting':
            self.error = '服务启动超过 30 秒，请查看服务日志。'
            self.stop()

    def read_output(self, drain=False):
        deadline = time.perf_counter() + .005
        while self.process.canReadLine():
            raw = bytes(self.process.readLine())
            try:
                event = json.loads(raw)
                kind = event['type']
                if kind == 'ready':
                    if self.service != 'starting':
                        continue
                    self.start_timer.stop()
                    self.service = 'running'
                    self.started_at = time.monotonic()
                    self.check_health()
                    self.publish_status()
                elif kind == 'request':
                    self.receive_record(event['data'])
                elif kind == 'request-update':
                    update = event['data']
                    if update['id'] in self.records:
                        self.receive_record(merge_update(self.records[update['id']], update))
                elif kind == 'log':
                    self.add_log(event['data'])
                elif kind == 'fatal':
                    self.error = event.get('error', '服务异常退出。')
                    self.log('ERROR', self.error)
                elif kind == 'result':
                    self.pending_commands.discard(event['id'])
                    self.command_result.emit(event['id'], json.dumps(event.get('data')), event.get('error', ''))
            except (ValueError, KeyError, TypeError) as exc:
                self.log('ERROR', f'读取服务事件失败：{type(exc).__name__}')
            if not drain and time.perf_counter() >= deadline:
                if self.process.canReadLine():
                    self.output_timer.start(0)
                break

    def read_error(self):
        self.stderr_buffer += bytes(self.process.readAllStandardError())
        while b'\n' in self.stderr_buffer:
            line, self.stderr_buffer = self.stderr_buffer.split(b'\n', 1)
            if line.strip():
                self.log('ERROR', line.decode('utf-8', 'replace'))

    def process_error(self, error):
        if error == QProcess.ProcessError.FailedToStart:
            self.start_timer.stop()
            self.service, self.error = 'stopped', self.process.errorString()
            self.publish_status()
            self.stopped.emit()

    def receive_record(self, record):
        request_id = record['id']
        new = request_id not in self.records
        self.record_sequence += 1
        record['updateSequence'] = self.record_sequence
        self.records[request_id] = record
        if new and self.history_enabled:
            self.tracked[request_id] = milliseconds()
        if request_id in self.tracked and (new or record['status'] != 'running' or time.monotonic() - self.saved_at.get(request_id, 0) >= .5):
            try:
                if self.history_clear is not None:
                    # Coalesce stream ticks while the background delete holds SQLite's write lock.
                    self.history_clear['pending'][request_id] = (deepcopy(record), self.tracked[request_id])
                else:
                    self.store.capture(record, captured_at=self.tracked[request_id])
                self.saved_at[request_id] = time.monotonic()
                if record['status'] != 'running' and self.history_clear is None:
                    self.send_event('history-changed', None)
            except Exception as exc:
                self.log('ERROR', f'保存历史请求失败：{exc}')
        evicted = []
        for key, value in list(self.records.items()):
            if len(self.records) <= 200:
                break
            if value['status'] != 'running':
                del self.records[key]
                evicted.append(key)
                self.tracked.pop(key, None)
                self.saved_at.pop(key, None)
                self.pending_records.pop(key, None)
                self.publishers.pop(key, None)
        if request_id in self.records:
            self.pending_records[request_id] = record
            if not self.feed_timer.isActive():
                self.feed_timer.start()
        if evicted:
            self.send_event('evict', evicted)

    def flush_records(self):
        pending, self.pending_records = self.pending_records, {}
        for request_id, record in pending.items():
            publisher = self.publishers.setdefault(request_id, RequestPublisher())
            event = publisher.update(public_record(record))
            if event:
                self.send_event(event['type'], event['data'])

    def finished(self, exit_code, exit_status):
        self.read_output(drain=True)
        self.read_error()
        self.kill_timer.stop()
        self.start_timer.stop()
        expected = self.service in ('stopping', 'restarting')
        self.service, self.healthy, self.started_at = 'stopped', False, None
        if exit_code and not expected:
            self.error = self.error or f'服务退出，退出码 {exit_code}。请查看服务日志。'
        ended_at = milliseconds()
        for request_id, record in list(self.records.items()):
            if record['status'] == 'running':
                record.update(status='interrupted', error='服务已停止，当前请求已中断。')
                for item in [record, *record.get('attempts', [])]:
                    if item is not record and item.get('status') != 'running':
                        continue
                    elapsed = item.get('elapsed', 0)
                    if isinstance(item.get('startedAt'), (int, float)):
                        item['elapsed'] = round(max(elapsed, (ended_at - item['startedAt']) / 1000), 3)
                    if item is not record:
                        item.update(status='interrupted', reason=record['error'])
                self.receive_record(record)
        self.flush_records()
        for request_id in self.pending_commands:
            self.command_result.emit(request_id, 'null', '服务已停止。')
        self.pending_commands.clear()
        self.publish_status()
        if self.restart_pending:
            self.restart_pending = False
            QTimer.singleShot(0, self.start_after_restart)
        else:
            self.stopped.emit()

    def start_after_restart(self):
        try:
            self.start()
        except ValueError as exc:
            self.log('ERROR', str(exc))
            self.stopped.emit()

    def check_health(self):
        if self.health_pending:
            return
        self.health_pending = True
        request = QNetworkRequest(QUrl(self.address + '/health'))
        request.setTransferTimeout(1500)
        reply = self.network.get(request)

        def completed():
            self.health_pending = False
            try:
                self.healthy = reply.attribute(QNetworkRequest.Attribute.HttpStatusCodeAttribute) == 200 and json.loads(bytes(reply.readAll())) == {'status': 'ok'}
            except (ValueError, TypeError):
                self.healthy = False
            reply.deleteLater()
            if self.process.state() == QProcess.ProcessState.NotRunning:
                available = self.port_available()
                self.service = 'stopped' if available else 'external'
                if not available:
                    self.error = f'端口 {self.port} 已被其他进程占用；此进程不由管理器控制。'
                elif self.error.startswith('端口 '):
                    self.error = ''
            self.publish_status()
        reply.finished.connect(completed)

    def expire_history(self):
        if self.history_clear is not None:
            return
        try:
            self.store.load(summary=True)
            self.send_event('history-changed', None)
        except Exception as exc:
            self.log('ERROR', f'清理过期请求失败：{exc}')

    def configure_history(self, config):
        result = self.store.configure(config, summary=True)
        self.history_enabled = result['config']['enabled']
        if not self.history_enabled:
            self.tracked.clear()
        return public_history(result)

    def delete_history(self, payload):
        request_ids = payload.get('ids')
        deleted = self.store.delete(request_ids)
        # Existing streams continue in the monitor without recreating deleted history.
        for request_id in request_ids:
            self.tracked.pop(request_id, None)
            self.saved_at.pop(request_id, None)
        self.send_event('history-changed', None)
        return {**public_history(self.store.load(summary=True)), 'deletedCount': deleted}

    def clear_history(self, command_id):
        if self.history_clear is not None:
            raise ValueError('历史记录正在清空，请勿重复操作。')
        self.history_clear = {'command': command_id, 'old': set(self.tracked), 'pending': {},
                              'phase': 'clear', 'result': None, 'error': None}
        store = self.store

        def clear():
            with store.connect() as db:
                config = store.config(db)
            deleted = store.clear()
            return {'config': config, 'records': [], 'deletedCount': deleted}

        self.start_history_job(clear)

    def start_history_job(self, action):
        self.history_job = _HistoryJob(action)
        self.history_job.signals.finished.connect(self.history_job_finished)
        QThreadPool.globalInstance().start(self.history_job)

    @Slot(object, object)
    def history_job_finished(self, result, error):
        state = self.history_clear
        if state['phase'] == 'clear':
            state['result'], state['error'] = result, error
            if error is None:
                # Requests that existed at submission must never recreate cleared history.
                # New requests received during deletion keep their tracking and are saved below.
                for request_id in state['old']:
                    self.tracked.pop(request_id, None)
                    self.saved_at.pop(request_id, None)
                    state['pending'].pop(request_id, None)
            state['phase'] = 'capture'
        else:
            for message in result or []:
                self.log('ERROR', f'保存历史请求失败：{message}')
            if error is not None:
                self.log('ERROR', f'保存历史请求失败：{error}')
        if state['pending']:
            pending, state['pending'] = state['pending'], {}
            store = self.store

            def capture():
                errors = []
                for record, captured_at in pending.values():
                    try:
                        store.capture(record, captured_at=captured_at)
                    except Exception as exc:
                        errors.append(str(exc))
                return errors

            self.start_history_job(capture)
            return
        self.history_clear = None
        self.history_job = None
        self.command_result.emit(state['command'], json.dumps(state['result'], ensure_ascii=False),
                                 str(state['error']) if state['error'] is not None else '')
        self.send_event('history-changed', None)
        self.history_idle.emit()

    def replay(self, command_id, payload):
        if self.service != 'running':
            raise ValueError('请先启动服务。')
        source_id = payload.get('sourceId')
        source = self.records.get(source_id)
        if not source:
            raise ValueError('原请求已不在实时列表，历史请求无法编辑重发。')
        if source.get('status') != 'running' or not source.get('replayable'):
            raise ValueError(source.get('replayReason') or '原请求已结束或已开始输出，无法编辑重发。')
        command = {'command': 'replay', 'id': command_id, 'sourceId': source_id, 'messages': payload.get('messages')}
        self.pending_commands.add(command_id)
        self.process.write((json.dumps(command, ensure_ascii=False) + '\n').encode('utf-8'))

    def interrupt(self, command_id, payload):
        if self.service != 'running':
            raise ValueError('服务未运行。')
        request_id = payload.get('requestId')
        record = self.records.get(request_id)
        if not record or record.get('status') != 'running':
            raise ValueError('原请求已结束或不在实时列表，无法中断。')
        command = {'command': 'interrupt', 'id': command_id, 'requestId': request_id}
        self.pending_commands.add(command_id)
        self.process.write((json.dumps(command, ensure_ascii=False) + '\n').encode('utf-8'))
