from __future__ import annotations

from typing import Optional

from PySide6.QtCore import Qt, QThread, Signal
from PySide6.QtGui import QPainter
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QDialog, QHBoxLayout, QLabel, QPushButton, QStyle,
    QStyleOptionButton, QVBoxLayout,
)

from .. import platform_mac
from .icons import ui_icon, wave_mark
from .theme import LIGHT_PALETTE, make_card, make_divider


class CheckBox(QCheckBox):
    """Qt 样式表覆盖原生复选框后，补画勾号以免只靠色彩区分状态。"""

    def paintEvent(self, event) -> None:  # noqa: N802
        super().paintEvent(event)
        if self.isChecked():
            option = QStyleOptionButton()
            self.initStyleOption(option)
            rect = self.style().subElementRect(QStyle.SubElement.SE_CheckBoxIndicator, option, self)
            with QPainter(self) as painter:
                ui_icon("check", "#ffffff").paint(painter, rect)


class ComboBox(QComboBox):
    def paintEvent(self, event) -> None:  # noqa: N802
        super().paintEvent(event)
        with QPainter(self) as painter:
            arrow = ui_icon("down", LIGHT_PALETTE["text_secondary"])
            arrow.paint(painter, self.width() - 23, (self.height() - 16) // 2, 16, 16)


class GuideDialog(QDialog):
    """只负责展示步骤和选择目标，任何设备或模型操作都由用户在目标页发起。"""

    def __init__(self, parent) -> None:
        super().__init__(parent)
        self.setWindowTitle("offercoming · 新手指引")
        self.setFixedWidth(560)
        self.destination = ""
        root = QVBoxLayout(self)
        root.setContentsMargins(22, 20, 22, 18)
        root.setSpacing(16)
        head = QHBoxLayout()
        mark = QLabel()
        mark.setPixmap(wave_mark(40))
        head.addWidget(mark)
        title = QLabel("第一次使用 offercoming")
        title.setObjectName("pageTitle")
        head.addWidget(title, 1)
        root.addLayout(head)

        card, steps = make_card(spacing=14)
        root.addWidget(card)
        for number, (key, label, detail, action) in enumerate((
            ("setup", "准备语音转写", "在设置中点「一键初始化」，下载语音识别包。下载完成后会自动检测环境。", "去初始化"),
            ("model", "连接文本模型", "选择接入方式，填写模型信息。点「测试连接」，成功后保存全部设置。", "配置模型"),
            ("practice", "试说一个问题", "勾选「自测」会立即开麦，请允许麦克风访问。正式面试时，征得对方同意后再点「开始监听」。", "去面试页"),
            ("history", "结束与复盘", "点「停止监听」，在「历史与复盘」中选中本次记录，生成总结与待办。", "查看历史"),
        ), start=1):
            if number > 1:
                steps.addWidget(make_divider())
            row = QHBoxLayout()
            row.setSpacing(12)
            index = QLabel(str(number))
            index.setObjectName("stepNumber")
            index.setAlignment(Qt.AlignmentFlag.AlignCenter)
            index.setFixedSize(26, 26)
            row.addWidget(index, 0, Qt.AlignmentFlag.AlignTop)
            copy = QVBoxLayout()
            copy.setSpacing(4)
            heading = QLabel(label)
            heading.setObjectName("sectionTitle")
            copy.addWidget(heading)
            text = QLabel(detail)
            if key == "setup":
                self.speech_description = text
                self._setup_default = detail
            text.setObjectName("guideText")
            text.setWordWrap(True)
            copy.addWidget(text)
            row.addLayout(copy, 1)
            button = QPushButton(action)
            button.setObjectName("saveBtn" if number == 1 else "guideAction")
            button.setFixedWidth(94)
            button.clicked.connect(lambda checked=False, target=key: self._choose(target))
            row.addWidget(button)
            steps.addLayout(row)
        bottom = QHBoxLayout()
        hint = QLabel("随时可从左侧「新手指引」重新打开。")
        hint.setObjectName("muted")
        bottom.addWidget(hint, 1)
        skip = QPushButton("跳过指引")
        skip.setObjectName("ghostBtn")
        skip.clicked.connect(self.reject)
        bottom.addWidget(skip)
        root.addLayout(bottom)

    def set_speech_setup(self, state: str) -> None:
        self.speech_description.setText({
            "stream": "已找到流式语音模型文件，可跳过下载。录制他人前请征得同意。",
            "whisper": "已找到本地 Whisper 文件，可先试用现有模型。",
            "cloud": "当前配置为云端转写，监听时音频会发给所选服务。可在设置中切换为本地转写。",
        }.get(state, self._setup_default))

    def _choose(self, target: str) -> None:
        self.destination = target
        self.accept()


class TextLLMWorker(QThread):
    """通用后台文本生成线程（公司整理 / 会后复盘 / 跨场问答）。"""

    done = Signal(str)
    failed = Signal(str)
    progress = Signal(str)

    def __init__(
        self,
        client,
        system: str,
        user_text: str,
        max_tokens: int = 1000,
        log_kind: str = "summary",
        parent=None,
    ) -> None:
        super().__init__(parent)
        self._client = client
        self._system = system
        self._user_text = user_text
        self._max_tokens = max_tokens
        self._log_kind = log_kind

        self.review_plan = None

    def _cancelled(self) -> bool:
        return self.isInterruptionRequested() or bool(
            self.review_plan and self.review_plan.cancelled.is_set()
        )

    def _generate(self, system, user, tokens):
        if self._cancelled():
            return ""
        chunks = []
        for piece in self._client.stream_chat(
            [{"role": "system", "content": system}, {"role": "user", "content": user}],
            max_tokens=tokens,
            log_kind=self._log_kind,
        ):
            if self._cancelled():
                return ""
            chunks.append(piece)
        text = "".join(chunks).strip()
        if not text:
            raise RuntimeError("模型没有返回内容")
        return text

    def run(self) -> None:
        try:
            if self.review_plan is not None:
                text = self.review_plan.run(
                    self._generate, self._system, self._max_tokens, self.progress.emit
                )
            else:
                text = self._generate(self._system, self._user_text, self._max_tokens)
            if not self._cancelled():
                self.done.emit(text)
        except Exception as exc:
            if not self._cancelled():
                self.failed.emit(str(exc))


class AudioProbeWorker(QThread):
    """后台探测音频回环与麦克风 RMS 音量。"""

    done = Signal(dict)

    def run(self) -> None:
        self.done.emit(platform_mac.smart_detect_audio())


class NavAdapter:
    """兼容 app.py 中 panel.tabs.setCurrentIndex(1) 的跳转调用。"""

    def __init__(self, panel) -> None:
        self._panel = panel

    def setCurrentIndex(self, idx: int) -> None:  # noqa: N802
        if idx == 1:
            self._panel.switch_page(4)
            self._panel._switch_settings_sub(0)
        else:
            self._panel.switch_page(idx)

    def count(self) -> int:
        return len(self._panel._nav_titles)

    def tabText(self, idx: int) -> str:  # noqa: N802
        return self._panel._nav_titles[idx]


def _modifiers_to_parts(mods: Qt.KeyboardModifier) -> list[str]:
    parts: list[str] = []
    if mods & Qt.KeyboardModifier.ControlModifier:
        parts.append("cmd" if platform_mac.IS_MAC else "ctrl")
    if mods & Qt.KeyboardModifier.MetaModifier:
        parts.append("ctrl" if platform_mac.IS_MAC else "cmd")
    if mods & Qt.KeyboardModifier.AltModifier:
        parts.append("alt")
    if mods & Qt.KeyboardModifier.ShiftModifier:
        parts.append("shift")
    return parts


def qt_key_event_to_hotkey(event) -> Optional[str]:
    key = event.key()
    if key in (
        Qt.Key.Key_Control,
        Qt.Key.Key_Shift,
        Qt.Key.Key_Alt,
        Qt.Key.Key_Meta,
        Qt.Key.Key_unknown,
    ):
        return None
    special = {
        Qt.Key.Key_Return: "enter",
        Qt.Key.Key_Enter: "enter",
        Qt.Key.Key_Space: "space",
        Qt.Key.Key_Tab: "tab",
        Qt.Key.Key_Backspace: "backspace",
        Qt.Key.Key_Delete: "delete",
        Qt.Key.Key_Left: "left",
        Qt.Key.Key_Right: "right",
        Qt.Key.Key_Up: "up",
        Qt.Key.Key_Down: "down",
    }
    token = special.get(key)
    if token is None:
        if Qt.Key.Key_F1 <= key <= Qt.Key.Key_F12:
            token = f"f{key - Qt.Key.Key_F1 + 1}"
        elif Qt.Key.Key_A <= key <= Qt.Key.Key_Z:
            token = chr(ord("a") + (key - Qt.Key.Key_A))
        elif Qt.Key.Key_0 <= key <= Qt.Key.Key_9:
            token = chr(ord("0") + (key - Qt.Key.Key_0))
        else:
            text = (event.text() or "").strip().lower()
            if len(text) == 1 and text in "-=[];',./\\`":
                token = text
    if not token:
        return None
    parts = _modifiers_to_parts(event.modifiers())
    if not parts and not token.startswith("f"):
        return None
    parts.append(token)
    return "+".join(parts)


def qt_mouse_event_to_hotkey(event) -> Optional[str]:
    btn = event.button()
    if btn == Qt.MouseButton.MiddleButton:
        token = "mouse_middle"
    elif btn == Qt.MouseButton.XButton1:
        token = "mouse_button_4"
    elif btn == Qt.MouseButton.XButton2:
        token = "mouse_button_5"
    else:
        return None
    parts = _modifiers_to_parts(event.modifiers())
    parts.append(token)
    return "+".join(parts)


class HotkeyCaptureDialog(QDialog):
    """录制键盘组合键或鼠标中键 / 侧键。"""

    def __init__(self, label: str, parent=None) -> None:
        super().__init__(parent)
        self.combo: Optional[str] = None
        self.setWindowTitle(f"录制快捷键 · {label}")
        self.setFixedWidth(360)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(22, 20, 22, 20)
        tip = QLabel(
            f"请直接按下要绑定给「{label}」的快捷键：\n\n"
            "• 键盘组合（如 ⌃⌥S、⌘⇧S、F8）\n"
            "• 鼠标中键或侧键（可搭配修饰键）\n\n"
            "按 Esc 取消"
        )
        tip.setWordWrap(True)
        layout.addWidget(tip)

    def keyPressEvent(self, event) -> None:  # noqa: N802
        if event.key() == Qt.Key.Key_Escape:
            self.reject()
            return
        combo = qt_key_event_to_hotkey(event)
        if combo:
            self.combo = combo
            self.accept()

    def mousePressEvent(self, event) -> None:  # noqa: N802
        combo = qt_mouse_event_to_hotkey(event)
        if combo:
            self.combo = combo
            self.accept()
            return
        super().mousePressEvent(event)
