"""Custom desktop frame, WebEngine view and real system tray integration."""
import hashlib
import json
from pathlib import Path
import sys

from PySide6.QtCore import QObject, QSettings, QTimer, QUrl, Qt, Signal, Slot
from PySide6.QtGui import QAction, QDesktopServices, QIcon
from PySide6.QtNetwork import QLocalServer, QLocalSocket
from PySide6.QtWebChannel import QWebChannel
from PySide6.QtWebEngineCore import QWebEnginePage, QWebEngineProfile, QWebEngineSettings
from PySide6.QtWebEngineWidgets import QWebEngineView
from PySide6.QtWidgets import QApplication, QMenu, QMessageBox, QSystemTrayIcon

from desktop.chrome import ChromeWindow
from desktop.controller import ServiceController, public_history, public_record


def app_icon():
    return QIcon(str(Path(__file__).parent / 'web' / 'app-icon.ico'))


class LocalPage(QWebEnginePage):
    def acceptNavigationRequest(self, url, navigation_type, is_main_frame):
        if url.scheme() in ('http', 'https'):
            QDesktopServices.openUrl(url)
            return False
        return url.isLocalFile() or url.scheme() in ('qrc', 'data', 'about')

    def createWindow(self, window_type):
        page = LocalPage(self.profile(), self)
        page.urlChanged.connect(lambda url: (QDesktopServices.openUrl(url), page.deleteLater()) if url.scheme() in ('http', 'https') else None)
        return page


class Bridge(QObject):
    reply = Signal(str)
    event = Signal(str)

    def __init__(self, window):
        super().__init__(window)
        self.window = window
        self.controller = window.controller
        self.controller.event.connect(self.event)
        self.controller.command_result.connect(self.result)
        self.history_waiting = []
        self.controller.history_idle.connect(self.resume_history)

    @Slot()
    def resume_history(self):
        waiting, self.history_waiting = self.history_waiting, []
        for encoded in waiting:
            self.invoke(encoded)

    def result(self, request_id, data, error):
        self.reply.emit(json.dumps({'id': request_id, 'data': json.loads(data), 'error': error}, ensure_ascii=False))

    @Slot(str)
    def invoke(self, encoded):
        request_id = None
        try:
            request = json.loads(encoded)
            request_id, method = request['id'], request['method']
            payload = request.get('payload') or {}
            controller = self.controller
            if method.startswith('history.') and method != 'history.clear' and controller.history_clear is not None:
                # Defer reads/settings as well: they can otherwise block on the delete lock.
                self.history_waiting.append(encoded)
                return
            result = None
            if method == 'snapshot':
                controller.flush_records()
                result = {'service': controller.status(), 'requests': [public_record(item) for item in reversed(controller.records.values())],
                          'logs': controller.logs, 'trayEnabled': self.window.tray_enabled}
            elif method == 'start':
                controller.start()
            elif method == 'stop':
                controller.stop()
            elif method == 'restart':
                if controller.service != 'running':
                    raise ValueError('服务尚未运行。')
                controller.stop(restart=True)
            elif method == 'history.load':
                result = public_history(controller.store.load(summary=True))
            elif method == 'history.detail':
                record = controller.store.detail(payload.get('id'))
                result = {**record, 'snapshot': public_record(record['snapshot'])} if record else None
            elif method == 'history.configure':
                result = controller.configure_history(payload)
            elif method == 'history.delete':
                result = controller.delete_history(payload)
            elif method == 'history.clear':
                controller.clear_history(request_id)
                return
            elif method == 'replay':
                controller.replay(request_id, payload)
                return
            elif method == 'interrupt':
                controller.interrupt(request_id, payload)
                return
            elif method == 'openAdmin':
                if not controller.healthy:
                    raise ValueError('接口尚未就绪，请先启动服务。')
                QDesktopServices.openUrl(QUrl(controller.address + '/admin'))
            elif method == 'copy':
                QApplication.clipboard().setText(str(payload.get('text', '')))
            elif method == 'traySetting':
                self.window.tray_enabled = payload.get('enabled') is True
                self.window.settings.setValue('trayEnabled', self.window.tray_enabled)
            elif method == 'hide':
                self.window.hide_to_tray()
            elif method == 'exit':
                self.window.request_exit()
            else:
                raise ValueError('未知桌面操作。')
            self.result(request_id, json.dumps(result, ensure_ascii=False), '')
        except Exception as exc:
            self.result(request_id, 'null', str(exc))


class ManagerWindow(ChromeWindow):
    def __init__(self, data_dir, host=None, port=None, service_data_dir=None):
        super().__init__()
        self.setWindowTitle('AI Proxy · 桌面服务管理器')
        self.setWindowIcon(app_icon())
        self.resize(1120, 780)
        self.setMinimumSize(780, 580)
        self.settings = QSettings(str(Path(data_dir) / 'window.ini'), QSettings.Format.IniFormat)
        self.tray_enabled = self.settings.value('trayEnabled', True, type=bool)
        self.exiting = False
        self.controller = ServiceController(data_dir, host, port, service_data_dir)
        self.controller.stopped.connect(self.finish_exit)
        self.controller.history_idle.connect(self.finish_exit)
        self.controller.service_changed.connect(self.update_tray)
        self.view = QWebEngineView(self)
        self.view.setContextMenuPolicy(Qt.ContextMenuPolicy.NoContextMenu)
        self.profile = QWebEngineProfile('ai-proxy-desktop', self)
        self.profile.setPersistentStoragePath(str(Path(data_dir) / 'web'))
        self.profile.setCachePath(str(Path(data_dir) / 'cache'))
        self.page = LocalPage(self.profile, self.view)
        self.page.settings().setAttribute(QWebEngineSettings.WebAttribute.LocalContentCanAccessRemoteUrls, False)
        self.view.setPage(self.page)
        self.channel = QWebChannel(self.page)
        self.bridge = Bridge(self)
        self.channel.registerObject('desktop', self.bridge)
        self.page.setWebChannel(self.channel)
        self.set_chrome_content(self.view)
        self.view.loadFinished.connect(self.initial_health)
        self.view.setUrl(QUrl.fromLocalFile(str(Path(__file__).parent / 'web' / 'index.html')))
        self.tray = QSystemTrayIcon(self.windowIcon(), self)
        self.menu = QMenu(self)
        self.open_action = self.menu.addAction('打开主窗口', self.restore)
        self.menu.addSeparator()
        self.start_action = self.menu.addAction('启动服务', lambda: self.tray_control('start'))
        self.restart_action = self.menu.addAction('重启服务', lambda: self.tray_control('restart'))
        self.stop_action = self.menu.addAction('停止服务', lambda: self.tray_control('stop'))
        self.menu.addSeparator()
        self.menu.addAction('配置管理', lambda: QDesktopServices.openUrl(QUrl(self.controller.address + '/admin')))
        self.menu.addSeparator()
        self.menu.addAction('退出管理器并停止服务', self.request_exit)
        self.tray.setContextMenu(self.menu)
        self.tray.activated.connect(lambda reason: self.restore() if reason in (QSystemTrayIcon.ActivationReason.Trigger, QSystemTrayIcon.ActivationReason.DoubleClick) else None)
        self.tray.setToolTip('AI Proxy · 已停止')
        self.tray.show()
        self.update_tray(self.controller.status())
        geometry = self.settings.value('geometry')
        if geometry:
            self.restoreGeometry(geometry)

    def initial_health(self, success):
        if success:
            self.controller.check_health()

    def update_tray(self, info):
        status = info['service']
        names = {'stopped': '已停止', 'starting': '启动中', 'running': '运行中', 'stopping': '停止中', 'restarting': '重启中', 'external': '端口已占用'}
        self.tray.setToolTip('AI Proxy · ' + names.get(status, status))
        self.start_action.setEnabled(status == 'stopped')
        self.stop_action.setEnabled(status == 'running')
        self.restart_action.setEnabled(status == 'running')

    def tray_control(self, action):
        if action in ('stop', 'restart') and any(item['status'] == 'running' for item in self.controller.records.values()):
            if QMessageBox.question(self, '确认服务操作', '当前有请求正在进行，继续操作会中断这些请求。是否继续？',
                                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No) != QMessageBox.StandardButton.Yes:
                return
        try:
            if action == 'start':
                self.controller.start()
            else:
                self.controller.stop(restart=action == 'restart')
        except ValueError as exc:
            self.controller.log('ERROR', str(exc))
            self.restore()

    def restore(self):
        self.restore_window()

    def hide_to_tray(self):
        if not QSystemTrayIcon.isSystemTrayAvailable():
            self.showMinimized()
            return
        self.hide()

    def closeEvent(self, event):
        self.settings.setValue('geometry', self.saveGeometry())
        if self.exiting:
            event.accept()
        elif self.tray_enabled and QSystemTrayIcon.isSystemTrayAvailable():
            self.hide_to_tray()
            event.ignore()
        else:
            event.ignore()
            self.request_exit()

    def request_exit(self):
        if self.exiting:
            return
        if self.controller.process.state() != self.controller.process.ProcessState.NotRunning:
            if QMessageBox.question(self, '退出管理器', '退出后将停止由管理器启动的服务，进行中的请求会中断。是否退出？',
                                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No) != QMessageBox.StandardButton.Yes:
                return
        self.exiting = True
        self.settings.setValue('geometry', self.saveGeometry())
        self.controller.restart_pending = False
        self.controller.stop()
        self.finish_exit()

    def finish_exit(self):
        if self.exiting and self.controller.history_clear is None and self.controller.process.state() == self.controller.process.ProcessState.NotRunning:
            self.tray.hide()
            QApplication.instance().quit()


def single_instance(data_dir, app, *, start_service=False):
    name = 'ai-proxy-desktop-' + hashlib.sha256(str(Path(data_dir).resolve()).lower().encode()).hexdigest()[:20]
    connection = QLocalSocket()
    connection.connectToServer(name)
    if connection.waitForConnected(300):
        connection.write(b'activate:start-service\n' if start_service else b'activate\n')
        connection.waitForBytesWritten(300)
        connection.disconnectFromServer()
        return None
    QLocalServer.removeServer(name)
    server = QLocalServer(app)
    if not server.listen(name):
        raise RuntimeError('无法创建桌面管理器单实例锁。')
    return server
