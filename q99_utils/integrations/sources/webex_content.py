"""Content limits and supported formats for Webex indexing."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import PurePath


MAX_ATTACHMENT_BYTES = 25 * 1024 * 1024
MAX_TRANSCRIPT_BYTES = 5 * 1024 * 1024
MIN_TRANSCRIPT_CHARACTERS = 40

SUPPORTED_SUFFIXES = frozenset({
    ".pdf", ".doc", ".docx", ".ppt", ".pptx", ".xls", ".xlsx",
    ".csv", ".txt", ".md", ".html", ".htm",
})


@dataclass(frozen=True)
class ContentDecision:
    accepted: bool
    reason: str


def attachment_decision(name: str, size: int | None, content_type: str | None) -> ContentDecision:
    filename = PurePath(name.replace("\\", "/")).name.lower().strip()
    if not filename or filename.startswith("~$"):
        return ContentDecision(False, "temporary_or_system_file")
    if PurePath(filename).suffix not in SUPPORTED_SUFFIXES:
        return ContentDecision(False, "unsupported_format")
    if size is not None and (size <= 0 or size > MAX_ATTACHMENT_BYTES):
        return ContentDecision(False, "empty_or_oversized")
    return ContentDecision(True, "accepted")


def transcript_decision(raw: str) -> tuple[ContentDecision, str]:
    if len(raw.encode("utf-8")) > MAX_TRANSCRIPT_BYTES:
        return ContentDecision(False, "oversized"), ""
    lines: list[str] = []
    previous = ""
    for source_line in raw.lstrip("\ufeff").replace("\x00", "").splitlines():
        line = " ".join(source_line.split())
        if not line:
            continue
        if line == previous:
            continue
        lines.append(line)
        previous = line
    cleaned = "\n".join(lines)
    if len(cleaned.strip()) < MIN_TRANSCRIPT_CHARACTERS:
        return ContentDecision(False, "empty_or_too_short"), ""
    return ContentDecision(True, "accepted"), cleaned
