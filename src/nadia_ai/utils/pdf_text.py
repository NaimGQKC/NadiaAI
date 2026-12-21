"""PDF text extraction with an OCR fallback for scanned documents.

Zaragoza's Tablón de edictos publishes the edict as a scanned PDF with no text layer,
so pdfplumber returns nothing and the lead stays name-only. Those scans contain the
very facts the client needs (deceased's last street address, heirs, date of death),
so when a PDF has no text we OCR it.

OCR is optional (`pip install -e ".[ocr]"` = rapidocr-onnxruntime + pypdfium2, both
pure-pip wheels). If the libraries are missing the functions degrade to "" and log one
warning — the pipeline never fails because OCR is unavailable.
"""

from __future__ import annotations

import logging
from io import BytesIO

import requests

logger = logging.getLogger(__name__)

# Some Spanish municipal hosts answer 400 to the default python-requests UA.
BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)
_MIN_TEXT_CHARS = 80  # fewer than this across the whole PDF ⇒ treat as scanned
_MAX_OCR_PAGES = 6
_ocr_engine = None
_ocr_unavailable = False


def _get_ocr():
    global _ocr_engine, _ocr_unavailable
    if _ocr_engine is not None or _ocr_unavailable:
        return _ocr_engine
    try:
        from rapidocr_onnxruntime import RapidOCR

        _ocr_engine = RapidOCR()
    except Exception as e:  # ImportError or onnx runtime failure
        _ocr_unavailable = True
        logger.warning("OCR unavailable (%s); scanned PDFs will stay unread. "
                       'Install with: pip install -e ".[ocr]"', e)
    return _ocr_engine


def ocr_available() -> bool:
    """True when scanned PDFs can actually be read (rapidocr + onnxruntime + pypdfium2 +
    numpy all importable). Callers that would otherwise mark a document "scanned, nothing
    found" use this to skip it instead, so it is read once OCR is installed."""
    if _get_ocr() is None:
        return False
    try:
        import numpy  # noqa: F401
        import pypdfium2  # noqa: F401
    except Exception as e:
        logger.warning("OCR unavailable (%s); scanned PDFs will stay unread.", e)
        return False
    return True


def ocr_pdf_bytes(data: bytes, max_pages: int = _MAX_OCR_PAGES) -> str:
    """OCR a PDF (first `max_pages` pages) → text, lines in reading order. '' on failure."""
    engine = _get_ocr()
    if engine is None:
        return ""
    try:
        import numpy as np
        import pypdfium2 as pdfium

        pdf = pdfium.PdfDocument(data)
        out: list[str] = []
        for i in range(min(len(pdf), max_pages)):
            img = pdf[i].render(scale=2.5).to_pil().convert("RGB")
            result, _ = engine(np.array(img))
            if not result:
                continue
            # result rows: [box, text, score]; sort top→bottom then left→right
            rows = sorted(result, key=lambda r: (round(r[0][0][1] / 12), r[0][0][0]))
            out.append(" ".join(r[1] for r in rows))
        return "\n".join(out)
    except Exception as e:
        logger.warning("OCR failed: %s", e)
        return ""


def pdf_bytes_to_text(data: bytes) -> str:
    """Text layer via pdfplumber; OCR fallback when the PDF is a scan."""
    text = ""
    try:
        import pdfplumber

        with pdfplumber.open(BytesIO(data)) as pdf:
            text = "\n".join(filter(None, (p.extract_text() for p in pdf.pages)))
    except Exception as e:
        logger.debug("pdfplumber failed: %s", e)
    if len(text.strip()) >= _MIN_TEXT_CHARS:
        return text
    ocr = ocr_pdf_bytes(data)
    return ocr or text


def fetch_document_text(url: str, timeout: int = 30) -> str:
    """Fetch a URL; PDFs go through pdf_bytes_to_text, HTML is returned as plain text."""
    try:
        r = requests.get(url, headers={"User-Agent": BROWSER_UA}, timeout=timeout)
        if r.status_code != 200:
            return ""
        ctype = r.headers.get("Content-Type", "").lower()
        if "pdf" in ctype or r.content[:5] == b"%PDF-":
            return pdf_bytes_to_text(r.content)
        from bs4 import BeautifulSoup

        return BeautifulSoup(r.text, "html.parser").get_text(" ", strip=True)
    except Exception as e:
        logger.warning("fetch_document_text failed for %s: %s", url, e)
        return ""
