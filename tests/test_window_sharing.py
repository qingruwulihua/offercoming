"""Check window coverage and error handling without assigning real native handles."""

import os
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtCore import QObject
from PySide6.QtWidgets import QApplication

from app import window_sharing as sharing


class Host:
    def __init__(self, value=1):
        self.value = value
        self.writes = []

    def sharingType(self):  # noqa: N802
        return self.value

    def setSharingType_(self, value):  # noqa: N802
        self.writes.append(value)
        self.value = value


def widget(handle, visible=True):
    return SimpleNamespace(internalWinId=lambda: handle, isVisible=lambda: visible)


class WindowSharingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.qt = QApplication.instance() or QApplication([])

    def setUp(self):
        self.owner = QObject()
        self.app = Mock()
        self.app.platformName.return_value = "offscreen"
        self.app.topLevelWidgets.return_value = []
        self.web = Host()
        self.panel = SimpleNamespace(native_window=self.web, set_capture_status=Mock())
        self.manager = sharing.WindowSharing(self.app, self.panel, self.owner)
        self.addCleanup(self.manager.close)
        self.manager.platform = "mac"

    def check_state(self, expected):
        self.assertEqual(self.panel.set_capture_status.call_args.args[0], expected)

    def test_off_does_not_force_native_handles_or_write_defaults(self):
        self.manager.set_enabled(False)
        self.app.topLevelWidgets.assert_not_called()
        self.assertEqual(self.web.writes, [])
        self.check_state("off")

    def test_unsupported_does_not_attempt_native_calls(self):
        self.manager.platform = sharing._platform(self.app)
        self.manager.set_enabled(True)
        self.check_state("unsupported")
        self.app.installEventFilter.assert_not_called()
        self.manager.set_enabled(False)
        self.check_state("off")
        self.assertEqual(self.web.writes, [])

    def test_existing_native_console_qt_hidden_and_new_windows(self):
        hosts = {4: Host(), 5: Host()}
        self.app.topLevelWidgets.return_value = [widget(4), widget(0, False)]
        with patch.object(sharing, "_mac_window", side_effect=hosts.get):
            self.manager.set_enabled(True)
            self.check_state("applied")
            self.app.installEventFilter.assert_called_once_with(self.manager)
            self.assertEqual(self.web.writes, [0])
            self.assertEqual(hosts[4].writes, [0])
            self.app.topLevelWidgets.return_value = [widget(4, False), widget(5)]
            self.manager._sync()
            self.assertEqual(hosts[4].writes, [0])
            self.assertEqual(hosts[5].value, 0)
            self.manager.set_enabled(False)
            self.check_state("off")
            self.assertEqual(self.web.writes, [0, 1])
            self.assertEqual(hosts[4].writes, [0, 1])
            self.assertEqual(hosts[5].writes, [0, 1])
            self.app.removeEventFilter.assert_called_once_with(self.manager)

    def test_failure_does_not_skip_other_windows_or_claim_success(self):
        ignored = Host()
        ignored.setSharingType_ = Mock()
        broken = Host()
        broken.setSharingType_ = Mock(side_effect=RuntimeError("fixture"))
        good = Host()
        self.app.topLevelWidgets.return_value = [widget(i) for i in range(1, 5)]
        mapping = {1: ignored, 2: broken, 3: None, 4: good}
        with patch.object(sharing, "_mac_window", side_effect=mapping.get):
            self.manager.set_enabled(True)
            self.check_state("failed")
            self.assertIn("3", self.panel.set_capture_status.call_args.args[1])
            self.assertEqual(good.value, 0)
            self.app.topLevelWidgets.return_value = [widget(4)]
            self.manager._sync()
            self.check_state("applied")
            good.setSharingType_ = Mock()
            self.manager.set_enabled(False)
            self.check_state("failed")
            self.assertEqual(self.web.value, 1)

    def test_missing_native_panel_or_visible_handle_is_not_success(self):
        self.panel.native_window = None
        self.manager.set_enabled(True)
        self.check_state("failed")
        self.panel.native_window = self.web
        self.app.topLevelWidgets.return_value = [widget(0)]
        self.manager._sync()
        self.check_state("failed")

    def test_windows_native_flags_are_checked_in_both_directions(self):
        applied = {32: 0}

        def write(handle, value):
            applied[handle] = value
            return True

        def read(handle, output):
            output._obj.value = applied[handle]
            return True

        self.manager.platform = "windows"
        self.app.topLevelWidgets.return_value = [widget(32)]
        with patch.object(sharing, "_windows_api", return_value=(write, read)):
            self.manager.set_enabled(True)
            self.check_state("applied")
            self.assertEqual(applied[32], 0x11)
            self.manager.set_enabled(False)
            self.check_state("off")
            self.assertEqual(applied[32], 0)
        with patch.object(sharing, "_windows_api", return_value=(Mock(return_value=True), read)):
            self.assertFalse(sharing._apply_windows(32, True))

    def test_available_only_on_supported_plugins_and_windows_versions(self):
        with patch.object(sharing.sys, "platform", "darwin"):
            self.app.platformName.return_value = "windows"
            self.assertFalse(sharing._platform(self.app))
            self.app.platformName.return_value = "cocoa"
            self.assertEqual(sharing._platform(self.app), "mac")
        self.app.platformName.return_value = "windows"
        with (
            patch.object(sharing.sys, "platform", "win32"),
            patch.object(sharing.sys, "getwindowsversion", create=True) as version,
        ):
            version.return_value.build = 18363
            self.assertFalse(sharing._platform(self.app))
            version.return_value.build = 19041
            self.assertEqual(sharing._platform(self.app), "windows")


if __name__ == "__main__":
    unittest.main()
