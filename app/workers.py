from __future__ import annotations

import copy
import queue
import threading
from dataclasses import dataclass
from typing import TYPE_CHECKING, Callable, Optional

from PySide6.QtCore import QThread, Signal

from .mcp_context import MCP_INSTRUCTION, collect_context

if TYPE_CHECKING:
    from .llm import OpenAICompatibleClient


def _drain(pending: queue.Queue) -> None:
    while True:
        try:
            pending.get_nowait()
        except queue.Empty:
            return


class ASRWorker(QThread):
    """Transcribe audio chunks sequentially on a background thread."""

    transcribed = Signal(str)
    empty = Signal()
    backlog = Signal(str)
    failed = Signal(str)

    def __init__(
        self,
        client: OpenAICompatibleClient,
        language: str = "zh",
        parent=None,
    ) -> None:
        super().__init__(parent)
        self.client = client
        self.language = language
        self._queue: queue.Queue = queue.Queue()
        self._lock = threading.RLock()
        self._generation = 0
        self._running = True

    def submit(self, wav_bytes: bytes) -> None:
        with self._lock:
            if self._running:
                dropped = False
                while self._queue.qsize() >= 12:
                    try:
                        self._queue.get_nowait()
                        dropped = True
                    except queue.Empty:
                        break
                self._queue.put((self._generation, wav_bytes))
                if dropped:
                    self.backlog.emit("转写积压，已跳过最早的待处理音频片段")

    def reset_stream(self) -> None:
        """静音切换后丢弃尚未转写的音频，使在途结果失效。"""
        with self._lock:
            if self._running:
                self._generation += 1
                _drain(self._queue)

    def stop(self) -> None:
        with self._lock:
            self._running = False
            _drain(self._queue)
            self._queue.put(None)

    def run(self) -> None:
        while True:
            item = self._queue.get()
            if item is None:
                break
            generation, wav_bytes = item
            with self._lock:
                if not self._running or generation != self._generation:
                    continue
            try:
                text = self.client.transcribe(wav_bytes, language=self.language)
            except Exception as exc:
                with self._lock:
                    if self._running and generation == self._generation:
                        self.failed.emit(str(exc))
            else:
                with self._lock:
                    if self._running and generation == self._generation:
                        if text and text.strip():
                            self.transcribed.emit(text)
                        else:
                            self.empty.emit()


@dataclass(frozen=True)
class _Request:
    generation: int
    request_id: int
    client: object
    system_prompt: str
    temperature: float
    payload: tuple


class _ModelWorker(QThread):
    """每次提交绑定模型与参数，取消使队列和流中的旧任务一起失效。"""

    delta = Signal(int, str)
    failed = Signal(int, str)

    def __init__(self, client, system_prompt: str, temperature: float, parent=None) -> None:
        super().__init__(parent)
        self.client = client
        self.system_prompt = system_prompt
        self.temperature = temperature
        self._queue: queue.Queue = queue.Queue()
        self._lock = threading.RLock()
        self._running = True
        self._generation = 0

    def cancel(self) -> None:
        with self._lock:
            if self._running:
                self._generation += 1
                _drain(self._queue)

    def _submit(self, request_id: int, *payload) -> None:
        with self._lock:
            if self._running:
                self.cancel()
                self._queue.put(
                    _Request(
                        self._generation,
                        request_id,
                        self.client,
                        self.system_prompt,
                        self.temperature,
                        payload,
                    )
                )

    def stop(self) -> None:
        with self._lock:
            if self._running:
                self.cancel()
                self._running = False
                self._queue.put(None)

    def _active(self, job: _Request) -> bool:
        return self._running and job.generation == self._generation

    def _emit(self, job: _Request, signal, *args) -> bool:
        with self._lock:
            if not self._active(job):
                return False
            signal.emit(job.request_id, *args)
            return self._active(job)

    def run(self) -> None:
        while True:
            job = self._queue.get()
            if job is None:
                break
            if not self._active(job):
                continue
            try:
                self._process(job)
            except Exception as exc:
                self._emit(job, self.failed, str(exc))

    def _process(self, job: _Request) -> None:
        raise NotImplementedError


class AnswerWorker(_ModelWorker):
    """Generate interview answers from a transcript snapshot."""

    answer_started = Signal(int)
    mcp_status = Signal(int, str)
    completed = Signal(int, str)

    def __init__(
        self,
        client: OpenAICompatibleClient,
        system_prompt: str,
        temperature: float = 0.4,
        max_context_chars: int = 4000,
        max_tokens: int = 260,
        parent=None,
    ) -> None:
        super().__init__(client, system_prompt, temperature, parent)
        self.max_context_chars = max_context_chars
        # 回答本来就要求 50~85 字，限一个上限，避免模型跑题越写越长
        self.max_tokens = max_tokens

    def submit(
        self,
        transcript: str,
        focus: str = "",
        tolerant: bool = False,
        rag_context: str = "",
        *,
        request_id: int = 0,
        rag_loader: Optional[Callable[[], str]] = None,
        mcp_servers: Optional[list] = None,
    ) -> None:
        self._submit(
            request_id,
            transcript[-self.max_context_chars :],
            focus,
            tolerant,
            rag_context,
            rag_loader,
            self.max_tokens,
            copy.deepcopy(mcp_servers or []),
        )

    def _process(self, job: _Request) -> None:
        if not self._emit(job, self.answer_started):
            return
        context, focus, tolerant, rag_context, rag_loader, max_tokens, servers = job.payload
        if rag_loader is not None:
            rag_context = rag_loader()
        if not self._active(job):
            return
        focus = (focus or "").strip()
        rag_block = f"\n\n【本地资料库检索片段】\n{rag_context}\n" if rag_context else ""
        mcp = collect_context(servers, "interview", focus, cancelled=lambda: not self._active(job))
        if not self._active(job) or (mcp.note and not self._emit(job, self.mcp_status, mcp.note)):
            return
        rag_block += mcp.block
        if tolerant:
            user_text = (
                "下面是最近的面试对话转写（按时间顺序，可能有错字或断句错误）：\n\n"
                f"{context}{rag_block}\n\n"
                "【最后这段内容就是要我回答的问题】\n"
                f"{focus[-300:]}\n\n"
                "请忽略转写里的重复字、错字和断句错误，按最接近的意思直接给出我可以说出口的回答。"
                "不要输出“等待问题”，不要解释，直接说答案。"
            )
        elif focus:
            user_text = (
                "下面是最近的面试对话转写（按时间顺序）：\n\n"
                f"{context}{rag_block}\n\n"
                "【只需要回答最后这一个问题】\n"
                f"{focus[-300:]}\n\n"
                "前面的内容只当背景，不要重复回答，也不要重复已经说过的自我介绍。"
                "直接给出我接下来要说的话。"
            )
        else:
            user_text = (
                "下面是最近的面试对话转写（按时间顺序）：\n\n"
                f"{context}{rag_block}\n\n"
                "请判断面试官最近的问题，并直接给出我接下来要说的话。"
            )
        messages = [
            {"role": "system", "content": job.system_prompt + (MCP_INSTRUCTION if mcp.block else "")},
            {"role": "user", "content": user_text},
        ]
        parts = []
        for token in job.client.stream_chat(
            messages,
            temperature=job.temperature,
            max_tokens=max_tokens,
            log_kind="interview",
        ):
            if not self._emit(job, self.delta, token):
                return
            parts.append(token)
        self._emit(job, self.completed, "".join(parts))


class VisionWorker(_ModelWorker):
    """Answer questions from screenshots on a background thread."""

    vision_started = Signal(int)
    completed = Signal(int)

    def __init__(
        self,
        client: OpenAICompatibleClient,
        system_prompt: str,
        temperature: float = 0.2,
        parent=None,
    ) -> None:
        super().__init__(client, system_prompt, temperature, parent)

    def submit(self, images, *, request_id: int = 0) -> None:
        if isinstance(images, (bytes, bytearray)):
            images = [bytes(images)]
        else:
            images = [bytes(item) for item in images]
        self._submit(request_id, images)

    def _process(self, job: _Request) -> None:
        if not self._emit(job, self.vision_started):
            return
        (images,) = job.payload
        has_text = False
        for token in job.client.stream_vision(
            images,
            system_prompt=job.system_prompt,
            user_text="请解答截图中的题目。如果是多张截图，它们属于同一道题，请合并理解。",
            temperature=job.temperature,
        ):
            if not self._emit(job, self.delta, token):
                return
            has_text = has_text or bool(token.strip())
        if has_text:
            self._emit(job, self.completed)
        else:
            self._emit(job, self.failed, "视觉模型未返回有效内容，请重试。")


class ScreenshotWorker(QThread):
    """Grab the desktop without blocking the UI thread."""

    ready = Signal(bytes)
    failed = Signal(str)

    def __init__(self, mode: str = "window", region=None, parent=None) -> None:
        super().__init__(parent)
        self.mode = mode
        self.region = region

    def run(self) -> None:
        try:
            from .capture import active_window_rect, grab_screen, require_rect

            rect = self.region
            if self.mode not in ("window", "region", "full"):
                raise ValueError("未知的截图模式，请重新选择截图范围。")
            if rect is None and self.mode == "window":
                rect = active_window_rect()
            if self.mode != "full" or rect is not None:
                rect = require_rect(rect)
            self.ready.emit(grab_screen(rect))
        except Exception as exc:
            self.failed.emit(str(exc))


class ConnectionTestWorker(QThread):
    """Test an OpenAI-compatible API endpoint without blocking the UI thread."""

    succeeded = Signal(str)
    failed = Signal(str)

    def __init__(self, client: OpenAICompatibleClient, parent=None) -> None:
        super().__init__(parent)
        self.client = client

    def run(self) -> None:
        try:
            message = self.client.test_connection()
            self.succeeded.emit(message)
        except Exception as exc:
            self.failed.emit(str(exc))
