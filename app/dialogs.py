from __future__ import annotations

import copy
import html
import json
from typing import Any, Dict, List, Optional

from PySide6.QtCore import QObject, QSignalBlocker, Qt, QThread, QThreadPool, Signal, Slot
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QFormLayout,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QSplitter,
    QStyledItemDelegate,
    QStyleOptionViewItem,
    QVBoxLayout,
    QWidget,
)

from .call_log import CALL_LOG
from .mcp_client import parse_server_spec, sensitive_key, split_command
from .mcp_context import MAX_BINDINGS_PER_SCOPE, validate_binding
from .platform_mac import enable_overlay_all_spaces
from .talking_points import TalkingPointsTracker
from .ui.icons import wave_mark
from .ui.theme import LIGHT_PALETTE, themed


class PanelJobs(QObject):
    """将本地耗时任务交给线程池，所有界面回调由面板所属线程执行。"""

    _completed = Signal(object, object)

    def __init__(self, parent: QObject) -> None:
        super().__init__(parent)
        self._closed = False
        self._pool = QThreadPool(self)
        self._pool.setMaxThreadCount(2)
        self._completed.connect(self._deliver, Qt.ConnectionType.QueuedConnection)

    @Slot(object, object)
    def _deliver(self, callback, result) -> None:
        if not self._closed:
            callback(result)

    def close(self) -> None:
        self._closed = True
        self._pool.clear()

    def has_pending(self) -> bool:
        return self._pool.activeThreadCount() > 0

    def _message(self, show, parent, title, message) -> None:
        # 不丢弃任务结果或清理回调，只拦截后台弹窗，避免收起后泄露内容。
        if self._closed:
            return
        panel = self.parent()
        if getattr(panel, "sharing_hidden", False):
            panel.set_status(f"{title}（窗口收起期间未弹窗）")
            return
        show(parent, title, message)

    def information(self, parent, title, message) -> None:
        self._message(QMessageBox.information, parent, title, message)

    def warning(self, parent, title, message) -> None:
        self._message(QMessageBox.warning, parent, title, message)

    def connect_result(self, signal, callback) -> None:
        """统一由面板线程接收工作线程的结果，关闭后不再弹窗或启动下一步任务。"""
        signal.connect(lambda value: self._completed.emit(callback, value))

    def submit(self, work, done, failed) -> None:
        if self._closed:
            return

        def run() -> None:
            try:
                result, callback = work(), done
            except Exception as exc:
                result, callback = str(exc), failed
            if not self._closed:
                try:
                    self._completed.emit(callback, result)
                except RuntimeError:
                    # 面板已销毁。
                    return

        self._pool.start(run)


class CallLogDialog(QDialog):
    """查看最近调用的统计和本次运行保留的内容片段。"""

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("AI Call Log · 调用日志")
        self.resize(920, 620)
        self._entries: List[Dict[str, Any]] = []

        root = QVBoxLayout(self)
        root.setContentsMargins(14, 12, 14, 12)
        root.setSpacing(10)

        top = QHBoxLayout()
        self.summary_label = QLabel("最近 AI 调用记录")
        refresh_btn = QPushButton("刷新")
        refresh_btn.clicked.connect(self.reload)
        clear_btn = QPushButton("清空日志")
        clear_btn.clicked.connect(self._clear)
        top.addWidget(self.summary_label, 1)
        top.addWidget(refresh_btn)
        top.addWidget(clear_btn)
        root.addLayout(top)

        splitter = QSplitter(Qt.Orientation.Horizontal)
        self.list_widget = QListWidget()
        self.list_widget.currentRowChanged.connect(self._on_select)
        splitter.addWidget(self.list_widget)

        detail_box = QWidget()
        detail_layout = QVBoxLayout(detail_box)
        detail_layout.setContentsMargins(6, 0, 0, 0)
        self.meta_label = QLabel("选择左侧一条记录查看详情")
        self.meta_label.setWordWrap(True)
        self.meta_label.setTextFormat(Qt.TextFormat.PlainText)
        detail_layout.addWidget(self.meta_label)

        detail_layout.addWidget(QLabel("本次运行的提示词片段（历史记录仅含统计）"))
        self.prompt_view = QPlainTextEdit()
        self.prompt_view.setReadOnly(True)
        detail_layout.addWidget(self.prompt_view, 1)

        detail_layout.addWidget(QLabel("本次运行的回复片段或错误"))
        self.resp_view = QPlainTextEdit()
        self.resp_view.setReadOnly(True)
        detail_layout.addWidget(self.resp_view, 1)

        splitter.addWidget(detail_box)
        splitter.setStretchFactor(0, 2)
        splitter.setStretchFactor(1, 3)
        root.addWidget(splitter, 1)

        self.reload()

    def reload(self) -> None:
        self._entries = CALL_LOG.list_entries(200)
        self.list_widget.clear()
        self.meta_label.clear()
        self.prompt_view.clear()
        self.resp_view.clear()
        total_tok = 0
        for e in self._entries:
            pt = int(e.get("prompt_tokens") or 0)
            ct = int(e.get("completion_tokens") or 0)
            total_tok += pt + ct
            status = "失败" if e.get("error") else f"{e.get('latency_ms', 0)}ms"
            label = (
                f"[{e.get('ts', '')[-8:]}] {e.get('kind', '')} · "
                f"{e.get('model', '')} · {status} · {pt}+{ct} tok"
            )
            item = QListWidgetItem(label)
            if e.get("error"):
                item.setForeground(QColor(LIGHT_PALETTE["danger"]))
            self.list_widget.addItem(item)
        self.summary_label.setText(f"最近 {len(self._entries)} 条调用记录 · 合计约 {total_tok:,} tokens")
        if self._entries:
            self.list_widget.setCurrentRow(0)

    def _on_select(self, row: int) -> None:
        if row < 0 or row >= len(self._entries):
            return
        e = self._entries[row]
        err = f" | 错误：{e['error']}" if e.get("error") else ""
        self.meta_label.setText(
            f"时间：{e.get('ts')} | 提供方：{e.get('provider')} | 模型：{e.get('model')} | "
            f"思考深度：{e.get('thinking', 'off')} | 首字：{e.get('first_token_ms', 0)}ms | "
            f"总耗时：{e.get('latency_ms', 0)}ms | Tokens：{e.get('prompt_tokens', 0)} + {e.get('completion_tokens', 0)}{err}"
        )
        self.prompt_view.setPlainText(str(e.get("prompt") or ""))
        self.resp_view.setPlainText(str(e.get("response") or e.get("error") or ""))

    def _clear(self) -> None:
        if (
            QMessageBox.question(self, "清空调用日志", "确认清空当前调用统计和本次运行的提示词及回复片段？")
            != QMessageBox.StandardButton.Yes
        ):
            return
        CALL_LOG.clear()
        self.reload()


class _PointDelegate(QStyledItemDelegate):
    def sizeHint(self, option, index):  # noqa: N802
        # Qt 计算换行高度时未扣除条目内边距和勾选框，窄窗口会截断末行。
        option = QStyleOptionViewItem(option)
        option.rect.setWidth(max(30, self.parent().viewport().width() - 30))
        return super().sizeHint(option, index)


class TalkingPointsWindow(QWidget):
    """独立置顶语音跟随提词卡：自动滚动并勾选已讲要点。"""

    point_toggled = Signal(int, bool)
    progress_changed = Signal(int, int)

    def __init__(self, tracker: TalkingPointsTracker) -> None:
        super().__init__(None, Qt.Tool | Qt.WindowStaysOnTopHint)
        self.setWindowTitle("offercoming · 语音跟随提词卡")
        self.setMinimumSize(280, 200)
        self.resize(380, 420)
        self._tracker = tracker
        self._syncing = False

        root = QVBoxLayout(self)
        root.setContentsMargins(12, 12, 12, 12)
        root.setSpacing(10)

        head = QHBoxLayout()
        head.setSpacing(8)
        mark = QLabel()
        mark.setPixmap(wave_mark(28))
        head.addWidget(mark)
        self.progress_label = QLabel()
        self.progress_label.setObjectName("pointsTitle")
        reset_btn = QPushButton("重置进度")
        reset_btn.clicked.connect(self._reset)
        head.addWidget(self.progress_label, 1)
        head.addWidget(reset_btn)
        root.addLayout(head)

        self.progress_bar = QProgressBar()
        self.progress_bar.setTextVisible(False)
        self.progress_bar.setAccessibleName("已讲要点进度")
        self.progress_bar.setFixedHeight(6)
        root.addWidget(self.progress_bar)

        self.list_widget = QListWidget()
        self.list_widget.setItemDelegate(_PointDelegate(self.list_widget))
        self.list_widget.setWordWrap(True)
        self.list_widget.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.list_widget.setResizeMode(QListWidget.ResizeMode.Adjust)
        self.list_widget.setSpacing(2)
        self.list_widget.itemChanged.connect(self._on_item_changed)
        root.addWidget(self.list_widget, 1)
        self.empty_label = QLabel("在「资料与提词」中填写要点，每行一条，保存后即可在这里查看。")
        self.empty_label.setWordWrap(True)
        self.empty_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        root.addWidget(self.empty_label, 1)

        self.setStyleSheet(themed("""
            QWidget { background: $canvas; color: $text; font-size: 13px; }
            QLabel#pointsTitle { font-weight: 700; font-size: 14px; }
            QProgressBar { border: none; background: $border; border-radius: 3px; }
            QProgressBar::chunk { border-radius: 3px; background: $primary; }
            QListWidget {
                background: $surface;
                border: 1px solid $border;
                border-radius: 12px;
                padding: 5px;
                font-size: 14px;
                outline: none;
            }
            QListWidget::item { padding: 10px 8px; border-radius: 8px; }
            QListWidget::item:hover { background: $canvas; }
            QListWidget::item:selected { background: $selected; color: $primary_press; }
            QPushButton {
                background: $surface; border: 1px solid $border_strong;
                color: $text_secondary; border-radius: 8px; padding: 6px 10px; font-weight: 500;
            }
            QPushButton:hover { background: $surface_2; }
            QPushButton:focus { border-color: $warm; }
        """))
        self.refresh()

    def show_card(self) -> None:
        self.show()
        enable_overlay_all_spaces(self)
        self.raise_()

    def refresh(self) -> None:
        self._syncing = True
        self.list_widget.clear()
        for p in self._tracker.points:
            item = QListWidgetItem(p.text)
            item.setToolTip(html.escape(p.text))
            item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            item.setCheckState(Qt.CheckState.Checked if p.done else Qt.CheckState.Unchecked)
            if p.done:
                item.setForeground(QColor(LIGHT_PALETTE["text_muted"]))
            elif p.index == self._tracker.active_index:
                font = item.font()
                font.setBold(True)
                item.setFont(font)
            self.list_widget.addItem(item)
        done, total = self._tracker.progress()
        self.progress_label.setText(f"提词卡   {done} / {total}")
        self.progress_bar.setRange(0, max(1, total))
        self.progress_bar.setValue(done)
        self.empty_label.setVisible(total == 0)
        self.list_widget.setVisible(total > 0)
        if done < total and 0 <= self._tracker.active_index < self.list_widget.count():
            self.list_widget.setCurrentRow(self._tracker.active_index)
            self.list_widget.scrollToItem(self.list_widget.item(self._tracker.active_index))
        self._syncing = False
        self.progress_changed.emit(done, total)

    def _on_item_changed(self, item: QListWidgetItem) -> None:
        if self._syncing:
            return
        row = self.list_widget.row(item)
        done = item.checkState() == Qt.CheckState.Checked
        self._tracker.set_done(row, done)
        self.point_toggled.emit(row, done)
        self.refresh()

    def _reset(self) -> None:
        self._tracker.reset_progress()
        self.refresh()


class _MCPWorker(QThread):
    done = Signal(str)
    failed = Signal(str)

    def __init__(self, entry: dict, action: str, tool_name: str = "", args: Optional[dict] = None) -> None:
        super().__init__()
        self.entry = copy.deepcopy(entry)
        self._action = action
        self._tool_name = tool_name
        self._args = copy.deepcopy(args or {})
        self.tools: Optional[Dict[str, dict]] = None

    def run(self) -> None:
        try:
            client = parse_server_spec(self.entry)
            if self._action == "list":
                tools = {}
                for schema in client.list_tools():
                    name = schema.get("name")
                    if not isinstance(name, str) or not name.strip() or name in tools:
                        raise ValueError("工具名称缺失或重复，请检查该服务。")
                    tools[name] = schema
                self.tools = tools
                self.done.emit(f"共发现 {len(tools)} 个工具。选择工具查看参数与授权状态。")
            else:
                self.done.emit(
                    client.call_tool(self._tool_name, self._args) or "调用成功，未返回可显示的文字。"
                )
        except Exception as exc:
            self.failed.emit(str(exc))


_SCOPE_NAMES = {"interview": "面试", "review": "复盘"}


def _bindings(entry: dict) -> List[dict]:
    rows = entry.get("bindings")
    return [item for item in rows if isinstance(item, dict)] if isinstance(rows, list) else []


def _scopes(binding: dict) -> List[str]:
    scopes = binding.get("scopes")
    return scopes if isinstance(scopes, list) else []


def _program_name(entry: dict) -> str:
    """展示可执行程序，不在列表或授权提示中回显历史命令参数及环境变量。"""
    command = str(entry.get("command") or "").strip()
    try:
        program = command if isinstance(entry.get("args"), list) else split_command(command)[0]
    except (ValueError, IndexError):
        return "命令无效"
    if "=" in program or "://" in program:
        return "请核对启动命令"
    return program


def _scope_counts(servers: List[dict]) -> Dict[str, int]:
    counts = dict.fromkeys(_SCOPE_NAMES, 0)
    for entry in servers:
        if not isinstance(entry, dict) or entry.get("enabled", True) is not True:
            continue
        for binding in _bindings(entry):
            for scope in counts:
                if scope in _scopes(binding):
                    counts[scope] += 1
    return counts


def _read_only_hint(tool: dict) -> Optional[bool]:
    hints = tool.get("annotations") or {}
    if not isinstance(hints, dict) or hints.get("destructiveHint", False) is not False:
        return False
    if "readOnlyHint" not in hints:
        return None
    return hints["readOnlyHint"] is True


def _json_arguments(raw: str) -> dict:
    try:
        parsed = json.loads(raw.strip() or "{}")
        json.dumps(parsed, allow_nan=False)
    except (ValueError, RecursionError):
        raise ValueError("请输入有效的 JSON 对象，不能包含 NaN 或无穷数。") from None
    if not isinstance(parsed, dict):
        raise ValueError("参数必须是 JSON 对象。")
    pending = [parsed]
    while pending:
        item = pending.pop()
        if isinstance(item, dict):
            if any(sensitive_key(k) for k in item):
                raise ValueError("参数中不能填写密钥，请在服务端配置鉴权。")
            pending.extend(item.values())
        elif isinstance(item, list):
            pending.extend(item)
    return parsed


class MCPManagerDialog(QDialog):
    """手动探测与调用本地服务。自动检索逐工具授权，授权只跟随当前命令。"""

    servers_updated = Signal(list)

    def __init__(self, servers: List[Dict[str, Any]], parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("MCP 服务与工具授权")
        self.resize(880, 640)
        self._servers = copy.deepcopy(servers or [])
        self._worker: Optional[_MCPWorker] = None
        # 探测结果仅在本窗口存活。移除、回滚或修改服务时清理对应结果。
        self._catalog: Dict[int, Dict[str, dict]] = {}

        root = QVBoxLayout(self)
        tip = QLabel(
            "仅运行可信的本地命令。禁止在命令或参数中填写密钥。"
            "探测和手动调用不会授权自动检索。保存授权后，工具返回片段会发给选定模型。"
        )
        tip.setWordWrap(True)
        root.addWidget(tip)

        self.body = QSplitter(Qt.Orientation.Horizontal)
        self.body.setChildrenCollapsible(False)
        root.addWidget(self.body, 1)
        left = QWidget()
        services = QVBoxLayout(left)
        services.setContentsMargins(0, 0, 8, 0)
        services.addWidget(QLabel("本地服务"))
        self.list_widget = QListWidget()
        self.list_widget.currentRowChanged.connect(self._server_selected)
        services.addWidget(self.list_widget, 1)
        self.enabled_box = QCheckBox("启用所选服务")
        self.enabled_box.clicked.connect(self._toggle_enabled)
        services.addWidget(self.enabled_box)
        self.edit_btn = QPushButton("更换启动命令…")
        self.edit_btn.clicked.connect(self._edit_command)
        services.addWidget(self.edit_btn)
        row = QHBoxLayout()
        add_btn = QPushButton("添加服务")
        add_btn.clicked.connect(self._add_server)
        self.remove_btn = QPushButton("移除服务")
        self.remove_btn.clicked.connect(self._remove_server)
        row.addWidget(add_btn)
        row.addWidget(self.remove_btn)
        services.addLayout(row)
        self.body.addWidget(left)

        right = QWidget()
        tools = QVBoxLayout(right)
        tools.setContentsMargins(8, 0, 0, 0)
        head = QHBoxLayout()
        self.tool_combo = QComboBox()
        self.tool_combo.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
        )
        self.tool_combo.currentIndexChanged.connect(self._tool_selected)
        self.discover_btn = QPushButton("探测工具列表")
        self.discover_btn.clicked.connect(self._list_tools)
        self.manual_btn = QPushButton("手动调用…")
        self.manual_btn.clicked.connect(self._call_tool)
        head.addWidget(self.tool_combo, 1)
        head.addWidget(self.discover_btn)
        head.addWidget(self.manual_btn)
        tools.addLayout(head)
        self.schema_view = QPlainTextEdit()
        self.schema_view.setReadOnly(True)
        self.schema_view.setMinimumHeight(90)
        tools.addWidget(self.schema_view, 1)
        form = QFormLayout()
        form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
        self.query_combo = QComboBox()
        self.query_combo.setMinimumContentsLength(18)
        self.query_combo.setToolTip(
            "将本次提问或复盘片段填入所选文本字段，请勿在固定参数中重复填写该字段。"
        )
        self.query_combo.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
        )
        form.addRow("检索字段", self.query_combo)
        self.arguments_edit = QPlainTextEdit()
        self.arguments_edit.setFixedHeight(72)
        self.arguments_edit.setPlaceholderText('例如 {"limit": 4}。不要重复填写检索字段或填入密钥。')
        form.addRow("固定参数（JSON）", self.arguments_edit)
        tools.addLayout(form)
        actions = QHBoxLayout()
        self.interview_box = QCheckBox("用于面试问答")
        self.review_box = QCheckBox("用于会后复盘")
        self.bind_btn = QPushButton("保存授权")
        self.bind_btn.clicked.connect(self._save_binding)
        self.revoke_btn = QPushButton("撤销授权")
        self.revoke_btn.clicked.connect(self._revoke_binding)
        actions.addWidget(self.interview_box)
        actions.addWidget(self.review_box)
        actions.addStretch(1)
        actions.addWidget(self.bind_btn)
        actions.addWidget(self.revoke_btn)
        tools.addLayout(actions)
        self.capacity = QLabel()
        self.capacity.setWordWrap(True)
        tools.addWidget(self.capacity)
        self.body.addWidget(right)
        self.body.setSizes([225, 600])

        self.output = QPlainTextEdit()
        self.output.setReadOnly(True)
        self.output.setFixedHeight(91)
        self.output.setPlaceholderText("操作结果与手动调用输出")
        root.addWidget(self.output)
        bottom = QHBoxLayout()
        bottom.addWidget(QLabel("启停即时生效，停用保留授权。修改工具用途或参数后，请点「保存授权」。"), 1)
        close_btn = QPushButton("完成")
        close_btn.clicked.connect(self.accept)
        bottom.addWidget(close_btn)
        root.addLayout(bottom)
        self._refresh_list()

    def _current(self) -> Optional[dict]:
        row = self.list_widget.currentRow()
        entry = self._servers[row] if 0 <= row < len(self._servers) else None
        return entry if isinstance(entry, dict) else None

    def _refresh_list(self, row: int = 0, tool_name: str = "") -> None:
        with QSignalBlocker(self.list_widget):
            self.list_widget.clear()
            for entry in self._servers:
                if not isinstance(entry, dict):
                    self.list_widget.addItem("服务格式无效 · 可移除")
                    continue
                count = len(_bindings(entry))
                status = f"{count} 个授权" if count else "仅手动"
                if entry.get("enabled", True) is not True:
                    status = "已停用"
                self.list_widget.addItem(
                    f"{entry.get('name') or 'mcp'}  ·  {status}\n{_program_name(entry)}"
                )
            self.list_widget.setCurrentRow(min(max(row, 0), len(self._servers) - 1))
        counts = _scope_counts(self._servers)
        self.capacity.setText(
            "已启用的工具数    "
            + "    ".join(
                f"{name} {counts[k]}/{MAX_BINDINGS_PER_SCOPE}" for k, name in _SCOPE_NAMES.items()
            )
        )
        self._show_server(tool_name)

    @Slot()
    def _server_selected(self) -> None:
        self.output.clear()
        self._show_server()

    def _show_server(self, tool_name: str = "") -> None:
        current = self._current()
        exists = current is not None
        entry = current or {}
        enabled = exists and entry.get("enabled", True) is True
        self.enabled_box.setChecked(enabled)
        self.remove_btn.setEnabled(self.list_widget.currentRow() >= 0)
        for widget in (self.edit_btn, self.enabled_box):
            widget.setEnabled(exists)
        for widget in (self.discover_btn, self.manual_btn):
            widget.setEnabled(enabled)
        catalog = self._catalog.get(self.list_widget.currentRow(), {})
        grants = {b["tool"]: b for b in _bindings(entry) if isinstance(b.get("tool"), str)}
        # 没有连接服务也能看到并撤销先前授权。
        with QSignalBlocker(self.tool_combo):
            self.tool_combo.clear()
            for name in dict.fromkeys([*catalog, *grants]):
                scopes = _scopes(grants.get(name, {}))
                labels = [_SCOPE_NAMES[s] for s in _SCOPE_NAMES if s in scopes]
                if name not in catalog:
                    labels.append("未探测到")
                self.tool_combo.addItem(" · ".join([name, *labels]), name)
            self.tool_combo.setCurrentIndex(max(0, self.tool_combo.findData(tool_name)))
        self._tool_selected()

    @Slot()
    def _tool_selected(self) -> None:
        entry = self._current() or {}
        name = self.tool_combo.currentData()
        schema = self._catalog.get(self.list_widget.currentRow(), {}).get(name)
        binding = next((b for b in _bindings(entry) if b.get("tool") == name), {})
        self.revoke_btn.setEnabled(bool(binding))
        scopes = _scopes(binding)
        self.interview_box.setChecked("interview" in scopes)
        self.review_box.setChecked("review" in scopes)
        self.arguments_edit.setPlainText(
            json.dumps(binding.get("arguments", {}), ensure_ascii=False, indent=2)
        )
        self.query_combo.clear()
        self.query_combo.addItem("无（仅发送固定参数）", "")
        hint = _read_only_hint(schema or {})
        enabled = entry.get("enabled", True) is True
        can_bind = bool(schema) and enabled and hint is not False
        for widget in (
            self.query_combo,
            self.arguments_edit,
            self.interview_box,
            self.review_box,
            self.bind_btn,
        ):
            widget.setEnabled(can_bind)

        if schema:
            status = {
                True: "声明只读",
                False: "可能修改或删除数据，禁止自动调用",
                None: "未声明只读，需要单独确认",
            }[hint]
            input_schema = schema.get("inputSchema") or {}
            details = json.dumps(input_schema, ensure_ascii=False, indent=2)
            self.schema_view.setPlainText(
                f"{status}\n{schema.get('description') or ''}\n\n参数结构\n{details}"
            )
            properties = input_schema.get("properties") if isinstance(input_schema, dict) else None
            if isinstance(properties, dict):
                for key, spec in properties.items():
                    kind = spec.get("type") if isinstance(spec, dict) else None
                    if sensitive_key(key):
                        continue
                    if kind == "string" or isinstance(kind, list) and "string" in kind:
                        self.query_combo.addItem(str(key), key)
        else:
            text = "请先添加并选择可信的本地 MCP 服务。"
            if self._current() is not None:
                text = (
                    "请探测工具列表，再选择工具并查看参数结构。未探测到的旧授权仍可撤销。"
                    if enabled
                    else "服务已停用。可以撤销已有授权，启用后可重新探测。"
                )
            self.schema_view.setPlainText(text)
        key = binding.get("query_key") or ""
        if key and self.query_combo.findData(key) < 0:
            self.query_combo.addItem(f"{key}（未探测到）", key)
        self.query_combo.setCurrentIndex(self.query_combo.findData(key))

    def _commit(self, servers: List[dict], row: int, message: str, tool: str = "") -> None:
        # 面板同步保存，失败时通过 restore_servers 立即回退。发出信号后不得再覆盖回退状态。
        self._servers = servers
        self._refresh_list(row, tool)
        self.output.setPlainText(message)
        self.servers_updated.emit(copy.deepcopy(servers))

    def restore_servers(self, servers: List[Dict[str, Any]]) -> None:
        row = self.list_widget.currentRow()
        tool = self.tool_combo.currentData() or ""
        self._servers = copy.deepcopy(servers)
        self._catalog.clear()
        self._refresh_list(row, tool)
        self.output.setPlainText("保存失败，已恢复原服务及授权。")

    def _confirm(self, title: str, text: str) -> bool:
        return (
            QMessageBox.question(
                self,
                title,
                text,
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            == QMessageBox.StandardButton.Yes
        )

    def _check_limits(self, servers: List[dict]) -> bool:
        for key, count in _scope_counts(servers).items():
            if count > MAX_BINDINGS_PER_SCOPE:
                QMessageBox.warning(
                    self,
                    "授权数量超限",
                    f"{_SCOPE_NAMES[key]}最多启用 {MAX_BINDINGS_PER_SCOPE} 个工具。请先撤销授权或停用其他服务。",
                )
                return False
        return True

    def _confirm_grants(self, server: dict, grants: List[dict]) -> bool:
        name = html.escape(str(server.get("name") or "mcp"))
        program = html.escape(_program_name(server))
        lines = [f"允许以下工具在指定用途下自动调用本地服务「{name}」？", f"启动程序 {program}"]
        for grant in grants:
            scopes = _scopes(grant)
            uses = "、".join(v for k, v in _SCOPE_NAMES.items() if k in scopes)
            tool = html.escape(str(grant.get("tool") or ""))
            key = html.escape(str(grant.get("query_key") or ""))
            lines.append(f"\n{tool}（{uses}）")
            if not key:
                lines.append("仅发送固定参数，不传入提问或复盘片段。")
                continue
            if "interview" in scopes:
                lines.append(f"面试时把对方当前问题的末尾最多 600 字发送至字段 {key}。")
            if "review" in scopes:
                lines.append(
                    f"复盘时把会话问题和书签中的对方发言片段发送至字段 {key}，"
                    "缺少这些内容时取对方发言，合计最多 1200 字。"
                )
        lines.append("\n工具返回片段会发送至选定模型。请确认启动命令可信，禁止在命令或参数中填写密钥。")
        return self._confirm("确认自动检索范围", "\n".join(lines))

    def _can_resume(self, row: int, servers: List[dict]) -> bool:
        grants = _bindings(servers[row])
        if not grants:
            return True
        if not self._check_limits(servers):
            return False
        # 探测后已知声明不再匹配时，不恢复旧授权。运行时每次调用还会重新核对服务声明。
        catalog = self._catalog.get(row, {})
        for grant in grants:
            schema = catalog.get(str(grant.get("tool") or ""))
            if schema is None:
                continue
            try:
                validate_binding(grant, schema)
            except (ValueError, ImportError):
                QMessageBox.warning(self, "无法恢复旧授权", "工具声明与旧授权不匹配，请先撤销无效授权。")
                return False
        return self._confirm_grants(servers[row], grants)

    @Slot(bool)
    def _toggle_enabled(self, enabled: bool) -> None:
        row = self.list_widget.currentRow()
        if row < 0:
            return
        servers = copy.deepcopy(self._servers)
        servers[row]["enabled"] = enabled
        if enabled and not self._can_resume(row, servers):
            self.enabled_box.setChecked(False)
            return
        self._commit(
            servers,
            row,
            "已启用服务。" if enabled else "已停用服务，原授权已保留。",
            self.tool_combo.currentData() or "",
        )

    @Slot()
    def _save_binding(self) -> None:
        row = self.list_widget.currentRow()
        name = self.tool_combo.currentData()
        schema = self._catalog.get(row, {}).get(name)
        if not schema or not self.enabled_box.isChecked():
            return
        hint = _read_only_hint(schema)
        if hint is False:
            QMessageBox.warning(self, "不能授权", "该工具声明可能写入或删除数据，禁止自动调用。")
            return
        boxes = {"interview": self.interview_box, "review": self.review_box}
        try:
            grant = {
                "tool": name,
                "query_key": self.query_combo.currentData() or "",
                "arguments": _json_arguments(self.arguments_edit.toPlainText()),
                "scopes": [key for key, box in boxes.items() if box.isChecked()],
                # 仅用于校验草案。未声明只读时还需通过下方单独确认才可保存。
                "trust_unannotated": hint is None,
            }
            validate_binding(grant, schema)
        except ValueError as exc:
            QMessageBox.warning(self, "授权无效", str(exc))
            return
        except ImportError:
            QMessageBox.warning(self, "无法校验", "缺少 JSON Schema 校验组件，未授权自动调用。")
            return

        servers = copy.deepcopy(self._servers)
        server = servers[row]
        bindings = _bindings(server)
        existing = next((i for i, item in enumerate(bindings) if item.get("tool") == name), len(bindings))
        bindings = [item for item in bindings if item.get("tool") != name]
        bindings.insert(existing, grant)
        server["bindings"] = bindings
        if not self._check_limits(servers):
            return
        if hint is None and not self._confirm(
            "单独确认工具只读",
            f"服务「{html.escape(str(server.get('name') or 'mcp'))}」的工具「{html.escape(name)}」未声明只读。"
            "它可能修改数据。请先独立核实工具行为。是否已确认只读并信任该工具？",
        ):
            return
        if not self._confirm_grants(server, [grant]):
            return
        self._commit(servers, row, "工具授权已保存。", name)

    @Slot()
    def _revoke_binding(self) -> None:
        row = self.list_widget.currentRow()
        name = self.tool_combo.currentData()
        if row < 0 or not name:
            return
        if not self._confirm(
            "撤销工具授权", f"确认撤销「{html.escape(name)}」在此服务上的面试和复盘授权？"
        ):
            return
        servers = copy.deepcopy(self._servers)
        servers[row]["bindings"] = [b for b in _bindings(servers[row]) if b.get("tool") != name]
        self._commit(servers, row, "已撤销授权，不再自动调用此工具。", name)

    def _read_command(self) -> str:
        cmd, ok = QInputDialog.getText(
            self, "配置可信的本地服务", "填写完整启动命令和参数。禁止填写密钥，请在服务端配置鉴权。"
        )
        if not ok or not cmd.strip():
            return ""
        try:
            tokens = split_command(cmd)
            if not tokens or not tokens[0]:
                raise ValueError
        except ValueError:
            QMessageBox.warning(self, "命令无效", "请检查可执行文件名和参数的引号。")
            return ""
        if any(
            sensitive_key(part.partition("=")[0])
            for part in tokens[1:]
            if part.startswith("-") or "=" in part
        ):
            QMessageBox.warning(self, "命令含敏感字段", "禁止填写密钥，请在服务端配置鉴权。")
            return ""
        return cmd.strip()

    @Slot()
    def _add_server(self) -> None:
        name, ok = QInputDialog.getText(self, "添加 MCP 服务", "服务名称")
        if not ok or not name.strip():
            return
        cmd = self._read_command()
        if not cmd:
            return
        servers = copy.deepcopy(self._servers)
        servers.append({"name": name.strip(), "command": cmd, "enabled": True, "bindings": []})
        self._commit(servers, len(servers) - 1, "已添加服务。请探测工具列表，按需授权。")

    @Slot()
    def _edit_command(self) -> None:
        row = self.list_widget.currentRow()
        if row < 0:
            return
        cmd = self._read_command()
        if not cmd:
            return
        servers = copy.deepcopy(self._servers)
        server = servers[row]
        if isinstance(server.get("args"), list):
            parts = split_command(cmd)
            server.update(command=parts[0], args=parts[1:])
        else:
            server["command"] = cmd
        if server == self._servers[row]:
            return
        if not self._confirm(
            "更换启动命令",
            "更换命令会清除该服务全部工具授权，保留环境变量等其他服务配置。"
            "请确认新命令可信。要更换并重新探测授权吗？",
        ):
            return
        server["bindings"] = []
        self._catalog.pop(row, None)
        self._commit(servers, row, "命令已更换。请重新探测后授权。")

    @Slot()
    def _remove_server(self) -> None:
        row = self.list_widget.currentRow()
        if row < 0 or not self._confirm("移除 MCP 服务", "确认移除选中服务的本地配置及全部工具授权？"):
            return
        servers = copy.deepcopy(self._servers)
        servers.pop(row)
        self._catalog.clear()
        self._commit(servers, row, "已移除服务。")

    def _run_worker(self, worker: _MCPWorker) -> None:
        if self._worker is not None:
            self.output.setPlainText("上一次操作尚未结束，请稍候。")
            return
        worker.setParent(self)
        self._worker = worker
        self._worker_row = self.list_widget.currentRow()
        self.body.setEnabled(False)
        worker.done.connect(self.output.setPlainText)
        worker.failed.connect(self._worker_failed)
        worker.finished.connect(self._worker_finished)
        worker.finished.connect(worker.deleteLater)
        worker.start()

    @Slot(str)
    def _worker_failed(self, error: str) -> None:
        self.output.setPlainText(f"执行失败：{error}")

    @Slot()
    def _worker_finished(self) -> None:
        worker, self._worker = self._worker, None
        self.body.setEnabled(True)
        if getattr(worker, "tools", None) is not None:
            if self._worker_row == self.list_widget.currentRow() and self._current() == worker.entry:
                self._catalog[self._worker_row] = worker.tools
                self._show_server(self.tool_combo.currentData() or "")

    def done(self, result: int) -> None:
        if self._worker is not None:
            self.output.setPlainText("操作尚未结束，请稍候再关闭。")
            return
        super().done(result)

    @Slot()
    def _list_tools(self) -> None:
        srv = self._current()
        if not srv or srv.get("enabled", True) is not True or self._worker is not None:
            return
        self._catalog.pop(self.list_widget.currentRow(), None)
        self._show_server(self.tool_combo.currentData() or "")
        self.output.setPlainText("正在连接本地服务并读取工具列表…")
        self._run_worker(_MCPWorker(srv, "list"))

    @Slot()
    def _call_tool(self) -> None:
        srv = self._current()
        if not srv or srv.get("enabled", True) is not True or self._worker is not None:
            return
        tool, ok = QInputDialog.getText(
            self, "手动调用 MCP 工具", "工具名称", text=self.tool_combo.currentData() or ""
        )
        if not ok or not tool.strip():
            return
        raw_args, ok = QInputDialog.getText(
            self, "工具参数（JSON）", "本次调用参数，禁止填写密钥。无参数留空即可。", text="{}"
        )
        if not ok:
            return
        try:
            args = _json_arguments(raw_args)
        except ValueError as exc:
            QMessageBox.warning(self, "JSON 无效", str(exc))
            return
        if not self._confirm(
            "确认手动调用",
            f"要在服务「{html.escape(str(srv.get('name') or 'mcp'))}」运行「{html.escape(tool.strip())}」吗？"
            "工具可能更改数据。请确认命令和参数可信。本次调用不会增加自动授权。",
        ):
            return
        self.output.setPlainText(f"正在调用 {tool.strip()}…")
        self._run_worker(_MCPWorker(srv, "call", tool.strip(), args))
