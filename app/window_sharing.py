"""Apply a per-window capture preference without changing local visibility or input."""

from __future__ import annotations

import ctypes
import sys
from functools import cache
from typing import Any

from PySide6.QtCore import QEvent, QObject, QTimer
from PySide6.QtWidgets import QApplication, QWidget


def _platform(app: QApplication) -> str:
    # Only the Cocoa plugin returns an NSView from a Qt window ID. In particular
    # never pass an offscreen test double or a foreign handle to Objective-C.
    plugin = app.platformName()
    if sys.platform == "darwin" and plugin == "cocoa":
        return "mac"
    if sys.platform == "win32" and plugin == "windows" and sys.getwindowsversion().build >= 19041:
        return "windows"
    return ""


def _mac_window(view_id: int):
    import objc

    return objc.objc_object(c_void_p=ctypes.c_void_p(view_id)).window()


def _apply_mac(window, enabled: bool) -> bool:
    """Read back the property, which does not certify a third-party capture stream."""
    if window is None:
        return False
    # NSWindowSharingNone / NSWindowSharingReadOnly. Do not touch the window
    # level, hit testing, opacity, focus, or its position in the window list.
    expected = 0 if enabled else 1
    if window.sharingType() != expected:
        window.setSharingType_(expected)
    return window.sharingType() == expected


@cache
def _windows_api():
    from ctypes import wintypes

    user = ctypes.WinDLL("user32", use_last_error=True)
    write = user.SetWindowDisplayAffinity
    read = user.GetWindowDisplayAffinity
    write.argtypes = [wintypes.HWND, wintypes.DWORD]
    read.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    write.restype = read.restype = wintypes.BOOL
    return write, read


def _apply_windows(hwnd: int, enabled: bool) -> bool:
    from ctypes import wintypes

    write, read = _windows_api()
    expected = 0x11 if enabled else 0  # WDA_EXCLUDEFROMCAPTURE / WDA_NONE
    current = wintypes.DWORD()
    if read(hwnd, ctypes.byref(current)) and current.value == expected:
        return True
    if not write(hwnd, expected):
        return False
    # Some non-layered windows support the setter but cannot be read back.
    return bool(read(hwnd, ctypes.byref(current))) and current.value == expected


class WindowSharing(QObject):
    """Cover the native WebKit console and Qt top-level widgets in this process."""

    def __init__(self, app: QApplication, panel: Any, parent: QObject) -> None:
        super().__init__(parent)
        self.app = app
        self.panel = panel
        self.platform = _platform(app)
        self.enabled = False
        self._busy = False
        self._last_status = None
        self._recheck = QTimer(self)
        self._recheck.setSingleShot(True)
        self._recheck.timeout.connect(self._sync)

    def _report(self, state: str, detail: str) -> None:
        if self._last_status != (state, detail):
            self._last_status = (state, detail)
            self.panel.set_capture_status(state, detail)

    def set_enabled(self, enabled: bool) -> None:
        previous = self.enabled
        self.enabled = enabled
        if not enabled and not previous:
            self._report("off", "防共享已关闭")
            return
        if not self.platform:
            if enabled:
                self._report("unsupported", "当前系统或窗口环境不支持防共享")
            else:
                self._report("off", "防共享已关闭")
            return
        if enabled and not previous:
            self.app.installEventFilter(self)
        elif not enabled:
            self.close()
        self._sync()

    def close(self) -> None:
        self._recheck.stop()
        self.app.removeEventFilter(self)

    def eventFilter(self, obj, event) -> bool:
        # QWidget.Show is delivered before the native window is mapped.
        # A changed WinId may also mean an existing NSView gained a new host.
        if (
            event.type() in (QEvent.Type.Show, QEvent.Type.WinIdChange)
            and isinstance(obj, QWidget)
            and obj.isWindow()
            and not self._busy
        ):
            if obj.internalWinId():
                self._sync()
            # Qt can finish attaching the view to its NSWindow after the event.
            self._recheck.start(0)
        return False

    def _sync(self) -> None:
        if self._busy:
            return
        self._busy = True
        try:
            results = []
            if self.platform == "mac" and not isinstance(self.panel, QWidget):
                try:
                    results.append(_apply_mac(self.panel.native_window, self.enabled))
                except Exception:
                    results.append(False)
            for widget in self.app.topLevelWidgets():
                try:
                    # Using winId() here would create a native handle for a hidden
                    # widget, or recreate a window while Qt is destroying it.
                    handle = int(widget.internalWinId())
                    if not handle:
                        if widget.isVisible():
                            results.append(False)
                        continue
                    if self.platform == "mac":
                        results.append(_apply_mac(_mac_window(handle), self.enabled))
                    else:
                        results.append(_apply_windows(handle, self.enabled))
                except Exception:
                    # A native bridge failure must neither escape a Qt event
                    # callback nor prevent the remaining windows being updated.
                    results.append(False)
            if not all(results):
                action = "排除" if self.enabled else "恢复"
                self._report("failed", f"有 {results.count(False)} 个窗口未能确认{action}共享")
            elif not self.enabled:
                self._report("off", "防共享已关闭")
            elif not results:
                self._report("pending", "等待窗口创建")
            else:
                self._report("applied", "已确认本机窗口属性")
        finally:
            self._busy = False
