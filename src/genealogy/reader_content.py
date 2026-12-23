"""Check reader output without changing it or reporting private text."""

import re
from html import unescape
from unicodedata import normalize
from urllib.parse import unquote

_TRACKER = re.compile(
    r"linear\.app|(?:\b|_)(?:linear|youtrack)(?:\b|_)"
    r"|(?:\b|_)(?:FOS\s*[-‐‑‒–—−_]?\s*\d+|GEN-[1-9][0-9]*)(?:\b|_)"
    r"|(?:\b|_)(?:doc|attachment)[-/_\s][0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}",
    re.IGNORECASE,
)


def contains_tracker(value: object) -> bool:
    """Inspect decoded JSON (including keys), HTML attributes and URL targets."""
    if isinstance(value, dict):
        return any(contains_tracker(k) or contains_tracker(v) for k, v in value.items())
    if isinstance(value, (list, tuple)):
        return any(contains_tracker(item) for item in value)
    if isinstance(value, str):
        # Inspect each layer on a copy. A URL can contain escaped HTML and vice
        # versa. Withhold excessively nested inputs instead of decoding forever.
        text = normalize("NFKC", value)
        for _ in range(4):
            if _TRACKER.search(text):
                return True
            decoded = normalize("NFKC", unquote(unescape(text)))
            if decoded == text:
                return False
            text = decoded
        return True
    return False
