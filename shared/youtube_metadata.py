"""Local validation of YouTube metadata before creating an upload claim."""
from __future__ import annotations

import re


def normalize(title: str, description: str) -> tuple[str, str]:
    # YouTube rejects ASCII angle brackets in snippet.title and description.
    # Preserve comparisons and source text with equivalent Unicode signs.
    replacements = str.maketrans({"<": "＜", ">": "＞"})
    title = title.translate(replacements).strip()
    description = description.translate(replacements).replace("\r\n", "\n").strip()
    if re.search(r"[\x00-\x1f\x7f]", title):
        raise ValueError("YouTube title contains unsupported control characters")
    # Normal descriptions use line breaks and may contain tabs.
    if re.search(r"[\x00-\x08\x0b-\x1f\x7f]", description):
        raise ValueError("YouTube description contains unsupported control characters")
    if not title:
        raise ValueError("YouTube title is empty")
    if len(title) > 100:
        raise ValueError(f"YouTube title is too long ({len(title)} chars)")
    if len(description.encode("utf-8")) > 5000:
        raise ValueError("YouTube description is too long (max 5000 UTF-8 bytes)")
    return title, description
