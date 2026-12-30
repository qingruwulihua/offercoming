"""Exercise real Qt fallback startup, signal wiring and system quit in temporary storage."""

from __future__ import annotations

import copy
import os
import sys
import tempfile
from pathlib import Path
from unittest.mock import Mock, patch

os.environ["QT_QPA_PLATFORM"] = "offscreen"
if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def smoke():
    from PySide6.QtCore import QTimer
    from PySide6.QtWidgets import QApplication
    from app import app, config, control, talking_points
    from app.ui import pages
    from app.history import HistoryStore
    from main import _ApplicationFilter

    qt = QApplication([])
    qt.setQuitOnLastWindowClosed(False)

    with (
        tempfile.TemporaryDirectory() as tmp,
        patch.dict(os.environ, {"COPILOT_CONFIG": str(Path(tmp) / "config.json")}),
        patch.object(config, "KNOWLEDGE_FILE", Path(tmp) / "profile.md"),
        patch.object(config, "COMPANY_DIR", Path(tmp) / "companies"),
        patch.object(talking_points, "POINTS_DIR", Path(tmp) / "points"),
        patch.object(pages, "APP_DIR", Path(tmp), create=True),
        patch.object(control, "APP_DIR", Path(tmp)),
        patch.multiple(
            app,
            HistoryStore=lambda: HistoryStore(Path(tmp) / "offline.db"),
            WebControlPanel=Mock(side_effect=ImportError("non-WebKit test")),
        ),
        patch.object(app, "QSystemTrayIcon") as tray_class,
    ):
        tray_class.isSystemTrayAvailable.return_value = True
        tray_class.return_value.isVisible.return_value = True
        initial = copy.deepcopy(config.DEFAULT_CONFIG)
        initial["ui"]["stealth_mode"] = True
        c = app.CopilotApp(qt, initial)
        guard = _ApplicationFilter(c)
        qt.installEventFilter(guard)
        if not isinstance(c.panel, control.ControlPanel):
            raise AssertionError("Qt fallback was not installed")
        c.panel.show()
        c.panel.overlay_toggle.emit()
        c.panel.talking_points_toggle.emit()
        surfaces = (c.panel, c.overlay, c.tp_window)
        if c.sharing_hidden or not all(w.isVisible() for w in surfaces):
            raise AssertionError("Legacy preferences blocked ordinary display")
        if "不支持" not in c.panel.stealth_top_btn.text() or not c.panel.stealth_check.isChecked():
            raise AssertionError("Offscreen platform must not claim capture protection")
        c.overlay._adjust_font(1)
        zoom = c.overlay._font_size
        c.panel.stealth_top_btn.click()
        if config.load_config()["ui"]["stealth_mode"] or c.window_sharing.enabled:
            raise AssertionError("Sidebar preference was not disabled")
        c.panel.stealth_check.click()
        if not config.load_config()["ui"]["stealth_mode"] or not c.window_sharing.enabled:
            raise AssertionError("Settings preference was not persisted")
        if c.overlay._font_size != zoom or c.sharing_hidden or not all(w.isVisible() for w in surfaces):
            raise AssertionError("Capture preference changed local visibility or live zoom")
        c.panel.share_btn.click()
        if not c.sharing_hidden or any(w.isVisible() for w in surfaces):
            raise AssertionError("Desktop surfaces were not tucked away")
        c._overlay_begin("sample")
        c.overlay.append("first")
        c._overlay_begin("sample")
        c.overlay.append("second")
        c.overlay.finish()
        c.panel.overlay_toggle.emit()
        c.panel.talking_points_toggle.emit()
        qt.processEvents()
        if c.overlay._buffer != "second" or any(w.isVisible() for w in surfaces):
            raise AssertionError("Auto answers or toggles reopened a window or mixed buffers")
        c._panel_action.trigger()
        if not c.panel.isVisible() or c.overlay.isVisible() or c.tp_window.isVisible() or c.sharing_hidden:
            raise AssertionError("The explicit tray action should restore only the panel")
        c.panel.bookmark_requested.emit()
        if len(c.history.list_sessions()) != 1 or c.history.list_sessions()[0]["active"]:
            raise AssertionError("Standalone bookmark could not be archived")
        c.panel.clear_context_requested.emit()
        QTimer.singleShot(20, qt.quit)
        QTimer.singleShot(5000, lambda: qt.exit(23))
        result = qt.exec()
        if result or not c._quit_ready or not config.config_path().is_file():
            raise AssertionError("System quit did not drain and persist layout")
        if not config.load_config()["ui"]["stealth_mode"]:
            raise AssertionError("Tucking windows or quitting lost the capture preference")
        print("QT_LIFECYCLE_OK fallback, sharing preference, zoom, hide, answers, restore, bookmark, clear, exit")


if __name__ == "__main__":
    smoke()
