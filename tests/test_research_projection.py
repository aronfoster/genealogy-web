"""Exercise research-only additions against the installed producer and reader contract."""

import argparse
import json

import pytest
from browser_scenarios.records import identifier
from check_synthetic_browser import materialize

from genealogy.input_options import load_publication_inputs
from genealogy.model import canonical_bytes, write_record
from genealogy.projection_contract import PROFILES, validate_output
from genealogy.publication import compile_publications
from genealogy.validation import CorpusInvalid, CorpusValidator


@pytest.mark.parametrize("profile", sorted(PROFILES))
def test_restricted_source_and_transcription_leave_both_documents_identical(tmp_path, profile):
    inputs = load_publication_inputs(
        argparse.Namespace(inputs=materialize(tmp_path, historical=True))
    )
    corpus = tmp_path / "corpus"

    def documents():
        rows = CorpusValidator().validate(corpus)
        public, family, _ = compile_publications(rows, inputs=inputs, profile=profile)
        for doc in (public, family):
            validate_output(doc, doc["audience"], profile)
        return canonical_bytes(public), canonical_bytes(family)

    before = documents()
    common = dict(schema_version=1, retired=False, visibility="admin")
    source = identifier("source", 900, historical=True)
    citation = dict(
        **common,
        type="citation",
        id=identifier("citation", 900, historical=True),
        source_id=source,
        locator="Workshop ledger, sheet 8",
        inspection="original_image_inspected",
        transcription="An invented transcription for the workshop.",
        transcription_visibility="admin",
    )
    write_record(corpus, citation)
    with pytest.raises(CorpusInvalid) as caught:
        documents()
    assert [(v.rule_id, v.entity_id, v.referenced_id) for v in caught.value.violations] == [
        ("ref.dangling", citation["id"], source)
    ]
    write_record(
        corpus,
        dict(
            **common,
            type="source",
            id=source,
            title="Workshop ledger",
            source_kind="record_image",
            redistribution="restricted",
            rights_basis="unknown",
        ),
    )
    assert documents() == before

    # Attach the private citation to evidence readers already see in both audiences.
    public, family = (json.loads(doc)["assertions"] for doc in before)
    family_ids = {assertion["id"] for assertion in family if assertion.get("evidence")}
    assertion_id = next(
        assertion["id"]
        for assertion in public
        if assertion.get("evidence") and assertion["id"] in family_ids
    )
    assertion = json.loads((corpus / "assertion" / f"{assertion_id}.json").read_bytes())
    assertion["evidence"].append({**assertion["evidence"][0], "citation_id": citation["id"]})
    write_record(corpus, assertion)
    after = documents()
    assert after == before
    for doc in after:
        assert citation["id"].encode() not in doc
        assert b"Workshop ledger" not in doc
        assert citation["transcription"].encode() not in doc
