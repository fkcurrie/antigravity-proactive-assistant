"""PDF text extraction with automatic scanned-PDF OCR fallback (pdftotext / pypdf + tesseract)."""

from __future__ import annotations

import io
import logging
import shutil
import subprocess
import tempfile
from pathlib import Path

log = logging.getLogger("proactive_assistant.pdf_extract")

MIN_CHARS_PER_PAGE_FOR_TEXT = 50


def _extract_with_pdftotext(pdf_path: Path, max_pages: int) -> str | None:
    bin_path = shutil.which("pdftotext")
    if not bin_path:
        return None
    try:
        proc = subprocess.run(
            [bin_path, "-f", "1", "-l", str(max_pages), "-layout", str(pdf_path), "-"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
        if proc.returncode == 0:
            return proc.stdout
    except (OSError, subprocess.TimeoutExpired) as exc:
        log.debug("pdftotext failed on %s: %s", pdf_path.name, exc)
    return None


def _extract_with_pypdf(pdf_bytes: bytes, max_pages: int) -> tuple[str, int]:
    try:
        from pypdf import PdfReader
    except ImportError:
        return "", 0
    try:
        reader = PdfReader(io.BytesIO(pdf_bytes))
        total_pages = len(reader.pages)
        chunks: list[str] = []
        for page in reader.pages[:max_pages]:
            txt = page.extract_text() or ""
            if txt.strip():
                chunks.append(txt.strip())
        return "\n\n".join(chunks), max(1, min(total_pages, max_pages))
    except Exception as exc:
        log.debug("pypdf extraction failed: %s", exc)
        return "", 0


def _extract_with_ocr(pdf_path: Path, max_pages: int) -> str:
    pdftoppm = shutil.which("pdftoppm")
    tesseract = shutil.which("tesseract")
    if not (pdftoppm and tesseract):
        return ""

    with tempfile.TemporaryDirectory(prefix="proactive_ocr_") as tmp:
        tmp_dir = Path(tmp)
        prefix = tmp_dir / "page"
        try:
            proc = subprocess.run(
                [pdftoppm, "-png", "-r", "150", "-f", "1", "-l", str(max_pages), str(pdf_path), str(prefix)],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=30,
                check=False,
            )
            if proc.returncode != 0:
                return ""
        except (OSError, subprocess.TimeoutExpired):
            return ""

        ocr_chunks: list[str] = []
        for png in sorted(tmp_dir.glob("page-*.png"))[:max_pages]:
            try:
                t_proc = subprocess.run(
                    [tesseract, str(png), "stdout", "--psm", "6"],
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    timeout=20,
                    check=False,
                )
                if t_proc.returncode == 0 and t_proc.stdout.strip():
                    ocr_chunks.append(t_proc.stdout.strip())
            except (OSError, subprocess.TimeoutExpired):
                continue
        return "\n\n".join(ocr_chunks)


def extract_pdf_text_from_bytes(
    pdf_bytes: bytes,
    *,
    filename: str = "document.pdf",
    max_pages: int = 8,
    max_chars: int = 16000,
    enable_ocr: bool = True,
) -> tuple[str, bool]:
    """Extract text from PDF bytes, falling back to tesseract OCR for scanned documents.

    Returns `(extracted_text, used_ocr)`.
    """
    if not pdf_bytes:
        return "", False

    pypdf_text, page_count = _extract_with_pypdf(pdf_bytes, max_pages=max_pages)
    pages_checked = max(1, page_count)

    with tempfile.TemporaryDirectory(prefix="proactive_pdf_") as tmp:
        pdf_path = Path(tmp) / Path(filename).name
        pdf_path.write_bytes(pdf_bytes)

        text = _extract_with_pdftotext(pdf_path, max_pages=max_pages)
        if text is None or len("".join(text.split())) < len("".join(pypdf_text.split())):
            text = pypdf_text

        non_ws = len("".join((text or "").split()))
        if enable_ocr and non_ws < MIN_CHARS_PER_PAGE_FOR_TEXT * pages_checked:
            ocr_text = _extract_with_ocr(pdf_path, max_pages=min(max_pages, 6))
            if len("".join(ocr_text.split())) > non_ws:
                return ocr_text.strip()[:max_chars], True

        return (text or "").strip()[:max_chars], False


def extract_pdf_text_from_path(
    pdf_path: Path,
    *,
    max_pages: int = 8,
    max_chars: int = 16000,
    enable_ocr: bool = True,
) -> tuple[str, bool]:
    """Extract text (with optional scanned-PDF OCR fallback) from a local PDF path."""
    return extract_pdf_text_from_bytes(
        pdf_path.read_bytes(),
        filename=pdf_path.name,
        max_pages=max_pages,
        max_chars=max_chars,
        enable_ocr=enable_ocr,
    )
