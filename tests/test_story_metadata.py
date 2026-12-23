"""Synthetic audience review without access to any image bytes."""

import copy
import json
from dataclasses import replace

import pytest
from browser_scenarios.records import identifier
from test_photo_policy import historical
from test_projection_contract import TARGET, outputs
from test_stories import approve, setup_story

from genealogy.input_options import validate_corpus
from genealogy.model import write_record
from genealogy.projection_contract import (
    STORIES,
    descriptor,
    validate_output,
    validate_story_metadata,
)
from genealogy.publication import compile_publications, review_story_metadata
from genealogy.stories import story_status
from genealogy.validation import CorpusInvalid


def metadata_inputs(inputs):
    return replace(inputs, profile="private-metadata", accepted_empty_digest=inputs.digest)


def add_text_story(corpus, row, asset):
    text = copy.deepcopy(row)
    text["id"] = identifier("narrative", 641, historical=True)
    text["body"] = text["body"].replace(f"[[{asset['id']}]]", "")
    text["story"]["figures"] = []
    approve(text, row["visibility"], corpus)
    write_record(corpus, text)
    return text


@pytest.mark.parametrize("audience", ["public", "family"])
def test_review_preserves_complete_story_graph_without_serving_images(tmp_path, audience):
    inputs, row, asset = setup_story(tmp_path, audience, keep_photo_claim=True)
    inputs = metadata_inputs(inputs)
    corpus = tmp_path / "corpus"
    historical(corpus, asset)
    approve(row, audience, corpus)
    write_record(corpus, row)
    text = add_text_story(corpus, row, asset)
    protected = replace(inputs, profile="private-bytes")
    full = outputs(tmp_path, protected, STORIES)
    descriptor(*full, STORIES, TARGET, protected.digest)
    (tmp_path / "assets" / asset["storage_key"]).unlink()
    validator, records = validate_corpus(corpus, inputs)
    assert asset["id"] in validator.unverified_assets and not validator.verified_portraits
    ordinary = compile_publications(records, inputs=inputs, profile=STORIES)[:2]
    reviews = review_story_metadata(corpus, inputs=inputs)
    for review, backed, serving in zip(reviews, full, ordinary, strict=True):
        assert review["verification"] == "metadata"
        assert review["narratives"] == backed["narratives"]
        assert row["id"] not in str(serving) and asset["id"] not in str(serving)
        assert "profile_photo" not in str(review) and "hosted_copy" not in str(review)
        assert all(not a["bytes_available"] and "sha256" not in a for a in review["assets"])
        with pytest.raises(ValueError, match="publication status"):
            story_status(records, review)
        if audience == "family" and review["audience"] == "public":
            assert row["id"] not in str(review) and asset["id"] not in str(review)
            continue
        stories = {r["id"]: r for r in review["narratives"] if "story" in r}
        assert set(stories) == {row["id"], text["id"]}
        assert stories[row["id"]]["body"] == row["body"]
        assert stories[row["id"]]["subjects"] == row["subjects"]
        assert stories[row["id"]]["story"]["figures"] == row["story"]["figures"]
        photo = next(a for a in review["assets"] if a["id"] == asset["id"])
        assert photo["portrait_attribution"] == asset["portrait"]["attribution"]
        assert "profile_photo" in str(backed)
        with pytest.raises(ValueError, match="invalid story photograph"):
            validate_output(
                {k: v for k, v in review.items() if k != "verification"},
                review["audience"],
                STORIES,
            )
    with pytest.raises(ValueError, match="invalid projection"):
        descriptor(*reviews, STORIES, TARGET, inputs.digest)
    with pytest.raises(ValueError, match="private-metadata"):
        review_story_metadata(corpus, inputs=protected)
    with pytest.raises(ValueError, match="explicit asset directory"):
        validate_corpus(corpus, protected)
    with pytest.raises(CorpusInvalid, match="asset.hash_mismatch"):
        validate_corpus(corpus, protected, tmp_path / "assets")


@pytest.mark.parametrize("reason", ["withdraw", "rights", "unlisted", "citation", "source"])
def test_metadata_review_fails_if_one_expected_story_is_lost(tmp_path, reason):
    inputs, row, asset = setup_story(tmp_path, "family")
    corpus = tmp_path / "corpus"
    add_text_story(corpus, row, asset)
    figure = row["story"]["figures"][0]
    if reason == "withdraw":
        grant = identifier("consent", 601, historical=True)
        record = json.loads((corpus / "consent" / f"{grant}.json").read_bytes())
        write_record(corpus, {**record, "decision": "withdraw"})
    elif reason == "rights":
        write_record(corpus, {**asset, "rights_basis": "unknown"})
    elif reason == "unlisted":
        row["subjects"].pop()
    elif reason == "citation":
        page = json.loads((corpus / "citation" / f"{figure['citation_id']}.json").read_bytes())
        figure["citation_id"] = identifier("citation", 632, historical=True)
        write_record(
            corpus, {**page, "id": figure["citation_id"], "transcription_visibility": "admin"}
        )
    else:
        figure["citation_id"] = identifier("citation", 1, historical=True)
    approve(row, "family", corpus)
    write_record(corpus, row)
    with pytest.raises(ValueError, match="story metadata coverage"):
        review_story_metadata(corpus, inputs=metadata_inputs(inputs))


def test_metadata_review_rejects_delivery_and_corrupt_bytes_still_fail(tmp_path):
    inputs, _, asset = setup_story(tmp_path, "public")
    inputs = metadata_inputs(inputs)
    corpus = tmp_path / "corpus"
    (tmp_path / "assets" / asset["storage_key"]).write_bytes(b"broken")
    public, _ = review_story_metadata(corpus, inputs=inputs)
    photo = next(a for a in public["assets"] if a["id"] == asset["id"])
    photo.update(bytes_available=True, sha256=asset["sha256"])
    with pytest.raises(ValueError, match="asset delivery"):
        validate_story_metadata(public, "public")
    with pytest.raises(CorpusInvalid, match="asset.hash_mismatch"):
        validate_corpus(corpus, replace(inputs, profile="private-bytes"), tmp_path / "assets")


def test_review_rejects_unclosed_graph_and_never_restores_stale_stories(tmp_path):
    inputs, row, asset = setup_story(tmp_path, "public")
    inputs = metadata_inputs(inputs)
    corpus = tmp_path / "corpus"
    public, _ = review_story_metadata(corpus, inputs=inputs)
    public["assets"] = [a for a in public["assets"] if a["id"] != asset["id"]]
    with pytest.raises(ValueError, match="invalid story photograph"):
        validate_story_metadata(public, "public")
    row["story"]["figures"][0]["caption"] += " Revised"
    write_record(corpus, row)
    for review in review_story_metadata(corpus, inputs=inputs):
        assert row["id"] not in str(review) and asset["id"] not in str(review)


@pytest.mark.parametrize(
    ("status", "collection", "audience", "cited"),
    [
        ("accepted", "assertions", "family", False),
        ("accepted", "assertions", "family", True),
        ("candidate", "alternatives", "public", False),
        ("rejected", "history", "family", False),
    ],
)
def test_review_keeps_portrait_subject_of_visible_interpretation(
    tmp_path, status, collection, audience, cited
):
    inputs, row, asset = setup_story(tmp_path, "public", keep_photo_claim=True)
    corpus = tmp_path / "corpus"
    (corpus / "narrative" / f"{row['id']}.json").unlink()
    claim = identifier("assertion", 642, historical=True)
    write_record(
        corpus,
        dict(
            schema_version=1,
            type="assertion",
            id=claim,
            visibility=audience,
            retired=False,
            assertion_type="source.interpretation",
            subject_id=asset["id"],
            value={"raw": "The mark may be a kiln stamp."},
            origin="researcher_conclusion",
            reasoning="Compare the mark with the workshop roll.",
            dependencies=row["assertions"],
            evidence=[],
            status=status,
        ),
    )
    if cited:
        row["visibility"] = audience
        row["assertions"] = [*row["assertions"], claim]
        row["body"] += f"\n\nSee the stamp. [[{claim}]]"
        text = add_text_story(corpus, row, asset)

    full = outputs(tmp_path, inputs, STORIES)
    descriptor(*full, STORIES, TARGET, inputs.digest)
    (tmp_path / "assets" / asset["storage_key"]).unlink()
    reviews = review_story_metadata(corpus, inputs=metadata_inputs(inputs))
    for review, backed in zip(reviews, full, strict=True):
        assert review[collection] == backed[collection]
        assert review["narratives"] == backed["narratives"]
        assert "profile_photo" not in str(review) and "hosted_copy" not in str(review)
        if audience == "family" and review["audience"] == "public":
            assert claim not in str(review) and asset["id"] not in str(review)
            continue
        assert any(r["id"] == claim and r["subject_id"] == asset["id"] for r in review[collection])
        if cited:
            assert any(r["body"] == text["body"] for r in review["narratives"])
        photo = next(a for a in review["assets"] if a["id"] == asset["id"])
        assert photo["portrait_attribution"] == asset["portrait"]["attribution"]
        assert not photo["bytes_available"] and "sha256" not in photo
        with pytest.raises(ValueError, match="invalid portrait asset"):
            validate_output(
                {k: v for k, v in review.items() if k != "verification"},
                review["audience"],
                STORIES,
            )
        review["assets"].remove(photo)
        with pytest.raises(ValueError, match="unclosed projection reference"):
            validate_story_metadata(review, review["audience"])

    # An interpretation cannot keep a withdrawn portrait eligible.
    grant = identifier("consent", 601, historical=True)
    record = json.loads((corpus / "consent" / f"{grant}.json").read_bytes())
    write_record(corpus, {**record, "decision": "withdraw"})
    if cited:
        with pytest.raises(ValueError, match="story metadata coverage"):
            review_story_metadata(corpus, inputs=metadata_inputs(inputs))
    else:
        for review in review_story_metadata(corpus, inputs=metadata_inputs(inputs)):
            assert claim not in str(review) and asset["id"] not in str(review)


def test_review_rejects_unreferenced_portrait_metadata(tmp_path):
    inputs, _, asset = setup_story(tmp_path, "public")
    public, _ = review_story_metadata(tmp_path / "corpus", inputs=metadata_inputs(inputs))
    photo = next(a for a in public["assets"] if a["id"] == asset["id"])
    public["assets"].append({**photo, "id": identifier("asset", 642, historical=True)})
    with pytest.raises(ValueError, match="unreferenced portrait"):
        validate_story_metadata(public, "public")


def test_review_scans_illustrated_text_for_restricted_references(tmp_path):
    inputs, row, _ = setup_story(tmp_path, "public")
    corpus = tmp_path / "corpus"
    row["story"]["figures"][0]["caption"] += " " + identifier("consent", 600, historical=True)
    approve(row, "public", corpus)
    write_record(corpus, row)
    with pytest.raises(ValueError, match="publication text leak"):
        review_story_metadata(corpus, inputs=metadata_inputs(inputs))


def test_profile_only_page_requires_independent_active_profile_evidence(tmp_path):
    inputs, row, asset = setup_story(tmp_path, "family", keep_photo_claim=True)
    corpus = tmp_path / "corpus"
    cid = row["story"]["figures"][0]["citation_id"]
    page = json.loads((corpus / "citation" / f"{cid}.json").read_bytes())
    write_record(corpus, {**page, "profile_only": True})
    approve(row, "family", corpus)
    write_record(corpus, row)
    _, backed = outputs(tmp_path, inputs, STORIES)
    assert "profile_photo" in str(backed) and row["id"] in str(backed)
    public, family = review_story_metadata(corpus, inputs=metadata_inputs(inputs))
    assert cid not in str(public)
    assert family["narratives"] == backed["narratives"]
    assert cid in {c["id"] for c in family["citations"]}
    assert "profile_photo" not in str(family)

    # A profile claim by itself supplies evidence, never an output photograph.
    write_record(corpus, {**row, "title": "Changed"})
    _, stale = review_story_metadata(corpus, inputs=metadata_inputs(inputs))
    assert asset["id"] not in str(stale) and "profile_photo" not in str(stale)
    write_record(corpus, row)

    claim = identifier("assertion", 601, historical=True)
    record = json.loads((corpus / "assertion" / f"{claim}.json").read_bytes())
    write_record(corpus, {**record, "status": "rejected"})
    assert row["id"] not in str(outputs(tmp_path, inputs, STORIES))
    with pytest.raises(ValueError, match="story metadata coverage"):
        review_story_metadata(corpus, inputs=metadata_inputs(inputs))


@pytest.mark.parametrize("target", ["hosted", "external", "profile"])
def test_label_policy_applies_at_exact_path_before_redaction(tmp_path, target):
    inputs, row, asset = setup_story(tmp_path, "family", keep_photo_claim=target == "profile")
    corpus = tmp_path / "corpus"
    cid = row["story"]["figures"][0]["citation_id"]
    page = json.loads((corpus / "citation" / f"{cid}.json").read_bytes())
    label = "Velmora illustration"
    if target == "profile":
        (corpus / "narrative" / f"{row['id']}.json").unlink()
        write_record(corpus, {**asset, "label": label})
        collection, record_id, path = "assets", asset["id"], ["label"]
        unused_path = ["portrait_attribution"]
    else:
        if target == "external":
            page["locations"].append({"kind": "external_original", "label": label})
        else:
            page["locations"][0]["label"] = label
        write_record(corpus, page)
        approve(row, "family", corpus)
        write_record(corpus, row)
        index = 1 if target == "external" else 0
        collection, record_id, path = "citations", cid, ["locations", index, "label"]
        unused_path = ["locations", 1 - index, "label"]
    write_record(
        corpus,
        dict(
            schema_version=1,
            type="persona",
            id=identifier("persona", 700, historical=True),
            visibility="withheld",
            retired=False,
            raw_name="Velmora",
            role="subject",
            citation_id=cid,
        ),
    )
    occurrence = dict(
        audience="family",
        collection=collection,
        record_id=record_id,
        path=path,
        value=label,
        names=["Velmora"],
    )

    def policy(*occurrences):
        raw = json.dumps({"version": 1, "occurrences": occurrences}).encode()
        return metadata_inputs(replace(inputs, name_policy_bytes=raw))

    reviewed = policy(occurrence)
    full = outputs(tmp_path, reviewed, STORIES)
    reviewed.name_policy.assert_all_used(*full)
    descriptor(*full, STORIES, TARGET, reviewed.digest)
    public, family = review_story_metadata(corpus, inputs=reviewed)
    assert family["narratives"] == full[1]["narratives"]
    assert "hosted_copy" not in str(family) and cid not in str(public)
    if target == "external":
        citation = next(c for c in family["citations"] if c["id"] == cid)
        assert citation["locations"] == [page["locations"][1]]
    elif target == "profile":
        assert asset["id"] not in str(family)
    with pytest.raises(ValueError, match="publication text leak"):
        review_story_metadata(corpus, inputs=policy())
    unused = {**occurrence, "path": unused_path}
    with pytest.raises(ValueError, match="unused name policy"):
        review_story_metadata(corpus, inputs=policy(occurrence, unused))
