"""Cocoa window-property and interaction checks. No screen capture, accounts or devices."""

from __future__ import annotations

import copy
import os
import sys
from pathlib import Path
from unittest.mock import Mock

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def smoke():
    if sys.platform != "darwin":
        raise SystemExit("This check needs Cocoa")
    import AppKit
    from PySide6.QtCore import QObject, Qt
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QApplication, QToolButton, QWidget

    from app.config import DEFAULT_CONFIG
    from app.overlay import OverlayWindow
    from app.remote_dialog import RemoteDialog
    from app.window_sharing import WindowSharing, _mac_window

    qt = QApplication.instance() or QApplication([])
    assert qt.platformName() == "cocoa"
    qt.setQuitOnLastWindowClosed(False)
    AppKit.NSApplication.sharedApplication().setActivationPolicy_(AppKit.NSApplicationActivationPolicyAccessory)
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["ui"].update(width=420, height=240)
    # Optional unattended mode still exercises real Cocoa handles and Qt clicks.
    transparent = "--transparent" in sys.argv
    if transparent:
        cfg["ui"]["opacity"] = 0.0
    owner = QObject()
    panel = QWidget()
    panel.set_capture_status = Mock()
    policy = WindowSharing(qt, panel, owner)
    panel.setAttribute(Qt.WA_ShowWithoutActivating)
    panel.setWindowOpacity(0.0)
    overlay = OverlayWindow(cfg)
    pairing = RemoteDialog("http://127.0.0.1/fixture")
    pairing.setWindowOpacity(0.0)
    pairing.setAttribute(Qt.WA_ShowWithoutActivating)
    windows = [panel, overlay, pairing]

    def host(widget):
        assert widget.internalWinId()
        return _mac_window(int(widget.internalWinId()))

    def verify(widgets, on):
        for w in widgets:
            assert w.isVisible() and host(w).isVisible()
            assert host(w).sharingType() == (0 if on else 1), type(w).__name__
        assert panel.set_capture_status.call_args.args[0] == ("applied" if on else "off")

    try:
        policy.set_enabled(True)
        assert not any(w.internalWinId() for w in windows)
        panel.show()
        verify([panel], True)
        overlay.begin("合成内容测试")
        overlay.append("共享属性测试")
        overlay.finish()
        verify([panel, overlay], True)
        QTest.qWait(80)
        assert "共享属性测试" in overlay.view.toPlainText()
        alpha = host(overlay).alphaValue()
        assert (alpha == 0 if transparent else alpha > 0.9) and not host(overlay).ignoresMouseEvents()
        before = (overlay.geometry(), overlay.windowOpacity(), host(overlay).level())
        font_size = overlay._font_size
        button = next(b for b in overlay.findChildren(QToolButton) if b.text() == "A+")
        QTest.mouseClick(button, Qt.LeftButton)
        assert overlay._font_size == font_size + 1
        pairing.show()
        verify(windows, True)
        for enabled in (False, True):
            policy.set_enabled(enabled)
            qt.processEvents()
            verify(windows, enabled)
            assert (overlay.geometry(), overlay.windowOpacity(), host(overlay).level()) == before
        overlay.hide()
        host(overlay).setSharingType_(1)
        overlay.show_overlay()
        verify(windows, True)
        overlay.hide()
        overlay.destroy()
        assert not overlay.internalWinId()
        overlay.show_overlay()
        verify(windows, True)
        policy.set_enabled(False)
        qt.processEvents()
        verify(windows, False)
        print("COCOA_WINDOWS_OK", "transparent" if transparent else "visible",
              "Qt console, first show, update, click, pairing, toggle, re-show, recreate, restore")
    finally:
        policy.close()
        for window in reversed(windows):
            window.hide()
        qt.processEvents()


if __name__ == "__main__":
    os.environ["QT_QPA_PLATFORM"] = "cocoa"
    smoke()
