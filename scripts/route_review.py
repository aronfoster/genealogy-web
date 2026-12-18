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
    members = set(items)
    isolated = set(reviewed)
    links = set(extra_links)
    for rid in items:
        row = records[rid]
        if row["id"] != rid:
            raise ValueError("record identity mismatch")
        # Research support can legitimately be private. Preserve visible
        # joins, but one hidden dependency disqualifies the entire component
        # from refinement without sending its identity to the reader.
        support = row.get("dependencies", [])
        if not isinstance(support, list):
            raise ValueError("invalid research dependencies")
        for ref in support:
            target = records.get(ref) if isinstance(ref, str) else None
            if (
                row["type"] != "assertion"
                or not target
                or target.get("id") != ref
                or target.get("type") != "assertion"
            ):
                raise ValueError("invalid research dependency")
            if ref in members:
                links.add((rid, ref))
            else:
                isolated.discard(rid)
        if "portrait" in row:
            portrait = row["portrait"]
            if (
                not isinstance(portrait, dict)
                or not isinstance(people := portrait.get("depicted_people"), list)
                or not people
                or not all(isinstance(person, str) for person in people)
            ):
                raise ValueError("invalid depicted people")
            links.update((rid, person) for person in people)
    review: Document = dict(
        reviewed=sorted(isolated),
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
