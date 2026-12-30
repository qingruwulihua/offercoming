from __future__ import annotations

import io
import threading
import wave
from pathlib import Path
from typing import Optional

import numpy as np

from .config import APP_DIR


def find_local_model(model: str, download_root: str) -> Optional[Path]:
    """只查询已落地的模型，兼容手动解压和 Hugging Face 的快照目录。"""
    root = Path(download_root or "models/whisper").expanduser()
    if not root.is_absolute():
        root = APP_DIR / root
    name = model or "small"
    required = ("model.bin", "config.json", "tokenizer.json")

    def complete(folder: Path) -> bool:
        # 缺失 tokenizer 时部分版本会尝试从远端补齐。
        try:
            return all((folder / file).is_file() and (folder / file).stat().st_size > 0 for file in required)
        except OSError:
            return False

    valid_name = all(ch.isalnum() or ch in "-_." for ch in name)
    if valid_name:
        direct = root / f"faster-whisper-{name}"
        if complete(direct):
            return direct
    if complete(root):
        return root
    if not valid_name:
        return None
    for pattern in (
        f"models--*--faster-whisper-{name}/snapshots/*",
        f"hub/models--*--faster-whisper-{name}/snapshots/*",
        "snapshots/*",
    ):
        for folder in sorted(root.glob(pattern), reverse=True):
            if complete(folder):
                return folder
    return None


class LocalWhisperASR:
    """faster-whisper 本地转写，接口与 OpenAICompatibleClient.transcribe 保持一致。"""

    def __init__(
        self,
        model: str = "small",
        device: str = "cpu",
        compute_type: str = "int8",
        download_root: str = "",
        hf_endpoint: str = "",
    ) -> None:
        self.model_size = model or "small"
        self.device = device or "cpu"
        self.compute_type = compute_type or "int8"
        self.download_root = download_root
        self.hf_endpoint = hf_endpoint
        self._model = None
        self._model_lock = threading.Lock()

    def _ensure_model(self):
        with self._model_lock:
            if self._model is not None:
                return self._model
            local = find_local_model(self.model_size, self.download_root)
            if local is None:
                raise RuntimeError(
                    f"未找到完整的本地 Whisper 模型 {self.model_size}。"
                    "请先准备 model.bin、config.json 和 tokenizer.json，或使用本地流式模型。"
                )
            try:
                from faster_whisper import WhisperModel
            except ImportError as exc:
                raise RuntimeError("当前环境未安装本地 Whisper 组件，请改用流式转写。") from exc
            self._model = WhisperModel(
                str(local), device=self.device, compute_type=self.compute_type, local_files_only=True
            )
            return self._model

    @staticmethod
    def _decode(wav_bytes: bytes) -> np.ndarray:
        with wave.open(io.BytesIO(wav_bytes), "rb") as handle:
            rate = handle.getframerate()
            channels = handle.getnchannels()
            width = handle.getsampwidth()
            frames = handle.readframes(handle.getnframes())

        if width != 2:
            raise RuntimeError(f"不支持的采样位宽：{width * 8} bit")

        audio = np.frombuffer(frames, dtype=np.int16).astype(np.float32) / 32768.0
        if channels > 1:
            audio = audio.reshape(-1, channels).mean(axis=1)
        if rate != 16000 and audio.size:
            target = int(audio.size * 16000 / rate)
            audio = np.interp(
                np.linspace(0, audio.size, target, endpoint=False),
                np.arange(audio.size),
                audio,
            ).astype(np.float32)
        return audio

    def transcribe(
        self,
        wav_bytes: bytes,
        language: str = "zh",
        prompt: Optional[str] = None,
    ) -> str:
        audio = self._decode(wav_bytes)
        if audio.size < 1600:
            return ""

        model = self._ensure_model()
        segments, _ = model.transcribe(
            audio,
            language=language or None,
            beam_size=1,
            vad_filter=False,
            condition_on_previous_text=False,
            initial_prompt=prompt or None,
        )
        return "".join(segment.text for segment in segments).strip()
