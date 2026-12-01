"""Exercise publication snapshots with the public synthetic input documents."""

import copy
import hashlib
import json
from dataclasses import FrozenInstanceError, replace
from pathlib import Path
from unittest.mock import Mock

import pytest

from genealogy.classification import classify_people
from genealogy.indicators import annotate_indicators, name_rules
from genealogy.publication import compile_publication, compile_publications
from genealogy.publication_inputs import (
    COMPONENTS,
    MAX_INPUT_BYTES,
    PublicationInputs,
    canonical_manifest,
    publication_inputs_digest,
    read_input,
    strict_json,
)

FIXTURES = Path(__file__).parent / "fixtures/publication-inputs"
PERSON = "per_00000000-0000-7000-8000-000000000001"
HIDDEN = "per_00000000-0000-7000-8000-000000000002"
CITATION = "cit_00000000-0000-7000-8000-000000000003"


def encoded(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode()


@pytest.fixture
def inputs():
    return PublicationInputs.from_files(
        build_year=2026,
        profile="synthetic",
        **{key: FIXTURES / (key.replace("_", "-") + ".json") for key in COMPONENTS},
    )


def changed(inputs, component, document):
    return replace(inputs, **{component + "_bytes": encoded(document)})


def test_composite_digest_golden_vector_and_key_order():
    manifest = {
        "schema_version": 1,
        "build_year": 2026,
        **{key + "_sha256": str(index) * 64 for index, key in enumerate(COMPONENTS)},
    }
    # Fixed wire bytes independent of the implementation's serializer.
    raw = (
        b'{"build_year":2026,"family_roots_sha256":"'
        + b"1" * 64
        + b'","historical_name_rules_sha256":"'
        + b"2" * 64
        + b'","name_policy_sha256":"'
        + b"0" * 64
        + b'","reviewed_name_contexts_sha256":"'
        + b"3" * 64
        + b'","schema_version":1}'
    )
    assert canonical_manifest(manifest) == raw
    assert (
        publication_inputs_digest(manifest)
        == hashlib.sha256(b"genealogy-publication-inputs/v1\0" + raw).hexdigest()
    )
    assert publication_inputs_digest(
        dict(reversed(list(manifest.items())))
    ) == publication_inputs_digest(manifest)
    assert publication_inputs_digest(manifest) != hashlib.sha256(raw).hexdigest()


@pytest.mark.parametrize("component", COMPONENTS)
def test_every_exact_component_byte_identity_is_bound(inputs, component):
    modified = replace(
        inputs, **{component + "_bytes": getattr(inputs, component + "_bytes") + b"\n"}
    )
    assert (
        modified.manifest[component + "_sha256"]
        == hashlib.sha256(getattr(modified, component + "_bytes")).hexdigest()
    )
    assert modified.digest != inputs.digest
    assert modified.manifest[component + "_sha256"] != inputs.manifest[component + "_sha256"]
    assert compile_publications([], inputs=modified) == compile_publications([], inputs=inputs)


def test_year_changes_identity_and_metadata_is_detached(inputs):
    assert replace(inputs, build_year=2027).digest != inputs.digest
    metadata = inputs.metadata()
    assert metadata["profile"] == "synthetic"
    assert metadata["accepted_empty"] is False
    metadata["publication_inputs"]["build_year"] = 1
    assert inputs.build_year == 2026 and inputs.manifest["build_year"] == 2026
    assert "publication_inputs_digest" not in compile_publication([], "public", inputs=inputs)


@pytest.mark.parametrize("year", [True, 2026.0, "2026", 0, 10000, None])
def test_invalid_year_rejected(inputs, year):
    with pytest.raises(ValueError):
        replace(inputs, build_year=year)


@pytest.mark.parametrize(
    "change",
    [
        {"schema_version": 2},
        {"schema_version": True},
        {"extra": 1},
        {"name_policy_sha256": "A" * 64},
        {"family_roots_sha256": "0" * 63},
        pytest.param({"build_year": 2026.0}, id="float-year"),
        pytest.param({"schema_version": 1.0}, id="float-version"),
    ],
)
def test_invalid_identity_manifest_rejected(inputs, change):
    with pytest.raises(ValueError):
        publication_inputs_digest({**inputs.manifest, **change})


@pytest.mark.parametrize(
    "raw",
    [
        b"",
        b" ",
        b"{",
        b"\xff",
        b'{"a":1,"a":2}',
        b'{"x":{"a":1,"a":2}}',
        b"NaN",
        b"Infinity",
        b"-Infinity",
        b"1e999",
        pytest.param(b"0" + b" " * MAX_INPUT_BYTES, id="over-byte-limit"),
    ],
)
def test_strict_json_rejects_malformed_ambiguous_and_unbounded_inputs(raw):
    with pytest.raises(ValueError):
        strict_json(raw)


@pytest.mark.parametrize("component", COMPONENTS)
@pytest.mark.parametrize("document", [{}, [], None, {"unexpected": "executable.py"}])
def test_components_reject_missing_or_wrong_schema(inputs, component, document):
    with pytest.raises(ValueError):
        changed(inputs, component, document)


@pytest.mark.parametrize("component", COMPONENTS)
def test_unknown_component_keys_rejected(inputs, component):
    doc = strict_json(getattr(inputs, component + "_bytes"))
    doc["unknown"] = "value"
    with pytest.raises(ValueError):
        changed(inputs, component, doc)


def test_recursive_immutability_and_owned_bytes(inputs):
    with pytest.raises(FrozenInstanceError):
        inputs.build_year = 2027
    with pytest.raises(TypeError):
        inputs.historical_name_rules["geography"]["US"][0] = "changed"
    with pytest.raises(TypeError):
        inputs.historical_name_rules["geography"]["qualification"] = "changed"
    with pytest.raises(AttributeError):
        inputs.family_roots.add(PERSON)
    with pytest.raises(ValueError):
        replace(inputs, family_roots_bytes=bytearray(inputs.family_roots_bytes))
    generic = name_rules()
    with pytest.raises(TypeError):
        generic["cohorts"]["1900"]["william"]["icon"] = "female"
    assert "reviewed_contexts" not in generic
    assert generic is not name_rules()


@pytest.mark.parametrize("profile", ["private-metadata", "private-bytes"])
def test_private_profiles_reject_unaccepted_empty_inputs(inputs, profile):
    with pytest.raises(ValueError, match="empty private"):
        replace(inputs, profile=profile)
    accepted = replace(inputs, profile=profile, accepted_empty_digest=inputs.digest)
    assert accepted.digest == inputs.digest
    assert accepted.metadata()["profile"] == profile
    assert accepted.metadata()["accepted_empty"] is True
    assert accepted.manifest == inputs.manifest
    with pytest.raises(ValueError, match="digest mismatch"):
        replace(accepted, build_year=2027)
    with pytest.raises(ValueError):
        replace(inputs, profile=profile, family_roots_bytes=b"")


@pytest.fixture
def complete_inputs(inputs):
    rules = strict_json(inputs.historical_name_rules_bytes)
    rules["cohorts"] = {
        "1900": {
            "zelvori": {"icon": "female", "count": 1000, "other_count": 0, "minimum_share": 0.99}
        }
    }
    rules["stable_historical_names"] = {
        "zelvori": {"icon": "female", "minimum_share": 0.99, "attestations_by_period": {"1800": 5}}
    }
    occurrence = {
        "audience": "public",
        "collection": "places",
        "record_id": "plc_00000000-0000-7000-8000-000000000004",
        "path": ["label"],
        "value": "Historical Zelvori",
        "names": ["Zelvori"],
    }
    context = {"region": "US", "basis": "Invented context", "subject_ids": [PERSON]}
    return replace(
        inputs,
        family_roots_bytes=encoded({"roots": [PERSON], "rationale": "Invented root"}),
        name_policy_bytes=encoded({"version": 1, "occurrences": [occurrence]}),
        reviewed_name_contexts_bytes=encoded({"version": 1, "contexts": {CITATION: context}}),
        historical_name_rules_bytes=encoded(rules),
    )


@pytest.mark.parametrize("profile", ["private-metadata", "private-bytes"])
@pytest.mark.parametrize(
    "component,field",
    [
        ("name_policy", "occurrences"),
        ("family_roots", "roots"),
        ("reviewed_name_contexts", "contexts"),
        ("historical_name_rules", "cohorts"),
        ("historical_name_rules", "stable_historical_names"),
    ],
)
def test_one_empty_field_requires_its_own_digest(complete_inputs, component, field, profile):
    full = replace(complete_inputs, profile=profile)
    document = strict_json(getattr(full, component + "_bytes"))
    assert document[field]
    document[field].clear()
    with pytest.raises(ValueError, match="empty private"):
        changed(full, component, document)

    partial = changed(complete_inputs, component, document)
    with pytest.raises(ValueError, match="digest mismatch"):
        replace(partial, profile=profile, accepted_empty_digest=full.digest)
    approved = replace(partial, profile=profile, accepted_empty_digest=partial.digest)
    assert approved.metadata()["accepted_empty"] is True


def test_parent_paths_to_valid_input_are_rejected(tmp_path):
    directory = tmp_path / "real"
    directory.mkdir()
    path = directory / "input.json"
    path.write_bytes(b"{}")
    assert read_input(path) == b"{}"
    alias = tmp_path / "alias"
    alias.symlink_to(directory, target_is_directory=True)
    for indirect in (directory / ".." / "real" / path.name, alias / path.name):
        assert indirect.read_bytes() == b"{}"
        with pytest.raises(ValueError, match="traverse symlinks or parents"):
            read_input(indirect)


def test_json_decoder_recursion_raises_value_error(monkeypatch):
    # The native decoder's nesting limit varies across Python versions.
    monkeypatch.setattr(json, "loads", Mock(side_effect=RecursionError))
    with pytest.raises(ValueError, match="invalid publication input JSON"):
        strict_json(b"[[]]")


def test_snapshot_manifest_is_read_only(inputs):
    with pytest.raises(TypeError):
        inputs.manifest["build_year"] = 2027


def test_missing_unreadable_symlink_executable_and_oversized_files(tmp_path):
    path = tmp_path / "input.json"
    with pytest.raises(ValueError, match="missing or unreadable"):
        read_input(path)
    path.write_bytes(b"{}")
    link = tmp_path / "link.json"
    link.symlink_to(path)
    with pytest.raises(ValueError, match="traverse symlinks or parents"):
        read_input(link)
    with pytest.raises(ValueError, match="non-executable regular file"):
        read_input(tmp_path)
    path.chmod(0o755)
    with pytest.raises(ValueError, match="non-executable regular file"):
        read_input(path)
    path.chmod(0o600)
    path.write_bytes(b"0" + b" " * MAX_INPUT_BYTES)
    with pytest.raises(ValueError, match="exceeds the size limit"):
        read_input(path)


def test_expected_digest_mismatch_and_source_changes_do_not_change_snapshot(inputs, tmp_path):
    paths = {}
    for component in COMPONENTS:
        paths[component] = tmp_path / (component + ".json")
        paths[component].write_bytes(getattr(inputs, component + "_bytes"))
    with pytest.raises(ValueError, match="digest mismatch"):
        PublicationInputs.from_files(
            build_year=2026, profile="synthetic", expected_digest="0" * 64, **paths
        )
    frozen = PublicationInputs.from_files(
        build_year=2026, profile="synthetic", expected_digest=inputs.digest, **paths
    )
    paths["family_roots"].write_bytes(b"{}")
    assert frozen.family_roots_bytes == inputs.family_roots_bytes
    assert frozen.digest == inputs.digest
    assert frozen.family_roots == frozenset()


def test_compiler_requires_explicit_inputs_and_roots():
    with pytest.raises(TypeError):
        compile_publication([], "public")
    with pytest.raises(TypeError):
        classify_people({})


def test_injected_roots_remain_audience_local(inputs):
    document = {"people": [{"id": PERSON}], "assertions": [], "alternatives": []}
    for roots, expected in [
        (frozenset({PERSON}), "tree"),
        (frozenset({HIDDEN}), "other"),
        (frozenset({PERSON, HIDDEN}), "tree"),
    ]:
        visible = copy.deepcopy(document)
        classify_people(visible, roots=roots)
        assert visible["people"][0]["family_scope"] == expected
        assert HIDDEN not in json.dumps(visible)


def test_alternating_rules_and_scoped_contexts_do_not_contaminate_datasets(inputs):
    rules = strict_json(inputs.historical_name_rules_bytes)
    rules["cohorts"] = {
        "1900": {
            "zelvori": {"icon": "female", "count": 1000, "other_count": 0, "minimum_share": 0.99}
        }
    }
    contextual = changed(inputs, "historical_name_rules", rules)
    contextual = changed(
        contextual,
        "reviewed_name_contexts",
        {
            "version": 1,
            "contexts": {
                CITATION: {"region": "US", "basis": "Invented scenario", "subject_ids": [PERSON]}
            },
        },
    )
    claims = [
        {
            "id": "birth",
            "subject_id": PERSON,
            "assertion_type": "person.birth",
            "value": {
                "date": {"normalized": "1900-01-01", "precision": "exact", "calendar": "gregorian"},
                "raw_place": "",
            },
        },
        {
            "id": "name",
            "subject_id": PERSON,
            "assertion_type": "person.name",
            "value": {"raw": "Zelvori Invented"},
        },
    ]
    for c in claims:
        c.update(
            status="accepted",
            evidence=[{"citation_id": CITATION, "stance": "supports", "explicitness": "explicit"}],
        )
    doc = {
        "people": [{"id": PERSON}],
        "assertions": claims,
        "sources": [{"id": "source", "source_kind": "original_record"}],
        "citations": [
            {"id": CITATION, "source_id": "source", "inspection": "original_image_inspected"}
        ],
    }
    out_of_scope = changed(
        contextual,
        "reviewed_name_contexts",
        {
            "version": 1,
            "contexts": {
                CITATION: {
                    "region": "US",
                    "basis": "Invented other person",
                    "subject_ids": [HIDDEN],
                }
            },
        },
    )
    for selected, expected in [
        (contextual, ["female"]),
        (inputs, []),
        (out_of_scope, []),
        (contextual, ["female"]),
    ]:
        output = copy.deepcopy(doc)
        annotate_indicators(output, claims, inputs=selected)
        found = [i for i in output["people"][0]["indicators"] if i["icon"] in {"male", "female"}]
        assert [i["icon"] for i in found] == expected
        assert all(i["basis"] == "inferred" for i in found)
        assert "Invented scenario" not in json.dumps(output)
    with pytest.raises(TypeError):
        contextual.reviewed_name_contexts[CITATION]["subject_ids"][0] = HIDDEN
