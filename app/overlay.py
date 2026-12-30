from __future__ import annotations

import re
from typing import Any, Dict, List

from PySide6.QtCore import QEvent, Qt, QTimer
from PySide6.QtGui import QFont, QGuiApplication
from PySide6.QtWidgets import (
    QApplication,
    QFrame,
    QHBoxLayout,
    QLabel,
    QSizeGrip,
    QTextBrowser,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from .platform_mac import default_ui_font, display_hotkey, enable_overlay_all_spaces
from .ui.icons import wave_mark
from .ui.theme import themed

_CODE_FENCE_RE = re.compile(r"```[^\n]*\n(.*?)```", re.DOTALL)


class OverlayWindow(QWidget):
    """Always-on-top answer window. WindowSharing manages its capture preference."""

    def __init__(self, config: Dict[str, Any]) -> None:
        super().__init__(None, Qt.Tool | Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint)
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WA_ShowWithoutActivating, True)
        self.setWindowTitle("offercoming")
        self.setMinimumSize(360, 240)

        self._config = config
        self._buffer = ""
        self._history: List[str] = []
        self._dirty = False
        self._drag_offset = None
        self._placed = False
        self._font_size = int(config.get("ui", {}).get("font_size", 14))

        ui = config.get("ui", {})
        self.resize(int(ui.get("width", 580)), int(ui.get("height", 460)))

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)

        card = QFrame()
        card.setObjectName("card")
        root.addWidget(card)

        card_layout = QVBoxLayout(card)
        card_layout.setContentsMargins(10, 9, 10, 5)
        card_layout.setSpacing(6)

        self.header = QWidget()
        header_layout = QHBoxLayout(self.header)
        header_layout.setContentsMargins(0, 0, 0, 0)
        header_layout.setSpacing(3)

        self.mark = QLabel()
        self.mark.setPixmap(wave_mark(26))
        self.mark.setToolTip("offercoming · 拖动标题栏移动悬浮窗")
        self.title = QLabel("offercoming")
        self.title.setObjectName("title")
        self.status = QLabel("待命")
        self.status.setObjectName("status")

        zoom_out_btn = QToolButton()
        zoom_out_btn.setText("A-")
        zoom_out_btn.setToolTip("缩小字号")
        zoom_out_btn.clicked.connect(lambda: self._adjust_font(-1))

        zoom_in_btn = QToolButton()
        zoom_in_btn.setText("A+")
        zoom_in_btn.setToolTip("放大字号")
        zoom_in_btn.clicked.connect(lambda: self._adjust_font(1))

        copy_btn = QToolButton()
        copy_btn.setText("复制")
        copy_btn.setToolTip("优先复制最新代码块，无代码块则复制最新回答")
        copy_btn.clicked.connect(self.copy_latest)

        clear_btn = QToolButton()
        clear_btn.setText("清空")
        clear_btn.clicked.connect(self.clear)

        hide_btn = QToolButton()
        hide_btn.setText("—")
        hotkey = display_hotkey((config.get("hotkeys") or {}).get("toggle_overlay", "ctrl+alt+h"))
        hide_btn.setToolTip(f"隐藏悬浮窗（{hotkey} 可再次显示）")
        hide_btn.clicked.connect(self.hide)

        header_layout.addWidget(self.mark)
        header_layout.addWidget(self.title)
        header_layout.addWidget(self.status)
        header_layout.addStretch(1)
        header_layout.addWidget(zoom_out_btn)
        header_layout.addWidget(zoom_in_btn)
        header_layout.addWidget(copy_btn)
        header_layout.addWidget(clear_btn)
        header_layout.addWidget(hide_btn)

        self.view = QTextBrowser()
        self.view.setObjectName("answer")
        self.view.setPlaceholderText("等待回答…\n拖动标题栏可移动悬浮窗。")
        self.view.setOpenExternalLinks(False)
        self.view.setReadOnly(True)
        self.view.document().setDefaultStyleSheet(themed(
            """
            body { color: $text; line-height: 1.62; }
            p { margin: 0 0 8px 0; }
            h1, h2, h3, h4 { color: $text; margin: 10px 0 4px 0; font-weight: 700; }
            ul, ol { margin: 4px 0 8px 0; padding-left: 18px; }
            li { margin: 2px 0; }
            pre {
                background-color: $canvas;
                color: $text;
                padding: 9px 10px;
                border-radius: 7px;
                font-family: "SF Mono", Menlo, Consolas, monospace;
            }
            code {
                background-color: $selected;
                color: $primary_press;
                font-family: "SF Mono", Menlo, Consolas, monospace;
            }
            blockquote {
                color: $danger_hover;
                margin-left: 4px;
                padding-left: 8px;
            }
            hr {
                border: none;
                border-top: 1px solid $border;
                margin: 12px 0;
            }
            """
        ))

        grip = QSizeGrip(card)
        grip.setFixedSize(16, 16)

        card_layout.addWidget(self.header)
        divider = QFrame()
        divider.setObjectName("divider")
        divider.setFixedHeight(1)
        card_layout.addWidget(divider)
        card_layout.addWidget(self.view, 1)
        card_layout.addWidget(grip, 0, Qt.AlignRight | Qt.AlignBottom)

        self.setStyleSheet(themed(
            """
            QFrame#card {
                background: rgba(255, 255, 255, 246);
                border: 1px solid $border_strong;
                border-radius: 14px;
            }
            QFrame#divider { background: $border; }
            QLabel#title {
                color: $text;
                font-size: 14px;
                padding: 0 5px 0 3px;
                font-weight: 700;
            }
            QLabel#status {
                color: $primary_hover;
                font-size: 12px;
                font-weight: 600;
                background: $selected;
                border: none;
                border-radius: 10px;
                padding: 3px 7px;
            }
            QLabel#status[problem="true"] {
                background: #FCEDE9;
                color: $danger_hover;
            }
            QToolButton {
                color: $text_secondary;
                background: transparent;
                border: 1px solid transparent;
                min-height: 28px;
                min-width: 22px;
                padding: 0 4px;
                font-size: 12px;
                font-weight: 500;
                border-radius: 6px;
            }
            QToolButton:hover, QToolButton:focus {
                color: $text;
                background: $surface_2;
                border-color: $border;
            }
            QToolButton:pressed {
                background: $selected;
            }
            QTextBrowser#answer {
                background: transparent;
                border: none;
                padding: 1px;
                placeholder-text-color: $text_muted;
                color: $text;
                selection-background-color: $accent_border;
                selection-color: $text;
            }
            QScrollBar:vertical {
                background: transparent;
                width: 7px;
            }
            QScrollBar::handle:vertical {
                background: $border_strong;
                border-radius: 3px;
                min-height: 24px;
            }
            QScrollBar::handle:vertical:hover {
                background: $text_muted;
            }
            QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {
                height: 0;
            }
            """
        ))

        for widget in (self.header, self.mark, self.title, self.status):
            widget.installEventFilter(self)

        self._flush_timer = QTimer(self)
        self._flush_timer.setInterval(140)
        self._flush_timer.timeout.connect(self._flush)
        self._flush_timer.start()

        self._sharing_hidden = False
        self.apply_config(config)

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        self.title.setVisible(event.size().width() >= 480)

    def _apply_font(self) -> None:
        font_name = default_ui_font()
        font = QFont(font_name, self._font_size) if font_name else QFont()
        if not font_name:
            font.setPointSize(self._font_size)
        self.view.setFont(font)

    def _adjust_font(self, delta: int) -> None:
        self._font_size = max(10, min(28, self._font_size + delta))
        self._apply_font()
        self.set_status(f"字号 {self._font_size}pt")

    def apply_config(self, config: Dict[str, Any]) -> None:
        self._config = config
        ui = config.get("ui", {})
        self._font_size = int(ui.get("font_size", 14))
        self._apply_font()
        self.setWindowOpacity(float(ui.get("opacity", 0.94)))

    def set_sharing_hidden(self, hidden: bool) -> None:
        self._sharing_hidden = hidden
        if hidden:
            self.hide()

    def place_default(self) -> None:
        ui = self._config.get("ui", {})
        x = ui.get("x")
        y = ui.get("y")
        if x is not None and y is not None:
            self.move(int(x), int(y))
            self._placed = True
            return

        screen = QGuiApplication.primaryScreen()
        if screen is None:
            return
        area = screen.availableGeometry()
        self.move(
            area.right() - self.width() - 24,
            area.top() + 72,
        )
        self._placed = True

    def show_overlay(self) -> None:
        if self._sharing_hidden:
            return
        if not self._placed:
            self.place_default()
        if not self.isVisible():
            self.show()
            enable_overlay_all_spaces(self)
        self.raise_()

    def toggle(self) -> None:
        if self.isVisible():
            self.hide()
        else:
            self.show_overlay()

    def begin(self, status: str) -> None:
        if self._buffer.strip():
            self._history.append(self._buffer.strip())
            self._history = self._history[-3:]
        self._buffer = ""
        self._dirty = True
        self._flush()
        self.set_status(status)
        self.show_overlay()

    def set_status(self, text: str) -> None:
        self.status.setText(text)
        self.status.setToolTip(text)
        problem = text in ("出错", "未配置文本模型")
        if problem != self.status.property("problem"):
            self.status.setProperty("problem", problem)
            self.status.style().unpolish(self.status)
            self.status.style().polish(self.status)

    def append(self, text: str) -> None:
        if not text:
            return
        self._buffer += text
        self._dirty = True

    def finish(self) -> None:
        self._flush()
        self.set_status("完成")

    def error(self, message: str) -> None:
        self._buffer += f"\n\n> **出错：** {message}\n"
        self._dirty = True
        self._flush()
        self.set_status("出错")

    def clear(self) -> None:
        self._buffer = ""
        self._history.clear()
        self._dirty = False
        self.view.clear()
        self.set_status("待命")

    def copy_latest(self) -> None:
        """优先复制最新代码块，无代码块则复制最新回答。"""
        latest = self._buffer.strip()
        if not latest and self._history:
            latest = self._history[-1].strip()
        if not latest:
            self.set_status("暂无内容可复制")
            return
        blocks = _CODE_FENCE_RE.findall(latest)
        if blocks:
            QApplication.clipboard().setText(blocks[-1].rstrip())
            self.set_status("已复制代码")
        else:
            QApplication.clipboard().setText(latest)
            self.set_status("已复制回答")

    def discard_current(self) -> None:
        self._buffer = ""
        self._dirty = True
        self._flush()
        self.set_status("等待问题")

    def _flush(self) -> None:
        if not self._dirty:
            return
        self._dirty = False

        blocks = [block for block in self._history if block.strip()]
        if self._buffer.strip():
            blocks.append(self._buffer)
        text = "\n\n---\n\n".join(blocks)

        bar = self.view.verticalScrollBar()
        at_bottom = bar.maximum() == 0 or bar.value() >= bar.maximum() - 4
        old_value = bar.value()

        self.view.setMarkdown(text)
        if at_bottom:
            bar.setValue(bar.maximum())
        else:
            bar.setValue(min(old_value, bar.maximum()))

    def geometry_config(self) -> Dict[str, Any]:
        geo = self.geometry()
        data: Dict[str, Any] = {
            "width": geo.width(),
            "height": geo.height(),
            "font_size": self._font_size,
        }
        if self._placed:
            data["x"] = geo.x()
            data["y"] = geo.y()
        return data

    def eventFilter(self, obj, event) -> bool:
        if obj in (self.header, self.mark, self.title, self.status):
            if (
                event.type() == QEvent.Type.MouseButtonPress
                and event.button() == Qt.MouseButton.LeftButton
            ):
                self._drag_offset = (
                    event.globalPosition().toPoint() - self.frameGeometry().topLeft()
                )
                return True
            if (
                event.type() == QEvent.Type.MouseMove
                and self._drag_offset is not None
                and event.buttons() & Qt.MouseButton.LeftButton
            ):
                self.move(event.globalPosition().toPoint() - self._drag_offset)
                return True
            if event.type() == QEvent.Type.MouseButtonRelease:
                self._drag_offset = None
                return True
        return super().eventFilter(obj, event)

    def closeEvent(self, event) -> None:
        event.ignore()
        self.hide()
