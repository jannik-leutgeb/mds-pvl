"""Splits Markdown into chunks by heading, with GitHub anchors for linking."""

import re
from dataclasses import dataclass, field

HEADING = re.compile(r"^(#{1,6})\s+(.*?)\s*#*\s*$")
FENCE = re.compile(r"^\s*(```|~~~)")
IMAGE_LINE = re.compile(r"^\s*!\[[^\]]*\]\([^)]*\)\s*$")
SESSION = re.compile(r"^(\d{4})-([A-Za-z]{3})-(\d{2})\b")
MONTHS = {m: i for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1)}

MAX_CHARS = 1800
MIN_CHARS = 80


@dataclass
class Section:
    path: list[str]
    anchor: str
    lines: list[str] = field(default_factory=list)


@dataclass
class Chunk:
    text: str          # what gets embedded and shown to the LLM
    section: str       # heading path, for display
    anchor: str
    session_date: str | None


def plain_heading(text: str) -> str:
    text = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", text)  # links -> link text
    return text.replace("**", "").replace("`", "").strip()


def github_slug(text: str, seen: dict[str, int]) -> str:
    """Same anchors as GitHub, including the -1, -2 suffixes for duplicates."""
    slug = re.sub(r"[^\w\- ]", "", plain_heading(text).lower()).replace(" ", "-")
    count = seen.get(slug, 0)
    seen[slug] = count + 1
    return slug if count == 0 else f"{slug}-{count}"


def session_date(path: list[str]) -> str | None:
    for heading in path:
        match = SESSION.match(heading)
        if match and match.group(2).lower() in MONTHS:
            year, month, day = match.group(1), MONTHS[match.group(2).lower()], match.group(3)
            return f"{year}-{month:02d}-{day}"
    return None


def parse_sections(markdown: str) -> tuple[str | None, list[Section]]:
    title = None
    seen: dict[str, int] = {}
    stack: list[tuple[int, str]] = []
    sections = [Section(path=[], anchor="")]
    in_fence = False
    for line in markdown.splitlines():
        if FENCE.match(line):
            in_fence = not in_fence
        match = None if in_fence else HEADING.match(line)
        if not match:
            sections[-1].lines.append(line)
            continue
        level, text = len(match.group(1)), match.group(2)
        anchor = github_slug(text, seen)
        if level == 1 and title is None:
            title = plain_heading(text)
            sections.append(Section(path=[], anchor=anchor))
            continue
        while stack and stack[-1][0] >= level:
            stack.pop()
        stack.append((level, plain_heading(text)))
        sections.append(Section(path=[h for _, h in stack], anchor=anchor))
    return title, sections


def split_body(body: str) -> list[str]:
    """Splits long sections at paragraph breaks into pieces of at most MAX_CHARS."""
    if len(body) <= MAX_CHARS:
        return [body]
    pieces, current = [], ""
    for paragraph in re.split(r"\n\s*\n", body):
        while len(paragraph) > MAX_CHARS:  # one huge paragraph, cut at line breaks
            cut = paragraph.rfind("\n", 0, MAX_CHARS)
            cut = cut if cut > 0 else MAX_CHARS
            pieces.append(paragraph[:cut].strip())
            paragraph = paragraph[cut:]
        if current and len(current) + len(paragraph) + 2 > MAX_CHARS:
            pieces.append(current.strip())
            current = ""
        current += paragraph + "\n\n"
    if current.strip():
        pieces.append(current.strip())
    return [p for p in pieces if p]


def chunk_markdown(markdown: str, doc_title: str) -> tuple[str, list[Chunk]]:
    title, sections = parse_sections(markdown)
    doc_title = title or doc_title
    chunks = []
    for section in sections:
        lines = [l for l in section.lines if not IMAGE_LINE.match(l)]
        body = re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()
        if len(body) < MIN_CHARS:
            continue
        heading_path = " > ".join(section.path) or doc_title
        for piece in split_body(body):
            chunks.append(Chunk(
                text=f"{doc_title} > {heading_path}\n\n{piece}",
                section=heading_path,
                anchor=section.anchor,
                session_date=session_date(section.path),
            ))
    return doc_title, chunks
