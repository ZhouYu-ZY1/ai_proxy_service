"""Regression coverage for desktop startup and duplicate launch activation."""
from types import SimpleNamespace
from pathlib import Path
import os
import subprocess
import sys
import unittest
from unittest.mock import Mock

from desktop_app import activate_manager, parse_args


class DesktopLaunchTests(unittest.TestCase):
    def window(self, state='stopped'):
        return SimpleNamespace(restore=Mock(), exiting=False, controller=SimpleNamespace(service=state, start=Mock(), log=Mock()))

    def test_auto_start_is_explicit(self):
        self.assertFalse(parse_args([]).start_service)
        self.assertTrue(parse_args(['--start-service']).start_service)

    def test_auto_start_restores_window_and_starts_service(self):
        window = self.window()
        activate_manager(window, start_service=True)
        window.restore.assert_called_once()
        window.controller.start.assert_called_once()

    def test_repeated_launch_does_not_duplicate_running_or_busy_service(self):
        for state in ('running', 'starting', 'stopping', 'restarting'):
            window = self.window(state)
            activate_manager(window, start_service=True)
            window.restore.assert_called_once()
            window.controller.start.assert_not_called()

    def test_ordinary_launch_only_opens_window(self):
        window = self.window()
        activate_manager(window)
        window.restore.assert_called_once()
        window.controller.start.assert_not_called()

    def test_occupied_port_is_reported_without_hiding_window(self):
        window = self.window('external')
        window.controller.start.side_effect = ValueError('port occupied')
        activate_manager(window, start_service=True)
        window.restore.assert_called_once()
        window.controller.log.assert_called_once_with('ERROR', '自动启动服务失败：port occupied')

    @unittest.skipUnless(sys.platform == 'win32', 'Windows taskbar identity regression')
    def test_startup_sets_own_taskbar_identity_before_creating_qt_application(self):
        self.run_startup_check('''
def create_application(args):
    shell32 = ctypes.windll.shell32
    shell32.GetCurrentProcessExplicitAppUserModelID.argtypes = [ctypes.POINTER(ctypes.c_void_p)]
    identity = ctypes.c_void_p()
    result = shell32.GetCurrentProcessExplicitAppUserModelID(ctypes.byref(identity))
    assert result == 0, 'No explicit taskbar identity; Windows can group this window under Python'
    try:
        assert ctypes.wstring_at(identity.value) == 'AIProxy.Desktop.Manager'
    finally:
        ctypes.windll.ole32.CoTaskMemFree.argtypes = [ctypes.c_void_p]
        ctypes.windll.ole32.CoTaskMemFree(identity)
    return application
''')

    def test_startup_provides_the_mint_icon_as_the_application_default(self):
        self.run_startup_check('''
def create_application(args):
    return application
''', '''
application.setWindowIcon.assert_called_once()
icon = application.setWindowIcon.call_args.args[0]
assert not icon.isNull(), 'Application taskbar icon must load from the desktop icon asset'
image = icon.pixmap(32, 32).toImage()
mint = sum(1 for y in range(image.height()) for x in range(image.width())
           if (lambda color: color.alpha() > 200 and color.green() > color.red() + 30
               and color.green() > color.blue() + 10)(image.pixelColor(x, y)))
assert mint > image.width() * image.height() * .4
''')

    def run_startup_check(self, create_application, assertion=''):
        script = '''
import ctypes
import tempfile
from unittest.mock import Mock, patch
from PySide6.QtWidgets import QApplication
import desktop_app

qt = QApplication([])
application = Mock()
application.exec.return_value = 0
''' + create_application + '''
with tempfile.TemporaryDirectory() as directory:
    with patch('sys.argv', ['desktop_app.py', '--data-dir', directory]), \
         patch('PySide6.QtWidgets.QApplication', side_effect=create_application), \
         patch('desktop.window.ManagerWindow'), patch('desktop.window.single_instance', return_value=Mock()):
        assert desktop_app.main() == 0
''' + assertion
        result = subprocess.run([sys.executable, '-c', script], cwd=Path(__file__).resolve().parents[1],
                                env={**os.environ, 'QT_QPA_PLATFORM': 'offscreen'}, capture_output=True,
                                text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


if __name__ == '__main__':
    unittest.main()
