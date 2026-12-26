"""Evidence URL rules shared by validation, publication and presentation."""

import re
from collections.abc import Iterator
from urllib.parse import urlsplit


def safe_evidence_url(url: str) -> bool:
    if any(c.isspace() or ord(c) < 32 or c in "\\<>\"'" for c in url):
        return False
    try:
        parsed = urlsplit(url)
        return bool(
            parsed.scheme == "https"
            and parsed.hostname
            and parsed.username is None
            and parsed.password is None
            and (parsed.port is None or 0 < parsed.port <= 65535)
        )
    except ValueError:
        return False


def url_candidates(text: str, *, ignore_case: bool = False) -> Iterator[tuple[int, str]]:
    """Locate pasted HTTP(S) addresses without deciding which ones to link."""
    for match in re.finditer(r"https?://[^\s<>\"'|]+", text, re.I if ignore_case else 0):
        url = match.group()
        excess = url.count(")") - url.count("(")
        end = len(url)
        while end:
            if url[end - 1] == ")" and excess > 0:
                excess -= 1
            elif url[end - 1] not in ".,;":
                break
            end -= 1
        yield match.start(), url[:end]


def locator_urls(locator: str) -> Iterator[tuple[int, str]]:
    """Yield the original offset and exact destination of each linked occurrence."""
    for start, url in url_candidates(locator):
        if safe_evidence_url(url):
            yield start, url
