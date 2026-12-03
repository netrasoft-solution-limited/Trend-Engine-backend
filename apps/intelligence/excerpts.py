"""Whether a quoted passage is about the story it is filed under.

Mark, 2 Dec: "a spermidine quote was counted as berberine evidence. Select the
relevant passage or drop it from the count." A claim reaches a story because
the post it came from was about the story; the passage quoted from it may be
about something else. It counts, and is shown, only when the passage names
the story's subject, or the claim's own subject is one the story is about.
Decided by plain words, so a dropped quote can be traced to why.
"""
from __future__ import annotations

import re

#: Title words that say nothing about the subject.
STOP = {"about", "across", "with", "from", "their", "there", "these", "those", "which",
        "while", "where", "versus", "pushed", "items", "sources", "recurs", "surface",
        "promoted", "people", "reports", "claims", "being", "after", "before", "into",
        "beyond", "every", "everyday", "routine", "routines", "interest", "rising",
        "growing", "discussion", "debate", "trend", "trends"}


def subject_words(title: str) -> set[str]:
    """The words of a story title that name its subject: five letters or more,
    and short codes such as "d3", "k2", "b12"."""
    title = (title or "").lower()
    return ({w for w in re.findall(r"[a-z][a-z0-9-]{4,}", title)} - STOP) | set(
        re.findall(r"\b[a-z]{1,4}\d{1,4}\b|\b\d+[a-z]{1,3}\b", title))


def _names(text: str, words) -> bool:
    text = (text or "").lower()
    return any(re.search(rf"(?<![a-z0-9]){re.escape(w)}", text) for w in words)


def is_about(claim, signal) -> bool:
    quote = claim.quote or claim.text or ""
    if _names(quote, subject_words(signal.title)):
        return True
    subject = (claim.subject or "").strip().lower()
    story = f"{signal.title} {signal.statement}".lower()
    return bool(subject) and re.search(
        rf"(?<![a-z0-9]){re.escape(subject)}(?![a-z0-9])", story) is not None
