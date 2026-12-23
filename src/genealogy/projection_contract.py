"""Versioned serving documents. The private acceptance boundary supplies the expected pins."""

from __future__ import annotations

import hashlib
import json
import re
from functools import cache
from importlib.resources import files
from typing import Any

from jsonschema import Draft202012Validator, FormatChecker
from referencing import Registry, Resource
from referencing.jsonschema import DRAFT202012

from .model import canonical_bytes
from .publication_inputs import strict_json
from .stories import story_references

BASELINE = "baseline-v1"
ENHANCED = "profile-v1"
STORIES = "stories-v1"
PROFILES = {
    BASELINE: (),
    ENHANCED: ("favorite-color", "profile-photo"),
    STORIES: ("favorite-color", "profile-photo", "illustrated-stories"),
}
RELEASED_BASELINE = "bff431ac4bba664f2e2b7250c995150fbca4d153"
FEATURES = {"person.favorite_color", "person.photo"}
COLLECTIONS = (
    "people",
    "personas",
    "assertions",
    "history",
    "alternatives",
    "places",
    "narratives",
    "assets",
    "sources",
    "citations",
)
SCHEMAS = ("entity", "assertion-values", "projection")


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


@cache
def schema_bytes(name: str) -> bytes:
    return files("genealogy").joinpath("schemas", name + ".schema.json").read_bytes()


def contract_digest() -> str:
    return digest(canonical_bytes({name: digest(schema_bytes(name)) for name in SCHEMAS}))


@cache
def output_validator() -> Draft202012Validator:
    registry: Registry[Any] = Registry()
    for name in SCHEMAS:
        resource = Resource.from_contents(
            json.loads(schema_bytes(name)), default_specification=DRAFT202012
        )
        registry = registry.with_resource("urn:genealogy:" + name, resource)
    return Draft202012Validator(
        json.loads(schema_bytes("projection")), registry=registry, format_checker=FormatChecker()
    )


def validate_output(doc: dict[str, Any], audience: str, profile: str) -> None:
    _validate_graph(doc, audience, profile, metadata_only=False)


def metadata_portrait_references(doc: dict[str, Any]) -> set[str]:
    """Only figure and interpretation references survive profile and delivery redaction."""
    return {
        figure["asset_id"]
        for row in doc["narratives"]
        for figure in row.get("story", {}).get("figures", [])
    } | {
        claim["subject_id"]
        for collection in ("assertions", "alternatives", "history")
        for claim in doc[collection]
        if claim["assertion_type"] == "source.interpretation"
        and claim["subject_id"].startswith("ast_")
    }


def validate_story_metadata(doc: dict[str, Any], audience: str) -> None:
    """Review documents are deliberately incompatible with the serving envelope."""
    if doc.get("verification") != "metadata":
        raise ValueError("expected a story metadata review")
    graph = {k: v for k, v in doc.items() if k != "verification"}
    _validate_graph(graph, audience, STORIES, metadata_only=True)
    if any(asset["bytes_available"] for asset in graph["assets"]) or any(
        loc["kind"] == "hosted_copy"
        for citation in graph["citations"]
        for loc in citation.get("locations", [])
    ):
        raise ValueError("asset delivery in story metadata review")
    referenced = metadata_portrait_references(graph)
    if any(
        "portrait_attribution" in asset and asset["id"] not in referenced
        for asset in graph["assets"]
    ):
        raise ValueError("unreferenced portrait in story metadata review")


def _validate_graph(
    doc: dict[str, Any], audience: str, profile: str, *, metadata_only: bool
) -> None:
    if (
        type(doc.get("schema_version")) is not int
        or profile not in PROFILES
        or doc.get("audience") != audience
    ):
        raise ValueError("unsupported projection target")
    if profile != BASELINE:
        if doc.get("projection_profile") != profile or doc.get("required_capabilities") != list(
            PROFILES[profile]
        ):
            raise ValueError("projection capability mismatch")
    elif "projection_profile" in doc or "required_capabilities" in doc:
        raise ValueError("baseline envelope mismatch")
    if next(output_validator().iter_errors(doc), None) is not None:
        raise ValueError("invalid projection row or envelope")
    by_id = {row["id"]: row for category in COLLECTIONS for row in doc[category]}
    if len(by_id) != sum(len(doc[c]) for c in COLLECTIONS):
        raise ValueError("duplicate serving identity")
    for category in COLLECTIONS:
        for row in doc[category]:
            refs = [
                row[k]
                for k in ("source_id", "subject_id", "citation_id", "display_name_assertion_id")
                if k in row
            ]
            refs.extend(v for k, v in row.get("value", {}).items() if k.endswith("_id"))
            for k in ("subjects", "assertions", "superseded_by"):
                refs.extend(row.get(k, []))
            refs.extend(e["citation_id"] for e in row.get("evidence", []))
            refs.extend(loc["asset_id"] for loc in row.get("locations", []) if "asset_id" in loc)
            for indicator in row.get("indicators", []):
                refs.extend(indicator["assertion_ids"])
            if "story" in row:
                if profile != STORIES:
                    raise ValueError("story in incompatible projection")
                refs.extend(story_references(row))
                for fig in row["story"]["figures"]:
                    asset = by_id.get(fig["asset_id"], {})
                    citation = by_id.get(fig["citation_id"], {})
                    if (
                        (not metadata_only and not asset.get("bytes_available"))
                        or not asset.get("portrait_attribution")
                        or asset.get("source_id") != citation.get("source_id")
                    ):
                        raise ValueError("invalid story photograph")
            if any(ref not in by_id for ref in refs):
                raise ValueError("unclosed projection reference")
            selected = row.get("display_name_assertion_id")
            if selected and (
                by_id[selected].get("assertion_type") != "person.name"
                or by_id[selected]["subject_id"] != row["id"]
                or by_id[selected]["status"] != "accepted"
            ):
                raise ValueError("invalid display-name reference")
            if "portrait_attribution" in row and (
                (not metadata_only and not row["bytes_available"])
                or row["media_type"] != "image/png"
            ):
                raise ValueError("invalid portrait asset")
            if row.get("assertion_type") in FEATURES:
                raise ValueError("private display assertion in serving graph")
            if (
                profile == BASELINE
                and {"favorite_color", "profile_photo", "portrait_attribution"} & row.keys()
            ):
                raise ValueError("feature in baseline projection")
            for field, citations in row.get("profile_citations", {}).items():
                if (
                    profile == BASELINE
                    or field not in row
                    or any(cid not in by_id or "source_id" not in by_id[cid] for cid in citations)
                ):
                    raise ValueError("invalid profile citation")
            if "profile_photo" in row:
                target = by_id.get(row["profile_photo"]["asset_id"], {})
                if not target.get("bytes_available") or not target.get("portrait_attribution"):
                    raise ValueError("unavailable portrait")


def descriptor(
    public: dict[str, Any],
    family: dict[str, Any],
    profile: str,
    target_runtime: str,
    inputs_digest: str,
) -> dict[str, Any]:
    if profile not in PROFILES or not re.fullmatch("[0-9a-f]{40}", target_runtime):
        raise ValueError("unsupported projection target")
    if target_runtime == RELEASED_BASELINE and profile != BASELINE:
        raise ValueError("released reader only supports baseline-v1")
    for audience, doc in (("public", public), ("family", family)):
        validate_output(doc, audience, profile)
    return {
        "version": 1,
        "contract_sha256": contract_digest(),
        "projection_profile": profile,
        "required_capabilities": list(PROFILES[profile]),
        "target_runtime": target_runtime,
        "publication_inputs_digest": inputs_digest,
        "documents": {
            "public": digest(canonical_bytes(public)),
            "family": digest(canonical_bytes(family)),
        },
    }


def verify_descriptor(raw: bytes, expected_digest: str, expected: dict[str, Any]) -> None:
    if (
        digest(raw) != expected_digest
        or raw != canonical_bytes(expected)
        or strict_json(raw) != expected
    ):
        raise ValueError("projection descriptor does not match accepted target and documents")


def assertion_subjects(record: dict[str, Any]) -> list[tuple[str, str]]:
    typ, value = record["assertion_type"], record["value"]
    if typ == "relationship.parent_child":
        return [("child", value["child_id"]), ("parent", value["parent_id"])]
    result = [("subject", record["subject_id"])]
    if "other_id" in value:
        result.append(("other", value["other_id"]))
    return result


def projection_subjects(doc: dict[str, Any]) -> list[tuple[str, str, str]]:
    return [
        (row["id"], role, ref)
        for category in ("assertions", "alternatives", "history")
        for row in doc[category]
        for role, ref in assertion_subjects(row)
    ]


def verify_serving(
    store: Any, raw: bytes, expected_digest: str, profile: str, runtime: str, inputs_digest: str
) -> dict[str, str]:
    """Measure both least-privileged reader views against the sealed descriptor."""
    from psycopg import sql

    docs = []
    tokens = {}
    for audience in ("public", "family"):
        with store.open(audience) as repo:
            rows = repo.connection.execute(
                sql.SQL("SELECT document FROM publication.{}").format(
                    sql.Identifier(audience + "_document")
                )
            ).fetchmany(2)
            if len(rows) != 1:
                raise ValueError("expected exactly one serving document")
            doc = rows[0][0]
            validate_output(doc, audience, profile)
            observed = repo.connection.execute(
                sql.SQL(
                    'SELECT id,category,document FROM {}.entity ORDER BY id COLLATE "C", category COLLATE "C"'
                ).format(repo.schema)
            ).fetchall()
            expected = sorted(
                ((row["id"], category, row) for category in COLLECTIONS for row in doc[category]),
                key=lambda entry: entry[:2],
            )
            if observed != expected:
                raise ValueError("serving rows differ from projection")
            links = repo.connection.execute(
                sql.SQL(
                    "SELECT assertion_id,role,ref_id FROM {}.assertion_subject "
                    'ORDER BY assertion_id COLLATE "C", role COLLATE "C", ref_id COLLATE "C"'
                ).format(repo.schema)
            ).fetchall()
            if links != sorted(projection_subjects(doc)):
                raise ValueError("serving subject links differ from projection")
            docs.append(doc)
            tokens[audience] = repo.listing_token()
    verify_descriptor(
        raw, expected_digest, descriptor(docs[0], docs[1], profile, runtime, inputs_digest)
    )
    return tokens
