"""离线验证后台任务的身份、取消和范围限制。"""

import json
import queue
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from PySide6.QtCore import Qt

from app import capture, hotkeys
from app.workers import ASRWorker, AnswerWorker, ScreenshotWorker, VisionWorker


def drain(worker):
    # 同步运行单轮事件序列，无需启动 GUI 或等待定时器。
    get = worker._queue.get

    def read(block=True, timeout=None):
        if not block:
            return get(False)
        try:
            return get(False)
        except queue.Empty:
            return None

    with patch.object(worker._queue, "get", read):
        worker.run()


def record(worker):
    events = []
    for name in ("answer_started", "vision_started", "delta", "completed", "failed"):
        signal = getattr(worker, name, None)
        if signal is not None:
            signal.connect(lambda *args, key=name: events.append((key, *args)))
    return events


class RequestTests(unittest.TestCase):
    def test_empty_recognition_has_a_terminal_event(self):
        client = Mock()
        client.transcribe.return_value = "  "
        worker = ASRWorker(client)
        silent = []
        worker.empty.connect(lambda: silent.append(True))
        worker.submit(b"quiet")
        drain(worker)
        self.assertEqual(silent, [True])

    def test_real_qthread_stops_after_transcriber_returns(self):
        entered, release = threading.Event(), threading.Event()
        client = Mock()

        def transcribe(*args, **kwargs):
            entered.set()
            release.wait(2)
            return "late"

        client.transcribe.side_effect = transcribe
        worker = ASRWorker(client)
        events = []
        worker.transcribed.connect(events.append, Qt.DirectConnection)
        worker.failed.connect(events.append, Qt.DirectConnection)
        worker.submit(b"first")
        worker.submit(b"second")
        worker.start()
        try:
            self.assertTrue(entered.wait(2))
        finally:
            worker.stop()
            release.set()
            self.assertTrue(worker.wait(3000))
        self.assertFalse(worker.isRunning())
        self.assertEqual(events, [])
        client.transcribe.assert_called_once()

    def test_asr_reset_invalidates_queue_and_still_accepts_new_audio(self):
        client = Mock()
        worker = ASRWorker(client)
        results = []
        worker.transcribed.connect(results.append)

        def transcribe(wav, **kwargs):
            if wav == b"first":
                worker.reset_stream()
                worker.submit(b"new")
            return wav.decode("ascii")

        client.transcribe.side_effect = transcribe
        worker.submit(b"first")
        worker.submit(b"old")
        drain(worker)
        self.assertEqual(results, ["new"])
        self.assertEqual(client.transcribe.call_count, 2)

    def test_cancel_before_dequeue_does_not_call_models(self):
        client = Mock()
        client.stream_chat.return_value = ["stale"]
        client.stream_vision.return_value = ["stale"]
        for worker, data in ((AnswerWorker(client, "one"), "q"), (VisionWorker(client, "two"), b"image")):
            with self.subTest(worker=type(worker).__name__):
                events = record(worker)
                worker.submit(data)
                worker.cancel()
                drain(worker)
                self.assertEqual(events, [])
        client.stream_chat.assert_not_called()
        client.stream_vision.assert_not_called()

    def test_cancel_or_stop_while_streaming_suppresses_late_events(self):
        for cls in (AnswerWorker, VisionWorker):
            for operation in ("stop", "cancel"):
                with self.subTest(cls=cls.__name__, operation=operation):
                    client = Mock()
                    worker = cls(client, "prompt")
                    events = record(worker)

                    def stream(*args, worker=worker, operation=operation, **kwargs):
                        yield "first"
                        getattr(worker, operation)()
                        if operation == "stop":
                            yield "late"

                    client.stream_chat = client.stream_vision = stream
                    worker.submit("q" if cls is AnswerWorker else b"image", request_id=7)
                    drain(worker)
                    self.assertEqual(events[1:], [("delta", 7, "first")])

    def test_new_request_supersedes_inflight_stream(self):
        client = Mock()
        worker = AnswerWorker(client, "system")
        events = record(worker)

        def stream(messages, **kwargs):
            if "old" in messages[-1]["content"]:
                worker.submit("new", request_id=2)
                yield "ignored"
            else:
                yield "new answer"

        client.stream_chat = stream
        worker.submit("old", request_id=1)
        drain(worker)
        self.assertEqual(
            events,
            [
                ("answer_started", 1),
                ("answer_started", 2),
                ("delta", 2, "new answer"),
                ("completed", 2, "new answer"),
            ],
        )

    def test_rag_deferred_and_configuration_bound_at_submit(self):
        client = Mock()
        client.stream_chat.return_value = ["yes"]
        worker = AnswerWorker(client, "initial")
        events = record(worker)
        loader = Mock(return_value="local context")
        worker.submit("question", request_id=17, rag_loader=loader)
        loader.assert_not_called()
        worker.client, worker.system_prompt = Mock(), "changed"
        drain(worker)
        loader.assert_called_once_with()
        messages = client.stream_chat.call_args.args[0]
        self.assertEqual(messages[0]["content"], "initial")
        self.assertIn("local context", messages[1]["content"])
        self.assertEqual(events, [("answer_started", 17), ("delta", 17, "yes"), ("completed", 17, "yes")])

    def test_rag_failure_terminates_task(self):
        client = Mock()
        worker = AnswerWorker(client, "system")
        events = record(worker)
        worker.submit("question", request_id=18, rag_loader=Mock(side_effect=RuntimeError("index failed")))
        drain(worker)
        client.stream_chat.assert_not_called()
        self.assertEqual(events[-1], ("failed", 18, "index failed"))

    def test_cancel_in_rag_prevents_submission(self):
        client = Mock()
        worker = AnswerWorker(client, "system")
        events = record(worker)
        worker.submit("question", request_id=19, rag_loader=worker.cancel)
        drain(worker)
        client.stream_chat.assert_not_called()
        self.assertFalse(any(event[0] != "answer_started" for event in events))

    def test_vision_single_latest_and_empty_failure(self):
        for output in ([], ["   "], ["result"]):
            with self.subTest(output=output):
                client = Mock()
                client.stream_vision.return_value = output
                worker = VisionWorker(client, "initial")
                events = record(worker)
                worker.submit(b"old", request_id=9)
                worker.submit(b"new", request_id=10)
                worker.client, worker.system_prompt = Mock(), "changed"
                drain(worker)
                client.stream_vision.assert_called_once()
                self.assertEqual(client.stream_vision.call_args.args[0], [b"new"])
                self.assertEqual(client.stream_vision.call_args.kwargs["system_prompt"], "initial")
                self.assertEqual(events[0], ("vision_started", 10))
                if output == ["result"]:
                    self.assertEqual(events[1:], [("delta", 10, "result"), ("completed", 10)])
                else:
                    self.assertEqual(events[-1][:2], ("failed", 10))
                    self.assertFalse(any(event[0] == "completed" for event in events))

    def test_stopping_asr_suppresses_success_and_failure(self):
        for success in (True, False):
            with self.subTest(success=success):
                client = Mock()
                worker = ASRWorker(client)
                events = []
                worker.transcribed.connect(events.append)
                worker.failed.connect(events.append)

                def transcribe(*args, worker=worker, success=success, **kwargs):
                    worker.stop()
                    if not success:
                        raise RuntimeError("old error")
                    return "old response"

                client.transcribe = transcribe
                worker.submit(b"wav")
                worker.run()
                self.assertEqual(events, [])


class InputSafetyTests(unittest.TestCase):
    def test_hotkey_registration_error_does_not_fire_action(self):
        manager = hotkeys.HotkeyManager({"quit": "bad", "screenshot": "ok"})
        events = []
        manager.quit.connect(lambda: events.append("quit"))
        manager.screenshot.connect(lambda: events.append("screenshot"))
        manager.failed.connect(lambda msg: events.append("error"))
        lines = [
            json.dumps({"action": "quit", "error": "OSStatus 1", "combo": "bad"}),
            "[]",
            "not JSON",
            json.dumps({"action": "screenshot"}),
        ]
        immediate = SimpleNamespace(Thread=lambda target, daemon: SimpleNamespace(start=target))
        with (
            patch.object(hotkeys.platform_mac, "find_mac_helper", return_value="fake"),
            patch.object(hotkeys.subprocess, "Popen", return_value=SimpleNamespace(stdout=lines)),
            patch.object(hotkeys, "threading", immediate),
        ):
            manager._start_mac()
        self.assertEqual(events, ["error", "screenshot"])

    def test_missing_scope_never_grabs_desktop(self):
        for mode, region in (
            ("window", None),
            ("region", None),
            ("unknown", None),
            ("region", (3, 4, 3, 5)),
        ):
            with self.subTest(mode=mode, region=region):
                worker = ScreenshotWorker(mode, region)
                errors = []
                worker.failed.connect(errors.append)
                with (
                    patch.object(capture, "active_window_rect", return_value=None),
                    patch.object(capture, "grab_screen", return_value=b"fake") as grab,
                ):
                    worker.run()
                grab.assert_not_called()
                self.assertEqual(len(errors), 1)

    def test_valid_full_window_region_scopes(self):
        rect = (-320, 0, -20, 40)
        for mode, region in (("full", None), ("window", None), ("region", rect)):
            with self.subTest(mode=mode):
                worker = ScreenshotWorker(mode, region)
                images = []
                worker.ready.connect(images.append)
                with (
                    patch.object(capture, "active_window_rect", return_value=rect),
                    patch.object(capture, "grab_screen", return_value=b"fake") as grab,
                ):
                    worker.run()
                grab.assert_called_once_with(None if mode == "full" else rect)
                self.assertEqual(images, [b"fake"])
