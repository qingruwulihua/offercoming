"""面板离屏测试。只使用内存资料、模拟文件读写，不启动应用、HTTP 服务或设备。"""

from __future__ import annotations

import copy
import json
import os
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QCoreApplication, QEvent, QThread, Signal
from PySide6.QtWidgets import QApplication, QMessageBox, QPushButton, QToolButton

from app import config

# 模块初始化的日志存储也不得打开真实日志。
with patch.object(config, "APP_DIR", Path("/dev/null/isolated-panel-test")):
    from app import call_log  # noqa: F401
from app import control, dialogs, web_shell
from app.ui import pages


class PanelCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.history = Mock()
        self.history.list_sessions.return_value = []
        self.cfg = copy.deepcopy(config.DEFAULT_CONFIG)
        self.cfg["knowledge"].update(company="A", folders={"": ["/example/global"]})
        self.cfg["text_api"]["api_key"] = "dummy-text"
        self.cfg["vision_api"]["api_key"] = "dummy-vision"
        self.cfg["mcp"]["servers"] = [{"command": "dummy-private"}]
        self.persisted = []
        self.updates = []
        for module in (control, web_shell):
            for name, result in {
                "load_company": lambda c: f"company-{c}",
                "load_talking_points_raw": lambda c: f"points-{c}",
                "list_companies": lambda: ["A", "B"],
                "save_config": lambda cfg: self.persisted.append(copy.deepcopy(cfg)),
                "save_knowledge": lambda *a: None,
                "save_company": lambda *a: None,
                "save_talking_points_raw": lambda *a: None,
            }.items():
                self.replace(module, name, result)
            self.replace(module, "APP_DIR", Path("/dev/null/isolated-panel-test"))
        for module in (pages, web_shell):
            self.replace(module, "load_knowledge", lambda: "dummy-profile")
            self.replace(module, "discover_codex_models", lambda: {
                "models": [
                    {"id": "model-a", "name": "Model A", "default": False, "efforts": ["low", "xhigh"]},
                    {"id": "model-b", "name": "Model B", "default": False, "efforts": ["low"]},
                ],
                "source": "cli", "message": "one",
            })
            self.replace(
                module,
                "detect_cli_subscriptions",
                lambda: dict.fromkeys(["ollama", "claude_cli", "codex_cli"], False),
            )
        self.replace(QMessageBox, "warning", Mock())
        self.replace(QMessageBox, "information", Mock())
        self.replace(QMessageBox, "question", Mock(return_value=QMessageBox.StandardButton.Yes))

    def replace(self, module, name, value):
        p = patch.object(module, name, value)
        self.addCleanup(p.stop)
        return p.start()

    def web(self):
        with patch.object(web_shell.WebControlPanel, "_start_webview"):
            panel = web_shell.WebControlPanel(self.cfg, self.history)
        self.addCleanup(panel.shutdown)
        panel.config_saved.connect(self.updates.append)
        return panel

    def qt(self):
        panel = control.ControlPanel(self.cfg, self.history)
        self.addCleanup(panel.deleteLater)
        panel.config_saved.connect(self.updates.append)
        return panel

    def pump(self, ready, seconds=2.0):
        end = time.monotonic() + seconds
        while not ready() and time.monotonic() < end:
            self.app.processEvents()
            time.sleep(0.003)
        self.assertTrue(ready())

    def test_guide_uses_saved_speech_mode_and_keeps_meeting_preferences(self):
        self.cfg["audio"].update(source="microphone", dual_channel=True)
        self.replace(control, "speech_setup_state", lambda _: "cloud")
        panel = self.qt()
        self.addCleanup(panel.hide)
        panel.show()
        self.pump(lambda: panel._guide_dialog is not None)
        self.assertIn("云端", panel._guide_dialog.speech_description.text())
        panel._guide_dialog.reject()
        self.assertFalse(panel.dual_channel_ctrl.isEnabled())
        self.assertFalse(panel.mute_them_ctrl.isEnabled())
        panel.practice_ctrl.click()
        self.assertTrue(panel.dual_channel_ctrl.isEnabled())
        self.assertTrue(panel.mute_them_ctrl.isEnabled())
        self.assertTrue(panel.dual_channel_ctrl.isChecked())

    def test_qt_guide_is_nonmodal_skippable_and_preserves_drafts(self):
        panel = self.qt()
        self.addCleanup(panel.hide)
        panel.text_model.setText("unsaved-model")
        self.assertIsNone(panel._guide_dialog)
        panel.show()
        self.pump(lambda: panel._guide_dialog is not None)
        guide = panel._guide_dialog
        self.assertTrue(guide.isVisible())
        self.assertFalse(guide.isModal())
        self.assertFalse(self.persisted)
        next(b for b in guide.findChildren(QPushButton) if b.text() == "跳过指引").click()
        self.assertFalse(guide.isVisible())
        expected = copy.deepcopy(self.cfg)
        expected["ui"]["onboarding_seen"] = True
        self.assertEqual(self.persisted, [expected])
        self.assertEqual(self.updates, [expected])
        self.assertEqual(panel.text_model.text(), "unsaved-model")
        panel.hide()
        panel.show()
        self.app.processEvents()
        self.assertFalse(guide.isVisible())
        panel.guide_btn.click()
        self.assertTrue(guide.isVisible())
        panel.hide()
        self.assertFalse(guide.isVisible())
        self.assertEqual(len(self.persisted), 1)

    def test_qt_guide_routes_only_navigate_and_remain_available(self):
        self.cfg["ui"]["onboarding_seen"] = True
        panel = self.qt()
        self.addCleanup(panel.hide)
        start = Mock()
        panel.start_listen.connect(start)
        panel.resize(780, 560)
        panel.show()
        self.app.processEvents()
        self.assertIsNone(panel._guide_dialog)
        self.assertTrue(panel.guide_btn.isVisible())
        panel._switch_settings_sub(3)
        for action, page, target in (
            ("去初始化", 4, panel.setup_btn),
            ("配置模型", 4, panel.text_provider),
            ("去面试页", 0, panel.practice_ctrl),
            ("查看历史", 3, panel.history_list),
        ):
            panel.guide_btn.click()
            guide = panel._guide_dialog
            self.assertTrue(guide.isVisible())
            next(b for b in guide.findChildren(QPushButton) if b.text() == action).click()
            self.app.processEvents()
            self.assertFalse(guide.isVisible())
            self.assertEqual(panel.pages.currentIndex(), page)
            self.assertTrue(target.isVisible())
            if page == 4:
                self.assertEqual(panel._set_stack.currentIndex(), 0)
        start.assert_not_called()
        self.assertFalse(self.persisted)

    def test_qt_guide_does_not_surface_after_hide_or_shutdown(self):
        for close in ("hide", "shutdown"):
            panel = self.qt()
            self.addCleanup(panel.hide)
            panel.show()
            getattr(panel, close)()
            self.app.processEvents()
            self.assertIsNone(panel._guide_dialog)
        self.assertFalse(self.persisted)

    def test_qt_guide_close_retries_a_failed_preference_save(self):
        panel = self.qt()
        self.addCleanup(panel.hide)
        panel.show()
        self.pump(lambda: panel._guide_dialog is not None)
        with patch.object(control, "save_config", side_effect=OSError("write failed")):
            panel._guide_dialog.close()
        self.assertFalse(panel._config["ui"].get("onboarding_seen"))
        self.assertFalse(self.updates)
        panel.guide_btn.click()
        panel._guide_dialog.close()
        self.assertTrue(self.updates[-1]["ui"]["onboarding_seen"])

    def test_qt_overlay_small_window_and_zoom(self):
        from app.overlay import OverlayWindow

        overlay = OverlayWindow(self.cfg)
        self.addCleanup(overlay.deleteLater)
        self.addCleanup(overlay.hide)
        overlay.resize(360, 240)
        overlay.set_status("暂无内容可复制")
        overlay.show()
        self.app.processEvents()
        self.assertTrue(overlay.mark.isVisible())
        self.assertFalse(overlay.title.isVisible())
        self.assertGreaterEqual(overlay.status.width(), overlay.status.minimumSizeHint().width())
        buttons = {btn.text(): btn for btn in overlay.findChildren(QToolButton)}
        original = overlay._font_size
        buttons["A+"].click()
        self.assertEqual(overlay._font_size, original + 1)
        overlay.resize(580, 460)
        self.assertTrue(overlay.title.isVisible())
        buttons["—"].click()
        self.assertFalse(overlay.isVisible())

    def test_http_actions_run_on_gui_thread_and_acknowledge_effect(self):
        panel = self.web()
        calls, replies = [], []
        panel.start_listen.connect(lambda: calls.append(("listen", threading.get_ident())))
        panel.clear_context_requested.connect(lambda: calls.append(("clear", threading.get_ident())))

        def simulate_request():
            for name in ["toggle_listen", "clear_transcript", "set_capture_mode"]:
                replies.append(panel._dispatch_action({"action": name, "mode": "full"}))

        t = threading.Thread(target=simulate_request, daemon=True)
        t.start()
        self.pump(lambda: not t.is_alive())
        self.assertEqual(calls, [("listen", threading.get_ident()), ("clear", threading.get_ident())])
        self.assertEqual(len(replies), 3)
        self.assertTrue(all(r["ok"] for r in replies))
        self.assertEqual(self.updates[-1]["capture"]["mode"], "full")
        panel.shutdown()
        self.assertFalse(panel._dispatch_action({"action": "toggle_listen"})["ok"])

    def test_no_credential_or_material_in_live_poll_preserve_unedited_key(self):
        panel = self.web()
        for i in range(600):
            panel.append_transcript(str(i))
        s = panel._state_payload()
        self.assertFalse({"config", "history", "knowledge_text", "tp_text", "company_text"} & s.keys())
        self.assertNotIn("transcript_lines", panel._state_payload(s["transcript_revision"]))
        panel.append_transcript("last")
        more = panel._state_payload(s["transcript_revision"])
        self.assertEqual(more["transcript_lines"][-1], "last")
        self.assertEqual(len(more["transcript_lines"]), 600)
        cfg = panel._form_payload()["config"]
        self.assertNotIn("dummy-", json.dumps(cfg))
        cfg["text_api"]["temperature"] = 0
        r = panel._dispatch_action({"action": "save_all", "config": cfg})
        self.assertTrue(r["ok"])
        self.assertEqual(self.updates[-1]["text_api"]["api_key"], "dummy-text")
        self.assertEqual(self.updates[-1]["text_api"]["temperature"], 0)
        self.assertEqual(self.updates[-1]["mcp"], self.cfg["mcp"])
        cfg["vision_api"]["base_url"] = "https://another.invalid/v1"
        panel._dispatch_action({"action": "save_all", "config": cfg})
        self.assertFalse(self.updates[-1]["vision_api"]["api_key"])

    def test_web_failed_save_is_not_published(self):
        panel = self.web()
        self.replace(web_shell, "save_config", Mock(side_effect=OSError("write failed")))
        r = panel._dispatch_action({"action": "set_capture_mode", "mode": "region"})
        self.assertFalse(r["ok"])
        self.assertEqual(panel._config, self.cfg)
        self.assertEqual(self.updates, [])

    def test_setup_mcp_and_folders_are_synced(self):
        panel = self.web()
        panel._on_setup_model_ready("models/bilingual")
        self.assertEqual(self.updates[-1]["asr_stream"]["model_dir"], "models/bilingual")
        panel._on_mcp_updated([])
        self.assertFalse(self.updates[-1]["mcp"]["servers"])
        panel._dispatch_action({"action": "remove_folder", "scope": "", "path": "/example/global"})
        self.assertFalse(self.updates[-1]["knowledge"]["folders"].get(""))
        self.assertEqual(self.persisted[-1], self.updates[-1])

    def test_delete_cancel_and_active_refusal_are_not_success(self):
        panel = self.web()
        QMessageBox.question.return_value = QMessageBox.StandardButton.No
        action = {"action": "delete_session", "id": 1}
        self.assertFalse(panel._dispatch_action(action)["ok"])
        self.history.delete_session.assert_not_called()
        QMessageBox.question.return_value = QMessageBox.StandardButton.Yes
        self.history.delete_session.return_value = False
        self.assertFalse(panel._dispatch_action(action)["ok"])
        self.history.delete_session.return_value = True
        self.assertTrue(panel._dispatch_action(action)["ok"])

    def test_qt_drafts_global_folder_and_provider_switch(self):
        panel = self.qt()
        panel.company_edit.setPlainText("draft A")
        panel.tp_edit.setPlainText("points draft A")
        panel.quick_company_combo.setCurrentIndex(0)
        self.assertEqual(panel.folder_list.count(), 1)
        panel.quick_company_combo.setCurrentIndex(panel.quick_company_combo.findData("A"))
        self.assertEqual(panel.company_edit.toPlainText(), "draft A")
        self.assertEqual(panel.tp_edit.toPlainText(), "points draft A")
        panel.text_provider.setCurrentIndex(panel.text_provider.findData("ollama"))
        api = panel.collect_config()["text_api"]
        self.assertEqual(
            (api["base_url"], api["model"], api["api_key"]), ("http://localhost:11434/v1", "llama3.2", "")
        )
        panel.text_provider.setCurrentIndex(panel.text_provider.findData("codex_cli"))
        api = panel.collect_config()["text_api"]
        self.assertFalse(any(api[k] for k in ("api_key", "model", "base_url")))

    def test_codex_catalog_wire_format_and_saved_model(self):
        panel = self.web()
        result = panel._dispatch_action({"action": "codex_models"})
        self.assertTrue(result["ok"])
        self.assertEqual(result["models"][0]["id"], "model-a")
        self.assertNotIn("dummy-", json.dumps(result))
        form = {"text_api": {"provider": "codex_cli", "model": "model-a", "thinking_effort": "xhigh"}}
        self.assertTrue(panel._dispatch_action({"action": "save_all", "config": form})["ok"])
        self.assertEqual(panel._form_payload()["config"]["text_api"]["model"], "model-a")
        self.assertEqual(self.updates[-1]["text_api"]["api_key"], "")
        self.assertEqual(self.updates[-1]["text_api"]["thinking_effort"], "xhigh")
        self.assertIn("xhigh", panel._form_payload()["codex_efforts"])

    def test_codex_thinking_options_follow_model_and_restore_on_open(self):
        self.cfg["text_api"].update(provider="codex_cli", model="model-a", thinking_effort="xhigh")
        panel = self.qt()
        self.pump(lambda: panel.codex_model.findData("model-a") >= 0)
        box = panel.text_thinking
        self.assertTrue(box.isEnabled())
        self.assertEqual([box.itemData(i) for i in range(box.count())], ["off", "low", "xhigh"])
        self.assertEqual(box.currentData(), "xhigh")
        self.assertEqual(panel.collect_config()["text_api"]["thinking_effort"], "xhigh")
        panel.codex_refresh.click()
        self.pump(panel.codex_refresh.isEnabled)
        self.assertEqual(box.currentData(), "xhigh")
        panel.codex_model.setCurrentIndex(panel.codex_model.findData("model-b"))
        self.assertEqual(box.currentData(), "off")
        self.assertLess(box.findData("xhigh"), 0)
        panel.text_provider.setCurrentIndex(panel.text_provider.findData("openai_compatible"))
        self.assertGreater(box.findData("medium"), 0)
        self.assertLess(box.findData("xhigh"), 0)
        panel.text_provider.setCurrentIndex(panel.text_provider.findData("claude_cli"))
        self.assertFalse(box.isEnabled())

    def test_qt_paste_buttons_and_codex_model_selection(self):
        panel = self.qt()
        for prefix in ("text", "vision", "asr"):
            for part in ("key", "base"):
                field = getattr(panel, f"{prefix}_{part}")
                button = getattr(panel, f"{prefix}_{part}_paste")
                with patch.object(field, "paste") as paste:
                    button.click()
                    paste.assert_called_once_with()
        original = panel.text_base.text()
        panel.text_base.setText(original + "  ")
        self.assertEqual(panel.text_key.text(), "dummy-text")
        panel.text_base.setText("https://another.invalid/v1")
        self.assertEqual(panel.text_key.text(), "")
        panel.text_provider.setCurrentIndex(panel.text_provider.findData("codex_cli"))
        self.assertFalse(panel.text_key_paste.isEnabled())
        self.pump(lambda: panel.codex_model.findData("model-a") >= 0)
        panel.codex_model.setCurrentIndex(panel.codex_model.findData("model-a"))
        self.assertEqual(panel.collect_config()["text_api"]["model"], "model-a")
        panel.codex_refresh.click()
        self.pump(panel.codex_refresh.isEnabled)
        self.assertEqual(panel.collect_config()["text_api"]["model"], "model-a")
        panel.codex_model.setCurrentIndex(panel.codex_model.findData("__custom__"))
        panel.text_model.setText("custom-one")
        self.assertEqual(panel.collect_config()["text_api"]["model"], "custom-one")
        panel.codex_model.setCurrentIndex(0)
        self.assertEqual(panel.collect_config()["text_api"]["model"], "")

    def test_qt_stealth_switches_sync_without_hiding_or_saving_other_drafts(self):
        panel = self.qt()
        hide = Mock()
        panel.hide_for_sharing_requested.connect(hide)
        panel.text_model.setText("draft")
        self.assertFalse(panel.stealth_top_btn.isChecked() or panel.stealth_check.isChecked())
        panel.stealth_top_btn.click()
        self.assertTrue(panel.stealth_top_btn.isChecked() and panel.stealth_check.isChecked())
        self.assertTrue(self.updates[-1]["ui"]["stealth_mode"])
        self.assertNotEqual(self.updates[-1]["text_api"]["model"], "draft")
        self.assertIn("应用中", panel.stealth_top_btn.text())
        panel.set_capture_status("applied", "已处理两个窗口")
        self.assertIn("待验证", panel.stealth_top_btn.text())
        self.assertIn("接收端", panel.capture_status_label.text())
        self.assertIn("已处理两个窗口", panel.capture_status_label.text())
        panel._save()
        self.assertTrue(self.updates[-1]["ui"]["stealth_mode"])
        self.assertIn("待验证", panel.stealth_top_btn.text())
        panel.stealth_check.click()
        self.assertFalse(panel.stealth_top_btn.isChecked() or panel.stealth_check.isChecked())
        self.assertFalse(self.updates[-1]["ui"]["stealth_mode"])
        panel.set_capture_status("failed", "恢复失败")
        self.assertIn("失败", panel.stealth_top_btn.text())
        self.assertIn("恢复失败", panel.capture_status_label.text())
        self.assertFalse(panel.stealth_check.isChecked())
        self.assertEqual(len(self.updates), 3)
        self.assertEqual(self.persisted, self.updates)
        hide.assert_not_called()

    def test_web_stealth_requires_boolean_and_survives_stale_form(self):
        panel = self.web()
        hide = Mock()
        panel.hide_for_sharing_requested.connect(hide)
        self.assertIsNone(panel.native_window)
        self.assertEqual(panel._state_payload()["capture_status"], "off")
        form = panel._form_payload()["config"]
        form["ui"]["stealth_mode"] = False
        for body in ({}, {"enabled": 1}, {"enabled": "false"}, {"enabled": None}):
            self.assertFalse(panel._dispatch_action({"action": "set_stealth", **body})["ok"])
        self.assertFalse(self.persisted)
        panel.config_saved.connect(lambda cfg: panel.set_capture_status(
            "applied" if cfg["ui"]["stealth_mode"] else "failed", "原生回执"
        ))
        result = panel._dispatch_action({"action": "set_stealth", "enabled": True})
        self.assertTrue(result["ok"] and result["stealth_mode"])
        self.assertEqual(result["capture_status"], "applied")
        self.assertIn("接收端", result["capture_hint"])
        self.assertTrue(panel._dispatch_action({"action": "save_all", "config": form})["ok"])
        self.assertTrue(self.updates[-1]["ui"]["stealth_mode"])
        self.assertTrue(panel._state_payload()["stealth_mode"])
        result = panel._dispatch_action({"action": "set_stealth", "enabled": False})
        self.assertTrue(result["ok"])
        self.assertFalse(result["stealth_mode"])
        self.assertEqual(result["capture_status"], "failed")
        self.assertEqual(panel._state_payload()["capture_detail"], "原生回执")
        self.assertEqual(self.persisted, self.updates)
        hide.assert_not_called()

    def test_stealth_native_failure_and_save_error_keep_requested_state(self):
        self.cfg["ui"]["stealth_mode"] = True
        qt, web = self.qt(), self.web()
        self.assertTrue(qt.stealth_top_btn.isChecked() and qt.stealth_check.isChecked())
        self.assertIn("应用中", qt.stealth_top_btn.text())
        self.assertEqual(web._state_payload()["capture_status"], "pending")
        for status, label in (("unsupported", "不支持"), ("failed", "失败")):
            qt.set_capture_status(status, "原生详情")
            web.set_capture_status(status, "原生详情")
            self.assertIn(label, qt.stealth_top_btn.text())
            self.assertEqual(web._state_payload()["capture_status"], status)
            self.assertEqual(web._state_payload()["capture_hint"], qt.capture_status_label.text())
        self.assertIn("重新开启", qt.capture_status_label.text())
        for module in (control, web_shell):
            self.replace(module, "save_config", Mock(side_effect=OSError("write failed")))
        qt.stealth_check.click()
        qt.stealth_top_btn.click()
        self.assertTrue(qt.stealth_top_btn.isChecked() and qt.stealth_check.isChecked())
        self.assertIn("失败", qt.stealth_top_btn.text())
        self.assertFalse(web._dispatch_action({"action": "set_stealth", "enabled": False})["ok"])
        self.assertTrue(web._state_payload()["stealth_mode"])
        self.assertEqual(web._state_payload()["capture_status"], "failed")
        self.assertFalse(self.updates)

    def test_share_action_is_transient_and_background_alerts_stay_hidden(self):
        self.cfg["ui"]["stealth_mode"] = True
        for panel in (self.web(), self.qt()):
            hidden = []
            panel.hide_for_sharing_requested.connect(lambda target=hidden: target.append(True))
            self.assertFalse(panel.sharing_hidden)
            if isinstance(panel, control.ControlPanel):
                panel.share_btn.click()
                self.assertEqual(hidden, [True])
                self.assertTrue(panel.stealth_check.isChecked())
            else:
                panel._dispatch_action({"action": "hide_for_sharing"})
                self.assertEqual(hidden, [True])
                self.assertTrue(panel._state_payload()["stealth_mode"])
            panel.sharing_hidden = True
            panel._jobs.information(None, "测试连接", "private")
            panel._jobs.warning(None, "测试连接", "private")
            if isinstance(panel, web_shell.WebControlPanel):
                self.assertFalse(panel._dispatch_action({"action": "open_setup"})["ok"])
        QMessageBox.information.assert_not_called()
        QMessageBox.warning.assert_not_called()
        self.assertEqual(self.persisted, [])

    def test_qt_retry_mcp_worker_and_list_all_history(self):
        class Stub(QThread):
            done = Signal(str)
            failed = Signal(str)

            def run(self):
                self.done.emit("fake")

        panel = self.qt()
        self.history.list_sessions.assert_called_with()
        dlg = dialogs.MCPManagerDialog([], panel)
        for _ in range(2):
            worker = Stub()
            dlg._run_worker(worker)
            self.assertTrue(worker.wait(500))
            self.app.processEvents()
            QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
            self.assertIsNone(dlg._worker)

    def test_qt_mcp_and_folder_removal_persist_immediately(self):
        panel = self.qt()
        panel._on_mcp_updated([])
        self.assertEqual(self.updates[-1]["mcp"]["servers"], [])
        panel.folder_list.setCurrentRow(0)
        panel._remove_rag_folder()
        self.assertFalse(self.updates[-1]["knowledge"]["folders"].get(""))

    def test_qt_active_delete_keeps_current_session(self):
        self.history.list_sessions.return_value = [
            {"id": 3, "title": "Active", "tr_count": 1, "qa_count": 0, "active": True}
        ]
        self.history.get_session_detail.return_value = {"title": "Active", "started_at": "00:01"}
        self.history.delete_session.return_value = False
        panel = self.qt()
        panel.history_list.setCurrentRow(0)
        panel._delete_selected_session()
        self.assertEqual(panel._selected_session_id(), 3)
        self.assertTrue(panel.history_detail.toPlainText())

    def test_panel_shutdown_keeps_running_workers_alive_and_suppresses_late_results(self):
        for panel in (self.qt(), self.web()):
            release = threading.Event()
            callbacks = []

            class Stub(QThread):
                done = Signal(str)
                failed = Signal(str)

                def run(self, latch=release):
                    latch.wait(2)
                    self.done.emit("done")

            parent = getattr(panel, "dialog_parent", panel)
            dialog = dialogs.MCPManagerDialog([], parent)
            outer, inner = Stub(panel), Stub()
            try:
                dialog._run_worker(inner)
                outer.start()
                panel._jobs.submit(lambda latch=release: latch.wait(2), callbacks.append, callbacks.append)
                self.assertCountEqual(panel.busy_workers(), [inner, outer])
                panel.shutdown()
                self.app.processEvents()
                self.assertCountEqual(panel.busy_workers(), [inner, outer])
                self.assertTrue(panel.has_pending_jobs())
            finally:
                release.set()
                outer.wait(500)
                inner.wait(500)
            self.pump(lambda p=panel: not p.has_pending_jobs())
            self.app.processEvents()
            self.assertFalse(panel.busy_workers())
            self.assertFalse(callbacks)

    def test_point_reset_refreshes_progress(self):
        tracker = dialogs.TalkingPointsTracker("- [x] one\n- [ ] two")
        card = dialogs.TalkingPointsWindow(tracker)
        self.addCleanup(card.deleteLater)
        progress = []
        card.progress_changed.connect(lambda a, b: progress.append((a, b)))
        card.refresh()
        self.assertEqual((card.progress_bar.value(), card.progress_bar.maximum()), (1, 2))
        card._reset()
        self.assertEqual(card.progress_bar.value(), 0)
        self.assertEqual(progress, [(1, 2), (0, 2)])
        tracker.load("")
        card.refresh()
        self.assertTrue(card.list_widget.isHidden())
        self.assertFalse(card.empty_label.isHidden())

    def test_unrelated_qt_save_does_not_rewrite_material_or_reset_points(self):
        panel = self.qt()
        changed = []
        panel.talking_points_updated.connect(changed.append)
        for key in ("save_knowledge", "save_company", "save_talking_points_raw"):
            self.replace(control, key, Mock())
        panel._save()
        for save in (control.save_knowledge, control.save_company, control.save_talking_points_raw):
            save.assert_not_called()
        self.assertFalse(changed)
        panel.tp_edit.setPlainText("new")
        panel._save()
        panel._save()
        self.assertEqual(changed, ["new"])
        control.save_talking_points_raw.assert_called_once_with("new", "A")

    def test_qt_auto_rolls_back_on_save_error_without_saving_other_form_edits(self):
        panel = self.qt()
        original = panel.auto_ctrl.isChecked()
        panel.text_model.setText("draft")
        panel.auto_ctrl.click()
        self.assertNotEqual(self.updates[-1]["text_api"]["model"], "draft")
        self.assertEqual(self.updates[-1]["answer"]["auto"], not original)
        self.replace(control, "save_config", Mock(side_effect=OSError("write failed")))
        panel.auto_ctrl.click()
        self.assertEqual(panel.auto_ctrl.isChecked(), not original)
        self.assertEqual(panel.auto_answer.isChecked(), not original)
        self.assertEqual(len(self.updates), 1)

    def test_old_provider_data_is_not_displayed_as_local_target(self):
        self.cfg["text_api"]["provider"] = "ollama"
        for text in (
            self.qt().collect_config()["text_api"],
            self.web()._form_payload()["config"]["text_api"],
        ):
            self.assertEqual(text["base_url"], "http://localhost:11434/v1")
            self.assertEqual(text["model"], "llama3.2")
            self.assertFalse(text.get("api_key") or text.get("has_api_key"))

    def test_vision_test_checks_actual_image_support(self):
        for module, panel in ((control, self.qt()), (web_shell, self.web())):
            with patch.object(module, "ConnectionTestWorker") as worker:
                if module is control:
                    panel._test_connection("vision")
                else:
                    panel._qt_test_connection("vision", self.cfg)
                self.assertTrue(worker.call_args.args[0].vision_test)
                worker.return_value.start.assert_called_once()

    def test_qt_history_and_environment_run_off_ui_thread(self):
        panel = self.qt()
        worker_threads = []

        def lookup(*args, **kwargs):
            worker_threads.append(threading.get_ident())
            return []

        self.history.search_snippets.side_effect = lookup
        self.replace(control.FOLDER_INDEXER, "retrieve", Mock(side_effect=lookup))
        self.replace(control, "check_environment", lookup)
        self.replace(control.platform_mac, "IS_MAC", False)
        panel.history_qa_input.setText("dummy query")
        panel._ask_across_history()
        panel._check_environment()
        self.pump(lambda: panel.history_qa_btn.isEnabled() and QMessageBox.information.called)
        self.assertIn("未检索到", panel.history_qa_out.toPlainText())
        self.assertEqual(len(worker_threads), 3)
        self.assertNotIn(threading.get_ident(), worker_threads)

    def test_mcp_save_failure_reverts_dialog(self):
        for module, panel in ((control, self.qt()), (web_shell, self.web())):
            self.replace(module, "save_config", Mock(side_effect=OSError("write failed")))
            parent = getattr(panel, "dialog_parent", panel)
            dlg = dialogs.MCPManagerDialog(self.cfg["mcp"]["servers"], parent)
            dlg.servers_updated.connect(lambda values, p=panel, d=dlg: p._on_mcp_updated(values, d))
            dlg.list_widget.setCurrentRow(0)
            dlg._remove_server()
            self.assertEqual(dlg.list_widget.count(), 1)
            self.assertEqual(panel._config["mcp"], self.cfg["mcp"])
        self.assertFalse(self.updates)

    def test_both_panels_execute_review_mcp_once_and_cover_early_records(self):
        from test_mcp_context import server

        self.cfg["mcp"]["servers"] = [server()]
        detail = {
            "title": "fake",
            "started_at": "00:01",
            "interactions": [
                {"ts": "00:02", "kind": "interview", "question": "only this", "answer": "synthetic AI"}
            ],
            "transcripts": [
                {"ts": "00:00", "speaker": "you", "text": "first-marker" + "字" * 10000 + "last-marker"}
            ],
        }
        self.history.list_sessions.return_value = [{"id": 1, "title": "fake", "tr_count": 1, "qa_count": 1}]
        self.history.get_session_detail.return_value = detail
        for module, panel in ((control, self.qt()), (web_shell, self.web())):
            self.history.save_review.reset_mock()
            seen = []

            def chat(messages, collector=seen, **kwargs):
                collector.append(messages)
                yield "summary"

            with patch.object(module, "create_text_client") as client:
                client.return_value.stream_chat.side_effect = chat
                if module is control:
                    panel.history_list.setCurrentRow(0)
                    panel._generate_session_review()
                else:
                    panel._qt_generate_review(1)
                self.pump(lambda: self.history.save_review.called, 5)
            self.assertIn("model-evidence:only this", seen[-1][1]["content"])
            self.assertIn("first-marker", seen[0][1]["content"])
            self.assertGreaterEqual(len(seen), 3)
            self.assertIn("last-marker", seen[-2][1]["content"])
            self.assertEqual(sum("model-evidence:" in m[1]["content"] for m in seen), 1)
            saved = self.history.save_review.call_args.args[1]
            self.assertIn("MCP 获取 1 项", saved)
            self.assertIn("分段", saved)
            self.assertNotIn("model-evidence", saved)

    def test_import_pdf_and_text_in_both_panels_keeps_draft_and_reports_ocr(self):
        import tempfile
        from app import document_import, pdf_ocr
        import sys

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "scan.pdf"
            plain = Path(tmp) / "sample.md"
            plain.write_text("ordinary text", encoding="utf-8")
            if sys.platform == "darwin":
                from test_ocr import make_mixed_pdf

                make_mixed_pdf(path)
                evidence = "RESEARCH TEAM"
            else:
                evidence = "synthetic"
                self.replace(
                    document_import,
                    "extract_pdf",
                    lambda path, **kw: pdf_ocr.PDFResult(
                        pages=[pdf_ocr.PDFPage(1, evidence, "ocr")], total_pages=1
                    ),
                )
            files = [str(path), str(plain)]
            with patch.object(document_import.QFileDialog, "getOpenFileNames", return_value=(files, "")):
                qt = self.qt()
                qt._import_knowledge()
                self.assertIn("dummy-profile", qt.knowledge_edit.toPlainText())
                self.assertIn(evidence, qt.knowledge_edit.toPlainText())
                web = self.web()
                result = web._dispatch_action({"action": "import_knowledge"})
                self.assertTrue(result["ok"])
                self.assertIn("ordinary text", result["append_text"])
                self.assertIn(evidence, result["append_text"])
                self.assertIn("OCR", result["message"])
                self.assertFalse(self.persisted)

    def test_import_cancel_discards_partial_results_and_missing_files_not_silent(self):
        from app import document_import
        from app.pdf_ocr import PDFPage, PDFResult

        with (
            patch.object(document_import.QFileDialog, "getOpenFileNames", return_value=(["doc.pdf"], "")),
            patch.object(
                document_import,
                "extract_pdf",
                return_value=PDFResult(pages=[PDFPage(1, "partial", "ocr")], total_pages=2, cancelled=True),
            ),
        ):
            panel = self.qt()
            panel._import_knowledge()
            self.assertEqual(panel.knowledge_edit.toPlainText(), "dummy-profile")
        result = document_import.read_documents(["/example/no-file.txt"])
        self.assertFalse(result.text)
        self.assertTrue(result.warnings)
        stats = {
            "files": 1,
            "chunks": 2,
            "failed": 0,
            "pdf_pages": 3,
            "ocr_pages": 2,
            "failed_pages": 1,
            "skipped_pages": 0,
        }
        self.assertIn("OCR 2 页", control.index_message(stats))
        self.assertIn("1 页", control.index_message(stats))

    def test_cancelling_long_review_and_revoking_service_stop_remaining_requests(self):
        self.history.get_session_detail.return_value = {
            "title": "long",
            "started_at": "00:00",
            "transcripts": [{"ts": "1", "speaker": "them", "text": "Z" * 19000}],
        }
        panel = self.web()
        with patch.object(web_shell, "create_text_client") as factory:
            QMessageBox.question.return_value = QMessageBox.StandardButton.Cancel
            result = panel._dispatch_action({"action": "generate_review", "id": 3})
            self.assertFalse(result["ok"])
            factory.return_value.stream_chat.assert_not_called()
            QMessageBox.question.return_value = QMessageBox.StandardButton.Yes
            waiting = threading.Event()
            release = threading.Event()

            def delayed(*args, **kw):
                waiting.set()
                release.wait(2)
                yield "stale"

            factory.return_value.stream_chat.side_effect = delayed
            panel._qt_generate_review(3)
            self.assertTrue(waiting.wait(1))
            panel._on_mcp_updated([])
            release.set()
            self.pump(lambda: not panel.busy_workers())
            self.app.processEvents()
            self.assertFalse(panel._reviews.pending)
            self.assertEqual(factory.return_value.stream_chat.call_count, 1)
            self.history.save_review.assert_not_called()

    def test_both_panels_offer_cancel_during_generation_and_ignore_late_completion(self):
        self.history.list_sessions.return_value = [{"id": 1, "title": "fake", "tr_count": 1, "qa_count": 0}]
        self.history.get_session_detail.return_value = {
            "title": "long",
            "started_at": "00:00",
            "transcripts": [{"ts": "1", "speaker": "them", "text": "synthetic"}],
        }
        for module, panel in ((control, self.qt()), (web_shell, self.web())):
            with patch.object(module, "TextLLMWorker") as factory:
                if module is control:
                    panel.history_list.setCurrentRow(0)
                    panel.review_btn.click()
                    self.assertIn("取消", panel.review_btn.text())
                    panel.review_btn.click()
                else:
                    panel._qt_generate_review(1)
                    self.assertIn(1, panel._state_payload()["reviewing"])
                    self.assertTrue(panel._dispatch_action({"action": "cancel_review", "id": 1})["ok"])
                self.assertFalse(panel._reviews.pending)
                self.assertTrue(factory.return_value.review_plan.cancelled.is_set())
                factory.return_value.done.connect.call_args.args[0]("late")
                self.app.processEvents()
                self.history.save_review.assert_not_called()

    def test_disabled_knowledge_does_not_send_folder_text_in_history_qa(self):
        self.cfg["knowledge"]["enabled"] = False
        for module, panel in ((control, self.qt()), (web_shell, self.web())):
            with patch.object(module, "history_context", return_value=[]) as retrieve:
                if module is control:
                    panel.history_qa_input.setText("question")
                    panel._ask_across_history()
                else:
                    panel._qt_ask_history("question", "balanced")
                self.pump(lambda: retrieve.called)
                self.assertEqual(retrieve.call_args.args[2], [])

    def test_review_includes_bookmarks_and_reports_truncation(self):
        data = {
            "title": "fake",
            "bookmarks": [{"ts": "0:00", "label": "point", "excerpt": "important"}],
            "transcripts": [{"speaker": "you", "ts": "0:00", "text": "x" * 8200}],
        }
        material, scope = control.review_input(data)
        self.assertIn("important", material)
        self.assertIn("书签全部 1 条", scope)
        self.assertIn("转写末尾 8000/", scope)

    def test_both_review_prompts_require_known_action_items_and_full_history_details(self):
        question = "x" * 200 + " end of question"
        detail = {
            "title": "fake",
            "started_at": "00:01",
            "interactions": [{"ts": "00:02", "kind": "exam", "question": question, "answer": "ok"}],
        }
        self.history.list_sessions.return_value = [{"id": 1, "title": "fake", "tr_count": 0, "qa_count": 1}]
        self.history.get_session_detail.return_value = detail
        for module, panel in ((control, self.qt()), (web_shell, self.web())):
            with patch.object(module, "TextLLMWorker") as factory:
                if module is control:
                    panel.history_list.setCurrentRow(0)
                    panel._generate_session_review()
                    rendered = panel.history_detail.toPlainText()
                else:
                    panel._qt_generate_review(1)
                    rendered = web_shell._format_session_detail(detail)
                self.assertIn("## 后续复习待办", factory.call_args.args[1])
                self.assertIn("不得捏造", factory.call_args.args[1])
                self.assertIn(question, rendered)

    def test_download_signal_updates_web_selection_even_in_nested_dialog(self):
        panel = self.web()
        with patch.object(web_shell, "SetupDialog") as factory:
            dialog = factory.return_value
            dialog.exec.side_effect = lambda: dialog.model_ready.connect.call_args.args[0]("models/ready")
            r = panel._dispatch_action({"action": "open_setup"})
        self.assertTrue(r["ok"] and r["model_ready"])
        self.assertEqual(r["model_dir"], "models/ready")
        self.assertEqual(self.updates[-1]["asr_stream"]["model_dir"], "models/ready")

    def test_web_modal_dialog_rejects_nested_mutations(self):
        panel = self.web()
        results = []

        def confirm(*args):
            results.append(panel._dispatch_action({"action": "select_company", "company": "B"}))
            return QMessageBox.StandardButton.No

        QMessageBox.question.side_effect = confirm
        result = panel._dispatch_action({"action": "delete_session", "id": 1})
        self.assertFalse(result["ok"] or results[0]["ok"])
        self.assertFalse(self.updates)
        self.assertTrue(panel._dispatch_action({"action": "select_company", "company": "B"})["ok"])

    def test_web_partial_provider_change_discards_inherited_cloud_fields(self):
        self.cfg["text_api"]["model"] = "old-cloud"
        panel = self.web()
        for provider, expected in (("ollama", "llama3.2"), ("claude_cli", "")):
            api = panel._merge_form({"text_api": {"provider": provider}})["text_api"]
            self.assertFalse(api["api_key"])
            self.assertEqual(api["model"], expected)
            self.assertEqual(api["base_url"], "http://localhost:11434/v1" if provider == "ollama" else "")
        with self.assertRaises(ValueError):
            panel._merge_form({"text_api": {"provider": "ollama", "base_url": "https://remote.invalid"}})

    def test_thread_callback_on_owner_and_no_post_shutdown_dialog(self):
        panel = self.web()
        callbacks = []

        class Stub(QThread):
            succeeded = Signal(str)
            failed = Signal(str)

            def run(self):
                self.succeeded.emit("fake")

        QMessageBox.information.side_effect = lambda *args: callbacks.append(threading.get_ident())
        with patch.object(web_shell, "ConnectionTestWorker", lambda client, parent: Stub(parent)):
            panel._qt_test_connection("vision", self.cfg)
            self.pump(lambda: bool(callbacks) and panel._test_worker is None)
            self.assertEqual(callbacks, [threading.get_ident()])
            panel._qt_test_connection("vision", self.cfg)
            panel.shutdown()
            self.pump(lambda: panel._test_worker is None)
            self.app.processEvents()
            self.assertEqual(len(callbacks), 1)

    def test_generic_company_draft_is_not_reported_as_saved(self):
        qt, web = self.qt(), self.web()
        qt.quick_company_combo.setCurrentIndex(0)
        qt.company_edit.setPlainText("unassigned")
        qt._save()
        self.assertIn("公司草稿未保存", qt.status_badge.toolTip())
        web._dispatch_action({"action": "select_company", "company": ""})
        reply = web._dispatch_action({"action": "save_all", "config": {}, "company_text": "unassigned"})
        self.assertTrue(reply["ok"])
        self.assertIn("公司草稿未保存", reply["message"])

    def test_web_prevents_duplicate_review_and_stale_company_submission(self):
        panel = self.web()
        self.history.get_session_detail.return_value = {
            "title": "dummy",
            "bookmarks": [{"ts": "0", "label": "one", "excerpt": "two"}],
        }
        with patch.object(web_shell, "TextLLMWorker") as factory:
            request = {"action": "generate_review", "id": 1}
            self.assertTrue(panel._dispatch_action(request)["ok"])
            self.assertFalse(panel._dispatch_action(request)["ok"])
            self.assertFalse(
                panel._dispatch_action({"action": "optimize_company", "company": "B", "text": "stale"})[
                    "ok"
                ]
            )
            self.assertEqual(factory.call_count, 1)
