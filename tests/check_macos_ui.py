"""Standalone macOS integration smoke test. Never connect a device or use live accounts."""

import copy
import os
import sys
import tempfile
import time
from pathlib import Path
from unittest.mock import Mock, patch

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def smoke():
    if sys.platform != "darwin":
        raise SystemExit("This test needs macOS and WKWebView")
    from PySide6.QtWidgets import QApplication
    import AppKit
    import WebKit  # noqa: F401
    from app import app, llm, mac_editing, web_shell
    from PySide6.QtCore import Qt
    from test_ocr import make_mixed_pdf
    from app.config import DEFAULT_CONFIG
    from app.history import HistoryStore

    qt = QApplication.instance() or QApplication([])
    qt.setQuitOnLastWindowClosed(False)
    AppKit.NSApplication.sharedApplication().setActivationPolicy_(AppKit.NSApplicationActivationPolicyAccessory)
    received = []
    saved = []
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    base = Path(__file__).resolve().parents[1] / "examples"
    cfg["mcp"]["servers"] = [
        {
            "name": "notes",
            "command": sys.executable,
            "args": ["-I", "-B", str(base / "faq_mcp.py"), str(base / "faq.md")],
            "bindings": [
                {"tool": "search_notes", "query_key": "query", "arguments": {}, "scopes": ["review"]}
            ],
        }
    ]
    inputs = []

    class LocalEcho:
        def stream_chat(self, messages, **kwargs):
            inputs.append(messages)
            yield "synthetic summary\n## 后续复习待办\n- synthetic action"

    def make_client(config):
        if config.get("provider") != "codex_cli":
            return LocalEcho()
        # Refuse to run any tool other than this test's own temporary executable.
        client = llm.create_text_client(config)
        if Path(client._command("")[0]) != tool:
            raise AssertionError("Unexpected CLI executable")
        return client

    def wait_until(done, label, seconds=10):
        until = time.monotonic() + seconds
        while time.monotonic() < until:
            if done():
                return
            qt.processEvents()
            time.sleep(0.01)
        raise RuntimeError(f"WebKit timeout in {label}")

    def evaluate(js):
        values = []
        panel._webview.evaluateJavaScript_completionHandler_(
            js, lambda result, err: values.append(None if err else result)
        )
        wait_until(lambda: bool(values), "JS callback", 4)
        return values[0]

    # Exercise the real WebKit selection and command routing with a deterministic
    # paste action. Never call NSPasteboard or the system's paste implementation.
    pasted = []

    class TestEditingView(mac_editing._editing_webview_class()):
        def paste_(self, sender):
            pasted.append(True)
            self.evaluateJavaScript_completionHandler_(
                "document.execCommand('insertText', false, 'synthetic-input')", None
            )

    def command_key(key):
        event = AppKit.NSEvent.keyEventWithType_location_modifierFlags_timestamp_windowNumber_context_characters_charactersIgnoringModifiers_isARepeat_keyCode_(
            AppKit.NSEventTypeKeyDown,
            (0, 0),
            AppKit.NSEventModifierFlagCommand,
            0,
            panel._window.windowNumber(),
            None,
            key,
            key,
            False,
            {"a": 0, "v": 9}[key],
        )
        if not panel._webview.performKeyEquivalent_(event):
            raise AssertionError("WebKit edit shortcut was not handled")

    with (
        tempfile.TemporaryDirectory() as tmp,
        patch.object(mac_editing, "_editing_webview_class", return_value=TestEditingView),
        patch.dict(
            os.environ, HOME=tmp, CODEX_HOME=str(Path(tmp) / ".codex"), PATH="/usr/bin:/bin:/usr/sbin:/sbin"
        ),
        patch.object(llm.CALL_LOG, "record"),
        patch.multiple(
            web_shell,
            APP_DIR=Path(tmp),
            create_text_client=make_client,
            speech_setup_state=lambda cfg: "missing",
            load_knowledge=lambda: "synthetic",
            load_company=lambda company: "",
            load_talking_points_raw=lambda company: "- Intro",
            list_companies=lambda: [],
            save_config=lambda c: saved.append(copy.deepcopy(c)),
            save_knowledge=lambda text: None,
            save_company=lambda *args: None,
            save_talking_points_raw=lambda *args: None,
        ),
    ):
        tool = Path(tmp) / ".local/bin/codex"
        tool.parent.mkdir(parents=True)
        tool.write_text(
            "#!/bin/sh\n"
            'if [ "$1" = debug ] && [ "$2" = models ]; then\n'
            '  echo \'{"models":[{"slug":"demo-1","display_name":"Demo","visibility":"list",'
            '"supported_reasoning_levels":[{"effort":"low"},{"effort":"xhigh"}]},'
            '{"slug":"demo-hidden","visibility":"hide"}]}\'\n  exit 0\nfi\n'
            'test "$1" = exec || exit 21\n'
            'while test "$#" -gt 0 && test "$1" != --model; do shift; done\n'
            'test "$2" = demo-1 && test "$3" = --effort && test "$4" = xhigh && test "$5" = "-" || exit 23\n'
            'test "$(cat)" = "[user]\n只回复 OK" || exit 22\n'
            "echo WK_GUI_LOCAL_OK\n"
        )
        tool.chmod(0o700)
        sample = Path(tmp) / "synthetic.pdf"
        make_mixed_pdf(sample)
        history = HistoryStore(Path(tmp) / "synthetic.db")
        sid = history.create_session(title="test-only")
        history.add_interaction(sid, "interview", "什么是队列？", "synthetic")
        history.end_session(sid)
        panel = web_shell.WebControlPanel(cfg, history)
        try:
            # This panel has no controller. Clicking Listen can only append to received.
            panel.start_listen.connect(lambda: received.append("start"))
            panel.stop_listen.connect(lambda: received.append("stop"))
            wait_until(
                lambda: evaluate("document.getElementById('knowledgeEdit')?.value === 'synthetic'"),
                "hydrate",
            )
            wait_until(
                lambda: evaluate("$('emptyTitle').textContent.includes('准备语音')"),
                "first run speech setup",
            )
            if not evaluate("$('guide').open && $('guideBack').hidden && !$('btnGuide').disabled"):
                raise AssertionError("First run guide missing")
            if not evaluate("$('guideNext').click(); !$('guideBack').hidden && guideIndex === 1"):
                raise AssertionError("Guide next step")
            evaluate("$('guideBack').click(); $('guideSkip').click()")
            wait_until(lambda: bool(saved), "remember first run")
            if saved != [{**cfg, "ui": {**cfg["ui"], "onboarding_seen": True}}]:
                raise AssertionError("Guide changed preferences")
            for index, (page, target) in enumerate((
                ("settings", "btnSetup"), ("settings", "textProvider"),
                ("interview", "chkPractice"), ("history", "btnHistReview"),
            )):
                if not evaluate(
                    f"$('btnGuide').click(); $('step{index}').click(); $('guideGo').click(); "
                    f"!$('guide').open && document.querySelector('.page.active').dataset.page === '{page}'"
                    f" && $('{target}').classList.contains('guide-target') && $('{target}').offsetWidth > 0"
                ):
                    raise AssertionError(f"Guide target unavailable: {target}")
            evaluate("$('btnGuide').click(); $('step3').click(); $('guideNext').click(); switchPage('interview')")
            if received or len(saved) != 1 or not evaluate(
                "!$('guide').open && guideIndex === 0 && !$('chkPractice').checked"
            ):
                raise AssertionError("Tour must only navigate")
            saved.clear()
            evaluate("document.getElementById('btnListen').click()")
            wait_until(lambda: received == ["start"], "web -> HTTP -> Qt")
            panel.set_listening(True)
            panel._started_at -= 3661
            panel.set_listening(True)
            wait_until(lambda: evaluate("$('elapsed').textContent.startsWith('01:01:')"), "elapsed timer")
            evaluate("document.getElementById('btnListen').click()")
            wait_until(lambda: received == ["start", "stop"], "stop")
            panel.set_listening(False)
            wait_until(lambda: evaluate("$('elapsed').textContent === '00:00:00'"), "reset timer")
            evaluate(
                "switchPage('settings');"
                "document.getElementById('textBase').value='https://mock.invalid/v1';"
                "document.getElementById('textBase').dispatchEvent(new Event('input'));"
                "document.getElementById('textKey').value='old-draft';"
                "document.getElementById('textKey').focus()"
            )
            panel._window.makeFirstResponder_(panel._webview)
            if not isinstance(panel._webview, TestEditingView):
                raise AssertionError("Refusing to access the system clipboard")
            command_key("a")
            command_key("v")
            wait_until(
                lambda: evaluate("document.getElementById('textKey').value === 'synthetic-input'"),
                "Cmd+A/V in password field",
            )
            if len(pasted) != 1:
                raise AssertionError("Expected exactly one native edit action")
            if not evaluate("typeof window.webkit.messageHandlers.pasteField.postMessage === 'function'"):
                raise AssertionError("Paste button handler missing")
            # Deliver a message through the actual WebKit script handler. Only the
            # key-window flag is simulated, so the user's foreground app stays active.
            original = mac_editing._paste_requested

            def hidden_window(message, url):
                proxy = Mock(wraps=message)
                view = Mock(wraps=message.webView())
                proxy.webView.return_value = view
                view.window.return_value = Mock()
                view.window.return_value.isKeyWindow.return_value = True
                original(proxy, url)

            with patch.object(mac_editing, "_paste_requested", hidden_window):
                evaluate(
                    "document.getElementById('textKey').value='';"
                    "window.webkit.messageHandlers.pasteField.postMessage('textKey')"
                )
                wait_until(
                    lambda: evaluate("document.getElementById('textKey').value === 'synthetic-input'"),
                    "native paste button bridge",
                )
                if len(pasted) != 2:
                    raise AssertionError("Unexpected number of paste actions")
            evaluate(
                "document.getElementById('textTemp').value = '0';"
                "document.getElementById('btnSaveAll').click()"
            )
            wait_until(lambda: bool(saved), "save")
            if saved[-1]["text_api"]["temperature"] != 0:
                raise AssertionError("Zero temperature was overwritten")
            if saved[-1]["text_api"]["api_key"] != "synthetic-input":
                raise AssertionError("Pasted key did not reach the saved configuration")
            wait_until(
                lambda: evaluate("document.getElementById('textKey').value === ''"),
                "clear password after saving",
            )
            # The password is no longer in the page. Testing must use the saved value.
            with (
                patch.object(web_shell, "create_text_client", llm.create_text_client),
                patch.object(llm.requests.Session, "post") as post,
                patch.object(web_shell.QMessageBox, "information") as connected,
                patch.object(web_shell.QMessageBox, "warning") as rejected,
            ):
                post.return_value.status_code = 200
                post.return_value.json.return_value = {"choices": [{"message": {"content": "ok"}}]}
                evaluate("document.getElementById('btnTestText').click()")
                wait_until(lambda: connected.called or rejected.called, "pasted API test")
                if not connected.called or not post.called:
                    raise AssertionError("API request did not complete")
                if post.call_args.kwargs["headers"].get("Authorization") != "Bearer synthetic-input":
                    raise AssertionError("Missing saved key in simulated API request")
                if post.call_args.args[0] != "https://mock.invalid/v1/chat/completions":
                    raise AssertionError("Wrong test endpoint")
                wait_until(lambda: panel._test_worker is None, "API connection worker")
            for n in range(600):
                panel.append_transcript(f"p{n}")
            wait_until(
                lambda: evaluate("document.getElementById('transcriptFeed').textContent.includes('p599')"),
                "600th line",
            )
            panel.append_transcript("new-tail")
            wait_until(
                lambda: evaluate(
                    "document.getElementById('transcriptFeed').textContent.includes('new-tail')"
                ),
                "601st line",
            )
            with (
                patch.object(web_shell.QFileDialog, "getOpenFileNames", return_value=([str(sample)], "")),
                patch.object(web_shell.QMessageBox, "warning") as warn,
            ):
                evaluate("switchPage('knowledge');document.getElementById('btnImportKn').click()")
                wait_until(
                    lambda: evaluate(
                        "document.getElementById('knowledgeEdit').value.includes('RESEARCH TEAM')"
                    ),
                    "PDF import",
                )
                if not evaluate("document.getElementById('knowledgeEdit').value.includes('synthetic')"):
                    raise AssertionError("PDF import overwrote the existing draft")
                evaluate("switchPage('history')")
                wait_until(
                    lambda: evaluate("document.querySelectorAll('#histList button').length === 1"),
                    "history refresh",
                )
                evaluate("document.querySelector('#histList button').click()")
                wait_until(
                    lambda: evaluate("document.getElementById('histDetail').value.includes('队列')"),
                    "history selection",
                )
                evaluate("document.getElementById('btnHistReview').click()")
                wait_until(
                    lambda: evaluate(
                        "document.getElementById('histDetail').value.includes('synthetic summary')"
                    ),
                    "web MCP review",
                )
                record = history.get_session_detail(sid)
                if (
                    len(inputs) != 1
                    or "先进先出" not in inputs[0][1]["content"]
                    or "MCP 获取 1 项" not in record["summary"]
                    or "synthetic action" not in record["action_items"]
                ):
                    raise AssertionError("MCP evidence, saved review or action items missing")
                if warn.called and any("失败" in str(call.args[1]) for call in warn.call_args_list):
                    raise AssertionError("Unexpected dialog in integration test")
            with (
                patch.object(web_shell.QMessageBox, "information") as success,
                patch.object(web_shell.QMessageBox, "warning") as failure,
            ):
                evaluate(
                    "switchPage('settings');"
                    "document.getElementById('textProvider').value='codex_cli';"
                    "document.getElementById('textProvider').dispatchEvent(new Event('change'))"
                )
                if not evaluate(
                    "document.getElementById('textProvider').selectedOptions[0].textContent.includes('已检测')"
                ):
                    raise AssertionError("Codex missing from provider status with GUI PATH")
                wait_until(
                    lambda: evaluate("!!document.querySelector('#codexModel option[value=demo-1]')"),
                    "model discovery",
                )
                if evaluate("!!document.querySelector('#codexModel option[value=demo-hidden]')"):
                    raise AssertionError("Hidden model offered to the user")
                evaluate(
                    "document.getElementById('codexModel').value='demo-1';"
                    "document.getElementById('codexModel').dispatchEvent(new Event('change'));"
                    "document.getElementById('textThinking').value='xhigh';"
                    "document.getElementById('btnTestText').click()"
                )
                wait_until(lambda: success.called or failure.called, "CLI connection button")
                if not success.called or "WK_GUI_LOCAL_OK" not in str(success.call_args.args[-1]):
                    raise AssertionError("Test button did not reach local Codex fixture")
                evaluate("document.getElementById('btnSaveAll').click()")
                wait_until(lambda: saved[-1]["text_api"]["model"] == "demo-1", "persist selected model")
                if saved[-1]["text_api"]["thinking_effort"] != "xhigh":
                    raise AssertionError("Selected effort lost on save")
                if saved[-1]["text_api"]["api_key"] or saved[-1]["text_api"]["base_url"]:
                    raise AssertionError("API settings leaked into Codex")
                evaluate("window.beforeReload = true; location.reload()")
                wait_until(
                    lambda: evaluate(
                        "!window.beforeReload && hydrated && !$('guide').open && $('codexModel').value === 'demo-1'"
                        " && $('textThinking').value === 'xhigh' && !$('textThinking').disabled"
                        " && Array.from($('textThinking').options, o=>o.value).join(',') === 'off,low,xhigh'"
                    ),
                    "restore selected model",
                )
            # Order transparent native windows behind other apps. The real WebKit
            # request and the controller run, without activating a foreground app.
            with (
                patch.multiple(
                    app,
                    HistoryStore=lambda: history,
                    WebControlPanel=Mock(return_value=panel),
                    load_talking_points_raw=lambda _: "- Synthetic",
                    NoteBook=Mock(),
                    QSystemTrayIcon=Mock(),
                    FOLDER_INDEXER=Mock(),
                ),
                patch.object(panel, "show_and_focus", lambda: panel._window.orderBack_(None)),
            ):
                controller = app.CopilotApp(qt, saved[-1])
                panel._window.setAlphaValue_(0.0)
                panel._window.setIgnoresMouseEvents_(True)
                panel._window.orderBack_(None)
                for window in (controller.overlay, controller.tp_window):
                    window.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
                    window.setWindowOpacity(0.0)
                    window.show()
                surfaces = (panel, controller.overlay, controller.tp_window)
                wait_until(lambda: all(w.isVisible() for w in surfaces), "native window setup")
                from app.window_sharing import _mac_window

                def verify_native(enabled):
                    expected = 0 if enabled else 1
                    if not all(w.isVisible() for w in surfaces) or controller.sharing_hidden:
                        raise AssertionError("Capture setting hid a local window")
                    native = [panel.native_window, *(_mac_window(int(w.internalWinId())) for w in surfaces[1:])]
                    if any(w.sharingType() != expected for w in native):
                        raise AssertionError("WebKit or Qt window property does not match the switch")
                    if saved[-1]["ui"].get("stealth_mode") != enabled:
                        raise AssertionError("Window sharing preference lost on save")

                wait_until(lambda: evaluate("!$('btnStealth').disabled"), "capture preference ready")
                controller.overlay._adjust_font(1)
                zoom = controller.overlay._font_size
                evaluate("$('btnStealth').click()")
                wait_until(
                    lambda: evaluate(
                        "$('chkStealth').checked && $('btnStealth').dataset.status === 'applied' "
                        "&& $('captureStatus').textContent.includes('接收端')"
                    ), "apply native capture exclusion",
                )
                verify_native(True)
                if zoom != controller.overlay._font_size:
                    raise AssertionError("Changing capture preference reset live zoom")
                evaluate("window.beforeReload = true; location.reload()")
                wait_until(
                    lambda: evaluate("!window.beforeReload && hydrated && $('chkStealth').checked"
                                     " && !$('btnStealth').disabled"),
                    "restore checked state",
                )
                evaluate("$('chkStealth').click()")
                wait_until(
                    lambda: evaluate("$('btnStealth').dataset.status === 'off' && !$('chkStealth').checked"),
                    "restore native sharing",
                )
                verify_native(False)
                evaluate("$('btnStealth').click()")
                wait_until(lambda: controller.window_sharing.enabled, "reapply exclusion")
                verify_native(True)
                evaluate("$('btnShareHideSettings').click()")
                wait_until(
                    lambda: controller.sharing_hidden and not any(w.isVisible() for w in surfaces),
                    "hide desktop during sharing",
                )
                controller._overlay_begin("synthetic")
                controller.toggle_talking_points()
                qt.processEvents()
                if any(w.isVisible() for w in surfaces):
                    raise AssertionError("Answer or shortcut interrupted window hiding")
                controller._panel_action.trigger()
                wait_until(panel.isVisible, "explicit tray restore")
                if controller.overlay.isVisible() or controller.tp_window.isVisible():
                    raise AssertionError("Restoring the console exposed additional windows")
                if panel.native_window.sharingType() != 0 or not controller.window_sharing.enabled:
                    raise AssertionError("Manual hide and restore lost the window sharing setting")
                controller.window_sharing.close()
                panel.hide()
            print(
                "NATIVE_UI_OK form, start, stop, zero temperature, 601 lines, PDF OCR draft, MCP review, "
                "guide routes and persistence, timer, SQLite actions, password Cmd+A/V, paste handler and API auth, Codex model and effort, save and reload, native share toggle, hide and restore"
            )
        finally:
            panel._webview.stopLoading()
            panel.shutdown()
            panel._window.close()
            qt.processEvents()


if __name__ == "__main__":
    os.environ["QT_QPA_PLATFORM"] = "cocoa"
    smoke()
