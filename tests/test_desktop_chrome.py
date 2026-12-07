"""Permanent regression coverage for the custom desktop window frame."""
import os
import unittest
from unittest.mock import Mock, patch

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

try:
    from PySide6.QtCore import QPoint, Qt
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QApplication, QLabel
except ImportError:
    QApplication = None


@unittest.skipIf(QApplication is None, 'Install requirements-desktop.txt for window tests')
class DesktopChromeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from desktop.chrome import ChromeWindow

        cls.window_class = ChromeWindow
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.window = self.window_class()
        self.window.setMinimumSize(360, 240)
        self.window.resize(720, 520)
        self.window.set_chrome_content(QLabel('Live request content'))
        self.window.show()
        self.app.processEvents()

    def tearDown(self):
        self.window.close()
        self.window.deleteLater()
        self.app.processEvents()

    def test_normal_window_has_transparent_corners_and_visible_external_shadow(self):
        self.assertTrue(self.window.windowFlags() & Qt.WindowType.FramelessWindowHint)
        self.assertTrue(self.window.testAttribute(Qt.WidgetAttribute.WA_TranslucentBackground))
        picture = self.window.grab().toImage()
        self.assertEqual(picture.pixelColor(0, 0).alpha(), 0)
        self.assertGreater(picture.pixelColor(12, picture.height() // 2).alpha(), 0)
        self.assertEqual(picture.pixelColor(picture.width() // 2, picture.height() // 2).alpha(), 255)

    def test_minimize_button_minimizes_only_the_window_and_restores_content(self):
        content = self.window.chrome_content
        QTest.mouseClick(self.window.title_bar.minimize_button, Qt.MouseButton.LeftButton)
        self.app.processEvents()
        self.assertTrue(self.window.isMinimized())
        self.window.restore_window()
        self.app.processEvents()
        self.assertFalse(self.window.isMinimized())
        self.assertIs(self.window.chrome_content, content)
        self.assertEqual(content.text(), 'Live request content')

    def test_maximize_button_uses_normal_maximize_and_restores_original_size(self):
        original = self.window.geometry()
        QTest.mouseClick(self.window.title_bar.maximize_button, Qt.MouseButton.LeftButton)
        self.app.processEvents()
        self.assertTrue(self.window.isMaximized())
        self.assertFalse(self.window.isFullScreen())
        self.assertEqual(self.window.title_bar.maximize_button.toolTip(), '还原')
        self.assertEqual(self.window.surface.geometry(), self.window.rect())
        QTest.mouseClick(self.window.title_bar.maximize_button, Qt.MouseButton.LeftButton)
        self.app.processEvents()
        self.assertFalse(self.window.isMaximized())
        self.assertEqual(self.window.geometry(), original)
        self.assertEqual(self.window.title_bar.maximize_button.toolTip(), '最大化')

    def test_restoring_from_tray_preserves_maximized_state(self):
        self.window.toggle_maximized()
        self.window.hide()
        self.window.restore_window()
        self.app.processEvents()
        self.assertTrue(self.window.isVisible())
        self.assertTrue(self.window.isMaximized())
        self.assertFalse(self.window.isFullScreen())

    def test_title_bar_double_click_toggles_maximize(self):
        QTest.mouseDClick(self.window.title_bar, Qt.MouseButton.LeftButton, pos=QPoint(300, 20))
        self.app.processEvents()
        self.assertTrue(self.window.isMaximized())
        QTest.mouseDClick(self.window.title_bar, Qt.MouseButton.LeftButton, pos=QPoint(300, 20))
        self.app.processEvents()
        self.assertFalse(self.window.isMaximized())

    def test_close_button_uses_existing_close_event_policy(self):
        with patch.object(self.window, 'close', wraps=self.window.close) as close:
            QTest.mouseClick(self.window.title_bar.close_button, Qt.MouseButton.LeftButton)
            self.app.processEvents()
            close.assert_called_once()
        self.assertFalse(self.window.isVisible())

    def test_resize_edges_include_corners_and_are_disabled_when_maximized(self):
        self.assertEqual(self.window.resize_edges(QPoint(12, 12)), Qt.Edge.TopEdge | Qt.Edge.LeftEdge)
        self.assertEqual(self.window.resize_edges(QPoint(12, 250)), Qt.Edge.LeftEdge)
        self.assertEqual(self.window.resize_edges(QPoint(710, 510)), Qt.Edge.BottomEdge | Qt.Edge.RightEdge)
        self.assertFalse(self.window.resize_edges(QPoint(200, 150)))
        self.window.toggle_maximized()
        self.app.processEvents()
        self.assertFalse(self.window.resize_edges(QPoint(1, 1)))

    def test_drag_starts_a_system_move_without_starting_on_control_buttons(self):
        handle = Mock()
        handle.startSystemMove.return_value = True
        with patch.object(self.window, 'windowHandle', return_value=handle):
            QTest.mousePress(self.window.title_bar, Qt.MouseButton.LeftButton, pos=QPoint(300, 20))
            QTest.mouseRelease(self.window.title_bar, Qt.MouseButton.LeftButton, pos=QPoint(300, 20))
        handle.startSystemMove.assert_called_once()
        self.assertFalse(handle.startSystemResize.called)

    def test_windows_work_area_bounds_preserve_taskbar_on_offset_monitors(self):
        from desktop.chrome import work_area_bounds

        self.assertEqual(work_area_bounds((0, 0, 1920, 1080), (0, 0, 1920, 1040)), (0, 0, 1920, 1040))
        self.assertEqual(work_area_bounds((-1920, 0, 0, 1080), (-1880, 0, 0, 1080)), (40, 0, 1880, 1080))
        self.assertEqual(work_area_bounds((1920, -200, 4480, 1240), (1920, -200, 4480, 1192)), (0, 0, 2560, 1392))


if __name__ == '__main__':
    unittest.main()
