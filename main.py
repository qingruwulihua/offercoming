from __future__ import annotations

import importlib
import os
import sqlite3
import sys
from pathlib import Path

from PySide6.QtCore import QEvent, QLockFile, QObject, QStandardPaths
from PySide6.QtGui import QFont
from PySide6.QtWidgets import QApplication, QMessageBox

from app.app import CopilotApp
from app.config import APP_NAME, load_config, resource_path
from app.platform_mac import IS_MAC, default_ui_font, find_mac_helper


class _ApplicationFilter(QObject):
    """系统退出与托盘退出共用收尾流程，在 macOS 上支持 Dock 唤起。"""

    def __init__(self, controller: CopilotApp) -> None:
        super().__init__(controller)
        self._controller = controller

    def eventFilter(self, obj, event) -> bool:
        if (
            event.type() == QEvent.Type.Quit
            and obj is self._controller.app
            and not self._controller._quit_ready
        ):
            event.ignore()
            self._controller.shutdown()
            return True
        if IS_MAC and event.type() == QEvent.Type.ApplicationActivate:
            if (
                not self._controller.sharing_hidden
                and not self._controller._phone_active
                and not self._controller._shutting_down
                and not self._controller._capture_pending
                and not self._controller.panel.isVisible()
            ):
                self._controller.panel.show_and_focus()
        return False


def _check_window_sharing() -> None:
    """Exercise the packaged Cocoa bridge on an unshown synthetic Qt window."""
    from app.config import DEFAULT_CONFIG
    from app.overlay import OverlayWindow
    from app.window_sharing import WindowSharing, _mac_window

    class CheckWindow(OverlayWindow):
        state = ""

        def set_capture_status(self, state: str, detail: str) -> None:
            self.state = state

    overlay = CheckWindow(DEFAULT_CONFIG)
    policy = WindowSharing(QApplication.instance(), overlay, overlay)
    try:
        window = _mac_window(int(overlay.winId()))
        for enabled, expected in ((True, "applied"), (False, "off")):
            policy.set_enabled(enabled)
            if (overlay.state != expected or window.sharingType() != (0 if enabled else 1)
                    or overlay.isVisible() or window.isVisible()):
                raise RuntimeError("窗口共享属性读写自检失败")
        print("COCOA_SHARING_OK")
    finally:
        policy.close()
        overlay.destroy()


def _self_test() -> int:
    """使用合成资料自检，不打开设备、真实配置、服务或窗口。"""
    modules = [
        "pypdf",
        "pypdfium2",
        "jsonschema",
        "sherpa_onnx",
        "webrtcvad",
        "faster_whisper",
        "mss",
        "qrcode",
    ]
    if IS_MAC:
        modules.extend(["Vision", "Quartz", "WebKit", "Foundation", "AppKit", "sounddevice"])
        helper = find_mac_helper()
        if helper is None or not os.access(helper, os.X_OK):
            raise RuntimeError("应用内没有可执行的 mac_helper")
    for module in modules:
        importlib.import_module(module)
    for name in ("app/mobile.html", "app/web_ui/index.html"):
        if "<html" not in resource_path(name).read_text(encoding="utf-8").lower():
            raise RuntimeError(f"应用页面不可用 {name}")
    from app.llm import detect_cli_subscriptions
    from app.mcp_context import validate_binding

    cli = detect_cli_subscriptions()
    print("CLI_DETECTION", "codex=" + str(int(cli["codex_cli"])), "claude=" + str(int(cli["claude_cli"])))

    validate_binding(
        {"tool": "search", "query_key": "q", "arguments": {}, "scopes": ["interview"]},
        {
            "name": "search",
            "inputSchema": {"type": "object", "properties": {"q": {"type": "string"}}},
            "annotations": {"readOnlyHint": True},
        },
    )
    if IS_MAC:
        if QApplication.platformName() == "cocoa":
            _check_window_sharing()
        from tempfile import TemporaryDirectory
        from PIL import Image, ImageDraw, ImageFont
        from app.pdf_ocr import extract_pdf

        with TemporaryDirectory() as temp:
            sample = Path(temp) / "scan.pdf"
            font_path = Path("/System/Library/Fonts/STHeiti Medium.ttc")
            with Image.new("RGB", (1300, 510), "white") as image:
                paint = ImageDraw.Draw(image)
                if font_path.is_file():
                    paint.text(
                        (80, 115),
                        "项目管理 数据分析",
                        fill="black",
                        font=ImageFont.truetype(str(font_path), 68),
                    )
                paint.text(
                    (80, 268), "PROJECT ALPHA 2026", fill="black", font=ImageFont.load_default(size=72)
                )
                image.save(sample, format="PDF", resolution=180.0)
            result = extract_pdf(sample)
            if result.ocr_pages != 1 or "ALPHA" not in result.text.upper():
                raise RuntimeError("PDF 扫描页本机自检失败 " + " ".join(result.warnings))
            if font_path.is_file() and "数据分析" not in "".join(result.text.split()):
                raise RuntimeError("PDF 中文识别自检失败")
            print("VISION_PDF_OK", "ZH_EN" if font_path.is_file() else "EN")
    print("MCP_SCHEMA_OK")
    print("SELF_TEST_OK", ", ".join(modules))
    return 0


def main() -> int:
    check = "--self-test" in sys.argv[1:]
    if check:
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    app = QApplication(sys.argv)
    if check:
        return _self_test()
    app.setApplicationName(APP_NAME)
    app.setQuitOnLastWindowClosed(False)
    font_name = default_ui_font()
    if font_name:
        app.setFont(QFont(font_name, 10))

    # 单实例锁：重复打开会抢热键和托盘，直接提示已运行
    lock_dir = QStandardPaths.writableLocation(QStandardPaths.StandardLocation.TempLocation)
    lock = QLockFile(str(Path(lock_dir) / "offercoming.lock"))
    if not lock.tryLock(100):
        tray_hint = "菜单栏右上角" if IS_MAC else "系统托盘"
        QMessageBox.information(None, APP_NAME, f"程序已经在运行了，请在{tray_hint}里查看。")
        return 0

    try:
        config = load_config()
    except OSError as exc:
        QMessageBox.critical(None, APP_NAME, f"配置读取失败，已保留原文件。\n{exc}")
        lock.unlock()
        return 1
    try:
        controller = CopilotApp(app, config)
    except (sqlite3.Error, OSError):
        QMessageBox.critical(None, APP_NAME, "无法打开本地数据，请检查数据库文件和数据目录的访问权限。")
        lock.unlock()
        return 1
    activate_filter = _ApplicationFilter(controller)
    app.installEventFilter(activate_filter)
    controller.start()
    code = app.exec()
    lock.unlock()
    return code


if __name__ == "__main__":
    raise SystemExit(main())
