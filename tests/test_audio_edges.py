"""用合成帧和虚拟设备复核音频、截图及快捷键的边界条件。"""

import io
import sys
import unittest
import wave
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

import numpy as np
from PySide6.QtCore import QRect
from PySide6.QtGui import QGuiApplication

from app import capture, hotkeys
from app.audio import AudioCapture
from app.streaming_asr import StreamingASRWorker


class DelayedRecognizer:
    """模拟最后一个字滞留在解码器，完成输入并解码后才能读到。"""

    def __init__(self):
        self.streams = []
        self.accepted = []

    def create_stream(self):
        stream = SimpleNamespace(padded=False, finished=False, drained=False)

        def accept(rate, samples):
            self.accepted.append(len(samples))
            if len(samples) > 320 and not samples.any():
                stream.padded = True

        stream.accept_waveform = accept
        stream.input_finished = lambda: setattr(stream, "finished", True)
        self.streams.append(stream)
        return stream

    def is_ready(self, stream):
        return stream.finished and stream.padded and not stream.drained

    def decode_stream(self, stream):
        stream.drained = True

    def get_result(self, stream):
        return "请介绍项目" if stream.drained else "请介绍项"

    def reset(self, stream):
        pass


class EndpointTests(unittest.TestCase):
    def run_stream(self, phases, *, minimum=100, grace=100, recognizer=None, expect_error=False):
        worker = StreamingASRWorker(
            ".", min_speech_ms=minimum, endpoint_silence_ms=100, endpoint_grace_ms=grace
        )
        rec = recognizer or DelayedRecognizer()
        events, errors = [], []
        worker.utterance.connect(events.append)
        worker.failed.connect(errors.append)
        for count in phases:
            for _ in range(abs(count)):
                worker.feed((b"\x01\x00" if count > 0 else b"\x00\x00") * 320, count > 0)
        worker._queue.put_nowait(None)
        sherpa = SimpleNamespace(OnlineRecognizer=SimpleNamespace(from_transducer=lambda **kw: rec))
        with (
            patch.object(worker, "_model_files", return_value=(__file__,) * 4),
            patch.dict(sys.modules, {"sherpa_onnx": sherpa}),
        ):
            worker.run()
        if expect_error:
            self.assertEqual(len(errors), 1)
            self.assertIn("解码", errors[0])
        else:
            self.assertEqual(errors, [])
        return events

    def test_drain_each_confirmed_sentence_including_its_last_character(self):
        rec = DelayedRecognizer()
        events = self.run_stream([5, -10, 5, -10], recognizer=rec)
        self.assertEqual(events, ["请介绍项目", "请介绍项目"])
        self.assertEqual(sum(stream.drained for stream in rec.streams), 2)

    def test_speech_resuming_during_grace_is_one_sentence(self):
        rec = DelayedRecognizer()
        self.assertEqual(self.run_stream([5, -8, 5, -10], recognizer=rec), ["请介绍项目"])
        self.assertEqual(sum(stream.finished for stream in rec.streams), 1)

    def test_distant_short_sounds_do_not_add_up_to_speech(self):
        self.assertEqual(self.run_stream([3, -15, 3, -15]), [])

    def test_idle_silence_keeps_a_short_preroll_without_continuous_decoding(self):
        rec = DelayedRecognizer()
        self.assertEqual(self.run_stream([-500, 5, -10], recognizer=rec), ["请介绍项目"])
        total_frames = (sum(rec.accepted) - 8000) // 320
        self.assertLessEqual(total_frames, 25)
        self.assertGreater(total_frames, 15)

    def test_decoder_that_never_consumes_a_frame_reports_failure(self):
        rec = DelayedRecognizer()
        # 旧逻辑会无限循环。留出模拟上限，防止回归时挂起测试进程。
        attempts = iter(range(200))
        rec.is_ready = lambda stream: next(attempts, None) is not None
        self.assertEqual(self.run_stream([1], recognizer=rec, expect_error=True), [])
        self.assertIsNotNone(next(attempts, None))

    def test_duration_thresholds_are_not_rounded_down(self):
        self.assertEqual(self.run_stream([5, -10], minimum=101), [])
        self.assertEqual(self.run_stream([5, -7], grace=50), [])

    def test_overflow_discards_stale_decoder_and_keeps_recent_contiguous_audio(self):
        worker = StreamingASRWorker(".")
        warnings = []
        worker.backlog.connect(warnings.append)
        initial = worker._generation
        count = worker._queue.maxsize + 1
        for i in range(count):
            worker.feed(i.to_bytes(2, "little") * 320, True)
        items = [worker._queue.get_nowait() for _ in range(worker._queue.qsize())]
        self.assertNotEqual(initial, worker._generation)
        self.assertEqual(len(warnings), 1)
        self.assertIn("积压", warnings[0])
        self.assertTrue(0 < len(items) <= 50)
        self.assertTrue(all(item[0] == worker._generation for item in items))
        self.assertEqual(worker._dropped, count - len(items))
        self.assertEqual(
            [int.from_bytes(item[1][:2], "little") for item in items],
            list(range(count - len(items), count)),
        )


class AudioSourceTests(unittest.TestCase):
    def test_non_streaming_vad_respects_silence_and_minimum_duration(self):
        def chunks(voice_frames):
            cap = AudioCapture(silence_ms=350, min_speech_seconds=0.105)
            frames = [np.ones(320, np.float32)] * voice_frames + [np.zeros(320, np.float32)] * 18
            source = iter(frames)
            out = []
            cap.chunk_ready.connect(out.append)

            def read():
                block = next(source, None)
                if block is None:
                    cap.stop()
                return block

            cap._capture_with_vad(read, 320, SimpleNamespace(is_speech=lambda data, rate: any(data)))
            return out

        self.assertEqual(len(chunks(5)), 0)
        with wave.open(io.BytesIO(chunks(6)[0]), "rb") as reader:
            self.assertEqual(reader.getnframes(), 24 * 320)

    def test_system_audio_does_not_fall_back_to_a_same_name_microphone(self):
        soundcard = Mock()
        soundcard.default_speaker.return_value = SimpleNamespace(id="spk", name="Headset")
        mic = SimpleNamespace(name="Headset", isloopback=False)
        soundcard.all_microphones.return_value = [mic]
        soundcard.get_microphone.return_value = mic
        with self.assertRaisesRegex(RuntimeError, "系统声音"):
            AudioCapture()._open_soundcard_device(soundcard)

    def test_loopback_prefers_default_speaker_id_over_ambiguous_name(self):
        soundcard = Mock()
        soundcard.default_speaker.return_value = SimpleNamespace(id="spk2", name="Headset")
        other = SimpleNamespace(name="Headset", id="spk1", isloopback=True)
        expected = SimpleNamespace(name="Headset", id="spk2", isloopback=True)
        soundcard.all_microphones.return_value = [other, expected]
        self.assertIs(AudioCapture()._open_soundcard_device(soundcard), expected)

    def test_pulse_monitor_id_is_matched_even_with_a_localized_display_name(self):
        soundcard = Mock()
        soundcard.default_speaker.return_value = SimpleNamespace(id="alsa_output.usb", name="Headset")
        expected = SimpleNamespace(name="Headset 的监听", id="alsa_output.usb.monitor", isloopback=True)
        soundcard.all_microphones.return_value = [expected]
        self.assertIs(AudioCapture()._open_soundcard_device(soundcard), expected)

    def test_mac_virtual_input_matches_exact_name(self):
        cap = AudioCapture()
        sd = MagicMock()
        sd.query_devices.return_value = [
            {"name": "BlackHole 2ch Monitor", "max_input_channels": 2},
            {"name": "BlackHole 2ch", "max_input_channels": 2},
        ]
        with patch.dict(sys.modules, {"sounddevice": sd}), patch.object(cap, "_run_with_reader"):
            cap._run_sounddevice("BlackHole 2ch")
        self.assertEqual(sd.InputStream.call_args.kwargs["device"], 1)


class SelectionTests(unittest.TestCase):
    def convert(self, selection, qt, mss):
        screens = [SimpleNamespace(geometry=lambda geo=geo: QRect(*geo)) for geo in qt]
        monitors = [dict(zip(("left", "top", "width", "height"), geo, strict=True)) for geo in mss]
        backend = SimpleNamespace(mss=lambda: nullcontext(SimpleNamespace(monitors=monitors)))
        with (
            patch.object(QGuiApplication, "screens", return_value=screens),
            patch.dict(sys.modules, {"mss": backend}),
        ):
            return capture.logical_to_physical(QRect(*selection))

    def test_mixed_scale_uses_selected_screen_not_desktop_ratio(self):
        qt = [(0, 0, 1280, 720), (2560, 0, 1920, 1080)]
        mss = [(0, 0, 4480, 1440), (2560, 0, 1920, 1080), (0, 0, 2560, 1440)]
        self.assertEqual(self.convert((100, 100, 100, 100), qt, mss), (200, 200, 400, 400))
        self.assertEqual(self.convert((2700, 100, 100, 100), qt, mss), (2700, 100, 2800, 200))
        self.assertIsNone(self.convert((1500, 100, 100, 100), qt, mss))

    def test_negative_origin_and_ambiguous_mixed_screen_selection(self):
        qt = [(-1600, 0, 1600, 900), (0, 0, 1920, 1080)]
        mss = [(-2560, 0, 4480, 1440), (0, 0, 1920, 1080), (-2560, 0, 2560, 1440)]
        self.assertEqual(self.convert((-200, 100, 100, 100), qt, mss), (-320, 160, -160, 320))
        self.assertIsNone(self.convert((-100, 0, 300, 200), qt, mss))

    def test_uniform_screens_still_allow_a_contiguous_span(self):
        qt = [(-1200, 0, 1200, 900), (0, 0, 1920, 1080)]
        mss = [(-1200, 0, 3120, 1080), *qt]
        self.assertEqual(self.convert((-100, 10, 300, 200), qt, mss), (-100, 10, 200, 210))


class HotkeyReaderTests(unittest.TestCase):
    def test_malformed_mac_shortcuts_cannot_register_a_different_key(self):
        manager = hotkeys.HotkeyManager({
            "screenshot": "ctrl+typo+s",
            "answer_now": "cmd++a",
            "quit": "ctrl+mouse_button_4+mouse_button_5",
        })
        errors = []
        manager.failed.connect(errors.append)
        immediate = SimpleNamespace(Thread=lambda target, daemon: SimpleNamespace(start=target))
        with (
            patch.object(hotkeys.platform_mac, "find_mac_helper", return_value="fake"),
            patch.object(hotkeys.subprocess, "Popen", return_value=SimpleNamespace(stdout=[])) as start,
            patch.object(hotkeys, "threading", immediate),
        ):
            manager._start_mac()
        start.assert_not_called()
        self.assertEqual(len(errors), 3)

    def test_old_mac_reader_cannot_trigger_shortcuts_after_restart(self):
        manager = hotkeys.HotkeyManager({"quit": "ctrl+q"})
        events = []
        manager.quit.connect(lambda: events.append("quit"))
        manager.failed.connect(events.append)

        def stale_output():
            manager._mac_proc = Mock()
            yield '{"action":"quit"}'

        proc = SimpleNamespace(stdout=stale_output())
        immediate = SimpleNamespace(Thread=lambda target, daemon: SimpleNamespace(start=target))
        with (
            patch.object(hotkeys.platform_mac, "find_mac_helper", return_value="fake"),
            patch.object(hotkeys.subprocess, "Popen", return_value=proc),
            patch.object(hotkeys, "threading", immediate),
        ):
            manager._start_mac()
        self.assertEqual(events, [])

    def test_unregistered_commands_ignored_and_unexpected_exit_reported(self):
        manager = hotkeys.HotkeyManager({"screenshot": "ctrl+s"})
        events, errors = [], []
        manager.quit.connect(lambda: events.append("quit"))
        manager.screenshot.connect(lambda: events.append("screenshot"))
        manager.failed.connect(errors.append)
        proc = Mock()
        proc.stdout = ['{"action":"quit"}', '{"action":"screenshot"}']
        proc.wait.return_value = proc.poll.return_value = 2
        immediate = SimpleNamespace(Thread=lambda target, daemon: SimpleNamespace(start=target))
        with (
            patch.object(hotkeys.platform_mac, "find_mac_helper", return_value="fake"),
            patch.object(hotkeys.subprocess, "Popen", return_value=proc),
            patch.object(hotkeys, "threading", immediate),
        ):
            manager._start_mac()
        self.assertEqual(events, ["screenshot"])
        self.assertEqual(len(errors), 1)
        self.assertIn("2", errors[0])
