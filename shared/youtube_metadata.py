"""Local validation of YouTube metadata before creating an upload claim."""
from __future__ import annotations


def normalize(title: str, description: str) -> tuple[str, str]:
    # YouTube rejects ASCII angle brackets in snippet.title and description.
    # Preserve comparisons and source text with equivalent Unicode signs.
    replacements = str.maketrans({"<": "＜", ">": "＞"})
    title = title.translate(replacements).strip()
    description = description.translate(replacements).strip()
    if not title:
        raise ValueError("YouTube title is empty")
    if len(title) > 100:
        raise ValueError(f"YouTube title is too long ({len(title)} chars)")
    if len(description.encode("utf-8")) > 5000:
        raise ValueError("YouTube description is too long (max 5000 UTF-8 bytes)")
    return title, description
