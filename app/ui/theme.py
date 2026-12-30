from __future__ import annotations

from string import Template
from typing import Tuple

from PySide6.QtWidgets import QFrame, QScrollArea, QVBoxLayout, QWidget

LIGHT_PALETTE = {
    "canvas": "#F3F7F6",
    "sidebar": "#FFFFFF",
    "surface": "#FFFFFF",
    "surface_alt": "#F8FBFA",
    "surface_2": "#EBF3F0",
    "input": "#FFFFFF",
    "border": "#DDE7E3",
    "border_strong": "#C8DAD4",
    "primary": "#0A7766",
    "primary_hover": "#076454",
    "primary_press": "#075246",
    "selected": "#DEF3EC",
    "accent_border": "#AFDCCD",
    "warm": "#E89454",
    "danger": "#C63D3D",
    "danger_hover": "#AC3030",
    "success_bg": "#EAF8F3",
    "success_border": "#B7DFD3",
    "text": "#123C36",
    "text_secondary": "#395C55",
    "text_muted": "#58736C",
}

# 兼容旧引用名
DARK_PALETTE = LIGHT_PALETTE


def themed(stylesheet: str) -> str:
    return Template(stylesheet).substitute(LIGHT_PALETTE)


APP_STYLESHEET = themed("""
QWidget {
    background: $canvas;
    color: $text;
    font-size: 13px;
}
QLabel, QWidget#controlRow {
    background: transparent;
}
QToolTip {
    background: $text;
    color: $surface;
    border: 1px solid $text;
    border-radius: 6px;
    padding: 5px 8px;
    font-size: 12px;
}
QFrame#sidebar {
    background: $sidebar;
    border-right: 1px solid $border;
}
QWidget#canvas {
    background: $canvas;
}
QFrame#bottomBar {
    background: $surface;
    border-top: 1px solid $border;
}
QFrame#divider {
    background: $border;
    max-height: 1px;
    min-height: 1px;
    border: none;
}
QLabel#logoBadge { background: transparent; }
QLabel#stepNumber {
    background: $selected;
    color: $primary_hover;
    border-radius: 13px;
    font-size: 12px;
    font-weight: 700;
}
QLabel#guideText {
    color: $text_secondary;
    font-size: 13px;
}
QPushButton#guideBtn {
    background: $surface_alt;
    border: 1px solid $border;
    border-radius: 9px;
    padding: 8px 12px;
    text-align: left;
    color: $primary_hover;
    font-weight: 600;
}
QPushButton#guideBtn:hover { background: $selected; }
QLabel#brandName {
    font-size: 16px;
    font-weight: 700;
    color: $text;
    background: transparent;
}
QLabel#statusMini {
    font-size: 12px;
    font-weight: 600;
    color: $primary;
    background: transparent;
}
QLabel#statusMini[live="true"] {
    color: $danger;
}
QLabel#sideSection {
    font-size: 11px;
    color: $text_muted;
    font-weight: 600;
    padding: 6px 6px 2px 6px;
    background: transparent;
}
QPushButton#navBtn {
    text-align: left;
    padding: 9px 12px;
    border-radius: 9px;
    border: 1px solid transparent;
    background: transparent;
    color: $text_secondary;
    font-size: 14px;
    font-weight: 500;
}
QPushButton#navBtn:hover {
    background: $canvas;
    color: $text;
}
QPushButton#navBtn:checked {
    background: $selected;
    border: 1px solid $selected;
    color: $primary;
    font-weight: 600;
}
QPushButton#sideMiniBtn {
    background: $surface;
    border: 1px solid $border;
    border-radius: 8px;
    padding: 8px 7px;
    color: $text_secondary;
    font-size: 12px;
    font-weight: 500;
}
QPushButton#sideMiniBtn:hover {
    background: $surface_alt;
    border-color: $border_strong;
    color: $text;
}
QPushButton#sideMiniBtn:pressed {
    background: $surface_2;
}
QPushButton#stealthBtn {
    background: $surface;
    border: 1px solid $border;
    border-radius: 8px;
    padding: 8px 10px;
    color: $text_secondary;
    font-size: 12px;
    font-weight: 600;
    text-align: left;
}
QPushButton#stealthBtn:hover {
    background: $surface_alt;
    color: $text;
}
QPushButton#stealthBtn:checked {
    background: $selected;
    border-color: $accent_border;
    color: $primary_hover;
}
QPushButton#stealthBtn[captureIssue="true"] {
    background: #fef2f2;
    border-color: #fecaca;
    color: $danger_hover;
}
QLabel#pageTitle {
    font-size: 22px;
    font-weight: 700;
    color: $text;
    background: transparent;
}
QLabel#sectionTitle {
    font-size: 14px;
    font-weight: 700;
    color: $text;
    background: transparent;
}
QLabel#muted {
    color: $text_muted;
    font-size: 12px;
    background: transparent;
}
QFrame#card {
    background: $surface;
    border: 1px solid $border;
    border-radius: 14px;
}
QFrame#meetingBanner {
    background: $selected;
    border: 1px solid $accent_border;
    border-radius: 12px;
}
QLineEdit, QPlainTextEdit, QComboBox, QSpinBox, QDoubleSpinBox, QListWidget {
    background: $input;
    border: 1px solid $border_strong;
    border-radius: 8px;
    padding: 7px 10px;
    color: $text;
    selection-background-color: $accent_border;
    selection-color: $text;
}
QLineEdit:focus, QPlainTextEdit:focus, QComboBox:focus, QSpinBox:focus, QDoubleSpinBox:focus {
    border: 1px solid $primary;
}
ComboBox { padding-right: 24px; }
ComboBox::drop-down {
    border: none;
    width: 24px;
}
QComboBox QAbstractItemView {
    background: $surface;
    border: 1px solid $border_strong;
    border-radius: 8px;
    padding: 4px;
    color: $text;
    outline: none;
    selection-background-color: $selected;
    selection-color: $primary_press;
}
QListWidget {
    padding: 4px;
    outline: none;
}
QListWidget::item {
    padding: 8px 10px;
    border-radius: 7px;
    color: $text_secondary;
}
QListWidget::item:hover {
    background: $surface_2;
    color: $text;
}
QListWidget::item:selected {
    background: $selected;
    color: $primary_press;
}
QPlainTextEdit#transcriptBox {
    background: $surface;
    border: 1px solid $border;
    border-radius: 12px;
    padding: 12px 14px;
    font-size: 14px;
    placeholder-text-color: $text_muted;
}
QSplitter::handle {
    background: $border;
    width: 1px;
    margin: 4px 6px;
}
QSplitter::handle:hover {
    background: $primary;
}
QPushButton {
    background: $surface;
    border: 1px solid $border_strong;
    border-radius: 8px;
    padding: 7px 14px;
    color: $text;
    font-weight: 500;
}
QPushButton:hover {
    background: $surface_alt;
    border-color: $border_strong;
}
QPushButton:pressed {
    background: $surface_2;
}
QPushButton:disabled {
    color: #738982;
    background: $surface_2;
    border-color: $border;
}
QPushButton#primaryBtn {
    background: $primary;
    border: 1px solid $primary;
    color: $surface;
    font-weight: 600;
    padding: 9px 20px;
    font-size: 14px;
    border-radius: 10px;
}
QPushButton#primaryBtn:hover { background: $primary_hover; border-color: $primary_hover; }
QPushButton#primaryBtn:pressed { background: $primary_press; border-color: $primary_press; }
QPushButton#dangerBtn {
    background: $danger;
    border: 1px solid $danger;
    color: $surface;
    font-weight: 600;
    padding: 9px 20px;
    font-size: 14px;
    border-radius: 10px;
}
QPushButton#dangerBtn:hover { background: $danger_hover; border-color: $danger_hover; }
QPushButton#dangerBtn:pressed { background: #991b1b; border-color: #991b1b; }
QPushButton#successBtn {
    background: $success_bg;
    border: 1px solid $success_border;
    color: $primary;
    font-weight: 600;
    padding: 8px 16px;
    border-radius: 9px;
}
QPushButton#successBtn:hover { background: $selected; border-color: $accent_border; color: $primary_hover; }
QPushButton#successBtn:disabled {
    background: $surface_2;
    border-color: $border;
    color: #738982;
}
QPushButton#saveBtn {
    background: $primary;
    border: 1px solid $primary;
    color: $surface;
    font-weight: 600;
    padding: 7px 16px;
    border-radius: 8px;
}
QPushButton#saveBtn:hover { background: $primary_hover; border-color: $primary_hover; }
QPushButton#saveBtn:pressed { background: $primary_press; }
QPushButton#ghostBtn {
    background: transparent;
    border: 1px solid $border;
    color: $text_secondary;
    padding: 6px 12px;
    border-radius: 8px;
}
QPushButton#ghostBtn:hover {
    background: $surface;
    border-color: $border_strong;
    color: $text;
}
QPushButton#ghostBtn:pressed {
    background: $surface_2;
}
QPushButton#pillBtn {
    background: $surface_2;
    border: 1px solid transparent;
    border-radius: 8px;
    padding: 7px 12px;
    color: $text_secondary;
    font-weight: 500;
}
QPushButton#pillBtn:hover {
    color: $text;
    background: $surface_2;
}
QPushButton#pillBtn:checked {
    background: $selected;
    border: 1px solid $accent_border;
    color: $primary;
    font-weight: 600;
}
QPushButton:focus, QPushButton#navBtn:focus, QPushButton#guideBtn:focus, QPushButton#ghostBtn:focus,
QPushButton#saveBtn:focus, QPushButton#primaryBtn:focus, QPushButton#pillBtn:focus {
    border-color: $warm;
}
QCheckBox {
    min-height: 26px;
    spacing: 7px;
    color: $text_secondary;
    background: transparent;
}
CheckBox::indicator {
    width: 16px;
    height: 16px;
    border-radius: 4px;
    border: 1px solid $border_strong;
    background: $surface;
}
CheckBox::indicator:hover {
    border-color: $primary;
}
CheckBox::indicator:checked {
    background: $primary;
    border-color: $primary;
}
CheckBox::indicator:disabled { border-color: $border; background: $border_strong; }
CheckBox::indicator:disabled:checked { background: $text_muted; }
QCheckBox:disabled { color: $text_muted; }
CheckBox::indicator:focus { border-color: $warm; }
QSlider::groove:horizontal {
    height: 4px;
    background: $border;
    border-radius: 2px;
}
QSlider::sub-page:horizontal {
    background: $primary;
    border-radius: 2px;
}
QSlider::handle:horizontal {
    width: 14px;
    height: 14px;
    margin: -5px 0;
    border-radius: 7px;
    background: $surface;
    border: 2px solid $primary;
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
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 0; }
QScrollBar:horizontal {
    background: transparent;
    height: 7px;
}
QScrollBar::handle:horizontal {
    background: $border_strong;
    border-radius: 3px;
    min-width: 24px;
}
QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal { width: 0; }
""")


def make_scrollable(page: QWidget) -> QScrollArea:
    area = QScrollArea()
    area.setWidgetResizable(True)
    area.setFrameShape(QFrame.Shape.NoFrame)
    area.setWidget(page)
    return area


def make_card(
    margins: Tuple[int, int, int, int] = (18, 16, 18, 16), spacing: int = 12
) -> Tuple[QFrame, QVBoxLayout]:
    card = QFrame()
    card.setObjectName("card")
    lay = QVBoxLayout(card)
    lay.setContentsMargins(*margins)
    lay.setSpacing(spacing)
    return card, lay


def make_divider() -> QFrame:
    line = QFrame()
    line.setObjectName("divider")
    line.setFrameShape(QFrame.Shape.HLine)
    return line
