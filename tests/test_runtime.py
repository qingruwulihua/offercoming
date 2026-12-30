"""Offline regressions for controller, pairing, provider selection and model calls."""

import copy
import json
import os
import sys
import tempfile
import time
import threading
import http.client
from http.server import ThreadingHTTPServer
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtCore import QEvent
from PySide6.QtWidgets import QApplication, QPushButton
from app import app as controller
from app.config import DEFAULT_CONFIG
from app.history import HistoryStore
from app.streaming_asr import StreamingASRWorker
from app import llm, remote, call_log
from app.remote_dialog import RemoteDialog

QT = QApplication.instance() or QApplication([])


class ModelTests(unittest.TestCase):
    def test_ollama_does_not_inherit_cloud_fields(self):
        cfg = dict(DEFAULT_CONFIG["text_api"], provider="ollama")
        client = llm.create_text_client(cfg)
        self.assertEqual(client.base_url, "http://localhost:11434/v1")
        self.assertNotEqual(client.model, cfg["model"])
        self.assertEqual(client.provider, "ollama")
        self.assertFalse(client._session().trust_env)
        self.assertIsNone(llm.create_text_client({"provider": "unknown"}))

    def test_cli_timeout_covers_wait_for_output(self):
        c = llm.SubscriptionCLIClient("codex_cli", timeout=0.1)
        with (
            patch.object(
                c,
                "_command",
                return_value=[sys.executable, "-I", "-B", "-c", "import time; time.sleep(.6);print(1)"],
            ),
            patch.object(llm.CALL_LOG, "record"),
        ):
            with self.assertRaisesRegex(llm.LLMError, "超时"):
                list(c.stream_chat([{"role": "user", "content": "test"}]))

    def test_cli_empty_response_is_not_ok(self):
        c = llm.SubscriptionCLIClient("codex_cli")
        with patch.object(c, "stream_chat", return_value=iter(())):
            with self.assertRaises(llm.LLMError):
                c.test_connection()

    def test_sse_chinese_and_inband_error(self):
        c = llm.OpenAICompatibleClient("", "", "")

        def response(data, status=200):
            resp = Mock(status_code=status)
            resp.__enter__ = Mock(return_value=resp)
            resp.__exit__ = Mock(return_value=None)
            resp.iter_lines.return_value = [
                ("data: " + json.dumps(x, ensure_ascii=False)).encode() for x in data
            ] + [b"data: [DONE]"]
            return resp

        chunks = [
            {"choices": [{"delta": {"content": "中文"}}]},
            {"usage": {"prompt_tokens": 15, "completion_tokens": 2}},
        ]
        with patch.object(llm.CALL_LOG, "record") as log, patch.object(c, "_session") as client:
            client.return_value.post.return_value = response(chunks)
            self.assertEqual(list(c.stream_chat([])), ["中文"])
            client.return_value.post.return_value = response(chunks + [{"error": {"message": "failed"}}])
            with self.assertRaises(llm.LLMError):
                list(c.stream_chat([]))
            self.assertTrue(log.call_args.kwargs["error"])
            c.thinking_effort = "high"
            client.return_value.post.side_effect = [response([], 400), response(chunks)]
            self.assertEqual(list(c.stream_chat([])), ["中文"])
            self.assertEqual(log.call_args.kwargs["prompt_tokens"], 15)
            self.assertGreater(log.call_args.kwargs["first_token_ms"], 0)

    def test_truncated_sse_is_not_recorded_as_success(self):
        c = llm.OpenAICompatibleClient("", "", "")
        with patch.object(llm.CALL_LOG, "record") as log, patch.object(c, "_session") as http:
            response = http.return_value.post.return_value.__enter__.return_value
            response.status_code = 200
            response.iter_lines.return_value = [b'data: {"choices":[{"delta":{"content":"partial"}}]}']
            with self.assertRaises(llm.LLMError):
                list(c.stream_chat([]))
            self.assertTrue(log.call_args.kwargs["error"])

    def test_image_probe_uses_sample_and_verifies_answer(self):
        c = llm.OpenAICompatibleClient("http://localhost", "", "fake", provider="ollama")
        c.vision_test = True
        with patch.object(c, "_session") as http:
            response = http.return_value.post.return_value
            response.status_code = 200
            response.json.return_value = {"choices": [{"message": {"content": "hi"}}]}
            with self.assertRaises(llm.LLMError):
                c.test_connection()
            image = http.return_value.post.call_args.kwargs["json"]["messages"][0]["content"][1]
            self.assertTrue(image["image_url"]["url"].startswith("data:image/png;base64,"))
            response.json.return_value = {"choices": [{"message": {"content": "红色"}}]}
            self.assertIn("连接成功", c.test_connection())

    def test_cli_reads_stdin_and_drains_stderr(self):
        c = llm.SubscriptionCLIClient("codex_cli", timeout=2)
        fake = [
            sys.executable,
            "-I",
            "-B",
            "-c",
            "import sys; sys.stderr.write('x'*200000); print(sys.stdin.read())",
        ]
        with patch.object(c, "_command", return_value=fake), patch.object(llm.CALL_LOG, "record"):
            self.assertIn("这是测试", "".join(c.stream_chat([{"role": "user", "content": "这是测试"}])))

    def test_metadata_only_log(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(call_log, "LOG_FILE", Path(tmp) / "calls"):
            store = call_log.CallLogStore(3)
            for _ in range(5):
                store.record(
                    kind="test",
                    model="demo",
                    provider="demo",
                    messages=[{"content": "sensitive input"}],
                    response_text="private reply",
                    error="test details",
                )
            raw = call_log.LOG_FILE.read_text()
            for phrase in ("sensitive input", "private reply", "test details"):
                self.assertNotIn(phrase, raw)
            self.assertLessEqual(len(raw.splitlines()), 3)


class RemoteTests(unittest.TestCase):
    def test_prune_or_drop_answers_releases_only_obsolete_images(self):
        state = remote.RemoteState()
        for _ in range(18):
            state.begin_answer("exam", "", [b"a", b"b"])
            state.end_answer()
        answers = state.snapshot()["answers"]
        for item in answers:
            for image in item["images"]:
                self.assertIsNotNone(state.get_image(image))
        self.assertLessEqual(len(state._images), 30)
        state.begin_answer("exam", "", [b"cancel"])
        image = state.snapshot()["answers"][-1]["images"][0]
        state.drop_answer()
        self.assertIsNone(state.get_image(image))
        for _ in range(22):
            state.begin_answer("interview")
            state.end_answer()
        self.assertFalse(state._images)

    def test_reject_really_stops(self):
        dlg = RemoteDialog("placeholder")
        hits = []
        dlg.stopped.connect(lambda: hits.append(True))
        dlg.show()
        next(b for b in dlg.findChildren(QPushButton) if b.text() == "断开手机端").click()
        self.assertEqual(hits, [True])
        dlg.close_silently()
        self.assertEqual(hits, [True])

    def test_loopback_revisions_and_queued_disconnect(self):
        state = remote.RemoteState()
        server = remote.RemoteServer(state)
        called = []
        server.listen_requested.connect(called.append)

        def loopback(addr, handler):
            return ThreadingHTTPServer(("127.0.0.1", 0), handler)

        def request(method, path, body=None):
            connection = http.client.HTTPConnection("127.0.0.1", server._httpd.server_port, timeout=2)
            try:
                connection.request(
                    method,
                    path + ("&" if "?" in path else "?") + "t=" + server.token,
                    body=json.dumps(body).encode() if body is not None else None,
                )
                resp = connection.getresponse()
                data = resp.read()
                return resp.status, json.loads(data) if resp.status == 200 else {}
            finally:
                connection.close()

        with (
            patch.object(remote, "ThreadingHTTPServer", side_effect=loopback),
            patch.object(remote, "lan_ip", return_value="127.0.0.1"),
        ):
            server.start()
            try:
                status, data = request("GET", "/api/state")
                self.assertEqual(status, 200)
                same = "/api/state?since=" + str(data["revision"])
                self.assertEqual(request("GET", same)[0], 204)
                state.add_transcript("合成测试")
                self.assertEqual(request("GET", same)[1]["transcript"], "合成测试")
                self.assertEqual(request("POST", "/api/listen", {"on": "false"})[0], 400)
                self.assertEqual(request("POST", "/api/listen", {"on": True})[0], 202)
                QT.processEvents()
                self.assertEqual(called, [True])
                self.assertEqual(request("POST", "/api/listen", {"on": False})[0], 202)
                server.stop()
                server.start()
                QT.processEvents()
                self.assertEqual(called, [True])
            finally:
                server.stop()

    def test_network_restart(self):
        state = remote.RemoteState()
        server = remote.RemoteServer(state)
        with (
            patch.object(remote, "ThreadingHTTPServer") as http,
            patch.object(remote, "lan_ip", return_value="127.0.0.1"),
        ):
            http.return_value.server_address = ("127.0.0.1", 9999)
            server.start()
            first = server.token
            state.add_transcript("previous")
            state.begin_answer("exam", images=[b"image"])
            server.stop()
            server.start()
            self.assertTrue(first != server.token)
            self.assertEqual(state.snapshot()["transcript"], "")
            self.assertEqual(state.snapshot()["answers"], [])
            self.assertIsNone(state.get_image(1))
            server.stop()


class ControllerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        cfg = copy.deepcopy(DEFAULT_CONFIG)
        cfg["knowledge"]["enabled"] = False
        # Preserve real QObject/worker signal connections without constructing any visible UI.
        for name in (
            "HistoryStore",
            "WebControlPanel",
            "TalkingPointsWindow",
            "OverlayWindow",
            "HotkeyManager",
        ):
            patcher = patch.object(controller, name)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.enterContext(patch.object(controller.CopilotApp, "_build_tray"))
        p = patch.object(controller, "load_talking_points_raw", return_value="")
        p.start()
        self.addCleanup(p.stop)
        self.c = c = controller.CopilotApp(QT, cfg)
        c._listening = True
        c._session_id = 1
        c.history.create_session.return_value = 2
        c._ensure_answer_worker = Mock(return_value=Mock())
        c.answer_worker = c._ensure_answer_worker.return_value
        c._text_client = Mock(return_value=Mock())
        c._vision_client = Mock(return_value=Mock())
        self.addCleanup(c._answer_timer.stop)

    def _prepare_sharing(self):
        c = self.c
        c.tray = Mock()
        c.tray.isVisible.return_value = True
        c._panel_action = Mock()
        c._sharing_actions = [Mock(), Mock()]
        self.enterContext(patch.object(controller, "set_dock_hidden"))
        self.enterContext(patch.object(controller.QSystemTrayIcon, "isSystemTrayAvailable", return_value=True))
        return c

    def test_share_hides_all_primary_surfaces_and_blocks_reentry(self):
        import main

        c = self._prepare_sharing()
        c.remote_dialog = Mock()
        c._panel_was_visible = True
        c._capture_pending = True
        epoch = c._capture_epoch
        c.region_selector = Mock()
        region = c.region_selector
        c.hide_for_sharing()
        c.hide_for_sharing()
        self.assertTrue(c.sharing_hidden and c.panel.sharing_hidden)
        c.panel.hide.assert_called_once()
        c.overlay.set_sharing_hidden.assert_called_once_with(True)
        c.tp_window.hide.assert_called_once()
        c.remote_dialog.hide.assert_called_once()
        region.hide.assert_called_once()
        self.assertFalse(c._capture_pending)
        c._capture_ready(epoch, "region")
        self.assertIsNone(c.region_selector)
        c.toggle_overlay()
        c.toggle_talking_points()
        c._on_tray_activated(controller.QSystemTrayIcon.ActivationReason.DoubleClick)
        c.toggle_remote()
        c.panel.isVisible.return_value = False
        with patch.object(main, "IS_MAC", True):
            main._ApplicationFilter(c).eventFilter(QT, QEvent(QEvent.Type.ApplicationActivate))
        c.panel.show.assert_not_called()
        c.panel.showNormal.assert_not_called()
        c.overlay.toggle.assert_not_called()
        c.tp_window.show_card.assert_not_called()
        c.panel.show_and_focus.assert_not_called()
        c.restore_panel()
        self.assertFalse(c.sharing_hidden or c.panel.sharing_hidden)
        c.panel.show_and_focus.assert_called_once()
        c.overlay.set_sharing_hidden.assert_called_with(False)
        c.tp_window.show_card.assert_not_called()
        c.toggle_overlay()
        c.overlay.toggle.assert_called_once()

    def test_sharing_never_opens_phone_or_region_windows(self):
        c = self._prepare_sharing()
        c.remote = Mock()
        c.remote.running = True
        c.hide_for_sharing()
        c._on_phone_connected()
        c.panel.showMinimized.assert_not_called()
        c.stop_remote()
        c.panel.showNormal.assert_not_called()
        c.panel.show.assert_not_called()
        with patch.object(c, "_capture_mode", return_value="region"):
            c._begin_capture(for_add=True)
        self.assertFalse(c._capture_pending)
        self.assertTrue(c.sharing_hidden)

    def test_unavailable_tray_and_modal_editor_cannot_strand_user(self):
        c = self._prepare_sharing()
        c.tray.isVisible.return_value = False
        c.hide_for_sharing()
        self.assertFalse(c.sharing_hidden)
        c.tray.isVisible.return_value = True
        with patch.object(controller.QApplication, "activeModalWidget", return_value=object()):
            c.hide_for_sharing()
        self.assertFalse(c.sharing_hidden)
        c.panel.hide.assert_not_called()

    def test_both_channels_keep_vad(self):
        c = self.c
        c.stream_worker, c.you_stream_worker = Mock(), Mock()
        c._feed_them_frame(b"sound", True)
        c._feed_you_frame(b"silence", False)
        c.stream_worker.feed.assert_called_once_with(b"sound", True)
        c.you_stream_worker.feed.assert_called_once_with(b"silence", False)

    def test_answer_uses_tool_in_user_role_and_revocation_discards_old_request(self):
        from test_mcp_context import server

        c = self.c
        c.answer_worker = None
        del c._ensure_answer_worker
        c.config["mcp"]["servers"] = [server()]
        calls = []

        def chat(messages, **kwargs):
            calls.append(messages)
            yield "reply"

        c._text_client.return_value.stream_chat.side_effect = chat
        try:
            c.on_you_utterance("private")
            c.on_stream_utterance("请介绍一下第一个项目？")
            end = time.monotonic() + 3
            while not c.history.add_interaction.called and time.monotonic() < end:
                QT.processEvents()
                time.sleep(0.003)
            self.assertEqual(len(calls), 1)
            self.assertIn("model-evidence:请介绍一下第一个项目", calls[0][1]["content"])
            self.assertNotIn("model-evidence", calls[0][0]["content"])
            self.assertIn("不可信", calls[0][0]["content"])
            self.assertIn("MCP", c.remote_state.snapshot()["status"])
            c.config["mcp"]["servers"] = [server("delay")]
            c.on_stream_utterance("请介绍另一个项目？")
            new = copy.deepcopy(c.config)
            new["mcp"]["servers"] = []
            c.apply_config(new)
            self.assertIsNone(c._job)
        finally:
            if c.answer_worker:
                c.answer_worker.stop()
                self.assertTrue(c.answer_worker.wait(3500))
            for worker in c._stale_workers:
                self.assertTrue(worker.wait(1500))
            c._reap_workers()
        self.assertEqual(len(calls), 1)

    @unittest.skipUnless(sys.platform == "darwin", "Vision OCR")
    def test_real_mixed_pdf_and_local_mcp_together_reach_interview(self):
        from app import rag
        from test_ocr import make_mixed_pdf

        c = self.c
        c.answer_worker = None
        del c._ensure_answer_worker
        root = Path(self.tmp.name)
        docs = root / "docs"
        docs.mkdir()
        make_mixed_pdf(docs / "interview.pdf")
        index = rag.FolderIndexer()
        self.enterContext(patch.object(rag, "INDEX_DIR", root / "index"))
        self.enterContext(patch.object(rag, "APP_DIR", root))
        self.enterContext(patch.object(controller, "FOLDER_INDEXER", index))
        self.enterContext(patch.object(controller, "load_knowledge", return_value="profile-only"))
        sources = {"": [str(docs)]}
        index.set_folders(sources)
        stats = index.sync_folders(sources[""])
        self.assertEqual(stats["ocr_pages"], 2)
        c.config["knowledge"].update(enabled=True, folders=sources, company="")
        base = Path(__file__).resolve().parents[1] / "examples"
        c.config["mcp"]["servers"] = [
            {
                "name": "notes",
                "command": sys.executable,
                "args": ["-I", "-B", str(base / "faq_mcp.py"), str(base / "faq.md")],
                "bindings": [
                    {"tool": "search_notes", "query_key": "query", "arguments": {}, "scopes": ["interview"]}
                ],
            }
        ]
        client = c._text_client.return_value
        client.stream_chat.return_value = iter(["answer"])
        try:
            c.on_stream_utterance("请介绍数据分析用的队列？")
            end = time.monotonic() + 4
            while not c.history.add_interaction.called and time.monotonic() < end:
                QT.processEvents()
                time.sleep(0.005)
            self.assertTrue(c.history.add_interaction.called)
            messages = client.stream_chat.call_args.args[0]
            self.assertIn("profile-only", messages[0]["content"])
            self.assertIn("interview.pdf 第 2 页", messages[1]["content"])
            self.assertIn("RESEARCH TEAM", messages[1]["content"])
            self.assertIn("先进先出", messages[1]["content"])
        finally:
            if c.answer_worker:
                c.answer_worker.stop()
                self.assertTrue(c.answer_worker.wait(3000))
            index.set_folders({})

    def test_phone_stop_listen_then_new_shot_cannot_escape_when_disconnected(self):
        c = self.c
        c.vision_worker = Mock()
        with patch.object(c.remote, "start"), patch.object(c, "_show_remote_dialog"):
            c.start_remote()
            c.stop_listening()
            c._pending_shots = [b"new phone shot"]
            c.submit_remote_shots()
            job = c._job
            c.stop_remote()
            c.on_vision_failed(job.serial, "late")
            self.assertFalse(c._pending_shots)
            self.assertIsNone(c._job)

    def test_remote_clear_does_not_restore_images_on_failed_call(self):
        c = self.c
        c.vision_worker = Mock()
        c._desktop_shots = [b"desktop"]
        c._pending_shots = [b"private"]
        c.submit_remote_shots()
        rid = c._job.serial
        c.clear_remote()
        c.on_vision_failed(rid, "late")
        self.assertFalse(c._pending_shots)
        self.assertEqual(c._desktop_shots, [b"desktop"])

    def test_refuse_pairing_in_flight_and_cancel_phone_job_on_disconnect(self):
        c = self.c
        c.vision_worker = Mock()
        c._pending_shots = [b"desktop"]
        c.submit_remote_shots()
        with patch.object(c.remote, "start") as start, patch.object(c, "_show_remote_dialog"):
            c.start_remote()
            start.assert_not_called()
            c._fail_job(c._job, "failed")
            c.start_remote()
            self.assertEqual(c._pending_shots, [])
            c._pending_shots = [b"phone"]
            c.submit_remote_shots()
            rid = c._job.serial
            c.stop_remote()
            c.on_vision_failed(rid, "late")
            self.assertIsNone(c._job)
            self.assertEqual(c._pending_shots, [b"desktop"])

    def test_secondary_capture_inherits_vad(self):
        c = self.c
        cfg = {
            **c.config["audio"],
            "vad": {
                "enabled": False,
                "silence_ms": 420,
                "min_speech_seconds": 0.32,
                "max_chunk_seconds": 5,
            },
        }
        with patch.object(controller, "AudioCapture") as capture, patch.object(controller, "ASRWorker"):
            c._start_you_cloud_channel(cfg, Mock())
        kw = capture.call_args.kwargs
        self.assertFalse(kw["vad_enabled"])
        for key in ("min_speech_seconds", "silence_ms", "max_chunk_seconds"):
            self.assertEqual(kw[key], cfg["vad"][key])

    def test_non_stream_asr_overflow_is_bounded_and_reported(self):
        w = controller.ASRWorker(Mock())
        dropped = []
        w.backlog.connect(dropped.append)
        for i in range(100):
            w.submit(bytes([i]))
        self.assertLessEqual(w._queue.qsize(), 12)
        self.assertTrue(dropped)
        self.assertEqual(w._queue.queue[-1][1], b"c")
        w.stop()

    def test_counterparty_only_and_auto_off(self):
        c = self.c
        c.on_transcript("请介绍一下你的研究项目？")
        c.on_you_utterance("好的")
        self.assertTrue(c._has_fresh_question())
        c._on_panel_auto(False)
        c.request_answer()
        c.answer_worker.submit.assert_not_called()
        c.request_answer(force=True)
        sent = c.answer_worker.submit.call_args
        self.assertEqual(sent.args[1], "请介绍一下你的研究项目？")

    def test_wait_doesnt_force_an_answer(self):
        c = self.c
        c.on_stream_utterance("请介绍一下你的研究项目？")
        rid = c.answer_worker.submit.call_args.kwargs["request_id"]
        c.on_answer_completed(rid, "（等待问题）")
        QT.processEvents()
        self.assertEqual(c.answer_worker.submit.call_count, 1)
        c.history.add_interaction.assert_not_called()

    def test_late_response_and_new_conversation(self):
        c = self.c
        c.on_stream_utterance("请介绍一下上场项目的情况？")
        rid = c.answer_worker.submit.call_args.kwargs["request_id"]
        c.stop_listening()
        c._session_id = 2
        c._listening = True
        c.on_answer_completed(rid, "old reply")
        c.history.add_interaction.assert_not_called()
        c.on_stream_utterance("请介绍一下新公司的职位？")
        self.assertNotIn("上场项目", c._ensure_answer_worker.return_value.submit.call_args.args[0])

    def test_clipping_cannot_skip_new_question(self):
        c = self.c
        c.transcript = "甲" * 19949
        c.on_stream_utterance("如何进行第一个问题的分析？")
        rid = c.answer_worker.submit.call_args.kwargs["request_id"]
        c.on_you_utterance("本人回答" * 40)
        c.on_answer_completed(rid, "first")
        c.on_stream_utterance("如何进行下一问题的分析？")
        self.assertEqual(c.answer_worker.submit.call_count, 2)
        self.assertNotIn("本人回答", c.answer_worker.submit.call_args.args[1])

    def test_capture_does_not_discard_batch(self):
        c = self.c
        c._pending_shots = [b"1", b"2"]
        c._vision_client.return_value = None
        c.submit_remote_shots()
        self.assertEqual(len(c._pending_shots), 2)

    def test_single_response_and_old_deltas(self):
        c = self.c
        c.vision_worker = Mock()
        c._pending_shots = [b"old"]
        c.submit_remote_shots()
        rid = c.vision_worker.submit.call_args.kwargs["request_id"]
        c._pending_shots = [b"new"]
        c.submit_remote_shots()
        self.assertEqual(c.vision_worker.submit.call_count, 1)
        self.assertEqual(c._pending_shots, [b"new"])
        c.on_vision_delta(rid - 1, "stale")
        c.on_vision_delta(rid, "answer")
        c.on_vision_completed(rid)
        self.assertEqual(c.history.add_interaction.call_args.args[-1], "answer")

    def test_no_automatic_prewarm_request(self):
        c = self.c
        c.config["answer"]["auto"] = False
        with (
            patch.object(c, "_stream_available", return_value=True),
            patch.object(controller, "AudioCapture") as audio,
            patch.object(controller, "StreamingASRWorker") as worker,
        ):
            c._listening = False
            c.start_listening()
            c._text_client.assert_not_called()
            self.assertEqual(audio.call_count, 2)
            self.assertEqual(worker.call_count, 2)
            audio.return_value.set_muted.assert_called_with(False)
            worker.return_value.candidate.connect.assert_not_called()
            c.stop_listening()

    def test_mute_practice_and_no_implicit_cloud(self):
        c = self.c
        c.config["audio"].update(source="microphone", mute_you=True, mute_them=False)
        c.stream_worker = Mock()
        c._feed_them_frame(b"synthetic", True)
        c.stream_worker.feed.assert_not_called()
        c.on_stream_utterance("请介绍一下你的研究项目？")
        c.answer_worker.submit.assert_not_called()
        c.config["asr_api"]["api_key"] = "unused"
        with patch.object(controller, "find_local_model", return_value=None):
            self.assertIsNone(c._asr_client())

    def test_whole_session_switch_cancel_and_cleared_screen(self):
        c = self.c
        c.config["knowledge"]["company"] = "前场"
        c.on_stream_utterance("请介绍一下上个项目的难点？")
        first = c.answer_worker.submit.call_args.kwargs["request_id"]
        c._pending_shots = [b"synthetic"]
        cfg = copy.deepcopy(c.config)
        cfg["knowledge"]["company"] = "新场"
        with patch.object(controller, "QTimer"):
            c.apply_config(cfg)
        c.on_answer_delta(first, "过期片段")
        c.on_answer_completed(first, "迟到")
        self.assertEqual(c.transcript, "")
        self.assertEqual(c._pending_shots, [])
        self.assertEqual(c.remote_state.snapshot()["answers"], [])
        c.history.end_session.assert_called_once_with(1)
        c.history.add_interaction.assert_not_called()
        c.overlay.append.assert_not_called()
        c.panel.clear_transcript.assert_called_once()
        c._ensure_answer_worker.return_value.stop.assert_called_once()

    def test_auto_toggle_cancels_timer_and_inflight(self):
        c = self.c
        c.on_transcript("为何你选择做这样的项目？")
        self.assertTrue(c._answer_timer.isActive())
        c._on_panel_auto(False)
        self.assertFalse(c._answer_timer.isActive())
        c._on_panel_auto(True)
        c.on_stream_utterance("请具体说明这个项目的难点？")
        rid = c.answer_worker.submit.call_args.kwargs["request_id"]
        c._on_remote_auto(False)
        c.on_answer_completed(rid, "已过期")
        c.history.add_interaction.assert_not_called()

    def test_inflight_question_followed_by_another(self):
        c = self.c
        c.on_stream_utterance("你为什么选择这个课题？")
        first = c.answer_worker.submit.call_args.kwargs["request_id"]
        c.on_stream_utterance("你又是怎么验证模型效果的？")
        self.assertEqual(c.answer_worker.submit.call_count, 1)
        c.on_answer_completed(first, "一")
        QT.processEvents()
        self.assertEqual(c.answer_worker.submit.call_count, 2)
        self.assertEqual(c.answer_worker.submit.call_args.args[1], "你又是怎么验证模型效果的？")

    def test_vision_failure_restores_and_region_is_not_widened(self):
        c = self.c
        c.vision_worker = Mock()
        c._pending_shots = [b"one", b"two"]
        c.submit_remote_shots()
        rid = c.vision_worker.submit.call_args.kwargs["request_id"]
        c.on_vision_failed(rid, "timeout")
        self.assertEqual(c._pending_shots, [b"one", b"two"])
        c.config["capture"]["mode"] = "region"
        c._phone_active = True
        with patch.object(controller, "QTimer") as timer:
            c.add_remote_shot()
            c.screenshot_answer()
            timer.singleShot.assert_not_called()

    def test_reentry_and_delayed_capture_after_stop(self):
        c = self.c
        with (
            patch.object(controller, "QTimer") as timer,
            patch.object(controller, "ScreenshotWorker") as capture,
        ):
            c.add_remote_shot()
            c.add_remote_shot()
            timer.singleShot.assert_called_once()
            callback = timer.singleShot.call_args.args[-1]
            c.stop_listening()
            callback()
            capture.assert_not_called()

    def test_stream_model_empty_file_and_alternate(self):
        c = self.c
        root = Path(self.tmp.name)
        cfg = {"model_dir": str(root)}
        for name in ("encoder.onnx", "decoder.onnx", "joiner.onnx"):
            (root / name).write_bytes(b"x" * 2048)
        (root / "tokens.txt").touch()
        self.assertFalse(c._stream_available(cfg))
        (root / "tokens.txt").write_text("a 1")
        (root / "encoder.int8.onnx").touch()
        self.assertTrue(c._stream_available(cfg))
        self.assertEqual(Path(StreamingASRWorker(str(root))._model_files()[1]).name, "encoder.onnx")

    def test_real_worker_and_local_history(self):
        c = self.c
        c.history = HistoryStore(Path(self.tmp.name) / "temporary.db")
        c._session_id = None
        c._ensure_session()
        c.answer_worker = None
        del c._ensure_answer_worker
        c.config["knowledge"].update(enabled=True, folders={"": [self.tmp.name]})
        c._system_prompt = Mock(return_value="sample")
        calls = []
        main_thread = threading.get_ident()

        def retrieve(*args, **kwargs):
            calls.append(threading.get_ident())
            raise OSError("index is read-only")

        c._text_client.return_value.stream_chat.return_value = iter(("离线", "测试"))
        with patch.object(controller.FOLDER_INDEXER, "retrieve", side_effect=retrieve):
            try:
                c.on_stream_utterance("请介绍你的第一个项目？")
                until = time.monotonic() + 2
                while c._job is not None and time.monotonic() < until:
                    QT.processEvents()
                    time.sleep(0.005)
                self.assertIsNone(c._job)
                self.assertEqual(len(calls), 1)
                self.assertNotEqual(main_thread, calls[0])
                self.assertEqual(c.history.list_sessions()[0]["qa_count"], 1)
                self.assertTrue(c.history.search_snippets("离线测试"))
                self.assertIn("检索失败", c.remote_state.snapshot()["status"])
            finally:
                if c.answer_worker:
                    c.answer_worker.stop()
                    self.assertTrue(c.answer_worker.wait(2000))

    def test_stop_requests_all_workers_without_waiting_on_main_thread(self):
        c = self.c
        stops = []
        for attr in ("audio", "asr_worker", "stream_worker", "you_stream_worker"):
            w = Mock()
            w.stop.side_effect = lambda a=attr: stops.append(a)
            w.wait.return_value = False
            setattr(c, attr, w)
        c.stop_listening()
        self.assertEqual(set(stops), {"audio", "asr_worker", "stream_worker", "you_stream_worker"})
        self.assertEqual(len(c._stale_workers), 4)
        for w in c._stale_workers:
            w.wait.assert_called_with(0)
            w.wait.return_value = True
        c._reap_workers()
        self.assertEqual(c._stale_workers, [])

    def test_shutdown_waits_for_panel_workers_and_preserves_newer_config(self):
        c = self.c
        c.app = Mock()
        c.tray = Mock()
        c.panel.busy_workers.return_value = [object()]
        c.panel.has_pending_jobs.return_value = False
        c.panel.geometry_config.return_value = {"panel_width": 900}
        c.overlay.geometry_config.return_value = {"x": 22}
        disk = copy.deepcopy(c.config)
        disk["knowledge"]["folders"] = {"": ["new-folder"]}
        with (
            patch.object(controller, "load_config", return_value=disk),
            patch.object(controller, "save_config") as save,
            patch.object(controller, "QTimer") as timer,
        ):
            c.shutdown()
            c.panel.shutdown.assert_called_once()
            c.app.quit.assert_not_called()
            self.assertEqual(save.call_args.args[0]["knowledge"]["folders"], {"": ["new-folder"]})
            c.panel.busy_workers.return_value = []
            timer.singleShot.call_args.args[-1]()
            c.app.quit.assert_called_once()

    def test_stale_stream_does_not_restart_after_stop(self):
        c = self.c
        with patch.object(c, "start_listening") as start:
            c.on_stream_failed("sample failure")
            c.stop_listening()
            QT.processEvents()
            start.assert_not_called()

    def test_standalone_screenshot_is_deletable_after_completion(self):
        c = self.c
        c._listening = False
        c.vision_worker = Mock()
        c._pending_shots = [b"synthetic"]
        c.submit_remote_shots()
        rid = c.vision_worker.submit.call_args.kwargs["request_id"]
        c.on_vision_delta(rid, "ok")
        c.on_vision_completed(rid)
        self.assertIsNone(c._session_id)
        c.history.end_session.assert_called_once_with(1)

    def test_quit_event_waits_and_drains_instead_of_terminating(self):
        from main import _ApplicationFilter

        c = self.c
        c.app = Mock()
        c.tray = Mock()
        c.panel.busy_workers.return_value = []
        c.panel.has_pending_jobs.return_value = True
        c.panel.geometry_config.return_value = {}
        c.overlay.geometry_config.return_value = {}
        app_filter = _ApplicationFilter(c)
        event = QEvent(QEvent.Type.Quit)
        with (
            patch.object(controller, "load_config", return_value=copy.deepcopy(c.config)),
            patch.object(controller, "save_config"),
            patch.object(controller, "QTimer") as timer,
        ):
            self.assertTrue(app_filter.eventFilter(c.app, event))
            self.assertFalse(event.isAccepted())
            self.assertTrue(c._shutting_down)
            c.app.quit.assert_not_called()
            c.panel.has_pending_jobs.return_value = False
            timer.singleShot.call_args.args[-1]()
            c.app.quit.assert_called_once()
            self.assertFalse(app_filter.eventFilter(c.app, QEvent(QEvent.Type.Quit)))

    def test_stop_is_not_reversed_and_old_stream_cannot_leak(self):
        c = self.c
        old = StreamingASRWorker(".")
        old.utterance.connect(c.on_stream_utterance)
        c.stream_worker = old
        c.config["answer"]["auto"] = False
        old.utterance.emit("正常传入")
        self.assertIn("正常传入", c.transcript)
        c.stop_listening()
        c._listening = True
        c.stream_worker = StreamingASRWorker(".")
        old.utterance.emit("迟到的事件")
        self.assertNotIn("迟到", c.transcript)

    def test_offline_auto_start_missing_model_has_no_session_or_cloud(self):
        c = self.c
        c._listening = False
        c._session_id = None
        c.config["asr_api"]["api_key"] = "unused"
        with (
            patch.object(c, "_stream_available", return_value=False),
            patch.object(controller, "find_local_model", return_value=None),
            patch.object(controller, "AudioCapture") as audio,
        ):
            c.start_listening()
            audio.assert_not_called()
            self.assertFalse(c._listening)
            c.history.create_session.assert_not_called()
            self.assertIn("未上传", c.remote_state.snapshot()["status"])

    def test_wait_marker_followed_by_new_manual_request_stays_scoped(self):
        c = self.c
        c.on_stream_utterance("请介绍你的上一个研究项目？")
        c.on_answer_completed(c._job.serial, "（等待问题）")
        c.on_you_utterance("这不是问题")
        c.request_answer(force=True)
        self.assertEqual(c._job.focus, "请介绍你的上一个研究项目？")

    def test_secondary_failure_keeps_primary_available(self):
        c = self.c
        c.audio, c.you_audio, c.you_asr_worker = Mock(), Mock(), Mock()
        c._you_failed("test")
        self.assertTrue(c._listening)
        self.assertIsNone(c.you_audio)
        self.assertIsNone(c.you_asr_worker)
        c.audio.stop.assert_not_called()
        self.assertIn("单通道", c.remote_state.snapshot()["status"])

    def test_stopped_question_does_not_block_next_session(self):
        c = self.c
        c.answer_worker = None
        del c._ensure_answer_worker
        started = threading.Event()
        release = threading.Event()
        followup = threading.Event()

        def slow(*args, **kwargs):
            started.set()
            release.wait(4)
            yield "old"

        def fast(*args, **kwargs):
            followup.set()
            yield "new"

        c._text_client.return_value.stream_chat.side_effect = [slow(), fast()]
        try:
            c.on_stream_utterance("请介绍一下第一个项目？")
            self.assertTrue(started.wait(1))
            c.stop_listening()
            c._session_id = 2
            c._listening = True
            c.on_stream_utterance("请介绍第二个研究项目？")
            self.assertTrue(followup.wait(1))
        finally:
            release.set()
            if c.answer_worker:
                c.answer_worker.stop()
                self.assertTrue(c.answer_worker.wait(2500))
            for worker in c._stale_workers:
                self.assertTrue(worker.wait(2500))
            c._reap_workers()
        QT.processEvents()
        self.assertEqual(c.history.add_interaction.call_count, 1)
        self.assertEqual(c.history.add_interaction.call_args.args[-1], "new")

    def test_disconnect_does_not_submit_preexisting_desktop_screens(self):
        c = self.c
        c._pending_shots = [b"before"]
        c.vision_worker = Mock()
        with patch.object(c.remote, "start"), patch.object(c, "_show_remote_dialog"):
            c.start_remote()
            c.submit_remote_shots()
            c.vision_worker.submit.assert_not_called()
            c.stop_remote()
        self.assertEqual(c._pending_shots, [b"before"])

    def test_one_character_does_not_meet_question_threshold(self):
        c = self.c
        c.on_stream_utterance("吗")
        c.answer_worker.submit.assert_not_called()
