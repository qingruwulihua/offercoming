"""给没有原生“编辑”菜单的主控窗口补上 macOS 编辑快捷键。"""

from functools import cache


@cache
def _editing_webview_class():
    # 只在创建 macOS 面板时导入，并且在整个进程中只注册一次 Objective-C 类。
    import AppKit
    import WebKit
    import objc

    command = AppKit.NSEventModifierFlagCommand
    shift_command = command | AppKit.NSEventModifierFlagShift
    mask = AppKit.NSEventModifierFlagDeviceIndependentFlagsMask & ~AppKit.NSEventModifierFlagCapsLock
    actions = {"v": "paste_", "c": "copy_", "x": "cut_", "a": "selectAll_"}

    def perform_edit(view, event):
        flags = event.modifierFlags() & mask
        window = view.window()
        if flags not in (command, shift_command) or window is None:
            return False
        responder = window.firstResponder()
        if responder is not view and not (
            isinstance(responder, AppKit.NSView) and responder.isDescendantOf_(view)
        ):
            return False

        key = (event.charactersIgnoringModifiers() or "").lower()
        if flags == command and key in actions:
            # WebKit 负责对焦点元素执行操作，剪贴板内容不经过 Python。
            getattr(view, actions[key])(None)
            return True
        if key == "z":
            manager = view.undoManager()
            if manager is not None:
                if flags == shift_command:
                    manager.redo()
                else:
                    manager.undo()
                return True
        return False

    class OfferComingEditingWebView(WebKit.WKWebView):
        def performKeyEquivalent_(self, event):
            if perform_edit(self, event):
                return True
            return objc.super(OfferComingEditingWebView, self).performKeyEquivalent_(event)

        def keyDown_(self, event):
            # 直接发往窗口的按键可能绕过菜单快捷键检查。
            if not perform_edit(self, event):
                objc.super(OfferComingEditingWebView, self).keyDown_(event)

    return OfferComingEditingWebView


_PASTE_FIELDS = frozenset(name + suffix for name in ("text", "vision", "asr") for suffix in ("Key", "Base"))


def _paste_requested(message, expected_url: str) -> None:
    """只在本窗口的已授权本地页面仍聚焦于指定输入框时调用系统粘贴。"""
    field = message.body()
    if not isinstance(field, str) or field not in _PASTE_FIELDS or not message.frameInfo().isMainFrame():
        return
    view = message.webView()

    def active():
        return (
            view is not None
            and view.window() is not None
            and view.window().isKeyWindow()
            and view.URL() is not None
            and view.URL().absoluteString() == expected_url
        )

    def paste(ready, error):
        if not error and ready and active():
            view.paste_(None)

    if active():
        # 只查询焦点和启用状态，绝不读取输入框或剪贴板内容。
        view.evaluateJavaScript_completionHandler_(
            f"document.activeElement?.id === '{field}' && !document.activeElement.disabled", paste
        )


@cache
def _paste_handler_class():
    import Foundation
    import objc

    class OfferComingPasteHandler(
        Foundation.NSObject, protocols=[objc.protocolNamed("WKScriptMessageHandler")]
    ):
        def userContentController_didReceiveScriptMessage_(self, controller, message):
            # 跨越 Objective-C 回调边界前处理已销毁视图或无效消息。
            try:
                _paste_requested(message, self.expected_url)
            except (AttributeError, RuntimeError, TypeError, ValueError):
                return

    return OfferComingPasteHandler


def create_webview(frame, configuration, expected_url: str):
    handler = _paste_handler_class().alloc().init()
    handler.expected_url = expected_url
    configuration.userContentController().addScriptMessageHandler_name_(handler, "pasteField")
    return _editing_webview_class().alloc().initWithFrame_configuration_(frame, configuration)
