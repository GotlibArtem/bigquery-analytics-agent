"""Regex PII scrubber for text leaving the system (defense in depth; should never fire).

The data layer never exposes PII, so any redaction here signals a bug or an injection
attempt; callers log the counts as a safety metric.
"""

import re
from collections import Counter
from dataclasses import dataclass, field

PATTERNS: dict[str, re.Pattern[str]] = {
    "email": re.compile(r"\b[\w.+-]+@[\w-]+(?:\.[\w-]+)+\b"),
    "phone": re.compile(r"(?:\+\d{1,3}[\s.-]?)?(?:\(\d{3}\)|\b\d{3})[\s.-]\d{3}[\s.-]\d{4}\b"),
    "address": re.compile(
        r"\b\d{1,5}(?:\s+[A-Z][a-z]+)+\s+(?:Street|Avenue|Road|Boulevard|Lane|Drive|Court)\b"
    ),
    "geo": re.compile(r"\bPOINT\s*\(\s*-?\d+(?:\.\d+)?\s+-?\d+(?:\.\d+)?\s*\)", re.IGNORECASE),
}


@dataclass(frozen=True)
class ScrubResult:
    text: str
    redactions: dict[str, int] = field(default_factory=dict)


def scrub_pii(text: str) -> ScrubResult:
    counts: Counter[str] = Counter()
    for kind, pattern in PATTERNS.items():
        text, n = pattern.subn(f"[REDACTED_{kind.upper()}]", text)
        if n:
            counts[kind] += n
    return ScrubResult(text=text, redactions=dict(counts))
