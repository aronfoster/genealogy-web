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


def locator_urls(locator: str) -> Iterator[tuple[int, str]]:
    """Yield the original offset and exact destination of each linked occurrence."""
    for match in re.finditer(r"https?://[^\s<>\"'|]+", locator):
        url = match.group()
        excess = url.count(")") - url.count("(")
        end = len(url)
        while end:
            if url[end - 1] == ")" and excess > 0:
                excess -= 1
            elif url[end - 1] not in ".,;":
                break
            end -= 1
        url = url[:end]
        if safe_evidence_url(url):
            yield match.start(), url
