"""音频链路只使用合成帧、模拟管道和内存中的模型替身。"""

import io
import sys
import threading
import unittest
import wave
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import numpy as np
from PySide6.QtCore import Qt

from app import asr_local, audio
from app.audio import AudioCapture
from app.streaming_asr import StreamingASRWorker


def frame(level, size=320):
    return np.full(size, level, dtype=np.float32)


def pcm(wav_bytes):
    with wave.open(io.BytesIO(wav_bytes), "rb") as reader:
        return np.frombuffer(reader.readframes(reader.getnframes()), dtype=np.int16)


class CaptureTests(unittest.TestCase):
    def test_already_stopped_capture_never_opens_device(self):
        cap = AudioCapture()
        cap.stop()
        with (
            patch.object(audio.platform_mac, "IS_MAC", True),
            patch.object(cap, "_run_mac_loopback", return_value=True) as start,
        ):
            cap.run()
        start.assert_not_called()

    def read(self, capture, blocks):
        seq = iter(blocks)

        def next_block():
            block = next(seq, None)
            if block is None:
                capture.stop()
            elif callable(block):
                return block()
            return block

        return next_block

    def test_vad_mute_discards_partial_phrase_and_muted_frames(self):
        cap = AudioCapture(min_speech_seconds=0.06, silence_ms=100)
        out = []
        cap.chunk_ready.connect(out.append)
        vad = SimpleNamespace(is_speech=lambda data, rate: any(data))
        blocks = (
            [frame(0.2)] * 4
            + [lambda: (cap.set_muted(True), frame(0.3))[1]]
            + [frame(0.4)] * 6
            + [lambda: (cap.set_muted(False), frame(0.5))[1]]
            + [frame(0.8)] * 4
            + [frame(0)] * 5
        )
        with patch.object(cap, "_make_vad", return_value=vad):
            cap._run_with_reader(self.read(cap, blocks))
        self.assertEqual(len(out), 1)
        self.assertEqual(set(pcm(out[0])), {0, int(0.8 * 32767)})

    def test_window_mute_clears_buffer_and_preserves_remainders(self):
        cap = AudioCapture(chunk_seconds=0.2, vad_enabled=False)
        out = []
        cap.chunk_ready.connect(out.append)
        blocks = [
            frame(0.2, 1600),
            lambda: (cap.set_muted(True), frame(0.3))[1],
            frame(0.4, 3200),
            lambda: (cap.set_muted(False), frame(0.5))[1],
            frame(0.8, 4000),
            frame(0.8, 2400),
        ]
        cap._run_with_reader(self.read(cap, blocks))
        self.assertEqual(len(out), 2)
        for chunk in out:
            self.assertEqual(set(pcm(chunk)), {int(0.8 * 32767)})
            self.assertEqual(len(pcm(chunk)), 3200)

    def test_stream_only_preserves_vad_flag_and_flushes_partial_frame(self):
        cap = AudioCapture(stream_only=True, samplerate=48000)
        out = []
        cap.stream_frame.connect(lambda data, voiced: out.append((len(data), voiced)))
        vad = SimpleNamespace(is_speech=lambda data, rate: any(data))
        blocks = [
            frame(0.5, 130),
            lambda: (cap.set_muted(True), frame(0.5))[1],
            frame(0.6),
            lambda: (cap.set_muted(False), frame(0.6))[1],
            frame(0),
            frame(0.9),
        ]
        with patch.object(cap, "_make_vad", return_value=vad):
            cap._run_with_reader(self.read(cap, blocks))
        self.assertEqual(out, [(640, False), (640, True)])

    def test_stream_without_vad_reports_failure(self):
        cap = AudioCapture(stream_only=True)
        with patch.object(cap, "_make_vad", return_value=None):
            with self.assertRaisesRegex(RuntimeError, "VAD"):
                cap._run_with_reader(self.read(cap, []))

    def test_eof_reports_failure_once_and_does_not_spin(self):
        for vad in (None, Mock()):
            with self.subTest(vad=bool(vad)):
                cap = AudioCapture()
                errors = []
                cap.failed.connect(errors.append)
                proc = Mock()
                proc.stdout.read.side_effect = [b"", AssertionError("read after EOF")]
                proc.stderr = io.BytesIO(b"STREAM_ERROR:stopped")
                proc.poll.return_value = proc.returncode = 2
                with (
                    patch.object(audio.platform_mac, "find_mac_helper", return_value="fake"),
                    patch.object(audio.platform_mac, "check_permissions", return_value={"screen": True}),
                    patch.object(audio.subprocess, "Popen", return_value=proc),
                    patch.object(cap, "_make_vad", return_value=vad),
                ):
                    self.assertTrue(cap._run_mac_loopback())
                self.assertEqual(len(errors), 1)
                self.assertIn("STREAM_ERROR:stopped", errors[0])
                self.assertEqual(proc.stdout.read.call_count, 1)

    def test_stop_during_permission_probe_never_spawns_helper(self):
        cap = AudioCapture()

        def permission():
            cap.stop()
            return {"screen": True}

        with (
            patch.object(audio.platform_mac, "find_mac_helper", return_value="fake"),
            patch.object(audio.platform_mac, "check_permissions", side_effect=permission),
            patch.object(audio.subprocess, "Popen") as start,
        ):
            cap._run_mac_loopback()
        start.assert_not_called()


class StreamTests(unittest.TestCase):
    def test_stop_real_qthread_waiting_for_audio(self):
        worker = StreamingASRWorker(".")
        ready = threading.Event()
        errors = []
        worker.ready.connect(ready.set, Qt.DirectConnection)
        worker.failed.connect(errors.append, Qt.DirectConnection)
        files = (str(Path(__file__).resolve()),) * 4
        fake = SimpleNamespace(OnlineRecognizer=SimpleNamespace(from_transducer=lambda **kw: Mock()))
        with (
            patch.object(worker, "_model_files", return_value=files),
            patch.dict(sys.modules, {"sherpa_onnx": fake}),
        ):
            worker.start()
            try:
                self.assertTrue(ready.wait(2))
            finally:
                worker.stop()
                self.assertTrue(worker.wait(3000))
        self.assertFalse(worker.isRunning())
        self.assertEqual(errors, [])

    def run_with_fake(self, worker, rec):
        files = (str(Path(__file__).resolve()),) * 4
        sherpa = SimpleNamespace(OnlineRecognizer=SimpleNamespace(from_transducer=lambda **kw: rec))
        with (
            patch.object(worker, "_model_files", return_value=files),
            patch.dict(sys.modules, {"sherpa_onnx": sherpa}),
        ):
            worker.run()

    def test_reset_discards_pending_and_inflight_audio(self):
        worker = StreamingASRWorker(".")
        rec = Mock()
        rec.is_ready.return_value = False
        out = []
        worker.partial.connect(out.append)
        seen = []

        def result(stream):
            seen.append(stream)
            if len(seen) == 1:
                worker.reset_stream()
                worker.feed(b"\x03\x00", True)
                worker._queue.put(None)
                return "discard"
            return "keep"

        rec.get_result.side_effect = result
        rec.create_stream.side_effect = [Mock(), Mock()]
        worker.feed(b"\x01\x00", True)
        worker.feed(b"\x02\x00", False)
        self.run_with_fake(worker, rec)
        self.assertEqual(out, ["keep"])
        self.assertEqual(len(seen), 2)
        self.assertIsNot(seen[0], seen[1])

    def test_reset_during_decode_ignores_old_failure(self):
        worker = StreamingASRWorker(".")
        rec = Mock()
        rec.is_ready.return_value = False
        old, new = Mock(), Mock()
        errors, partials = [], []
        worker.failed.connect(errors.append)
        worker.partial.connect(partials.append)

        def stale_decode(*args):
            worker.reset_stream()
            worker.feed(b"\x03\x00", True)
            worker._queue.put(None)
            raise ValueError("stale")

        old.accept_waveform.side_effect = stale_decode
        rec.create_stream.side_effect = [old, new]
        rec.get_result.return_value = "new"
        worker.feed(b"\x01\x00", True)
        self.run_with_fake(worker, rec)
        self.assertEqual(errors, [])
        self.assertEqual(partials, ["new"])

    def test_decode_error_reported_and_stop_suppresses_late_failure(self):
        for stop in (True, False):
            with self.subTest(stop=stop):
                worker = StreamingASRWorker(".")
                errors = []
                worker.failed.connect(errors.append)
                rec = Mock()

                def fail(stream, worker=worker, stop=stop):
                    if stop:
                        worker.stop()
                    raise ValueError("decoder")

                rec.is_ready.side_effect = fail
                worker.feed(b"\x01\x00", True)
                worker._queue.put(None)
                self.run_with_fake(worker, rec)
                self.assertEqual(len(errors), 0 if stop else 1)
                if errors:
                    self.assertIn("decoder", errors[0])


class LocalModelTests(unittest.TestCase):
    def test_discovery_is_read_only_and_accepts_cached_snapshots(self):
        root = Path("/mock-only/models")
        cache = root / "models--Systran--faster-whisper-small" / "snapshots" / "revision"
        for variant in (root / "faster-whisper-small", root, cache, None):
            with self.subTest(variant=variant):

                def is_file(p, variant=variant):
                    return p.parent == variant and p.name in ("model.bin", "config.json", "tokenizer.json")

                def glob(p, pattern):
                    return iter(
                        [
                            x
                            for x in (cache, cache / "model.bin")
                            if x.is_relative_to(p) and x.relative_to(p).match(pattern)
                        ]
                    )

                with (
                    patch.object(Path, "is_file", is_file),
                    patch.object(Path, "glob", glob),
                    patch.object(Path, "stat", return_value=SimpleNamespace(st_size=2048)),
                    patch.object(Path, "mkdir", side_effect=AssertionError("mkdir")),
                ):
                    self.assertEqual(asr_local.find_local_model("small", str(root)), variant)

    def test_missing_model_never_downloads_or_creates_directory(self):
        fake = SimpleNamespace(WhisperModel=Mock())
        with (
            patch.object(Path, "is_file", return_value=False),
            patch.object(Path, "glob", return_value=iter(())),
            patch.object(Path, "mkdir", side_effect=AssertionError("mkdir")),
            patch.dict(sys.modules, {"faster_whisper": fake}),
        ):
            client = asr_local.LocalWhisperASR(download_root="/mock-only/empty")
            with self.assertRaisesRegex(RuntimeError, "Whisper"):
                client._ensure_model()
        fake.WhisperModel.assert_not_called()

    def test_concurrent_first_load_shares_one_local_model(self):
        entered = threading.Event()
        release = threading.Event()
        loaded = []

        def create(*args, **kwargs):
            entered.set()
            release.wait(2)
            return object()

        fake = SimpleNamespace(WhisperModel=Mock(side_effect=create))
        client = asr_local.LocalWhisperASR()
        with (
            patch.object(asr_local, "find_local_model", return_value=Path("/mock-only/model")),
            patch.dict(sys.modules, {"faster_whisper": fake}),
        ):
            threads = [
                threading.Thread(target=lambda: loaded.append(client._ensure_model())) for _ in range(2)
            ]
            threads[0].start()
            self.assertTrue(entered.wait(1))
            threads[1].start()
            release.set()
            for thread in threads:
                thread.join(2)
        fake.WhisperModel.assert_called_once()
        self.assertTrue(fake.WhisperModel.call_args.kwargs["local_files_only"])
        self.assertEqual(len(loaded), 2)
        self.assertIs(loaded[0], loaded[1])
