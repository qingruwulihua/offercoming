from __future__ import annotations

import copy
from pathlib import Path
from typing import Any, Dict, List, Optional

from PySide6.QtCore import QSignalBlocker, QThread, QTimer, Qt, Signal
from PySide6.QtWidgets import (
    QButtonGroup,
    QComboBox,
    QDialog,
    QDoubleSpinBox,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from . import platform_mac
from .codex_models import CODEX_EFFORTS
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
    sanitize_company_name,
    save_company,
    save_config,
    save_knowledge,
)
from .dialogs import CallLogDialog, MCPManagerDialog, PanelJobs
from .document_import import cancel_imports, import_documents
from .history import HistoryStore
from .llm import OpenAICompatibleClient, create_text_client
from .rag import FOLDER_INDEXER
from .review import ReviewTasks, choose_review, review_input as review_input
from .setup import (
    LEVEL_TEXT,
    SetupDialog,
    check_environment,
    format_results,
    overall_level,
    speech_setup_state,
)
from .talking_points import load_talking_points_raw, save_talking_points_raw
from .ui.pages import (
    build_exam_page,
    build_history_page,
    build_interview_page,
    build_knowledge_page,
    build_settings_page,
)
from .ui.icons import icon_size, ui_icon, wave_mark
from .ui.theme import APP_STYLESHEET, LIGHT_PALETTE
from .ui.widgets import (
    AudioProbeWorker,
    ComboBox,
    GuideDialog,
    HotkeyCaptureDialog,
    NavAdapter,
    TextLLMWorker,
)
from .workers import ConnectionTestWorker


_EFFORT_NAMES = {
    "low": "低",
    "medium": "中",
    "high": "高",
    "xhigh": "极高",
    "max": "最大",
    "ultra": "超高",
    "persistent": "持续任务",
}
CODEX_EFFORT_LABELS = {key: f"{_EFFORT_NAMES.get(key, key)}（{key}）" for key in CODEX_EFFORTS}


def capture_status_text(state: str, detail: str, enabled: bool) -> tuple[str, str]:
    """两套面板共用状态文案。系统接受窗口设置后，仍须在接收端验证。"""
    retry = "共享画面可能包含本机窗口。可关闭后重新开启。" if enabled else "可开启后再关闭以重试。"
    labels = {
        "off": ("关", "防共享已关闭", "开启后，本机悬浮窗仍可见、可操作。"),
        "pending": ("应用中", "正在应用窗口设置", "请稍候。"),
        "applied": ("开 · 待验证", "已写入窗口设置", "请在共享接收端确认悬浮窗是否可见。"),
        "failed": ("设置失败", "窗口设置失败", retry),
        "unsupported": ("不支持", "当前系统不支持防共享", "共享画面可能包含本机窗口。"),
    }
    label, fallback, hint = labels.get(state, labels["failed"])
    message = detail.strip().rstrip("。") or fallback
    return label, f"{message}。{hint}"


def normalize_text_provider(api: Dict[str, Any]) -> None:
    """与 create_text_client 的回退规则一致，旧版云端字段不作为本地模式目标。"""
    provider = api.get("provider")
    if provider not in ("ollama", "claude_cli", "codex_cli"):
        return
    api["api_key"] = ""
    if api.get("model") == DEFAULT_CONFIG["text_api"]["model"]:
        api["model"] = ""
    if provider == "ollama":
        if not is_loopback_url(api.get("base_url")):
            api["base_url"] = "http://localhost:11434/v1"
        api["model"] = api.get("model") or "llama3.2"
    else:
        effort = str(api.get("thinking_effort") or "off").strip().lower()
        api.update(
            base_url="",
            thinking_effort=(effort if provider == "codex_cli" and effort in CODEX_EFFORTS else "off"),
        )


REVIEW_PROMPT = (
    "你是面试与会议复盘助手。仅基于提供的真实记录，归纳核心考察点与高频问题、亮点与薄弱点。"
    "最后一节标题固定为单独一行“## 后续复习待办”，下方逐行使用“- ”列出已明确提及的跟进事项。"
    "不得捏造记录中未提到的跟进事项、责任人或期限。如未提及待办，该标题下仅写“无”。"
)


def format_session_detail(detail: Dict[str, Any]) -> str:
    lines: List[str] = []
    if detail.get("summary"):
        lines += ["=== 会后复盘总结 ===", detail["summary"], ""]
    if detail.get("bookmarks"):
        lines.append("=== 重点书签 ===")
        for b in detail["bookmarks"]:
            lines.append(f"[{b['ts']}] ★ {b['label']}: {b['excerpt']}")
        lines.append("")
    if detail.get("interactions"):
        lines.append("=== AI 问答 ===")
        for qa in detail["interactions"]:
            tag = "笔试" if qa["kind"] == "exam" else "面试"
            lines.append(f"[{qa['ts']}][{tag}] 问：{qa['question']}")
            lines.append(f"答：{qa['answer']}\n")
    if detail.get("transcripts"):
        lines.append("=== 双通道转写 ===")
        for t in detail["transcripts"]:
            who = "[我]" if t["speaker"] == "you" else "[对方]"
            lines.append(f"[{t['ts']}]{who} {t['text']}")
    return "\n".join(lines) or "（暂无记录）"


def index_message(stats: Dict[str, int]) -> str:
    if stats.get("cancelled"):
        return "文件夹挂载已变更，原索引任务已取消"
    message = f"索引完成，共 {stats['files']} 个文件、{stats['chunks']} 个片段，失败 {stats['failed']} 个"
    if stats.get("pdf_pages"):
        message += f"。PDF 共 {stats['pdf_pages']} 页，OCR {stats.get('ocr_pages', 0)} 页"
        if stats.get("failed_pages"):
            message += f"，空白或未识别 {stats['failed_pages']} 页"
        if stats.get("skipped_pages"):
            message += f"，跳过 {stats['skipped_pages']} 页"
        if stats.get("ocr_unavailable"):
            message += "，本机缺少 OCR 引擎或语言包"
    return message


def history_context(history: HistoryStore, query: str, folders: List[str], company: str, depth: str) -> List[str]:
    hits = history.search_snippets(query, top_k=8)
    docs = FOLDER_INDEXER.retrieve(query, folders, scope=company, depth=depth)
    return ([f"[来源：{h['source']}]\n{h['text']}" for h in hits]
            + [f"[文档：{h['source']}]\n{h['text']}" for h in docs])


class ControlPanel(QWidget):
    """offercoming 主控窗口（侧边栏 + 5 个独立场景页，页面构建已拆分至 app/ui/）。"""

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

    def __init__(
        self, config: Dict[str, Any], history: Optional[HistoryStore] = None
    ) -> None:
        super().__init__()
        self._config = copy.deepcopy(config)
        normalize_text_provider(self._config["text_api"])
        self._history = history or HistoryStore()
        self._syncing_auto = False
        self._company_shown: Optional[str] = None
        self._company_drafts: Dict[str, tuple[Optional[str], Optional[str]]] = {}
        self.sharing_hidden = False
        self._jobs = PanelJobs(self)
        self._reviews = ReviewTasks()
        self._listening = False
        self._llm_worker: Any = None
        self._test_worker: Optional[ConnectionTestWorker] = None
        self._probe_worker: Optional[AudioProbeWorker] = None
        self._history_sessions: List[Dict[str, Any]] = []
        self._nav_titles = ["面试", "笔试", "资料与提词", "历史与复盘", "设置"]
        self.tabs = NavAdapter(self)

        self.setWindowTitle(APP_NAME)
        self.setMinimumSize(780, 560)

        outer = QHBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        outer.addWidget(self._build_sidebar())

        right_wrap = QWidget()
        right_wrap.setObjectName("canvas")
        right_layout = QVBoxLayout(right_wrap)
        right_layout.setContentsMargins(0, 0, 0, 0)
        right_layout.setSpacing(0)

        self.pages = QStackedWidget()
        self.pages.addWidget(build_interview_page(self))
        self.pages.addWidget(build_exam_page(self))
        self.pages.addWidget(build_knowledge_page(self))
        self._saved_knowledge = self.knowledge_edit.toPlainText()
        self.pages.addWidget(build_history_page(self))
        self.pages.addWidget(build_settings_page(self))
        right_layout.addWidget(self.pages, 1)
        right_layout.addWidget(self._build_bottom_bar())
        outer.addWidget(right_wrap, 1)

        self.setStyleSheet(APP_STYLESHEET)
        self.status_label = self.status_badge
        self.set_listening(False)
        self._refresh_button_hotkeys()
        self.refresh_history()

        ui = self._config.get("ui", {})
        self._sync_meeting_controls(self.practice_ctrl.isChecked())
        self._guide_dialog: Optional[GuideDialog] = None
        self._guide_pending = not ui.get("onboarding_seen", False)
        self._guide_timer = QTimer(self)
        self._guide_timer.setSingleShot(True)
        self._guide_timer.timeout.connect(self._show_guide)
        self.set_capture_status("pending" if ui.get("stealth_mode") else "off", "")
        self.resize(int(ui.get("panel_width", 960)), int(ui.get("panel_height", 680)))

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        if self._guide_pending:
            self._guide_pending = False
            self._guide_timer.start(0)

    def hideEvent(self, event) -> None:  # noqa: N802
        self._guide_timer.stop()
        if self._guide_dialog is not None:
            self._guide_dialog.hide()
        super().hideEvent(event)

    def _show_guide(self) -> None:
        self._guide_timer.stop()
        if not self.isVisible() or self.sharing_hidden or self.isMinimized():
            return
        if self._guide_dialog is None:
            self._guide_dialog = GuideDialog(self)
            self._guide_dialog.finished.connect(self._finish_guide)
        self._guide_dialog.set_speech_setup(speech_setup_state(self._config))
        self._guide_dialog.show()
        self._guide_dialog.raise_()
        self._guide_dialog.activateWindow()

    def _finish_guide(self, result: int) -> None:
        if not self._config["ui"].get("onboarding_seen"):
            self._update_section("ui", onboarding_seen=True)
        if result != QDialog.DialogCode.Accepted:
            return
        destination = self._guide_dialog.destination
        if destination in ("setup", "model"):
            self.switch_page(4)
            self._switch_settings_sub(0)
            self._set_stack.currentWidget().verticalScrollBar().setValue(0)
            (self.setup_btn if destination == "setup" else self.text_provider).setFocus()
        elif destination == "practice":
            self.switch_page(0)
            self.practice_ctrl.setFocus()
        elif destination == "history":
            self.switch_page(3)
            self.history_list.setFocus()

    def busy_workers(self) -> List[QThread]:
        return [worker for worker in self.findChildren(QThread) if worker.isRunning()]

    def has_pending_jobs(self) -> bool:
        return self._jobs.has_pending()

    def shutdown(self) -> None:
        self._guide_timer.stop()
        self._guide_pending = False
        if self._guide_dialog is not None:
            self._guide_dialog.hide()
        cancel_imports(self)
        self._reviews.cancel()
        self._jobs.close()

    def _build_sidebar(self) -> QFrame:
        sidebar = QFrame()
        sidebar.setObjectName("sidebar")
        sidebar.setFixedWidth(196)
        sb = QVBoxLayout(sidebar)
        sb.setContentsMargins(14, 18, 14, 16)
        sb.setSpacing(6)

        brand_row = QHBoxLayout()
        brand_row.setSpacing(10)
        logo = QLabel()
        logo.setPixmap(wave_mark(36))
        logo.setObjectName("logoBadge")
        logo.setAlignment(Qt.AlignmentFlag.AlignCenter)
        logo.setFixedSize(36, 36)
        brand_col = QVBoxLayout()
        brand_col.setSpacing(0)
        brand_name = QLabel(APP_NAME)
        brand_name.setObjectName("brandName")
        self.status_badge = QLabel("● 待命")
        self.status_badge.setObjectName("statusMini")
        brand_col.addWidget(brand_name)
        brand_col.addWidget(self.status_badge)
        brand_row.addWidget(logo)
        brand_row.addLayout(brand_col, 1)
        sb.addLayout(brand_row)
        sb.addSpacing(10)

        self._nav_group = QButtonGroup(self)
        self._nav_group.setExclusive(True)
        self._nav_buttons: List[QPushButton] = []
        for text, icon_name, idx in (
            ("  面试", "mic", 0),
            ("  笔试", "camera", 1),
            ("  资料与提词", "book", 2),
            ("  历史与复盘", "history", 3),
            ("  设置", "settings", 4),
        ):
            btn = QPushButton(text)
            btn.setObjectName("navBtn")
            btn.setIcon(ui_icon(icon_name, LIGHT_PALETTE["text_secondary"], LIGHT_PALETTE["primary"], 17))
            btn.setIconSize(icon_size(17))
            btn.setCheckable(True)
            btn.setChecked(idx == 0)
            btn.clicked.connect(lambda _=False, i=idx: self.switch_page(i))
            self._nav_group.addButton(btn, idx)
            self._nav_buttons.append(btn)
            sb.addWidget(btn)

        sb.addStretch(1)
        self.guide_btn = QPushButton("新手指引")
        self.guide_btn.setObjectName("guideBtn")
        self.guide_btn.setIcon(ui_icon("guide", LIGHT_PALETTE["primary"]))
        self.guide_btn.clicked.connect(self._show_guide)
        sb.addWidget(self.guide_btn)
        quick_lbl = QLabel("快捷窗口")
        quick_lbl.setObjectName("sideSection")
        sb.addWidget(quick_lbl)

        q_row1 = QHBoxLayout()
        q_row1.setSpacing(6)
        overlay_btn = QPushButton(" 悬浮窗")
        overlay_btn.setObjectName("sideMiniBtn")
        overlay_btn.setIcon(ui_icon("layers", LIGHT_PALETTE["text_secondary"], LIGHT_PALETTE["text"], 14))
        overlay_btn.setIconSize(icon_size(14))
        overlay_btn.clicked.connect(self.overlay_toggle.emit)
        tp_btn = QPushButton(" 提词卡")
        tp_btn.setObjectName("sideMiniBtn")
        tp_btn.setIcon(ui_icon("list", LIGHT_PALETTE["text_secondary"], LIGHT_PALETTE["text"], 14))
        tp_btn.setIconSize(icon_size(14))
        tp_btn.clicked.connect(self.talking_points_toggle.emit)
        q_row1.addWidget(overlay_btn)
        q_row1.addWidget(tp_btn)
        sb.addLayout(q_row1)

        remote_btn = QPushButton(" 手机扫码远程")
        remote_btn.setObjectName("sideMiniBtn")
        remote_btn.setIcon(ui_icon("phone", LIGHT_PALETTE["text_secondary"], LIGHT_PALETTE["text"], 14))
        remote_btn.setIconSize(icon_size(14))
        remote_btn.clicked.connect(self.remote_toggle.emit)
        sb.addWidget(remote_btn)
        sb.addSpacing(4)

        self.stealth_top_btn = QPushButton()
        self.stealth_top_btn.setObjectName("stealthBtn")
        self.stealth_top_btn.setIcon(ui_icon("shield", LIGHT_PALETTE["text_secondary"], LIGHT_PALETTE["primary"], 14))
        self.stealth_top_btn.setIconSize(icon_size(14))
        self.stealth_top_btn.setCheckable(True)
        self.stealth_top_btn.toggled.connect(self._on_stealth_changed)
        sb.addWidget(self.stealth_top_btn)
        return sidebar

    def _build_bottom_bar(self) -> QFrame:
        bottom_bar = QFrame()
        bottom_bar.setObjectName("bottomBar")
        bb = QHBoxLayout(bottom_bar)
        bb.setContentsMargins(20, 8, 20, 8)
        self.hotkey_hint = QLabel(self._hotkey_text())
        self.hotkey_hint.setObjectName("muted")
        self.hotkey_hint.setWordWrap(True)
        save_btn = QPushButton("保存全部设置")
        save_btn.setObjectName("saveBtn")
        save_btn.clicked.connect(self._save)
        bb.addWidget(self.hotkey_hint, 1)
        bb.addWidget(save_btn)
        return bottom_bar

    def switch_page(self, idx: int) -> None:
        if 0 <= idx < self.pages.count():
            self.pages.setCurrentIndex(idx)
            if 0 <= idx < len(self._nav_buttons):
                self._nav_buttons[idx].setChecked(True)
            if idx == 3:
                self.refresh_history()

    def _switch_settings_sub(self, idx: int) -> None:
        if 0 <= idx < self._set_stack.count():
            self._set_stack.setCurrentIndex(idx)
            if 0 <= idx < len(self._set_buttons):
                self._set_buttons[idx].setChecked(True)

    # ---------------------------------------------------------------- 辅助控件

    @staticmethod
    def _fill_thinking(box: QComboBox, current: str, *, codex=False, model=None) -> None:
        info = model or {}
        efforts = (info.get("efforts") or CODEX_EFFORTS) if codex else ("low", "medium", "high")
        with QSignalBlocker(box):
            box.clear()
            box.addItem("沿用 Codex 默认设置" if codex else "关闭（最快）", "off")
            for effort in efforts:
                label = CODEX_EFFORT_LABELS.get(effort, effort)
                if codex and info.get("default_effort") == effort:
                    label += " · 模型推荐"
                box.addItem(label, effort)
            box.setCurrentIndex(max(0, box.findData(current or "off")))

    def _thinking_combo(self, current: str) -> QComboBox:
        box = ComboBox()
        self._fill_thinking(box, current)
        return box

    def _secret_edit(self, value: str) -> QLineEdit:
        edit = QLineEdit(value)
        edit.setEchoMode(QLineEdit.EchoMode.Password)
        edit.setPlaceholderText("填写 API Key（免 Key 模式可留空）")
        return edit

    def _temp_spin(self, value: float) -> QDoubleSpinBox:
        spin = QDoubleSpinBox()
        spin.setRange(0.0, 2.0)
        spin.setDecimals(2)
        spin.setSingleStep(0.05)
        spin.setValue(float(value))
        return spin

    def _hotkey_text(self) -> str:
        hotkeys = self._config["hotkeys"]
        fmt = platform_mac.display_hotkey
        return (
            f"快捷键：监听 {fmt(hotkeys.get('toggle_listen', ''))} · "
            f"回答 {fmt(hotkeys.get('answer_now', ''))} · "
            f"截图 {fmt(hotkeys.get('screenshot', ''))} · "
            f"追加 {fmt(hotkeys.get('add_shot', ''))} · "
            f"悬浮窗 {fmt(hotkeys.get('toggle_overlay', ''))}"
        )

    # ---------------------------------------------------------------- 交互与状态

    def _open_call_log(self) -> None:
        dialog = CallLogDialog(self)
        dialog.exec()
        dialog.deleteLater()

    def _open_mcp_manager(self) -> None:
        servers = list((self._config.get("mcp") or {}).get("servers") or [])
        dialog = MCPManagerDialog(servers, self)
        dialog.servers_updated.connect(lambda values: self._on_mcp_updated(values, dialog))
        dialog.exec()
        dialog.deleteLater()

    def _on_mcp_updated(self, servers: list, dialog: Optional[MCPManagerDialog] = None) -> None:
        if self._update_section("mcp", servers=servers):
            self.set_status(f"MCP 服务已更新（{len(servers)} 个）")
        elif dialog is not None:
            dialog.restore_servers(self._config["mcp"]["servers"])

    def _update_section(self, section: str, **updates: Any) -> bool:
        """即时开关只提交本次变更，避免连带保存尚未确认的其他表单。"""
        cfg = copy.deepcopy(self._config)
        cfg.setdefault(section, {}).update(updates)
        try:
            save_config(cfg)
        except (OSError, ValueError) as exc:
            self._jobs.warning(self, "保存失败", str(exc))
            return False
        self._update_review_config(cfg)
        self._config = cfg
        if section == "ui" and "stealth_mode" in updates:
            # config_saved 可同步返回真实状态，须在发信号前完成初始同步。
            self.set_capture_status("pending" if updates["stealth_mode"] else "off", "")
        self.config_saved.emit(copy.deepcopy(cfg))
        return True

    def _sync_stealth_controls(self) -> None:
        enabled = bool(self._config["ui"].get("stealth_mode"))
        for button in (self.stealth_top_btn, self.stealth_check):
            with QSignalBlocker(button):
                button.setChecked(enabled)

    def _on_stealth_changed(self, enabled: bool) -> None:
        if not self._update_section("ui", stealth_mode=enabled):
            self._sync_stealth_controls()

    def set_capture_status(self, state: str, detail: str) -> None:
        self._sync_stealth_controls()
        button = self.stealth_top_btn
        label, hint = capture_status_text(state, detail, button.isChecked())
        button.setText(f" 防共享    {label}")
        button.setToolTip(hint)
        button.setProperty("captureIssue", state in ("failed", "unsupported"))
        button.style().unpolish(button)
        button.style().polish(button)
        self.capture_status_label.setText(hint)

    def _on_audio_flag_changed(self, _checked: bool) -> None:
        boxes = {"dual_channel": self.dual_channel_ctrl,
                 "mute_you": self.mute_you_ctrl, "mute_them": self.mute_them_ctrl}
        if not self._update_section("audio", **{key: box.isChecked() for key, box in boxes.items()}):
            for key, box in boxes.items():
                with QSignalBlocker(box):
                    box.setChecked(bool(self._config["audio"].get(key)))

    def _on_flag_changed(self, section: str, key: str, box) -> None:
        if not self._update_section(section, **{key: box.isChecked()}):
            with QSignalBlocker(box):
                box.setChecked(bool(self._config[section].get(key)))

    def set_detected_meeting(self, name: str) -> None:
        if name:
            self.meeting_banner_label.setText(f"检测到「{name}」正在运行")
            self.meeting_banner.setVisible(True)
        else:
            self.meeting_banner.setVisible(False)

    def refresh_talking_points_progress(self, done: int, total: int) -> None:
        self.tp_progress_label.setText(f"提词进度 {done}/{total}" if total > 0 else "")

    def _smart_probe_audio(self) -> None:
        if self._probe_worker is not None:
            return
        self.probe_audio_btn.setEnabled(False)
        self.set_status("探测音频中…")
        worker = AudioProbeWorker(self)
        self._jobs.connect_result(worker.done, self._on_audio_probe_done)
        worker.finished.connect(worker.deleteLater)
        self._probe_worker = worker
        worker.start()

    def _on_audio_probe_done(self, info: Dict[str, Any]) -> None:
        self.probe_audio_btn.setEnabled(True)
        self._probe_worker = None
        lines = [
            f"系统声音回环：{'就绪' if info.get('loopback_ready') else '未就绪'}（{info.get('loopback_note', '')}）",
            f"最活跃麦克风：{info.get('active_mic') or '未检测到输入信号'}",
            "",
            "输入设备 RMS：",
        ]
        for dev in info.get("devices") or []:
            lines.append(f"  • {dev.get('name')}  (RMS={dev.get('rms', 0)})")
        self.set_status("探测完成")
        self._jobs.information(self, "智能音频源探测", "\n".join(lines))

    # ---- 文件夹 RAG 与提词卡 ----

    def _refresh_folder_list(self) -> None:
        self.folder_list.clear()
        folders_map = (self._config.get("knowledge") or {}).get("folders") or {}
        company = self._current_company()
        for scope in (["", company] if company else [""]):
            for folder in folders_map.get(scope) or []:
                self.folder_list.addItem(f"[{scope or '全局'}] {folder}")
                self.folder_list.item(self.folder_list.count() - 1).setData(
                    Qt.ItemDataRole.UserRole, (scope, folder)
                )

    def _add_rag_folder(self) -> None:
        path = QFileDialog.getExistingDirectory(self, "选择要挂载索引的本地文件夹")
        if not path:
            return
        company = self._current_company()
        folders = copy.deepcopy(self._config["knowledge"].get("folders") or {})
        paths = folders.setdefault(company, [])
        if path not in paths:
            paths.append(path)
            if not self._update_section("knowledge", folders=folders):
                return
        self._refresh_folder_list()
        self._reindex_folders(force=False)

    def _remove_rag_folder(self) -> None:
        item = self.folder_list.currentItem()
        if item is None:
            return
        scope, folder = item.data(Qt.ItemDataRole.UserRole)
        folders = copy.deepcopy(self._config["knowledge"].get("folders") or {})
        folders[scope] = [f for f in (folders.get(scope) or []) if f != folder]
        if self._update_section("knowledge", folders=folders):
            self._refresh_folder_list()

    def _reindex_folders(self, *, force: bool = True) -> None:
        company = self._current_company()
        folders = self._config["knowledge"].get("folders") or {}
        paths = list(folders.get("") or []) + (list(folders.get(company) or []) if company else [])
        self.set_status("正在索引文件夹…")
        self._jobs.submit(
            lambda: FOLDER_INDEXER.sync_folders(paths, scope=company, force=force),
            lambda stats: self.set_status(index_message(stats)),
            lambda error: self._jobs.warning(self, "索引失败", error),
        )

    def _save_talking_points(self) -> None:
        text = self.tp_edit.toPlainText()
        try:
            save_talking_points_raw(text, self._current_company())
        except OSError as exc:
            self._jobs.warning(self, "保存失败", str(exc))
            return
        self._saved_points = text
        self.talking_points_updated.emit(text)
        self.set_status("提词卡已保存")

    # ---- 历史与复盘 ----

    def refresh_history(self) -> None:
        if not hasattr(self, "history_list"):
            return
        selected = self._selected_session_id()
        self._history_sessions = self._history.list_sessions()
        with QSignalBlocker(self.history_list):
            self.history_list.clear()
            for row, session in enumerate(self._history_sessions):
                active = " [进行中]" if session.get("active") else ""
                self.history_list.addItem(
                    f"{session['title']}{active}  · 转写{session['tr_count']} 问答{session['qa_count']}"
                )
                if session["id"] == selected:
                    self.history_list.setCurrentRow(row)
        if self.history_list.currentRow() >= 0:
            self._on_history_selected(self.history_list.currentRow())
        else:
            self.history_detail.clear()
            self._refresh_review_button()
            self.history_title.setText("选择左侧会话查看完整记录")

    def _selected_session_id(self) -> Optional[int]:
        row = self.history_list.currentRow()
        if 0 <= row < len(self._history_sessions):
            return int(self._history_sessions[row]["id"])
        return None

    def _refresh_review_button(self) -> None:
        busy = self._selected_session_id() in self._reviews.pending
        self.review_btn.setText("取消本次复盘" if busy else "生成复盘总结与待办")

    def _on_history_selected(self, row: int) -> None:
        self._refresh_review_button()
        if row < 0 or row >= len(self._history_sessions):
            return
        detail = self._history.get_session_detail(int(self._history_sessions[row]["id"]))
        if not detail:
            return
        self.history_title.setText(f"{detail['title']}  ({detail['started_at']})")
        self.history_detail.setPlainText(format_session_detail(detail))

    def _delete_selected_session(self) -> None:
        sid = self._selected_session_id()
        if sid is None:
            return
        if QMessageBox.question(self, "删除会话", "确定删除这条历史会话？") != QMessageBox.StandardButton.Yes:
            return
        if self._history.delete_session(sid) is False:
            self._jobs.information(self, "未删除", "会话仍在进行中或已不存在，请停止监听并刷新后重试。")
            return
        self._reviews.cancel(sid)
        self._refresh_review_button()
        self.refresh_history()

    def _update_review_config(self, config) -> None:
        self._reviews.config_change(self._config, config)
        self._refresh_review_button()

    def _generate_session_review(self) -> None:
        sid = self._selected_session_id()
        if sid in self._reviews.pending:
            self._reviews.cancel(sid)
            self._refresh_review_button()
            self.set_status("本次复盘已取消，不会覆盖原记录")
            return
        if sid is None:
            self._jobs.information(self, "提示", "请先在左侧选择一场历史会话。")
            return
        detail = self._history.get_session_detail(sid)
        client = create_text_client(self.collect_config()["text_api"])
        if not detail or client is None:
            self._jobs.warning(self, "未配置文本模型", "请先在「设置 → 模型与语音」配置文本模型。")
            return
        try:
            plan = choose_review(self, detail, self._config)
            if plan is None:
                return
        except ValueError as exc:
            self._jobs.information(self, "暂无法复盘", str(exc))
            return
        self.set_status("生成复盘中…")
        worker = TextLLMWorker(client, REVIEW_PROMPT, plan.material, max_tokens=1200, log_kind="summary", parent=self)
        self._llm_worker = worker
        self._reviews.start(sid, plan, worker, self._jobs, lambda txt: self._on_review_done(sid, txt),
                            self._on_review_failed, self.set_status)
        self._refresh_review_button()

    def _on_review_done(self, sid: int, text: str) -> None:
        self._refresh_review_button()
        if not self._history.get_session_detail(sid):
            self.set_status("会话已删除，无法保存复盘")
            return
        self._history.save_review(sid, text, "")
        self.refresh_history()
        self.set_status("复盘已保存")

    def _on_review_failed(self, err: str) -> None:
        self._refresh_review_button()
        self.set_status("复盘失败")
        self._jobs.warning(self, "生成复盘失败", err)

    def _ask_across_history(self) -> None:
        query = self.history_qa_input.text().strip()
        if not query or not self.history_qa_btn.isEnabled():
            return
        client = create_text_client(self.collect_config()["text_api"])
        if client is None:
            self._jobs.warning(self, "未配置文本模型", "请先在「设置 → 模型与语音」配置文本模型。")
            return
        company = self._current_company()
        folders_map = (self._config.get("knowledge") or {}).get("folders") or {}
        folders = list(folders_map.get("") or []) + (list(folders_map.get(company) or []) if company else [])
        enabled = self._config["knowledge"].get("enabled", True)
        if not enabled:
            folders = []
        depth = str(self.rag_depth.currentData() or "balanced")
        self.history_qa_btn.setEnabled(False)
        self.history_qa_out.setPlainText("正在检索历史记录与文档…")

        def result(text: str) -> None:
            self.history_qa_btn.setEnabled(True)
            self.history_qa_out.setPlainText(text)

        def generate(ctx: list) -> None:
            if (company != self._current_company() or folders_map != (self._config["knowledge"].get("folders") or {})
                    or enabled != self._config["knowledge"].get("enabled", True)):
                result("公司或文件夹已变更，请重新提问。")
                return
            if not ctx:
                result("未检索到相关历史记录或本地文档。")
                return
            system = "请严格基于提供的历史记录和文档回答，并用方括号标注来源（如 [会话名 @ 时间] 或 [文件名]）。"
            self.history_qa_out.setPlainText("正在生成带引用回答…")
            worker = TextLLMWorker(
                client, system, f"问题：{query}\n\n资料：\n\n" + "\n\n".join(ctx),
                max_tokens=1000, log_kind="qa", parent=self,
            )
            self._jobs.connect_result(worker.done, result)
            self._jobs.connect_result(worker.failed, lambda message: result(f"问答失败：{message}"))
            worker.finished.connect(worker.deleteLater)
            self._llm_worker = worker
            worker.start()

        self._jobs.submit(
            lambda: history_context(self._history, query, folders, company, depth),
            generate,
            lambda message: result(f"检索失败：{message}"),
        )

    # ---- 控制、热键、公司与配置 ----

    def _toggle_listen_clicked(self) -> None:
        if self._listening:
            self.stop_listen.emit()
        else:
            self.start_listen.emit()

    def _request_clear_context(self) -> None:
        if QMessageBox.question(
            self, "清空当前上下文", "清空当前转写及回答上下文？历史记录会保留。"
        ) == QMessageBox.StandardButton.Yes:
            self.clear_context_requested.emit()

    def _on_capture_mode_picked(self, mode: str) -> None:
        if not self._update_section("capture", mode=mode):
            self._capture_buttons[self._config["capture"]["mode"]].setChecked(True)
            return
        labels = {"window": "活动窗口", "region": "手动框选", "full": "整个桌面"}
        self.set_status(f"截图：{labels.get(mode, mode)}")

    def _selected_capture_mode(self) -> str:
        for mode, btn in self._capture_buttons.items():
            if btn.isChecked():
                return mode
        return "window"

    def _refresh_button_hotkeys(self) -> None:
        hk = self._config.get("hotkeys") or {}
        fmt = platform_mac.display_hotkey
        listen_hk = fmt(hk.get("toggle_listen", "")) if hk.get("toggle_listen") else ""
        shot_hk = fmt(hk.get("screenshot", "")) if hk.get("screenshot") else ""
        add_hk = fmt(hk.get("add_shot", "")) if hk.get("add_shot") else ""
        ans_hk = fmt(hk.get("answer_now", "")) if hk.get("answer_now") else ""
        listen_base = "停止监听" if self._listening else "开始监听"
        self.listen_toggle_btn.setText(f" {listen_base}  {listen_hk}" if listen_hk else f" {listen_base}")
        self.answer_btn.setText(f" 立即回答  {ans_hk}" if ans_hk else " 立即回答")
        self.screenshot_btn.setText(f" 截图答题  {shot_hk}" if shot_hk else " 截图答题")
        self.add_shot_btn.setText(f" 追加截图  {add_hk}" if add_hk else " 追加截图")

    def _reset_prompts(self) -> None:
        self.interview_prompt.setPlainText(INTERVIEW_PROMPT)
        self.exam_prompt.setPlainText(EXAM_PROMPT)
        self.set_status("已恢复默认提示词")

    def _reset_hotkeys(self) -> None:
        for key_name, edit in self.hotkey_edits.items():
            edit.setText(DEFAULT_CONFIG["hotkeys"].get(key_name, ""))
        self.set_status("已恢复默认快捷键")

    def _record_hotkey(self, key_name: str, label_text: str) -> None:
        dialog = HotkeyCaptureDialog(label_text, self)
        if dialog.exec() == QDialog.DialogCode.Accepted and dialog.combo:
            self.hotkey_edits[key_name].setText(dialog.combo)
            self.set_status(f"已录制 {platform_mac.display_hotkey(dialog.combo)}")

    def _test_connection(self, kind: str) -> None:
        if self._test_worker is not None:
            return
        cfg = self.collect_config()
        if kind == "vision":
            v = cfg["vision_api"]
            client = OpenAICompatibleClient(v["base_url"], v["api_key"], v["model"])
            client.vision_test = True
            btn = self.vision_test_btn
        else:
            client = create_text_client(cfg["text_api"])
            btn = self.text_test_btn
            if client is None:
                self._jobs.warning(self, "测试连接失败", "请先填写 API Key 或切换免 Key 模式。")
                return
        btn.setEnabled(False)
        self.set_status("测试连接中…")
        worker = ConnectionTestWorker(client, self)
        self._jobs.connect_result(worker.succeeded, lambda msg, b=btn: self._on_test_done(b, True, msg))
        self._jobs.connect_result(worker.failed, lambda msg, b=btn: self._on_test_done(b, False, msg))
        worker.finished.connect(worker.deleteLater)
        self._test_worker = worker
        worker.start()

    def _on_test_done(self, btn: QPushButton, ok: bool, message: str) -> None:
        btn.setEnabled(True)
        self._test_worker = None
        self.set_status("连接正常" if ok else "连接失败")
        (self._jobs.information if ok else self._jobs.warning)(self, "测试连接", message)

    def _import_knowledge(self) -> None:
        result = import_documents(self)
        if result.text:
            self.knowledge_edit.appendPlainText(("\n" if self.knowledge_edit.toPlainText() else "") + result.text)
        self.set_status("已取消导入" if result.cancelled else result.message)

    def _current_company(self) -> str:
        return str(self.company_combo.currentData() or "")

    def _remember_drafts(self) -> None:
        if self._company_shown is not None:
            material, points = self.company_edit.toPlainText(), self.tp_edit.toPlainText()
            if material == self._saved_company and points == self._saved_points:
                self._company_drafts.pop(self._company_shown, None)
            else:
                self._company_drafts[self._company_shown] = (
                    material if material != self._saved_company else None,
                    points if points != self._saved_points else None,
                )

    def _sync_company_ui(self, company: str) -> None:
        self._company_shown = company
        self._saved_company = load_company(company)
        self._saved_points = load_talking_points_raw(company)
        material, points = self._company_drafts.pop(company, (None, None))
        self.company_edit.setPlainText(material if material is not None else self._saved_company)
        self.tp_edit.setPlainText(points if points is not None else self._saved_points)
        self._refresh_folder_list()

    def _reload_company_combo(self, select: str = "") -> None:
        companies = list_companies()
        for combo in (self.company_combo, self.quick_company_combo):
            with QSignalBlocker(combo):
                combo.clear()
                combo.addItem("通用（未选公司）", "")
                for name in companies:
                    combo.addItem(name, name)
                combo.setCurrentIndex(max(0, combo.findData(select)))
        self._sync_company_ui(self._current_company())

    def _change_company(self, name: str, *, reload_list: bool = False) -> None:
        self._remember_drafts()
        if not self._update_section("knowledge", company=name):
            name = self._company_shown or ""
        else:
            self.set_status(f"公司：{name}" if name else "已切回通用资料")
        if reload_list:
            self._reload_company_combo(name)
            return
        for combo in (self.company_combo, self.quick_company_combo):
            with QSignalBlocker(combo):
                combo.setCurrentIndex(max(0, combo.findData(name)))
        self._sync_company_ui(name)

    def _on_quick_company_changed(self, _index: int) -> None:
        self._change_company(str(self.quick_company_combo.currentData() or ""))

    def _on_company_changed(self, _index: int) -> None:
        self._change_company(self._current_company())

    def _new_company(self) -> None:
        name, ok = QInputDialog.getText(self, "新建公司", "公司名称：")
        if not ok:
            return
        name = sanitize_company_name(name)
        if not name or company_path(name).exists():
            self._jobs.warning(self, "提示", "名称无效或已存在。")
            return
        try:
            save_company(name, COMPANY_TEMPLATE.format(company=name))
        except OSError as exc:
            self._jobs.warning(self, "新建失败", str(exc))
            return
        self._change_company(name, reload_list=True)

    def _delete_company(self) -> None:
        name = self._current_company()
        if name and QMessageBox.question(
            self, "删除公司", f"确定删除“{name}”的公司资料和未保存草稿？已保存的提词卡、文件夹挂载和历史会话将保留。"
        ) == QMessageBox.StandardButton.Yes:
            try:
                delete_company(name)
                if company_path(name).exists():
                    raise OSError("无法删除公司资料。")
            except OSError as exc:
                self._jobs.warning(self, "删除失败", str(exc))
                return
            self._company_shown = None
            self._company_drafts.pop(name, None)
            self._change_company("", reload_list=True)

    def _save_company_clicked(self) -> None:
        name = self._current_company()
        if not name:
            self._jobs.warning(self, "未选择公司", "请先新建或选择一个公司。")
            return
        try:
            save_company(name, self.company_edit.toPlainText())
        except OSError as exc:
            self._jobs.warning(self, "保存失败", str(exc))
            return
        self._saved_company = self.company_edit.toPlainText()
        self.set_status(f"已保存：{name}")

    def _optimize_company(self) -> None:
        company = self._current_company()
        original = self.company_edit.toPlainText()
        material = original.strip()
        if not material:
            self._jobs.warning(self, "没有材料", "请先粘贴公司简介或招聘 JD。")
            return
        client = create_text_client(self.collect_config()["text_api"])
        if client is None:
            self._jobs.warning(self, "未配置文本模型", "请先在「设置 → 模型与语音」配置文本模型。")
            return
        system = (self._config.get("prompts") or {}).get("company_optimize", "")
        personal = self.knowledge_edit.toPlainText().strip()
        if personal:
            material += "\n\n【我的个人资料】\n" + personal[:2000]
        self.optimize_btn.setEnabled(False)
        self.set_status("AI 整理中…")
        worker = TextLLMWorker(client, system, material, max_tokens=900, log_kind="optimize", parent=self)
        def apply_result(text: str) -> None:
            self.optimize_btn.setEnabled(True)
            if self._current_company() == company and self.company_edit.toPlainText() == original:
                self.company_edit.setPlainText(text)
                self.set_status("整理完成，请检查后保存")
                return
            self.set_status("公司或资料已变更，未覆盖当前草稿")
        self._jobs.connect_result(worker.done, apply_result)
        self._jobs.connect_result(worker.failed, lambda e: (self.optimize_btn.setEnabled(True), self.set_status("整理失败"), self._jobs.warning(self, "AI 整理失败", e)))
        worker.finished.connect(worker.deleteLater)
        self._llm_worker = worker
        worker.start()

    def collect_config(self) -> Dict[str, Any]:
        config = copy.deepcopy(self._config)
        config["text_api"].update({
            "provider": self.text_provider.currentData() or "openai_compatible",
            "base_url": self.text_base.text().strip(),
            "api_key": self.text_key.text().strip(),
            "model": self.text_model.text().strip(),
            "temperature": float(self.text_temp.value()),
            "thinking_effort": self.text_thinking.currentData() or "off",
        })
        normalize_text_provider(config["text_api"])
        config["vision_api"].update({
            "base_url": self.vision_base.text().strip(),
            "api_key": self.vision_key.text().strip(),
            "model": self.vision_model.text().strip(),
            "temperature": float(self.vision_temp.value()),
            "thinking_effort": self.vision_thinking.currentData() or "off",
        })
        config["asr_api"].update({
            "base_url": self.asr_base.text().strip(),
            "api_key": self.asr_key.text().strip(),
            "model": self.asr_model.text().strip(),
            "language": self.asr_language.text().strip(),
        })
        config.setdefault("asr_local", {}).update({
            "enabled": self.local_asr.isChecked(),
            "model": self.local_asr_model.currentData(),
        })
        config.setdefault("knowledge", {}).update({
            "enabled": self.knowledge_enabled.isChecked(),
            "company": self._current_company(),
            "depth": self.rag_depth.currentData() or "balanced",
        })
        if self.stream_model.currentData():
            config.setdefault("asr_stream", {})["model_dir"] = self.stream_model.currentData()
        config["audio"].update({
            "source": self.audio_source.currentData(),
            "dual_channel": self.dual_channel_ctrl.isChecked(),
            "mute_you": self.mute_you_ctrl.isChecked(),
            "mute_them": self.mute_them_ctrl.isChecked(),
            "auto_detect_meetings": self.auto_detect_meetings.isChecked(),
            "chunk_seconds": float(self.chunk_seconds.value()),
            "silence_rms": float(self.silence_rms.value()),
        })
        config["answer"].update({
            "auto": bool(self._config["answer"]["auto"]),
            "question_only": self.question_only.isChecked(),
            "debounce_seconds": float(self.debounce_seconds.value()),
            "min_new_chars": int(self.min_new_chars.value()),
        })
        config.setdefault("capture", {})["mode"] = self._selected_capture_mode()
        config["ui"].update({
            "opacity": self.opacity_slider.value() / 100.0,
            "font_size": int(self.font_size.value()),
            "hide_dock_in_stealth": self.hide_dock_check.isChecked(),
        })
        config["prompts"].update({
            "interview": self.interview_prompt.toPlainText(),
            "exam": self.exam_prompt.toPlainText(),
        })
        hk = config.setdefault("hotkeys", {})
        for key_name, edit in self.hotkey_edits.items():
            hk[key_name] = edit.text().strip()
        return config

    def _save(self) -> None:
        config = self.collect_config()
        company = self._current_company()
        knowledge = self.knowledge_edit.toPlainText()
        material = self.company_edit.toPlainText()
        points = self.tp_edit.toPlainText()
        points_changed = points != self._saved_points
        try:
            if knowledge != self._saved_knowledge:
                save_knowledge(knowledge)
            if company and material != self._saved_company:
                save_company(company, material)
            if points_changed:
                save_talking_points_raw(points, company)
            save_config(config)
        except Exception as exc:
            self._jobs.warning(self, "保存失败", str(exc))
            return
        self._update_review_config(config)
        self._config = copy.deepcopy(config)
        self._company_shown = company
        self._saved_knowledge = knowledge
        if company:
            self._saved_company = material
        self._saved_points = points
        self.hotkey_hint.setText(self._hotkey_text())
        self._refresh_button_hotkeys()
        if points_changed:
            self.talking_points_updated.emit(points)
        self.set_status("已保存")
        self.config_saved.emit(config)
        if not company and material != self._saved_company:
            self.set_status("公司草稿未保存，请先选择公司。其他设置已保存。")

    def set_status(self, text: str) -> None:
        compact = " ".join((text or "待命").split())
        self.status_badge.setText(self.status_badge.fontMetrics().elidedText(
            f"● {compact}", Qt.TextElideMode.ElideRight, 120
        ))
        self.status_badge.setToolTip(text or "待命")

    def _sync_meeting_controls(self, practice: bool) -> None:
        self.dual_channel_ctrl.setEnabled(not practice)
        self.mute_them_ctrl.setEnabled(not practice)

    def _set_practice(self, on: bool) -> None:
        source = "microphone" if on else "loopback"
        box = getattr(self, "audio_source", None)
        if box is not None:
            idx = box.findData(source)
            if idx >= 0 and box.currentIndex() != idx:
                box.blockSignals(True)
                box.setCurrentIndex(idx)
                box.blockSignals(False)
        was_listening = self._listening
        if not self._update_section("audio", source=source):
            prior = self._config["audio"]["source"]
            with QSignalBlocker(self.practice_ctrl), QSignalBlocker(self.audio_source):
                self.practice_ctrl.setChecked(prior == "microphone")
                self.audio_source.setCurrentIndex(self.audio_source.findData(prior))
            return
        self._sync_meeting_controls(on)
        self.set_status("自测练习" if on else "系统声音")
        if on and not was_listening:
            self.start_listen.emit()

    def _open_setup(self) -> None:
        dialog = SetupDialog(self.collect_config(), self)
        dialog.model_ready.connect(self._on_setup_model_ready)
        dialog.exec()
        dialog.deleteLater()

    def _check_environment(self) -> None:
        cfg = self.collect_config()
        self._jobs.submit(lambda: check_environment(cfg), self._show_environment,
                          lambda error: self._jobs.warning(self, "环境检测失败", error))

    def _show_environment(self, results) -> None:
        body = LEVEL_TEXT.get(overall_level(results), "") + "\n\n" + format_results(results)
        if platform_mac.IS_MAC and any(
            item.title == "屏幕录制与系统音频权限" and item.level == "fail" for item in results
        ):
            if QMessageBox.question(self, "环境检测", body + "\n\n是否现在打开屏幕录制设置？") == QMessageBox.StandardButton.Yes:
                platform_mac.request_screen_permission()
                platform_mac.open_screen_settings()
            return
        self._jobs.information(self, "环境检测", body)

    def _on_setup_model_ready(self, rel_dir: str) -> None:
        if self._update_section("asr_stream", model_dir=rel_dir):
            self._refresh_stream_models(rel_dir)
            self.set_status("模型已就绪")

    def _refresh_stream_models(self, select: str = "") -> None:
        if not hasattr(self, "stream_model"):
            return
        want = select or str(self.stream_model.currentData() or "")
        self.stream_model.blockSignals(True)
        self.stream_model.clear()
        self._populate_stream_models(want)
        self.stream_model.blockSignals(False)

    def _populate_stream_models(self, select: str = "") -> None:
        current = select or str((self._config.get("asr_stream") or {}).get("model_dir") or "")
        found = []
        models_dir = APP_DIR / "models"
        if models_dir.is_dir():
            for item in sorted(models_dir.iterdir()):
                if item.is_dir() and (item / "tokens.txt").exists():
                    found.append(f"models/{item.name}")
        if current and current not in found:
            found.insert(0, current)
        for rel in found:
            self.stream_model.addItem(self._model_label(rel), rel)
        idx = self.stream_model.findData(current)
        if idx >= 0:
            self.stream_model.setCurrentIndex(idx)

    @staticmethod
    def _model_label(rel_path: str) -> str:
        name = Path(rel_path).name
        if "2025-06-30" in name and "zh" in name:
            return "中文高精度（2025 版，英文弱）"
        if "bilingual" in name:
            return "中英双语（2023 版，较快）"
        return name

    def _on_source_changed(self, _index: int) -> None:
        source = self.audio_source.currentData()
        box = getattr(self, "practice_ctrl", None)
        if box is not None and box.isChecked() != (source == "microphone"):
            box.blockSignals(True)
            box.setChecked(source == "microphone")
            box.blockSignals(False)
            self._sync_meeting_controls(source == "microphone")

    def _set_auto(self, on: bool) -> None:
        on = bool(on)
        if self._syncing_auto:
            self._config["answer"]["auto"] = on
        elif not self._update_section("answer", auto=on):
            self.set_auto(bool(self._config["answer"]["auto"]))
            return
        for box in (getattr(self, "auto_ctrl", None), getattr(self, "auto_answer", None)):
            if box is not None and box.isChecked() != on:
                box.blockSignals(True)
                box.setChecked(on)
                box.blockSignals(False)
        if not self._syncing_auto:
            self.auto_toggled.emit(on)

    def set_auto(self, on: bool) -> None:
        self._syncing_auto = True
        try:
            self._set_auto(bool(on))
        finally:
            self._syncing_auto = False

    def geometry_config(self) -> Dict[str, Any]:
        return {"panel_width": self.width(), "panel_height": self.height()}

    def set_listening(self, listening: bool) -> None:
        self._listening = bool(listening)
        self.stop_btn.setEnabled(self._listening)
        self.listen_toggle_btn.setObjectName("dangerBtn" if self._listening else "primaryBtn")
        self.listen_toggle_btn.style().unpolish(self.listen_toggle_btn)
        self.listen_toggle_btn.style().polish(self.listen_toggle_btn)
        self.status_badge.setProperty("live", "true" if self._listening else "false")
        self.status_badge.style().unpolish(self.status_badge)
        self.status_badge.style().polish(self.status_badge)
        self._refresh_button_hotkeys()

    def set_pending_shots(self, count: int) -> None:
        count = max(0, int(count))
        self.submit_shots_btn.setText(f" 提交暂存 ({count})")
        self.submit_shots_btn.setEnabled(count > 0)
        self.clear_shots_btn.setEnabled(count > 0)

    def append_transcript(self, line: str) -> None:
        self.transcript_view.appendPlainText(line)

    def clear_transcript(self) -> None:
        self.transcript_view.clear()

    def show_and_focus(self) -> None:
        self.show()
        self.raise_()
        self.activateWindow()
