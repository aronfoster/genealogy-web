"""Check reader output without changing it or reporting private text."""

import re
from html import unescape
from urllib.parse import unquote

_TRACKER = re.compile(
    r"\blinear\b|linear\.app"
    r"|(?:\b|_)FOS\s*[-‐‑‒–—−_]?\s*\d+(?:\b|_)"
    r"|(?:doc|attachment)[-/\s][0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}",
    re.IGNORECASE,
)


def contains_tracker(value: object) -> bool:
    """Inspect decoded JSON (including keys), HTML attributes and URL targets."""
    if isinstance(value, dict):
        return any(contains_tracker(k) or contains_tracker(v) for k, v in value.items())
    if isinstance(value, list):
        return any(contains_tracker(item) for item in value)
    if isinstance(value, str):
        return bool(_TRACKER.search(unquote(unescape(value))))
    return False
