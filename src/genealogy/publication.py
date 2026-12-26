from __future__ import annotations

import hashlib
import json
from collections import ChainMap
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from .classification import classify_people
from .indicators import annotate_indicators
from .input_options import validate_corpus
from .model import VISIBILITY_RANK, canonical_bytes
from .name_policy import NamePolicy, fold
from .names import select_name
from .policy import content_refs, effective_visibility, superseded_ids
from .profile_fields import permitted_photos, prune_profile_evidence, select_fields
from .projection_contract import (
    BASELINE,
    PROFILES,
    STORIES,
    metadata_portrait_references,
    validate_story_metadata,
)
from .publication_inputs import PublicationInputs
from .reader_content import tracker_finding
from .stories import eligible_story, story_references


def compile_publication(
    records: list[dict[str, Any]],
    audience: str,
    *,
    inputs: PublicationInputs,
    profile: str = BASELINE,
    verified_portraits: Mapping[tuple[str, str], tuple[int, int]] | None = None,
) -> dict[str, Any]:
    """Compile a closed audience graph using only explicit validated inputs."""
    records = sorted(records, key=lambda r: r["id"])
    return _compile_publication(
        records,
        audience,
        effective_visibility(records, inputs.build_year),
        inputs,
        profile,
        verified_portraits,
    )


def compile_publications(
    records: list[dict[str, Any]],
    *,
    inputs: PublicationInputs,
    profile: str = BASELINE,
    verified_portraits: Mapping[tuple[str, str], tuple[int, int]] | None = None,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, str]]:
    """Compile both audiences and decisions from the same immutable input snapshot."""
    records = sorted(records, key=lambda r: r["id"])
    effective = effective_visibility(records, inputs.build_year)
    return (
        _compile_publication(records, "public", effective, inputs, profile, verified_portraits),
        _compile_publication(records, "family", effective, inputs, profile, verified_portraits),
        effective,
    )


def review_story_metadata(
    corpus: Path, *, inputs: PublicationInputs
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Build two non-serving documents for independent review without any asset access."""
    if inputs.profile != "private-metadata":
        raise ValueError("story metadata review requires private-metadata inputs")
    _, records = validate_corpus(corpus, inputs)
    records.sort(key=lambda r: r["id"])
    effective = effective_visibility(records, inputs.build_year)

    def review(audience: str) -> dict[str, Any]:
        # Derive coverage before figure selection: losing even one required
        # dependency must fail review, including for otherwise valid text.
        expected = {
            r["id"]
            for r in records
            if "story" in r
            and not r["retired"]
            and VISIBILITY_RANK[effective[r["id"]]] >= VISIBILITY_RANK[audience]
        }
        document = _compile_publication(
            records, audience, effective, inputs, STORIES, None, metadata_only=True
        )
        if {r["id"] for r in document["narratives"] if "story" in r} != expected:
            raise ValueError("incomplete or unexpected story metadata coverage")
        return document

    public, family = review("public"), review("family")
    # Match exact labels and array positions before removing delivery fields.
    inputs.name_policy.assert_all_used(public, family)
    for audience, document in (("public", public), ("family", family)):
        referenced = metadata_portrait_references(document)
        document["assets"] = [
            asset
            for asset in document["assets"]
            if "portrait_attribution" not in asset or asset["id"] in referenced
        ]
        for page in document["citations"]:
            if "locations" in page:
                page["locations"] = [
                    loc for loc in page["locations"] if loc["kind"] != "hosted_copy"
                ]
        for person in document["people"]:
            if "profile_photo" in person:
                del person["profile_photo"]
                del person["profile_citations"]["profile_photo"]
                if not person["profile_citations"]:
                    del person["profile_citations"]
        validate_story_metadata(document, audience)
    return public, family


def _compile_publication(
    records: list[dict[str, Any]],
    audience: str,
    effective: dict[str, str],
    inputs: PublicationInputs,
    profile: str,
    verified_portraits: Mapping[tuple[str, str], tuple[int, int]] | None,
    *,
    metadata_only: bool = False,
) -> dict[str, Any]:
    name_policy = inputs.name_policy
    if audience not in {"public", "family"}:
        raise ValueError("audience must be public or family")
    threshold = VISIBILITY_RANK[audience]
    visible = {
        r["id"]: r
        for r in records
        if VISIBILITY_RANK[effective[r["id"]]] >= threshold
        and not r["retired"]
        and r["type"] not in {"consent", "research_question"}
    }
    if profile not in PROFILES:
        raise ValueError("unsupported projection profile")
    superseded = superseded_ids(records)
    stories = [visible.pop(rid) for rid, r in list(visible.items()) if "story" in r]
    # Preserve audience-eligible pages before profile evidence is pruned. An
    # unselected photo claim does not revoke an ordinary page's independent use.
    page_records = (
        {rid: r for rid, r in visible.items() if r["type"] in {"source", "citation"}}
        if stories and profile == STORIES
        else {}
    )
    permitted = permitted_photos(records, visible, audience, superseded, inputs.build_year)
    verified = verified_portraits or {}
    photos = (
        permitted
        if metadata_only
        else {aid: r for aid, r in permitted.items() if (aid, r["sha256"]) in verified}
    )
    fields = select_fields(
        records, visible, photos, profile, superseded, verified, metadata_only=metadata_only
    )
    # Fixed point: dropping an endpoint can invalidate another endpoint or narrative.
    while True:
        remove = {
            rid for rid, r in visible.items() if any(ref not in visible for ref in content_refs(r))
        }
        if not remove:
            break
        for rid in remove:
            del visible[rid]
    # Surviving personas retain their citations, and citations and assets retain
    # their sources. Removing unused evidence cannot break another content edge.
    prune_profile_evidence(records, visible, fields)
    # Add a story, its ordinary pages and its derivatives together. No speculative
    # evidence enters the output, and explicitly profile-only pages keep their scope.
    if profile == STORIES:
        for story in stories:
            if audience == "public" and not story["assertions"] and not story["story"]["figures"]:
                story = {**story, "subjects": [p for p in story["subjects"] if p in visible]}
            pages = {}
            for cid in sorted(story_references(story)):
                if not cid.startswith("cit_") or cid in visible:
                    continue
                page = page_records.get(cid)
                if page and not page.get("profile_only") and page["source_id"] in page_records:
                    pages[cid] = page
                    pages[page["source_id"]] = page_records[page["source_id"]]
            if eligible_story(story, ChainMap(visible, pages), photos, audience):
                visible.update(pages)
                visible[story["id"]] = story
                for figure in story["story"]["figures"]:
                    aid = figure["asset_id"]
                    visible[aid] = photos[aid]
    reverse_supersession: dict[str, list[str]] = {}
    conflict_members: dict[str, list[str]] = {}
    for r in visible.values():
        if r.get("supersedes"):
            reverse_supersession.setdefault(r["supersedes"], []).append(r["id"])
        if r.get("conflict_group") and (r["status"] != "accepted" or r["id"] in superseded):
            conflict_members.setdefault(r["conflict_group"], []).append(r["id"])
    # Group only visible alternatives/history. Canonical labels can contain names,
    # and a singleton group could reveal a hidden counterpart. Neither is copied.
    conflict_groups = {
        rid: "cfg_" + hashlib.sha256(canonical_bytes(sorted(members))).hexdigest()
        for members in conflict_members.values()
        if len(members) > 1
        for rid in members
    }
    output: dict[str, Any] = {
        "schema_version": 1,
        "audience": audience,
        "people": [],
        "personas": [],
        "assertions": [],
        "history": [],
        "alternatives": [],
        "places": [],
        "narratives": [],
        "assets": [],
        "sources": [],
        "citations": [],
    }
    for r in visible.values():
        kind = r["type"]
        item: dict[str, Any] = {"id": r["id"]}
        if kind == "assertion":
            item.update(
                {k: r[k] for k in ("assertion_type", "subject_id", "value", "status", "origin")}
            )
            if r.get("grade"):
                item["grade"] = r["grade"]
            evidence = [e for e in r["evidence"] if e["citation_id"] in visible]
            if evidence:
                item["evidence"] = evidence
            # Research reasoning/dependencies may quote restricted evidence: never copy.
            newer = reverse_supersession.get(r["id"], [])
            if newer:
                item["superseded_by"] = newer
            destination = (
                "history"
                if r["id"] in superseded or r["status"] in {"rejected", "corrected"}
                else "assertions"
                if r["status"] == "accepted"
                else "alternatives"
            )
            if r["id"] in conflict_groups:
                item["conflict_group"] = conflict_groups[r["id"]]
        elif kind == "person":
            item.update(fields.get(r["id"], {}))
            destination = "people"
        elif kind == "persona":
            item.update({k: r[k] for k in ("raw_name", "role", "citation_id")})
            destination = "personas"
        elif kind == "place":
            item["label"] = r["label"]
            destination = "places"
        elif kind == "narrative":
            item.update({k: r[k] for k in ("title", "body", "subjects", "assertions")})
            if "story" in r:
                item["story"] = {
                    k: r["story"][k] for k in ("byline", "date_label", "edition", "figures")
                }
            destination = "narratives"
        elif kind == "asset":
            item.update({k: r[k] for k in ("label", "media_type", "source_id")})
            item["bytes_available"] = not metadata_only and r["redistribution"] == "permitted"
            # No archive paths or hashes for unavailable bytes.
            if item["bytes_available"]:
                item["sha256"] = r["sha256"]
            if "portrait" in r:
                item["portrait_attribution"] = r["portrait"]["attribution"]
            destination = "assets"
        elif kind == "source":
            item.update({k: r[k] for k in ("title", "source_kind")})
            if (
                "reader_description" in r
                and VISIBILITY_RANK[r.get("reader_description_visibility", r["visibility"])]
                >= threshold
            ):
                item["reader_description"] = r["reader_description"]
            destination = "sources"
        elif kind == "citation":
            item.update({k: r[k] for k in ("source_id", "locator", "inspection")})
            if VISIBILITY_RANK[r["transcription_visibility"]] >= threshold:
                item["transcription"] = r["transcription"]
            if "locations" in r:
                item["locations"] = [
                    dict(location)
                    for location in r["locations"]
                    if location["kind"] != "hosted_copy"
                    or (
                        location["asset_id"] in visible
                        and visible[location["asset_id"]].get("redistribution") == "permitted"
                        and visible[location["asset_id"]].get("source_id") == r["source_id"]
                    )
                ]
            destination = "citations"
        else:
            continue
        output[destination].append(item)
    # Select once after audience closure and current/history classification. Reference
    # the existing scanned name field instead of duplicating names (and exemptions).
    names_by_subject: dict[str, list[dict[str, Any]]] = {}
    for assertion in output["assertions"]:
        if assertion["assertion_type"] == "person.name":
            names_by_subject.setdefault(assertion["subject_id"], []).append(assertion)
    for person in output["people"]:
        selected = select_name(names_by_subject.get(person["id"], []))
        if selected:
            person["display_name_assertion_id"] = selected["id"]
    classify_people(output, roots=inputs.family_roots)
    annotate_indicators(output, records, inputs=inputs)
    # Scan both declared restrictions and effective restrictions (living/consent,
    # retirement, graph closure). No exception may exempt an opaque record ID.
    forbidden_ids = {r["id"] for r in records if r["id"] not in visible}
    forbidden_names: set[str] = set()
    for r in records:
        if r["type"] == "persona" and r["id"] not in visible and r["raw_name"]:
            forbidden_names.add(r["raw_name"])
        if r.get("assertion_type") == "person.name" and (
            r["id"] not in visible or r["subject_id"] not in visible
        ):
            forbidden_names.update(
                x for k, x in r["value"].items() if k in {"raw", "normalized"} and x
            )
    if profile != BASELINE:
        output["projection_profile"] = profile
        output["required_capabilities"] = list(PROFILES[profile])
    if metadata_only:
        output["verification"] = "metadata"
    assert_no_text_leaks(output, forbidden_ids)
    (name_policy or NamePolicy()).scan(output, forbidden_names)
    if finding := tracker_finding(output):
        reason, path = finding
        raise ValueError(f"{reason} in {audience} reader output at {path}")
    return output


def assert_no_text_leaks(document: dict[str, Any], forbidden: set[str]) -> None:
    """Scan decoded text, including labels, Markdown, metadata and future UI keys."""

    text = fold(json.dumps(document, ensure_ascii=False, sort_keys=True))
    leaked = sorted(name for name in forbidden if name and fold(name) in text)
    if leaked:
        raise ValueError(f"publication text leak: {', '.join(leaked)}")
