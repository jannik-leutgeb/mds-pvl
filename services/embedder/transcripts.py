"""Splits a transcript into overlapping time windows, so answers can link a second."""

from dataclasses import dataclass

WINDOW = 60    # seconds per chunk
OVERLAP = 15   # so a thought cut at a window edge is still whole in one chunk
MIN_CHARS = 80


@dataclass
class Clip:
    text: str      # embedded and shown to the LLM
    section: str   # "12:34–13:34"
    start: float
    end: float


def timestamp(seconds: float) -> str:
    s = int(seconds)
    return f"{s // 3600}:{s // 60 % 60:02d}:{s % 60:02d}" if s >= 3600 else f"{s // 60}:{s % 60:02d}"


def chunk_transcript(segments: list[dict], doc_title: str) -> list[Clip]:
    clips, i = [], 0
    while i < len(segments):
        start = segments[i]["start"]
        j = i
        while j < len(segments) and segments[j]["start"] < start + WINDOW:
            j += 1
        window = segments[i:j]
        text = " ".join(s["text"].strip() for s in window).strip()
        end = window[-1]["end"]
        if len(text) >= MIN_CHARS:
            section = f"{timestamp(start)}–{timestamp(end)}"
            clips.append(Clip(f"{doc_title} (recording, {section})\n\n{text}", section, start, end))
        if j >= len(segments):
            break
        # the next window starts OVERLAP seconds before this one ends
        i = next((k for k in range(i + 1, j) if segments[k]["start"] >= start + WINDOW - OVERLAP), j)
    return clips
