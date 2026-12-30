from __future__ import annotations

import ipaddress
import json
import secrets
import socket
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, urlparse

from PySide6.QtCore import QObject, Qt, Signal, Slot

from .config import resource_path
from .hints import pick_hint

MOBILE_PAGE = resource_path("app/mobile.html")


def _is_usable_lan_ip(addr: str) -> bool:
    try:
        ip = ipaddress.IPv4Address(addr)
    except ValueError:
        return False
    if ip.is_loopback or ip.is_link_local or ip.is_unspecified:
        return False
    # 避开常见 VPN TUN 虚拟网段（如 Clash/Mihomo Fake-IP 198.18.0.0/15）
    if ip in ipaddress.IPv4Network("198.18.0.0/15"):
        return False
    return ip.is_private


def lan_ip() -> str:
    """获取本机局域网 IPv4 地址，macOS 上优先探测 en0/en1 以避开 VPN TUN 虚拟网卡。"""
    if sys.platform == "darwin":
        for iface in ("en0", "en1", "en2", "en3"):
            try:
                out = subprocess.check_output(
                    ["ipconfig", "getifaddr", iface],
                    stderr=subprocess.DEVNULL,
                    text=True,
                    timeout=1.5,
                ).strip()
                if _is_usable_lan_ip(out):
                    return out
            except Exception:
                continue

    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.connect(("8.8.8.8", 80))
        candidate = sock.getsockname()[0]
        if _is_usable_lan_ip(candidate):
            return candidate
    except OSError:
        pass
    finally:
        sock.close()

    try:
        candidate = socket.gethostbyname(socket.gethostname())
        if _is_usable_lan_ip(candidate):
            return candidate
    except OSError:
        pass
    return "127.0.0.1"


class RemoteState:
    """手机端轮询用的共享状态，所有读写都加锁。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._revision = 0
        self._status = "待命"
        self._listening = False
        self._auto = True
        self._shots = 0
        self._transcript = ""
        self._answers: List[Dict[str, Any]] = []
        self._answer_id = 0
        self._images: Dict[int, Tuple[bytes, str]] = {}
        self._image_id = 0
        self._hotkeys: Dict[str, str] = {}
        # 识别中 / 等答案时先给用户一句可以开口的垫话
        self._hint = ""

    def set_status(self, text: str) -> None:
        with self._lock:
            self._revision += 1
            self._status = text

    def set_listening(self, value: bool) -> None:
        with self._lock:
            self._revision += 1
            self._listening = bool(value)

    def set_auto(self, value: bool) -> None:
        with self._lock:
            self._revision += 1
            self._auto = bool(value)

    def set_shots(self, count: int) -> None:
        with self._lock:
            self._revision += 1
            self._shots = max(0, int(count))

    def set_hotkeys(self, hotkeys: Dict[str, str]) -> None:
        with self._lock:
            self._revision += 1
            self._hotkeys = dict(hotkeys or {})

    def add_transcript(self, line: str) -> None:
        with self._lock:
            self._revision += 1
            self._transcript += (chr(10) if self._transcript else "") + line
            if len(self._transcript) > 8000:
                self._transcript = self._transcript[-8000:]

    def set_hint(self) -> None:
        """识别中或等答案时，给手机端一句可以先开口的垫话。"""
        with self._lock:
            self._revision += 1
            if not self._hint:
                self._hint = pick_hint()

    def clear_hint(self) -> None:
        with self._lock:
            self._revision += 1
            self._hint = ""

    def _store_images_locked(self, images: Optional[List[bytes]]) -> List[int]:
        ids: List[int] = []
        for raw in images or []:
            if not raw:
                continue
            self._image_id += 1
            mime = "image/jpeg" if raw[:3] == b"\xff\xd8\xff" else "image/png"
            self._images[self._image_id] = (bytes(raw), mime)
            ids.append(self._image_id)
        return ids

    def _prune_images_locked(self) -> None:
        # 图片与卡片同寿命。超限时仅移除最早的缩略图引用，仍保留答案文字。
        remaining = 30
        keep = set()
        for card in reversed(self._answers):
            ids = card["images"]
            if len(ids) > remaining:
                card["images"] = ids[-remaining:] if remaining else []
            remaining -= len(card["images"])
            keep.update(card["images"])
        for image_id in self._images.keys() - keep:
            del self._images[image_id]

    def get_image(self, image_id: int) -> Optional[Tuple[bytes, str]]:
        with self._lock:
            return self._images.get(int(image_id))

    def begin_answer(self, kind: str, question: str = "", images: Optional[List[bytes]] = None) -> None:
        with self._lock:
            self._revision += 1
            self._answer_id += 1
            img_ids = self._store_images_locked(images)
            self._answers.append(
                {
                    "id": self._answer_id,
                    "kind": kind,
                    "q": (question or "").strip()[-200:],
                    "images": img_ids,
                    "text": "",
                    "done": False,
                    "error": "",
                }
            )
            self._answers = self._answers[-20:]
            self._prune_images_locked()

    def append_answer(self, text: str) -> None:
        if not text:
            return
        with self._lock:
            self._revision += 1
            # 答案开始出字了，垫话就该收起
            self._hint = ""
            if self._answers:
                self._answers[-1]["text"] += text

    def end_answer(self, error: str = "") -> None:
        with self._lock:
            self._revision += 1
            self._hint = ""
            if self._answers:
                self._answers[-1]["done"] = True
                if error:
                    self._answers[-1]["error"] = error

    def drop_answer(self) -> None:
        """丢弃最后一条尚未结束的回答（例如模型判断为“等待问题”）。"""
        with self._lock:
            self._revision += 1
            self._hint = ""
            if self._answers and not self._answers[-1]["done"]:
                self._answers.pop()
                self._prune_images_locked()

    def clear(self) -> None:
        with self._lock:
            self._revision += 1
            self._transcript = ""
            self._answers = []
            self._images.clear()
            self._shots = 0
            self._status = "待命"
            self._hint = ""

    def snapshot(self, since: str = "") -> Optional[Dict[str, Any]]:
        with self._lock:
            if since == str(self._revision):
                return None
            return {
                "revision": self._revision,
                "status": self._status,
                "listening": self._listening,
                "auto": self._auto,
                "shots": self._shots,
                "transcript": self._transcript,
                "answers": [dict(item) for item in self._answers],
                "hint": self._hint,
                "hotkeys": dict(self._hotkeys),
            }


class RemoteServer(QObject):
    """局域网 HTTP 服务：手机扫码打开页面，轮询状态并远程触发操作。"""

    screenshot_requested = Signal()
    answer_requested = Signal()
    listen_requested = Signal(bool)
    auto_requested = Signal(bool)
    shot_add_requested = Signal()
    shot_submit_requested = Signal()
    clear_requested = Signal()
    phone_connected = Signal()
    _command = Signal(int, str, object)

    def __init__(self, state: RemoteState, port: int = 0, parent=None) -> None:
        super().__init__(parent)
        self.state = state
        self._epoch = 0
        self._command.connect(self._dispatch, Qt.QueuedConnection)
        self.token = ""
        self._port = int(port or 0)
        self._httpd: Optional[ThreadingHTTPServer] = None
        self._thread: Optional[threading.Thread] = None
        self._connected = False
        self.url = ""

    @Slot(int, str, object)
    def _dispatch(self, epoch: int, path: str, value) -> None:
        # HTTP 线程验过授权的指令，仍须在 Qt 主线程确认配对尚有效。
        if epoch != self._epoch or not self.running:
            return
        if path == "/":
            if not self._connected:
                self._connected = True
                self.phone_connected.emit()
        elif path == "/api/listen":
            self.listen_requested.emit(value)
        elif path == "/api/auto":
            self.auto_requested.emit(value)
        else:
            signal = {
                "/api/screenshot": self.screenshot_requested,
                "/api/answer": self.answer_requested,
                "/api/shot/add": self.shot_add_requested,
                "/api/shot/submit": self.shot_submit_requested,
                "/api/clear": self.clear_requested,
            }.get(path)
            if signal is not None:
                signal.emit()

    @property
    def running(self) -> bool:
        return self._httpd is not None

    def start(self) -> str:
        if self._httpd is not None:
            return self.url
        self.state.clear()
        self._epoch += 1
        self.token = secrets.token_urlsafe(24)
        handler = self._make_handler()
        self._httpd = ThreadingHTTPServer(("0.0.0.0", self._port), handler)
        self._httpd.daemon_threads = True
        self._thread = threading.Thread(target=self._httpd.serve_forever, args=(0.1,), daemon=True)
        self._thread.start()
        port = self._httpd.server_address[1]
        self.url = f"http://{lan_ip()}:{port}/?t={self.token}"
        return self.url

    def stop(self) -> None:
        self._epoch += 1
        self.token = ""
        httpd, self._httpd = self._httpd, None
        if httpd is not None:
            httpd.shutdown()
            httpd.server_close()
        self._thread = None
        self.state.clear()
        self._connected = False
        self.url = ""

    def _make_handler(self):
        server = self
        session_token = self.token
        epoch = self._epoch

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args) -> None:  # noqa: D401
                return

            def _authorized(self, query: Dict[str, List[str]]) -> bool:
                supplied = query.get("t", [""])[0]
                return bool(
                    session_token
                    and session_token == server.token
                    and supplied.isascii()
                    and secrets.compare_digest(supplied, session_token)
                )

            def _send(self, code: int, body: bytes, ctype: str) -> None:
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("Referrer-Policy", "no-referrer")
                self.send_header("Connection", "close")
                self.close_connection = True
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self) -> None:
                parsed = urlparse(self.path)
                query = parse_qs(parsed.query)
                if not self._authorized(query):
                    self._send(403, b"forbidden", "text/plain; charset=utf-8")
                    return
                if parsed.path in ("/", "/index.html"):
                    try:
                        html = MOBILE_PAGE.read_bytes()
                    except OSError as exc:
                        self._send(500, str(exc).encode("utf-8"), "text/plain; charset=utf-8")
                        return
                    self._send(200, html, "text/html; charset=utf-8")
                    server._command.emit(epoch, "/", None)
                elif parsed.path == "/api/state":
                    snapshot = server.state.snapshot(query.get("since", [""])[0])
                    if snapshot is None:
                        self._send(204, b"", "application/json")
                        return
                    body = json.dumps(snapshot, ensure_ascii=False).encode("utf-8")
                    self._send(200, body, "application/json; charset=utf-8")
                elif parsed.path.startswith("/api/image/"):
                    raw_id = parsed.path[len("/api/image/") :].strip("/")
                    try:
                        image_id = int(raw_id)
                    except ValueError:
                        self._send(404, b"not found", "text/plain; charset=utf-8")
                        return
                    found = server.state.get_image(image_id)
                    if found is None:
                        self._send(404, b"not found", "text/plain; charset=utf-8")
                        return
                    data, mime = found
                    self._send(200, data, mime)
                else:
                    self._send(404, b"not found", "text/plain; charset=utf-8")

            def do_POST(self) -> None:
                parsed = urlparse(self.path)
                query = parse_qs(parsed.query)
                if not self._authorized(query):
                    self._send(403, b"forbidden", "text/plain; charset=utf-8")
                    return
                try:
                    length = int(self.headers.get("Content-Length") or 0)
                    if length < 0 or length > 4096:
                        raise ValueError
                    raw = self.rfile.read(length) if length else b""
                    data = json.loads(raw or b"{}")
                    if not isinstance(data, dict) or (
                        parsed.path in ("/api/listen", "/api/auto") and not isinstance(data.get("on"), bool)
                    ):
                        raise ValueError
                except (ValueError, UnicodeDecodeError):
                    self._send(400, b"invalid input", "text/plain")
                    return
                if not self._authorized(query):
                    self._send(403, b"forbidden", "text/plain")
                    return
                if parsed.path not in (
                    "/api/screenshot",
                    "/api/answer",
                    "/api/listen",
                    "/api/auto",
                    "/api/shot/add",
                    "/api/shot/submit",
                    "/api/clear",
                ):
                    self._send(404, b"not found", "text/plain; charset=utf-8")
                    return
                server._command.emit(epoch, parsed.path, data.get("on"))
                self._send(202, b'{"accepted":true}', "application/json; charset=utf-8")

        return Handler
