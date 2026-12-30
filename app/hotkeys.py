from __future__ import annotations

import json
import subprocess
import threading
from typing import Any, Dict, List, Optional

from PySide6.QtCore import QObject, Signal

from . import platform_mac

_MAC_MODIFIERS = {
    "ctrl", "control", "alt", "option", "opt", "shift", "cmd", "command", "meta", "super", "win",
}


class HotkeyManager(QObject):
    """Register global hotkeys and re-emit them as Qt signals.

    - macOS: 使用 `mac_helper`（Carbon RegisterEventHotKey），无需辅助功能权限；
    - Windows/Linux: 使用 `keyboard` 库。
    """

    toggle_overlay = Signal()
    screenshot = Signal()
    add_shot = Signal()
    submit_shots = Signal()
    toggle_listen = Signal()
    answer_now = Signal()
    quit = Signal()
    failed = Signal(str)

    def __init__(self, hotkeys: Dict[str, str], parent=None) -> None:
        super().__init__(parent)
        self._hotkeys = dict(hotkeys or {})
        self._handles: List[Any] = []
        self._keyboard = None
        self._mac_proc: Optional[subprocess.Popen] = None
        self._mac_thread: Optional[threading.Thread] = None
        self._stopping = False

    def _signal_map(self) -> Dict[str, Any]:
        return {
            "toggle_overlay": self.toggle_overlay,
            "screenshot": self.screenshot,
            "add_shot": self.add_shot,
            "submit_shots": self.submit_shots,
            "toggle_listen": self.toggle_listen,
            "answer_now": self.answer_now,
            "quit": self.quit,
        }

    def start(self) -> None:
        self._stopping = False
        if platform_mac.IS_MAC:
            self._start_mac()
            return
        self._start_keyboard()

    def _start_mac(self) -> None:
        helper = platform_mac.find_mac_helper()
        if helper is None:
            self.failed.emit("未找到 macOS 热键辅助程序 mac_helper，全局热键不可用")
            return
        signals = self._signal_map()
        spec = {}
        for name in signals:
            combo = (self._hotkeys.get(name) or "").strip()
            if not combo:
                continue
            # 旧版 helper 只保留最后一个普通键，多余的键会悄悄改变实际快捷键。
            parts = [part.strip().lower() for part in combo.split("+")]
            if not all(parts) or sum(part not in _MAC_MODIFIERS for part in parts) != 1:
                self.failed.emit(f"注册热键 {combo} 失败：请指定一个按键及所需修饰键")
                continue
            spec[name] = combo
        if not spec:
            return
        try:
            proc = subprocess.Popen(
                [str(helper), "hotkeys", "--spec", json.dumps(spec)],
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                bufsize=1,
            )
        except Exception as exc:
            self.failed.emit(f"启动 macOS 全局热键服务失败：{exc}")
            return

        self._mac_proc = proc

        def active() -> bool:
            return self._mac_proc is proc and not self._stopping

        def reader() -> None:
            assert proc.stdout is not None
            registration_error = False
            try:
                for line in proc.stdout:
                    if not active():
                        return
                    text = line.strip()
                    if not text:
                        continue
                    try:
                        payload = json.loads(text)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(payload, dict):
                        continue
                    action = payload.get("action")
                    # 注册失败也包含 action，必须先处理错误，避免误触截图或退出。
                    if "error" in payload:
                        registration_error = True
                        if isinstance(action, str):
                            spec.pop(action, None)
                        combo = payload.get("combo", "")
                        err = payload.get("error") or "未知错误"
                        self.failed.emit(
                            f"注册热键 {platform_mac.display_hotkey(str(combo))} 失败：{err}"
                        )
                        continue
                    if payload.get("ready"):
                        registration_error = False
                    elif isinstance(action, str) and action in spec:
                        signals[action].emit()
                if active() and not registration_error:
                    try:
                        code = proc.wait(timeout=0.5)
                        detail = f"退出码 {code}"
                    except subprocess.TimeoutExpired:
                        detail = "输出通道关闭"
                    if active():
                        self.failed.emit(f"macOS 全局热键服务已停止（{detail}），请重新应用热键设置")
            except Exception as exc:
                if active():
                    self.failed.emit(f"读取 macOS 全局热键失败：{exc}")

        self._mac_thread = threading.Thread(target=reader, daemon=True)
        self._mac_thread.start()

    def _start_keyboard(self) -> None:
        try:
            import keyboard
        except Exception as exc:
            self.failed.emit(f"加载全局热键库失败：{exc}")
            return

        self._keyboard = keyboard
        for name, signal in self._signal_map().items():
            combo = (self._hotkeys.get(name) or "").strip()
            if not combo:
                continue
            try:
                handle = keyboard.add_hotkey(combo, signal.emit, suppress=False)
                self._handles.append(handle)
            except Exception as exc:
                self.failed.emit(f"注册热键 {combo} 失败：{exc}")

    def stop(self) -> None:
        self._stopping = True
        if self._mac_proc is not None:
            proc, self._mac_proc = self._mac_proc, None
            try:
                proc.terminate()
                proc.wait(timeout=1.5)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
            self._mac_thread = None
            return

        if self._keyboard is None:
            return
        for handle in self._handles:
            try:
                self._keyboard.remove_hotkey(handle)
            except Exception:
                pass
        self._handles.clear()
        self._keyboard = None
