"""Illustrated narratives use a small Markdown subset and closed record references."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Mapping
from typing import Any

from .model import VISIBILITY_RANK, canonical_bytes, content_visibility

Record = dict[str, Any]
_ID = r"[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}"
MARKER = re.compile(r"\[\[((?:ast|cit|asn)_" + _ID + r")\]\]")


def story_blocks(body: str) -> list[Record]:
    """Parse text into blocks and typed runs. Only record markers become links."""
    blocks: list[Record] = []
    for line in body.splitlines():
        if not line.strip():
            blocks.append({"kind": "break"})
            continue
        heading = re.match(r"^(#{1,6})\s+(.+)", line)
        if heading:
            kind, line = "heading", heading.group(2)
        elif line.startswith(">"):
            kind, line = "quote", line[1:].removeprefix(" ")
        else:
            kind = "paragraph"
        parts = MARKER.split(line)
        if any("[[" in s or "]]" in s for s in parts[::2]):
            raise ValueError("invalid story marker")
        if any(rid.startswith("ast_") for rid in parts[1::2]):
            if kind != "paragraph" or len(parts) != 3 or parts[0].strip() or parts[2].strip():
                raise ValueError("a photograph must occupy its own line")
            blocks.append({"kind": "figure", "id": parts[1]})
            continue
        runs = [{"id" if i % 2 else "text": part} for i, part in enumerate(parts) if part]
        if blocks and kind in {"paragraph", "quote"} and blocks[-1]["kind"] == kind:
            blocks[-1]["runs"].append({"text": "\n"})
            blocks[-1]["runs"].extend(runs)
        else:
            blocks.append({"kind": kind, "runs": runs})
    return [b for b in blocks if b["kind"] != "break"]


def story_references(row: Record) -> set[str]:
    """Check body/list agreement and enumerate every dependency in the story."""
    blocks = story_blocks(row["body"])
    inline = {run["id"] for b in blocks for run in b.get("runs", []) if "id" in run}
    if {r for r in inline if r.startswith("asn_")} != set(row["assertions"]):
        raise ValueError("story assertion references differ")
    if not any(r.startswith("cit_") for r in inline):
        raise ValueError("a story requires a page citation")
    if not row["subjects"] and (row["assertions"] or row["story"]["figures"]):
        raise ValueError("a standalone story must be text only")
    figures = row["story"]["figures"]
    assets = {f["asset_id"] for f in figures}
    if len(assets) != len(figures) or assets != {b["id"] for b in blocks if b["kind"] == "figure"}:
        raise ValueError("story figure references differ")
    return inline | assets | {f["citation_id"] for f in figures} | set(row["subjects"])


def review_digest(row: Record, audience: str, indexed: dict[str, Record]) -> str:
    """A reviewed audience and exact authoring record, excluding the receipt itself."""
    payload = {**row, "story": {k: v for k, v in row["story"].items() if k != "review"}}
    evidence = {rid for rid in story_references(row) if rid.startswith(("ast_", "cit_"))}
    evidence.update(indexed[rid]["source_id"] for rid in tuple(evidence))
    evidence.update(row["assertions"])
    return hashlib.sha256(
        canonical_bytes([audience, payload, [indexed[r] for r in sorted(evidence)]])
    ).hexdigest()


def eligible_story(
    row: Record, visible: Mapping[str, Record], photos: dict[str, Record], audience: str
) -> bool:
    refs = story_references(row)
    if any(r not in visible for r in refs if not r.startswith("ast_")):
        return False
    subjects = set(row["subjects"])
    for aid in row["assertions"]:
        claim = visible[aid]
        endpoints = [
            claim["subject_id"],
            *(v for k, v in claim["value"].items() if k.endswith("_id")),
        ]
        # A record persona may resolve to an additional living person. This first
        # story contract supports claims with explicit person endpoints only.
        if any(
            not isinstance(r, str)
            or r.startswith("psn_")
            or (r.startswith("per_") and r not in subjects)
            for r in endpoints
        ):
            return False
    for cid in (ref for ref in refs if ref.startswith("cit_")):
        citation = visible[cid]
        source = visible.get(citation["source_id"], {})
        if (
            VISIBILITY_RANK[citation["transcription_visibility"]] < VISIBILITY_RANK[audience]
            or source.get("redistribution") != "permitted"
            or source.get("rights_basis") not in {"permission", "license", "public_domain"}
        ):
            return False
    for figure in row["story"]["figures"]:
        asset = photos.get(figure["asset_id"])
        if (
            asset is None
            or asset["source_id"] != visible[figure["citation_id"]]["source_id"]
            or not set(asset["portrait"]["depicted_people"]) <= subjects
        ):
            return False
    return True


def story_status(records: list[Record], document: Record) -> dict[str, str]:
    """Private operator diagnostics for exactly the compiled audience and snapshot."""
    if document.get("verification") == "metadata":
        raise ValueError("metadata review cannot establish publication status")
    audience = document["audience"]
    indexed = {r["id"]: r for r in records}
    published = {r["id"] for r in document["narratives"]}
    result = {}
    for row in records:
        if "story" not in row:
            continue
        review = row["story"].get("review")
        if row["id"] in published:
            status = "published"
        elif content_visibility(row["visibility"]) == "unpublished":
            status = "unpublished"
        elif not review:
            status = "draft"
        elif (
            row["retired"]
            or VISIBILITY_RANK[row["visibility"]] < VISIBILITY_RANK[audience]
            or VISIBILITY_RANK[review["audience"]] < VISIBILITY_RANK[audience]
        ):
            status = "outside_audience"
        elif review["sha256"] != review_digest(row, review["audience"], indexed):
            status = "stale_review"
        else:
            status = "withheld_ineligible"
        result[row["id"]] = status
    return result
