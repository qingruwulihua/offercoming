from __future__ import annotations

import json
import math
import os
import re
import stat
import threading
import time
import xml.etree.ElementTree as ET
import zipfile
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from heapq import nlargest
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from .config import APP_DIR, atomic_write_text, config_path, sanitize_company_name
from .pdf_ocr import PDFPage, PDFResult, extract_pdf

INDEX_DIR = APP_DIR / "index"
_PDF_VERSION = 2
_PDF_STATS = ("pdf_pages", "ocr_pages", "failed_pages", "skipped_pages", "ocr_unavailable")
_BACKGROUND = ThreadPoolExecutor(max_workers=1, thread_name_prefix="rag-refresh")

SUPPORTED_EXTS = {
    ".md",
    ".txt",
    ".py",
    ".js",
    ".ts",
    ".tsx",
    ".jsx",
    ".java",
    ".go",
    ".rs",
    ".cpp",
    ".c",
    ".h",
    ".json",
    ".yaml",
    ".yml",
    ".csv",
    ".sql",
    ".html",
    ".docx",
    ".pdf",
}

SKIP_DIRS = {
    ".git",
    "node_modules",
    "__pycache__",
    ".venv",
    "venv",
    "dist",
    "build",
    ".idea",
    ".vscode",
}

PRIVATE_NAMES = {
    "config.json",
    "auth.json",
    "credentials.json",
    "tokens.txt",
    "token.json",
    "secrets.json",
    "secrets.yaml",
    "secrets.yml",
    "passwords.txt",
    "passwords.csv",
}

DEPTH_PROFILES: Dict[str, Tuple[int, int]] = {
    # depth -> (top_k chunks, max total chars)
    "lean": (2, 1200),
    "balanced": (4, 2800),
    "deep": (8, 6000),
}


def _tokenize(text: str) -> List[str]:
    low = (text or "").lower()
    # 去掉句末标点，保留 .NET、Node.js、C++ 和 C# 本身的符号。
    tokens = (token.rstrip(".-").lstrip("-") for token in re.findall(r"[a-z0-9_+#.-]{2,}", low))
    words = [word for word in tokens if len(word) >= 2]
    cjk = re.findall(r"[\u4e00-\u9fff]", low)
    bigrams = [cjk[i] + cjk[i + 1] for i in range(len(cjk) - 1)]
    return words + bigrams


def _extract_docx(path: Path) -> str:
    try:
        with zipfile.ZipFile(path) as zf:
            if zf.getinfo("word/document.xml").file_size > 16_000_000:
                return ""
            xml_bytes = zf.read("word/document.xml")
        root = ET.fromstring(xml_bytes)
        texts = [el.text for el in root.iter() if el.text and el.tag.endswith("}t")]
        return "\n".join(texts)
    except Exception:
        return ""


def _extract_pdf(path: Path, *, cancelled: Callable[[], bool]) -> PDFResult:
    return extract_pdf(path, cancelled=cancelled)


def _read_file_text(path: Path) -> str:
    ext = path.suffix.lower()
    if ext == ".docx":
        return _extract_docx(path)
    try:
        if path.stat().st_size > 2_000_000:
            return ""
        return path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return ""


def _chunk_text(text: str, chunk_size: int = 650, overlap: int = 100) -> List[str]:
    cleaned = re.sub(r"\n{3,}", "\n\n", (text or "").strip())
    if not cleaned:
        return []
    chunks: List[str] = []
    start = 0
    n = len(cleaned)
    while start < n:
        end = min(n, start + chunk_size)
        piece = cleaned[start:end].strip()
        if piece:
            chunks.append(piece)
        if end >= n:
            break
        start = max(start + 1, end - overlap)
    return chunks


def _stamp(path: Path) -> list[int]:
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode):
        return []
    return [info.st_mtime_ns, info.st_size, info.st_ctime_ns]


def _entry(path: Path, stamp: list[int], cancelled: Callable[[], bool]) -> Dict[str, Any]:
    info = {"name": path.name, "stamp": stamp}
    if path.suffix.lower() != ".pdf":
        return dict(info, chunks=_chunk_text(_read_file_text(path)))
    result = _extract_pdf(path, cancelled=cancelled)
    if isinstance(result, str):  # 兼容只返回纯文本的提取器。
        method = "text" if result.strip() else "empty"
        result = PDFResult(pages=[PDFPage(1, result.strip(), method)], total_pages=1)
    chunks = []
    locations = []
    for page in result.pages:
        pieces = _chunk_text(page.text)
        chunks.extend(pieces)
        locations.extend([[page.number, page.method] for _ in pieces])
    return dict(
        info,
        chunks=chunks,
        locations=locations,
        pdf_version=_PDF_VERSION,
        pdf_pages=result.total_pages,
        ocr_pages=result.ocr_pages,
        failed_pages=result.failed_pages,
        skipped_pages=result.skipped_pages,
        ocr_unavailable=int(result.ocr_unavailable),
    )


def _reusable(info: Any, path: Path, stamp: list[int]) -> bool:
    if not isinstance(info, dict) or info.get("name") != path.name or info.get("stamp") != stamp:
        return False
    if not isinstance(stamp, list) or len(stamp) != 3 or not all(type(v) is int for v in stamp):
        return False
    chunks = info.get("chunks")
    if not isinstance(chunks, list) or not all(isinstance(c, str) for c in chunks):
        return False
    if path.suffix.lower() != ".pdf":
        return "locations" not in info
    if info.get("pdf_version") != _PDF_VERSION:
        return False
    locations = info.get("locations")
    return (
        isinstance(locations, list)
        and len(locations) == len(chunks)
        and all(
            isinstance(loc, list) and len(loc) == 2 and type(loc[0]) is int and isinstance(loc[1], str)
            for loc in locations
        )
        and all(type(info.get(k)) is int for k in _PDF_STATS)
    )


@dataclass(frozen=True)
class _Document:
    path: Path
    stamp: list[int]
    text: str
    length: int
    page: Optional[int]
    pages: int
    method: str


@dataclass
class _SearchIndex:
    docs: List[_Document]
    postings: Dict[str, Dict[int, int]]
    avg_length: float
    roots: tuple[str, ...]

    @classmethod
    def build(cls, files: Dict[str, Any], roots: tuple[str, ...]) -> "_SearchIndex":
        docs = []
        postings: Dict[str, Dict[int, int]] = {}
        for key, info in files.items():
            locations = info.get("locations")
            path = Path(key)
            for i, chunk in enumerate(info["chunks"]):
                tokens = _tokenize(chunk)
                if not tokens:
                    continue
                doc_id = len(docs)
                page, method = locations[i] if locations else (None, "")
                docs.append(
                    _Document(
                        path, info["stamp"], chunk, len(tokens), page, info.get("pdf_pages", 0), method
                    )
                )
                for word, count in Counter(tokens).items():
                    postings.setdefault(word, {})[doc_id] = count
        return cls(docs, postings, sum(doc.length for doc in docs) / max(1, len(docs)), roots)

    def search(self, words: List[str], depth: str) -> List[Dict[str, Any]]:
        top_k, max_chars = DEPTH_PROFILES.get(depth, DEPTH_PROFILES["balanced"])
        scores: Dict[int, float] = {}
        k1, b = 1.5, 0.75
        for word in dict.fromkeys(words):
            matches = self.postings.get(word)
            if not matches:
                continue
            idf = math.log1p((len(self.docs) - len(matches) + 0.5) / (len(matches) + 0.5))
            for doc_id, freq in matches.items():
                length = self.docs[doc_id].length
                norm = k1 * (1 - b + b * length / self.avg_length)
                scores[doc_id] = scores.get(doc_id, 0.0) + idf * freq * (k1 + 1) / (freq + norm)
        if not scores:
            return []
        # 挂载路径本身可能是符号链接。它被重定向后，原目标文件的时间戳仍可能完全一致。
        live_roots = []
        for folder in self.roots:
            try:
                live_roots.append(Path(folder).resolve(strict=True))
            except (OSError, RuntimeError):
                continue
        hits = []
        for doc_id in nlargest(top_k, scores, key=scores.get):
            doc = self.docs[doc_id]
            if not any(doc.path.is_relative_to(root) for root in live_roots):
                continue
            # 实时快照可能早于文件修改、删除或替换。临发送前检查命中的少量文件。
            try:
                if doc.path.resolve(strict=True) != doc.path or _stamp(doc.path) != doc.stamp:
                    continue
            except (OSError, RuntimeError):
                continue
            if len(doc.text) > max_chars:
                break
            hit: Dict[str, Any] = {"source": doc.path.name, "text": doc.text}
            if doc.page is not None:
                if doc.pages > 1:
                    hit["source"] += f" 第 {doc.page} 页"
                hit.update(page=doc.page, method=doc.method)
            hits.append(hit)
            max_chars -= len(doc.text)
        return hits


def _folders_key(folders: List[str]) -> tuple[str, ...]:
    # 不在 GUI 线程 resolve 路径或访问网络挂载点。
    return tuple(
        sorted({os.path.normcase(os.path.abspath(os.path.expanduser(str(f)))) for f in folders if f})
    )


def _empty_stats() -> Dict[str, int]:
    return dict.fromkeys(("files", "chunks", "updated", "failed", "cancelled", *_PDF_STATS), 0)


def _private_dirs() -> set[Path]:
    folders = {INDEX_DIR.resolve()}
    folders.update((APP_DIR / name).resolve() for name in ("knowledge", "notes", "models"))
    return folders


def _visible_cache(roots: tuple[str, ...], files: Dict[str, Any]) -> Dict[str, Any]:
    """旧磁盘缓存可能包含已撤销挂载的资料。先按现有授权过滤，命中时再核对文件时间戳。"""
    bases = [Path(root).resolve() for root in roots]
    private = _private_dirs()
    config = config_path().resolve()
    visible = {}
    for key, info in files.items():
        path = Path(key)
        if not path.is_absolute() or path.suffix.lower() not in SUPPORTED_EXTS:
            continue
        if path == config or path.name.lower() in PRIVATE_NAMES or path.name.startswith("."):
            continue
        if any(path.is_relative_to(p) for p in private):
            continue
        if not isinstance(info, dict) or not _reusable(info, path, info.get("stamp")):
            continue
        for base in bases:
            if not path.is_relative_to(base):
                continue
            parts = path.relative_to(base).parts
            if parts and not any(p.startswith(".") or p in SKIP_DIRS for p in parts[:-1]):
                visible[key] = info
                break
    return visible


class FolderIndexer:
    """后台读取并构建快照。挂载授权变更立即使旧快照和排队任务失效。"""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._scan_lock = threading.Lock()
        self._cache: Dict[Path, Dict[str, Any]] = {}
        self._views: Dict[Path, Tuple[tuple[str, ...], _SearchIndex, float]] = {}
        self._allowed: Optional[dict[str, tuple[str, ...]]] = None
        self._generation = 0
        self._pending: Counter[tuple[int, str]] = Counter()
        self._refresh_errors: set[str] = set()

    def set_folders(self, folders_map: Dict[str, List[str]]) -> None:
        """只更新授权状态，不在应用启动时读取或索引文档。"""
        allowed = {scope: _folders_key(paths) for scope, paths in (folders_map or {}).items() if paths}
        with self._lock:
            if allowed != self._allowed:
                self._allowed = allowed
                self._generation += 1
                self._views.clear()
                self._refresh_errors.clear()

    def _authorized(self, roots: tuple[str, ...], scope: str) -> bool:
        if self._allowed is None:
            return True
        allowed = set(self._allowed.get("", ()))
        allowed.update(self._allowed.get(scope, ()))
        return allowed == set(roots)

    def is_syncing(self, scope: Optional[str] = None) -> bool:
        with self._lock:
            return any(
                gen == self._generation and (scope is None or key == scope) for gen, key in self._pending
            )

    def cancel_sync(self) -> None:
        """中止已有任务，保留授权范围以供用户手动重建。"""
        with self._lock:
            self._generation += 1
            self._refresh_errors.clear()

    def _index_file(self, scope: str) -> Path:
        name = sanitize_company_name(scope) if scope else "_global"
        return INDEX_DIR / f"{name}.json"

    @staticmethod
    def _read_index(path: Path) -> Dict[str, Any]:
        if not path.is_symlink() and path.is_file():
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(data, dict) and isinstance(data.get("files"), dict):
                    return data
            except (OSError, ValueError, RecursionError):
                pass
        return {"files": {}}

    def _load_index(self, scope: str) -> Dict[str, Any]:
        path = self._index_file(scope)
        if path not in self._cache:
            self._cache[path] = self._read_index(path)
        return self._cache[path]

    def _save(self, path: Path, data: Dict[str, Any], encoded: Optional[str] = None) -> None:
        self._views.pop(path, None)
        try:
            atomic_write_text(
                path, encoded if encoded is not None else json.dumps(data, ensure_ascii=False)
            )
        except OSError:
            # 释放缓存，让下次扫描可重试，而非永久保留一个未落盘的“成功”状态。
            self._cache.pop(path, None)
            raise

    def _prune(self, path: Path, discard: Callable[[Path], bool]) -> None:
        data = self._cache.get(path)
        if data is None:
            data = self._read_index(path)
        files = data["files"]
        removed = [key for key in files if discard(Path(key))]
        if removed:
            for key in removed:
                del files[key]
            self._save(path, data)

    def prune_folders(self, folders: List[str], scope: str = "") -> None:
        """移除不再挂载的片段，不读取原始文档。"""
        roots = [Path(f).expanduser().resolve() for f in folders if f]
        with self._lock:
            self._generation += 1
            self._views.pop(self._index_file(scope), None)
            self._prune(self._index_file(scope), lambda p: not any(p.is_relative_to(r) for r in roots))

    def remove_folder(self, path: str, scope: Optional[str] = None) -> None:
        """全局挂载可能出现在各公司旧索引中，移除时也清理未加载的索引。"""
        if not path:
            return
        root = Path(path).expanduser().resolve()
        with self._lock:
            self._generation += 1
            paths = (
                {self._index_file(scope)}
                if scope is not None
                else set(self._cache).union(INDEX_DIR.glob("*.json"))
            )
            for target in paths:
                self._views.pop(target, None)
                self._prune(target, lambda p: p.is_relative_to(root))

    def sync_folders(self, folders: List[str], scope: str = "", force: bool = False) -> Dict[str, int]:
        """手动挂载、重建和历史检索走完整同步，实时问答仅使用已发布的快照。"""
        roots = _folders_key(folders or [])
        with self._lock:
            if not self._authorized(roots, scope):
                return dict(_empty_stats(), cancelled=1)
            generation = self._generation
            self._pending[generation, scope] += 1
        return self._sync(roots, scope, force, generation)

    def _sync(
        self,
        roots: tuple[str, ...],
        scope: str,
        force: bool,
        generation: int,
        cache_ready: Optional[threading.Event] = None,
    ) -> Dict[str, int]:
        def cancelled() -> bool:
            with self._lock:
                return generation != self._generation

        try:
            # 扫描任务串行以复用缓存。此锁与撤销授权、快照查询无关。
            with self._scan_lock:
                index_path = self._index_file(scope)
                with self._lock:
                    if cancelled():
                        return dict(_empty_stats(), cancelled=1)
                    cached = self._cache.get(index_path)
                    view = self._views.get(index_path)
                    previous = dict(cached["files"]) if cached is not None else None
                if previous is None:
                    previous = self._read_index(index_path)["files"]

                if cache_ready is not None:
                    if previous and view is None and not cancelled():
                        visible = _visible_cache(roots, previous)
                        if visible:
                            view = (roots, _SearchIndex.build(visible, roots), time.monotonic())
                            with self._lock:
                                if cancelled():
                                    return dict(_empty_stats(), cancelled=1)
                                self._views[index_path] = view
                    cache_ready.set()
                files, stats = self._scan(roots, previous, force, cancelled)
                if cancelled():
                    return dict(_empty_stats(), cancelled=1)
                changed = bool(stats["updated"] or previous.keys() != files.keys())
                if changed or view is None or view[0] != roots:
                    search = _SearchIndex.build(files, roots)
                else:
                    search = view[1]
                data = {"files": files}
                encoded = json.dumps(data, ensure_ascii=False) if changed else None
                with self._lock:
                    if cancelled():
                        return dict(_empty_stats(), cancelled=1)
                    if changed:
                        self._save(index_path, data, encoded)
                    self._cache[index_path] = data
                    self._views[index_path] = (roots, search, time.monotonic())
                    self._refresh_errors.discard(scope)
                return stats
        finally:
            with self._lock:
                self._pending[generation, scope] -= 1
                if not self._pending[generation, scope]:
                    del self._pending[generation, scope]

    @staticmethod
    def _scan(roots, previous, force, cancelled):
        private_dirs = _private_dirs()
        private_config = config_path().resolve()
        stats = _empty_stats()
        files = {}

        def inaccessible(_exc: OSError) -> None:
            stats["failed"] += 1

        for folder in roots:
            base = Path(folder).resolve()
            if not base.is_dir() or any(base.is_relative_to(p) for p in private_dirs):
                stats["failed"] += 1
                continue
            for root, dirs, names in os.walk(base, onerror=inaccessible, followlinks=False):
                if cancelled():
                    return {}, stats
                parent = Path(root)
                dirs[:] = [
                    d
                    for d in dirs
                    if not d.startswith(".")
                    and d not in SKIP_DIRS
                    and parent / d not in private_dirs
                    and not (parent / d).is_symlink()
                ]
                for name in names:
                    if name.startswith(".") or name.lower() in PRIVATE_NAMES:
                        continue
                    path = parent / name
                    if path.suffix.lower() not in SUPPORTED_EXTS or path == private_config:
                        continue
                    key = str(path)
                    if key in files:
                        continue
                    if cancelled():
                        return {}, stats
                    try:
                        stamp = _stamp(path)
                        if not stamp:
                            continue
                        info = previous.get(key)
                        if force or not _reusable(info, path, stamp):
                            info = _entry(path, stamp, cancelled)
                            if cancelled():
                                return {}, stats
                            # 长 OCR 期间源文件可能已被替换，不能发布旧内容。
                            if _stamp(path) != stamp:
                                stats["failed"] += 1
                                continue
                            stats["updated"] += 1
                    except OSError:
                        stats["failed"] += 1
                        continue
                    files[key] = info
                    if not info["chunks"]:
                        stats["failed"] += 1
                    stats["chunks"] += len(info["chunks"])
                    if path.suffix.lower() == ".pdf":
                        for k in _PDF_STATS:
                            stats[k] += info[k]
        stats["files"] = len(files)
        return files, stats

    def _refresh(
        self, roots: tuple[str, ...], scope: str, generation: int, cache_ready: Optional[threading.Event]
    ) -> None:
        try:
            self._sync(roots, scope, False, generation, cache_ready)
        except Exception:
            # Future 不会在调用者线程抛错，让下一次实时请求显示索引异常。
            with self._lock:
                if generation == self._generation:
                    self._refresh_errors.add(scope)
        finally:
            if cache_ready is not None:
                cache_ready.set()

    def retrieve(
        self,
        query: str,
        folders: List[str],
        scope: str = "",
        depth: str = "balanced",
        *,
        realtime: bool = False,
    ) -> List[Dict[str, Any]]:
        words = _tokenize(query)
        if not folders or not words:
            return []
        roots = _folders_key(folders)
        if not realtime and self.sync_folders(folders, scope=scope)["cancelled"]:
            return []
        cache_ready = None
        with self._lock:
            if not self._authorized(roots, scope):
                return []
            generation = self._generation
            path = self._index_file(scope)
            view = self._views.get(path)
            if view is not None and view[0] != roots:
                view = None
            if realtime and not self._pending[generation, scope]:
                if view is None or time.monotonic() - view[2] >= 5.0:
                    self._pending[generation, scope] += 1
                    cache_ready = threading.Event() if view is None else None
                    _BACKGROUND.submit(self._refresh, roots, scope, generation, cache_ready)
            if scope in self._refresh_errors:
                self._refresh_errors.discard(scope)
                raise OSError("资料索引更新失败，请检查挂载目录并重建索引。")
        if cache_ready is not None:
            # 首次提问最多等 100 ms 复用已有缓存，不等后台遍历或识别文档。
            cache_ready.wait(timeout=0.1)
            with self._lock:
                view = self._views.get(path)
                if generation != self._generation or view is None or view[0] != roots:
                    return []
        hits = view[1].search(words, depth) if view is not None else []
        with self._lock:
            current = self._views.get(path)
            if generation != self._generation or current is None or view is None:
                return []
            # 无变更的同步只刷新了检查时间，使用同一个检索快照的结果仍然有效。
            return hits if current[1] is view[1] else []


FOLDER_INDEXER = FolderIndexer()
