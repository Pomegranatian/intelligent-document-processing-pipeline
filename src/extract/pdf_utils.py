"""Small PDF helpers: is the page born-digital or a scan, and render it to an image."""
from __future__ import annotations

import io
import threading
from pathlib import Path

import pypdfium2 as pdfium

# pdfium is not thread-safe: concurrent use crashes the process (SIGBUS), so serialize access.
_PDFIUM_LOCK = threading.Lock()


def has_text_layer(pdf_path: Path, min_chars: int = 20) -> bool:
    """True if the first page carries real text (born-digital PDF). Scanned PDFs are only an image.

    This is how production document pipelines usually tell scans apart: it is free and does not
    depend on how tilted or noisy the scan is.
    """
    with _PDFIUM_LOCK:
        pdf = pdfium.PdfDocument(str(pdf_path))
        try:
            text = pdf[0].get_textpage().get_text_range()
        finally:
            pdf.close()
    return len(text.strip()) >= min_chars


def render_png(pdf_path: Path, dpi: int = 150) -> bytes:
    with _PDFIUM_LOCK:
        pdf = pdfium.PdfDocument(str(pdf_path))
        try:
            img = pdf[0].render(scale=dpi / 72).to_pil().convert("RGB")
        finally:
            pdf.close()
    buf = io.BytesIO()
    # No optimize=True: it changes only the compression (decoded pixels are identical, checked on all 20
    # dev scans; file about 4% larger) and is the suspected cause of 3-8 s untimed per scan in Lambda (2026-12-10).
    img.save(buf, "PNG")
    return buf.getvalue()
