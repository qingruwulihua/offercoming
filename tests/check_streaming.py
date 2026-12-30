"""Feed a 16 kHz mono WAV into the real VAD and two real streaming workers, offline."""

from __future__ import annotations

import copy
import os
import sys
import tempfile
import time
import wave
from pathlib import Path
from unittest.mock import Mock, patch

os.environ["QT_QPA_PLATFORM"] = "offscreen"
os.environ["HF_HUB_OFFLINE"] = "1"
if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import numpy as np
from PySide6.QtWidgets import QApplication
from app import app as controller
from app.config import DEFAULT_CONFIG
from app.history import HistoryStore


def check(model_path, sample):
    with wave.open(sample, "rb") as wav:
        assert (wav.getnchannels(), wav.getframerate(), wav.getsampwidth()) == (1, 16000, 2)
        payload = np.frombuffer(wav.readframes(wav.getnframes()), dtype="<i2").astype("float32") / 32768
    frames = np.pad(payload, (3200, 24000))
    if frames.size > 16000 * 11:
        raise ValueError("Use a short sample less than 9 seconds")

    class SimulatedInput(controller.AudioCapture):
        def run(self):
            data = iter(frames[i : i + 640] for i in range(0, len(frames), 640))

            def read():
                piece = next(data, None)
                if piece is None:
                    self.stop()
                return piece

            self._run_with_reader(read)

    qt = QApplication.instance() or QApplication([])
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["audio"].update(source="loopback", dual_channel=True)
    cfg["answer"]["auto"] = False
    cfg["knowledge"]["enabled"] = False
    cfg["asr_stream"]["model_dir"] = str(Path(model_path).resolve())
    with (
        tempfile.TemporaryDirectory() as tmp,
        patch.multiple(
            controller,
            HistoryStore=lambda: HistoryStore(Path(tmp) / "offline.db"),
            AudioCapture=SimulatedInput,
            WebControlPanel=Mock(),
            TalkingPointsWindow=Mock(),
            OverlayWindow=Mock(),
            load_talking_points_raw=lambda company: "",
        ),
        patch.object(controller.CopilotApp, "_build_tray"),
    ):
        c = controller.CopilotApp(qt, cfg)
        try:
            if not c._stream_available(cfg["asr_stream"]):
                raise RuntimeError("Local model or dependencies missing")
            c.start_listening()
            sid = c._session_id
            until = time.monotonic() + 15
            while time.monotonic() < until:
                qt.processEvents()
                if not c._listening:
                    raise RuntimeError("ASR failed to start")
                if "[我]" in c.transcript and "[对方]" in c.transcript:
                    break
                time.sleep(0.02)
            rows = c.history.get_session_detail(sid)["transcripts"]
            if {r["speaker"] for r in rows} != {"them", "you"}:
                raise AssertionError("Missing a speaker")
            if not all(r["text"].strip() for r in rows) or c.answer_worker is not None:
                raise AssertionError("Unexpected transcript or auto-answer")
            print("OFFLINE_STREAM_OK", [(r["speaker"], len(r["text"])) for r in rows])
            if os.environ.get("SYNTHETIC_CHECK") == "1":
                print([r["text"] for r in rows])
        finally:
            c.stop_listening()
            for w in c._stale_workers:
                assert w.wait(4000)


if __name__ == "__main__":
    if len(sys.argv) != 3:
        raise SystemExit("usage: check_streaming.py MODEL_DIR SYNTHETIC_SAMPLE.wav")
    check(*sys.argv[1:])
