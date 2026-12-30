"""用响应器替身检查编辑命令路由，不创建应用窗口或访问系统剪贴板。"""

import sys
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

from app.mac_editing import _editing_webview_class, _paste_requested


COMMAND = 1 << 20
SHIFT = 1 << 17
CAPS_LOCK = 1 << 16


class FakeView:
    def performKeyEquivalent_(self, event):
        self.actions.fallback(event)
        return False

    def keyDown_(self, event):
        self.actions.keyDown(event)


class PasteButtonTests(unittest.TestCase):
    def test_only_pastes_for_local_key_window_and_enabled_focused_field(self):
        message = Mock()
        view = message.webView.return_value
        local = "http://127.0.0.1:50000/?t=fixture"
        view.URL.return_value.absoluteString.return_value = local
        view.window.return_value.isKeyWindow.return_value = True
        message.frameInfo.return_value.isMainFrame.return_value = True
        message.body.return_value = "textKey"
        _paste_requested(message, local)
        javascript, deliver = view.evaluateJavaScript_completionHandler_.call_args.args
        self.assertIn("textKey", javascript)
        self.assertNotIn(".value", javascript)
        deliver(False, None)
        deliver(True, "error")
        view.window.return_value.isKeyWindow.return_value = False
        deliver(True, None)
        view.window.return_value.isKeyWindow.return_value = True
        view.URL.return_value.absoluteString.return_value = local + "wrong"
        deliver(True, None)
        view.paste_.assert_not_called()
        view.URL.return_value.absoluteString.return_value = local
        deliver(True, None)
        view.paste_.assert_called_once_with(None)
        message.body.return_value = "knowledgeEdit"
        _paste_requested(message, local)
        message.body.return_value = "visionBase"
        message.frameInfo.return_value.isMainFrame.return_value = False
        _paste_requested(message, local)
        view.evaluateJavaScript_completionHandler_.assert_called_once()


class MacEditingTests(unittest.TestCase):
    def setUp(self):
        appkit = SimpleNamespace(
            NSView=FakeView,
            NSEventModifierFlagCommand=COMMAND,
            NSEventModifierFlagShift=SHIFT,
            NSEventModifierFlagCapsLock=CAPS_LOCK,
            NSEventModifierFlagDeviceIndependentFlagsMask=0xFFFF0000,
        )
        with patch.dict(
            sys.modules,
            AppKit=appkit,
            WebKit=SimpleNamespace(WKWebView=FakeView),
            objc=SimpleNamespace(super=super),
        ):
            # 不用替身覆盖已有的 Objective-C 类缓存。
            view_class = _editing_webview_class.__wrapped__()
            self.view = view_class()
        self.actions = self.view.actions = Mock()
        self.view.window = Mock()
        self.first_responder = self.view.window().firstResponder
        self.first_responder.return_value = self.view
        self.view.undoManager = Mock(return_value=self.actions)
        for name in ("paste_", "cut_", "copy_", "selectAll_"):
            setattr(self.view, name, getattr(self.actions, name))

    def press(self, key, flags=COMMAND):
        event = SimpleNamespace(modifierFlags=lambda: flags, charactersIgnoringModifiers=lambda: key)
        return self.view.performKeyEquivalent_(event)

    def test_each_edit_is_handled_exactly_once_without_fallback(self):
        for key in "vcxaz":
            self.assertTrue(self.press(key))
        self.assertTrue(self.press("Z", COMMAND | SHIFT))
        self.assertEqual(
            self.actions.mock_calls,
            [
                call.paste_(None),
                call.copy_(None),
                call.cut_(None),
                call.selectAll_(None),
                call.undo(),
                call.redo(),
            ],
        )

    def test_direct_window_event_edits_once_or_forwards_to_webkit(self):
        event = SimpleNamespace(modifierFlags=lambda: COMMAND, charactersIgnoringModifiers=lambda: "v")
        self.view.keyDown_(event)
        self.assertEqual(self.actions.mock_calls, [call.paste_(None)])
        event.modifierFlags = lambda: 0
        self.view.keyDown_(event)
        self.actions.keyDown.assert_called_once_with(event)
        self.actions.paste_.assert_called_once_with(None)

    def test_child_focus_caps_lock_and_device_specific_bits(self):
        child = FakeView()
        child.isDescendantOf_ = lambda view: view is self.view
        self.first_responder.return_value = child
        self.assertTrue(self.press("V", COMMAND | CAPS_LOCK | 8))
        self.assertEqual(self.actions.mock_calls, [call.paste_(None)])

    def test_unrelated_shortcuts_and_other_responders_keep_default_handling(self):
        for flags in (0, COMMAND | SHIFT, COMMAND | (1 << 18), COMMAND | (1 << 19)):
            self.assertFalse(self.press("v", flags))
        self.assertFalse(self.press("k"))
        self.view.undoManager.return_value = None
        self.assertFalse(self.press("z"))
        self.first_responder.return_value = object()
        self.assertFalse(self.press("v"))
        other = FakeView()
        other.isDescendantOf_ = lambda view: False
        self.first_responder.return_value = other
        self.assertFalse(self.press("v"))
        self.view.window.return_value = None
        self.assertFalse(self.press("v"))
        self.assertEqual(self.actions.fallback.call_count, 9)
        self.actions.paste_.assert_not_called()
