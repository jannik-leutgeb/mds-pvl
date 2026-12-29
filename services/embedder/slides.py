"""Splits a slide deck into one chunk per slide, so answers can link the page.

Slides with too little text go through OCR, since many are only images. If that
doesn't find enough either, they are skipped. Repeated slides like the agenda
are indexed once.
"""

import io
import logging
import re
from dataclasses import dataclass

from pypdf import PdfReader
from pypdfium2 import PdfDocument

from chunking import MIN_CHARS, split_body
from ocr import read_page

logging.getLogger("pypdf").setLevel(logging.ERROR)  # malformed but readable PDFs are common

# Raise this when the text extraction changes: all decks are then indexed again
SLIDES_VERSION = 2


@dataclass
class Slide:
    text: str      # embedded and shown to the LLM
    section: str   # "Slide 12: CAP Theorem"
    page: int      # 1-based


def _clean(text: str) -> str:
    lines = [re.sub(r"[ \t]+", " ", line).strip() for line in text.splitlines()]
    # slide numbers end up anywhere in the text
    return "\n".join(line for line in lines if line and not re.fullmatch(r"\d{1,3}", line))


def _fingerprint(text: str) -> str:
    # letters only, so the agenda slides all look the same
    return re.sub(r"[^a-z]+", "", text.lower())


BULLET = re.compile(r"^(?:[▪•➢◦●○■□►–\-*>·]+|\d{1,2}[.)])\s*")


def _heading(text: str) -> str:
    """First line that looks like a title (no bullet, number, URL or copyright footer)."""
    for line in text.splitlines():
        line = BULLET.sub("", line).strip()
        is_link = re.match(r"(https?://|www\.)|[\w.-]+\.[a-z]{2,}(/\S*)?$", line)
        if is_link or line.startswith("©") or len(re.findall(r"[A-Za-z]", line)) < 3:
            continue
        return line if len(line) <= 80 else line[:77] + "…"
    return ""


def chunk_pdf(data: bytes, doc_title: str) -> list[Slide]:
    reader = PdfReader(io.BytesIO(data))
    scans = PdfDocument(data)
    slides, seen = [], set()
    for page_number, page in enumerate(reader.pages, 1):
        text = _clean(page.extract_text() or "")
        heading = _heading(text)  # not from OCR, too unreliable for a citation
        if len(text) < MIN_CHARS:
            text = _clean(read_page(scans[page_number - 1]))
        if len(text) < MIN_CHARS:
            continue
        fingerprint = _fingerprint(text)
        if fingerprint in seen:
            continue
        seen.add(fingerprint)
        section = f"Slide {page_number}: {heading}" if heading else f"Slide {page_number}"
        for piece in split_body(text):
            slides.append(Slide(text=f"{doc_title} > {section}\n\n{piece}",
                                section=section, page=page_number))
    return slides
