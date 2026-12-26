"""Check reader output without changing it or reporting private text."""

import re
from collections.abc import Iterator
from html import unescape
from unicodedata import category, normalize
from urllib.parse import unquote, unquote_plus

from .evidence_urls import locator_urls, url_candidates
from .projection_contract import COLLECTIONS

_DASH = "-−_\u00ad\u2043"
_RESOURCE = r"(?:linear|youtrack|issue)?(?:doc(?:ument)?s?|attachments?)"
_ID_FIELD = r"(?:id|uuid|guid)s?"
_UUID = r"(?:urn:uuid:)?(?:[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}|[0-9a-f]{32})"
# Decimal indices can occur on either side of an ID field. Other separators
# must not join a resource to an ID field in another parameter or fragment.
_ID_SEPARATOR = r"(?:\[[0-9]+\]|[./][0-9]+(?=[./\[=?]|\Z)|[^\w&#]|_)"
_DIRECT_LABEL = rf"{_RESOURCE}(?:{_ID_SEPARATOR}*{_ID_FIELD}(?:[\s+]+is)?)?"
_TOKEN = re.compile(
    r"linear|youtrack"
    # Plus can stand for a space in a query. GEN still needs an explicit separator.
    # A dot or colon must touch the number; "fos. 12-14" denotes folios.
    rf"|FOS[\s+]*(?:[:.]|[{_DASH}#/][\s+]*)?\d+"
    rf"|GEN[\s+]*[{_DASH}][\s+]*[1-9][0-9]*"
    rf"|{_DIRECT_LABEL}(?:{_ID_SEPARATOR}|#)+{_UUID}",
    re.IGNORECASE,
)
_TRACKER = re.compile(rf"(?:\b|_)(?:{_TOKEN.pattern})(?:\b|_)", re.IGNORECASE)
_TYPE_KEY = re.compile(r"(?:type|kind|(?:entity|resource)[_-]?type)", re.IGNORECASE)
_ID_KEY = re.compile(rf"{_ID_FIELD}(?:\[[0-9]*\]|\.[0-9]+)*", re.IGNORECASE)
_DIRECT_KEY = re.compile(rf"{_DIRECT_LABEL}{_ID_SEPARATOR}*", re.IGNORECASE)
_TYPE_VALUE = re.compile(rf"\W*{_RESOURCE}\W*", re.IGNORECASE)
_ID_VALUE = re.compile(rf"(?:^|,)[^\w,]*{_UUID}(?:\b|_)", re.IGNORECASE)
# Plain labels may have spaces after commas. Stop at prose or another assignment.
_LIST_ITEM = r"(?:urn:uuid:)?[^,;:=&?#\s<>]+"
_LABEL_LIST = re.compile(
    rf"(?<!\w){_DIRECT_LABEL}[ \t]*[:=][ \t]*({_LIST_ITEM}(?:,[ \t]*{_LIST_ITEM})+)",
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


def _query_part(value: str) -> str:
    # Decode each part independently so an encoded space in a different value
    # cannot cut the query short while a key is still encoded.
    for _ in range(3):
        decoded = unquote_plus(value)
        if decoded == value:
            break
        value = decoded
    value = normalize("NFKC", value)
    if value.isascii():
        return value
    return "".join("-" if category(c) == "Pd" else c for c in value if category(c) != "Cf")


def _query_pairs(query: str, depth: int) -> bool:
    """Only a generic ID field needs a type elsewhere in this same query."""
    has_type = has_id = False
    for pair in re.finditer(r"[^&]+", query):
        name, equals, value = pair[0].partition("=")
        nested = value if equals else name
        if depth < 3 and "%" in nested and _query_reference(unquote(nested), depth + 1):
            return True
        if not equals:
            continue
        key = _query_part(name)
        if _TYPE_KEY.fullmatch(key):
            has_type |= bool(_TYPE_VALUE.fullmatch(_query_part(value)))
        else:
            direct = _DIRECT_KEY.fullmatch(key)
            if (direct or _ID_KEY.fullmatch(key)) and _ID_VALUE.search(_query_part(value)):
                if direct:
                    return True
                has_id = True
        if has_type and has_id:
            return True
    return False


def _query_inputs(text: str) -> Iterator[str]:
    """Inspect pasted addresses even when a label contains the first '?'."""
    for match in re.finditer(r"[^\s<>#]+", text.replace(")[", ") [")):
        token = match[0]
        cursor = 0
        if "://" in token:
            links = list(url_candidates(token, ignore_case=True))
            for index, (start, url) in enumerate(links):
                if url != token:
                    yield url
                # Keep outer query context but never pair two separate links.
                if index + 1 < len(links):
                    end = start + len(url)
                    yield token[cursor:end]
                    cursor = end
        yield token[cursor:]


def _query_reference(text: str, depth: int = 0) -> bool:
    if "=" not in text and "%" not in text and "&" not in text:
        return False
    if depth < 3 and "&" in text:
        html = unescape(text)
        if html != text and _query_reference(html, depth + 1):
            return True
    for token in _query_inputs(text):
        # A return path may itself contain '?' inside an outer parameter.
        link = token.lstrip("('\"“‘«")
        # A pasted address can have an escaped scheme or query marker while
        # its assignments remain literal. Never decode across a value boundary.
        if depth < 3 and "%" in link:
            prefix, equals, rest = link.partition("=")
            for layer in range(depth + 1, 4):
                decoded = unquote(prefix)
                if decoded == prefix:
                    break
                if not equals or any(decoded.count(m) > prefix.count(m) for m in ("://", "?")):
                    if _query_reference(decoded + equals + rest, layer):
                        return True
                    break
                prefix = decoded
            if not equals:
                continue
        path, marker, query = link.partition("?")
        if not marker or ("&" in path and re.match(r"[\w.%\[\]-]+=", path)):
            query = link  # Bare query snippet.
        elif depth < 3 and "%" in path and _query_reference(unquote(path), depth + 1):
            return True
        if _query_pairs(query, depth):
            return True
        # Also check a pasted link's own query, without borrowing earlier pairs
        # or crossing the next query marker. The full outer scan above still
        # covers a literal '?' in a return path.
        for inner in re.finditer(r"(?:^|&)[^=&?]+=(?:https?://|/)[^?&]*\?", query, re.IGNORECASE):
            end = query.find("?", inner.end())
            if _query_pairs(query[inner.end() : end if end >= 0 else None], depth):
                return True
    return False


def _formatted_tracker(text: str) -> bool:
    """Ignore interior format characters but retain the original token boundaries."""
    visible = "".join(c for c in text if category(c) != "Cf")
    if visible == text:
        return False
    if _TRACKER.search(visible):
        return True
    # A second format character can separate the token from an adjacent word.
    if len(text) - len(visible) > 1:
        offsets = [i for i, c in enumerate(text) if category(c) != "Cf"]
        for match in _TOKEN.finditer(visible):
            start = offsets[match.start()]
            end = offsets[match.end() - 1] + 1
            if (not start or not text[start - 1].isalnum()) and (
                end == len(text) or not text[end].isalnum()
            ):
                return True
    return False


def _string_problem(value: str) -> str | None:
    text = normalize("NFKC", value)
    if _query_reference(text):
        return "tracker reference"
    for _ in range(4):
        if not text.isascii():
            text = "".join("-" if category(c) == "Pd" else c for c in text)
        if _TRACKER.search(text):
            return "tracker reference"
        if "," in text and any(_ID_VALUE.search(m[1]) for m in _LABEL_LIST.finditer(text)):
            return "tracker reference"
        # A soft hyphen may be an invisible break inside a word or its separator.
        if not text.isascii() and (
            _formatted_tracker(text)
            or ("\u00ad" in text and _formatted_tracker(text.replace("\u00ad", "-")))
        ):
            return "tracker reference"
        decoded = normalize("NFKC", unquote(unescape(text)))
        if decoded == text:
            return None
        text = decoded
    return "excessive encoding"


def tracker_problem(value: str) -> str | None:
    """Apply the same full check to each exact reader destination and the field."""
    for _, url in locator_urls(value):
        if url != value and (problem := _string_problem(url)):
            return problem
    return _string_problem(value)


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
