"""All user data and indexes in these tests live under a disposable root."""

import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

from app import config, notes, rag
from app.history import HistoryStore


class TemporaryStorage(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.settings = self.root / "config.json"
        self.index = self.root / "index"
        for obj, attr, value in (
            (config, "APP_DIR", self.root),
            (rag, "APP_DIR", self.root),
            (rag, "INDEX_DIR", self.index),
            (notes, "NOTES_DIR", self.root / "notes"),
        ):
            self.enterContext(patch.object(obj, attr, value))
        self.enterContext(patch.dict(os.environ, COPILOT_CONFIG=str(self.settings)))


class HistoryTests(TemporaryStorage):
    def setUp(self):
        super().setUp()
        self.db = self.root / "test.db"
        self.store = HistoryStore(self.db)

    def test_active_protection_cascade_and_late_write(self):
        sid = self.store.create_session("测试")
        self.store.add_transcript(sid, "you", "发言")
        self.store.add_bookmark(sid, "标记")
        self.store.add_interaction(sid, "interview", "问题", "回答")
        self.assertFalse(self.store.delete_session(sid))
        self.assertEqual(len(self.store.get_session_detail(sid)["transcripts"]), 1)
        self.assertTrue(self.store.list_sessions()[0]["active"])
        self.store.end_session(sid)
        self.assertFalse(self.store.list_sessions()[0]["active"])
        self.assertTrue(self.store.delete_session(sid))
        self.assertFalse(self.store.delete_session(sid))
        with closing(self.store._connect()) as conn:
            self.assertEqual(conn.execute("PRAGMA foreign_keys").fetchone()[0], 1)
            for table in ("bookmarks", "transcripts", "interactions"):
                self.assertEqual(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0], 0)
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute(
                    "INSERT INTO transcripts(session_id, ts, text) VALUES (?,?,?)",
                    (sid, "00:00", "迟到的数据"),
                )

    def test_previous_unclosed_sessions_are_not_active_or_truncated(self):
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.executemany(
                "INSERT INTO sessions(title,started_at) VALUES (?,?)",
                [(f"旧会话{i}", "2000-01-01") for i in range(90)],
            )
        self.assertEqual(len(self.store.list_sessions()), 90)
        self.assertEqual(len(self.store.list_sessions(limit=2)), 2)
        self.assertTrue(self.store.delete_session(1))

    def test_delayed_events_after_deletion_do_not_recreate_orphan_records(self):
        sid = self.store.create_session()
        self.store.end_session(sid)
        self.assertTrue(self.store.delete_session(sid))
        self.store.add_interaction(sid, "interview", "延迟问题", "回答")
        self.store.add_transcript(sid, "them", "延迟转写")
        self.assertEqual(self.store.add_bookmark(sid, "延迟书签"), 0)
        self.assertEqual(self.store.list_sessions(), [])
        with closing(sqlite3.connect(self.db)) as conn:
            self.assertEqual(conn.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_review_followups_and_full_markdown_are_both_retained(self):
        sid = self.store.create_session()
        summary = "## 复盘\n练习表达\n\n## 后续复习待办\n- 补充例子\n- 验证差异"
        self.store.save_review(sid, summary)
        detail = self.store.get_session_detail(sid)
        self.assertEqual(detail["summary"], summary)
        self.assertEqual(detail["action_items"], "- 补充例子\n- 验证差异")
        self.store.save_review(sid, "只是一段复盘，没有清单")
        self.assertEqual(self.store.get_session_detail(sid)["action_items"], "")
        self.store.save_review(sid, "## 后续复习待办\n无")
        self.assertEqual(self.store.get_session_detail(sid)["action_items"], "")
        self.store.save_review(sid, summary, "明确传入的清单")
        self.assertEqual(self.store.get_session_detail(sid)["action_items"], "明确传入的清单")

    def test_search_includes_old_matches_reviews_and_bookmarks(self):
        sid = self.store.create_session("甲")
        self.store.add_transcript(sid, "them", "earlytranscript")
        self.store.add_interaction(sid, "interview", "问", "背景" * 400 + " earlyquestion")
        self.store.add_bookmark(sid, "uniquelabel", "uniquequote")
        self.store.save_review(sid, "uniquesummary", "uniquetodo")
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.executemany(
                "INSERT INTO transcripts(session_id,ts,text) VALUES (?,?,?)",
                [(sid, "12:00", "irrelevant")] * 1500,
            )
            conn.executemany(
                "INSERT INTO interactions(session_id,ts,question) VALUES (?,?,?)",
                [(sid, "12:00", "other")] * 600,
            )
        for query in (
            "earlytranscript",
            "earlyquestion",
            "uniquesummary",
            "uniquetodo",
            "uniquelabel",
            "uniquequote",
        ):
            with self.subTest(query=query):
                hits = self.store.search_snippets(query, company="甲", top_k=1)
                self.assertEqual(len(hits), 1)
                self.assertEqual(hits[0]["session_id"], sid)
                self.assertIn(query, hits[0]["text"])
        self.assertEqual(self.store.search_snippets("earlytranscript", company="乙"), [])
        self.assertTrue(self.store.list_sessions()[0]["has_review"])


class ConfigTests(TemporaryStorage):
    def test_bad_config_is_left_untouched_and_explained(self):
        for data in (
            b"{",
            b"\xff",
            b"[]",
            b'{"audio":42}',
            b'{"knowledge":{"folders":{"A":"path"}}}',
            b'{"asr_local":{"enabled":"False"}}',
            b'{"answer":{"min_new_chars":null}}',
            b'{"extension":{"extra":NaN}}',
        ):
            with self.subTest(raw=data):
                self.settings.write_bytes(data)
                with self.assertRaisesRegex(OSError, "config.json"):
                    config.load_config()
                with self.assertRaises(OSError):
                    config.save_config(config.DEFAULT_CONFIG)
                self.assertEqual(self.settings.read_bytes(), data)

    def test_atomic_write_failure_keeps_old_values_and_no_temp(self):
        data = config.load_config()
        self.assertEqual(data, config.DEFAULT_CONFIG)
        data["knowledge"]["company"] = "甲"
        with patch("os.replace", side_effect=OSError("磁盘错误")):
            with self.assertRaisesRegex(OSError, "磁盘错误"):
                config.save_config(data)
        self.assertEqual(config.load_config()["knowledge"]["company"], "")
        self.assertEqual(list(self.root.iterdir()), [self.settings])

    def test_merge_legacy_and_roundtrip(self):
        self.settings.write_text('{"audio":{"chunk_seconds":3},"extra":1}', encoding="utf-8")
        data = config.load_config()
        self.assertTrue(data["asr_local"]["enabled"])
        data["knowledge"]["folders"] = {"甲": ["项目"]}
        config.save_config(data)
        self.assertEqual(config.load_config(), data)
        self.assertEqual(data["extra"], 1)
        self.assertEqual(data["audio"]["chunk_seconds"], 3)

    def test_loopback_only(self):
        for url in ("http://localhost:11434/v1", "http://127.0.0.1/v1", "https://[::1]/v1"):
            self.assertTrue(config.is_loopback_url(url))
        for url in (
            "https://example.invalid",
            "http://localhost.example",
            "ftp://localhost",
            "http://[invalid",
            "http://localhost:99999",
            "http://name@localhost",
        ):
            self.assertFalse(config.is_loopback_url(url))


class NotesTests(TemporaryStorage):
    def test_export_drops_own_speech_and_detects_attachment_type(self):
        book = notes.NoteBook()
        self.assertFalse(book.add_interview("[12:33:00][我] 我的发言"))
        self.assertTrue(book.add_interview("[12:34:00][对方] 项目\n[我] 我的发言\n[对方] 收益？"))
        self.assertFalse(book.add_interview("项目 收益？"))
        book.add_exam([b"\xff\xd8\xffdata", b"\x89PNG\r\n\x1a\n"])
        path = book.save()
        text = path.read_text(encoding="utf-8")
        self.assertIn("1. 项目 收益？", text)
        self.assertNotIn("我的发言", text)
        for name in ("第1题-1.jpg", "第1题-2.png"):
            self.assertIn(name, text)
            self.assertTrue((path.parent / "题目截图" / name).is_file())
        self.assertEqual(book.count, 0)

    def test_two_saves_within_a_second_do_not_overwrite(self):
        with patch.object(notes, "datetime") as clock:
            clock.now.return_value = datetime(2025, 1, 1)
            book = notes.NoteBook()
            book.add_interview("第一次")
            first = book.save()
            book.add_interview("第二次")
            self.assertNotEqual(first, book.save())
            self.assertIn("第一次", first.read_text(encoding="utf-8"))


class RagTests(TemporaryStorage):
    def setUp(self):
        super().setUp()
        self.idx = rag.FolderIndexer()
        self.work = self.root / "docs"
        self.work.mkdir()
        self.folders = [str(self.work)]

    def test_private_data_and_symlinks_are_excluded(self):
        self.settings = self.root / "custom.json"
        self.enterContext(patch.dict(os.environ, COPILOT_CONFIG=str(self.settings)))
        for rel in (
            "custom.json",
            "config.json",
            "docs/credentials.json",
            "docs/.private.md",
            "index/other.json",
            "knowledge/companies/乙.md",
            "notes/题目.md",
            "docs/node_modules/test.md",
            "docs/.git/check.md",
        ):
            path = self.root / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("privateword", encoding="utf-8")
        if os.name != "nt":
            (self.work / "alias.txt").symlink_to(self.settings)
        (self.work / "public.md").write_text("publicword", encoding="utf-8")
        self.assertEqual(self.idx.retrieve("privateword", [str(self.root)]), [])
        self.assertEqual(self.idx.retrieve("publicword", [str(self.root)])[0]["source"], "public.md")
        self.assertNotIn("privateword", self.idx._index_file("").read_text(encoding="utf-8"))

    def test_blank_pdf_retry_and_forced_rebuild(self):
        (self.work / "resume.pdf").write_bytes(b"%PDF-demo")
        with patch.object(rag, "_extract_pdf", return_value="  \n"):
            stats = self.idx.sync_folders(self.folders)
        self.assertEqual((stats["failed"], stats["chunks"]), (1, 0))
        with patch.object(rag, "_extract_pdf", return_value="firstword"):
            self.assertEqual(self.idx.sync_folders(self.folders, force=True)["failed"], 0)
        with patch.object(rag, "_extract_pdf", return_value="secondword"):
            self.assertEqual(self.idx.sync_folders(self.folders)["updated"], 0)
            self.assertEqual(self.idx.sync_folders(self.folders, force=True)["updated"], 1)
        self.assertEqual(self.idx.retrieve("firstword", self.folders), [])
        self.assertTrue(self.idx.retrieve("secondword", self.folders))

    def test_real_generated_pdf_with_text_and_empty_pdf(self):
        for name in ("project", "blank"):
            writer = PdfWriter()
            page = writer.add_blank_page(width=180, height=90)
            if name == "project":
                font = DictionaryObject(
                    {
                        NameObject("/Type"): NameObject("/Font"),
                        NameObject("/Subtype"): NameObject("/Type1"),
                        NameObject("/BaseFont"): NameObject("/Helvetica"),
                    }
                )
                page[NameObject("/Resources")] = DictionaryObject(
                    {
                        NameObject("/Font"): DictionaryObject({NameObject("/F1"): font}),
                    }
                )
                stream = DecodedStreamObject()
                stream.set_data(b"BT /F1 12 Tf 10 35 Td (projectalpha) Tj ET")
                page[NameObject("/Contents")] = stream
            with (self.work / f"{name}.pdf").open("wb") as out:
                writer.write(out)
        stats = self.idx.sync_folders(self.folders)
        self.assertEqual((stats["files"], stats["failed"], stats["chunks"]), (2, 1, 1))
        self.assertEqual(self.idx.retrieve("projectalpha", self.folders)[0]["source"], "project.pdf")

    def test_incremental_rescan_updates_removed_files_and_reuses_tokens(self):
        doc = self.work / "project.txt"
        doc.write_text("firstword", encoding="utf-8")
        self.assertTrue(self.idx.retrieve("firstword", self.folders))
        with patch.object(rag, "_tokenize", wraps=rag._tokenize) as tokenize:
            self.assertTrue(self.idx.retrieve("firstword", self.folders))
            self.assertEqual(tokenize.call_count, 1)
        stat = doc.stat()
        doc.write_text("secondword", encoding="utf-8")
        os.utime(doc, ns=(stat.st_atime_ns, stat.st_mtime_ns))
        self.assertTrue(self.idx.retrieve("secondword", self.folders))
        doc.unlink()
        self.assertEqual(self.idx.retrieve("secondword", self.folders), [])

    def test_remove_folder_clears_cache_and_persisted_scopes(self):
        sibling = self.root / "docs2"
        sibling.mkdir()
        (sibling / "keep.md").write_text("keepme", encoding="utf-8")
        (self.work / "remove.md").write_text("dropme", encoding="utf-8")
        for scope in ("", "甲", "乙"):
            self.idx.sync_folders(self.folders + [str(sibling)], scope)
        self.idx.remove_folder(str(self.work), scope="甲")
        for scope in ("", "甲", "乙"):
            content = self.idx._index_file(scope).read_text(encoding="utf-8")
            self.assertEqual("dropme" in content, scope != "甲")
        rag.FolderIndexer().remove_folder(str(self.work))
        for scope in ("", "甲", "乙"):
            content = self.idx._index_file(scope).read_text(encoding="utf-8")
            self.assertNotIn("dropme", content)
            self.assertIn("keepme", content)

    def test_failed_index_write_keeps_previous_index_and_retries_cleanly(self):
        doc = self.work / "project.txt"
        doc.write_text("oldtext", encoding="utf-8")
        self.assertTrue(self.idx.retrieve("oldtext", self.folders))
        doc.write_text("newcontent", encoding="utf-8")
        with patch("os.replace", side_effect=OSError("磁盘已满")):
            with self.assertRaisesRegex(OSError, "磁盘已满"):
                self.idx.retrieve("newcontent", self.folders)
        self.assertIn("oldtext", self.idx._index_file("").read_text(encoding="utf-8"))
        self.assertTrue(self.idx.retrieve("newcontent", self.folders))
        self.assertEqual(self.idx.retrieve("oldtext", self.folders), [])
        self.assertNotIn("oldtext", self.idx._index_file("").read_text(encoding="utf-8"))
