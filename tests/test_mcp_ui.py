"""MCP 管理窗口离屏测试。探测与手动调用使用内存替身，不启动子进程。"""

from __future__ import annotations

import os
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QCoreApplication, QEvent
from PySide6.QtWidgets import QApplication, QMessageBox

from app import config

with patch.object(config, "APP_DIR", Path("/dev/null/isolated-mcp-ui")):
    from app import call_log  # noqa: F401
from app import dialogs

YES = QMessageBox.StandardButton.Yes
NO = QMessageBox.StandardButton.No


def tool(name="search", annotations=None):
    return {
        "name": name,
        "description": "查找条目",
        "inputSchema": {
            "type": "object",
            "properties": {"query": {"type": "string"}, "limit": {"type": "integer"}},
            "required": ["query"],
        },
        "annotations": {"readOnlyHint": True} if annotations is None else annotations,
    }


def binding(name="search", scopes=("interview",)):
    return {
        "tool": name,
        "query_key": "query",
        "arguments": {"limit": 4},
        "scopes": list(scopes),
        "trust_unannotated": False,
    }


def server(name="Docs", **fields):
    return {"name": name, "command": "fake-search", "metadata": {"labels": ["test"]}, **fields}


class MCPManagerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.client = Mock()
        self.client.list_tools.return_value = [tool()]
        self.client.call_tool.return_value = "fake result"
        self.changes = []
        self.parse = self.replace(dialogs, "parse_server_spec", Mock(return_value=self.client))
        self.confirm = self.replace(QMessageBox, "question", Mock(return_value=YES))
        self.warn = self.replace(QMessageBox, "warning", Mock())
        self.replace(QMessageBox, "information", Mock())

    def replace(self, obj, name, value):
        p = patch.object(obj, name, value)
        self.addCleanup(p.stop)
        return p.start()

    def dialog(self, servers):
        dlg = dialogs.MCPManagerDialog(servers)
        self.addCleanup(dlg.deleteLater)
        dlg.servers_updated.connect(self.changes.append)
        dlg.list_widget.setCurrentRow(0)
        return dlg

    def finish(self, dlg):
        end = time.monotonic() + 2
        while dlg._worker is not None and time.monotonic() < end:
            self.app.processEvents()
            time.sleep(0.002)
        self.assertIsNone(dlg._worker)
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)

    def discover(self, dlg):
        dlg._list_tools()
        self.finish(dlg)
        self.assertEqual(dlg.tool_combo.currentData(), "search")

    def prepare_binding(self, dlg, interview=True, review=False):
        dlg.query_combo.setCurrentIndex(dlg.query_combo.findData("query"))
        dlg.arguments_edit.setPlainText('{"limit": 4}')
        dlg.interview_box.setChecked(interview)
        dlg.review_box.setChecked(review)

    def test_legacy_server_remains_manual_until_explicit_authorization(self):
        original = [server()]
        dlg = self.dialog(original)
        self.parse.assert_not_called()
        self.discover(dlg)
        self.assertIn('"query"', dlg.schema_view.toPlainText())
        self.assertIn("查找条目", dlg.schema_view.toPlainText())
        self.assertFalse(dlg.interview_box.isChecked() or dlg.review_box.isChecked())
        self.assertFalse(self.changes)
        self.prepare_binding(dlg, review=True)
        self.confirm.return_value = NO
        dlg.bind_btn.click()
        self.assertFalse(self.changes)
        self.confirm.return_value = YES
        dlg.bind_btn.click()
        grant = self.confirm.call_args.args[2]
        for phrase in ("Docs", "search", "600", "1200", "模型", "密钥", "可信"):
            self.assertIn(phrase, grant)
        self.assertEqual(self.changes[-1][0]["bindings"], [binding(scopes=("interview", "review"))])
        self.assertEqual(self.changes[-1][0]["metadata"], original[0]["metadata"])
        self.assertEqual(original, [server()])
        self.client.call_tool.assert_not_called()

    def test_unknown_read_only_needs_separate_confirmation_and_binding_trust(self):
        self.client.list_tools.return_value = [tool(annotations={})]
        dlg = self.dialog([server()])
        self.discover(dlg)
        self.prepare_binding(dlg)
        self.confirm.side_effect = [NO, YES, YES]
        dlg.bind_btn.click()
        self.assertFalse(self.changes)
        dlg.bind_btn.click()
        self.assertEqual(self.confirm.call_count, 3)
        self.assertIn("只读", self.confirm.call_args_list[0].args[2])
        self.assertTrue(self.changes[-1][0]["bindings"][0]["trust_unannotated"])

    def test_explicit_writes_or_destruction_cannot_be_bound(self):
        for hints in ({"readOnlyHint": False}, {"readOnlyHint": True, "destructiveHint": True}):
            self.client.list_tools.return_value = [tool(annotations=hints)]
            dlg = self.dialog([server()])
            self.discover(dlg)
            self.prepare_binding(dlg)
            self.assertFalse(dlg.bind_btn.isEnabled())
            dlg._save_binding()
            self.assertFalse(self.changes)
        self.confirm.assert_not_called()

    def test_fixed_parameters_validate_schema_and_do_not_send_the_question(self):
        dlg = self.dialog([server()])
        self.discover(dlg)
        dlg.review_box.setChecked(True)
        dlg.query_combo.setCurrentIndex(dlg.query_combo.findData(""))
        for bad in ("[]", "{}", '{"query": "ok", "limit": "bad"}', '{"query": "ok", "token":"forbidden"}'):
            dlg.arguments_edit.setPlainText(bad)
            dlg.bind_btn.click()
            self.assertFalse(self.changes)
        dlg.arguments_edit.setPlainText('{"query":"fixed"}')
        dlg.bind_btn.click()
        grant = self.changes[-1][0]["bindings"][0]
        self.assertEqual(grant["query_key"], "")
        self.assertEqual(grant["arguments"], {"query": "fixed"})
        self.assertEqual(grant["scopes"], ["review"])
        self.assertIn("仅发送固定参数", self.confirm.call_args.args[2])

    def test_edit_existing_tool_keeps_other_bindings_and_supports_offline_revocation(self):
        keep = binding("references", ("review",))
        dlg = self.dialog([server(bindings=[binding(), keep])])
        self.discover(dlg)
        self.assertTrue(dlg.interview_box.isChecked())
        self.assertEqual(dlg.query_combo.currentData(), "query")
        self.prepare_binding(dlg, interview=False, review=True)
        dlg.bind_btn.click()
        self.assertCountEqual(self.changes[-1][0]["bindings"], [binding(scopes=("review",)), keep])
        restored = self.dialog(self.changes[-1])
        restored.tool_combo.setCurrentIndex(restored.tool_combo.findData("references"))
        self.assertFalse(restored.bind_btn.isEnabled())
        restored.revoke_btn.click()
        self.assertEqual(self.changes[-1][0]["bindings"], [binding(scopes=("review",))])
        self.assertEqual(self.client.list_tools.call_count, 1)

    def test_limits_apply_per_scope_across_servers_and_on_reenable(self):
        full = server("Full", bindings=[binding("a"), binding("b"), binding("c")])
        dormant = server("Dormant", enabled=False, bindings=[binding("d")])
        dlg = self.dialog([server(), full, dormant])
        self.discover(dlg)
        self.prepare_binding(dlg)
        dlg.bind_btn.click()
        self.assertFalse(self.changes)
        self.assertIn("3", self.warn.call_args.args[2])
        self.prepare_binding(dlg, interview=False, review=True)
        dlg.bind_btn.click()
        self.assertEqual(self.changes[-1][0]["bindings"][0]["scopes"], ["review"])
        dlg.list_widget.setCurrentRow(2)
        self.assertFalse(dlg.enabled_box.isChecked())
        dlg.enabled_box.click()
        self.assertFalse(dlg.enabled_box.isChecked())
        self.assertEqual(len(self.changes), 1)
        dlg.list_widget.setCurrentRow(1)
        dlg.enabled_box.click()
        self.assertFalse(self.changes[-1][1]["enabled"])
        self.assertEqual(self.changes[-1][1]["bindings"], full["bindings"])
        dlg.list_widget.setCurrentRow(2)
        self.confirm.return_value = NO
        dlg.enabled_box.click()
        self.assertFalse(dlg.enabled_box.isChecked())
        self.confirm.return_value = YES
        dlg.enabled_box.click()
        self.assertTrue(self.changes[-1][2]["enabled"])

    def test_switch_or_edit_command_does_not_reuse_other_service_authority(self):
        dlg = self.dialog([server(bindings=[binding()], args=["--old"]), server("Other")])
        self.discover(dlg)
        dlg.list_widget.setCurrentRow(1)
        self.assertFalse(dlg.bind_btn.isEnabled())
        self.assertFalse(dlg.interview_box.isChecked())
        dlg.list_widget.setCurrentRow(0)
        self.assertEqual(dlg.tool_combo.currentData(), "search")
        self.replace(dialogs.QInputDialog, "getText", Mock(return_value=("new-fake --next", True)))
        dlg._edit_command()
        changed = self.changes[-1][0]
        self.assertEqual(changed["command"], "new-fake")
        self.assertEqual(changed["args"], ["--next"])
        self.assertEqual(changed["bindings"], [])
        self.assertFalse(dlg.bind_btn.isEnabled())
        self.assertEqual(dlg.tool_combo.count(), 0)
        self.assertEqual(self.client.list_tools.call_count, 1)

    def test_failed_save_restores_independent_snapshots_and_reports_failure(self):
        original = [server(bindings=[binding()])]
        dlg = self.dialog(original)
        self.discover(dlg)
        dlg.servers_updated.connect(lambda rows: dlg.restore_servers(original))
        self.prepare_binding(dlg, interview=False, review=True)
        dlg.bind_btn.click()
        self.assertEqual(dlg._servers, original)
        self.assertIn("失败", dlg.output.toPlainText())
        self.assertTrue(dlg.interview_box.isChecked())
        self.changes[-1][0]["metadata"]["labels"].append("changed")
        original[0]["bindings"][0]["arguments"]["limit"] = 5
        self.assertEqual(dlg._servers, [server(bindings=[binding()])])

    def test_manual_call_needs_confirmation_and_never_grants_authority(self):
        dlg = self.dialog([server()])
        self.discover(dlg)
        text = self.replace(dialogs.QInputDialog, "getText", Mock())
        text.side_effect = [("search", True), ('{"query":"one"}', True)] * 2
        self.confirm.side_effect = [NO, YES]
        dlg._call_tool()
        self.client.call_tool.assert_not_called()
        dlg._call_tool()
        self.finish(dlg)
        self.client.call_tool.assert_called_once_with("search", {"query": "one"})
        self.assertIn("fake result", dlg.output.toPlainText())
        self.assertFalse(self.changes)

    def test_discovery_runs_off_thread_and_blocks_close_until_finished(self):
        dlg = self.dialog([server()])
        release = threading.Event()
        owners = []

        def list_tools():
            owners.append(threading.get_ident())
            release.wait(2)
            return [tool()]

        self.client.list_tools.side_effect = list_tools
        dlg._list_tools()
        try:
            self.assertFalse(dlg.list_widget.isEnabled())
            dlg.accept()
            self.assertIn("尚未结束", dlg.output.toPlainText())
        finally:
            release.set()
            self.finish(dlg)
        self.assertTrue(dlg.list_widget.isEnabled())
        self.assertNotIn(threading.get_ident(), owners)
        self.discover(dlg)
        self.assertEqual(len(owners), 2)

    def test_read_only_downgrade_blocks_reactivation_even_after_a_second_click(self):
        self.client.list_tools.return_value = [tool(annotations={"readOnlyHint": False})]
        dlg = self.dialog([server(bindings=[binding()])])
        self.discover(dlg)
        dlg.enabled_box.click()
        self.assertFalse(dlg.enabled_box.isChecked())
        dlg.enabled_box.click()
        self.assertFalse(dlg.enabled_box.isChecked())
        self.assertFalse(self.changes[-1][0]["enabled"])
        self.assertTrue(dlg.revoke_btn.isEnabled())
        dlg.revoke_btn.click()
        dlg.enabled_box.click()
        self.assertTrue(self.changes[-1][0]["enabled"])
        self.assertEqual(self.changes[-1][0]["bindings"], [])

    def test_no_stale_catalog_after_failed_rediscovery_and_no_disabled_invocation(self):
        dlg = self.dialog([server(bindings=[binding()])])
        self.discover(dlg)
        self.client.list_tools.side_effect = RuntimeError("offline")
        self.discover(dlg)
        self.assertIn("offline", dlg.output.toPlainText())
        self.assertFalse(dlg.bind_btn.isEnabled())
        self.assertTrue(dlg.revoke_btn.isEnabled())
        dlg.enabled_box.click()
        dlg._list_tools()
        dlg._call_tool()
        self.assertEqual(self.client.list_tools.call_count, 2)
        self.client.call_tool.assert_not_called()

    def test_cancel_final_prompt_does_not_persist_unannotated_trust(self):
        self.client.list_tools.return_value = [tool(annotations={})]
        dlg = self.dialog([server()])
        self.discover(dlg)
        self.prepare_binding(dlg)
        self.confirm.side_effect = [YES, NO]
        dlg.bind_btn.click()
        self.assertFalse(self.changes)
        self.assertEqual(dlg._servers, [server()])

    def test_service_identity_is_visible_without_arguments_and_sensitive_fields_are_blocked(self):
        dlg = self.dialog([server(command="fake-search --directory hidden-argument")])
        self.discover(dlg)
        self.prepare_binding(dlg)
        dlg.bind_btn.click()
        grant_text = self.confirm.call_args.args[2]
        self.assertIn("fake-search", grant_text)
        self.assertNotIn("hidden-argument", grant_text)
        self.assertNotIn("hidden-argument", dlg.list_widget.item(0).text())
        fake_inputs = self.replace(dialogs.QInputDialog, "getText", Mock())
        fake_inputs.side_effect = [("search", True), ('{"nested":{"token":"forbidden"}}', True)]
        dlg._call_tool()
        self.finish(dlg)
        self.client.call_tool.assert_not_called()
        fake_inputs.side_effect = [("fake-app --token=forbidden", True)]
        dlg._edit_command()
        self.assertEqual(len(self.changes), 1)

    def test_invalid_entry_does_not_prevent_other_service_or_erase_unknown_fields(self):
        original = [None, server(custom={"unrelated": [1, 2]}, bindings=[])]
        dlg = self.dialog(original)
        self.assertFalse(dlg.discover_btn.isEnabled())
        self.assertTrue(dlg.remove_btn.isEnabled())
        dlg.list_widget.setCurrentRow(1)
        self.discover(dlg)
        dlg.enabled_box.click()
        self.assertEqual(self.changes[-1], [None, {**original[1], "enabled": False}])

    def test_selectable_fields_are_text_only_and_no_sensitive_parameter_is_offered(self):
        schema = tool()
        schema["inputSchema"]["properties"].update(
            {
                "filter": {"type": ["string", "null"]},
                "password": {"type": "string"},
            }
        )
        self.client.list_tools.return_value = [schema]
        dlg = self.dialog([server()])
        self.discover(dlg)
        fields = [dlg.query_combo.itemData(i) for i in range(dlg.query_combo.count())]
        self.assertEqual(fields, ["", "query", "filter"])
