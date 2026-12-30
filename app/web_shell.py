from __future__ import annotations

import copy
import json
import secrets
import threading
import time
from concurrent.futures import Future, TimeoutError
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import parse_qs, urlparse

from PySide6.QtCore import QObject, QThread, Qt, Signal, Slot
from PySide6.QtWidgets import QFileDialog, QInputDialog, QMessageBox, QWidget

from . import platform_mac
from .config import (
    APP_DIR,
    APP_NAME,
    COMPANY_TEMPLATE,
    DEFAULT_CONFIG,
    EXAM_PROMPT,
    INTERVIEW_PROMPT,
    company_path,
    delete_company,
    is_loopback_url,
    list_companies,
    load_company,
    load_knowledge,
    resource_path,
    sanitize_company_name,
    save_company,
    save_config,
    save_knowledge,
)
from .codex_models import discover_codex_models
from .control import (
    CODEX_EFFORT_LABELS,
    REVIEW_PROMPT,
    capture_status_text,
    format_session_detail as _format_session_detail,
    history_context,
    index_message,
    normalize_text_provider,
)
from .dialogs import CallLogDialog, MCPManagerDialog, PanelJobs
from .document_import import cancel_imports, import_documents
from .history import HistoryStore
from .llm import OpenAICompatibleClient, create_text_client, detect_cli_subscriptions
from .rag import FOLDER_INDEXER
from .review import ReviewTasks, choose_review
from .setup import (
    LEVEL_TEXT,
    SetupDialog,
    check_environment,
    format_results,
    overall_level,
    speech_setup_state,
)
from .talking_points import load_talking_points_raw, save_talking_points_raw
from .ui.widgets import AudioProbeWorker, TextLLMWorker
from .workers import ConnectionTestWorker

WEB_UI_FILE = resource_path("app/web_ui/index.html")

# 浏览器只交换可编辑字段。令牌、服务命令、目录映射等留在 Python 进程内。
_FORM_FIELDS = {
    "text_api": ("provider", "base_url", "model", "thinking_effort", "temperature"),
    "vision_api": ("base_url", "model", "thinking_effort", "temperature"),
    "asr_api": ("base_url", "model", "language"),
    "asr_stream": ("model_dir",),
    "asr_local": ("enabled",),
    "audio": ("source", "dual_channel", "mute_you", "mute_them", "auto_detect_meetings",
              "chunk_seconds", "silence_rms"),
    "answer": ("auto", "question_only", "debounce_seconds", "min_new_chars"),
    "knowledge": ("company", "enabled", "depth"),
    # 防共享由 set_stealth 即时保存，旧表单不得覆盖当前请求。
    "ui": ("hide_dock_in_stealth", "opacity", "font_size"),
    "capture": ("mode",),
    "hotkeys": tuple(DEFAULT_CONFIG["hotkeys"]),
    "prompts": ("interview", "exam"),
}
_CREDENTIAL_SECTIONS = ("text_api", "vision_api", "asr_api")


class _WebNavAdapter:
    """兼容 app.py 中 panel.tabs.setCurrentIndex(1) 的跳转调用。"""

    def __init__(self, panel: "WebControlPanel") -> None:
        self._panel = panel

    def setCurrentIndex(self, idx: int) -> None:  # noqa: N802
        target = "settings" if idx == 1 else "interview"
        self._panel._eval_js(f"switchPage('{target}')")


def _model_label(rel_path: str) -> str:
    name = Path(rel_path).name
    if "2025-06-30" in name and "zh" in name:
        return "中文高精度（2025 版，英文弱）"
    if "bilingual" in name:
        return "中英双语（2023 版，较快）"
    return name


class WebControlPanel(QObject):
    """基于 macOS 原生 WKWebView 的 Linear / macOS 极简风主控窗口（零额外 Chromium 体积）。"""

    start_listen = Signal()
    stop_listen = Signal()
    screenshot = Signal()
    add_shot = Signal()
    submit_shots = Signal()
    clear_shots = Signal()
    clear_context_requested = Signal()
    answer_now = Signal()
    overlay_toggle = Signal()
    hide_for_sharing_requested = Signal()
    remote_toggle = Signal()
    save_notes = Signal()
    bookmark_requested = Signal()
    talking_points_toggle = Signal()
    talking_points_updated = Signal(str)
    auto_toggled = Signal(bool)
    config_saved = Signal(dict)
    _action_requested = Signal(object, object)

    def __init__(
        self, config: Dict[str, Any], history: Optional[HistoryStore] = None
    ) -> None:
        super().__init__()
        self._config = copy.deepcopy(config)
        normalize_text_provider(self._config["text_api"])
        self._history = history or HistoryStore()
        self._lock = threading.Lock()
        self._catalog_lock = threading.Lock()
        self._closed = threading.Event()
        self._httpd: Optional[ThreadingHTTPServer] = None
        self._srv_thread: Optional[threading.Thread] = None
        self._action_requested.connect(self._run_action, Qt.ConnectionType.QueuedConnection)
        self.sharing_hidden = False
        self._jobs = PanelJobs(self)
        self._token = secrets.token_urlsafe(12)

        self._status = "待命"
        self._capture_status = "pending" if self._config["ui"].get("stealth_mode") else "off"
        self._capture_detail = ""
        self._listening = False
        self._started_at = None
        self._pending_shots = 0
        self._detected_meeting = ""
        self._tp_progress = [0, 0]
        self._transcript_lines: List[str] = []
        self._transcript_revision = 0
        self._history_revision = 0
        self._qa_generation = 0
        self._reviews = ReviewTasks()
        self._optimizing: set[str] = set()
        self._action_in_progress = False
        self._dialog_parent = QWidget()
        self._dialog_parent.resize(1, 1)
        self._llm_worker: Any = None
        self._test_worker: Optional[ConnectionTestWorker] = None
        self._probe_worker: Optional[AudioProbeWorker] = None

        self.tabs = _WebNavAdapter(self)
        try:
            self._start_webview()
        except Exception:
            self.shutdown()
            raise

    @property
    def dialog_parent(self) -> QWidget:
        return self._dialog_parent

    @property
    def native_window(self):
        return getattr(self, "_window", None)

    def busy_workers(self) -> List[QThread]:
        workers = self.findChildren(QThread) + self._dialog_parent.findChildren(QThread)
        return [worker for worker in workers if worker.isRunning()]

    def has_pending_jobs(self) -> bool:
        return self._jobs.has_pending()

    def shutdown(self) -> None:
        if self._closed.is_set():
            return
        self._closed.set()
        cancel_imports(self._dialog_parent)
        self._reviews.cancel()
        self._jobs.close()
        if self._httpd is not None:
            if self._srv_thread is not None and self._srv_thread.is_alive():
                self._httpd.shutdown()
                self._srv_thread.join(timeout=1)
            self._httpd.server_close()
            self._httpd = None
        # 保持对话框父窗口存活，直到控制器确认下载、MCP 等子线程全部结束。

    def _start_webview(self) -> None:
        import AppKit
        import Foundation
        import WebKit

        self._AppKit = AppKit
        self._Foundation = Foundation
        self._html = WEB_UI_FILE.read_bytes()

        # 启动本机回环 HTTP 服务（仅绑定本机回环地址）
        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), self._make_handler())
        self._httpd.daemon_threads = True
        self._port = self._httpd.server_address[1]
        self._srv_thread = threading.Thread(target=self._httpd.serve_forever, args=(0.1,), daemon=True)
        self._srv_thread.start()

        # 创建 macOS 原生 NSWindow + WKWebView
        ui = self._config.get("ui", {})
        w = max(840, int(ui.get("panel_width", 1100)))
        h = max(580, int(ui.get("panel_height", 740)))
        rect = Foundation.NSMakeRect(160, 120, w, h)
        style = (
            AppKit.NSWindowStyleMaskTitled
            | AppKit.NSWindowStyleMaskClosable
            | AppKit.NSWindowStyleMaskMiniaturizable
            | AppKit.NSWindowStyleMaskResizable
        )
        self._window = AppKit.NSWindow.alloc().initWithContentRect_styleMask_backing_defer_(
            rect, style, AppKit.NSBackingStoreBuffered, False
        )
        self._window.setTitle_(APP_NAME)
        self._window.setMinSize_(Foundation.NSMakeSize(820, 560))
        self._window.setReleasedWhenClosed_(False)
        self._window.center()

        wk_cfg = WebKit.WKWebViewConfiguration.alloc().init()
        wk_cfg.setWebsiteDataStore_(WebKit.WKWebsiteDataStore.nonPersistentDataStore())
        from .mac_editing import create_webview

        self._webview = create_webview(
            self._window.contentView().bounds(), wk_cfg, f"http://127.0.0.1:{self._port}/?t={self._token}"
        )
        self._webview.setAutoresizingMask_(
            AppKit.NSViewWidthSizable | AppKit.NSViewHeightSizable
        )
        self._window.setContentView_(self._webview)
        self._load_url()

    def _load_url(self) -> None:
        comps = self._Foundation.NSURLComponents.alloc().init()
        comps.setScheme_("http")
        comps.setHost_("127.0.0.1")
        comps.setPort_(int(self._port))
        comps.setPath_("/")
        qitem = self._Foundation.NSURLQueryItem.queryItemWithName_value_("t", self._token)
        comps.setQueryItems_([qitem])
        ns_url = comps.URL()
        req = self._Foundation.NSURLRequest.requestWithURL_(ns_url)
        self._webview.loadRequest_(req)

    def _eval_js(self, script: str) -> None:
        try:
            self._webview.evaluateJavaScript_completionHandler_(script, None)
        except Exception:
            pass

    # ---- 与 ControlPanel 100% 兼容的窗口控制方法 ----

    def show(self) -> None:
        self._window.makeKeyAndOrderFront_(None)

    def hide(self) -> None:
        self._window.orderOut_(None)

    def raise_(self) -> None:
        self._window.orderFront_(None)

    def activateWindow(self) -> None:  # noqa: N802
        self._AppKit.NSApplication.sharedApplication().activateIgnoringOtherApps_(True)
        self._window.makeKeyAndOrderFront_(None)

    def showNormal(self) -> None:  # noqa: N802
        if self._window.isMiniaturized():
            self._window.deminiaturize_(None)
        self.show()

    def showMinimized(self) -> None:  # noqa: N802
        self._window.miniaturize_(None)

    def isVisible(self) -> bool:  # noqa: N802
        return bool(self._window.isVisible())

    def show_and_focus(self) -> None:
        self.showNormal()
        self.activateWindow()

    def geometry_config(self) -> Dict[str, Any]:
        frame = self._window.contentView().bounds()
        return {"panel_width": int(frame.size.width), "panel_height": int(frame.size.height)}

    # ---- 与 app.py 通信的状态更新方法 ----

    def set_status(self, text: str) -> None:
        with self._lock:
            self._status = (text or "待命").strip()

    def set_capture_status(self, state: str, detail: str) -> None:
        with self._lock:
            self._capture_status = state
            self._capture_detail = detail

    def set_listening(self, listening: bool) -> None:
        with self._lock:
            if listening and not self._listening:
                self._started_at = time.monotonic()
            elif not listening:
                self._started_at = None
            self._listening = bool(listening)

    def set_pending_shots(self, count: int) -> None:
        with self._lock:
            self._pending_shots = max(0, int(count))

    def set_detected_meeting(self, name: str) -> None:
        with self._lock:
            self._detected_meeting = str(name or "")

    def refresh_talking_points_progress(self, done: int, total: int) -> None:
        with self._lock:
            self._tp_progress = [int(done), int(total)]

    def append_transcript(self, line: str) -> None:
        with self._lock:
            self._transcript_revision += 1
            self._transcript_lines.append(str(line))
            if len(self._transcript_lines) > 600:
                self._transcript_lines = self._transcript_lines[-600:]

    def clear_transcript(self) -> None:
        with self._lock:
            self._transcript_lines.clear()
            self._transcript_revision += 1

    def set_auto(self, on: bool) -> None:
        with self._lock:
            self._config.setdefault("answer", {})["auto"] = bool(on)

    def refresh_history(self) -> None:
        with self._lock:
            self._history_revision += 1

    def _history_payload(self) -> list:
        return [
            {key: s.get(key) for key in ("id", "title", "tr_count", "qa_count", "active")}
            for s in self._history.list_sessions()
        ]

    def _list_stream_models(self) -> List[Dict[str, str]]:
        current = str((self._config.get("asr_stream") or {}).get("model_dir") or "")
        found: List[str] = []
        models_dir = APP_DIR / "models"
        if models_dir.is_dir():
            for item in sorted(models_dir.iterdir()):
                if item.is_dir() and (item / "tokens.txt").exists():
                    found.append(f"models/{item.name}")
        if current and current not in found:
            found.insert(0, current)
        return [{"value": r, "label": _model_label(r)} for r in found]

    def _folders_payload(self) -> List[Dict[str, str]]:
        folders_map = (self._config.get("knowledge") or {}).get("folders") or {}
        company = str((self._config.get("knowledge") or {}).get("company") or "")
        out: List[Dict[str, str]] = []
        for f in folders_map.get("") or []:
            out.append({"scope": "", "path": str(f)})
        if company:
            for f in folders_map.get(company) or []:
                out.append({"scope": company, "path": str(f)})
        return out

    def _capture_payload_locked(self) -> Dict[str, Any]:
        enabled = bool(self._config["ui"].get("stealth_mode"))
        label, hint = capture_status_text(self._capture_status, self._capture_detail, enabled)
        return {
            "stealth_mode": enabled,
            "capture_status": self._capture_status,
            "capture_detail": self._capture_detail,
            "capture_label": label,
            "capture_hint": hint,
        }

    def _state_payload(self, transcript_revision: int = -1) -> Dict[str, Any]:
        """高频轮询只取内存中的动态状态，不读取资料、凭证或数据库。"""
        with self._lock:
            cfg = self._config
            payload = {
                "status": self._status,
                **self._capture_payload_locked(),
                "listening": self._listening,
                "elapsed_seconds": int(time.monotonic() - self._started_at) if self._started_at is not None else 0,
                "pending_shots": self._pending_shots,
                "detected_meeting": self._detected_meeting,
                "tp_progress": list(self._tp_progress),
                "transcript_revision": self._transcript_revision,
                "history_revision": self._history_revision,
                "reviewing": list(self._reviews.pending),
                "auto": cfg["answer"]["auto"],
                "display_hotkeys": {
                    k: platform_mac.display_hotkey(v) if v else ""
                    for k, v in cfg.get("hotkeys", {}).items()
                },
            }
            if transcript_revision != self._transcript_revision:
                payload["transcript_lines"] = list(self._transcript_lines)
            return payload

    def _company_payload(self) -> Dict[str, Any]:
        company = self._config["knowledge"].get("company", "")
        return {
            "company": company,
            "companies": list_companies(),
            "company_text": load_company(company),
            "tp_text": load_talking_points_raw(company),
            "folders": self._folders_payload(),
        }

    def _form_payload(self) -> Dict[str, Any]:
        cfg = {
            section: {field: self._config[section][field] for field in fields
                      if field in self._config.get(section, {})}
            for section, fields in _FORM_FIELDS.items()
        }
        for section in _CREDENTIAL_SECTIONS:
            cfg[section]["has_api_key"] = bool(self._config[section].get("api_key"))
        return {
            "config": cfg,
            **self._company_payload(),
            "knowledge_text": load_knowledge(),
            "stream_models": self._list_stream_models(),
            "cli_avail": detect_cli_subscriptions(),
            "codex_efforts": CODEX_EFFORT_LABELS,
            "speech_setup": speech_setup_state(self._config),
            "show_guide": not self._config["ui"].get("onboarding_seen", False),
        }

    def _merge_form(self, form: Dict[str, Any]) -> Dict[str, Any]:
        # 浏览器只能更新当前表单字段，不能回写旧的 MCP、挂载列表或凭证。
        cfg = copy.deepcopy(self._config)
        if not isinstance(form, dict):
            raise ValueError("无效设置。")
        for section, fields in _FORM_FIELDS.items():
            values = form.get(section, {})
            if not isinstance(values, dict):
                raise ValueError("无效设置。")
            cfg.setdefault(section, {}).update({k: values[k] for k in fields if k in values})
        if cfg["knowledge"].get("company") != self._config["knowledge"].get("company"):
            raise ValueError("当前公司已变更，请确认资料后重新保存。")
        for section in _CREDENTIAL_SECTIONS:
            dest, original = cfg[section], self._config[section]
            values = form.get(section, {})
            if "api_key" in values:
                dest["api_key"] = str(values["api_key"] or "").strip()
            elif any(original.get(k) != dest.get(k) for k in ("base_url", "provider")):
                dest["api_key"] = ""
        text = cfg["text_api"]
        if text.get("provider") != self._config["text_api"].get("provider"):
            # 即便仅收到 provider 的局部更新，也不能沿用此前的地址、模型或思考模式。
            defaults = DEFAULT_CONFIG["text_api"] if text["provider"] == "openai_compatible" else {}
            if text["provider"] == "ollama":
                defaults = {"base_url": "http://localhost:11434/v1", "model": "llama3.2"}
            for key in ("base_url", "model", "thinking_effort"):
                if key not in form.get("text_api", {}):
                    text[key] = defaults.get(key, "off" if key == "thinking_effort" else "")
        if text.get("provider") == "ollama" and not is_loopback_url(text.get("base_url")):
            raise ValueError("本地 Ollama 仅接受本机回环地址，如 http://localhost:11434/v1。")
        normalize_text_provider(text)
        return cfg

    def _commit(self, cfg: Dict[str, Any]) -> None:
        save_config(cfg)
        self._reviews.config_change(self._config, cfg)
        with self._lock:
            if cfg["ui"].get("stealth_mode", False) != self._config["ui"].get("stealth_mode", False):
                self._capture_status = "pending" if cfg["ui"]["stealth_mode"] else "off"
                self._capture_detail = ""
            self._config = cfg
        self.config_saved.emit(copy.deepcopy(cfg))

    def _update_section(self, section: str, **updates: Any) -> None:
        cfg = copy.deepcopy(self._config)
        cfg.setdefault(section, {}).update(updates)
        self._commit(cfg)

    def _dispatch_action(self, data: Dict[str, Any]) -> Dict[str, Any]:
        """HTTP 线程没有 Qt 事件循环。提交到 GUI 线程，等待真实操作回执。"""
        if self._closed.is_set():
            return {"ok": False, "message": "控制台已关闭"}
        if data.get("action") == "codex_models":
            # 只返回模型元数据，耗时的命令留在 HTTP 工作线程，避免阻塞 Qt 事件循环。
            if not self._catalog_lock.acquire(blocking=False):
                return {"ok": False, "message": "正在读取模型，请稍后刷新。"}
            try:
                return {"ok": True, **discover_codex_models()}
            except Exception:
                return {"ok": False, "message": "无法读取模型列表，可使用默认模型或手动填写。"}
            finally:
                self._catalog_lock.release()
        future = Future()
        if QThread.currentThread() == self.thread():
            self._run_action(data, future)
        else:
            self._action_requested.emit(data, future)
        while not self._closed.is_set():
            try:
                return future.result(timeout=10)
            except TimeoutError:
                # 已弹出对话框时应等待用户，尚未开始的任务超时后禁止延迟执行。
                if future.cancel():
                    return {"ok": False, "message": "控制台忙，请稍后重试"}
        return {"ok": False, "message": "控制台已关闭"}

    @Slot(object, object)
    def _run_action(self, data: dict, future: Future) -> None:
        if not future.set_running_or_notify_cancel():
            return
        # Qt 对话框会进入嵌套事件循环，网页仍可能提交另一次切换、保存或删除。
        if self._action_in_progress:
            future.set_result({"ok": False, "message": "请先完成当前弹窗中的操作。"})
            return
        self._action_in_progress = True
        try:
            if self._closed.is_set():
                raise ValueError("控制台已关闭")
            result = self._execute_action(data)
        except (OSError, ValueError) as exc:
            result = {"ok": False, "message": str(exc)}
        except Exception as exc:
            result = {"ok": False, "message": f"操作未完成（{type(exc).__name__}）"}
        finally:
            self._action_in_progress = False
        future.set_result(result)

    def _execute_action(self, data: dict) -> dict:
        act = data.get("action")
        if self.sharing_hidden:
            return {"ok": False, "message": "窗口已收起，请先从菜单栏恢复。"}
        events = {
            "hide_for_sharing": self.hide_for_sharing_requested,
            "toggle_listen": self.stop_listen if self._listening else self.start_listen,
            "start_listen": self.start_listen,
            "answer_now": self.answer_now,
            "screenshot": self.screenshot,
            "add_shot": self.add_shot,
            "submit_shots": self.submit_shots,
            "clear_shots": self.clear_shots,
            "toggle_overlay": self.overlay_toggle,
            "toggle_tp": self.talking_points_toggle,
            "toggle_remote": self.remote_toggle,
            "save_notes": self.save_notes,
            "bookmark": self.bookmark_requested,
            "clear_transcript": self.clear_context_requested,
        }
        if act in events:
            events[act].emit()
            return {"ok": True}
        if act == "load_forms":
            return {"ok": True, **self._form_payload()}
        if act == "dismiss_guide":
            if not self._config["ui"].get("onboarding_seen", False):
                self._update_section("ui", onboarding_seen=True)
            return {"ok": True}
        if act == "set_stealth":
            enabled = data.get("enabled")
            if not isinstance(enabled, bool):
                raise ValueError("请明确选择开启或关闭防共享。")
            self._update_section("ui", stealth_mode=enabled)
            with self._lock:
                return {"ok": True, **self._capture_payload_locked()}
        if act == "set_audio_flag":
            key = str(data.get("key") or "")
            if key not in ("dual_channel", "mute_you", "mute_them"):
                raise ValueError("不支持该音频选项。")
            self._update_section("audio", **{key: bool(data.get("value"))})
        elif act in ("set_auto", "set_question_only", "set_knowledge_enabled"):
            section, key = {
                "set_auto": ("answer", "auto"),
                "set_question_only": ("answer", "question_only"),
                "set_knowledge_enabled": ("knowledge", "enabled"),
            }[act]
            on = bool(data.get("value"))
            self._update_section(section, **{key: on})
            if act == "set_auto":
                self.auto_toggled.emit(on)
        elif act == "set_practice":
            on = bool(data.get("value"))
            was_listening = self._listening
            self._update_section("audio", source="microphone" if on else "loopback")
            if on and not was_listening:
                self.start_listen.emit()
        elif act == "set_capture_mode":
            mode = data.get("mode")
            if mode not in ("window", "region", "full"):
                raise ValueError("无效截图范围。")
            self._update_section("capture", mode=mode)
        elif act == "select_company":
            name = str(data.get("company") or "")
            if name and name not in list_companies():
                raise ValueError("公司资料不存在。")
            self._update_section("knowledge", company=name)
            return {"ok": True, **self._company_payload()}
        elif act in ("save_company", "save_tp"):
            name = str(data.get("company") or "")
            if name != self._config["knowledge"].get("company", ""):
                raise ValueError("公司已变更，未覆盖资料。")
            txt = str(data.get("text") or "")
            if act == "save_company":
                if not name:
                    raise ValueError("请先新建或选择一个公司。")
                save_company(name, txt)
            else:
                save_talking_points_raw(txt, name)
                self.talking_points_updated.emit(txt)
            return {"ok": True, "message": "已保存公司资料" if act == "save_company" else "提词卡已保存"}
        elif act == "save_all":
            cfg = self._merge_form(data["config"])
            if "knowledge_text" in data:
                save_knowledge(str(data["knowledge_text"] or ""))
            co = cfg["knowledge"].get("company", "")
            if co and "company_text" in data:
                save_company(co, str(data["company_text"] or ""))
            if "tp_text" in data:
                save_talking_points_raw(str(data["tp_text"] or ""), co)
            self._commit(cfg)
            if "tp_text" in data:
                self.talking_points_updated.emit(str(data["tp_text"] or ""))
            keys = {k: bool(cfg[k].get("api_key")) for k in _CREDENTIAL_SECTIONS}
            message = ("公司草稿未保存，请先选择公司。其他设置已保存。"
                       if not co and "company_text" in data else "已保存设置与当前资料")
            return {"ok": True, "message": message, "has_keys": keys, "speech_setup": speech_setup_state(cfg)}
        elif act == "delete_session":
            sid = int(data.get("id") or 0)
            if not sid:
                raise ValueError("请先选择会话。")
            if QMessageBox.question(
                self._dialog_parent, "删除会话", "确认删除选中会话的转写、问答、书签和复盘？"
            ) != QMessageBox.StandardButton.Yes:
                return {"ok": False, "message": "已取消删除"}
            if self._history.delete_session(sid) is False:
                raise ValueError("会话仍在进行中或已不存在，请停止监听并刷新后重试。")
            self._reviews.cancel(sid)
            self.refresh_history()
            return {"ok": True, "message": "已删除会话"}
        elif act == "remove_folder":
            scope = str(data.get("scope") or "")
            path = str(data.get("path") or "")
            folders = copy.deepcopy(self._config["knowledge"].get("folders") or {})
            folders[scope] = [f for f in folders.get(scope, []) if f != path]
            self._update_section("knowledge", folders=folders)
            return {"ok": True, "folders": self._folders_payload(), "message": "已移除文件夹"}
        elif act in ("reindex_folders", "add_folder"):
            company = self._config["knowledge"].get("company", "")
            if company != str(data.get("company") or ""):
                raise ValueError("当前公司已变更，请重试。")
            folders = copy.deepcopy(self._config["knowledge"].get("folders") or {})
            if act == "add_folder":
                path = QFileDialog.getExistingDirectory(self._dialog_parent, "选择要挂载索引的本地文件夹")
                if not path:
                    return {"ok": False}
                if path not in folders.setdefault(company, []):
                    folders[company].append(path)
                    self._update_section("knowledge", folders=folders)
            paths = list(folders.get("") or []) + (list(folders.get(company) or []) if company else [])
            self._jobs.submit(
                lambda: FOLDER_INDEXER.sync_folders(paths, scope=company, force=act == "reindex_folders"),
                lambda stats: self._notify(index_message(stats)),
                lambda error: self._notify(f"索引失败：{error}"),
            )
            return {"ok": True, "folders": self._folders_payload(), "message": "正在索引文件夹…"}
        elif act == "reset_hotkeys":
            return {"ok": True, "hotkeys": dict(DEFAULT_CONFIG["hotkeys"]), "message": "已恢复默认快捷键，请保存生效"}
        elif act == "reset_prompts":
            return {"ok": True, "interview": INTERVIEW_PROMPT, "exam": EXAM_PROMPT, "message": "已恢复默认提示词，请保存生效"}
        elif act in ("open_input_perm", "open_screen_perm"):
            opened = (platform_mac.open_input_monitoring_settings() if act == "open_input_perm"
                      else platform_mac.open_screen_settings())
            if not opened:
                raise ValueError("无法打开系统设置，请手动打开。")
        elif act in ("open_call_log", "open_mcp", "open_setup"):
            if act == "open_call_log":
                dlg = CallLogDialog(self._dialog_parent)
            elif act == "open_mcp":
                servers = self._config.get("mcp", {}).get("servers", [])
                dlg = MCPManagerDialog(servers, self._dialog_parent)
                dlg.servers_updated.connect(lambda values: self._on_mcp_updated(values, dlg))
            else:
                dlg = SetupDialog(copy.deepcopy(self._config), self._dialog_parent)
                ready = []
                def select_model(path: str) -> None:
                    if self._on_setup_model_ready(path):
                        ready.append(path)
                dlg.model_ready.connect(select_model)
            dlg.exec()
            dlg.deleteLater()
            if act == "open_setup":
                return {"ok": True, "stream_models": self._list_stream_models(), "model_ready": bool(ready),
                        "speech_setup": speech_setup_state(self._config),
                        "model_dir": self._config["asr_stream"].get("model_dir", "")}
        elif act in ("new_company", "delete_company"):
            if act == "new_company":
                name, ok = QInputDialog.getText(self._dialog_parent, "新建公司", "公司名称：")
                if not ok:
                    return {"ok": False}
                name = sanitize_company_name(name)
                if not name or company_path(name).exists():
                    raise ValueError("名称无效或已存在。")
                save_company(name, COMPANY_TEMPLATE.format(company=name))
            else:
                name = str(data.get("company") or "")
                if not name or name != self._config["knowledge"].get("company"):
                    raise ValueError("请选择要删除的公司。")
                if QMessageBox.question(
                    self._dialog_parent, "删除公司",
                    f"确定删除“{name}”的公司资料及未保存草稿？已保存的提词卡、文件夹挂载和历史会话将保留。"
                ) != QMessageBox.StandardButton.Yes:
                    return {"ok": False}
                delete_company(name)
                if company_path(name).exists():
                    raise OSError("无法删除公司资料。")
                name = ""
            self._update_section("knowledge", company=name)
            return {"ok": True, **self._company_payload()}
        elif act == "import_knowledge":
            imported = import_documents(self._dialog_parent)
            return {"ok": bool(imported.text), "append_text": imported.text,
                    "message": "已取消导入" if imported.cancelled else imported.message}
        elif act == "check_env":
            self._qt_check_env()
        elif act == "probe_audio":
            self._qt_probe_audio()
            return {"ok": True, "message": "正在探测音频源…"}
        elif act == "test_connection":
            self._qt_test_connection(str(data.get("kind") or "text"), self._merge_form(data["config"]))
            return {"ok": True, "message": "正在测试连接…"}
        elif act == "optimize_company":
            self._qt_optimize_company(str(data.get("company") or ""), str(data.get("text") or ""),
                                      str(data.get("knowledge") or ""))
            return {"ok": True, "message": "AI 正在整理公司资料…"}
        elif act == "cancel_review":
            sid = int(data.get("id") or 0)
            if sid not in self._reviews.pending:
                return {"ok": False, "message": "该会话没有正在生成的复盘"}
            self._reviews.cancel(sid)
            return {"ok": True, "message": "本次复盘已取消，不会覆盖原记录"}
        elif act == "generate_review":
            if not self._qt_generate_review(int(data.get("id") or 0)):
                return {"ok": False, "message": "已取消复盘"}
            return {"ok": True, "message": "正在生成复盘总结…"}
        elif act == "ask_history":
            self._qt_ask_history(str(data.get("query") or ""), str(data.get("depth") or "balanced"))
        else:
            raise ValueError("不支持该操作。")
        return {"ok": True}

    def _notify(self, text: str) -> None:
        self.set_status(text)
        self._eval_js(f"toast({json.dumps(text)})")

    def _on_mcp_updated(self, servers: list, dialog: Optional[MCPManagerDialog] = None) -> None:
        if self._closed.is_set():
            return
        try:
            self._update_section("mcp", servers=servers)
        except OSError as exc:
            if dialog is not None:
                dialog.restore_servers(self._config["mcp"]["servers"])
            self._jobs.warning(self._dialog_parent, "保存失败", str(exc))
            return
        self.set_status(f"MCP 服务已更新（{len(servers)} 个）")

    def _on_setup_model_ready(self, rel_dir: str) -> bool:
        if self._closed.is_set():
            return False
        try:
            self._update_section("asr_stream", model_dir=rel_dir)
        except OSError as exc:
            self._jobs.warning(self._dialog_parent, "模型设置保存失败", str(exc))
            return False
        self.set_status("模型已就绪")
        return True

    def _qt_check_env(self) -> None:
        cfg = copy.deepcopy(self._config)
        self._jobs.submit(lambda: check_environment(cfg), self._show_environment,
                          lambda error: self._notify(f"环境检查失败：{error}"))

    def _show_environment(self, results) -> None:
        body = LEVEL_TEXT.get(overall_level(results), "") + "\n\n" + format_results(results)
        self._jobs.information(self._dialog_parent, "环境检测", body)

    def _qt_probe_audio(self) -> None:
        if self._probe_worker is not None:
            raise ValueError("上一次音频探测还未结束。")
        worker = AudioProbeWorker(self)
        self._jobs.connect_result(worker.done, self._on_audio_probe_done)
        worker.finished.connect(worker.deleteLater)
        self._probe_worker = worker
        worker.start()

    def _on_audio_probe_done(self, info: Dict[str, Any]) -> None:
        self._probe_worker = None
        lines = [
            f"系统声音回环：{'就绪' if info.get('loopback_ready') else '未就绪'}（{info.get('loopback_note', '')}）",
            f"最活跃麦克风：{info.get('active_mic') or '未检测到输入信号'}",
            "",
            "输入设备 RMS：",
        ]
        for dev in info.get("devices") or []:
            lines.append(f"  • {dev.get('name')}  (RMS={dev.get('rms', 0)})")
        self._jobs.information(self._dialog_parent, "智能音频源探测", "\n".join(lines))

    def _qt_test_connection(self, kind: str, cfg: Dict[str, Any]) -> None:
        if self._test_worker is not None:
            raise ValueError("上一次连接测试还未结束。")
        if kind == "vision":
            v = cfg["vision_api"]
            client = OpenAICompatibleClient(v["base_url"], v["api_key"], v["model"])
            client.vision_test = True
        else:
            client = create_text_client(cfg["text_api"])
            if client is None:
                raise ValueError("请先填写 API Key 或切换免 Key 模式。")
        worker = ConnectionTestWorker(client, self)
        self._jobs.connect_result(worker.succeeded, lambda m: self._jobs.information(self._dialog_parent, "测试连接", m))
        self._jobs.connect_result(worker.failed, lambda m: self._jobs.warning(self._dialog_parent, "测试连接", m))
        worker.finished.connect(lambda: setattr(self, "_test_worker", None))
        worker.finished.connect(worker.deleteLater)
        self._test_worker = worker
        worker.start()

    def _qt_optimize_company(self, company: str, text: str, knowledge: str) -> None:
        if company != self._config["knowledge"].get("company"):
            raise ValueError("当前公司已变化，请确认后重试。")
        if company in self._optimizing:
            raise ValueError("这份公司资料正在整理中。")
        client = create_text_client(self._config["text_api"])
        if client is None or not text.strip():
            raise ValueError("请先配置文本模型并填写公司资料。")
        system = (self._config.get("prompts") or {}).get("company_optimize", "")
        material = text.strip() + ("\n\n【我的个人资料】\n" + knowledge[:2000] if knowledge.strip() else "")
        worker = TextLLMWorker(client, system, material, max_tokens=900, log_kind="optimize", parent=self)
        def _done(res: str) -> None:
            # AI 结果仅回填原草稿，用户确认保存前不改写磁盘上的资料。
            args = json.dumps([company, text, res])
            self._eval_js(f"applyOptimization(...{args})")
        self._jobs.connect_result(worker.done, _done)
        self._jobs.connect_result(worker.failed, lambda e: self._jobs.warning(self._dialog_parent, "AI 整理失败", e))
        self._optimizing.add(company)
        worker.finished.connect(lambda: self._optimizing.discard(company))
        worker.finished.connect(worker.deleteLater)
        self._llm_worker = worker
        worker.start()

    def _qt_generate_review(self, sid: int) -> bool:
        if sid in self._reviews.pending:
            raise ValueError("该会话的复盘正在生成。")
        detail = self._history.get_session_detail(sid)
        client = create_text_client(self._config["text_api"])
        if not detail or client is None:
            raise ValueError("会话不存在或文本模型尚未配置。")
        plan = choose_review(self._dialog_parent, detail, self._config)
        if plan is None:
            return False
        worker = TextLLMWorker(client, REVIEW_PROMPT, plan.material, max_tokens=1200, log_kind="summary", parent=self)
        def save_review(text: str) -> None:
            if not self._history.get_session_detail(sid):
                self._notify("会话已删除，无法保存复盘")
                return
            self._history.save_review(sid, text, "")
            self.refresh_history()
            self._notify("复盘已保存")
        self._llm_worker = worker
        self._reviews.start(sid, plan, worker, self._jobs, save_review,
                            lambda e: self._jobs.warning(self._dialog_parent, "生成复盘失败", e), self._notify)
        return True

    def _qt_ask_history(self, query: str, depth: str) -> None:
        client = create_text_client(self._config["text_api"])
        if client is None:
            raise ValueError("请先配置文本模型。")
        self._qa_generation += 1
        generation = self._qa_generation
        co = str(self._config["knowledge"].get("company") or "")
        enabled = self._config["knowledge"].get("enabled", True)
        folders = [item["path"] for item in self._folders_payload()] if enabled else []

        def result(text: str) -> None:
            if generation == self._qa_generation:
                self._eval_js(f"showHistoryAnswer({json.dumps(text)})")

        def generate(ctx: list) -> None:
            if generation != self._qa_generation:
                return
            if (co != self._config["knowledge"].get("company")
                    or enabled != self._config["knowledge"].get("enabled", True)
                    or (enabled and folders != [item["path"] for item in self._folders_payload()])):
                result("公司或文件夹已变更，请重新提问。")
                return
            if not ctx:
                result("未检索到相关历史记录或本地文档。")
                return
            system = "请严格基于提供的历史记录和文档回答，并用方括号标注来源（如 [会话名 @ 时间] 或 [文件名]）。"
            worker = TextLLMWorker(client, system, f"问题：{query}\n\n资料：\n\n" + "\n\n".join(ctx),
                                   max_tokens=1000, log_kind="qa", parent=self)
            self._jobs.connect_result(worker.done, result)
            self._jobs.connect_result(worker.failed, lambda err: result(f"问答失败：{err}"))
            worker.finished.connect(worker.deleteLater)
            self._llm_worker = worker
            worker.start()

        self._jobs.submit(lambda: history_context(self._history, query, folders, co, depth),
                          generate, lambda err: result(f"检索失败：{err}"))

    def _make_handler(self):
        panel = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args) -> None:
                return

            def _ok(self, query: Dict[str, List[str]]) -> bool:
                return not panel._closed.is_set() and query.get("t", [""])[0] == panel._token

            def _send(self, code: int, body: bytes, ctype: str) -> None:
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("Referrer-Policy", "no-referrer")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Content-Security-Policy", "default-src 'self'; style-src 'self' 'unsafe-inline'; "
                                 "script-src 'self' 'unsafe-inline'; frame-ancestors 'none'; base-uri 'none'")
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self) -> None:
                parsed = urlparse(self.path)
                q = parse_qs(parsed.query)
                if not self._ok(q):
                    self._send(403, b"forbidden", "text/plain; charset=utf-8")
                    return
                if parsed.path in ("/", "/index.html"):
                    self._send(200, panel._html, "text/html; charset=utf-8")
                elif parsed.path == "/api/state":
                    rev = q.get("rev", [""])[0]
                    version = int(rev) if rev.isdecimal() and len(rev) <= 16 else -1
                    data = json.dumps(panel._state_payload(version), ensure_ascii=False).encode("utf-8")
                    self._send(200, data, "application/json; charset=utf-8")
                elif parsed.path == "/api/history":
                    data = json.dumps(panel._history_payload(), ensure_ascii=False).encode("utf-8")
                    self._send(200, data, "application/json; charset=utf-8")
                elif parsed.path == "/api/session":
                    raw_id = q.get("id", [""])[0]
                    sid = int(raw_id) if raw_id.isdecimal() and len(raw_id) <= 18 else 0
                    detail = panel._history.get_session_detail(sid) if sid else None
                    out = {"detail": ({"title": detail["title"], "started_at": detail["started_at"]}
                                      if detail else None),
                           "formatted": _format_session_detail(detail) if detail else ""}
                    self._send(200, json.dumps(out, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")
                else:
                    self._send(404, b"not found", "text/plain; charset=utf-8")

            def do_POST(self) -> None:
                parsed = urlparse(self.path)
                q = parse_qs(parsed.query)
                if not self._ok(q):
                    self._send(403, b"forbidden", "text/plain; charset=utf-8")
                    return
                try:
                    length = int(self.headers.get("Content-Length") or 0)
                    if not 0 < length <= 8 * 1024 * 1024:
                        self.close_connection = True
                        self._send(413, b"invalid content length", "text/plain; charset=utf-8")
                        return
                    payload = json.loads(self.rfile.read(length))
                    if not isinstance(payload, dict):
                        raise ValueError
                except (ValueError, UnicodeError):
                    self._send(400, b"invalid request", "text/plain; charset=utf-8")
                    return
                if parsed.path == "/api/action":
                    res = panel._dispatch_action(payload)
                    self._send(200, json.dumps(res, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")
                else:
                    self._send(404, b"not found", "text/plain; charset=utf-8")

        return Handler
