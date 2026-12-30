"""Shared import dialog for the Qt and WebKit panels. Only the file picker supplies paths."""

from __future__ import annotations

import threading
from dataclasses import dataclass, field
from pathlib import Path

from PySide6.QtCore import QThread, Qt, Signal
from PySide6.QtWidgets import (
    QDialog,
    QFileDialog,
    QLabel,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QVBoxLayout,
)

from .pdf_ocr import extract_pdf
from .rag import _extract_docx


@dataclass
class ImportResult:
    text: str = ""
    message: str = ""
    warnings: list[str] = field(default_factory=list)
    cancelled: bool = False


def read_documents(paths, progress=lambda *_: None, cancelled=lambda: False):
    docs = []
    warnings = []
    total = ocr = failed = skipped = size = 0
    for index, value in enumerate(paths, 1):
        if cancelled():
            return ImportResult(cancelled=True)
        path = Path(value)
        prefix = f"{index}/{len(paths)}  {path.name}"
        progress(prefix, 0, 0)
        suffix = path.suffix.lower()
        try:
            if suffix == ".pdf":
                result = extract_pdf(
                    path,
                    progress=lambda done, count, label=prefix: progress(label, done, count),
                    cancelled=cancelled,
                )
                if result.cancelled or cancelled():
                    return ImportResult(cancelled=True)
                total += result.total_pages
                ocr += result.ocr_pages
                failed += result.failed_pages
                skipped += result.skipped_pages
                warnings.extend(f"{path.name} · {reason}" for reason in result.warnings)
                text = result.text
            elif suffix == ".docx":
                text = _extract_docx(path)
            elif suffix in {".txt", ".md", ".markdown"}:
                if path.stat().st_size > 4_000_000:
                    warnings.append(f"{path.name} 过大，建议挂载资料文件夹。")
                    continue
                raw = path.read_bytes()
                text = raw.decode("utf-16" if raw.startswith((b"\xff\xfe", b"\xfe\xff")) else "utf-8-sig")
            else:
                warnings.append(f"{path.name} 的格式不受支持。")
                continue
        except (OSError, ValueError, RuntimeError):
            warnings.append(f"{path.name} 无法读取，请检查文件与文本编码。")
            continue
        text = text.strip()
        if not text:
            warnings.append(f"{path.name} 没有可导入的文字。")
        elif size + len(text.encode("utf-8")) > 4_000_000:
            warnings.append(f"{path.name} 超出单次草稿导入容量，建议挂载资料文件夹。")
        else:
            docs.append(text)
            size += len(text.encode("utf-8"))
    if cancelled():
        return ImportResult(cancelled=True)
    msg = f"已追加 {len(docs)} 份资料到简历草稿，请保存生效" if docs else "没有追加资料"
    if total:
        msg += f"。PDF 共 {total} 页，OCR {ocr} 页"
        if failed:
            msg += f"，空白或未识别 {failed} 页"
        if skipped:
            msg += f"，跳过 {skipped} 页"
    return ImportResult("\n\n".join(docs), msg, warnings)


class _Reader(QThread):
    progress = Signal(str, int, int)

    def __init__(self, paths, parent):
        super().__init__(parent)
        self.paths = paths
        self.abort = threading.Event()
        self.result = ImportResult(cancelled=True)

    def run(self):
        try:
            self.result = read_documents(self.paths, self.progress.emit, self.abort.is_set)
        except Exception:
            self.result = ImportResult(message="导入失败", warnings=["读取文件时发生异常，已保留原草稿。"])


class _Progress(QDialog):
    def __init__(self, parent, paths):
        super().__init__(parent)
        self.setWindowTitle("本地资料识别")
        self.setMinimumWidth(385)
        self.setWindowModality(Qt.WindowModality.ApplicationModal)
        layout = QVBoxLayout(self)
        self.label = QLabel("正在读取资料…")
        self.label.setTextFormat(Qt.TextFormat.PlainText)
        self.label.setWordWrap(True)
        self.bar = QProgressBar()
        self.bar.setRange(0, 0)
        self.cancel = QPushButton("取消导入")
        self.cancel.clicked.connect(self.reject)
        for widget in (self.label, self.bar, self.cancel):
            layout.addWidget(widget)
        self.reader = _Reader(paths, self)
        self.reader.progress.connect(self._report)
        self.reader.finished.connect(self.accept)

    def reject(self):
        # Keep ownership of the thread until the current page has finished.
        self.reader.abort.set()
        self.label.setText("正在取消，已识别的文字不会追加…")
        self.cancel.setEnabled(False)

    def _report(self, label, done, total):
        if not self.reader.abort.is_set():
            self.label.setText(label + (f"\n正在提取文字或识别扫描页  {done}/{total}" if total else ""))
            self.bar.setRange(0, total)
            self.bar.setValue(done)


def cancel_imports(parent):
    for dialog in parent.findChildren(_Progress):
        if dialog.reader.isRunning():
            dialog.reject()


def import_documents(parent):
    paths, _ = QFileDialog.getOpenFileNames(
        parent,
        "导入资料",
        "",
        "文档 (*.pdf *.docx *.txt *.md *.markdown);;PDF (*.pdf);;Word (*.docx);;文本 (*.txt *.md *.markdown)",
    )
    if not paths:
        return ImportResult(cancelled=True)
    dialog = _Progress(parent, paths)
    dialog.reader.start()
    dialog.exec()
    if dialog.reader.isRunning() and dialog.result() != QDialog.DialogCode.Accepted:
        dialog.reader.abort.set()
    dialog.reader.wait()
    result = ImportResult(cancelled=True) if dialog.reader.abort.is_set() else dialog.reader.result
    dialog.deleteLater()
    if result.warnings:
        details = "\n".join(result.warnings[:6])
        if len(result.warnings) > 6:
            details += f"\n另有 {len(result.warnings) - 6} 条提示。"
        QMessageBox.warning(parent, "资料导入提示", result.message + "\n" + details)
    return result
