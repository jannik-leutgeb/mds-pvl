"""Reads the text of slides that are only images, with Tesseract."""

import logging
import re

import pytesseract
from pypdfium2 import PdfPage

log = logging.getLogger("ocr")

WIDTH = 2880          # pixels; small print in screenshots needs it
MIN_CONFIDENCE = 70   # 0-100 per word; drawings read as letters score lower
WORD = re.compile(r"[A-Za-z]{3}")


def read_page(page: PdfPage) -> str:
    try:
        image = page.render(scale=WIDTH / page.get_width()).to_pil().convert("L")
        words = pytesseract.image_to_data(image, lang="eng", timeout=60,
                                          output_type=pytesseract.Output.DICT)
    except RuntimeError as exc:  # one broken page shouldn't cost the whole deck
        log.warning("OCR failed, page skipped: %s", exc)
        return ""
    lines: dict[tuple, list[str]] = {}
    for text, confidence, *position in zip(words["text"], words["conf"], words["block_num"],
                                           words["par_num"], words["line_num"]):
        if text.strip() and float(confidence) >= MIN_CONFIDENCE:
            lines.setdefault(tuple(position), []).append(text)
    return "\n".join(line for line in map(" ".join, lines.values()) if WORD.search(line))
