"""Select profile fields and prune unused evidence after dependency closure."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from .model import VISIBILITY_RANK
from .projection_contract import BASELINE, FEATURES

Record = dict[str, Any]


def eligible_photos(
    records: list[Record],
    visible: dict[str, Record],
    audience: str,
    superseded: set[str],
    verified_portraits: Mapping[tuple[str, str], tuple[int, int]],
) -> dict[str, Record]:
    rights: dict[tuple[str, str], list[Record]] = {}
    for r in records:
        if (
            r["type"] == "consent"
            and "person_id" in r
            and not r["retired"]
            and r["id"] not in superseded
        ):
            for target in r["scope"]:
                rights.setdefault((r["person_id"], target), []).append(r)

    def granted(person: str, asset: str) -> bool:
        grants = rights.get((person, asset), [])
        return (
            bool(grants)
            and all(g["decision"] == "grant" for g in grants)
            and any(VISIBILITY_RANK[g["audience"]] >= VISIBILITY_RANK[audience] for g in grants)
        )

    return {
        aid: asset
        for aid, asset in visible.items()
        if "portrait" in asset
        and (aid, asset["sha256"]) in verified_portraits
        and all(p in visible and granted(p, aid) for p in asset["portrait"]["depicted_people"])
        and all(
            r.get("redistribution") == "permitted"
            and r.get("rights_basis") in {"public_domain", "permission", "license"}
            for r in (asset, visible.get(asset["source_id"], {}))
        )
    }


def select_fields(
    records: list[Record],
    visible: dict[str, Record],
    photos: dict[str, Record],
    profile: str,
    superseded: set[str],
    verified_portraits: Mapping[tuple[str, str], tuple[int, int]],
) -> dict[str, Record]:
    fields: dict[str, Record] = {}
    retained_assets: set[str] = set()
    for claim in records:
        typ = claim.get("assertion_type")
        if typ not in FEATURES:
            continue
        # Display assertions are never standalone claims, catalog entries or search roots.
        current = visible.pop(claim["id"], None)
        subject = claim["subject_id"]
        if (
            not current
            or profile == BASELINE
            or subject not in visible
            or claim["id"] in superseded
            or claim["status"] != "accepted"
        ):
            continue
        evidence = [
            visible[e["citation_id"]]
            for e in claim["evidence"]
            if e["stance"] == "supports"
            and e["citation_id"] in visible
            and visible[e["citation_id"]]["source_id"] in visible
        ]
        if not evidence:
            continue
        if typ == "person.favorite_color":
            field = "favorite_color"
            fields.setdefault(subject, {})[field] = claim["value"]["text"]
        else:
            aid = claim["value"]["asset_id"]
            asset = photos.get(aid)
            if (
                asset is None
                or subject not in asset["portrait"]["depicted_people"]
                or not any(c["source_id"] == asset["source_id"] for c in evidence)
            ):
                continue
            field = "profile_photo"
            width, height = verified_portraits[aid, asset["sha256"]]
            fields.setdefault(subject, {})[field] = {
                "asset_id": aid,
                "width": width,
                "height": height,
            }
            retained_assets.add(aid)
        citation_ids = sorted({c["id"] for c in evidence})
        fields[subject].setdefault("profile_citations", {})[field] = citation_ids

    for rid, r in list(visible.items()):
        if "portrait" in r and rid not in retained_assets:
            del visible[rid]
    return fields


def prune_profile_evidence(
    records: list[Record], visible: dict[str, Record], fields: dict[str, Record]
) -> None:
    """Keep marked catalog entries only for uses surviving dependency closure."""
    feature_citations = {
        e["citation_id"]
        for r in records
        if r.get("assertion_type") in FEATURES
        for e in r["evidence"]
    }
    feature_sources = {
        r["source_id"] for r in records if "portrait" in r or r["id"] in feature_citations
    }
    retained_evidence = {
        cid
        for subject, selected in fields.items()
        if subject in visible
        for citations in selected.get("profile_citations", {}).values()
        for cid in citations
    }
    for r in visible.values():
        retained_evidence.update(e["citation_id"] for e in r.get("evidence", []))
        if r["type"] == "persona":
            retained_evidence.add(r["citation_id"])
    for rid, r in list(visible.items()):
        if (
            r["type"] == "citation"
            and (r.get("profile_only") or rid in feature_citations)
            and rid not in retained_evidence
        ):
            del visible[rid]
    sources = {r["source_id"] for r in visible.values() if "source_id" in r}
    for rid, r in list(visible.items()):
        if (
            r["type"] == "source"
            and (r.get("profile_only") or rid in feature_sources)
            and rid not in sources
        ):
            del visible[rid]
