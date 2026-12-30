"""Offline checks for environment reporting and synthetic HTTP range responses."""

import copy
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtWidgets import QApplication

from app import setup
from app.config import DEFAULT_CONFIG


class SetupTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.enterContext(patch.object(setup, "APP_DIR", self.root))
        self.enterContext(patch.object(setup, "config_path", return_value=self.root / "config.json"))
        self.platform = self.enterContext(patch.object(setup, "platform_mac"))
        self.platform.IS_MAC = True
        self.platform.find_mac_helper.return_value = self.root / "helper"
        self.platform.check_permissions.return_value = {"screen": True, "microphone": "authorized"}
        self.platform.list_audio_inputs.return_value = [{"name": "麦克风"}]
        self.platform.find_virtual_loopback_name.return_value = ""
        self.find_spec = self.enterContext(patch("importlib.util.find_spec", return_value=object()))
        self.which = self.enterContext(patch("shutil.which", return_value=None))
        self.config = copy.deepcopy(DEFAULT_CONFIG)
        self.config["asr_local"]["download_root"] = str(self.root / "whisper")
        self.config["asr_stream"]["enabled"] = False
        self.config["asr_local"]["enabled"] = False
        self.config["asr_api"]["api_key"] = "dummy"
        self.config["text_api"] = {
            "provider": "ollama",
            "base_url": "http://localhost:11434/v1",
            "model": "demo",
            "api_key": "",
        }

    def failures(self):
        return [r.title for r in setup.check_environment(self.config) if r.level == "fail"]

    def test_local_provider_and_explicit_cloud_asr_need_no_streaming_model_or_text_key(self):
        self.assertEqual(self.failures(), [])
        self.config["text_api"]["base_url"] = "https://example.invalid/v1"
        self.config["text_api"]["api_key"] = "dummy"
        self.assertTrue(any("文本" in title for title in self.failures()))
        self.config["text_api"]["provider"] = "openai_compatible"
        self.assertEqual(self.failures(), [])
        self.config["text_api"]["api_key"] = ""
        self.assertTrue(any("Key" in title for title in self.failures()))

    def test_subscription_checks_executable_without_launch_or_cloud_key(self):
        for provider, binary in (("codex_cli", "codex"), ("claude_cli", "claude")):
            with self.subTest(provider=provider):
                self.config["text_api"] = {"provider": provider}
                self.which.return_value = f"/mock/{binary}"
                self.assertEqual(self.failures(), [])
                self.which.assert_any_call(binary)
                self.which.return_value = None
                self.assertTrue(any("文本" in name for name in self.failures()))

    def test_selected_asr_needs_local_components_or_explicit_cloud_settings(self):
        self.config["asr_api"]["api_key"] = ""
        self.assertTrue(any("语音" in title for title in self.failures()))
        self.config["asr_local"]["enabled"] = True
        self.config["asr_api"]["api_key"] = "dummy"
        self.assertTrue(any("语音" in title for title in self.failures()))
        model = self.root / "whisper"
        model.mkdir()
        for name in ("model.bin", "tokenizer.json", "config.json"):
            (model / name).write_bytes(b"demo")
        self.assertEqual(self.failures(), [])
        (model / "model.bin").write_bytes(b"")
        self.assertTrue(any("语音" in title for title in self.failures()))
        (model / "model.bin").write_bytes(b"demo")
        self.config["asr_stream"]["enabled"] = True
        self.assertEqual(self.failures(), [])
        self.find_spec.return_value = None
        self.assertTrue(any("语音" in title for title in self.failures()))

    def test_onboarding_detects_speech_path_without_device_checks(self):
        self.assertEqual(setup.speech_setup_state(self.config), "cloud")
        self.config["asr_local"]["enabled"] = True
        self.assertEqual(setup.speech_setup_state(self.config), "missing")
        with patch.object(setup, "find_local_model", return_value=self.root):
            self.assertEqual(setup.speech_setup_state(self.config), "whisper")
        self.config["asr_stream"]["enabled"] = True
        with patch.object(setup, "_model_missing", return_value=[]):
            self.assertEqual(setup.speech_setup_state(self.config), "stream")
        with patch.object(setup, "_model_missing", side_effect=PermissionError):
            self.assertEqual(setup.speech_setup_state(self.config), "unknown")
        self.platform.check_permissions.assert_not_called()
        self.platform.list_audio_inputs.assert_not_called()

    def test_dual_capture_reports_denied_microphone(self):
        self.platform.check_permissions.return_value = {"screen": True, "microphone": "denied"}
        results = setup.check_environment(self.config)
        self.assertTrue(any("麦克风" in r.title and r.level != "ok" for r in results))

    def test_enabled_stream_needs_tokens_and_vad(self):
        stream = self.root / "demo-stream"
        stream.mkdir()
        for name in ("encoder.onnx", "decoder.onnx", "joiner.onnx"):
            (stream / name).write_bytes(b"x" * 2048)
        (stream / "tokens.txt").write_bytes(b"")
        self.config["asr_stream"].update(enabled=True, model_dir=str(stream))
        self.config["asr_api"]["api_key"] = ""
        self.assertIn("tokens.txt", setup._model_missing(stream))
        (stream / "tokens.txt").write_bytes(b"a 1")
        self.assertEqual(self.failures(), [])
        self.find_spec.side_effect = lambda name: None if name == "webrtcvad" else object()
        self.assertTrue(any("语音" in title for title in self.failures()))


class DownloadTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.item = setup.PackageFile("tokens.txt", 6)
        self.pkg = setup.Package("demo", "demo", "unit/test", "demo", (self.item,))
        self.dest = Path(tmp.name) / self.item.name
        self.part = self.dest.with_suffix(".txt.part")
        self.worker = setup.DownloadWorker([self.pkg])
        self.open = self.enterContext(patch.object(setup.urllib.request, "urlopen"))
        self.enterContext(patch.object(setup.time, "sleep"))

    @staticmethod
    def response(status, range_header, chunks):
        response = Mock(status=status, headers={"Content-Range": range_header})
        response.read.side_effect = chunks
        handle = Mock()
        handle.__enter__ = Mock(return_value=response)
        handle.__exit__ = Mock(return_value=False)
        return handle

    def test_dialog_accept_and_escape_cannot_dispose_active_worker(self):
        qt = QApplication.instance() or QApplication([])
        with (
            patch.object(setup.SetupDialog, "_refresh_checks"),
            patch.object(setup.QMessageBox, "information"),
        ):
            dialog = setup.SetupDialog(copy.deepcopy(DEFAULT_CONFIG))
            worker = Mock()
            worker.isRunning.return_value = True
            dialog._worker = worker
            finished = []
            dialog.finished.connect(finished.append)
            dialog.accept()
            dialog.reject()
            self.assertEqual(finished, [])
            worker.isRunning.return_value = False
            dialog.reject()
            self.assertEqual(len(finished), 1)
            dialog.deleteLater()
            qt.processEvents()

    def test_resume_after_mirror_interrupted_mid_body(self):
        self.part.write_bytes(b"ab")
        self.open.side_effect = [
            self.response(206, "bytes 2-5/6", [b"cd", OSError("网络中断")]),
            self.response(206, "bytes 4-5/6", [b"ef", b""]),
        ]
        self.worker._fetch(self.pkg, self.item, self.dest, 0, 6)
        ranges = [call.args[0].get_header("Range") for call in self.open.call_args_list]
        self.assertEqual(ranges, ["bytes=2-", "bytes=4-"])
        self.assertEqual(self.dest.read_bytes(), b"abcdef")

    def test_invalid_range_and_oversized_response_do_not_corrupt_partial_file(self):
        self.part.write_bytes(b"ab")
        self.open.side_effect = [
            self.response(206, "bytes 0-3/6", [b"cdef", b""]),
            self.response(206, "bytes 2-5/6", [b"cdefghi", b""]),
        ]
        with self.assertRaises(RuntimeError):
            self.worker._fetch_once(self.pkg, self.item, self.part, 0, 6)
        self.assertEqual(self.part.read_bytes(), b"ab")

    def test_complete_partial_does_not_request_invalid_range(self):
        self.part.write_bytes(b"abcdef")
        self.open.side_effect = AssertionError("完整文件不应发请求")
        self.worker._fetch(self.pkg, self.item, self.dest, 0, 6)
        self.open.assert_not_called()
        self.assertEqual(self.dest.read_bytes(), b"abcdef")

    def test_server_ignoring_range_restarts_safely(self):
        self.part.write_bytes(b"ab")
        self.open.return_value = self.response(200, "", [b"abcdef", b""])
        self.worker._fetch(self.pkg, self.item, self.dest, 0, 6)
        self.assertEqual(self.dest.read_bytes(), b"abcdef")
