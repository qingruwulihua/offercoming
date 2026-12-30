from __future__ import annotations

import importlib.util
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

from PySide6.QtCore import QObject, Qt, QTimer
from PySide6.QtGui import QColor, QIcon, QPainter, QPixmap
from PySide6.QtWidgets import QApplication, QMenu, QSystemTrayIcon

from .asr_local import LocalWhisperASR, find_local_model
from .audio import AudioCapture
from .capture import logical_to_physical
from .config import APP_DIR, APP_NAME, load_company, load_config, load_knowledge, save_config
from .control import ControlPanel
from .web_shell import WebControlPanel
from .dialogs import TalkingPointsWindow
from .history import HistoryStore
from .hotkeys import HotkeyManager
from .llm import OpenAICompatibleClient, create_text_client
from .notes import NoteBook
from .overlay import OverlayWindow
from .platform_mac import (
    detect_meetings,
    display_hotkey,
    set_dock_hidden,
)
from .rag import FOLDER_INDEXER
from .region import RegionSelector
from .remote import RemoteServer, RemoteState
from .remote_dialog import RemoteDialog
from .streaming_asr import StreamingASRWorker, stream_model_paths
from .talking_points import TalkingPointsTracker, load_talking_points_raw
from .window_sharing import WindowSharing
from .workers import (
    ASRWorker,
    AnswerWorker,
    ScreenshotWorker,
    VisionWorker,
)


WAIT_MARKERS = {"等待问题", "等待问题中", "暂无问题"}
MAX_DEFER_SECONDS = 6.0

QUESTION_HINTS = (
    "?",
    "？",
    "你好",
    "您好",
    "欢迎参加",
    "准备好了",
    "我们开始",
    "开始面试",
    "带领你",
    "什么",
    "怎么",
    "怎样",
    "为什么",
    "为何",
    "如何",
    "是否",
    "能不能",
    "可不可以",
    "有没有",
    "请你",
    "请介绍",
    "介绍一下",
    "介绍",
    "说一下",
    "讲一下",
    "讲一讲",
    "聊一下",
    "聊一聊",
    "说说",
    "谈谈",
    "讲讲",
    "举个例子",
    "举个",
    "举例",
    "区别",
    "你负责",
    "你做过",
    "你用过",
    "你遇到",
    "你怎么",
    "你如何",
    "你觉",
    "你认为",
    "你会",
    "你平时",
    "哪",
    "多少",
    "多久",
    "吗",
    "呢",
    "what",
    "how",
    "why",
    "can you",
    "could you",
    "tell me",
    "introduce",
    "describe",
    "explain",
)


def looks_like_question(text: str) -> bool:
    tail = (text or "").strip()[-160:]
    if not tail:
        return False
    lowered = tail.lower()
    return any(hint in lowered for hint in QUESTION_HINTS)


@dataclass
class _Request:
    serial: int
    session: int
    kind: str
    focus: str
    boundary: int
    automatic: bool = False
    parts: List[str] = field(default_factory=list)
    images: List[bytes] = field(default_factory=list)
    lookup_failed: bool = False
    indexing: bool = False
    mcp_note: str = ""


class CopilotApp(QObject):
    def __init__(self, app: QApplication, config: Dict[str, Any]) -> None:
        super().__init__()
        self.app = app
        self.config = config
        FOLDER_INDEXER.set_folders((config.get("knowledge") or {}).get("folders") or {})

        self.history = HistoryStore()
        self._session_id: Optional[int] = None

        company = str((config.get("knowledge") or {}).get("company") or "")
        self.talking_points = TalkingPointsTracker(load_talking_points_raw(company))
        self.sharing_hidden = False
        self._dock_hidden_for_sharing = False
        self.tp_window = TalkingPointsWindow(self.talking_points)

        self.overlay = OverlayWindow(config)
        try:
            self.panel = WebControlPanel(config, history=self.history)
        except Exception:
            self.panel = ControlPanel(config, history=self.history)

        self.hotkeys: Optional[HotkeyManager] = None
        # 主通道（Them / 系统声音，或练习模式下的麦克风）
        self.audio: Optional[AudioCapture] = None
        self.asr_worker: Optional[ASRWorker] = None
        self.stream_worker: Optional[StreamingASRWorker] = None
        # 双通道副通道（You / 自己麦克风，仅记录上下文和驱动提词卡，绝不触发误答）
        self.you_audio: Optional[AudioCapture] = None
        self.you_asr_worker: Optional[ASRWorker] = None
        self.you_stream_worker: Optional[StreamingASRWorker] = None

        self.answer_worker: Optional[AnswerWorker] = None
        self.vision_worker: Optional[VisionWorker] = None
        self.shot_worker: Optional[ScreenshotWorker] = None
        self._stale_workers = []
        self._reap_timer = QTimer(self)
        self._reap_timer.setInterval(120)
        self._reap_timer.timeout.connect(self._reap_workers)
        self._quit_ready = False
        self._remote_auto_changed = False

        self.transcript = ""
        # 只按对方已确认的语句计数，显示文本的裁剪、时间戳和本人发言不影响边界。
        self._unanswered = deque(maxlen=100)
        self._utterance_seq = 0
        self._last_question = ""
        self._job: Optional[_Request] = None
        self._request_serial = 0
        self._pending_answer = False
        self._answer_defer_start: Optional[float] = None
        self._listening = False
        self._listen_epoch = 0
        self._shutting_down = False
        self._panel_was_visible = False
        self._capture_epoch = 0
        self._capture_pending = False
        self._phone_active = False
        self._pending_shots: List[bytes] = []
        self._desktop_shots: Optional[List[bytes]] = None
        self._region_for_add = False
        self.region_selector: Optional[RegionSelector] = None
        self.notes = NoteBook()

        self.remote_state = RemoteState()
        self.remote_state.set_auto(bool(self.config["answer"]["auto"]))
        self._sync_remote_hotkeys()
        self.remote = RemoteServer(self.remote_state, parent=self)
        self.remote_dialog: Optional[RemoteDialog] = None
        self.remote.screenshot_requested.connect(self.screenshot_answer)
        self.remote.answer_requested.connect(lambda: self.request_answer(force=True))
        self.remote.listen_requested.connect(self._on_remote_listen)
        self.remote.auto_requested.connect(self._on_remote_auto)
        self.remote.shot_add_requested.connect(self.add_remote_shot)
        self.remote.shot_submit_requested.connect(self.submit_remote_shots)
        self.remote.clear_requested.connect(self.clear_remote)
        self.remote.phone_connected.connect(self._on_phone_connected)

        self._answer_timer = QTimer(self)
        self._answer_timer.setSingleShot(True)
        self._answer_timer.timeout.connect(self.request_answer)

        # 会议软件自动检测定时器（每 12 秒检查一次，未监听时提示一键开始）
        self._meeting_timer = QTimer(self)
        self._meeting_timer.setInterval(12000)
        self._meeting_timer.timeout.connect(self._poll_meetings)

        self._connect_panel()
        self._build_tray()
        self.window_sharing = WindowSharing(app, self.panel, self)
        self.window_sharing.set_enabled(bool(config["ui"].get("stealth_mode", False)))

    def start(self) -> None:
        self._install_hotkeys(self.config["hotkeys"])
        self.panel.show()
        self._meeting_timer.start()
        QTimer.singleShot(2500, self._poll_meetings)

    def _sync_remote_hotkeys(self) -> None:
        hk = (self.config.get("hotkeys") or {}).get("screenshot", "")
        self.remote_state.set_hotkeys({"screenshot": display_hotkey(hk) if hk else ""})

    def _set_pending_shots_count(self, count: int) -> None:
        self.remote_state.set_shots(count)
        self.panel.set_pending_shots(count)

    def hide_for_sharing(self) -> None:
        """本次运行内收起本机窗口，不依赖录屏应用是否尊重窗口共享属性。"""
        if self.sharing_hidden or self._shutting_down:
            return
        if not QSystemTrayIcon.isSystemTrayAvailable() or not self.tray.isVisible():
            self.set_status("没有可用于恢复的菜单栏或托盘图标，窗口未收起")
            return
        if QApplication.activeModalWidget() is not None:
            self.set_status("请先处理当前对话框，再收起窗口")
            return

        # 先拦截自动重显，再结束待处理的截图，防止取消时短暂露出控制台。
        self.sharing_hidden = self.panel.sharing_hidden = True
        self._panel_action.setText("恢复控制台（请先停止共享）")
        for action in self._sharing_actions:
            action.setEnabled(False)
        self._panel_was_visible = False
        self._cancel_capture()
        self.overlay.set_sharing_hidden(True)
        self.tp_window.hide()
        if self.remote_dialog is not None:
            self.remote_dialog.hide()
        self.panel.hide()
        if (self.config.get("ui") or {}).get("hide_dock_in_stealth"):
            self._dock_hidden_for_sharing = set_dock_hidden(True)
        self._resume_pending()

    def restore_panel(self) -> None:
        if self._shutting_down:
            return
        if self.sharing_hidden:
            self.sharing_hidden = self.panel.sharing_hidden = False
            self._panel_action.setText("显示控制台")
            for action in self._sharing_actions:
                action.setEnabled(True)
            self.overlay.set_sharing_hidden(False)
            if self._dock_hidden_for_sharing:
                set_dock_hidden(False)
                self._dock_hidden_for_sharing = False
        self.panel.show_and_focus()

    def toggle_overlay(self) -> None:
        if not self.sharing_hidden:
            self.overlay.toggle()

    def _ensure_session(self) -> int:
        if self._session_id is None:
            company = str((self.config.get("knowledge") or {}).get("company") or "")
            self._session_id = self.history.create_session(company=company)
            self.panel.refresh_history()
        return self._session_id

    def _poll_meetings(self) -> None:
        if self._listening:
            self.panel.set_detected_meeting("")
            return
        if not bool((self.config.get("audio") or {}).get("auto_detect_meetings", True)):
            self.panel.set_detected_meeting("")
            return

        def probe() -> None:
            found = detect_meetings()
            name = str(found[0].get("name") or "") if found else ""
            QTimer.singleShot(0, self, lambda: self._meeting_result(name))

        threading.Thread(target=probe, daemon=True).start()

    def _meeting_result(self, name: str) -> None:
        if (
            not self._shutting_down
            and not self._listening
            and self.config["audio"].get("auto_detect_meetings", True)
        ):
            self.panel.set_detected_meeting(name)

    def _connect_panel(self) -> None:
        self.panel.clear_context_requested.connect(self.clear_context)
        self.tp_window.progress_changed.connect(self.panel.refresh_talking_points_progress)
        self.panel.refresh_talking_points_progress(*self.talking_points.progress())
        self.panel.start_listen.connect(self.start_listening)
        self.panel.stop_listen.connect(self.stop_listening)
        self.panel.screenshot.connect(self.screenshot_answer)
        self.panel.add_shot.connect(self.add_remote_shot)
        self.panel.submit_shots.connect(self.submit_remote_shots)
        self.panel.clear_shots.connect(self.clear_pending_shots)
        self.panel.answer_now.connect(lambda: self.request_answer(force=True))
        self.panel.overlay_toggle.connect(self.toggle_overlay)
        self.panel.hide_for_sharing_requested.connect(self.hide_for_sharing)
        self.panel.remote_toggle.connect(self.toggle_remote)
        self.panel.save_notes.connect(self.save_notes)
        self.panel.bookmark_requested.connect(self.add_bookmark)
        self.panel.talking_points_toggle.connect(self.toggle_talking_points)
        self.panel.talking_points_updated.connect(self._on_talking_points_updated)
        self.panel.auto_toggled.connect(self._on_panel_auto)
        self.panel.config_saved.connect(self.apply_config)

    def _install_hotkeys(self, hotkeys: Dict[str, str]) -> None:
        if self.hotkeys is not None:
            self.hotkeys.stop()
        self.hotkeys = HotkeyManager(hotkeys, self)
        self.hotkeys.toggle_overlay.connect(self.toggle_overlay)
        self.hotkeys.screenshot.connect(self.screenshot_answer)
        self.hotkeys.add_shot.connect(self.add_remote_shot)
        self.hotkeys.submit_shots.connect(self.submit_remote_shots)
        self.hotkeys.toggle_listen.connect(self.toggle_listening)
        self.hotkeys.answer_now.connect(lambda: self.request_answer(force=True))
        self.hotkeys.quit.connect(self.shutdown)
        self.hotkeys.failed.connect(self.panel.set_status)
        self.hotkeys.start()

    def _build_tray(self) -> None:
        self.tray = QSystemTrayIcon(self._make_icon(), self)
        self.tray.setToolTip(APP_NAME)
        menu = QMenu()
        self._tray_menu = menu

        self._panel_action = menu.addAction("显示控制台")
        self._panel_action.triggered.connect(self.restore_panel)

        toggle_overlay = menu.addAction("显示 / 隐藏悬浮窗")
        toggle_overlay.triggered.connect(self.toggle_overlay)

        toggle_tp = menu.addAction("显示 / 隐藏提词卡")
        toggle_tp.triggered.connect(self.toggle_talking_points)

        toggle_listen = menu.addAction("开始 / 停止监听")
        toggle_listen.triggered.connect(self.toggle_listening)

        screenshot = menu.addAction("截图答题")
        screenshot.triggered.connect(self.screenshot_answer)

        add_shot = menu.addAction("追加截图")
        add_shot.triggered.connect(self.add_remote_shot)

        submit_shots = menu.addAction("提交暂存截图")
        submit_shots.triggered.connect(self.submit_remote_shots)

        remote_action = menu.addAction("手机远程（扫码）")
        remote_action.triggered.connect(self.toggle_remote)
        self._sharing_actions = (toggle_overlay, toggle_tp, remote_action)

        menu.addSeparator()
        quit_action = menu.addAction("退出")
        quit_action.triggered.connect(self.shutdown)

        self.tray.setContextMenu(menu)
        self.tray.activated.connect(self._on_tray_activated)
        self.tray.show()

    @staticmethod
    def _make_icon() -> QIcon:
        pixmap = QPixmap(64, 64)
        pixmap.fill(Qt.transparent)
        painter = QPainter(pixmap)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(Qt.NoPen)
        painter.setBrush(QColor("#0a7766"))
        painter.drawRoundedRect(2, 2, 60, 60, 15, 15)
        painter.setBrush(QColor("#ffffff"))
        for x, y, height in ((12, 27, 12), (21, 18, 28), (30, 11, 42), (39, 21, 22), (48, 29, 9)):
            painter.drawRoundedRect(x, y, 5, height, 2.5, 2.5)
        painter.setBrush(QColor("#ffc285"))
        painter.drawEllipse(47, 14, 7, 7)
        painter.end()
        return QIcon(pixmap)

    def _on_tray_activated(self, reason) -> None:
        if not self.sharing_hidden and reason == QSystemTrayIcon.ActivationReason.DoubleClick:
            self.panel.show_and_focus()

    def toggle_talking_points(self) -> None:
        if self.sharing_hidden:
            return
        if self.tp_window.isVisible():
            self.tp_window.hide()
        else:
            self.tp_window.show_card()

    def _on_talking_points_updated(self, raw_text: str) -> None:
        self.talking_points.load(raw_text)
        self.tp_window.refresh()

    def add_bookmark(self) -> None:
        sid = self._ensure_session()
        excerpt = self.transcript[-240:].strip()
        self.history.add_bookmark(sid, "重点书签", excerpt)
        self._end_standalone_session()
        self.panel.refresh_history()
        self.set_status("已添加当前时刻书签")

    def _text_client(self):
        return create_text_client(self.config["text_api"])

    def _vision_client(self) -> Optional[OpenAICompatibleClient]:
        api = self.config["vision_api"]
        if not api.get("api_key"):
            return None
        return OpenAICompatibleClient(
            api.get("base_url", ""),
            api["api_key"],
            api.get("model", ""),
            thinking_effort=str(api.get("thinking_effort") or "off"),
        )

    def _asr_client(self):
        local = self.config.get("asr_local") or {}
        if local.get("enabled", True):
            if (
                not find_local_model(local.get("model", "small"), local.get("download_root", ""))
                or importlib.util.find_spec("faster_whisper") is None
            ):
                return None
            return LocalWhisperASR(
                model=local.get("model", "small"),
                device=local.get("device", "cpu"),
                compute_type=local.get("compute_type", "int8"),
                download_root=local.get("download_root", ""),
                hf_endpoint=local.get("hf_endpoint", ""),
            )
        api = self.config["asr_api"]
        if not api.get("api_key"):
            return None
        return OpenAICompatibleClient(
            api.get("base_url", ""),
            api["api_key"],
            api.get("model", ""),
            timeout=(15.0, 120.0),
        )

    def _practice_mode(self) -> bool:
        return str((self.config.get("audio") or {}).get("source", "loopback")) == "microphone"

    def _dual_channel_enabled(self) -> bool:
        if self._practice_mode():
            return False
        return bool((self.config.get("audio") or {}).get("dual_channel", True))

    def _min_new_chars(self) -> int:
        base = int(self.config["answer"].get("min_new_chars", 8))
        return min(base, 4) if self._practice_mode() else base

    def _active_folders(self) -> List[str]:
        knowledge_cfg = self.config.get("knowledge") or {}
        folders_map = knowledge_cfg.get("folders") or {}
        company = str(knowledge_cfg.get("company") or "").strip()
        folders: List[str] = []
        if isinstance(folders_map, dict):
            folders.extend(folders_map.get("") or [])
            if company:
                folders.extend(folders_map.get(company) or [])
        return [str(f) for f in folders if f]

    def _rag_loader(self, job: _Request):
        # 主线程仅截取资料范围。实际扫描和检索在本次回答的工作线程中执行。
        settings = self.config.get("knowledge") or {}
        folders = self._active_folders()
        if not settings.get("enabled", True) or not folders:
            return None
        company = str(settings.get("company") or "").strip()
        depth = str(settings.get("depth") or "balanced")

        def lookup() -> str:
            try:
                hits = FOLDER_INDEXER.retrieve(
                    job.focus, folders, scope=company, depth=depth, realtime=True
                )
                job.indexing = FOLDER_INDEXER.is_syncing(company)
            except OSError:
                job.lookup_failed = True
                return ""
            return "\n\n".join(f"[{h['source']}]\n{h['text']}" for h in hits)

        return lookup

    def _system_prompt(self) -> str:
        prompt = self.config["prompts"]["interview"]
        knowledge_cfg = self.config.get("knowledge") or {}
        if not knowledge_cfg.get("enabled", True):
            return prompt

        parts: List[str] = []
        text = load_knowledge().strip()
        if text:
            limit = int(knowledge_cfg.get("max_chars", 12000))
            parts.append("【我的真实资料（回答时必须优先使用，不得编造）】\n" + text[:limit])

        company = str(knowledge_cfg.get("company") or "").strip()
        if company:
            company_text = load_company(company).strip()
            if company_text:
                limit_c = int(knowledge_cfg.get("company_max_chars", 2500))
                parts.append(
                    f"【本次面试的公司与岗位资料：{company}"
                    "（面试官问到公司、业务或岗位相关问题时使用；"
                    "资料不足就用保守说法，不要编造公司规模、产品和岗位要求）】\n" + company_text[:limit_c]
                )

        if not parts:
            return prompt
        return prompt + "\n\n" + "\n\n".join(parts)

    def set_status(self, text: str) -> None:
        self.panel.set_status(text)
        self.remote_state.set_status(text)

    # ---- 悬浮窗输出（手机接管时不弹） ----

    def _overlay_begin(self, text: str) -> None:
        if not self._phone_active:
            self.overlay.begin(text)

    def _overlay_error(self, text: str) -> None:
        if not self._phone_active:
            self.overlay.error(text)

    def _overlay_set_status(self, text: str) -> None:
        if not self._phone_active:
            self.overlay.set_status(text)

    def toggle_remote(self) -> None:
        if self.sharing_hidden:
            return
        if self.remote.running:
            self.panel.showNormal()
            self.panel.show()
            self._show_remote_dialog()
        else:
            self.start_remote()

    def start_remote(self) -> None:
        if self.sharing_hidden:
            return
        if self._shutting_down or self.remote.running:
            return
        if self._job:
            self.set_status("请等待当前回答完成后再连接手机")
            return
        self._cancel_capture()
        try:
            self.remote.start()
            self._show_remote_dialog()
            # 新授权的手机只能提交本次连接后暂存的截图。
            self._desktop_shots, self._pending_shots = self._pending_shots, []
            self._set_pending_shots_count(0)
        except Exception as exc:
            self.remote.stop()
            self.set_status(f"手机远程启动失败：{exc}")
            return
        self.set_status("等待手机扫码…")

    def _show_remote_dialog(self) -> None:
        if self.sharing_hidden:
            return
        if self.remote_dialog is not None:
            self.remote_dialog.showNormal()
            self.remote_dialog.raise_()
            self.remote_dialog.activateWindow()
            return
        hk = (self.config.get("hotkeys") or {}).get("screenshot", "")
        self.remote_dialog = RemoteDialog(
            self.remote.url,
            getattr(self.panel, "dialog_parent", self.panel),
            screenshot_hotkey=display_hotkey(hk) if hk else "",
        )
        self.remote_dialog.stopped.connect(self.stop_remote)
        self.remote_dialog.show()
        self.remote_dialog.raise_()

    def stop_remote(self) -> None:
        if self._desktop_shots is not None:
            self._cancel_job()
        self._cancel_capture()
        self.remote.stop()
        self._phone_active = False
        if self._desktop_shots is not None:
            self._pending_shots, self._desktop_shots = self._desktop_shots, None
        self._set_pending_shots_count(len(self._pending_shots))
        if self.remote_dialog is not None:
            dialog, self.remote_dialog = self.remote_dialog, None
            dialog.close_silently()
            dialog.deleteLater()
        if not self.sharing_hidden:
            self.panel.showNormal()
            self.panel.show()
        self.set_status("手机远程已断开")

    def _on_phone_connected(self) -> None:
        if not self.remote.running or self._shutting_down:
            return
        if self.remote_dialog is not None:
            dialog, self.remote_dialog = self.remote_dialog, None
            dialog.close_silently()
            dialog.deleteLater()
        self._phone_active = True
        self.remote_state.set_auto(bool(self.config["answer"].get("auto", True)))
        self.overlay.hide()
        if not self.sharing_hidden:
            self.panel.showMinimized()
        self.set_status("手机已连接，电脑端已收起" if self.sharing_hidden else "手机已连接，电脑端已最小化")

    def _on_remote_auto(self, on: bool) -> None:
        self._remote_auto_changed = True
        self.panel.set_auto(bool(on))
        self._on_panel_auto(on)

    def _on_panel_auto(self, on: bool) -> None:
        self.config["answer"]["auto"] = bool(on)
        self.remote_state.set_auto(bool(on))
        if not on:
            self._cancel_auto()
        self.set_status("自动回答已开启" if on else "自动回答已关闭")

    def _cancel_auto(self) -> None:
        self._answer_timer.stop()
        self._answer_defer_start = None
        self._pending_answer = False
        self.remote_state.clear_hint()
        if self._job and self._job.automatic:
            self._cancel_job()

    def clear_pending_shots(self) -> None:
        self._cancel_capture()
        self._pending_shots.clear()
        self._set_pending_shots_count(0)
        self.set_status("已清空暂存截图")

    def clear_remote(self) -> None:
        if self._job and self._job.kind == "exam" and self._desktop_shots is not None:
            self._cancel_job()
        self._cancel_capture()
        self._pending_shots.clear()
        self.remote_state.clear()
        self.panel.set_pending_shots(0)
        self.set_status("已清空手机端记录与暂存")

    def save_notes(self) -> None:
        try:
            path = self.notes.save()
        except OSError as exc:
            self.set_status(f"保存笔记失败：{exc}")
            return
        if path is None:
            self.set_status("还没有题目，先答题再保存")
            return
        self.set_status(f"题目已保存：{path}")

    def _on_remote_listen(self, on: bool) -> None:
        if on:
            self.start_listening()
        else:
            self.stop_listening()

    def toggle_listening(self) -> None:
        if self._listening:
            self.stop_listening()
        else:
            self.start_listening()

    def _stream_available(self, stream_cfg: Dict[str, Any]) -> bool:
        if not bool(stream_cfg.get("enabled", True)):
            return False
        try:
            if importlib.util.find_spec("sherpa_onnx") is None:
                return False
            if importlib.util.find_spec("webrtcvad") is None:
                return False
        except Exception:
            return False
        model_dir = Path(str(stream_cfg.get("model_dir") or "")).expanduser()
        return bool(stream_cfg.get("model_dir")) and len(stream_model_paths(APP_DIR / model_dir)) == 4

    def start_listening(self, force_cloud: bool = False) -> None:
        # 兼容旧接口，force_cloud 仅跳过流式识别，仍需显式关闭本地 Whisper 才能联网。
        if self._listening or self._shutting_down:
            return
        self._listen_epoch += 1
        self.panel.set_detected_meeting("")
        audio_cfg = self.config["audio"]
        stream_cfg = self.config.get("asr_stream") or {}
        if not force_cloud and self._stream_available(stream_cfg):
            self._ensure_session()
            self._listening = True
            self._start_stream_listening(audio_cfg, stream_cfg)
            return
        client = self._asr_client()
        if client is None:
            if self.config["asr_local"].get("enabled", True):
                self.set_status("本地转写未就绪，请初始化流式模型或准备完整 Whisper 模型。未上传音频。")
            else:
                self.set_status("流式模型不可用，请初始化本地模型或配置云端语音转写")
            self.panel.set_listening(False)
            return
        self._ensure_session()
        self._listening = True
        self.asr_worker = ASRWorker(
            client, language=self.config["asr_api"].get("language", "zh"), parent=self
        )
        self.asr_worker.transcribed.connect(self.on_transcript)
        self.asr_worker.empty.connect(self._asr_empty)
        self.asr_worker.failed.connect(self.on_asr_failed)
        self.asr_worker.backlog.connect(self._asr_backlog)
        self.asr_worker.start()

        vad_cfg = audio_cfg.get("vad") or {}
        self.audio = AudioCapture(
            source=audio_cfg.get("source", "loopback"),
            chunk_seconds=float(audio_cfg.get("chunk_seconds", 4.0)),
            samplerate=int(audio_cfg.get("samplerate", 16000)),
            silence_rms=float(audio_cfg.get("silence_rms", 0.003)),
            vad_enabled=bool(vad_cfg.get("enabled", True)),
            silence_ms=int(vad_cfg.get("silence_ms", 350)),
            min_speech_seconds=float(vad_cfg.get("min_speech_seconds", 0.2)),
            max_chunk_seconds=float(vad_cfg.get("max_chunk_seconds", 8.0)),
            parent=self,
        )
        self.audio.chunk_ready.connect(self.on_audio_chunk)
        self.audio.status.connect(self._audio_status)
        self.audio.set_muted(self._primary_muted())
        self.audio.failed.connect(self.on_audio_failed)
        self.audio.start()

        if self._dual_channel_enabled():
            self._start_you_cloud_channel(audio_cfg, client)

        self.remote_state.set_listening(True)
        self.panel.set_listening(True)
        mode_hint = "（双通道 You/Them）" if self.you_audio is not None else ""
        backend = "本地 Whisper" if isinstance(client, LocalWhisperASR) else "云端转写"
        self.set_status(f"正在监听…{backend}{mode_hint}")
        self._overlay_set_status("聆听中")

    def _start_you_cloud_channel(self, audio_cfg: Dict[str, Any], client) -> None:
        try:
            self.you_asr_worker = ASRWorker(
                client, language=self.config["asr_api"].get("language", "zh"), parent=self
            )
            self.you_asr_worker.transcribed.connect(self.on_you_utterance)
            self.you_asr_worker.failed.connect(self._you_asr_failed)
            self.you_asr_worker.backlog.connect(self._asr_backlog)
            self.you_asr_worker.start()

            vad_cfg = audio_cfg.get("vad") or {}
            self.you_audio = AudioCapture(
                source="microphone",
                chunk_seconds=float(audio_cfg.get("chunk_seconds", 4.0)),
                samplerate=int(audio_cfg.get("samplerate", 16000)),
                silence_rms=float(audio_cfg.get("silence_rms", 0.003)),
                vad_enabled=bool(vad_cfg.get("enabled", True)),
                silence_ms=int(vad_cfg.get("silence_ms", 350)),
                min_speech_seconds=float(vad_cfg.get("min_speech_seconds", 0.2)),
                max_chunk_seconds=float(vad_cfg.get("max_chunk_seconds", 8.0)),
                parent=self,
            )
            self.you_audio.chunk_ready.connect(self._on_you_audio_chunk)
            self.you_audio.set_muted(bool(audio_cfg.get("mute_you", False)))
            self.you_audio.failed.connect(self._you_failed)
            self.you_audio.start()
        except Exception as exc:
            self._disable_secondary(str(exc))

    def _on_you_audio_chunk(self, wav_bytes: bytes) -> None:
        if bool((self.config.get("audio") or {}).get("mute_you", False)):
            return
        if self._current_source(self.you_audio) and self.you_asr_worker is not None:
            self.you_asr_worker.submit(wav_bytes)

    def _start_stream_listening(self, audio_cfg: Dict[str, Any], stream_cfg: Dict[str, Any]) -> None:
        model_dir = str(APP_DIR / Path(stream_cfg["model_dir"]).expanduser())
        practice = str(audio_cfg.get("source", "loopback")) == "microphone"
        dual = self._dual_channel_enabled()
        silence_ms = int(stream_cfg.get("endpoint_silence_ms", 180))
        grace_ms = int(stream_cfg.get("endpoint_grace_ms", 200))
        if practice:
            silence_ms = max(250, silence_ms)
            grace_ms = max(250, grace_ms)
        worker = StreamingASRWorker(
            model_dir=model_dir,
            num_threads=int(stream_cfg.get("num_threads", 2)),
            endpoint_silence_ms=silence_ms,
            endpoint_grace_ms=grace_ms,
            min_speech_ms=int(stream_cfg.get("min_speech_ms", 200)),
            parent=self,
        )
        worker.partial.connect(self.on_stream_partial)
        worker.backlog.connect(self._asr_backlog)
        worker.utterance.connect(self.on_stream_utterance)
        worker.ready.connect(self._stream_ready)
        worker.failed.connect(self.on_stream_failed)
        worker.start()
        self.stream_worker = worker

        vad_cfg = audio_cfg.get("vad") or {}
        self.audio = AudioCapture(
            source=audio_cfg.get("source", "loopback"),
            chunk_seconds=float(audio_cfg.get("chunk_seconds", 4.0)),
            samplerate=int(audio_cfg.get("samplerate", 16000)),
            silence_rms=float(audio_cfg.get("silence_rms", 0.003)),
            vad_enabled=True,
            silence_ms=int(vad_cfg.get("silence_ms", 350)),
            min_speech_seconds=float(vad_cfg.get("min_speech_seconds", 0.2)),
            max_chunk_seconds=float(vad_cfg.get("max_chunk_seconds", 8.0)),
            stream_only=True,
            parent=self,
        )
        self.audio.stream_frame.connect(self._feed_them_frame, Qt.DirectConnection)
        self.audio.status.connect(self._audio_status)
        self.audio.set_muted(self._primary_muted())
        self.audio.failed.connect(self.on_audio_failed)
        self.audio.start()

        # 双通道：同时启动我方麦克风独立流式识别
        if dual:
            try:
                you_worker = StreamingASRWorker(
                    model_dir=model_dir,
                    num_threads=max(1, int(stream_cfg.get("num_threads", 2))),
                    endpoint_silence_ms=max(260, silence_ms),
                    endpoint_grace_ms=max(260, grace_ms),
                    min_speech_ms=int(stream_cfg.get("min_speech_ms", 200)),
                    parent=self,
                )
                you_worker.utterance.connect(self.on_you_utterance)
                you_worker.backlog.connect(self._asr_backlog)
                you_worker.failed.connect(self._you_failed)
                you_worker.start()
                self.you_stream_worker = you_worker

                you_audio = AudioCapture(
                    source="microphone",
                    chunk_seconds=float(audio_cfg.get("chunk_seconds", 4.0)),
                    samplerate=int(audio_cfg.get("samplerate", 16000)),
                    silence_rms=float(audio_cfg.get("silence_rms", 0.003)),
                    vad_enabled=True,
                    stream_only=True,
                    parent=self,
                )
                you_audio.stream_frame.connect(self._feed_you_frame, Qt.DirectConnection)
                you_audio.failed.connect(self._you_failed)
                you_audio.set_muted(bool(audio_cfg.get("mute_you", False)))
                self.you_audio = you_audio
                you_audio.start()
            except Exception as exc:
                self._disable_secondary(str(exc))

        self.remote_state.set_listening(True)
        self.panel.set_listening(True)
        self.set_status(
            "练习模式：加载本地流式模型…"
            if practice
            else ("正在启动双通道监听…" if dual else "正在监听…（加载本地流式模型）")
        )
        self._overlay_set_status("聆听中")

    def _primary_muted(self) -> bool:
        key = "mute_you" if self._practice_mode() else "mute_them"
        return bool(self.config["audio"].get(key, False))

    def _current_source(self, *sources) -> bool:
        sender = self.sender()
        return self._listening and (sender is None or any(sender is src for src in sources))

    def _stream_ready(self) -> None:
        if self._current_source(self.stream_worker):
            mode = "练习模式" if self._practice_mode() else "本地流式"
            if self.you_stream_worker is not None:
                mode += "双通道"
            self.set_status(f"{mode}已就绪，正在监听…")

    def _asr_empty(self) -> None:
        if self._current_source(self.asr_worker) and not self._job and not self._answer_timer.isActive():
            self.remote_state.clear_hint()
            self.set_status("聆听中…")

    def _asr_backlog(self, message: str) -> None:
        if self._current_source(
            self.asr_worker, self.you_asr_worker, self.stream_worker, self.you_stream_worker
        ):
            self.set_status(message)

    def _audio_status(self, message: str) -> None:
        if self._current_source(self.audio):
            self.set_status(message)

    def _you_asr_failed(self, message: str) -> None:
        if self._current_source(self.you_asr_worker):
            self.set_status(f"我方麦克风转写失败：{message}")

    def _you_failed(self, message: str) -> None:
        if not self._current_source(self.you_stream_worker, self.you_audio, self.you_asr_worker):
            return
        self._disable_secondary(message)

    def _disable_secondary(self, message: str) -> None:
        for attr in ("you_audio", "you_asr_worker", "you_stream_worker"):
            self._stop_worker(attr)
        self.set_status(f"我方麦克风不可用，继续单通道监听：{message}")

    def _feed_them_frame(self, pcm: bytes, is_speech: bool) -> None:
        worker = self.stream_worker
        if self._listening and worker is not None and not self._primary_muted():
            worker.feed(pcm, is_speech)

    def _feed_you_frame(self, pcm: bytes, is_speech: bool) -> None:
        worker = self.you_stream_worker
        if self._listening and worker is not None and not self.config["audio"].get("mute_you"):
            worker.feed(pcm, is_speech)

    def on_you_utterance(self, text: str) -> None:
        text = (text or "").strip()
        if (
            not text
            or not self._current_source(self.you_stream_worker, self.you_asr_worker)
            or self.config["audio"].get("mute_you")
        ):
            return
        self._append_transcript(text, speaker="you")
        if self.talking_points.feed_speech(text) is not None:
            self.tp_window.refresh()

    def _retire(self, worker) -> None:
        if worker.wait(0):
            worker.deleteLater()
        else:
            self._stale_workers.append(worker)
            if not self._shutting_down:
                self._reap_timer.start()

    def _reap_workers(self) -> None:
        live = []
        for worker in self._stale_workers:
            if worker.wait(0):
                worker.deleteLater()
            else:
                live.append(worker)
        self._stale_workers = live
        if not live:
            self._reap_timer.stop()

    def _stop_worker(self, attr: str) -> None:
        worker = getattr(self, attr, None)
        if worker is not None:
            setattr(self, attr, None)
            worker.stop()
            self._retire(worker)

    def _end_standalone_session(self) -> None:
        if self._session_id is not None and not self._listening and not self._job:
            self.history.end_session(self._session_id)
            self._session_id = None
            self.panel.refresh_history()

    def _cancel_job(self) -> None:
        job, self._job = self._job, None
        self._pending_answer = False
        if job:
            # stop() 同时撤销队列和迟到结果。旧网络请求可能仍在读取，下一题使用新线程。
            self._stop_worker("answer_worker" if job.kind == "interview" else "vision_worker")
            self.remote_state.drop_answer()
            if not self._phone_active:
                self.overlay.discard_current()
            self._end_standalone_session()

    def _reset_context(self) -> None:
        self._cancel_auto()
        self._cancel_job()
        self._cancel_capture()
        self._pending_shots.clear()
        # None 表示未配对。清空会话时仍须保持两端截图的隔离，直到 stop_remote。
        if self._desktop_shots is not None:
            self._desktop_shots.clear()
        self._set_pending_shots_count(0)
        self.transcript = self._last_question = ""
        self._unanswered.clear()
        self.panel.clear_transcript()
        self.remote_state.clear()
        self.overlay.clear()
        self._end_standalone_session()

    def clear_context(self) -> None:
        # 重建采集源，同时丢弃已排队但尚未送达主线程的旧转写。
        listening = self._listening
        self.stop_listening()
        if listening:
            self.start_listening()
        else:
            self.set_status("已清空当前上下文，历史记录已保留")

    def stop_listening(self) -> None:
        self._listen_epoch += 1
        self._listening = False
        self.remote_state.set_listening(False)
        for attr in (
            "audio",
            "you_audio",
            "asr_worker",
            "you_asr_worker",
            "stream_worker",
            "you_stream_worker",
        ):
            self._stop_worker(attr)
        self._reset_context()
        self.panel.set_listening(False)
        self.set_status("已停止监听")

    def on_stream_partial(self, text: str) -> None:
        if self._current_source(self.stream_worker) and not self._primary_muted() and not self._job:
            self.set_status(f"识别中…{text[-48:]}")
            if self.config["answer"].get("auto", True):
                self.remote_state.set_hint()

    def on_stream_utterance(self, text: str) -> None:
        if not self._current_source(self.stream_worker) or self._primary_muted() or not text.strip():
            return
        self._append_transcript(text.strip())
        self.request_answer()

    def on_stream_failed(self, message: str) -> None:
        if not self._current_source(self.stream_worker):
            return
        self.stop_listening()
        self.set_status(f"流式识别不可用：{message}")
        epoch = self._listen_epoch
        QTimer.singleShot(0, self, lambda: self._restart_if_current(epoch, fallback=True))

    def _restart_if_current(self, epoch: int, fallback: bool = False) -> None:
        if not self._shutting_down and self._listen_epoch == epoch:
            self.start_listening(force_cloud=fallback)

    def _append_transcript(self, text: str, speaker: str = "them") -> None:
        if speaker == "them":
            self._utterance_seq += 1
            self._unanswered.append((self._utterance_seq, text))
        tag = "[我]" if speaker == "you" else "[对方]"
        line = f"[{datetime.now().strftime('%H:%M:%S')}]{tag} {text}"
        self.transcript += ("\n" if self.transcript else "") + line
        if len(self.transcript) > 20000:
            self.transcript = self.transcript[-12000:]
        self.panel.append_transcript(line)
        self.remote_state.add_transcript(line)
        if self._session_id is not None:
            self.history.add_transcript(self._session_id, speaker, text)
        if not self._job:
            self.set_status("正在监听…")
            self._overlay_set_status("聆听中")

    def on_audio_chunk(self, wav_bytes: bytes) -> None:
        if not self._current_source(self.audio) or self._primary_muted():
            return
        if self.asr_worker is not None:
            self.asr_worker.submit(wav_bytes)
            self.set_status("识别中…")
            if not self._job and self.config["answer"].get("auto", True):
                self.remote_state.set_hint()

    def on_audio_failed(self, message: str) -> None:
        if self._current_source(self.audio):
            self.stop_listening()
            self.set_status(message)

    def on_asr_failed(self, message: str) -> None:
        if self._current_source(self.asr_worker):
            self.remote_state.clear_hint()
            self.set_status(f"转写失败：{message}")

    def _focus(self) -> str:
        cutoff = self._job.boundary if self._job and self._job.kind == "interview" else 0
        return "\n".join(line for seq, line in self._unanswered if seq > cutoff)[-4000:]

    def _has_fresh_question(self) -> bool:
        focus = self._focus()
        if not focus or len("".join(focus.split())) < self._min_new_chars():
            return False
        if self.config["answer"].get("question_only", True) and not self._practice_mode():
            return looks_like_question(focus)
        return True

    def on_transcript(self, text: str) -> None:
        if not self._current_source(self.asr_worker) or self._primary_muted() or not text.strip():
            return
        self._append_transcript(text.strip())
        if not self.config["answer"].get("auto", True):
            self.remote_state.clear_hint()
            return
        if not self._answer_timer.isActive() and not self._has_fresh_question():
            self.remote_state.clear_hint()
            return
        now = time.monotonic()
        if self._answer_defer_start is None:
            self._answer_defer_start = now
        remaining = MAX_DEFER_SECONDS - (now - self._answer_defer_start)
        delay = max(0, float(self.config["answer"].get("debounce_seconds", 1.5)))
        self._answer_timer.start(max(0, int(min(delay, remaining) * 1000)))

    def _new_job(self, kind: str, focus: str, automatic: bool = False) -> _Request:
        self._request_serial += 1
        self._job = _Request(
            self._request_serial, self._ensure_session(), kind, focus, self._utterance_seq, automatic
        )
        return self._job

    def request_answer(self, force: bool = False) -> None:
        self._answer_timer.stop()
        self._answer_defer_start = None
        if self._shutting_down:
            return
        if not force and (
            not self._listening
            or not self.config["answer"].get("auto", True)
            or not self._has_fresh_question()
        ):
            self.remote_state.clear_hint()
            return
        if self._job or self._capture_pending:
            if not force:
                self._pending_answer = True
            else:
                self.set_status("正在处理上一项，请完成后再提交")
            return
        focus = self._focus() or self._last_question
        if not focus:
            self.set_status("还没有对方的转写内容，请先开始监听")
            return
        worker = self._ensure_answer_worker()
        if worker is None:
            self.remote_state.clear_hint()
            return
        job = self._new_job("interview", focus, automatic=not force)
        self._pending_answer = False
        self.set_status("正在生成回答…")
        self._overlay_begin("正在生成回答…")
        self.remote_state.begin_answer(job.kind, job.focus)
        worker.submit(
            self.transcript,
            job.focus,
            request_id=job.serial,
            rag_loader=self._rag_loader(job),
            mcp_servers=(self.config.get("mcp") or {}).get("servers", []),
        )

    def _ensure_answer_worker(self) -> Optional[AnswerWorker]:
        client = self._text_client()
        if client is None:
            self._overlay_begin("未配置文本模型")
            self._overlay_error("请在「模型配置」标签页填写文本模型 API Key 或切换免 Key 模式。")
            if not self._phone_active:
                self.panel.tabs.setCurrentIndex(1)
            self.set_status("未配置文本模型")
            return None

        if self.answer_worker is None:
            self.answer_worker = AnswerWorker(
                client,
                self._system_prompt(),
                temperature=float(self.config["text_api"].get("temperature", 0.4)),
                max_context_chars=int(self.config["answer"].get("max_context_chars", 4000)),
                parent=self,
            )
            self.answer_worker.mcp_status.connect(self._on_mcp_status)
            self.answer_worker.delta.connect(self.on_answer_delta)
            self.answer_worker.completed.connect(self.on_answer_completed)
            self.answer_worker.failed.connect(self.on_answer_failed)
            self.answer_worker.start()
        else:
            self.answer_worker.client = client
            self.answer_worker.system_prompt = self._system_prompt()
            self.answer_worker.temperature = float(self.config["text_api"].get("temperature", 0.4))
            self.answer_worker.max_context_chars = int(self.config["answer"].get("max_context_chars", 4000))
        return self.answer_worker

    def _active_job(self, rid: int, kind: str) -> Optional[_Request]:
        job = self._job
        if job and job.serial == rid and job.kind == kind and job.session == self._session_id:
            return job
        return None

    def _publish_delta(self, text: str) -> None:
        if not self._phone_active:
            self.overlay.append(text)
        self.remote_state.append_answer(text)

    def on_answer_delta(self, rid: int, text: str) -> None:
        if self._active_job(rid, "interview"):
            self._publish_delta(text)

    def on_vision_delta(self, rid: int, text: str) -> None:
        job = self._active_job(rid, "exam")
        if job:
            job.parts.append(text)
            self._publish_delta(text)

    def _resume_pending(self) -> None:
        if self._pending_answer and not self._job and not self._capture_pending:
            self._pending_answer = False
            if self._listening and self.config["answer"].get("auto", True) and self._has_fresh_question():
                self._answer_timer.start(0)

    def _on_mcp_status(self, rid: int, note: str) -> None:
        job = self._active_job(rid, "interview")
        if job:
            job.mcp_note = note
            self.set_status(f"正在生成回答… {note}")

    def _complete(self, job: _Request, text: str) -> None:
        self._job = None
        if job.kind == "interview":
            self._last_question = job.focus
            while self._unanswered and self._unanswered[0][0] <= job.boundary:
                self._unanswered.popleft()
        compact = text.strip(" 。.！!？?（）()\n\t")
        if not compact or (job.kind == "interview" and compact in WAIT_MARKERS):
            self.remote_state.drop_answer()
            if not self._phone_active:
                self.overlay.discard_current()
            self.set_status("未获得有效回答，可手动重试")
        else:
            if job.kind == "interview":
                self.notes.add_interview(job.focus)
            else:
                self.notes.add_exam(job.images)
            self.remote_state.end_answer()
            if not self._phone_active:
                self.overlay.finish()
            self.history.add_interaction(job.session, job.kind, job.focus, text)
            self.panel.refresh_history()
            notes = ["回答完成"]
            if job.lookup_failed:
                notes.append("本地文件夹检索失败")
            elif job.indexing:
                notes.append("文件夹索引更新中，本次仅使用已有片段")
            if job.mcp_note:
                notes.append(job.mcp_note)
            self.set_status("，".join(notes))
        self._end_standalone_session()
        self._resume_pending()

    def on_answer_completed(self, rid: int, text: str) -> None:
        job = self._active_job(rid, "interview")
        if job:
            self._complete(job, text)

    def _fail_job(self, job: _Request, message: str) -> None:
        self._job = None
        if job.kind == "exam" and job.images:
            self._pending_shots[0:0] = job.images
            self._set_pending_shots_count(len(self._pending_shots))
        self.remote_state.end_answer(message)
        self._overlay_error(message)
        self.set_status(f"回答失败：{message}")
        # 对失败的题目不自行重试，保留手动重新提交的能力。
        if job.kind == "interview":
            self._last_question = job.focus
            while self._unanswered and self._unanswered[0][0] <= job.boundary:
                self._unanswered.popleft()
        self._end_standalone_session()
        self._resume_pending()

    def on_answer_failed(self, rid: int, message: str) -> None:
        job = self._active_job(rid, "interview")
        if job:
            self._fail_job(job, message)

    def _capture_mode(self) -> str:
        mode = str((self.config.get("capture") or {}).get("mode", "window"))
        return mode if mode in ("window", "region", "full") else "window"

    def screenshot_answer(self) -> None:
        self._begin_capture(for_add=False)

    def add_remote_shot(self) -> None:
        self._begin_capture(for_add=True)

    def _begin_capture(self, for_add: bool) -> None:
        if self._shutting_down or self._capture_pending or self._job:
            self.set_status("正在处理上一项，请稍后再截图")
            return
        mode = self._capture_mode()
        if self.sharing_hidden and mode == "region":
            self.set_status("窗口收起时无法框选，请先从菜单栏或托盘恢复控制台")
            return
        if self._phone_active and mode == "region":
            self.set_status("手机端无法框选，请在电脑端选择截图区域")
            return
        if not for_add and self._vision_client() is None:
            self.set_status("请先在模型配置中设置视觉模型")
            return
        self._capture_epoch += 1
        self._capture_pending = True
        self._region_for_add = for_add
        self.overlay.hide()
        self._panel_was_visible = not self._phone_active and self.panel.isVisible()
        if self._panel_was_visible:
            self.panel.hide()
        epoch = self._capture_epoch
        self.set_status("请拖框选择题目区域" if mode == "region" else "正在截图…")
        delay = 160 if mode == "region" else (80 if self._phone_active else 120)
        QTimer.singleShot(delay, self, lambda: self._capture_ready(epoch, mode))

    def _capture_ready(self, epoch: int, mode: str) -> None:
        if epoch != self._capture_epoch or not self._capture_pending or self._shutting_down:
            return
        if mode == "region":
            selector = RegionSelector()
            selector.selected.connect(self._on_region_selected)
            selector.cancelled.connect(self._on_region_cancelled)
            self.region_selector = selector
            selector.show()
        else:
            self._start_capture_worker(mode)

    def _start_capture_worker(self, mode: str, rect=None) -> None:
        worker = self.shot_worker = ScreenshotWorker(mode, rect, self)
        worker.ready.connect(self._on_screenshot_ready)
        worker.failed.connect(self._on_screenshot_failed)
        worker.start()

    def _close_region_selector(self) -> None:
        selector, self.region_selector = self.region_selector, None
        if selector is not None:
            selector.hide()
            selector.deleteLater()

    def _on_region_selected(self, rect) -> None:
        if not self._capture_pending or self.sender() is not self.region_selector:
            return
        self._close_region_selector()
        try:
            self._start_capture_worker("region", logical_to_physical(rect))
        except (TypeError, ValueError, RuntimeError) as exc:
            self._cancel_capture()
            self.set_status(f"选区无效：{exc}")

    def _on_region_cancelled(self) -> None:
        if self.sender() is self.region_selector:
            self._cancel_capture()
            self.set_status("已取消截图")
            self._resume_pending()

    def _cancel_capture(self) -> None:
        self._capture_epoch += 1
        self._capture_pending = False
        self._close_region_selector()
        worker, self.shot_worker = self.shot_worker, None
        if worker is not None:
            self._retire(worker)
        if self._panel_was_visible and not self.sharing_hidden and not self._phone_active and not self._shutting_down:
            self.panel.show()
        self._panel_was_visible = False

    def _on_screenshot_ready(self, png_bytes: bytes) -> None:
        if not self._capture_pending or self.sender() is not self.shot_worker:
            return
        self._cancel_capture()
        if self._region_for_add or not self._ask_vision([png_bytes]):
            self._pending_shots.append(png_bytes)
            count = len(self._pending_shots)
            self._set_pending_shots_count(count)
            self.set_status(f"已暂存 {count} 张截图，可继续追加或提交")
        self._resume_pending()

    def _on_screenshot_failed(self, message: str) -> None:
        if self._capture_pending and self.sender() is self.shot_worker:
            self._cancel_capture()
            self.set_status(f"截图失败：{message}")
            self._resume_pending()

    def submit_remote_shots(self) -> None:
        if not self._pending_shots:
            self.set_status("还没有待提交的截图")
            return
        if self._ask_vision(self._pending_shots.copy()):
            self._pending_shots.clear()
            self._set_pending_shots_count(0)

    def _ask_vision(self, images: List[bytes]) -> bool:
        if self._shutting_down or self._job or self._capture_pending:
            self.set_status("正在处理上一项，截图已保留")
            return False
        client = self._vision_client()
        if client is None:
            self.set_status("未配置视觉模型，截图已保留")
            return False
        if self.vision_worker is None:
            self.vision_worker = VisionWorker(
                client,
                self.config["prompts"]["exam"],
                temperature=float(self.config["vision_api"].get("temperature", 0.2)),
                parent=self,
            )
            self.vision_worker.delta.connect(self.on_vision_delta)
            self.vision_worker.completed.connect(self.on_vision_completed)
            self.vision_worker.failed.connect(self.on_vision_failed)
            self.vision_worker.start()
        else:
            self.vision_worker.client = client
            self.vision_worker.system_prompt = self.config["prompts"]["exam"]
            self.vision_worker.temperature = float(self.config["vision_api"].get("temperature", 0.2))

        job = self._new_job("exam", "笔试截图题")
        job.images = images
        self._overlay_begin("正在识题…")
        self.remote_state.begin_answer(job.kind, images=images)
        self.set_status(f"正在合并识别 {len(images)} 张截图…" if len(images) > 1 else "正在识题…")
        self.vision_worker.submit(images, request_id=job.serial)
        return True

    def on_vision_completed(self, rid: int) -> None:
        job = self._active_job(rid, "exam")
        if job:
            self._complete(job, "".join(job.parts).strip())

    def on_vision_failed(self, rid: int, message: str) -> None:
        job = self._active_job(rid, "exam")
        if job:
            self._fail_job(job, message)

    def _set_mute(self, capture, muted: bool, *workers) -> None:
        if capture and muted:
            capture.set_muted(True)
        for worker in workers:
            if worker is not None:
                worker.reset_stream()
        if capture and not muted:
            capture.set_muted(False)

    def apply_config(self, config: Dict[str, Any]) -> None:
        old = self.config
        self.config = config
        if not old["ui"].get("onboarding_seen") and config == {
            **old, "ui": {**old["ui"], "onboarding_seen": True}
        }:
            return
        sharing = bool(config["ui"].get("stealth_mode", False))
        if sharing != self.window_sharing.enabled:
            self.window_sharing.set_enabled(sharing)
            # A sharing-only click must preserve live zoom, answer and audio state.
            if config == {**old, "ui": {**old["ui"], "stealth_mode": sharing}}:
                return
        self.overlay.apply_config(config)
        auto_on = bool(config["answer"].get("auto", True))
        self.remote_state.set_auto(auto_on)
        self.panel.set_auto(auto_on)

        if old.get("hotkeys") != config.get("hotkeys"):
            self._install_hotkeys(config["hotkeys"])
            self._sync_remote_hotkeys()

        if not auto_on:
            self._cancel_auto()
        if self._job is not None:
            keys = (
                ("vision_api", "prompts")
                if self._job.kind == "exam"
                else ("text_api", "knowledge", "prompts", "mcp")
            )
            if any(old.get(k) != config.get(k) for k in keys):
                if self._job.kind == "exam":
                    self._pending_shots[0:0] = self._job.images
                    self._set_pending_shots_count(len(self._pending_shots))
                self._cancel_job()
        if old.get("capture") != config.get("capture") or old.get("vision_api") != config.get("vision_api"):
            self._cancel_capture()
        previous = old.get("knowledge") or {}
        current = config.get("knowledge") or {}
        if previous.get("enabled", True) and not current.get("enabled", True):
            FOLDER_INDEXER.cancel_sync()
        if previous.get("folders") != current.get("folders"):
            FOLDER_INDEXER.set_folders(current.get("folders") or {})
        cleanup_error = False
        for scope, paths in (previous.get("folders") or {}).items():
            remaining = (current.get("folders") or {}).get(scope, [])
            for path in set(paths) - set(remaining):
                try:
                    FOLDER_INDEXER.remove_folder(path, scope=scope or None)
                except OSError:
                    cleanup_error = True

        old_audio = dict(old.get("audio") or {})
        new_audio = dict(config.get("audio") or {})
        # 静音开关和会议检测开关不需重启音频流
        for k in ("mute_you", "mute_them", "auto_detect_meetings"):
            old_audio.pop(k, None)
            new_audio.pop(k, None)
        audio_changed = (
            old_audio != new_audio
            or old.get("asr_api") != config.get("asr_api")
            or old.get("asr_local") != config.get("asr_local")
            or old.get("asr_stream") != config.get("asr_stream")
        )
        primary_key = "mute_you" if self._practice_mode() else "mute_them"
        company_changed = previous.get("company", "") != current.get("company", "")
        restart = self._listening and (audio_changed or company_changed)
        if restart or company_changed:
            self.stop_listening()
        elif self._listening:
            if old["audio"].get(primary_key) != config["audio"].get(primary_key):
                self._set_mute(self.audio, self._primary_muted(), self.stream_worker, self.asr_worker)
            if old["audio"].get("mute_you") != config["audio"].get("mute_you"):
                self._set_mute(
                    self.you_audio,
                    bool(config["audio"].get("mute_you")),
                    self.you_stream_worker,
                    self.you_asr_worker,
                )
        if company_changed:
            self._on_talking_points_updated(load_talking_points_raw(current.get("company") or ""))
        if restart:
            if (
                audio_changed
                and not config["asr_local"].get("enabled", True)
                and config["asr_api"].get("api_key")
            ):
                self.set_status("已更新转写设置，请确认云端语音选项后手动开始监听")
                return
            epoch = self._listen_epoch
            QTimer.singleShot(200, self, lambda: self._restart_if_current(epoch))
        self.set_status("设置已生效，旧资料缓存清理失败" if cleanup_error else "设置已生效")

    def shutdown(self) -> None:
        if self._shutting_down:
            return
        self._shutting_down = True
        FOLDER_INDEXER.set_folders({})
        self._meeting_timer.stop()
        self._reap_timer.stop()
        if self.hotkeys is not None:
            self.hotkeys.stop()
        self.remote.stop()
        if self.remote_dialog is not None:
            self.remote_dialog.close_silently()
        self.stop_listening()
        for attr in ("answer_worker", "vision_worker"):
            self._stop_worker(attr)
        try:
            # 面板已逐次保存，退出时只合并窗口位置和来自手机的自动回答选项。
            latest = load_config()
            latest["ui"].update(self.overlay.geometry_config())
            latest["ui"].update(self.panel.geometry_config())
            if self._remote_auto_changed:
                latest["answer"]["auto"] = self.config["answer"]["auto"]
            save_config(latest)
        except OSError:
            self.set_status("退出时无法保存窗口设置，原配置已保留")
        self.tray.hide()
        self.overlay.hide()
        self.tp_window.hide()
        self.panel.hide()
        self.panel.shutdown()
        self.window_sharing.close()
        self._finish_shutdown()

    def _finish_shutdown(self) -> None:
        # 保持 Qt 事件循环直到所有工作线程结束，避免在推理或网络调用中强杀线程。
        self._reap_workers()
        if self._stale_workers or self.panel.busy_workers() or self.panel.has_pending_jobs():
            QTimer.singleShot(100, self, self._finish_shutdown)
            return
        self._quit_ready = True
        self.app.quit()
