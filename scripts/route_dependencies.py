"""Refine native measurements only for reviewed, projection-local handlers."""

from collections.abc import Iterator, Mapping, Set
from typing import Any

from genealogy.projection_contract import COLLECTIONS, STORIES, validate_output
from genealogy.stories import story_references

# Local availability limits, not a change to the signed inventory format.
# Cap each repeated list and total extra bytes per audience to bound growth
# across many direct routes. Overflow leaves the original audience fence.
MAX_COMPONENT = 1024
MAX_EXTRA_BYTES = 4 * 1024 * 1024

# Direct lookups and their joins follow serving identities. Listings, searches,
# counts, unknown handlers and unmeasured variants retain the native fence.
DETAIL = {
    "people": ("people", "family"),
    "personas": ("records",),
    "sources": ("sources",),
    "assertions": ("assertions",),
    "alternatives": ("assertions",),
    "history": ("assertions",),
}


def strings(value: object) -> Iterator[str]:
    if isinstance(value, dict):
        for child in value.values():
            yield from strings(child)
    elif isinstance(value, list):
        for child in value:
            yield from strings(child)
    elif isinstance(value, str):
        yield value


Document = dict[str, Any]


def dependencies(
    doc: Document, audience: str, links: tuple[tuple[str, str], ...] = ()
) -> dict[str, frozenset[str]]:
    """Use both directions of every join, including reverse source and subject lookups."""
    validate_output(doc, audience, STORIES)
    rows = {r["id"]: r for category in COLLECTIONS for r in doc[category]}
    edges: dict[str, set[str]] = {rid: set() for rid in rows}
    aliases: dict[str, str] = {}
    groups: dict[str, str] = {}
    for left, right in links:
        if left not in rows or right not in rows:
            raise ValueError("untracked permission link")
        edges[left].add(right)
        edges[right].add(left)
    for rid, row in rows.items():
        refs = {value for value in strings(row) if value in rows}
        if "story" in row:
            # Inline citations live inside prose, not in standalone string fields.
            refs.update(story_references(row))
        if row.get("conflict_group"):
            refs.add(groups.setdefault(row["conflict_group"], rid))
        if row.get("sha256"):
            refs.add(aliases.setdefault(row["sha256"], rid))
        for ref in refs:
            edges[rid].add(ref)
            edges[ref].add(rid)

    components = {}
    for rid in rows:
        if rid in components:
            continue
        seen = set()
        pending = {rid}
        while pending:
            current = pending.pop()
            seen.add(current)
            pending.update(edges[current] - seen)
        components.update(dict.fromkeys(seen, frozenset(seen)))

    stories = [r["id"] for r in doc["narratives"] if "story" in r]
    navigation = frozenset[str]().union(*(components[rid] for rid in stories))
    paths = {}
    html = {}
    for category, routes in DETAIL.items():
        for row in doc[category]:
            rid = row["id"]
            for route in routes:
                path = f"/{route}/{rid}"
                paths["/api" + path] = components[rid]
                component = components[rid]
                if len(navigation) > MAX_COMPONENT:
                    continue
                if component not in html:
                    html[component] = component | navigation
                paths[path] = html[component]
    for rid in stories:
        # A story supplies its own navigation hint.
        paths["/stories/" + rid] = components[rid]
    for row in doc["assets"]:
        if row.get("portrait_attribution") and row["bytes_available"]:
            for suffix in ("", "/thumbnail"):
                paths[f"/portraits/{audience}/{row['id']}{suffix}"] = components[row["id"]]
    return paths


async def refine(
    native: Any,
    coverage: Document,
    app: Any,
    state: Mapping[str, Any],
    audience: str,
    documents: dict[str, Document],
    pin: Document,
    *,
    reviewed: Set[str] = frozenset(),
    links: tuple[tuple[str, str], ...] = (),
) -> Document:
    """Refine only an intact native probe, before sealing its signed inventory.

    The caller must review isolation for this exact audience and generation,
    including any permission links omitted by projection (e.g. depicted people).
    Supply only IDs with complete projected joins. Default to no exemptions.
    """
    if any(value != "audience" for value in coverage["results"].values()):
        raise ValueError("expected original native coverage")
    if not reviewed or pin["recovery"] or pin["projection_profile"] != STORIES:
        return coverage
    doc = documents[audience]
    paths = dependencies(doc, audience, links)
    items = set(coverage["items"])
    if items != {r["id"] for c in COLLECTIONS for r in doc[c]} or not reviewed <= items:
        raise ValueError("incomplete native membership")
    # Bound added inventory per audience. Large connected families otherwise
    # repeat the same ID list for every URL. Retain coarse results on overflow.
    remaining = MAX_EXTRA_BYTES
    results = coverage["results"].copy()
    for path, refs in paths.items():
        if not refs or len(refs) > MAX_COMPONENT or refs == items or not refs <= reviewed:
            continue
        variants = native.VARIANTS if path.startswith("/portraits/") else [("GET", ())]
        size = len(variants) * (2 + sum(4 + len(ref) for ref in refs))
        if size > remaining:
            continue
        remaining -= size
        for method, headers in variants:
            _, _, key, _ = await native.request(
                app, path, state, family=audience == "family", method=method, headers=headers
            )
            if coverage["results"].get(key) != "audience":
                raise ValueError("native measurement changed")
            results[key] = sorted(refs)
    return coverage | {"results": results}
