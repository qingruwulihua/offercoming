from __future__ import annotations

import json
import threading
from collections import deque
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional

from .config import APP_DIR, atomic_write_text

# 旧版调用正文由用户自行管理，不读取、不改写旧日志。
LOG_FILE = APP_DIR / "call_metrics.jsonl"


def estimate_tokens(text: str) -> int:
    """粗略估算中英混合文本的 token 数。"""
    if not text:
        return 0
    cjk = sum(1 for ch in text if "\u4e00" <= ch <= "\u9fff")
    other = len(text) - cjk
    return max(1, int(cjk * 1.4 + other / 3.8))


class CallLogStore:
    """仅在内存展示当前运行的提示和回复，持久化有限条数的指标。"""

    def __init__(self, max_entries: int = 200) -> None:
        self._lock = threading.Lock()
        self._max_entries = max(1, int(max_entries))
        self._entries: List[Dict[str, Any]] = []
        self._listeners: List[Callable[[Dict[str, Any]], None]] = []
        self._load_recent()

    def _load_recent(self) -> None:
        if not LOG_FILE.is_file():
            return
        try:
            with LOG_FILE.open(encoding="utf-8", errors="ignore") as source:
                lines = deque(source, maxlen=self._max_entries)
            for raw in lines:
                raw = raw.strip()
                if not raw:
                    continue
                try:
                    item = json.loads(raw)
                    if isinstance(item, dict):
                        self._entries.append(item)
                except json.JSONDecodeError:
                    continue
        except OSError:
            pass

    def subscribe(self, callback: Callable[[Dict[str, Any]], None]) -> None:
        with self._lock:
            if callback not in self._listeners:
                self._listeners.append(callback)

    def record(
        self,
        *,
        kind: str,
        provider: str,
        model: str,
        thinking: str = "off",
        messages: Optional[List[Dict[str, Any]]] = None,
        response_text: str = "",
        latency_ms: int = 0,
        first_token_ms: int = 0,
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
        error: str = "",
    ) -> Dict[str, Any]:
        prompt_text = self._flatten_messages(messages or [])
        if prompt_tokens <= 0:
            prompt_tokens = estimate_tokens(prompt_text)
        if completion_tokens <= 0 and response_text:
            completion_tokens = estimate_tokens(response_text)

        entry = {
            "ts": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "kind": kind,
            "provider": provider,
            "model": model,
            "thinking": thinking or "off",
            "latency_ms": int(latency_ms),
            "first_token_ms": int(first_token_ms),
            "prompt_tokens": int(prompt_tokens),
            "completion_tokens": int(completion_tokens),
            "prompt": prompt_text[:12000],
            "response": (response_text or "")[:8000],
            "error": error or "",
        }

        with self._lock:
            self._entries.append(entry)
            if len(self._entries) > self._max_entries:
                self._entries = self._entries[-self._max_entries :]
            listeners = list(self._listeners)
            self._persist_metrics()

        for cb in listeners:
            try:
                cb(entry)
            except Exception:
                pass
        return entry

    def _persist_metrics(self) -> None:
        # 仅当前进程内可检查提示正文。历史统计不保留简历、转写、回答或错误体。
        fields = (
            "ts",
            "kind",
            "provider",
            "model",
            "thinking",
            "latency_ms",
            "first_token_ms",
            "prompt_tokens",
            "completion_tokens",
        )
        lines = []
        for item in self._entries:
            record = {k: item[k] for k in fields if k in item}
            record["error"] = "调用未完成" if item.get("error") else ""
            lines.append(json.dumps(record, ensure_ascii=False) + "\n")
        try:
            atomic_write_text(LOG_FILE, "".join(lines))
        except OSError:
            # 指标写入失败时内存记录仍然可用，不影响刚生成的回答。
            return

    def list_entries(self, limit: int = 100) -> List[Dict[str, Any]]:
        with self._lock:
            return list(reversed(self._entries[-limit:]))

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()
            self._persist_metrics()

    @staticmethod
    def _flatten_messages(messages: List[Dict[str, Any]]) -> str:
        parts: List[str] = []
        for msg in messages:
            role = msg.get("role", "user")
            content = msg.get("content", "")
            if isinstance(content, list):
                texts = []
                img_count = 0
                for item in content:
                    if isinstance(item, dict):
                        if item.get("type") == "text":
                            texts.append(str(item.get("text") or ""))
                        elif item.get("type") == "image_url":
                            img_count += 1
                rendered = "\n".join(t for t in texts if t)
                if img_count:
                    rendered += f"\n[附带 {img_count} 张截图]"
                parts.append(f"[{role}]\n{rendered}")
            else:
                parts.append(f"[{role}]\n{content}")
        return "\n\n".join(parts)


CALL_LOG = CallLogStore()
