"""macOS 原生能力桥接层。

通过随应用分发的轻量原生 Swift 工具 ``mac_helper`` 提供：
- 免驱动系统音频回环采集（ScreenCaptureKit）
- 前台非本应用窗口矩形获取（CGWindowListCopyWindowInfo）
- 全局热键注册（Carbon RegisterEventHotKey，无需辅助功能权限）
- 屏幕录制 / 麦克风权限检查与系统设置跳转
- CoreAudio 输入设备列表
"""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

IS_MAC = sys.platform == "darwin"
IS_WIN = sys.platform == "win32"
SOURCE_HELPER = "mac_helper-1.0.1"

_VIRTUAL_LOOPBACK_KEYWORDS = (
    "blackhole",
    "soundflower",
    "loopback",
    "vb-cable",
    "existential",
    "background music",
    "virtual",
)


def default_ui_font() -> str:
    if IS_MAC:
        return "PingFang SC"
    if IS_WIN:
        return "Microsoft YaHei UI"
    return ""


def display_hotkey(combo: str) -> str:
    """将配置里的热键字符串格式化成更符合当前平台习惯的文字。"""
    raw = (combo or "").strip()
    if not raw:
        return "未设置"
    mouse_names = {
        "mouse_middle": "鼠标中键",
        "mouse_button_4": "鼠标侧键4",
        "mouse_button_5": "鼠标侧键5",
    }
    if not IS_MAC:
        parts = [p.strip().lower() for p in raw.split("+") if p.strip()]
        return "+".join(mouse_names.get(p, p) for p in parts)
    mapping = {
        "ctrl": "⌃",
        "control": "⌃",
        "alt": "⌥",
        "option": "⌥",
        "opt": "⌥",
        "shift": "⇧",
        "cmd": "⌘",
        "command": "⌘",
        "meta": "⌘",
        "super": "⌘",
        "win": "⌘",
        "enter": "↩",
        "return": "↩",
        "space": "Space",
        "esc": "Esc",
        "escape": "Esc",
        **mouse_names,
    }
    parts = [p.strip().lower() for p in raw.split("+") if p.strip()]
    return "".join(mapping.get(p, p.upper() if len(p) == 1 else p.capitalize()) for p in parts)


def find_mac_helper() -> Optional[Path]:
    """查找 mac_helper 可执行文件，兼容源码运行与 PyInstaller .app 打包。"""
    if not IS_MAC:
        return None
    candidates: List[Path] = []
    if getattr(sys, "frozen", False):
        exe_dir = Path(sys.executable).resolve().parent
        candidates.append(exe_dir / "mac_helper")
        candidates.append(exe_dir.parent / "Resources" / "mac_helper")
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            candidates.append(Path(meipass) / "mac_helper")
    root = Path(__file__).resolve().parent.parent
    # 旧版辅助程序可能选择其它应用的窗口，源码模式只使用同步编译过的版本。
    candidates.append(root / "native" / "bin" / SOURCE_HELPER)

    for path in candidates:
        if path.is_file():
            try:
                mode = path.stat().st_mode
                if not (mode & stat.S_IXUSR):
                    path.chmod(mode | stat.S_IXUSR)
            except OSError:
                pass
            return path
    return None


def _run_helper_json(args: List[str], timeout: float = 4.0) -> Optional[Any]:
    helper = find_mac_helper()
    if helper is None:
        return None
    try:
        proc = subprocess.run(
            [str(helper), *args],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        out = (proc.stdout or "").strip()
        if not out:
            return None
        return json.loads(out)
    except Exception:
        return None


def check_permissions() -> Dict[str, Any]:
    data = _run_helper_json(["check-permissions"], timeout=3.0)
    if isinstance(data, dict):
        return data
    return {"screen": False, "microphone": "unknown", "accessibility": False}


def request_screen_permission() -> bool:
    data = _run_helper_json(["request-screen-perm"], timeout=5.0)
    return bool(isinstance(data, dict) and data.get("screen"))


def open_screen_settings() -> bool:
    data = _run_helper_json(["open-screen-settings"], timeout=4.0)
    return bool(isinstance(data, dict) and data.get("ok"))


def open_mic_settings() -> bool:
    data = _run_helper_json(["open-mic-settings"], timeout=4.0)
    return bool(isinstance(data, dict) and data.get("ok"))


def open_input_monitoring_settings() -> bool:
    data = _run_helper_json(["open-input-monitoring-settings"], timeout=4.0)
    return bool(isinstance(data, dict) and data.get("ok"))


def active_window_rect(exclude_pid: Optional[int] = None) -> Optional[Tuple[int, int, int, int]]:
    args = ["active-window"]
    pid = os.getpid() if exclude_pid is None else int(exclude_pid)
    if pid > 0:
        args.extend(["--exclude-pid", str(pid)])
    data = _run_helper_json(args, timeout=3.0)
    if not isinstance(data, dict):
        return None
    try:
        left = int(data["left"])
        top = int(data["top"])
        right = int(data["right"])
        bottom = int(data["bottom"])
    except (KeyError, TypeError, ValueError):
        return None
    if right - left < 40 or bottom - top < 40:
        return None
    return (left, top, right, bottom)


def list_audio_inputs() -> List[Dict[str, Any]]:
    data = _run_helper_json(["list-audio-inputs"], timeout=3.0)
    if isinstance(data, list):
        return [item for item in data if isinstance(item, dict)]
    return []


def find_virtual_loopback_name() -> Optional[str]:
    """查找用户可能安装的虚拟回环音频设备（如 BlackHole）。"""
    for dev in list_audio_inputs():
        name = str(dev.get("name") or "")
        low = name.lower()
        if any(kw in low for kw in _VIRTUAL_LOOPBACK_KEYWORDS):
            return name
    return None


def enable_overlay_all_spaces(widget: Any) -> None:
    """让悬浮窗在 macOS 全屏应用和多桌面（Spaces）上也能显示。"""
    if not IS_MAC:
        return
    try:
        import ctypes
        from PySide6.QtWidgets import QApplication

        if QApplication.platformName() in ("offscreen", "minimal"):
            return
        win_id = int(widget.winId())
        if not win_id:
            return
        objc = ctypes.cdll.LoadLibrary("/usr/lib/libobjc.A.dylib")
        objc.sel_registerName.restype = ctypes.c_void_p
        objc.sel_registerName.argtypes = [ctypes.c_char_p]

        objc_msgSend = objc.objc_msgSend
        objc_msgSend.restype = ctypes.c_void_p
        objc_msgSend.argtypes = [ctypes.c_void_p, ctypes.c_void_p]

        sel_window = objc.sel_registerName(b"window")
        ns_window = objc_msgSend(ctypes.c_void_p(win_id), sel_window)
        if not ns_window:
            return

        # NSWindowCollectionBehaviorCanJoinAllSpaces (1<<0)
        # | NSWindowCollectionBehaviorStationary (1<<4)
        # | NSWindowCollectionBehaviorFullScreenAuxiliary (1<<8)
        behavior = ctypes.c_uint64((1 << 0) | (1 << 4) | (1 << 8))
        sel_set_behavior = objc.sel_registerName(b"setCollectionBehavior:")
        msg_set = ctypes.CFUNCTYPE(None, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint64)(
            ("objc_msgSend", objc)
        )
        msg_set(ns_window, sel_set_behavior, behavior)

        # NSFloatingWindowLevel = 3, NSStatusWindowLevel = 25
        sel_set_level = objc.sel_registerName(b"setLevel:")
        msg_level = ctypes.CFUNCTYPE(None, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_long)(
            ("objc_msgSend", objc)
        )
        msg_level(ns_window, sel_set_level, 25)
    except Exception:
        pass


def set_dock_hidden(hidden: bool) -> bool:
    """macOS 在本地收起窗口时可选隐藏 Dock 图标（NSApplicationActivationPolicyAccessory=1）。"""
    if not IS_MAC:
        return False
    try:
        import ctypes
        from PySide6.QtWidgets import QApplication

        if QApplication.platformName() in ("offscreen", "minimal"):
            return False
        objc = ctypes.cdll.LoadLibrary("/usr/lib/libobjc.A.dylib")
        objc.objc_getClass.restype = ctypes.c_void_p
        objc.objc_getClass.argtypes = [ctypes.c_char_p]
        objc.sel_registerName.restype = ctypes.c_void_p
        objc.sel_registerName.argtypes = [ctypes.c_char_p]

        ns_app_cls = objc.objc_getClass(b"NSApplication")
        sel_shared = objc.sel_registerName(b"sharedApplication")
        msg_ptr = ctypes.CFUNCTYPE(ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p)(
            ("objc_msgSend", objc)
        )
        ns_app = msg_ptr(ns_app_cls, sel_shared)
        if not ns_app:
            return False

        # Regular = 0, Accessory = 1
        policy = 1 if hidden else 0
        sel_set_policy = objc.sel_registerName(b"setActivationPolicy:")
        msg_policy = ctypes.CFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_long)(
            ("objc_msgSend", objc)
        )
        return bool(msg_policy(ns_app, sel_set_policy, policy))
    except Exception:
        return False


def detect_meetings() -> List[Dict[str, Any]]:
    """检测当前正在运行的常见会议软件（腾讯会议、飞书、Zoom、Teams 等）。"""
    if not IS_MAC:
        return []
    data = _run_helper_json(["detect-meetings"], timeout=2.5)
    if isinstance(data, list):
        return [item for item in data if isinstance(item, dict)]
    return []


def smart_detect_audio() -> Dict[str, Any]:
    """智能探测音频源：检测系统回环就绪状态与各麦克风实时音量 RMS。"""
    result: Dict[str, Any] = {
        "loopback_ready": False,
        "loopback_note": "",
        "active_mic": "",
        "devices": [],
    }
    if IS_MAC:
        perms = check_permissions()
        if perms.get("screen") and find_mac_helper() is not None:
            result["loopback_ready"] = True
            result["loopback_note"] = "ScreenCaptureKit 系统回环已就绪（免驱动）"
        else:
            vname = find_virtual_loopback_name()
            if vname:
                result["loopback_ready"] = True
                result["loopback_note"] = f"检测到虚拟回环声卡：{vname}"
            else:
                result["loopback_note"] = "请先授权「屏幕录制与系统音频录制」权限"

    try:
        import numpy as np
        import sounddevice as sd

        best_rms = 0.0
        best_name = ""
        for idx, dev in enumerate(sd.query_devices()):
            if int(dev.get("max_input_channels") or 0) <= 0:
                continue
            name = str(dev.get("name") or f"Device {idx}")
            rms = 0.0
            try:
                sr = int(dev.get("default_samplerate") or 16000)
                rec = sd.rec(
                    int(sr * 0.25),
                    samplerate=sr,
                    channels=1,
                    dtype="float32",
                    device=idx,
                )
                sd.wait()
                rms = float(np.sqrt(np.mean(np.square(rec)))) if rec.size else 0.0
            except Exception:
                rms = -1.0
            result["devices"].append({"name": name, "rms": round(rms, 5)})
            if rms > best_rms:
                best_rms = rms
                best_name = name
        if best_name:
            result["active_mic"] = best_name
    except Exception:
        pass
    return result
