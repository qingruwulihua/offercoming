from __future__ import annotations

import io
import math
import os
import subprocess
import threading
import warnings
import wave
from typing import Optional

import numpy as np
from PySide6.QtCore import QThread, Signal

from . import platform_mac
from .streaming_asr import SAMPLE_RATE

try:  # 可选依赖：装上就用 VAD 按停顿切块，没装则回退到固定窗口
    import webrtcvad
except Exception:  # pragma: no cover - depends on host
    webrtcvad = None


def _encode_wav(samples: np.ndarray, samplerate: int) -> bytes:
    pcm = (np.clip(samples, -1.0, 1.0) * 32767.0).astype(np.int16)
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(samplerate)
        wav.writeframes(pcm.tobytes())
    return buffer.getvalue()


class AudioCapture(QThread):
    """Continuously capture system loopback audio (or microphone) in chunks."""

    chunk_ready = Signal(bytes)
    # 流式模式：每 20ms 一帧连续输出（pcm, 是否人声），交给本地流式识别
    stream_frame = Signal(bytes, bool)
    status = Signal(str)
    failed = Signal(str)

    def __init__(
        self,
        source: str = "loopback",
        chunk_seconds: float = 4.0,
        samplerate: int = 16000,
        silence_rms: float = 0.003,
        vad_enabled: bool = True,
        silence_ms: int = 350,
        min_speech_seconds: float = 0.2,
        max_chunk_seconds: float = 8.0,
        stream_only: bool = False,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self.source = source
        self.chunk_seconds = max(0.2, float(chunk_seconds))
        self.samplerate = SAMPLE_RATE if stream_only else int(samplerate)
        self.silence_rms = float(silence_rms)
        self.vad_enabled = bool(vad_enabled)
        self.silence_ms = max(100, int(silence_ms))
        self.min_speech_seconds = max(0.05, float(min_speech_seconds))
        self.max_chunk_seconds = max(1.0, float(max_chunk_seconds))
        # 只发 20ms 帧给本地流式识别，不再拼整段送云端
        self.stream_only = bool(stream_only)
        self._running = True
        self._state_lock = threading.RLock()
        self._muted = False
        self._generation = 0
        self._mac_proc: Optional[subprocess.Popen] = None

    def set_muted(self, muted: bool) -> None:
        with self._state_lock:
            if self._muted != bool(muted):
                self._muted = bool(muted)
                self._generation += 1

    def stop(self) -> None:
        with self._state_lock:
            self._running = False
            self._generation += 1
        proc = self._mac_proc
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
            except Exception:
                pass

    def _make_vad(self):
        """创建 VAD 检测器；不可用时返回 None，回退到固定窗口切块。"""
        if not self.vad_enabled:
            return None
        if webrtcvad is None:
            if not self.stream_only:
                self.status.emit("未安装 webrtcvad，改用固定窗口切块")
            return None
        if self.samplerate not in (8000, 16000, 32000, 48000):
            self.status.emit(f"采样率 {self.samplerate} 不支持 VAD，改用固定窗口切块")
            return None
        try:
            # 2 是激进档位，能滤掉键盘声和空调声，又不至于吞掉正常说话
            return webrtcvad.Vad(2)
        except Exception:
            return None

    def _run_with_reader(self, read_samples) -> None:
        """统一驱动 VAD 切块/流式帧 或 固定窗口切块。"""
        vad = self._make_vad()
        if vad is not None:
            frame_samples = int(self.samplerate * 0.02)
            self._capture_with_vad(read_samples, frame_samples, vad)
            return
        if self.stream_only:
            raise RuntimeError("流式转写无法初始化 VAD，请检查 webrtcvad 组件。")
        self._capture_by_window(read_samples)

    def _sample_blocks(self, read_samples):
        """持续排空设备，跨越静音边界的读操作整块丢弃。"""
        while self._running:
            with self._state_lock:
                generation = self._generation
                muted = self._muted
            samples = read_samples()
            if not self._running:
                break
            if muted or generation != self._generation:
                continue
            if samples is not None and samples.size:
                yield generation, samples

    def _publish(self, generation: int, signal, *args) -> None:
        with self._state_lock:
            if self._running and not self._muted and generation == self._generation:
                signal.emit(*args)

    def _capture_with_vad(self, read_samples, frame_samples: int, vad) -> None:
        """按停顿切块：面试官一停 350ms 就送去识别，不用等到固定窗口满。"""
        frame_ms = frame_samples * 1000.0 / self.samplerate
        silence_needed = math.ceil(self.silence_ms / frame_ms)
        min_speech_frames = math.ceil(self.min_speech_seconds * 1000 / frame_ms)
        max_frames = max(min_speech_frames, int(self.max_chunk_seconds * 1000 / frame_ms))

        pending = np.zeros(0, dtype=np.float32)
        voiced = []
        pre_roll = []  # 开始说话前留一点音频，避免把字头切掉
        in_speech = False
        speech_frames = 0
        silence_run = 0

        previous = self._generation
        for generation, samples in self._sample_blocks(read_samples):
            if previous != generation:
                pending = np.zeros(0, dtype=np.float32)
                voiced.clear()
                pre_roll.clear()
                in_speech = False
                speech_frames = silence_run = 0
                vad = self._make_vad()
                if vad is None:
                    raise RuntimeError("静音切换后无法重新初始化 VAD。")
                previous = generation
            pending = np.concatenate([pending, samples]) if pending.size else samples

            usable = (pending.size // frame_samples) * frame_samples
            if usable == 0:
                continue
            frames = pending[:usable].reshape(-1, frame_samples)
            pending = pending[usable:]

            for frame in frames:
                if generation != self._generation:
                    break
                pcm = (np.clip(frame, -1.0, 1.0) * 32767.0).astype(np.int16).tobytes()
                is_speech = bool(vad.is_speech(pcm, self.samplerate))
                if self.stream_only:
                    self._publish(generation, self.stream_frame, pcm, is_speech)
                    continue

                if not in_speech:
                    if is_speech:
                        in_speech = True
                        speech_frames = 1
                        silence_run = 0
                        voiced = list(pre_roll)
                        voiced.append(frame)
                        pre_roll = []
                    else:
                        pre_roll.append(frame)
                        if len(pre_roll) > 5:  # 只保留最近 100ms
                            pre_roll.pop(0)
                    continue

                voiced.append(frame)
                if is_speech:
                    speech_frames += 1
                    silence_run = 0
                else:
                    silence_run += 1

                if silence_run < silence_needed and len(voiced) < max_frames:
                    continue

                if speech_frames >= min_speech_frames:
                    audio = np.concatenate(voiced)
                    self._publish(generation, self.chunk_ready, _encode_wav(audio, self.samplerate))
                in_speech = False
                speech_frames = 0
                silence_run = 0
                voiced = []

    def _capture_by_window(self, read_samples) -> None:
        """固定窗口切块：没有 VAD 时的兜底方案。"""
        chunk_frames = max(1, int(self.samplerate * self.chunk_seconds))
        buffer = []
        buffered = 0

        previous = self._generation
        for generation, samples in self._sample_blocks(read_samples):
            if previous != generation:
                buffer.clear()
                buffered = 0
                previous = generation
            buffer.append(samples)
            buffered += samples.size
            if buffered < chunk_frames:
                continue

            joined = np.concatenate(buffer)
            usable = (buffered // chunk_frames) * chunk_frames
            buffer = [joined[usable:].copy()] if usable < buffered else []
            buffered -= usable
            for chunk in joined[:usable].reshape(-1, chunk_frames):
                rms = float(np.sqrt(np.mean(np.square(chunk))))
                if rms >= self.silence_rms:
                    self._publish(generation, self.chunk_ready, _encode_wav(chunk, self.samplerate))

    # ---- macOS：ScreenCaptureKit 系统回环 + sounddevice 麦克风/虚拟声卡 ----

    def _run_mac_loopback(self) -> bool:
        helper = platform_mac.find_mac_helper()
        if helper is None:
            return False

        perms = platform_mac.check_permissions()
        if not self._running:
            return True
        if not perms.get("screen"):
            # 如果没有屏幕录制权限，但用户装了 BlackHole 等虚拟声卡，可优先回退虚拟声卡
            if platform_mac.find_virtual_loopback_name():
                return False
            self.failed.emit(
                "采集系统声音需要「屏幕录制与系统音频录制」权限。"
                "请到 系统设置 → 隐私与安全性 → 屏幕录制与系统音频录制 中勾选「offercoming」并重启应用；"
                "也可先勾选「练习模式」使用麦克风。"
            )
            return True

        cmd = [
            str(helper),
            "audio-loopback",
            "--samplerate",
            str(self.samplerate),
            "--exclude-pid",
            str(os.getpid()),
        ]
        try:
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                bufsize=0,
            )
        except Exception as exc:
            self.failed.emit(f"启动 macOS 系统音频捕获失败：{exc}")
            return True

        self._mac_proc = proc
        self.status.emit("音频输入：macOS 系统声音（ScreenCaptureKit）")
        block_frames = max(1, int(self.samplerate * 0.04))
        block_bytes = block_frames * 4  # float32 mono

        def read_samples() -> Optional[np.ndarray]:
            if not self._running:
                return None
            if proc.stdout is None:
                raise EOFError
            data = proc.stdout.read(block_bytes)
            if not data:
                raise EOFError
            # 一个 float32 可能跨越两次管道读取，补齐后交给同一次静音检查。
            while len(data) % 4:
                tail = proc.stdout.read(4 - len(data) % 4)
                if not tail:
                    raise EOFError
                data += tail
            return np.frombuffer(data, dtype=np.float32).copy()

        unexpected_eof = False
        try:
            self._run_with_reader(read_samples)
        except EOFError:
            unexpected_eof = self._running
        finally:
            self._mac_proc = None
            if proc.poll() is None:
                try:
                    if not unexpected_eof:
                        proc.terminate()
                    proc.wait(timeout=1.5)
                except Exception:
                    try:
                        proc.kill()
                        proc.wait(timeout=1.0)
                    except Exception:
                        pass
            stderr_text = ""
            if proc.stderr is not None and proc.poll() is not None:
                try:
                    stderr_text = proc.stderr.read().decode("utf-8", errors="ignore").strip()
                except Exception:
                    pass
            if self._running and unexpected_eof:
                if "PERMISSION_DENIED" in stderr_text:
                    self.failed.emit(
                        "需要「屏幕录制与系统音频录制」权限才能采集系统声音，"
                        "请在 系统设置 → 隐私与安全性 中授权后重启应用。"
                    )
                else:
                    errors = [line for line in stderr_text.splitlines() if not line.startswith("READY:")]
                    msg = errors[-1] if errors else f"退出码 {proc.returncode}"
                    self.failed.emit(f"macOS 系统音频采集已停止：{msg}")
        return True

    def _run_sounddevice(self, device_name: Optional[str] = None) -> bool:
        try:
            import sounddevice as sd
        except Exception:
            return False

        if not self._running:
            return True
        device_index = None
        label = "默认麦克风"
        if device_name:
            names = [
                (idx, str(info.get("name") or "").strip())
                for idx, info in enumerate(sd.query_devices())
                if info.get("max_input_channels", 0) > 0
            ]
            matches = [(idx, name) for idx, name in names if name.casefold() == device_name.strip().casefold()]
            if not matches:
                raise RuntimeError(f"找不到音频输入设备：{device_name}")
            if len(matches) != 1:
                raise RuntimeError(f"存在同名音频输入设备，无法确定回环源：{device_name}")
            device_index, label = matches[0]
        else:
            default_in = sd.default.device[0]
            if default_in is None or default_in < 0:
                raise RuntimeError("没有找到可用的麦克风")
            label = str(sd.query_devices(default_in).get("name") or "默认麦克风")

        self.status.emit(f"音频输入：{label}")
        block_frames = max(1, int(self.samplerate * 0.1))
        with sd.InputStream(
            device=device_index,
            samplerate=self.samplerate,
            channels=1,
            dtype="float32",
            blocksize=block_frames,
        ) as stream:

            def read_samples() -> Optional[np.ndarray]:
                if not self._running:
                    return None
                data, _overflowed = stream.read(block_frames)
                if data is None or data.size == 0:
                    return None
                return np.asarray(data, dtype=np.float32).reshape(-1)

            self._run_with_reader(read_samples)
        return True

    # ---- Windows/Linux：soundcard ----

    def _open_soundcard_device(self, sc):
        if self.source == "microphone":
            device = sc.default_microphone()
            if device is None:
                raise RuntimeError("没有找到可用的麦克风")
            return device

        speaker = sc.default_speaker()
        if speaker is None:
            raise RuntimeError("没有找到默认扬声器，无法采集系统声音")
        # 蓝牙耳机等设备会同时暴露同名的「麦克风」和「回环」两个端点，
        # get_microphone 按名字匹配时会拿到麦克风（录到的是房间声音，不是系统播放的声音）。
        # 这里必须显式挑 isloopback 的那个。
        loopbacks = [
            device for device in sc.all_microphones(include_loopback=True)
            if getattr(device, "isloopback", False)
        ]
        speaker_id = getattr(speaker, "id", None)
        if speaker_id is not None:
            # WASAPI 共用输出 ID，PulseAudio 在输出 ID 后附加 .monitor。
            ids = (speaker_id, f"{speaker_id}.monitor")
            matching = [device for device in loopbacks if getattr(device, "id", None) in ids]
            if len(matching) == 1:
                return matching[0]
        named = [device for device in loopbacks if device.name == speaker.name]
        if len(named) == 1:
            return named[0]
        raise RuntimeError(
            f"无法采集系统声音（{speaker.name}）。请确认系统音频设备可用，"
            "或在设置中改为麦克风模式。"
        )

    def run(self) -> None:
        if not self._running:
            return
        if platform_mac.IS_MAC:
            try:
                if self.source == "microphone":
                    if self._run_sounddevice(None):
                        return
                else:
                    if self._run_mac_loopback():
                        return
                    if not self._running:
                        return
                    virtual_name = platform_mac.find_virtual_loopback_name()
                    if virtual_name and self._run_sounddevice(virtual_name):
                        return
                    raise RuntimeError(
                        "未找到可用的 macOS 系统音频回环源。"
                        "请授权「屏幕录制与系统音频录制」权限（免驱动），"
                        "或安装 BlackHole 2ch 并在音频 MIDI 设置中配置多输出设备。"
                    )
            except Exception as exc:  # pragma: no cover - depends on host
                if self._running:
                    self.failed.emit(f"音频采集失败：{exc}")
                return

        try:
            import soundcard as sc
        except Exception as exc:  # pragma: no cover - depends on host
            self.failed.emit(f"加载音频库失败：{exc}")
            return

        try:
            device = self._open_soundcard_device(sc)
            self.status.emit(f"音频输入：{device.name}")
            warnings.filterwarnings("ignore", message="data discontinuity in recording")

            block_frames = max(1, int(self.samplerate * 0.2))
            with device.recorder(
                samplerate=self.samplerate,
                channels=1,
                blocksize=block_frames,
            ) as recorder:

                def read_samples() -> Optional[np.ndarray]:
                    if not self._running:
                        return None
                    data = recorder.record(numframes=block_frames)
                    if data is None:
                        return None
                    return np.asarray(data, dtype=np.float32).reshape(-1)

                self._run_with_reader(read_samples)
        except Exception as exc:  # pragma: no cover - depends on host
            if self._running:
                self.failed.emit(f"音频采集失败：{exc}")
