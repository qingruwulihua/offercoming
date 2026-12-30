from __future__ import annotations

import math
import queue
import threading
from collections import deque
from pathlib import Path
from typing import Optional

import numpy as np
from PySide6.QtCore import QThread, Signal

FRAME_MS = 20
SAMPLE_RATE = 16000


def stream_model_paths(folder: Path) -> dict[str, Path]:
    """初始化、启动和解码共用同一组文件，忽略未下载完的空壳。"""
    files = {}
    for component in ("tokens.txt", "encoder", "decoder", "joiner"):
        names = [folder / component] if component == "tokens.txt" else folder.glob(f"{component}*.onnx")
        valid = []
        for path in names:
            try:
                if path.is_file() and path.stat().st_size > (0 if component == "tokens.txt" else 1024):
                    valid.append(path)
            except OSError:
                continue
        if valid:
            files[component] = min(
                valid, key=lambda p: (".int8." not in p.name, ".fp16." not in p.name, p.name)
            )
    return files


class StreamingASRWorker(QThread):
    """本地流式识别：边听边出字，停顿后提交一句，供主界面立刻生成回答。

    设计要点：
    1. 音频按 20ms 帧连续喂给 sherpa-onnx，不需要等整段录完再上传；
    2. 根据配置等待短暂停顿与确认期，期间恢复发言会继续合并原句；
    3. 提交后重置解码流，下一句从零开始。
    """

    partial = Signal(str)
    # 候选与恢复仅供提示。只有 utterance 可以触发模型请求。
    candidate = Signal(str)
    resumed = Signal()
    utterance = Signal(str)
    ready = Signal()
    backlog = Signal(str)
    failed = Signal(str)

    def __init__(
        self,
        model_dir: str,
        num_threads: int = 2,
        endpoint_silence_ms: int = 180,
        endpoint_grace_ms: int = 120,
        min_speech_ms: int = 200,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self.model_dir = Path(model_dir)
        self.num_threads = max(1, int(num_threads))
        self.endpoint_silence_ms = max(100, int(endpoint_silence_ms))
        self.endpoint_grace_ms = max(50, int(endpoint_grace_ms))
        self.min_speech_ms = max(100, int(min_speech_ms))
        self._queue: "queue.Queue[Optional[tuple]]" = queue.Queue(maxsize=600)
        self._recent = deque(maxlen=1000 // FRAME_MS)
        self._state_lock = threading.RLock()
        self._generation = 0
        self._running = True
        self._dropped = 0

    # 从音频线程直接调用：只入队，不做解码
    def feed(self, pcm_bytes: bytes, is_speech: bool) -> None:
        with self._state_lock:
            if not self._running or not pcm_bytes:
                return
            frame = (pcm_bytes, bool(is_speech))
            self._recent.append(frame)
            try:
                self._queue.put_nowait((self._generation, *frame))
            except queue.Full:
                # 已积压 12 秒。只保留最近一秒的连续音频，断点两侧不可拼成同一句。
                self._dropped += self._queue.maxsize + 1 - len(self._recent)
                self._discard_frames(keep_recent=True)
                for queued in self._recent:
                    self._queue.put_nowait((self._generation, *queued))
                self.backlog.emit("流式识别积压过多，已跳过较早音频，从最近一秒继续识别。")

    def _discard_frames(self, *, keep_recent=False) -> None:
        self._generation += 1
        if not keep_recent:
            self._recent.clear()
        while True:
            try:
                self._queue.get_nowait()
            except queue.Empty:
                return

    def reset_stream(self) -> None:
        """使解码中的旧帧失效，由识别线程独占操作解码器。"""
        with self._state_lock:
            if self._running:
                self._discard_frames()
                self._queue.put_nowait((self._generation, b"", False))

    def stop(self) -> None:
        with self._state_lock:
            self._running = False
            self._discard_frames()
            self._queue.put_nowait(None)

    def _emit(self, generation: int, signal, *args) -> None:
        with self._state_lock:
            if self._running and self._generation == generation:
                signal.emit(*args)

    def _model_files(self) -> tuple:
        files = stream_model_paths(self.model_dir)
        if len(files) != 4:
            raise RuntimeError("流式语音模型不完整，请重新检查或初始化")
        return tuple(str(files[name]) for name in ("tokens.txt", "encoder", "decoder", "joiner"))

    def run(self) -> None:
        try:
            if self._running:
                self._recognize()
        except Exception as exc:
            self._emit(self._generation, self.failed, f"流式语音识别失败：{exc}")
        finally:
            with self._state_lock:
                self._running = False
                self._discard_frames()

    def _recognize(self) -> None:
        try:
            import sherpa_onnx
        except Exception as exc:  # pragma: no cover - depends on host
            raise RuntimeError(f"未安装 sherpa-onnx：{exc}") from exc

        tokens, encoder, decoder, joiner = self._model_files()
        missing = [p for p in (tokens, encoder, decoder, joiner) if not Path(p).exists()]
        if missing:
            raise RuntimeError("流式语音模型文件缺失：" + ", ".join(Path(p).name for p in missing))

        try:
            recognizer = sherpa_onnx.OnlineRecognizer.from_transducer(
                tokens=tokens,
                encoder=encoder,
                decoder=decoder,
                joiner=joiner,
                num_threads=self.num_threads,
                sample_rate=SAMPLE_RATE,
                feature_dim=80,
                decoding_method="greedy_search",
                max_active_paths=2,
                enable_endpoint_detection=False,
            )
        except Exception as exc:  # pragma: no cover - depends on host
            raise RuntimeError(f"加载流式语音模型失败：{exc}") from exc

        stream = recognizer.create_stream()
        generation = self._generation
        self._emit(generation, self.ready)

        silence_needed = math.ceil(self.endpoint_silence_ms / FRAME_MS)
        grace_needed = math.ceil(self.endpoint_grace_ms / FRAME_MS)
        min_speech_frames = math.ceil(self.min_speech_ms / FRAME_MS)
        # 流式模型的最后一个解码块需要右侧上下文。仅在确认断句时补静音。
        tail = np.zeros(SAMPLE_RATE // 2, dtype=np.float32)
        pre_roll = deque(maxlen=200 // FRAME_MS)

        last_text = ""
        speech_frames = 0
        silence_frames = 0

        while self._running:
            try:
                item = self._queue.get(timeout=0.3)
            except queue.Empty:
                continue
            if item is None:
                break
            frame_generation, pcm_bytes, is_speech = item
            if frame_generation != self._generation:
                continue
            if frame_generation != generation:
                stream = recognizer.create_stream()
                generation = frame_generation
                pre_roll.clear()
                last_text = ""
                speech_frames = silence_frames = 0
            if not pcm_bytes:
                continue
            # 等待开口期间避免持续解码静音，保留短暂的前导音防止丢字头。
            if not is_speech and not speech_frames:
                pre_roll.append(pcm_bytes)
                continue
            if pre_roll:
                pcm_bytes = b"".join(pre_roll) + pcm_bytes
                pre_roll.clear()

            samples = np.frombuffer(pcm_bytes, dtype=np.int16).astype(np.float32) / 32768.0
            if samples.size == 0:
                continue
            resumed = is_speech and silence_frames >= silence_needed and speech_frames >= min_speech_frames
            if is_speech:
                speech_frames += 1
                silence_frames = 0
            else:
                silence_frames += 1
            endpoint = speech_frames > 0 and silence_frames >= silence_needed + grace_needed
            confirmed = endpoint and speech_frames >= min_speech_frames
            try:
                stream.accept_waveform(SAMPLE_RATE, samples)
                if confirmed:
                    stream.accept_waveform(SAMPLE_RATE, tail)
                    stream.input_finished()
                steps = 0
                while generation == self._generation and recognizer.is_ready(stream):
                    # 20ms 输入加上补尾不足 1 秒。持续就绪意味着解码器没有消费输入。
                    if steps >= 128:
                        raise RuntimeError("解码器未能完成当前音频帧，请检查流式模型。")
                    recognizer.decode_stream(stream)
                    steps += 1
                if generation != self._generation:
                    continue
                text = (recognizer.get_result(stream) or "").strip()
            except Exception:
                # 切换静音时已丢弃该解码流，旧错误不能让新流退出。
                if generation != self._generation:
                    continue
                raise
            if generation != self._generation:
                continue

            if text and speech_frames and text != last_text:
                last_text = text
                self._emit(generation, self.partial, text)

            if resumed:
                self._emit(generation, self.resumed)
            elif silence_frames == silence_needed and speech_frames >= min_speech_frames and text:
                self._emit(generation, self.candidate, text)
            elif endpoint:
                if confirmed and text:
                    self._emit(generation, self.utterance, text)
                # 已结束输入的流不可再喂帧。短噪声也应在停顿后丢弃，不能累加到下一句。
                if generation == self._generation:
                    stream = recognizer.create_stream()
                last_text = ""
                speech_frames = silence_frames = 0
