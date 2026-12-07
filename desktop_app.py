"""Run with python desktop_app.py, or double-click start-manager.vbs on Windows."""
import argparse
from pathlib import Path
import sys


def parse_args(args=None):
    parser = argparse.ArgumentParser(description='AI Proxy 桌面服务管理器')
    parser.add_argument('--data-dir', type=Path, default=Path(__file__).resolve().parent / 'data' / 'desktop')
    parser.add_argument('--host')
    parser.add_argument('--port', type=int)
    parser.add_argument('--start-service', action='store_true', help='显示主窗口并自动启动代理服务')
    parser.add_argument('--service-data-dir', type=Path, help=argparse.SUPPRESS)
    return parser.parse_args(args)


def activate_manager(window, start_service=False):
    if window.exiting:
        return
    window.restore()
    if start_service and window.controller.service in ('stopped', 'external'):
        try:
            window.controller.start()
        except ValueError as exc:
            window.controller.log('ERROR', f'自动启动服务失败：{exc}')


def main():
    options = parse_args()
    if sys.platform == 'win32':
        import ctypes
        set_app_id = ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID
        set_app_id.argtypes = [ctypes.c_wchar_p]
        set_app_id('AIProxy.Desktop.Manager')
    try:
        from PySide6.QtCore import QTimer
        from PySide6.QtWidgets import QApplication
        from desktop.window import ManagerWindow, app_icon, single_instance
    except ImportError:
        print('请先安装桌面依赖：python -m pip install -r requirements-desktop.txt', file=sys.stderr)
        return 1
    app = QApplication(sys.argv[:1])
    app.setApplicationName('AI Proxy')
    app.setOrganizationName('AI Proxy Service')
    app.setWindowIcon(app_icon())
    app.setQuitOnLastWindowClosed(False)
    options.data_dir.mkdir(parents=True, exist_ok=True)
    server = single_instance(options.data_dir, app, start_service=options.start_service)
    if server is None:
        return 0
    window = ManagerWindow(options.data_dir, options.host, options.port, options.service_data_dir)

    def receive_activation(connection):
        if not connection.canReadLine():
            return
        command = bytes(connection.readLine()).strip()
        if command in (b'activate', b'activate:start-service'):
            activate_manager(window, start_service=command == b'activate:start-service')
        connection.disconnectFromServer()

    def activate():
        while server.hasPendingConnections():
            connection = server.nextPendingConnection()
            connection.readyRead.connect(lambda connection=connection: receive_activation(connection))
            connection.disconnected.connect(connection.deleteLater)
            receive_activation(connection)
    server.newConnection.connect(activate)
    window.show()
    if options.start_service:
        QTimer.singleShot(0, lambda: activate_manager(window, start_service=True))
    return app.exec()


if __name__ == '__main__':
    raise SystemExit(main())
