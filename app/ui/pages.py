from __future__ import annotations

from typing import Dict

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QButtonGroup,
    QDoubleSpinBox,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QPlainTextEdit,
    QPushButton,
    QSlider,
    QSpinBox,
    QSplitter,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from .. import platform_mac
from ..codex_models import discover_codex_models
from ..config import DEFAULT_CONFIG, is_loopback_url, load_knowledge
from ..llm import detect_cli_subscriptions
from .icons import icon_size, ui_icon
from .theme import LIGHT_PALETTE, make_card, make_divider, make_scrollable
from .widgets import CheckBox, ComboBox


def build_interview_page(panel) -> QWidget:
    page = QWidget()
    layout = QVBoxLayout(page)
    layout.setContentsMargins(24, 20, 24, 16)
    layout.setSpacing(14)

    head = QHBoxLayout()
    title = QLabel("实时面试")
    title.setObjectName("pageTitle")
    head.addWidget(title)
    head.addStretch(1)

    head.addWidget(QLabel("面试公司"))
    panel.quick_company_combo = ComboBox()
    panel.quick_company_combo.setMinimumWidth(150)
    panel.quick_company_combo.currentIndexChanged.connect(panel._on_quick_company_changed)
    head.addWidget(panel.quick_company_combo)

    bookmark_btn = QPushButton(" 书签")
    bookmark_btn.setObjectName("ghostBtn")
    bookmark_btn.setIcon(ui_icon("bookmark", LIGHT_PALETTE["text_secondary"], LIGHT_PALETTE["text"], 14))
    bookmark_btn.setIconSize(icon_size(14))
    bookmark_btn.setToolTip("标记当前时刻到复盘历史")
    bookmark_btn.clicked.connect(panel.bookmark_requested.emit)
    head.addWidget(bookmark_btn)

    save_note_btn = QPushButton("导出题目")
    save_note_btn.setObjectName("ghostBtn")
    save_note_btn.clicked.connect(panel.save_notes.emit)
    head.addWidget(save_note_btn)
    layout.addLayout(head)

    panel.meeting_banner = QFrame()
    panel.meeting_banner.setObjectName("meetingBanner")
    mb = QHBoxLayout(panel.meeting_banner)
    mb.setContentsMargins(14, 9, 14, 9)
    panel.meeting_banner_label = QLabel("")
    panel.meeting_banner_label.setObjectName("sectionTitle")
    panel.meeting_banner_label.setWordWrap(True)
    mb_btn = QPushButton("一键开始监听")
    mb_btn.setObjectName("primaryBtn")
    mb_btn.clicked.connect(panel.start_listen.emit)
    mb.addWidget(panel.meeting_banner_label, 1)
    mb.addWidget(mb_btn)
    panel.meeting_banner.setVisible(False)
    layout.addWidget(panel.meeting_banner)

    hero, hl = make_card()
    action_row = QHBoxLayout()
    action_row.setSpacing(10)

    panel.listen_toggle_btn = QPushButton(" 开始监听")
    panel.listen_toggle_btn.setObjectName("primaryBtn")
    panel.listen_toggle_btn.setIcon(ui_icon("mic", "#ffffff", "#ffffff", 15))
    panel.listen_toggle_btn.setIconSize(icon_size(15))
    panel.listen_toggle_btn.clicked.connect(panel._toggle_listen_clicked)
    panel.start_btn = panel.listen_toggle_btn
    panel.stop_btn = QPushButton("停止监听")
    panel.stop_btn.setVisible(False)

    panel.answer_btn = QPushButton(" 立即回答")
    panel.answer_btn.setIcon(ui_icon("zap", LIGHT_PALETTE["primary"], LIGHT_PALETTE["primary_press"], 15))
    panel.answer_btn.setIconSize(icon_size(15))
    panel.answer_btn.clicked.connect(panel.answer_now.emit)

    action_row.addWidget(panel.listen_toggle_btn)
    action_row.addWidget(panel.answer_btn)
    action_row.addStretch(1)

    panel.tp_progress_label = QLabel("")
    panel.tp_progress_label.setObjectName("muted")
    action_row.addWidget(panel.tp_progress_label)
    hl.addLayout(action_row)
    hl.addWidget(make_divider())

    opts_row = QHBoxLayout()
    opts_row.setSpacing(12)
    panel.dual_channel_ctrl = CheckBox("双通道 (对方/我)")
    panel.dual_channel_ctrl.setChecked(
        bool((panel._config.get("audio") or {}).get("dual_channel", True))
    )
    panel.dual_channel_ctrl.toggled.connect(panel._on_audio_flag_changed)

    panel.auto_ctrl = CheckBox("自动回答")
    panel.auto_ctrl.setChecked(bool(panel._config["answer"]["auto"]))
    panel.auto_ctrl.toggled.connect(panel._set_auto)

    panel.question_only = CheckBox("仅提问触发")
    panel.question_only.setChecked(bool(panel._config["answer"].get("question_only", True)))
    panel.question_only.toggled.connect(
        lambda: panel._on_flag_changed("answer", "question_only", panel.question_only)
    )

    panel.practice_ctrl = CheckBox("自测（开麦监听）")
    panel.practice_ctrl.setToolTip("勾选后立即用麦克风开始监听。取消勾选将切回系统声音，需停止时请点「停止监听」。")
    panel.practice_ctrl.setChecked(panel._config["audio"].get("source") == "microphone")
    panel.practice_ctrl.toggled.connect(panel._set_practice)

    for chk in (
        panel.dual_channel_ctrl,
        panel.auto_ctrl,
        panel.question_only,
        panel.practice_ctrl,
    ):
        opts_row.addWidget(chk)
    opts_row.addStretch(1)
    hl.addLayout(opts_row)
    layout.addWidget(hero)

    tr_head = QHBoxLayout()
    tr_lbl = QLabel("实时对话转写")
    tr_lbl.setObjectName("sectionTitle")
    tr_head.addWidget(tr_lbl)
    tr_head.addStretch(1)

    panel.mute_them_ctrl = CheckBox("静音对方")
    panel.mute_them_ctrl.setChecked(
        bool((panel._config.get("audio") or {}).get("mute_them", False))
    )
    panel.mute_them_ctrl.toggled.connect(panel._on_audio_flag_changed)

    panel.mute_you_ctrl = CheckBox("静音我方")
    panel.mute_you_ctrl.setChecked(
        bool((panel._config.get("audio") or {}).get("mute_you", False))
    )
    panel.mute_you_ctrl.toggled.connect(panel._on_audio_flag_changed)

    clear_tr_btn = QPushButton("清空")
    clear_tr_btn.setObjectName("ghostBtn")
    clear_tr_btn.clicked.connect(panel._request_clear_context)

    tr_head.addWidget(panel.mute_them_ctrl)
    tr_head.addWidget(panel.mute_you_ctrl)
    tr_head.addWidget(clear_tr_btn)
    layout.addLayout(tr_head)

    panel.transcript_view = QPlainTextEdit()
    panel.transcript_view.setObjectName("transcriptBox")
    panel.transcript_view.setReadOnly(True)
    panel.transcript_view.setMaximumBlockCount(2000)
    panel.transcript_view.setPlaceholderText(
        "点击「开始监听」后，对话会显示在这里。\n\n"
        "双通道下，系统声音标记为 [对方]，麦克风标记为 [我]。\n"
        "想独自练习？勾选「自测」即可开启麦克风监听。"
    )
    layout.addWidget(panel.transcript_view, 1)
    return page


def build_exam_page(panel) -> QWidget:
    page = QWidget()
    layout = QVBoxLayout(page)
    layout.setContentsMargins(24, 20, 24, 16)
    layout.setSpacing(16)

    head = QHBoxLayout()
    title = QLabel("笔试识题")
    title.setObjectName("pageTitle")
    head.addWidget(title)
    head.addStretch(1)
    save_note_btn = QPushButton("导出题目截图")
    save_note_btn.setObjectName("ghostBtn")
    save_note_btn.clicked.connect(panel.save_notes.emit)
    head.addWidget(save_note_btn)
    layout.addLayout(head)

    card, cl = make_card(margins=(20, 16, 20, 16), spacing=12)

    step1_lbl = QLabel("单题快速作答")
    step1_lbl.setObjectName("sectionTitle")
    cl.addWidget(step1_lbl)

    row1 = QHBoxLayout()
    row1.setSpacing(12)
    panel.screenshot_btn = QPushButton(" 截图答题")
    panel.screenshot_btn.setObjectName("primaryBtn")
    panel.screenshot_btn.setIcon(ui_icon("camera", "#ffffff", "#ffffff", 15))
    panel.screenshot_btn.setIconSize(icon_size(15))
    panel.screenshot_btn.clicked.connect(panel.screenshot.emit)
    row1.addWidget(panel.screenshot_btn)
    tip1 = QLabel("截图会发送给视觉模型，回答显示在悬浮窗或手机上。")
    tip1.setObjectName("muted")
    tip1.setWordWrap(True)
    row1.addWidget(tip1, 1)
    cl.addLayout(row1)
    cl.addWidget(make_divider())

    step2_lbl = QLabel("跨屏长题（多张截图合并理解）")
    step2_lbl.setObjectName("sectionTitle")
    cl.addWidget(step2_lbl)

    row2 = QHBoxLayout()
    row2.setSpacing(10)
    panel.add_shot_btn = QPushButton(" 追加截图")
    panel.add_shot_btn.setIcon(ui_icon("plus", LIGHT_PALETTE["primary"], LIGHT_PALETTE["primary_press"], 14))
    panel.add_shot_btn.setIconSize(icon_size(14))
    panel.add_shot_btn.clicked.connect(panel.add_shot.emit)

    panel.submit_shots_btn = QPushButton(" 提交暂存 (0)")
    panel.submit_shots_btn.setObjectName("successBtn")
    panel.submit_shots_btn.setIcon(ui_icon("check", LIGHT_PALETTE["primary"], LIGHT_PALETTE["primary_hover"], 14))
    panel.submit_shots_btn.setIconSize(icon_size(14))
    panel.submit_shots_btn.setEnabled(False)
    panel.submit_shots_btn.clicked.connect(panel.submit_shots.emit)

    panel.clear_shots_btn = QPushButton("清空暂存")
    panel.clear_shots_btn.setObjectName("ghostBtn")
    panel.clear_shots_btn.setEnabled(False)
    panel.clear_shots_btn.clicked.connect(panel.clear_shots.emit)

    for b in (panel.add_shot_btn, panel.submit_shots_btn, panel.clear_shots_btn):
        row2.addWidget(b)
    row2.addStretch(1)
    cl.addLayout(row2)
    cl.addWidget(make_divider())

    mode_lbl = QLabel("截图范围（即时生效）")
    mode_lbl.setObjectName("sectionTitle")
    cl.addWidget(mode_lbl)

    mode_row = QHBoxLayout()
    mode_row.setSpacing(8)
    panel._capture_group = QButtonGroup(panel)
    panel._capture_group.setExclusive(True)
    panel._capture_buttons = {}
    current_mode = (panel._config.get("capture") or {}).get("mode", "window")
    for label_text, value in (
        ("当前活动窗口（推荐）", "window"),
        ("手动框选区域", "region"),
        ("整个桌面", "full"),
    ):
        btn = QPushButton(label_text)
        btn.setObjectName("pillBtn")
        btn.setCheckable(True)
        btn.setChecked(value == current_mode)
        btn.clicked.connect(lambda _=False, m=value: panel._on_capture_mode_picked(m))
        panel._capture_group.addButton(btn)
        panel._capture_buttons[value] = btn
        mode_row.addWidget(btn)
    if not any(b.isChecked() for b in panel._capture_buttons.values()):
        panel._capture_buttons["window"].setChecked(True)
    mode_row.addStretch(1)
    cl.addLayout(mode_row)
    layout.addWidget(card)

    hint_card, hcl = make_card(margins=(18, 14, 18, 14), spacing=6)
    h_title = QLabel("手机协同答题建议")
    h_title.setObjectName("sectionTitle")
    h_desc = QLabel(
        "点击左下角「手机扫码远程」后，电脑自动最小化到后台；"
        "在电脑按截屏快捷键或鼠标中键/侧键，题目截图缩略图和极简答案会实时推送到手机（支持代码块一键复制）。"
    )
    h_desc.setObjectName("muted")
    h_desc.setWordWrap(True)
    hcl.addWidget(h_title)
    hcl.addWidget(h_desc)
    layout.addWidget(hint_card)
    layout.addStretch(1)
    return page


def build_knowledge_page(panel) -> QWidget:
    page = QWidget()
    layout = QVBoxLayout(page)
    layout.setContentsMargins(24, 20, 24, 16)
    layout.setSpacing(12)

    head = QHBoxLayout()
    title = QLabel("资料与提词")
    title.setObjectName("pageTitle")
    head.addWidget(title)
    head.addStretch(1)
    panel.knowledge_enabled = CheckBox("回答时启用资料库")
    panel.knowledge_enabled.setChecked(
        bool((panel._config.get("knowledge") or {}).get("enabled", True))
    )
    panel.knowledge_enabled.toggled.connect(
        lambda: panel._on_flag_changed("knowledge", "enabled", panel.knowledge_enabled)
    )
    head.addWidget(panel.knowledge_enabled)
    layout.addLayout(head)

    seg_row = QHBoxLayout()
    seg_row.setSpacing(8)
    panel._kn_group = QButtonGroup(panel)
    panel._kn_group.setExclusive(True)
    panel._kn_stack = QStackedWidget()
    for idx, text in enumerate(("公司资料", "个人简历", "语音提词卡", "本地文件夹索引")):
        btn = QPushButton(text)
        btn.setObjectName("pillBtn")
        btn.setCheckable(True)
        btn.setChecked(idx == 0)
        btn.clicked.connect(lambda _=False, i=idx: panel._kn_stack.setCurrentIndex(i))
        panel._kn_group.addButton(btn, idx)
        seg_row.addWidget(btn)
    seg_row.addStretch(1)
    layout.addLayout(seg_row)

    # Sub 0: 公司资料
    p_co, l_co = make_card()
    co_row = QHBoxLayout()
    panel.company_combo = ComboBox()
    panel.company_combo.setMinimumWidth(112)
    co_row.setSpacing(8)
    panel.company_combo.currentIndexChanged.connect(panel._on_company_changed)
    new_btn = QPushButton("新建公司")
    new_btn.clicked.connect(panel._new_company)
    del_btn = QPushButton("删除")
    del_btn.setObjectName("ghostBtn")
    del_btn.clicked.connect(panel._delete_company)
    panel.optimize_btn = QPushButton(" AI 整理")
    panel.optimize_btn.setIcon(ui_icon("sparkles", LIGHT_PALETTE["primary"], LIGHT_PALETTE["primary_press"], 14))
    panel.optimize_btn.setIconSize(icon_size(14))
    panel.optimize_btn.clicked.connect(panel._optimize_company)
    save_co_btn = QPushButton("保存")
    save_co_btn.setObjectName("saveBtn")
    save_co_btn.clicked.connect(panel._save_company_clicked)
    co_row.addWidget(panel.company_combo, 1)
    for b in (new_btn, del_btn, panel.optimize_btn, save_co_btn):
        co_row.addWidget(b)
    l_co.addLayout(co_row)
    panel.company_edit = QPlainTextEdit()
    panel.company_edit.setPlaceholderText("粘贴目标公司的简介、岗位 JD 或面试准备笔记，点「AI 整理」自动生成结构化要点。")
    l_co.addWidget(panel.company_edit, 1)
    panel._kn_stack.addWidget(p_co)

    # Sub 1: 个人简历
    p_me, l_me = make_card()
    me_row = QHBoxLayout()
    me_tip = QLabel("扫描 PDF 在本机识别。请核对草稿后保存，长文档建议挂载到文件夹。")
    me_tip.setObjectName("muted")
    me_tip.setWordWrap(True)
    imp_btn = QPushButton("导入 PDF / DOCX / 文本")
    imp_btn.clicked.connect(panel._import_knowledge)
    me_row.addWidget(me_tip, 1)
    me_row.addWidget(imp_btn)
    l_me.addLayout(me_row)
    panel.knowledge_edit = QPlainTextEdit(load_knowledge())
    panel.knowledge_edit.setPlaceholderText("填写教育背景、工作经历、核心项目难点与量化结果、技术栈与不擅长方向…")
    l_me.addWidget(panel.knowledge_edit, 1)
    panel._kn_stack.addWidget(p_me)

    # Sub 2: 语音提词卡
    p_tp, l_tp = make_card()
    tp_row = QHBoxLayout()
    tp_tip = QLabel("每行一条要点，开启双通道监听后，你说到的要点会自动勾选并滚动")
    tp_tip.setObjectName("muted")
    tp_tip.setWordWrap(True)
    save_tp_btn = QPushButton("保存提词卡")
    save_tp_btn.setObjectName("saveBtn")
    save_tp_btn.clicked.connect(panel._save_talking_points)
    open_tp_btn = QPushButton("打开悬浮提词卡")
    open_tp_btn.clicked.connect(panel.talking_points_toggle.emit)
    tp_row.addWidget(tp_tip, 1)
    tp_row.addWidget(open_tp_btn)
    tp_row.addWidget(save_tp_btn)
    l_tp.addLayout(tp_row)
    panel.tp_edit = QPlainTextEdit()
    l_tp.addWidget(panel.tp_edit, 1)
    panel._kn_stack.addWidget(p_tp)

    # Sub 3: 本地文件夹索引
    p_rag, l_rag = make_card()
    rag_top = QHBoxLayout()
    rag_top.addWidget(QLabel("检索深度"))
    panel.rag_depth = ComboBox()
    panel.rag_depth.addItem("Lean 精简（Top 2，最快）", "lean")
    panel.rag_depth.addItem("Balanced 均衡（Top 4，推荐）", "balanced")
    panel.rag_depth.addItem("Deep 深度（Top 8，最全）", "deep")
    d_idx = panel.rag_depth.findData(
        (panel._config.get("knowledge") or {}).get("depth", "balanced")
    )
    panel.rag_depth.setCurrentIndex(max(0, d_idx))
    rag_top.addWidget(panel.rag_depth)
    rag_top.setSpacing(8)
    l_rag.addLayout(rag_top)
    rag_actions = QHBoxLayout()
    add_f_btn = QPushButton(" 挂载文件夹")
    add_f_btn.setObjectName("saveBtn")
    add_f_btn.setIcon(ui_icon("folder", "#ffffff", "#ffffff", 14))
    add_f_btn.setIconSize(icon_size(14))
    add_f_btn.clicked.connect(panel._add_rag_folder)
    rm_f_btn = QPushButton("移除")
    rm_f_btn.setObjectName("ghostBtn")
    rm_f_btn.clicked.connect(panel._remove_rag_folder)
    re_f_btn = QPushButton("重建索引")
    re_f_btn.clicked.connect(lambda: panel._reindex_folders(force=True))
    for b in (add_f_btn, rm_f_btn, re_f_btn):
        rag_actions.addWidget(b)
    rag_actions.addStretch(1)
    l_rag.addLayout(rag_actions)
    rag_tip = QLabel("自动增量索引挂载目录中的 Markdown / TXT / Word (.docx) / PDF / 代码。扫描页在本机 OCR，按页检索。")
    rag_tip.setObjectName("muted")
    rag_tip.setWordWrap(True)
    l_rag.addWidget(rag_tip)
    panel.folder_list = QListWidget()
    l_rag.addWidget(panel.folder_list, 1)
    panel._kn_stack.addWidget(p_rag)

    layout.addWidget(panel._kn_stack, 1)
    panel._reload_company_combo(
        str((panel._config.get("knowledge") or {}).get("company", "") or "")
    )
    return page


def build_history_page(panel) -> QWidget:
    page = QWidget()
    layout = QVBoxLayout(page)
    layout.setContentsMargins(24, 20, 24, 16)
    layout.setSpacing(12)

    head = QHBoxLayout()
    title = QLabel("历史与复盘")
    title.setObjectName("pageTitle")
    head.addWidget(title)
    head.addStretch(1)
    refresh_btn = QPushButton("刷新")
    refresh_btn.setObjectName("ghostBtn")
    refresh_btn.clicked.connect(panel.refresh_history)
    del_btn = QPushButton("删除选中")
    del_btn.setObjectName("ghostBtn")
    del_btn.clicked.connect(panel._delete_selected_session)
    panel.review_btn = QPushButton(" 生成复盘总结与待办")
    panel.review_btn.setObjectName("saveBtn")
    panel.review_btn.setIcon(ui_icon("sparkles", "#ffffff", "#ffffff", 14))
    panel.review_btn.setIconSize(icon_size(14))
    panel.review_btn.clicked.connect(panel._generate_session_review)
    for b in (refresh_btn, del_btn, panel.review_btn):
        head.addWidget(b)
    layout.addLayout(head)

    splitter = QSplitter(Qt.Orientation.Horizontal)
    panel.history_list = QListWidget()
    panel.history_list.currentRowChanged.connect(panel._on_history_selected)
    splitter.addWidget(panel.history_list)

    right = QWidget()
    rl = QVBoxLayout(right)
    rl.setContentsMargins(10, 0, 0, 0)
    rl.setSpacing(10)

    panel.history_title = QLabel("选择左侧会话查看完整记录")
    panel.history_title.setTextFormat(Qt.TextFormat.PlainText)
    panel.history_title.setObjectName("sectionTitle")
    panel.history_title.setWordWrap(True)
    rl.addWidget(panel.history_title)

    panel.history_detail = QPlainTextEdit()
    panel.history_detail.setReadOnly(True)
    rl.addWidget(panel.history_detail, 2)

    qa_card, qal = make_card(margins=(14, 12, 14, 12), spacing=8)
    qa_lbl = QLabel("跨场溯源问答（检索全部历史 + 挂载文档）")
    qa_lbl.setObjectName("sectionTitle")
    qa_lbl.setWordWrap(True)
    qal.addWidget(qa_lbl)
    qa_row = QHBoxLayout()
    panel.history_qa_input = QLineEdit()
    panel.history_qa_input.setPlaceholderText("例如：过去几场面试里被问到过哪些缓存或并发问题？")
    panel.history_qa_input.returnPressed.connect(panel._ask_across_history)
    panel.history_qa_btn = QPushButton("提问")
    panel.history_qa_btn.setObjectName("saveBtn")
    panel.history_qa_btn.clicked.connect(panel._ask_across_history)
    qa_row.addWidget(panel.history_qa_input, 1)
    qa_row.addWidget(panel.history_qa_btn)
    qal.addLayout(qa_row)
    panel.history_qa_out = QPlainTextEdit()
    panel.history_qa_out.setReadOnly(True)
    panel.history_qa_out.setMaximumHeight(130)
    qal.addWidget(panel.history_qa_out)
    rl.addWidget(qa_card, 1)

    splitter.addWidget(right)
    splitter.setStretchFactor(0, 1)
    splitter.setStretchFactor(1, 2)
    layout.addWidget(splitter, 1)
    return page


def build_settings_page(panel) -> QWidget:
    page = QWidget()
    layout = QVBoxLayout(page)
    layout.setContentsMargins(24, 20, 24, 16)
    layout.setSpacing(12)

    head = QHBoxLayout()
    title = QLabel("设置")
    title.setObjectName("pageTitle")
    head.addWidget(title)
    head.addStretch(1)

    panel.setup_btn = init_btn = QPushButton("一键初始化")
    init_btn.setObjectName("saveBtn")
    init_btn.clicked.connect(panel._open_setup)
    log_btn = QPushButton(" 调用日志")
    log_btn.setObjectName("ghostBtn")
    log_btn.setIcon(ui_icon("terminal", LIGHT_PALETTE["text_secondary"], LIGHT_PALETTE["text"], 14))
    log_btn.setIconSize(icon_size(14))
    log_btn.clicked.connect(panel._open_call_log)
    head.addWidget(log_btn)
    head.addWidget(init_btn)
    layout.addLayout(head)

    seg_row = QHBoxLayout()
    seg_row.setSpacing(8)
    panel._set_group = QButtonGroup(panel)
    panel._set_group.setExclusive(True)
    panel._set_buttons = []
    panel._set_stack = QStackedWidget()
    for idx, text in enumerate(("模型与语音", "快捷键", "隐私与外观", "提示词", "诊断与扩展")):
        btn = QPushButton(text)
        btn.setObjectName("pillBtn")
        btn.setCheckable(True)
        btn.setChecked(idx == 0)
        btn.clicked.connect(lambda _=False, i=idx: panel._switch_settings_sub(i))
        panel._set_group.addButton(btn, idx)
        panel._set_buttons.append(btn)
        seg_row.addWidget(btn)
    seg_row.addStretch(1)
    layout.addLayout(seg_row)

    panel._set_stack.addWidget(make_scrollable(_build_settings_models(panel)))
    panel._set_stack.addWidget(make_scrollable(_build_settings_hotkeys(panel)))
    panel._set_stack.addWidget(make_scrollable(_build_settings_appearance(panel)))
    panel._set_stack.addWidget(make_scrollable(_build_settings_prompts(panel)))
    panel._set_stack.addWidget(make_scrollable(_build_settings_tools(panel)))
    layout.addWidget(panel._set_stack, 1)
    return page


def _build_settings_tools(panel) -> QWidget:
    page = QWidget()
    lay = QVBoxLayout(page)
    lay.setContentsMargins(0, 4, 8, 8)
    lay.setSpacing(12)

    def _add_tool_row(parent_lay, title_text: str, desc_text: str, btn: QPushButton) -> None:
        row = QHBoxLayout()
        row.setSpacing(12)
        col = QVBoxLayout()
        col.setSpacing(2)
        t = QLabel(title_text)
        t.setObjectName("sectionTitle")
        d = QLabel(desc_text)
        d.setObjectName("muted")
        d.setWordWrap(True)
        col.addWidget(t)
        col.addWidget(d)
        row.addLayout(col, 1)
        row.addWidget(btn)
        parent_lay.addLayout(row)

    card, cl = make_card(margins=(20, 18, 20, 18), spacing=14)
    check_btn = QPushButton("运行检测")
    check_btn.clicked.connect(panel._check_environment)
    _add_tool_row(cl, "系统与权限环境检测", "检查系统权限、音频、语音模型及接口配置。请在模型页单独测试连接。", check_btn)
    cl.addWidget(make_divider())

    panel.probe_audio_btn = QPushButton("探测音频源")
    panel.probe_audio_btn.clicked.connect(panel._smart_probe_audio)
    panel.probe_audio_btn.setEnabled(platform_mac.IS_MAC)
    probe_tip = ("检查回环可用条件并采样输入设备音量，不验证实际会议声音。"
                 if platform_mac.IS_MAC else "实时探测仅支持 macOS，可使用上方的环境检测检查音频设备。")
    _add_tool_row(cl, "智能音频源探测", probe_tip, panel.probe_audio_btn)
    cl.addWidget(make_divider())

    mcp_btn = QPushButton("管理 MCP 服务")
    mcp_btn.clicked.connect(panel._open_mcp_manager)
    _add_tool_row(cl, "MCP 本地扩展工具", "按面试、复盘分别授权只读工具。未绑定的服务不会自动运行。", mcp_btn)
    lay.addWidget(card)
    lay.addStretch(1)
    return page


def _protect_api_key(base: QLineEdit, key: QLineEdit) -> None:
    endpoint = base.text().strip()

    def update(value: str) -> None:
        nonlocal endpoint
        if endpoint != value.strip():
            endpoint = value.strip()
            if key.text():
                key.clear()
                key.setPlaceholderText("接口地址已变更，请重新粘贴 API Key")

    base.textChanged.connect(update)


def _paste_row(panel, field: str) -> QHBoxLayout:
    edit = getattr(panel, field)
    button = QPushButton("粘贴")
    button.setAccessibleName("粘贴 API Key" if field.endswith("_key") else "粘贴接口地址")
    setattr(panel, field + "_paste", button)

    def paste() -> None:
        if edit.isEnabled():
            edit.setFocus()
            edit.selectAll()
            edit.paste()

    button.clicked.connect(paste)
    row = QHBoxLayout()
    row.addWidget(edit, 1)
    row.addWidget(button)
    return row


def _codex_model_field(panel):
    """刷新列表时保留 text_model 内已选或正在输入的 ID。"""
    panel.codex_model = picker = ComboBox()
    panel.codex_refresh = refresh = QPushButton("刷新模型")
    panel.codex_status = status = QLabel()
    status.setTextFormat(Qt.TextFormat.PlainText)
    status.setWordWrap(True)
    row = QHBoxLayout()
    row.addWidget(picker, 1)
    row.addWidget(refresh)
    field = QVBoxLayout()
    field.addLayout(row)
    field.addWidget(panel.text_model)
    field.addWidget(status)

    catalog = {}

    def update_efforts(current=None) -> None:
        model = catalog.get(panel.text_model.text().strip())
        panel._fill_thinking(
            panel.text_thinking,
            current or panel.text_thinking.currentData(),
            codex=panel.text_provider.currentData() == "codex_cli",
            model=model,
        )

    def select_model() -> None:
        value = picker.currentData()
        manual = value == "__custom__"
        panel.text_model.setVisible(manual)
        if manual:
            panel.text_model.setFocus()
            panel.text_model.selectAll()
        else:
            panel.text_model.setText(value or "")
        update_efforts()

    def render(models, effort=None) -> None:
        nonlocal catalog
        catalog = {item["id"]: item for item in models}
        model = panel.text_model.text().strip()
        manual = not model and picker.currentData() == "__custom__"
        picker.blockSignals(True)
        try:
            picker.clear()
            picker.addItem("使用 Codex 默认模型", "")
            for item in models:
                name, slug = item["name"], item["id"]
                picker.addItem(f"{name} · {slug}" if name != slug else slug, slug)
            picker.addItem("手动填写模型 ID…", "__custom__")
            index = picker.findData(model)
            picker.setCurrentIndex(picker.count() - 1 if manual or index < 0 else index)
        finally:
            picker.blockSignals(False)
        panel.text_model.setVisible(picker.currentData() == "__custom__")
        update_efforts(effort)

    def completed(result) -> None:
        refresh.setEnabled(True)
        if panel.text_provider.currentData() == "codex_cli":
            status.setText(result["message"])
            render(result["models"])

    def load() -> None:
        if not refresh.isEnabled():
            return
        refresh.setEnabled(False)
        status.setText("正在读取本机 Codex 模型…")
        panel._jobs.submit(
            discover_codex_models,
            completed,
            lambda _: completed({"models": [], "message": "无法读取模型，仍可使用默认模型或手动填写。"}),
        )

    def display(effort) -> None:
        codex = panel.text_provider.currentData() == "codex_cli"
        for widget in (picker, refresh, status):
            widget.setVisible(codex)
        panel.text_model.setVisible(not codex)
        panel.text_model.setPlaceholderText("填写模型 ID，留空使用默认模型" if codex else "")
        if codex:
            render([], effort)
            load()
        else:
            update_efforts(effort)

    panel.text_model.textEdited.connect(lambda: update_efforts())
    picker.currentIndexChanged.connect(select_model)
    refresh.clicked.connect(load)
    return field, display


def _build_settings_models(panel) -> QWidget:
    page = QWidget()
    lay = QVBoxLayout(page)
    lay.setContentsMargins(0, 4, 8, 8)
    lay.setSpacing(12)

    cli_avail = detect_cli_subscriptions()

    c1, l1 = make_card()
    h1 = QHBoxLayout()
    t1 = QLabel("文本模型（面试回答 / 复盘 / 跨场问答）")
    t1.setObjectName("sectionTitle")
    panel.text_test_btn = QPushButton("测试连接")
    panel.text_test_btn.clicked.connect(lambda: panel._test_connection("text"))
    h1.addWidget(t1, 1)
    h1.addWidget(panel.text_test_btn)
    l1.addLayout(h1)

    f1 = QFormLayout()
    f1.setSpacing(8)
    panel.text_provider = ComboBox()
    panel.text_provider.addItem("OpenAI 兼容接口（API Key）", "openai_compatible")
    panel.text_provider.addItem(
        f"本地 Ollama（免 Key{' · 已检测到' if cli_avail['ollama'] else ''}）", "ollama"
    )
    panel.text_provider.addItem(
        f"Claude 订阅 CLI（免 Key Beta{' · 已检测到' if cli_avail['claude_cli'] else ''}）",
        "claude_cli",
    )
    panel.text_provider.addItem(
        f"ChatGPT Codex CLI（免 Key Beta{' · 已检测到' if cli_avail['codex_cli'] else ''}）",
        "codex_cli",
    )
    p_idx = panel.text_provider.findData(panel._config["text_api"].get("provider", "openai_compatible"))
    panel.text_provider.setCurrentIndex(max(0, p_idx))
    panel.text_base = QLineEdit(panel._config["text_api"]["base_url"])
    panel.text_key = panel._secret_edit(panel._config["text_api"]["api_key"])
    panel.text_model = QLineEdit(panel._config["text_api"]["model"])
    panel.text_thinking = panel._thinking_combo(panel._config["text_api"].get("thinking_effort", "off"))
    panel.text_temp = panel._temp_spin(panel._config["text_api"].get("temperature", 0.4))
    panel.text_target = QLabel()
    panel.text_target.setTextFormat(Qt.TextFormat.PlainText)
    panel.text_target.setWordWrap(True)

    model_field, display_model = _codex_model_field(panel)
    text_base_row = _paste_row(panel, "text_base")
    text_key_row = _paste_row(panel, "text_key")
    codex_draft = ("", "off")

    def show_target() -> None:
        provider = panel.text_provider.currentData()
        cli = provider in ("claude_cli", "codex_cli")
        panel.text_base.setEnabled(not cli)
        panel.text_base_paste.setEnabled(not cli)
        panel.text_key.setEnabled(provider == "openai_compatible")
        panel.text_key_paste.setEnabled(panel.text_key.isEnabled())
        panel.text_thinking.setEnabled(provider != "claude_cli")
        panel.text_temp.setEnabled(not cli)
        if cli:
            target = f"本机 {provider.split('_')[0]} CLI，使用已登录的订阅账号，无需 API Key。测试通过后请保存设置。"
        elif provider == "ollama":
            address = panel.text_base.text().strip()
            target = (
                f"{address}（仅接受本机回环地址）"
                if is_loopback_url(address)
                else "仅接受本机回环地址，当前设置将使用 http://localhost:11434/v1"
            )
        else:
            target = panel.text_base.text() or "请填写接口地址"
        panel.text_target.setText(target)

    def show_provider(effort) -> None:
        show_target()
        display_model(effort)
        f1.setRowVisible(panel.text_thinking, panel.text_thinking.isEnabled())
        for row in (text_base_row, panel.text_temp):
            f1.setRowVisible(row, panel.text_base.isEnabled())
        f1.setRowVisible(text_key_row, panel.text_key.isEnabled())

    def change_provider() -> None:
        nonlocal codex_draft
        if not panel.codex_model.isHidden():
            codex_draft = (panel.text_model.text().strip(), panel.text_thinking.currentData())
        provider = panel.text_provider.currentData()
        defaults = DEFAULT_CONFIG["text_api"] if provider == "openai_compatible" else {}
        if provider == "ollama":
            defaults = {"base_url": "http://localhost:11434/v1", "model": "llama3.2"}
        elif provider == "codex_cli":
            defaults = {"model": codex_draft[0], "thinking_effort": codex_draft[1]}
        panel.text_key.clear()
        panel.text_base.setText(defaults.get("base_url", ""))
        panel.text_model.setText(defaults.get("model", ""))
        show_provider(defaults.get("thinking_effort", "off"))

    panel.text_provider.currentIndexChanged.connect(change_provider)
    panel.text_base.textChanged.connect(show_target)
    _protect_api_key(panel.text_base, panel.text_key)
    if panel.text_provider.currentData() != "openai_compatible":
        panel.text_key.clear()
    f1.addRow("接入方式", panel.text_provider)
    f1.addRow("请求目标", panel.text_target)
    f1.addRow("Base URL", text_base_row)
    f1.addRow("API Key", text_key_row)
    f1.addRow("模型名称", model_field)
    f1.addRow("思考深度", panel.text_thinking)
    f1.addRow("温度", panel.text_temp)
    show_provider(panel._config["text_api"].get("thinking_effort", "off"))
    l1.addLayout(f1)
    lay.addWidget(c1)

    c2, l2 = make_card()
    h2 = QHBoxLayout()
    t2 = QLabel("视觉模型（笔试截图识题）")
    t2.setObjectName("sectionTitle")
    panel.vision_test_btn = QPushButton("测试连接")
    panel.vision_test_btn.clicked.connect(lambda: panel._test_connection("vision"))
    h2.addWidget(t2, 1)
    h2.addWidget(panel.vision_test_btn)
    l2.addLayout(h2)

    f2 = QFormLayout()
    f2.setSpacing(8)
    panel.vision_base = QLineEdit(panel._config["vision_api"]["base_url"])
    panel.vision_key = panel._secret_edit(panel._config["vision_api"]["api_key"])
    _protect_api_key(panel.vision_base, panel.vision_key)
    panel.vision_model = QLineEdit(panel._config["vision_api"]["model"])
    panel.vision_thinking = panel._thinking_combo(
        panel._config["vision_api"].get("thinking_effort", "off")
    )
    panel.vision_temp = panel._temp_spin(panel._config["vision_api"].get("temperature", 0.2))
    f2.addRow("Base URL", _paste_row(panel, "vision_base"))
    f2.addRow("API Key", _paste_row(panel, "vision_key"))
    f2.addRow("模型名称", panel.vision_model)
    f2.addRow("思考深度", panel.vision_thinking)
    f2.addRow("温度", panel.vision_temp)
    l2.addLayout(f2)
    lay.addWidget(c2)

    c3, l3 = make_card()
    t3 = QLabel("语音转写引擎（默认本地 sherpa-onnx，无需 API）")
    t3.setObjectName("sectionTitle")
    l3.addWidget(t3)
    f3 = QFormLayout()
    f3.setSpacing(8)
    panel.stream_model = ComboBox()
    panel._populate_stream_models()
    local_cfg = panel._config.get("asr_local", {})
    panel.local_asr = CheckBox("流式识别不可用时，使用本地 Whisper 备用（需安装）")
    panel.local_asr.setChecked(bool(local_cfg.get("enabled", False)))
    panel.local_asr_model = ComboBox()
    for label, value in (
        ("base（快）", "base"),
        ("small（推荐）", "small"),
        ("medium（更准）", "medium"),
    ):
        panel.local_asr_model.addItem(label, value)
    panel.local_asr_model.setCurrentIndex(
        max(0, panel.local_asr_model.findData(local_cfg.get("model", "small")))
    )
    panel.asr_base = QLineEdit(panel._config["asr_api"]["base_url"])
    panel.asr_key = panel._secret_edit(panel._config["asr_api"]["api_key"])
    _protect_api_key(panel.asr_base, panel.asr_key)
    panel.asr_model = QLineEdit(panel._config["asr_api"]["model"])
    panel.asr_language = QLineEdit(panel._config["asr_api"]["language"])
    f3.addRow("本地流式模型", panel.stream_model)
    f3.addRow("", panel.local_asr)
    notice = QLabel("关闭本地备用并填写云端 Key 后，流式识别不可用时会向该云端接口上传音频。")
    notice.setWordWrap(True)
    f3.addRow(notice)
    f3.addRow("Whisper 模型", panel.local_asr_model)
    f3.addRow("云端 Base URL", _paste_row(panel, "asr_base"))
    f3.addRow("云端 API Key", _paste_row(panel, "asr_key"))
    f3.addRow("云端模型", panel.asr_model)
    f3.addRow("识别语言", panel.asr_language)
    l3.addLayout(f3)
    lay.addWidget(c3)

    for form in (f1, f2, f3):
        form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
        form.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapLongRows)
    lay.addStretch(1)
    return page


def _build_settings_hotkeys(panel) -> QWidget:
    page = QWidget()
    lay = QVBoxLayout(page)
    lay.setContentsMargins(0, 4, 8, 8)
    lay.setSpacing(12)

    card, cl = make_card()
    top = QHBoxLayout()
    t = QLabel("全局快捷键（支持键盘组合或鼠标中键 / 侧键）")
    t.setObjectName("sectionTitle")
    t.setWordWrap(True)
    reset_btn = QPushButton("恢复默认")
    reset_btn.setObjectName("ghostBtn")
    reset_btn.clicked.connect(panel._reset_hotkeys)
    top.addWidget(t, 1)
    if platform_mac.IS_MAC:
        inp_btn = QPushButton("输入监控权限")
        inp_btn.setObjectName("ghostBtn")
        inp_btn.clicked.connect(platform_mac.open_input_monitoring_settings)
        top.addWidget(inp_btn)
    top.addWidget(reset_btn)
    cl.addLayout(top)

    form = QFormLayout()
    form.setSpacing(10)
    panel.hotkey_edits: Dict[str, QLineEdit] = {}
    hotkeys_cfg = panel._config.get("hotkeys") or {}
    for key_name, label_text in (
        ("screenshot", "截图答题"),
        ("add_shot", "追加截图"),
        ("submit_shots", "提交暂存"),
        ("toggle_overlay", "显示 / 隐藏悬浮窗"),
        ("toggle_listen", "开始 / 停止监听"),
        ("answer_now", "立即回答"),
        ("quit", "退出程序"),
    ):
        rw = QWidget()
        rw.setObjectName("controlRow")
        rl = QHBoxLayout(rw)
        rl.setContentsMargins(0, 0, 0, 0)
        rl.setSpacing(8)
        edit = QLineEdit(str(hotkeys_cfg.get(key_name) or ""))
        edit.setPlaceholderText("例如 ctrl+alt+s、mouse_middle 或 f8")
        rec = QPushButton("录制")
        rec.clicked.connect(
            lambda _=False, k=key_name, lbl=label_text: panel._record_hotkey(k, lbl)
        )
        rl.addWidget(edit, 1)
        rl.addWidget(rec)
        panel.hotkey_edits[key_name] = edit
        form.addRow(label_text, rw)
    form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
    cl.addLayout(form)
    lay.addWidget(card)
    lay.addStretch(1)
    return page


def _build_settings_appearance(panel) -> QWidget:
    page = QWidget()
    lay = QVBoxLayout(page)
    lay.setContentsMargins(0, 4, 8, 8)
    lay.setSpacing(12)

    c1, l1 = make_card()
    t1 = QLabel("防共享与悬浮窗外观")
    t1.setObjectName("sectionTitle")
    l1.addWidget(t1)
    f1 = QFormLayout()
    f1.setSpacing(10)

    panel.stealth_check = CheckBox("防共享（保留本机显示和操作）")
    panel.stealth_check.toggled.connect(panel._on_stealth_changed)
    panel.capture_status_label = QLabel()
    panel.capture_status_label.setTextFormat(Qt.TextFormat.PlainText)
    panel.capture_status_label.setWordWrap(True)
    panel.share_btn = QPushButton("收起本机窗口")
    panel.share_btn.clicked.connect(panel.hide_for_sharing_requested.emit)
    sharing_note = QLabel(
        "仅收起本机窗口，不改变防共享设置。监听和手机连接继续运行。"
        "可从菜单栏或系统托盘恢复控制台。"
    )
    sharing_note.setWordWrap(True)
    panel.hide_dock_check = CheckBox("收起期间同时隐藏 Dock 图标")
    panel.hide_dock_check.setEnabled(platform_mac.IS_MAC)
    panel.hide_dock_check.setChecked(
        bool((panel._config.get("ui") or {}).get("hide_dock_in_stealth", False))
    )

    op_w = QWidget()
    op_w.setObjectName("controlRow")
    op_l = QHBoxLayout(op_w)
    op_l.setContentsMargins(0, 0, 0, 0)
    panel.opacity_slider = QSlider(Qt.Horizontal)
    panel.opacity_slider.setRange(50, 100)
    op_val = int(float(panel._config["ui"]["opacity"]) * 100)
    panel.opacity_slider.setValue(op_val)
    panel.opacity_label = QLabel(f"{op_val}%")
    panel.opacity_label.setMinimumWidth(42)
    panel.opacity_slider.valueChanged.connect(lambda v: panel.opacity_label.setText(f"{v}%"))
    op_l.addWidget(panel.opacity_slider, 1)
    op_l.addWidget(panel.opacity_label)

    panel.font_size = QSpinBox()
    panel.font_size.setRange(10, 28)
    panel.font_size.setSuffix(" pt")
    panel.font_size.setValue(int(panel._config["ui"]["font_size"]))

    f1.addRow("屏幕共享", panel.stealth_check)
    f1.addRow("", panel.capture_status_label)
    f1.addRow("本机显示", panel.share_btn)
    f1.addRow("", sharing_note)
    f1.addRow("", panel.hide_dock_check)
    f1.addRow("悬浮窗不透明度", op_w)
    f1.addRow("悬浮窗字号", panel.font_size)
    if platform_mac.IS_MAC:
        perm_btn = QPushButton("打开 macOS 屏幕录制设置")
        perm_btn.clicked.connect(platform_mac.open_screen_settings)
        f1.addRow("系统权限", perm_btn)
    l1.addLayout(f1)
    lay.addWidget(c1)

    c2, l2 = make_card()
    t2 = QLabel("音频与自动回答高级参数")
    t2.setObjectName("sectionTitle")
    l2.addWidget(t2)
    f2 = QFormLayout()
    f2.setSpacing(10)

    panel.audio_source = ComboBox()
    panel.audio_source.addItem("系统声音（回环）", "loopback")
    panel.audio_source.addItem("麦克风（自测练习）", "microphone")
    panel.audio_source.setCurrentIndex(
        max(0, panel.audio_source.findData(panel._config["audio"]["source"]))
    )
    panel.audio_source.currentIndexChanged.connect(panel._on_source_changed)

    panel.auto_detect_meetings = CheckBox("自动检测腾讯会议 / 飞书 / Zoom 等会议启动")
    panel.auto_detect_meetings.setEnabled(platform_mac.IS_MAC)
    panel.auto_detect_meetings.setChecked(
        bool((panel._config.get("audio") or {}).get("auto_detect_meetings", True))
    )
    panel.auto_answer = CheckBox("转写后自动生成回答")
    panel.auto_answer.setChecked(bool(panel._config["answer"]["auto"]))
    panel.auto_answer.toggled.connect(panel._set_auto)

    panel.chunk_seconds = QDoubleSpinBox()
    panel.chunk_seconds.setRange(1.0, 15.0)
    panel.chunk_seconds.setSingleStep(0.5)
    panel.chunk_seconds.setValue(float(panel._config["audio"]["chunk_seconds"]))

    panel.silence_rms = QDoubleSpinBox()
    panel.silence_rms.setRange(0.0, 0.1)
    panel.silence_rms.setDecimals(4)
    panel.silence_rms.setSingleStep(0.001)
    panel.silence_rms.setValue(float(panel._config["audio"]["silence_rms"]))

    panel.debounce_seconds = QDoubleSpinBox()
    panel.debounce_seconds.setRange(0.3, 10.0)
    panel.debounce_seconds.setSingleStep(0.1)
    panel.debounce_seconds.setValue(float(panel._config["answer"]["debounce_seconds"]))

    panel.min_new_chars = QSpinBox()
    panel.min_new_chars.setRange(2, 200)
    panel.min_new_chars.setValue(int(panel._config["answer"]["min_new_chars"]))

    f2.addRow("主声音来源", panel.audio_source)
    f2.addRow("", panel.auto_detect_meetings)
    f2.addRow("", panel.auto_answer)
    f2.addRow("分段秒数", panel.chunk_seconds)
    f2.addRow("静音阈值", panel.silence_rms)
    f2.addRow("回答防抖（秒）", panel.debounce_seconds)
    f2.addRow("最少新增字数", panel.min_new_chars)
    l2.addLayout(f2)
    lay.addWidget(c2)

    for form in (f1, f2):
        form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
    lay.addStretch(1)
    return page


def _build_settings_prompts(panel) -> QWidget:
    page = QWidget()
    lay = QVBoxLayout(page)
    lay.setContentsMargins(0, 4, 8, 8)
    lay.setSpacing(12)

    card, cl = make_card()
    top = QHBoxLayout()
    t = QLabel("自定义 AI 系统提示词")
    t.setObjectName("sectionTitle")
    reset_btn = QPushButton("恢复默认提示词")
    reset_btn.setObjectName("ghostBtn")
    reset_btn.clicked.connect(panel._reset_prompts)
    top.addWidget(t, 1)
    top.addWidget(reset_btn)
    cl.addLayout(top)

    cl.addWidget(QLabel("面试实时回答提示词"))
    panel.interview_prompt = QPlainTextEdit(panel._config["prompts"]["interview"])
    panel.interview_prompt.setMinimumHeight(180)
    cl.addWidget(panel.interview_prompt, 1)

    cl.addWidget(QLabel("笔试截图识题提示词"))
    panel.exam_prompt = QPlainTextEdit(panel._config["prompts"]["exam"])
    panel.exam_prompt.setMinimumHeight(150)
    cl.addWidget(panel.exam_prompt, 1)

    lay.addWidget(card, 1)
    return page
