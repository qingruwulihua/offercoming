"""Disposable PDF fixtures. Vision runs locally on macOS, with no external service."""

import io
import os
import re
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from PIL import Image, ImageDraw, ImageFont
from pypdf import PdfReader, PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

from app import pdf_ocr, rag


def _text_page(writer, text):
    page = writer.add_blank_page(width=504, height=288)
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
    stream.set_data(f"BT /F1 14 Tf 35 252 Td ({text}) Tj ET".encode("ascii"))
    page[NameObject("/Contents")] = stream
    return page


def _scan_page(writer, *, chinese=False, header="", scale=1.0):
    image = Image.new("RGB", (1400, 800), "white")
    paint = ImageDraw.Draw(image)
    if chinese:
        font = ImageFont.truetype("/System/Library/Fonts/STHeiti Medium.ttc", 68)
        paint.text((95, 205), "项目管理 数据分析 风险控制", fill="black", font=font)
        paint.text((95, 365), "RESEARCH TEAM 2026", fill="black", font=font)
    else:
        font = ImageFont.load_default(size=68)
        paint.text((95, 300), "PROJECT ALPHA 2026", fill="black", font=font)
    stream = io.BytesIO()
    image.save(stream, format="PDF", resolution=200.0)
    scan = PdfReader(stream).pages[0]
    if header:
        _text_page(writer, header).merge_scaled_page(scan, scale, over=False)
    else:
        writer.add_page(scan)


def make_mixed_pdf(path):
    writer = PdfWriter()
    _text_page(writer, "Editable native heading")
    _scan_page(writer, chinese=True)
    _scan_page(writer, header="Section 3")
    writer.add_blank_page(width=504, height=288)
    writer.write(path)


class PDFTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.folder = self.root / "docs"
        self.folder.mkdir()
        self.folders = [str(self.folder)]
        self.pdf = self.folder / "demo.pdf"
        self.enterContext(patch.object(rag, "APP_DIR", self.root))
        self.enterContext(patch.object(rag, "INDEX_DIR", self.root / "index"))
        self.enterContext(patch.dict(os.environ, COPILOT_CONFIG=str(self.root / "config.json")))
        self.idx = rag.FolderIndexer()

    @unittest.skipUnless(sys.platform == "darwin", "Vision OCR")
    def test_scan_under_a_long_native_heading_is_searchable(self):
        writer = PdfWriter()
        _scan_page(writer, header="Title " + "Header" * 9)
        _scan_page(
            writer, header="This native paragraph provides enough searchable information to avoid OCR."
        )
        writer.write(self.pdf)
        extracted = pdf_ocr.extract_pdf(self.pdf)
        self.assertIn("PROJECT ALPHA", extracted.text.upper())
        self.assertIn("Header", extracted.text)
        self.assertIn("PROJECT ALPHA", extracted.pages[1].text.upper())
        self.assertIn("native paragraph", extracted.pages[1].text)
        self.assertEqual(extracted.ocr_pages, 2)

    def test_long_native_document_progress_page_sources_and_explicit_limit(self):
        writer = PdfWriter()
        for i in range(1, 46):
            _text_page(writer, f"businesscase{i}")
        writer.write(self.pdf)
        ticks = []
        with patch.object(pdf_ocr, "_recognize") as ocr:
            result = pdf_ocr.extract_pdf(str(self.pdf), progress=lambda n, count: ticks.append((n, count)))
            limited = pdf_ocr.extract_pdf(self.pdf, max_pages=42)
            hits = self.idx.retrieve("businesscase45", self.folders)
        ocr.assert_not_called()
        self.assertEqual((result.total_pages, len(result.pages)), (45, 45))
        self.assertEqual(ticks[-1], (45, 45))
        self.assertIn("businesscase45", result.text)
        self.assertEqual(limited.skipped_pages, 3)
        self.assertTrue(limited.warnings)
        self.assertEqual(hits[0]["source"], "demo.pdf 第 45 页")
        self.assertEqual(hits[0]["page"], 45)
        self.assertEqual(hits[0]["method"], "text")

    @unittest.skipUnless(sys.platform == "darwin", "Apple Vision is only available on macOS")
    def test_real_scan_after_forty_pages(self):
        writer = PdfWriter()
        for i in range(44):
            _text_page(writer, f"nativepage{i + 1}")
        _scan_page(writer, chinese=True)
        writer.write(self.pdf)
        stats = self.idx.sync_folders(self.folders)
        self.assertEqual((stats["pdf_pages"], stats["ocr_pages"], stats["skipped_pages"]), (45, 1, 0))
        hit = self.idx.retrieve("数据分析", self.folders)[0]
        self.assertEqual(hit["source"], "demo.pdf 第 45 页")
        self.assertEqual(hit["method"], "ocr")

    def test_punctuation_does_not_block_keyword_search(self):
        writer = PdfWriter()
        _text_page(writer, "Technology: Node.js. Python. C++. C#. .NET.")
        writer.write(self.pdf)
        for term in ("Node.js", "python", "C++", "C#", ".NET"):
            with self.subTest(term=term):
                self.assertTrue(self.idx.retrieve(term, self.folders))

    @unittest.skipIf(os.name == "nt", "Creating symlinks requires special permissions on Windows")
    def test_repointed_mount_does_not_return_previous_target(self):
        link = self.root / "active"
        link.symlink_to(self.folder, target_is_directory=True)
        folders = [str(link)]
        (self.folder / "old.txt").write_text("oldcontent", encoding="utf-8")
        self.idx.set_folders({"": folders})
        self.idx.sync_folders(folders)
        self.assertTrue(self.idx.retrieve("oldcontent", folders, realtime=True))
        target = self.root / "other"
        target.mkdir()
        link.unlink()
        link.symlink_to(target, target_is_directory=True)
        self.assertFalse(self.idx.retrieve("oldcontent", folders, realtime=True))

    @unittest.skipUnless(sys.platform == "darwin", "Apple Vision is only available on macOS")
    def test_real_bilingual_vision_mixed_pdf_and_index(self):
        make_mixed_pdf(self.pdf)
        result = pdf_ocr.extract_pdf(self.pdf)
        self.assertEqual([p.method for p in result.pages], ["text", "ocr", "ocr", "empty"], result.warnings)
        self.assertEqual((result.ocr_pages, result.failed_pages, result.skipped_pages), (2, 1, 0))
        normalized = re.sub(r"\s+", "", result.text).lower()
        self.assertIn("项目管理", normalized)
        self.assertIn("数据分析", normalized)
        self.assertIn("researchteam", normalized)
        self.assertIn("projectalpha", normalized)
        self.assertIn("Section 3", result.pages[2].text)
        self.assertEqual(result.pages[2].text.count("Section 3"), 1)
        stats = self.idx.sync_folders(self.folders)
        self.assertEqual((stats["pdf_pages"], stats["ocr_pages"], stats["failed_pages"]), (4, 2, 1))
        with patch.object(pdf_ocr, "_recognize", side_effect=AssertionError("repeated OCR")):
            first = self.idx.retrieve("数据分析", self.folders)
            second = self.idx.retrieve("ALPHA", self.folders)
            cached = self.idx.sync_folders(self.folders)
        self.assertEqual(first[0]["page"], 2)
        self.assertEqual(second[0]["page"], 3)
        self.assertEqual(cached["ocr_pages"], 2)
        self.assertEqual(cached["updated"], 0)

    def test_ocr_failure_preserves_native_header_and_neighboring_pages(self):
        writer = PdfWriter()
        _scan_page(writer, header="originalheader")
        _scan_page(writer)
        _text_page(writer, "finaltext")
        writer.write(self.pdf)
        with patch.object(pdf_ocr, "_recognize", side_effect=RuntimeError("unavailable")):
            result = pdf_ocr.extract_pdf(self.pdf)
        self.assertIn("originalheader", result.text)
        self.assertIn("finaltext", result.text)
        self.assertEqual(result.failed_pages, 2)
        self.assertTrue(result.warnings)
        self.pdf.write_bytes(b"not a PDF")
        broken = pdf_ocr.extract_pdf(self.pdf)
        self.assertFalse(broken.text)
        self.assertTrue(broken.warnings)

    def test_cancel_between_pages_reports_partial_result(self):
        writer = PdfWriter()
        _text_page(writer, "initial")
        _scan_page(writer)
        writer.write(self.pdf)
        stopped = threading.Event()
        with patch.object(pdf_ocr, "_recognize") as ocr:
            result = pdf_ocr.extract_pdf(
                self.pdf, cancelled=stopped.is_set, progress=lambda n, total: stopped.set() if n else None
            )
        self.assertTrue(result.cancelled)
        self.assertEqual(result.skipped_pages, 1)
        self.assertEqual(result.text, "initial")
        ocr.assert_not_called()

    def test_missing_engine_is_reported_once_and_preserves_other_pages(self):
        writer = PdfWriter()
        _scan_page(writer, header="sourceheader")
        _scan_page(writer)
        _text_page(writer, "finalpage")
        writer.write(self.pdf)
        with patch.object(pdf_ocr, "_recognize", side_effect=pdf_ocr._Unavailable("missing")) as ocr:
            result = pdf_ocr.extract_pdf(self.pdf)
            self.assertEqual(ocr.call_count, 1)
            stats = self.idx.sync_folders(self.folders)
        self.assertTrue(result.ocr_unavailable)
        self.assertIn("missing", result.warnings)
        self.assertEqual(result.text, "sourceheader\n\nfinalpage")
        self.assertEqual(stats["ocr_unavailable"], 1)
        self.assertEqual(stats["failed_pages"], 2)
        self.assertEqual(stats["failed"], 0)

    def test_renderer_failure_preserves_native_header(self):
        writer = PdfWriter()
        _scan_page(writer, header="sourceheader")
        writer.write(self.pdf)
        with patch("pypdfium2.PdfPage.render", side_effect=RuntimeError("render failed")):
            result = pdf_ocr.extract_pdf(self.pdf)
        self.assertEqual(result.text, "sourceheader")
        self.assertEqual(result.failed_pages, 1)
        self.assertTrue(result.warnings)

    def test_pdfium_missing_can_still_extract_native_text(self):
        writer = PdfWriter()
        _text_page(writer, "plaintext")
        _scan_page(writer)
        writer.write(self.pdf)
        with patch.dict(sys.modules, pypdfium2=None):
            result = pdf_ocr.extract_pdf(self.pdf)
        self.assertTrue(result.ocr_unavailable)
        self.assertEqual(result.text, "plaintext")
        self.assertEqual(result.total_pages, 2)
        self.assertEqual(result.failed_pages, 1)
        self.assertTrue(result.warnings)

    def test_text_with_illustration_is_not_reprocessed_when_layer_is_sufficient(self):
        writer = PdfWriter()
        _scan_page(
            writer,
            header="This native paragraph provides enough searchable information to avoid OCR.",
            scale=0.2,
        )
        writer.write(self.pdf)
        with patch.object(pdf_ocr, "_recognize") as ocr:
            result = pdf_ocr.extract_pdf(self.pdf)
        ocr.assert_not_called()
        self.assertIn("native paragraph", result.text)
        self.assertEqual(result.pages[0].method, "text")

    def test_tesseract_uses_available_local_languages_and_binary_stdin(self):
        answers = [
            SimpleNamespace(returncode=0, stdout=b"Languages (2):\neng\nchi_sim\n"),
            SimpleNamespace(returncode=0, stdout="项目 SAMPLE".encode("utf-8")),
        ]
        with (
            patch.object(pdf_ocr.shutil, "which", return_value="mock/tesseract"),
            patch.object(pdf_ocr.subprocess, "run", side_effect=answers) as run,
        ):
            result = pdf_ocr._tesseract(b"png")
        self.assertIn("项目 SAMPLE", result)
        command = run.call_args.args[0]
        self.assertIn("stdin", command)
        self.assertIn("stdout", command)
        self.assertIn("chi_sim+eng", command)
        self.assertEqual(run.call_args.kwargs["input"], b"png")
        self.assertGreater(run.call_args.kwargs["timeout"], 0)

    def test_pre_ocr_cache_is_upgraded_even_with_unchanged_stamp(self):
        writer = PdfWriter()
        _scan_page(writer)
        writer.write(self.pdf)
        stat = self.pdf.stat()
        self.idx._load_index("")["files"][str(self.pdf)] = {
            "name": self.pdf.name,
            "chunks": [],
            "stamp": [stat.st_mtime_ns, stat.st_size, stat.st_ctime_ns],
        }
        with patch.object(pdf_ocr, "_recognize", return_value="updatedcontent"):
            hits = self.idx.retrieve("updatedcontent", self.folders)
        self.assertEqual(hits[0]["page"], 1)
        self.assertEqual(hits[0]["source"], "demo.pdf")

    def test_remove_while_ocr_is_running_does_not_block_or_reintroduce_data(self):
        self.idx.set_folders({"": self.folders})
        native = self.folder / "native.md"
        native.write_text("storedvalue", encoding="utf-8")
        self.assertTrue(self.idx.retrieve("storedvalue", self.folders))
        writer = PdfWriter()
        _scan_page(writer)
        writer.write(self.pdf)
        entered, release = threading.Event(), threading.Event()

        def slow_ocr(*args):
            entered.set()
            release.wait(6)
            return "discardvalue"

        with (
            patch.object(pdf_ocr, "_recognize", side_effect=slow_ocr),
            ThreadPoolExecutor(max_workers=3) as executor,
        ):
            job = executor.submit(self.idx.sync_folders, self.folders)
            try:
                self.assertTrue(entered.wait(3))
                cached = executor.submit(self.idx.retrieve, "storedvalue", self.folders, realtime=True)
                self.assertTrue(cached.result(timeout=1))
                self.idx.set_folders({})
                executor.submit(self.idx.remove_folder, self.folders[0]).result(timeout=1)
                self.assertEqual(self.idx.retrieve("storedvalue", self.folders, realtime=True), [])
            finally:
                release.set()
            self.assertTrue(job.result(timeout=3)["cancelled"])
        self.assertEqual(self.idx.retrieve("discardvalue", self.folders), [])
        text = self.idx._index_file("").read_text(encoding="utf-8")
        self.assertNotIn("storedvalue", text)
        self.assertNotIn("discardvalue", text)

    def test_realtime_first_use_queues_one_background_scan_and_checks_changed_files(self):
        writer = PdfWriter()
        _scan_page(writer)
        writer.write(self.pdf)
        native = self.root / "other.pdf"
        writer = PdfWriter()
        _text_page(writer, "independent")
        writer.write(native)
        entered, release = threading.Event(), threading.Event()

        def slow_ocr(*args):
            entered.set()
            release.wait(6)
            return "oldvalue"

        with (
            patch.object(pdf_ocr, "_recognize", side_effect=slow_ocr) as ocr,
            ThreadPoolExecutor(max_workers=2) as executor,
        ):
            self.idx.set_folders({"": self.folders})
            self.assertFalse(self.idx.is_syncing())
            self.assertFalse(self.idx._index_file("").exists())
            try:
                for _ in range(3):
                    job = executor.submit(self.idx.retrieve, "oldvalue", self.folders, realtime=True)
                    self.assertEqual(job.result(timeout=1), [])
                self.assertTrue(entered.wait(3))
                self.assertTrue(self.idx.is_syncing(""))
                self.assertFalse(self.idx.is_syncing("unrelated"))
                other = executor.submit(pdf_ocr.extract_pdf, native)
                self.assertEqual(other.result(timeout=1).text, "independent")
            finally:
                release.set()
                rag._BACKGROUND.submit(lambda: None).result(timeout=3)
            self.assertFalse(self.idx.is_syncing())
            self.assertEqual(ocr.call_count, 1)
            hits = self.idx.retrieve("oldvalue", self.folders, realtime=True)
            self.assertEqual(hits[0]["method"], "ocr")
            self.pdf.write_bytes(b"replaced file")
            self.assertFalse(self.idx.retrieve("oldvalue", self.folders, realtime=True))

    def test_refresh_during_search_does_not_lose_valid_hit(self):
        (self.folder / "notes.txt").write_text("validhit", encoding="utf-8")
        self.idx.sync_folders(self.folders)
        original = rag._SearchIndex.search

        def trigger_refresh(index, words, depth):
            self.idx.sync_folders(self.folders)
            return original(index, words, depth)

        with patch.object(rag._SearchIndex, "search", new=trigger_refresh):
            self.assertTrue(self.idx.retrieve("validhit", self.folders, realtime=True))

    def test_cold_query_can_use_disk_cache_before_new_ocr_and_cancel_for_manual_sync(self):
        (self.folder / "notes.txt").write_text("precached", encoding="utf-8")
        self.idx.sync_folders(self.folders)
        writer = PdfWriter()
        _scan_page(writer)
        writer.write(self.pdf)
        cold = rag.FolderIndexer()
        cold.set_folders({"": self.folders})
        entered, release = threading.Event(), threading.Event()

        def slow_ocr(*args):
            entered.set()
            release.wait(6)
            return "cancelledscan"

        with patch.object(pdf_ocr, "_recognize", side_effect=slow_ocr):
            try:
                hits = cold.retrieve("precached", self.folders, realtime=True)
                self.assertTrue(hits)
                self.assertTrue(entered.wait(3))
                cold.cancel_sync()
                self.assertFalse(cold.is_syncing())
            finally:
                release.set()
                rag._BACKGROUND.submit(lambda: None).result(timeout=3)
        self.assertNotIn("cancelledscan", cold._index_file("").read_text(encoding="utf-8"))
        with patch.object(pdf_ocr, "_recognize", return_value="manualscan"):
            self.assertEqual(cold.sync_folders(self.folders, force=True)["ocr_pages"], 1)
            self.assertTrue(cold.retrieve("manualscan", self.folders, realtime=True))

    def test_cold_query_rejects_previous_unauthorized_folders_and_modified_files(self):
        (self.folder / "old.txt").write_text("oldcontent", encoding="utf-8")
        allowed = self.root / "allowed"
        allowed.mkdir()
        changed = allowed / "changed.txt"
        changed.write_text("oldcontent", encoding="utf-8")
        (allowed / "ok.txt").write_text("newcontent", encoding="utf-8")
        self.idx.sync_folders([*self.folders, str(allowed)])
        changed.write_text("different", encoding="utf-8")
        cold = rag.FolderIndexer()
        cold.set_folders({"": [str(allowed)]})
        release = threading.Event()
        original = cold._scan

        def slow_scan(*args):
            release.wait(6)
            return original(*args)

        with patch.object(cold, "_scan", side_effect=slow_scan):
            try:
                self.assertTrue(cold.retrieve("newcontent", [str(allowed)], realtime=True))
                self.assertFalse(cold.retrieve("oldcontent", [str(allowed)], realtime=True))
            finally:
                release.set()
                rag._BACKGROUND.submit(lambda: None).result(timeout=3)

    def test_revoke_during_search_discards_completed_hits(self):
        (self.folder / "notes.txt").write_text("privatehit", encoding="utf-8")
        self.idx.set_folders({"": self.folders})
        self.idx.sync_folders(self.folders)
        original = rag._SearchIndex.search

        def revoke(index, words, depth):
            self.idx.set_folders({})
            return original(index, words, depth)

        with patch.object(rag._SearchIndex, "search", new=revoke):
            self.assertEqual(self.idx.retrieve("privatehit", self.folders, realtime=True), [])
