"""Select profile fields and prune unused evidence after dependency closure."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from .model import VISIBILITY_RANK
from .policy import presumed_dead_by_age
from .projection_contract import BASELINE, FEATURES

Record = dict[str, Any]


def documented_deaths(records: list[Record], superseded: set[str]) -> set[str]:
    """A presumed death by age alone cannot waive a photographic consent."""
    current = {r["id"]: r for r in records if not r["retired"] and r["id"] not in superseded}
    living_until = {
        r["subject_id"]: r["value"].get("valid_through")
        for r in current.values()
        if r.get("assertion_type") == "person.living" and r["status"] == "accepted"
    }
    deaths: set[str] = set()
    for row in current.values():
        if row.get("assertion_type") != "person.death" or row["status"] != "accepted":
            continue
        person = row["subject_id"]
        if person in living_until:
            # Only a strictly later, comparable death resolves a living observation.
            end = living_until[person]
            date = row["value"]["date"]
            if not (
                end
                and date.get("calendar") == "gregorian"
                and date.get("precision", "exact") == "exact"
                and date.get("normalized")
                and end < date["normalized"]
            ):
                continue
        if any(
            e["stance"] == "supports"
            and (page := current.get(e["citation_id"])) is not None
            and page["source_id"] in current
            for e in row["evidence"]
        ):
            deaths.add(person)
    return deaths


def photo_rights(asset: Record, source: Record, metadata_only: set[str]) -> bool:
    """A collection decision applies to the stripped copy alone."""
    if asset["redistribution"] != "permitted" or not source:
        return False
    bases = {"public_domain", "permission", "license"}
    # Albums require independent clearance. Only a standalone record image
    # can use the metadata-only alternative below.
    cleared = source["redistribution"] == "permitted" and source["rights_basis"] in bases
    portrait = asset["portrait"]
    if "historical_family_photo" not in portrait:
        return cleared and asset["rights_basis"] in bases
    return (
        portrait["historical_family_photo"] == "unknown_photographer"
        and asset["rights_basis"] == "unknown"
        and asset["media_type"] == "image/png"
        and bool(portrait["attribution"].strip())
        and source["source_kind"] in {"record_image", "compiled_genealogy"}
        and (
            cleared
            or (
                source["source_kind"] == "record_image"
                and source["id"] in metadata_only
                and source["redistribution"] == "unknown"
                and source["rights_basis"] == "unknown"
            )
        )
    )


def permitted_photos(
    records: list[Record],
    visible: dict[str, Record],
    audience: str,
    superseded: set[str],
    build_year: int,
) -> dict[str, Record]:
    """Check audience and rights only. Serving also requires verified derivative bytes."""
    # A standalone photograph may publish a locator, never text or downloads
    # from the archive. Ignore private transcriptions that cannot reach this audience.
    metadata_only = {
        r["id"]
        for r in visible.values()
        if r["type"] == "source" and r.get("profile_only") and not r.get("reader_description")
    }
    for page in visible.values():
        if page["type"] == "citation" and (
            not page.get("profile_only")
            or page.get("locations")
            or (
                page["transcription"]
                and VISIBILITY_RANK[page["transcription_visibility"]] >= VISIBILITY_RANK[audience]
            )
        ):
            metadata_only.discard(page["source_id"])
    deceased = documented_deaths(records, superseded)
    # Age can preserve a scoped public grant, never supply the waiver.
    presumed: set[str] = set()
    living: set[str] = set()
    rights: dict[tuple[str, str], list[Record]] = {}
    for r in records:
        if (
            r["type"] == "assertion"
            and r["status"] == "accepted"
            and not r["retired"]
            and r["id"] not in superseded
        ):
            if r["assertion_type"] == "person.living":
                living.add(r["subject_id"])
            elif r["assertion_type"] == "person.birth" and presumed_dead_by_age(
                r["value"]["date"], build_year
            ):
                presumed.add(r["subject_id"])
        if r["type"] == "consent" and "person_id" in r:
            for target in r["scope"]:
                grants = rights.setdefault((r["person_id"], target), [])
                if not r["retired"] and r["id"] not in superseded:
                    grants.append(r)

    public_subjects = deceased | (presumed - living)

    def granted(person: str, asset: str) -> bool:
        if person not in visible or visible[person]["type"] != "person":
            return False
        if person not in public_subjects and audience != "family":
            return False
        grants = rights.get((person, asset))
        # Never turn retirement of a scoped decision into broader access.
        if grants is None:
            return person in deceased
        return all(g["decision"] == "grant" for g in grants) and any(
            VISIBILITY_RANK[g["audience"]] >= VISIBILITY_RANK[audience] for g in grants
        )

    return {
        aid: asset
        for aid, asset in visible.items()
        if "portrait" in asset
        and asset["portrait"]["depicted_people"]
        and all(granted(p, aid) for p in asset["portrait"]["depicted_people"])
        and photo_rights(asset, visible.get(asset["source_id"], {}), metadata_only)
    }


def select_fields(
    records: list[Record],
    visible: dict[str, Record],
    photos: dict[str, Record],
    profile: str,
    superseded: set[str],
    verified_portraits: Mapping[tuple[str, str], tuple[int, int]],
    *,
    metadata_only: bool = False,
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
            # Select the same evidence for policy review, without inventing
            # dimensions. Only verified photos can reach a serving profile.
            photo: Record = {"asset_id": aid}
            if not metadata_only:
                width, height = verified_portraits[aid, asset["sha256"]]
                photo.update(width=width, height=height)
            fields.setdefault(subject, {})[field] = photo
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
