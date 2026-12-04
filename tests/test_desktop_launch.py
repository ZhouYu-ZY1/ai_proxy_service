"""Regression coverage for desktop startup and duplicate launch activation."""
from types import SimpleNamespace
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


if __name__ == '__main__':
    unittest.main()
