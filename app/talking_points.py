from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import List, Optional, Tuple

from .config import APP_DIR, atomic_write_text, sanitize_company_name

POINTS_DIR = APP_DIR / "knowledge" / "talking_points"

DEFAULT_TALKING_POINTS = """- 自我介绍：当前岗位、核心技术栈与代表项目一句话总结
- 核心项目 1：业务背景、我负责的架构与关键难点、量化收益
- 核心项目 2：性能优化 / 稳定性治理 / 踩坑与复盘
- 为什么想来贵司：产品方向、技术挑战与个人匹配点
- 反问面试官：团队当前最重要的技术目标与岗位 3 个月期望
"""


@dataclass
class TalkingPoint:
    index: int
    text: str
    done: bool = False


def _extract_tokens(text: str) -> set[str]:
    low = (text or "").lower()
    words = set(re.findall(r"[a-z0-9_+#.-]{2,}", low))
    cjk = re.findall(r"[\u4e00-\u9fff]", low)
    bigrams = {cjk[i] + cjk[i + 1] for i in range(len(cjk) - 1)}
    return words | bigrams


def points_path(company: str = "") -> Path:
    name = sanitize_company_name(company) if company else "_default"
    return POINTS_DIR / f"{name}.md"


def load_talking_points_raw(company: str = "") -> str:
    path = points_path(company)
    if path.is_file():
        try:
            return path.read_text(encoding="utf-8")
        except OSError:
            pass
    return DEFAULT_TALKING_POINTS


def save_talking_points_raw(text: str, company: str = "") -> None:
    path = points_path(company)
    atomic_write_text(path, text or "")


class TalkingPointsTracker:
    """语音跟随提词卡：按行解析要点，并根据你实时说出的话自动勾选已讲条目。"""

    def __init__(self, raw_text: str = "") -> None:
        self.points: List[TalkingPoint] = []
        self.active_index: int = 0
        self._recent_speech: List[str] = []
        self.load(raw_text)

    def load(self, raw_text: str) -> None:
        self.points.clear()
        self._recent_speech.clear()
        idx = 0
        for line in (raw_text or "").splitlines():
            s = line.strip()
            if not s or s.startswith("#"):
                continue
            done = False
            if s.startswith(("- [x] ", "- [X] ", "* [x] ")):
                done = True
                s = s[6:].strip()
            elif s.startswith(("- [ ] ", "* [ ] ")):
                s = s[6:].strip()
            elif s.startswith(("- ", "* ", "• ")):
                s = s[2:].strip()
            if s:
                self.points.append(TalkingPoint(index=idx, text=s, done=done))
                idx += 1
        self._advance_active()

    def reset_progress(self) -> None:
        for p in self.points:
            p.done = False
        self._recent_speech.clear()
        self.active_index = 0

    def set_done(self, index: int, done: bool) -> None:
        if 0 <= index < len(self.points):
            self.points[index].done = bool(done)
            self._advance_active()

    def _advance_active(self) -> None:
        for p in self.points:
            if not p.done:
                self.active_index = p.index
                return
        self.active_index = max(0, len(self.points) - 1)

    def feed_speech(self, spoken_text: str) -> Optional[int]:
        """喂入你刚说出的转写文本；命中未讲要点时自动勾选并返回该要点索引。"""
        text = (spoken_text or "").strip()
        if not text or not self.points:
            return None
        self._recent_speech.append(text)
        self._recent_speech = self._recent_speech[-4:]
        window_tokens = _extract_tokens(" ".join(self._recent_speech))
        if not window_tokens:
            return None

        best_idx: Optional[int] = None
        best_ratio = 0.0
        for p in self.points:
            if p.done:
                continue
            p_tokens = _extract_tokens(p.text)
            if not p_tokens:
                continue
            overlap = len(p_tokens.intersection(window_tokens))
            # 要点较长时只要命中核心关键词即可，要点短时要求较高覆盖率
            need = min(len(p_tokens), max(3, int(len(p_tokens) * 0.28)))
            ratio = overlap / max(1, len(p_tokens))
            if overlap >= need and ratio > best_ratio:
                best_ratio = ratio
                best_idx = p.index

        if best_idx is not None:
            self.points[best_idx].done = True
            self._advance_active()
        return best_idx

    def progress(self) -> Tuple[int, int]:
        done = sum(1 for p in self.points if p.done)
        return done, len(self.points)
