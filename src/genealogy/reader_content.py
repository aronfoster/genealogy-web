"""Check reader output without changing it or reporting private text."""

import re
from html import unescape
from unicodedata import category, normalize
from urllib.parse import unquote

from .projection_contract import COLLECTIONS

_DASH = "-‐‑‒–—−_\u00ad"
_TRACKER = re.compile(
    r"linear\.app|(?:\b|_)(?:linear|youtrack)(?:\b|_)"
    # Plus can stand for a space in a query. GEN still needs an explicit separator.
    rf"|(?:\b|_)(?:FOS[\s+]*(?:[{_DASH}#/][\s+]*)?\d+"
    rf"|GEN[\s+]*[{_DASH}][\s+]*[1-9][0-9]*)(?:\b|_)"
    r"|(?:\b|_)(?:docs?|attachments?)[-/_\s+][0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}",
    re.IGNORECASE,
)

# Only recognize complete, lower-case archival clauses in plain citation locators.
_LOCATOR = re.compile(r"\$\.citations\[\d+\]\.locator")
_ARCHIVAL_CLAUSE = re.compile(
    r"(?:(?<=\bregister, )fos [0-9]+[-–][0-9]+|(?<=, )[0-9]+(?:\.[0-9]+)? linear feet)"
    r"(?=, |; |\.?\Z)"
)

# Only fixed schema names may appear in a diagnostic. Other keys get positions.
_FIELDS = frozenset(COLLECTIONS) | set(
    "id title label body locator transcription locations url reader_description story figures "
    "caption byline date_label edition portrait_attribution indicators detail value raw normalized "
    "raw_name raw_place date text favorite_color projection_profile required_capabilities".split()
)


def tracker_problem(value: str) -> str | None:
    """Inspect each layer without returning any part of the input."""
    text = normalize("NFKC", value)
    for _ in range(4):
        if _TRACKER.search(text):
            return "tracker reference"
        # Keep the first check: removing format characters can erase word boundaries.
        if not text.isascii():
            visible = "".join(c for c in text if category(c) != "Cf")
            if visible != text and _TRACKER.search(visible):
                return "tracker reference"
        decoded = normalize("NFKC", unquote(unescape(text)))
        if decoded == text:
            return None
        text = decoded
    return "excessive encoding"


def tracker_finding(value: object, path: str = "$") -> tuple[str, str] | None:
    """Locate the first problem using zero-based projection positions, never IDs."""
    if isinstance(value, dict):
        for i, (key, child) in enumerate(value.items()):
            if finding := tracker_finding(key, f"{path}[key {i}]"):
                return finding
            field = f".{key}" if key in _FIELDS else f"[field {i}]"
            if finding := tracker_finding(child, path + field):
                return finding
    elif isinstance(value, (list, tuple)):
        for i, item in enumerate(value):
            if finding := tracker_finding(item, f"{path}[{i}]"):
                return finding
    elif isinstance(value, str):
        # Keep encoded text, URLs and every other field under the full check.
        if _LOCATOR.fullmatch(path) and re.fullmatch(r"[\w .,;()'’–-]+", value):
            value = _ARCHIVAL_CLAUSE.sub(" ", value)
        if problem := tracker_problem(value):
            return problem, path
    return None


def contains_tracker(value: object) -> bool:
    """Inspect decoded JSON (including keys), HTML attributes and URL targets."""
    return tracker_finding(value) is not None
