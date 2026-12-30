from __future__ import annotations

from functools import lru_cache

from PySide6.QtCore import QPointF, QRectF, QSize, Qt
from PySide6.QtGui import QColor, QIcon, QPainter, QPainterPath, QPen, QPixmap

from .theme import LIGHT_PALETTE


def wave_mark(size: int) -> QPixmap:
    """共用的音波标识，保留高分屏像素。"""
    pixmap = QPixmap(size * 2, size * 2)
    pixmap.setDevicePixelRatio(2)
    pixmap.fill(Qt.GlobalColor.transparent)
    with QPainter(pixmap) as painter:
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.scale(size / 36, size / 36)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(LIGHT_PALETTE["primary"]))
        painter.drawRoundedRect(QRectF(0, 0, 36, 36), 11, 11)
        for index, height in enumerate((8, 16, 23, 14, 7)):
            painter.setBrush(QColor(LIGHT_PALETTE["warm" if index == 4 else "surface"]))
            painter.drawRoundedRect(QRectF(6.5 + index * 5, 18 - height / 2, 3, height), 1.5, 1.5)
    return pixmap


def _draw_glyph(p: QPainter, name: str) -> None:
    """在 24x24 逻辑坐标系内绘制统一 1.85px 线宽的极简线性图标（零 QtSvg 依赖）。"""
    if name == "mic":
        p.drawRoundedRect(QRectF(9, 2.5, 6, 11), 3, 3)
        p.drawArc(QRectF(5, 6.5, 14, 11.5), 180 * 16, 180 * 16)
        p.drawLine(QPointF(12, 18), QPointF(12, 21.5))
        p.drawLine(QPointF(8.5, 21.5), QPointF(15.5, 21.5))
    elif name == "guide":
        p.drawEllipse(QPointF(12, 12), 9.5, 9.5)
        path = QPainterPath()
        path.moveTo(9, 9)
        path.cubicTo(9.4, 5, 16.8, 5.8, 14.8, 10.5)
        path.cubicTo(14, 12, 12, 11.8, 12, 14.2)
        p.drawPath(path)
        p.drawPoint(QPointF(12, 17.2))
    elif name == "down":
        p.drawLine(QPointF(5, 9), QPointF(12, 16))
        p.drawLine(QPointF(12, 16), QPointF(19, 9))
    elif name == "camera":
        path = QPainterPath()
        path.moveTo(4, 7.5)
        path.lineTo(7.5, 7.5)
        path.lineTo(9.2, 4.5)
        path.lineTo(14.8, 4.5)
        path.lineTo(16.5, 7.5)
        path.lineTo(20, 7.5)
        path.quadTo(21.5, 7.5, 21.5, 9)
        path.lineTo(21.5, 18.5)
        path.quadTo(21.5, 20, 20, 20)
        path.lineTo(4, 20)
        path.quadTo(2.5, 20, 2.5, 18.5)
        path.lineTo(2.5, 9)
        path.quadTo(2.5, 7.5, 4, 7.5)
        p.drawPath(path)
        p.drawEllipse(QPointF(12, 13.5), 3.3, 3.3)
    elif name == "book":
        p.drawRoundedRect(QRectF(4.5, 3, 15, 18), 2, 2)
        p.drawLine(QPointF(8.5, 3), QPointF(8.5, 21))
        p.drawLine(QPointF(11.5, 8.5), QPointF(16.5, 8.5))
        p.drawLine(QPointF(11.5, 12.5), QPointF(15.5, 12.5))
    elif name == "history":
        p.drawArc(QRectF(3.5, 3.5, 17, 17), 30 * 16, 300 * 16)
        p.drawLine(QPointF(3.5, 5), QPointF(3.5, 9.5))
        p.drawLine(QPointF(3.5, 9.5), QPointF(8, 9.5))
        p.drawLine(QPointF(12, 7.5), QPointF(12, 12.5))
        p.drawLine(QPointF(12, 12.5), QPointF(15.5, 14.5))
    elif name == "settings":
        p.drawEllipse(QPointF(12, 12), 3.2, 3.2)
        p.drawEllipse(QPointF(12, 12), 7.6, 7.6)
        for dx, dy in ((0, -9.8), (0, 9.8), (-9.8, 0), (9.8, 0)):
            p.drawLine(
                QPointF(12 + dx * 0.78, 12 + dy * 0.78),
                QPointF(12 + dx, 12 + dy),
            )
    elif name == "phone":
        p.drawRoundedRect(QRectF(6, 2.5, 12, 19), 2.5, 2.5)
        p.drawLine(QPointF(10.5, 18.2), QPointF(13.5, 18.2))
    elif name == "shield":
        path = QPainterPath()
        path.moveTo(12, 2.5)
        path.lineTo(19.5, 5.5)
        path.lineTo(19.5, 11.5)
        path.quadTo(19.5, 17.8, 12, 21.5)
        path.quadTo(4.5, 17.8, 4.5, 11.5)
        path.lineTo(4.5, 5.5)
        path.closeSubpath()
        p.drawPath(path)
    elif name == "layers":
        top = QPainterPath()
        top.moveTo(12, 3.5)
        top.lineTo(20.5, 8)
        top.lineTo(12, 12.5)
        top.lineTo(3.5, 8)
        top.closeSubpath()
        p.drawPath(top)
        p.drawLine(QPointF(3.5, 12.5), QPointF(12, 17))
        p.drawLine(QPointF(12, 17), QPointF(20.5, 12.5))
        p.drawLine(QPointF(3.5, 16.5), QPointF(12, 21))
        p.drawLine(QPointF(12, 21), QPointF(20.5, 16.5))
    elif name == "list":
        for y in (6.5, 12, 17.5):
            p.drawLine(QPointF(4, y), QPointF(5.2, y))
            p.drawLine(QPointF(8.5, y), QPointF(20, y))
    elif name == "bookmark":
        path = QPainterPath()
        path.moveTo(6, 3.5)
        path.lineTo(18, 3.5)
        path.lineTo(18, 20.5)
        path.lineTo(12, 16.2)
        path.lineTo(6, 20.5)
        path.closeSubpath()
        p.drawPath(path)
    elif name == "sparkles":
        path = QPainterPath()
        path.moveTo(12, 3)
        path.quadTo(12, 12, 21, 12)
        path.quadTo(12, 12, 12, 21)
        path.quadTo(12, 12, 3, 12)
        path.quadTo(12, 12, 12, 3)
        p.drawPath(path)
    elif name == "zap":
        path = QPainterPath()
        path.moveTo(13.5, 2.5)
        path.lineTo(4.5, 13.5)
        path.lineTo(11.5, 13.5)
        path.lineTo(10.5, 21.5)
        path.lineTo(19.5, 10.5)
        path.lineTo(12.5, 10.5)
        path.closeSubpath()
        p.drawPath(path)
    elif name == "plus":
        p.drawLine(QPointF(12, 5), QPointF(12, 19))
        p.drawLine(QPointF(5, 12), QPointF(19, 12))
    elif name == "check":
        p.drawLine(QPointF(4.5, 12.5), QPointF(9.5, 17.5))
        p.drawLine(QPointF(9.5, 17.5), QPointF(19.5, 6.5))
    elif name == "folder":
        path = QPainterPath()
        path.moveTo(3.5, 6.5)
        path.lineTo(9.5, 6.5)
        path.lineTo(11.5, 9)
        path.lineTo(20.5, 9)
        path.lineTo(20.5, 19)
        path.lineTo(3.5, 19)
        path.closeSubpath()
        p.drawPath(path)
    elif name == "terminal":
        p.drawLine(QPointF(4.5, 7), QPointF(10, 12))
        p.drawLine(QPointF(10, 12), QPointF(4.5, 17))
        p.drawLine(QPointF(12, 17), QPointF(19.5, 17))


def _render_pixmap(name: str, color: str, size: int) -> QPixmap:
    dpr = 2
    pm = QPixmap(size * dpr, size * dpr)
    pm.setDevicePixelRatio(dpr)
    pm.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pm)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    scale = size / 24.0
    painter.scale(scale, scale)
    pen = QPen(QColor(color), 1.85, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
    painter.setPen(pen)
    painter.setBrush(Qt.BrushStyle.NoBrush)
    _draw_glyph(painter, name)
    painter.end()
    return pm


@lru_cache(maxsize=128)
def ui_icon(
    name: str,
    color: str = "#94a3b8",
    active_color: str = "#ffffff",
    size: int = 16,
) -> QIcon:
    """生成高分屏矢量图标，支持普通态与选中态双色。"""
    icon = QIcon()
    normal_pm = _render_pixmap(name, color, size)
    active_pm = _render_pixmap(name, active_color, size)
    icon.addPixmap(normal_pm, QIcon.Mode.Normal, QIcon.State.Off)
    icon.addPixmap(active_pm, QIcon.Mode.Normal, QIcon.State.On)
    icon.addPixmap(active_pm, QIcon.Mode.Active, QIcon.State.On)
    icon.addPixmap(normal_pm, QIcon.Mode.Disabled, QIcon.State.Off)
    return icon


def icon_size(px: int = 15) -> QSize:
    return QSize(px, px)
