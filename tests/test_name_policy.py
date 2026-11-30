"""Exact name exceptions using only invented workshop records and text."""

import argparse
import copy
import json
import subprocess
import sys
from dataclasses import replace

import pytest
from browser_scenarios.records import identifier
from check_synthetic_browser import materialize

from genealogy.input_options import load_publication_inputs
from genealogy.model import PREFIXES, canonical_bytes, write_record
from genealogy.name_policy import NameOccurrence, NamePolicy
from genealogy.publication import assert_no_text_leaks, compile_publication
from genealogy.validation import CorpusValidator

NAME = "Velmora"
TEXT = "Historical Velmora"
PLACE = identifier("place", 700, historical=True)
HIDDEN = identifier("persona", 700, historical=True)


def policy_document(audience="public"):
    return {
        "version": 1,
        "occurrences": [
            {
                "audience": audience,
                "collection": "places",
                "record_id": PLACE,
                "path": ["label"],
                "value": TEXT,
                "names": [NAME],
            }
        ],
    }


def publication(audience="public"):
    return {"audience": audience, "places": [{"id": PLACE, "label": TEXT}]}


@pytest.fixture
def workshop(tmp_path):
    """Reuse the public fixture builder; add a withheld invented name collision."""
    path = materialize(tmp_path, historical=True)
    inputs = load_publication_inputs(argparse.Namespace(inputs=path))
    corpus = tmp_path / "corpus"
    write_record(
        corpus,
        dict(
            schema_version=1,
            type="persona",
            id=HIDDEN,
            visibility="withheld",
            retired=False,
            raw_name=NAME,
            role="subject",
            citation_id=identifier("citation", 1, historical=True),
        ),
    )
    write_record(
        corpus,
        dict(
            schema_version=1,
            type="place",
            id=PLACE,
            visibility="public",
            retired=False,
            label=TEXT,
        ),
    )
    return corpus, inputs, path


@pytest.mark.parametrize(
    "mutation",
    [
        "audience",
        "collection",
        "record",
        "field",
        "append",
        "unicode",
        "extra",
        "duplicate",
        "key",
        "metadata",
    ],
)
def test_only_reviewed_occurrence_can_pass(mutation):
    policy = NamePolicy.from_document(policy_document())
    doc = publication()
    assert policy.scan(doc, {NAME}) == {policy.occurrences[0].selector}
    item = doc["places"][0]
    if mutation == "audience":
        doc["audience"] = "family"
    elif mutation == "collection":
        doc["sources"] = doc.pop("places")
    elif mutation == "record":
        item["id"] = identifier("place", 701, historical=True)
    elif mutation == "field":
        item["title"] = item.pop("label")
    elif mutation == "append":
        item["label"] += " has unreviewed context"
    elif mutation == "unicode":
        item["label"] = "Historical Ｖｅｌｍｏｒａ"
    elif mutation == "extra":
        item["label"] += "; " + NAME
    elif mutation == "duplicate":
        doc["places"].append(copy.deepcopy(item))
    elif mutation == "key":
        item[NAME] = "innocent value"
    else:
        doc["metadata"] = NAME
    with pytest.raises(ValueError, match="publication text leak"):
        policy.scan(doc, {NAME})


@pytest.mark.parametrize(
    "field,value",
    [
        pytest.param("audience", "*", id="audience-wildcard"),
        pytest.param("audience", [], id="audience-list"),
        pytest.param("collection", "*", id="collection-wildcard"),
        pytest.param("record_id", "*", id="record-wildcard"),
        pytest.param("path", [], id="path-empty"),
        pytest.param("path", ["*"], id="path-wildcard"),
        pytest.param("path", ["label", True], id="path-boolean"),
        pytest.param("path", ["label", -1], id="path-negative"),
        pytest.param("path", ["label", {}], id="path-object"),
        pytest.param("value", None, id="value-null"),
        pytest.param("names", [], id="names-empty"),
        pytest.param("names", [None], id="name-null"),
        pytest.param("names", [" "], id="name-blank"),
        pytest.param("names", [" " + NAME], id="name-untrimmed"),
        pytest.param("names", [NAME, "Ｖｅｌｍｏｒａ"], id="names-normalized-duplicate"),
        pytest.param("names", ["Unrelated Token"], id="name-absent-from-value"),
        *[
            pytest.param("names", [prefix + "_hidden"], id="hidden-id-" + prefix)
            for prefix in PREFIXES.values()
        ],
    ],
)
def test_malformed_or_broad_policy_fails(field, value):
    doc = policy_document()
    doc["occurrences"][0][field] = value
    with pytest.raises(ValueError, match="name policy"):
        NamePolicy.from_document(doc)


def test_policy_version_rejects_boolean():
    document = policy_document()
    document["version"] = True
    with pytest.raises(ValueError, match="name policy"):
        NamePolicy.from_document(document)


def test_duplicate_selectors_and_json_keys_fail(tmp_path):
    doc = policy_document()
    doc["occurrences"].append(copy.deepcopy(doc["occurrences"][0]))
    with pytest.raises(ValueError, match="name policy"):
        NamePolicy.from_document(doc)
    path = tmp_path / "policy.json"
    path.write_text('{"version":1,"version":1,"occurrences":[]}')
    with pytest.raises(ValueError):
        NamePolicy.load(path)


def test_hidden_ids_cannot_be_exempted_even_by_in_memory_policy(workshop):
    corpus, inputs, _ = workshop
    path = corpus / "place" / (PLACE + ".json")
    row = json.loads(path.read_text())
    row["label"] = HIDDEN
    write_record(corpus, row)
    records = CorpusValidator().validate(corpus)
    policy = NamePolicy((NameOccurrence("public", "places", PLACE, ("label",), HIDDEN, (HIDDEN,)),))
    # PublicationInputs rejects the forged policy before compilation begins.
    with pytest.raises(ValueError, match="name policy"):
        compile_publication(
            records,
            "public",
            inputs=replace(inputs, name_policy_bytes=canonical_bytes(policy.document())),
        )
    # An unchecked in-memory policy can exempt a string, but never the separate ID scan.
    document = {"audience": "public", "places": [{"id": PLACE, "label": HIDDEN}]}
    assert policy.scan(document, {HIDDEN}) == {policy.occurrences[0].selector}
    with pytest.raises(ValueError, match="publication text leak"):
        assert_no_text_leaks(document, {HIDDEN})


def test_policy_generation_binding_ignores_order_but_includes_all_fields():
    doc = policy_document()
    row = copy.deepcopy(doc["occurrences"][0])
    row["audience"] = "family"
    doc["occurrences"].append(row)
    original = NamePolicy.from_document(doc).document()
    doc["occurrences"].reverse()
    assert NamePolicy.from_document(doc).document() == original
    doc["occurrences"][0]["value"] += " reviewed context"
    assert NamePolicy.from_document(doc).document() != original


def test_cli_rejects_legacy_global_allowlist(workshop, tmp_path):
    corpus, _, input_path = workshop
    legacy = tmp_path / "legacy.json"
    legacy.write_text(json.dumps([NAME]))
    options = json.loads(input_path.read_text())
    options["name_policy"] = str(legacy)
    input_path.write_bytes(canonical_bytes(options))
    assets = tmp_path / "assets"
    assets.mkdir()
    output = tmp_path / "out.json"
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "genealogy.cli",
            "compile",
            str(corpus),
            str(output),
            "--audience",
            "public",
            "--asset-root",
            str(assets),
            "--inputs",
            str(input_path),
        ],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 2 and "name policy" in result.stderr
    assert not output.exists()


def test_full_usage_spans_audiences_and_rejects_dormant_rows():
    document = policy_document()
    document["occurrences"].extend(policy_document("family")["occurrences"])
    policy = NamePolicy.from_document(document)
    public, family = publication(), publication("family")
    assert len(policy.scan(public, {NAME})) == 1
    with pytest.raises(ValueError, match="unused name policy occurrences: 1"):
        policy.assert_all_used(public)
    policy.assert_all_used(public, family)
    family["places"][0]["label"] = "No colliding name"
    with pytest.raises(ValueError, match="unused name policy occurrences: 1"):
        policy.assert_all_used(public, family)


def test_policy_rejects_collection_prefix_mismatch():
    document = policy_document()
    document["occurrences"][0]["record_id"] = identifier("person", 700, historical=True)
    with pytest.raises(ValueError, match="name policy"):
        NamePolicy.from_document(document)


@pytest.mark.parametrize("audience", ["public", "family"])
def test_compiler_applies_only_the_reviewed_audience_exception(workshop, audience):
    corpus, inputs, _ = workshop
    records = CorpusValidator().validate(corpus)
    with pytest.raises(ValueError, match="publication text leak"):
        compile_publication(records, audience, inputs=inputs)
    inputs = replace(inputs, name_policy_bytes=canonical_bytes(policy_document(audience)))
    document = compile_publication(records, audience, inputs=inputs)
    assert document["places"] == [{"id": PLACE, "label": TEXT}]
    assert HIDDEN not in json.dumps(document)
    inputs.name_policy.assert_all_used(document)
    other = "family" if audience == "public" else "public"
    with pytest.raises(ValueError, match="publication text leak"):
        compile_publication(records, other, inputs=inputs)


@pytest.mark.parametrize("prefix", PREFIXES.values())
def test_hidden_id_prefix_is_rejected_even_when_present_in_value(prefix):
    document = policy_document()
    row = document["occurrences"][0]
    row["value"] = prefix + "_hidden"
    row["names"] = [row["value"]]
    with pytest.raises(ValueError, match="name policy"):
        NamePolicy.from_document(document)


def test_hidden_id_prefix_rejection_normalizes_unicode_and_case():
    document = policy_document()
    row = document["occurrences"][0]
    row["value"] = "ＰＳＮ_hidden"
    row["names"] = [row["value"]]
    with pytest.raises(ValueError, match="name policy"):
        NamePolicy.from_document(document)


@pytest.mark.parametrize("audience", ["public", "family"])
def test_compiler_rejects_hidden_id_in_visible_text(workshop, audience):
    corpus, inputs, _ = workshop
    path = corpus / "place" / (PLACE + ".json")
    row = json.loads(path.read_text())
    row["label"] = "See " + HIDDEN
    write_record(corpus, row)
    records = CorpusValidator().validate(corpus)
    # No name exception: only the compiler's unconditional ID scan can reject this.
    with pytest.raises(ValueError, match="publication text leak: " + HIDDEN):
        compile_publication(records, audience, inputs=inputs)
