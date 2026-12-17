"""Protected producer input. Only visible endpoints cross to the reader."""

from collections.abc import Mapping, Set
from hashlib import sha256
from typing import Any

from genealogy.model import canonical_bytes

Document = dict[str, Any]


def binding(
    generation: str,
    audience: str,
    doc: Document,
    pin: Document,
    ids: list[str],
    links: list[list[str]],
) -> str:
    return sha256(
        canonical_bytes(["route-review-v1", generation, audience, doc, pin, ids, links])
    ).hexdigest()


def prepare(
    generation: str,
    audience: str,
    doc: Document,
    pin: Document,
    records: Mapping[str, Document],
    *,
    reviewed: Set[str],
    extra_links: tuple[tuple[str, str], ...],
) -> Document:
    """Use validated producer records and independently reviewed additional joins.

    Review is an explicit assertion of completeness for each selected ID.
    Never infer that assertion from membership or accept it from the reader.
    """
    items = sorted(
        row["id"]
        for rows in doc.values()
        if isinstance(rows, list)
        for row in rows
        if isinstance(row, dict) and "id" in row
    )
    links = set(extra_links)
    for rid in items:
        row = records[rid]
        if row["id"] != rid:
            raise ValueError("record identity mismatch")
        for ref in (
            *row.get("dependencies", []),
            *row.get("portrait", {}).get("depicted_people", []),
        ):
            links.add((rid, ref))
    review: Document = dict(
        reviewed=sorted(reviewed),
        links=[list(pair) for pair in sorted(links)],
    )
    review["binding"] = binding(generation, audience, doc, pin, review["reviewed"], review["links"])
    checked(review, generation, audience, doc, pin, items)
    return review


def checked(
    review: Document, generation: str, audience: str, doc: Document, pin: Document, items: list[str]
) -> tuple[set[str], tuple[tuple[str, str], ...]]:
    if (
        set(review) != {"binding", "reviewed", "links"}
        or doc["audience"] != audience
        or review["binding"]
        != binding(generation, audience, doc, pin, review["reviewed"], review["links"])
    ):
        raise ValueError("stale route review")
    members = set(items)
    ids, links = review["reviewed"], review["links"]
    if (
        not isinstance(ids, list)
        or not set(ids) <= members
        or not isinstance(links, list)
        or any(
            not isinstance(pair, list) or len(pair) != 2 or not set(pair) <= members
            for pair in links
        )
    ):
        # A producer may intersect existing restrictions with membership.
        # Even whole-audience coverage cannot protect an omitted endpoint.
        raise ValueError("untracked permission link or review ID")
    return set(ids), tuple((a, b) for a, b in links)
