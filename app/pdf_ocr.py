"""按页提取 PDF。扫描图像只在内存和本机识别进程间传递。"""

from __future__ import annotations

import io
import math
import os
import re
import shutil
import subprocess
import sys
import threading
from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional

from PIL import Image

# PDFium 不允许并发调用。识别与 PNG 编码均在锁外执行。
_PDFIUM_LOCK = threading.Lock()
_MAX_EDGE = 3600
_MAX_PIXELS = 8_000_000
MAX_PAGES = 1000
_SPARSE_CHARS = 56


@dataclass(frozen=True)
class PDFPage:
    number: int
    text: str
    method: str  # text / ocr / empty / error


@dataclass
class PDFResult:
    pages: list[PDFPage] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    total_pages: int = 0
    cancelled: bool = False
    ocr_unavailable: bool = False

    @property
    def text(self) -> str:
        return "\n\n".join(page.text for page in self.pages if page.text)

    @property
    def ocr_pages(self) -> int:
        return sum(page.method == "ocr" for page in self.pages)

    @property
    def failed_pages(self) -> int:
        return sum(page.method in ("empty", "error") for page in self.pages)

    @property
    def skipped_pages(self) -> int:
        return max(0, self.total_pages - len(self.pages))


class _Unavailable(RuntimeError):
    """可安全直接展示的本地引擎安装或语言包提示。"""


def _vision(png: bytes) -> str:
    try:
        import objc
        import Vision
        from Foundation import NSData, NSDictionary
    except ImportError:
        raise _Unavailable("本机缺少 Apple Vision 组件，扫描页无法识别。") from None

    with objc.autorelease_pool():
        request = Vision.VNRecognizeTextRequest.alloc().init()
        request.setRecognitionLevel_(Vision.VNRequestTextRecognitionLevelAccurate)
        request.setRecognitionLanguages_(["zh-Hans", "en-US"])
        request.setUsesLanguageCorrection_(True)
        data = NSData.dataWithBytes_length_(png, len(png))
        # Vision 查询可选参数时需要 NSDictionary 的 nil 语义，普通 Python dict 会抛 KeyError。
        handler = Vision.VNImageRequestHandler.alloc().initWithData_options_(
            data, NSDictionary.dictionary()
        )
        ok, _ = handler.performRequests_error_([request], None)
        if not ok:
            raise RuntimeError("Vision 未能完成识别")
        lines = []
        for observation in request.results() or ():
            candidates = observation.topCandidates_(1)
            if candidates:
                lines.append(str(candidates[0].string()))
        return "\n".join(lines)


def _tesseract_executable() -> Optional[str]:
    executable = shutil.which("tesseract")
    if executable or sys.platform != "win32":
        return executable
    for var in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA"):
        root = os.environ.get(var)
        if root:
            candidate = Path(root) / "Tesseract-OCR" / "tesseract.exe"
            if candidate.is_file():
                return str(candidate)
    return None


def _tesseract(png: bytes, warnings: Optional[list[str]] = None) -> str:
    executable = _tesseract_executable()
    if not executable:
        raise _Unavailable("未找到本机 Tesseract，请安装 Tesseract 和 chi_sim、eng 语言包后重试。")
    options = {
        "stdout": subprocess.PIPE,
        "stderr": subprocess.DEVNULL,
        "creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0),
    }
    listing = subprocess.run([executable, "--list-langs"], timeout=8, **options)
    languages = set(listing.stdout.decode("utf-8", "replace").splitlines())
    chosen = [lang for lang in ("chi_sim", "eng") if lang in languages]
    if listing.returncode or not chosen:
        raise _Unavailable("Tesseract 无可用的中英文语言包，请安装 chi_sim 和 eng。")
    if len(chosen) == 1 and warnings is not None:
        notice = f"Tesseract 仅可使用 {chosen[0]}，请补齐 chi_sim 和 eng 语言包。"
        if notice not in warnings:
            warnings.append(notice)
    output = subprocess.run(
        [executable, "stdin", "stdout", "-l", "+".join(chosen), "--dpi", "216"],
        input=png,
        timeout=45,
        **options,
    )
    if output.returncode:
        raise RuntimeError("Tesseract 未能完成识别")
    return output.stdout.decode("utf-8", "replace")


def _recognize(image: Image.Image, warnings: list[str]) -> str:
    with io.BytesIO() as buf:
        image.save(buf, format="PNG", compress_level=1)
        png = buf.getvalue()
    return _vision(png) if sys.platform == "darwin" else _tesseract(png, warnings)


def _clean(text: str) -> str:
    lines = (line.strip() for line in text.replace("\x00", "").splitlines())
    return "\n".join(line for line in lines if line)


def _merge(native: str, recognized: str) -> str:
    """保留稀疏文字层的精确内容，不重复添加识别出的同一页眉。"""
    if not native:
        return recognized

    def normalize(s: str) -> str:
        return re.sub(r"\W+", "", s.casefold())

    existing = {normalize(line) for line in native.splitlines()}
    lines = [line for line in recognized.splitlines() if normalize(line) not in existing]
    return "\n".join([native, *lines])


def _large_scan_image(page, pdfium) -> bool:
    """有较长页眉或图注的扫描件仍可能把正文保存在大图内。"""
    try:
        width, height = page.get_size()
        for obj in page.get_objects(filter=[pdfium.raw.FPDF_PAGEOBJ_IMAGE]):
            bounds = getattr(obj, "get_bounds", None) or obj.get_pos
            left, bottom, right, top = bounds()
            if abs((right - left) * (top - bottom)) >= width * height * 0.4:
                return True
    except Exception:
        # 无法判断图片范围时保留现有文字层。
        return False
    return False


def _read_page(document, index: int, pdfium, can_render: bool):
    """由调用者串行管理文档的创建、读取和释放。仅返回脱离 PDFium 的像素副本。"""
    with _PDFIUM_LOCK, closing(document[index]) as page:
        try:
            with closing(page.get_textpage()) as layer:
                text = _clean(layer.get_text_bounded())
        except Exception:
            text = ""
        # 字体缺少 Unicode 映射时，私用区字符或替换符不能作为可检索正文。
        broken = sum(c == "\ufffd" or "\ue000" <= c <= "\uf8ff" for c in text)
        if broken and broken * 3 >= len(text):
            text = ""
        native_chars = sum(c.isalnum() for c in text)
        if native_chars >= 400 or (native_chars >= _SPARSE_CHARS and not _large_scan_image(page, pdfium)):
            return text, None, False
        objects = [pdfium.raw.FPDF_PAGEOBJ_IMAGE]
        if not text:
            objects.extend((pdfium.raw.FPDF_PAGEOBJ_PATH, pdfium.raw.FPDF_PAGEOBJ_TEXT))
        needs_ocr = any(True for _ in page.get_objects(filter=objects))
        if not needs_ocr or not can_render:
            return text, None, needs_ocr
        try:
            width, height = page.get_size()
            if not (width > 0 and height > 0 and math.isfinite(width * height)):
                return text, None, True
            scale = min(3.0, _MAX_EDGE / max(width, height), math.sqrt(_MAX_PIXELS / (width * height)))
            with closing(page.render(scale=scale, rev_byteorder=True)) as bitmap:
                return text, bitmap.to_pil().copy(), True
        except Exception:
            # 渲染失败时仍保留已读取的标题、页码等文字，标注此页识别不完整。
            return text, None, True


def extract_pdf(
    path: Path | str,
    *,
    progress: Optional[Callable[[int, int], None]] = None,
    cancelled: Optional[Callable[[], bool]] = None,
    max_pages: Optional[int] = MAX_PAGES,
) -> PDFResult:
    """逐页读取，短文字层且带图的页面也识别。回调在调用线程中执行。"""
    result = PDFResult()
    if cancelled and cancelled():
        result.cancelled = True
        return result
    try:
        import pypdfium2 as pdfium
    except (ImportError, OSError):
        pdfium = None
        result.warnings.append("缺少 PDFium 组件，仅提取已有文字。请安装 pypdfium2 后重试。")
        result.ocr_unavailable = True

    document = None
    fallback_stream = None
    fallback_reader = None
    try:
        try:
            if pdfium is None:
                from pypdf import PdfReader

                fallback_stream = Path(path).open("rb")
                fallback_reader = PdfReader(fallback_stream)
                result.total_pages = len(fallback_reader.pages)
            else:
                with _PDFIUM_LOCK:
                    document = pdfium.PdfDocument(Path(path))
                    result.total_pages = len(document)
        except Exception:
            result.warnings.append("无法打开 PDF，请检查文件、访问权限或加密状态。")
            return result
        if not result.total_pages:
            result.warnings.append("PDF 中没有可读取的页面。")
        count = result.total_pages if max_pages is None else min(result.total_pages, max(0, max_pages))
        if count < result.total_pages:
            result.warnings.append(f"本次只读取前 {count} 页，另有 {result.total_pages - count} 页未处理。")
        for index in range(count):
            if cancelled and cancelled():
                result.cancelled = True
                break
            native = ""
            needs_ocr = False
            number = index + 1
            image = None
            try:
                if document is not None:
                    native, image, needs_ocr = _read_page(
                        document, index, pdfium, not result.ocr_unavailable
                    )
                # 少数生成器会内联内容流，PDFium 可能将该页误判为空白。
                if not native and not needs_ocr:
                    if fallback_stream is None:
                        from pypdf import PdfReader

                        fallback_stream = Path(path).open("rb")
                        fallback_reader = PdfReader(fallback_stream)
                    if fallback_reader is not None:
                        native = _clean(fallback_reader.pages[index].extract_text() or "")
                if needs_ocr and image is None:
                    page = PDFPage(number, native, "error")
                elif image is not None:
                    if cancelled and cancelled():
                        result.cancelled = True
                        break
                    recognized = _clean(_recognize(image, result.warnings))
                    if recognized:
                        page = PDFPage(number, _merge(native, recognized), "ocr")
                    else:
                        page = PDFPage(number, native, "empty")
                else:
                    page = PDFPage(number, native, "text" if native else "empty")
            except _Unavailable as exc:
                result.ocr_unavailable = True
                result.warnings.append(str(exc))
                page = PDFPage(number, native, "error")
            except Exception:
                page = PDFPage(number, native, "error")
            finally:
                if image is not None:
                    image.close()
            result.pages.append(page)
            if progress:
                progress(number, result.total_pages)
    finally:
        if document is not None:
            with _PDFIUM_LOCK:
                document.close()
        if fallback_stream is not None:
            fallback_stream.close()
    errors = [str(p.number) for p in result.pages if p.method in ("empty", "error")]
    if errors:
        numbers = "、".join(errors[:8]) + (" 等" if len(errors) > 8 else "")
        result.warnings.append(f"第 {numbers} 页为空白或识别失败，共 {len(errors)} 页。已保留可读文字。")
    if result.cancelled:
        result.warnings.append(f"已取消，还有 {result.skipped_pages} 页未处理。")
    return result
