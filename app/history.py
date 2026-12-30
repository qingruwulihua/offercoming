from __future__ import annotations

import heapq
import re
import sqlite3
import threading
from contextlib import closing, contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional

from .config import APP_DIR

DB_PATH = APP_DIR / "history.db"


def _tokenize(text: str) -> List[str]:
    low = (text or "").lower()
    words = re.findall(r"[a-z0-9_+#.-]{2,}", low)
    cjk = re.findall(r"[\u4e00-\u9fff]", low)
    bigrams = [cjk[i] + cjk[i + 1] for i in range(len(cjk) - 1)]
    return words + bigrams + cjk


class HistoryStore:
    """SQLite 会话历史：自动保存双通道转写、AI 问答、书签、复盘总结与跨场检索。"""

    def __init__(self, db_path: Optional[Path] = None) -> None:
        self._path = db_path or DB_PATH
        self._lock = threading.Lock()
        # 主控与两种面板共享这个实例。上次异常退出留下的空 ended_at 不表示仍在使用。
        self._active: set[int] = set()
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self._path))
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        return conn

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        with self._lock, closing(self._connect()) as conn, conn:
            yield conn

    def _init_db(self) -> None:
        with self._transaction() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS sessions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    title TEXT NOT NULL,
                    company TEXT NOT NULL DEFAULT '',
                    started_at TEXT NOT NULL,
                    ended_at TEXT NOT NULL DEFAULT '',
                    summary TEXT NOT NULL DEFAULT '',
                    action_items TEXT NOT NULL DEFAULT ''
                );
                CREATE TABLE IF NOT EXISTS transcripts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    session_id INTEGER NOT NULL,
                    ts TEXT NOT NULL,
                    speaker TEXT NOT NULL DEFAULT 'them',
                    text TEXT NOT NULL,
                    FOREIGN KEY(session_id) REFERENCES sessions(id) ON DELETE CASCADE
                );
                CREATE TABLE IF NOT EXISTS interactions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    session_id INTEGER NOT NULL,
                    ts TEXT NOT NULL,
                    kind TEXT NOT NULL DEFAULT 'interview',
                    question TEXT NOT NULL DEFAULT '',
                    answer TEXT NOT NULL DEFAULT '',
                    FOREIGN KEY(session_id) REFERENCES sessions(id) ON DELETE CASCADE
                );
                CREATE TABLE IF NOT EXISTS bookmarks (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    session_id INTEGER NOT NULL,
                    ts TEXT NOT NULL,
                    label TEXT NOT NULL DEFAULT '',
                    excerpt TEXT NOT NULL DEFAULT '',
                    FOREIGN KEY(session_id) REFERENCES sessions(id) ON DELETE CASCADE
                );
                CREATE INDEX IF NOT EXISTS transcripts_session ON transcripts(session_id);
                CREATE INDEX IF NOT EXISTS interactions_session ON interactions(session_id);
                CREATE INDEX IF NOT EXISTS bookmarks_session ON bookmarks(session_id);
                CREATE INDEX IF NOT EXISTS sessions_company ON sessions(company);
                """
            )

    def create_session(self, company: str = "", title: str = "") -> int:
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        if not title:
            prefix = f"{company} · " if company else ""
            title = f"{prefix}{datetime.now().strftime('%m-%d %H:%M')}"
        with self._transaction() as conn:
            cur = conn.execute(
                "INSERT INTO sessions (title, company, started_at) VALUES (?, ?, ?)",
                (title, company or "", now),
            )
            sid = int(cur.lastrowid)
            self._active.add(sid)
            return sid

    def end_session(self, session_id: int) -> None:
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with self._transaction() as conn:
            conn.execute(
                "UPDATE sessions SET ended_at = ? WHERE id = ?",
                (now, int(session_id)),
            )
            self._active.discard(int(session_id))

    def add_transcript(self, session_id: int, speaker: str, text: str) -> None:
        text = (text or "").strip()
        if not text:
            return
        ts = datetime.now().strftime("%H:%M:%S")
        # 会话结束后仍可能收到已排队的事件。用同一条 SQL 检查父记录并插入。
        with self._transaction() as conn:
            conn.execute(
                "INSERT INTO transcripts (session_id, ts, speaker, text) "
                "SELECT id, ?, ?, ? FROM sessions WHERE id = ?",
                (ts, speaker or "them", text, int(session_id)),
            )

    def add_interaction(
        self, session_id: int, kind: str, question: str, answer: str
    ) -> None:
        if not (question or answer):
            return
        ts = datetime.now().strftime("%H:%M:%S")
        with self._transaction() as conn:
            conn.execute(
                "INSERT INTO interactions (session_id, ts, kind, question, answer) "
                "SELECT id, ?, ?, ?, ? FROM sessions WHERE id = ?",
                (ts, kind, (question or "").strip(), (answer or "").strip(), int(session_id)),
            )

    def add_bookmark(self, session_id: int, label: str, excerpt: str = "") -> int:
        ts = datetime.now().strftime("%H:%M:%S")
        with self._transaction() as conn:
            cur = conn.execute(
                "INSERT INTO bookmarks (session_id, ts, label, excerpt) "
                "SELECT id, ?, ?, ? FROM sessions WHERE id = ?",
                (ts, label.strip() or "重点标记", excerpt.strip()[-400:], int(session_id)),
            )
            return int(cur.lastrowid) if cur.rowcount else 0

    def save_review(self, session_id: int, summary: str, action_items: str = "") -> None:
        # 正文保持可读，另存明确标出的最后一节供检索和后续复盘使用。
        if not action_items.strip():
            parts = re.split(r"(?m)^##[ \t]+后续复习待办[ \t]*[：:]?[ \t]*$", summary)
            if len(parts) > 1 and not re.search(r"(?m)^#{1,2}\s+", parts[-1]):
                action_items = parts[-1].strip()
                if action_items.strip("- 。") in {"无", "暂无", "无待办"}:
                    action_items = ""
        with self._transaction() as conn:
            conn.execute(
                "UPDATE sessions SET summary = ?, action_items = ? WHERE id = ?",
                (summary.strip(), action_items.strip(), int(session_id)),
            )

    def delete_session(self, session_id: int) -> bool:
        sid = int(session_id)
        with self._transaction() as conn:
            if sid in self._active:
                return False
            cur = conn.execute("DELETE FROM sessions WHERE id = ?", (sid,))
            return cur.rowcount == 1

    def list_sessions(
        self, company: Optional[str] = None, limit: Optional[int] = None
    ) -> List[Dict[str, Any]]:
        params: List[Any] = [company] if company else []
        where = "WHERE s.company = ?" if company else ""
        params.append(-1 if limit is None else int(limit))
        with self._transaction() as conn:
            rows = conn.execute(
                f"""
                SELECT s.*,
                       (SELECT COUNT(*) FROM transcripts t WHERE t.session_id = s.id) AS tr_count,
                       (SELECT COUNT(*) FROM interactions i WHERE i.session_id = s.id) AS qa_count,
                       (SELECT COUNT(*) FROM bookmarks b WHERE b.session_id = s.id) AS bm_count
                FROM sessions s
                {where}
                ORDER BY s.id DESC LIMIT ?
                """,
                params,
            )
            return [
                dict(row, active=row["id"] in self._active, has_review=bool(row["summary"]))
                for row in rows
            ]

    def get_session_detail(self, session_id: int) -> Optional[Dict[str, Any]]:
        with self._transaction() as conn:
            row = conn.execute(
                "SELECT * FROM sessions WHERE id = ?", (int(session_id),)
            ).fetchone()
            if row is None:
                return None
            detail = dict(row)
            detail["transcripts"] = [
                dict(r)
                for r in conn.execute(
                    "SELECT ts, speaker, text FROM transcripts WHERE session_id = ? ORDER BY id ASC",
                    (int(session_id),),
                ).fetchall()
            ]
            detail["interactions"] = [
                dict(r)
                for r in conn.execute(
                    "SELECT ts, kind, question, answer FROM interactions WHERE session_id = ? ORDER BY id ASC",
                    (int(session_id),),
                ).fetchall()
            ]
            detail["bookmarks"] = [
                dict(r)
                for r in conn.execute(
                    "SELECT ts, label, excerpt FROM bookmarks WHERE session_id = ? ORDER BY id ASC",
                    (int(session_id),),
                ).fetchall()
            ]
            return detail

    def search_snippets(
        self, query: str, company: Optional[str] = None, top_k: int = 8
    ) -> List[Dict[str, Any]]:
        """流式扫描全部历史，仅保留前 top_k 条命中，不按日期截断。"""
        q_tokens = set(_tokenize(query))
        if not q_tokens or top_k <= 0:
            return []

        params = (company,) if company else ()
        where = "WHERE s.company = ?" if company else ""
        # 统一列顺序便于逐行排序。查询结构为固定常量，用户输入只作参数。
        sources = (
            ("transcripts t JOIN sessions s ON s.id = t.session_id", "t.id",
             "t.ts, CASE WHEN t.speaker='you' THEN '我' ELSE '对方' END, t.text"),
            ("interactions i JOIN sessions s ON s.id = i.session_id", "i.id",
             "i.ts, 'AI问答', i.question || char(10) || i.answer"),
            ("bookmarks b JOIN sessions s ON s.id = b.session_id", "b.id",
             "b.ts, '书签', b.label || char(10) || b.excerpt"),
            ("sessions s", "s.id",
             "s.started_at, '复盘', CASE WHEN instr(s.summary, s.action_items) > 0 "
             "THEN s.summary ELSE s.summary || char(10) || s.action_items END"),
        )

        def matches(conn: sqlite3.Connection):
            for table, order, fields in sources:
                rows = conn.execute(
                    f"SELECT s.id, s.title, {fields} FROM {table} {where} ORDER BY {order} DESC",
                    params,
                )
                for sid, title, ts, kind, content in rows:
                    content = content.strip()
                    if not content:
                        continue
                    tokens = _tokenize(content)
                    matched = q_tokens.intersection(tokens)
                    if not matched:
                        continue
                    qa = kind == "AI问答"
                    score = len(matched) * (1.15 if qa else 1.0)
                    score /= 1.0 + len(tokens) * (0.015 if qa else 0.02)
                    if len(content) > 600:
                        lower = content.lower()
                        positions = (lower.find(tok) for tok in matched)
                        pos = min((p for p in positions if p >= 0), default=0)
                        start = min(max(0, pos - 180), len(content) - 600)
                        content = content[start:start + 600]
                    yield score, {
                        "source": f"{title} @ {ts} ({kind})",
                        "text": content,
                        "session_id": sid,
                    }

        # 用独立连接读取，检索时不持有写入互斥锁。
        with closing(self._connect()) as conn:
            best = heapq.nlargest(top_k, matches(conn), key=lambda row: row[0])
        return [hit for _, hit in best]
