from __future__ import annotations

from typing import Optional, Tuple

from . import platform_mac

Rect = Tuple[int, int, int, int]


def require_rect(rect: Optional[Rect]) -> Rect:
    """窗口和选区截图不得在范围失效时扩大到整个桌面。"""
    if (not isinstance(rect, (tuple, list)) or len(rect) != 4
            or any(type(value) is not int for value in rect)):
        raise ValueError("未能确定截图范围，请重新选择窗口或区域。")
    left, top, right, bottom = rect
    if right <= left or bottom <= top:
        raise ValueError("截图范围无效，请重新选择窗口或区域。")
    return left, top, right, bottom


def _encode_png(png_bytes: bytes) -> bytes:
    """统一压成 JPEG，避免大图把视觉请求撑爆。"""
    try:
        import io

        from PIL import Image

        image = Image.open(io.BytesIO(png_bytes)).convert("RGB")
        if image.width > 2560:
            ratio = 2560 / image.width
            image = image.resize(
                (2560, max(1, int(image.height * ratio))), Image.Resampling.LANCZOS
            )
        buffer = io.BytesIO()
        image.save(buffer, format="JPEG", quality=88, optimize=True)
        return buffer.getvalue()
    except Exception:
        # Pillow 不可用时退回原始 PNG，避免直接截不了图。
        return png_bytes


def grab_screen(rect: Optional[Rect] = None) -> bytes:
    """截取屏幕；rect 为截图坐标系下的 (left, top, right, bottom)，缺省截整个虚拟桌面。"""
    if rect is not None:
        rect = require_rect(rect)
    if platform_mac.IS_MAC:
        perms = platform_mac.check_permissions()
        if not perms.get("screen"):
            raise RuntimeError(
                "缺少「屏幕录制与系统音频录制」权限。"
                "请到 系统设置 → 隐私与安全性 → 屏幕录制与系统音频录制 中勾选「offercoming」并重启应用。"
            )

    import mss
    import mss.tools

    with mss.mss() as sct:
        if rect is None:
            monitor = sct.monitors[0]
        else:
            left, top, right, bottom = rect
            width = right - left
            height = bottom - top
            monitor = {"left": left, "top": top, "width": width, "height": height}
        shot = sct.grab(monitor)
        png_bytes = mss.tools.to_png(shot.rgb, shot.size)

    return _encode_png(png_bytes)


def grab_desktop_image() -> bytes:
    """Capture the whole virtual desktop (all monitors) as JPEG/PNG bytes."""
    return grab_screen(None)


def active_window_rect() -> Optional[Rect]:
    """返回前台窗口矩形；取不到（或已最小化）时返回 None。"""
    if platform_mac.IS_MAC:
        return platform_mac.active_window_rect()

    try:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.windll.user32
        hwnd = user32.GetForegroundWindow()
        if not hwnd:
            return None
        rect = wintypes.RECT()
        if not user32.GetWindowRect(hwnd, ctypes.byref(rect)):
            return None
        # 最小化窗口会返回 -32000 之类的坐标
        if rect.left <= -30000 or rect.top <= -30000:
            return None
        if rect.right - rect.left < 40 or rect.bottom - rect.top < 40:
            return None
        return (rect.left, rect.top, rect.right, rect.bottom)
    except Exception:
        return None


def _screen_transform(geo, monitors):
    """匹配单个显示器。Qt 可能只缩放尺寸，也可能连原点一起缩放。"""
    direct, scaled = [], []
    for monitor in monitors:
        left, top = monitor["left"], monitor["top"]
        width, height = monitor["width"], monitor["height"]
        # 分辨率或方向不符时不猜测屏幕，允许逻辑尺寸四舍五入。
        if abs(geo.width() * height - geo.height() * width) > max(width, height):
            continue
        sx, sy = width / geo.width(), height / geo.height()
        transform = (sx, sy, left - geo.x() * sx, top - geo.y() * sy)
        if (left, top) == (geo.x(), geo.y()):
            direct.append(transform)
        elif (left, top) == (round(geo.x() * sx), round(geo.y() * sy)):
            scaled.append(transform)
    matches = direct or scaled
    return matches[0] if len(matches) == 1 else None


def logical_to_physical(rect: "object") -> Optional[Rect]:
    """按选区所在屏幕映射到 mss 坐标，跨缩放比例或经过桌面空隙时取消。"""
    try:
        import mss
        from PySide6.QtGui import QGuiApplication, QRegion

        if not rect.isValid():
            return None
        with mss.mss() as sct:
            monitors = sct.monitors[1:]

        remaining = QRegion(rect)
        transform = None
        for screen in QGuiApplication.screens():
            geo = screen.geometry()
            if not geo.intersects(rect):
                continue
            current = _screen_transform(geo, monitors)
            if current is None or (transform is not None and transform != current):
                return None
            transform = current
            remaining = remaining.subtracted(QRegion(geo))
        if transform is None or not remaining.isEmpty():
            return None
        sx, sy, dx, dy = transform
        left = round(rect.x() * sx + dx)
        top = round(rect.y() * sy + dy)
        right = round((rect.x() + rect.width()) * sx + dx)
        bottom = round((rect.y() + rect.height()) * sy + dy)
        if right - left < 8 or bottom - top < 8:
            return None
        return (left, top, right, bottom)
    except Exception:
        return None
