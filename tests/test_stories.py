"""A single invented letter through the producer, SQL audience views and reader."""

import copy
import json
from pathlib import Path

import pytest
from browser_scenarios.records import identifier
from starlette.testclient import TestClient
from test_projection_contract import TARGET, outputs, png, samples

from genealogy.importer import import_corpus
from genealogy.model import canonical_bytes, read_records, write_record
from genealogy.projection_contract import (
    BASELINE,
    ENHANCED,
    STORIES,
    descriptor,
    digest,
    validate_output,
)
from genealogy.stories import review_digest
from genealogy.validation import CorpusInvalid
from genealogy.web.app import create_app
from genealogy.web.repository import PostgresStore

EXAMPLE = Path(__file__).parent / "fixtures/stories/workshop-letter.json"


def approve(row, audience, corpus):
    indexed = {r["id"]: r for _, r in read_records(corpus)}
    row["visibility"] = audience
    row["story"]["review"] = {"audience": audience, "sha256": review_digest(row, audience, indexed)}


def setup_story(root, audience):
    inputs, _, asset = samples(root, audience)
    # A group photograph can belong solely to a story. Its cited source page
    # already has independent publication rights in this synthetic collection.
    corpus = root / "corpus"
    (corpus / "assertion" / (identifier("assertion", 601, historical=True) + ".json")).unlink()
    page_id = identifier("citation", 600, historical=True)
    path = corpus / "citation" / (page_id + ".json")
    page = json.loads(path.read_text())
    page.pop("profile_only")
    page.update(
        locator="Workshop album, page 7",
        locations=[
            {"kind": "hosted_copy", "asset_id": asset["id"], "label": "Workshop illustration"}
        ],
    )
    write_record(corpus, page)
    row = json.loads(EXAMPLE.read_text())
    approve(row, audience, root / "corpus")
    write_record(root / "corpus", row)
    return inputs, row, asset


@pytest.mark.parametrize("audience", ["family", "public"])
def test_story_database_reader(tmp_path, database, audience):
    inputs, row, asset = setup_story(tmp_path, audience)
    admin, dsns = database
    session = {"approved": False}
    client = TestClient(
        create_app(
            store=PostgresStore(*dsns),
            authorize_family=lambda _: session["approved"],
            portrait_root=tmp_path / "assets",
        )
    )

    def stage(profile):
        docs = outputs(tmp_path, inputs, profile)
        raw = canonical_bytes(descriptor(*docs, profile, TARGET, inputs.digest))
        import_corpus(
            tmp_path / "corpus",
            admin,
            "1" * 40,
            publication_inputs=inputs,
            build_year=inputs.build_year,
            asset_root=tmp_path / "assets",
            profile=profile,
            descriptor_bytes=raw,
            descriptor_sha256=digest(raw),
            target_runtime=TARGET,
        )
        return docs

    corpus = tmp_path / "corpus"
    row["body"] += (
        "\n\nAn editorial mark reads <i>water</i>. ![link](https://example.invalid/image)"
    )
    approve(row, audience, corpus)
    write_record(corpus, row)
    path = "/stories/" + row["id"]
    page = row["story"]["figures"][0]["citation_id"]
    for profile in (BASELINE, ENHANCED):
        for doc in stage(profile):
            assert row["id"] not in str(doc) and asset["id"] not in str(doc)
        assert client.get(path).status_code == 404

    for doc in stage(STORIES):
        validate_output(doc, doc["audience"], STORIES)
        assert "sha256" not in str([s["story"] for s in doc["narratives"] if "story" in s])
    for signed_in in (True, False):
        session["approved"] = signed_in
        visible = signed_in or audience == "public"
        story = client.get(path)
        assert story.status_code == (200 if visible else 404)
        assert (row["title"] in client.get("/stories").text) is visible
        for subject in row["subjects"]:
            assert (path in client.get("/people/" + subject).text) is visible
            assert "We lifted" not in client.get("/api/people/" + subject).text
        assert "no-store" in story.headers["cache-control"]
        if visible:
            assert "&lt;i&gt;water&lt;/i&gt;" in story.text and 'src="https://' not in story.text
            assert "<h2>From the workshop letter</h2>" in story.text
            assert "<blockquote>One lamp above the door,\ntwo shadows" in story.text
            assert row["story"]["figures"][0]["caption"] in story.text
            assert "Workshop artist" in story.text and "#" + page in story.text
            assert all("/people/" + p in story.text for p in row["subjects"])
            scope = "family" if signed_in else "public"
            image = "/portraits/" + scope + "/" + asset["id"]
            assert image in story.text and client.get(image).content == png()
    session["approved"] = True
    assert client.get(path + "?public=1").status_code == (200 if audience == "public" else 404)
    second = copy.deepcopy(row)
    second.update(id=identifier("narrative", 641, historical=True), title="Another workshop letter")
    approve(second, audience, corpus)
    write_record(corpus, second)
    row["story"].pop("review")
    write_record(corpus, row)
    stage(STORIES)
    image = "/portraits/family/" + asset["id"]
    assert client.get(path).status_code == 404
    assert client.get("/stories/" + second["id"]).status_code == 200
    assert client.get(image).content == png()
    second["story"].pop("review")
    write_record(corpus, second)
    stage(STORIES)
    assert client.get(path).status_code == 404 and row["title"] not in client.get("/stories").text
    assert row["title"] not in client.get("/api/people/" + row["subjects"][0]).text
    assert client.get(image).status_code == client.head(image).status_code == 404
    assert client.get(image, headers={"Range": "bytes=0-3"}).status_code == 404
    assert client.get(image + "/thumbnail").status_code == 404
    source = client.get("/api/sources/" + asset["source_id"])
    assert source.status_code == 200 and asset["id"] not in source.text
    assert "Workshop illustration" not in source.text


@pytest.mark.parametrize(
    "reason",
    ["draft", "stale", "broaden", "rights", "citation", "withdraw", "unlisted", "missing_bytes"],
)
def test_withhold_whole_story(tmp_path, reason):
    inputs, row, asset = setup_story(tmp_path, "family")
    corpus = tmp_path / "corpus"

    def change(kind, rid, **fields):
        target = json.loads((corpus / kind / (rid + ".json")).read_text())
        write_record(corpus, {**target, **fields})

    if reason == "draft":
        row["story"].pop("review")
    elif reason == "stale":
        row["story"]["figures"][0]["caption"] += " Revised"
    elif reason == "broaden":
        row["story"]["review"]["audience"] = "public"
    elif reason == "rights":
        change("source", asset["source_id"], rights_basis="unknown")
    elif reason == "citation":
        change(
            "citation", row["story"]["figures"][0]["citation_id"], transcription_visibility="admin"
        )
    elif reason == "withdraw":
        grant = next((corpus / "consent").glob("*000000000259.json"))
        change("consent", grant.stem, decision="withdraw")
    elif reason == "unlisted":
        row["subjects"].pop()
        approve(row, "family", corpus)
    if reason in {"rights", "citation"}:
        # Even a fresh story review cannot override the independent evidence rights.
        approve(row, "family", corpus)
    write_record(corpus, row)
    if reason == "missing_bytes":
        from genealogy.publication import compile_publications
        from genealogy.validation import CorpusValidator

        records = CorpusValidator().validate(corpus)
        docs = compile_publications(records, inputs=inputs, profile=STORIES)[:2]
    else:
        docs = outputs(tmp_path, inputs, STORIES)
    for doc in docs:
        assert row["id"] not in str(doc) and row["title"] not in str(doc)
        assert row["story"]["figures"][0]["caption"] not in str(doc)


def test_marker_validation(tmp_path):
    inputs, row, _ = setup_story(tmp_path, "family")
    row["body"] += "\n\n[[broken]]"
    write_record(tmp_path / "corpus", row)
    with pytest.raises(CorpusInvalid, match="story.references"):
        outputs(tmp_path, inputs, STORIES)


def test_living_consent_must_cover_the_letter_itself(tmp_path):
    inputs, row, _ = setup_story(tmp_path, "public")
    corpus = tmp_path / "corpus"
    pid = identifier("person", 752, historical=True)
    write_record(
        corpus, dict(type="person", id=pid, schema_version=1, visibility="public", retired=False)
    )
    consent = dict(
        type="consent",
        id=identifier("consent", 752, historical=True),
        schema_version=1,
        retired=False,
        visibility="admin",
        decision="grant",
        audience="public",
        recorded_at="2026-01-01",
        method="Synthetic permission",
        person_id=pid,
        scope=[pid],
    )
    write_record(corpus, consent)
    row["subjects"].append(pid)
    approve(row, "public", corpus)
    write_record(corpus, row)
    for decision, scope, expect_family in [
        ("grant", [pid], False),
        ("grant", [pid, row["id"]], True),
        ("withdraw", [pid, row["id"]], False),
    ]:
        write_record(corpus, {**consent, "decision": decision, "scope": scope})
        public, family = outputs(tmp_path, inputs, STORIES)
        assert row["id"] not in str(public)
        assert (row["id"] in str(family)) is expect_family


def test_testimony_needs_separate_informant_story_permission(tmp_path):
    inputs, row, asset = setup_story(tmp_path, "family")
    corpus = tmp_path / "corpus"
    src = asset["source_id"]
    source = json.loads((corpus / "source" / (src + ".json")).read_text())
    write_record(corpus, {**source, "source_kind": "oral_or_family_testimony"})
    approve(row, "family", corpus)
    write_record(corpus, row)
    citation = row["story"]["figures"][0]["citation_id"]
    consent = dict(
        type="consent",
        id=identifier("consent", 755, historical=True),
        schema_version=1,
        retired=False,
        visibility="admin",
        decision="grant",
        audience="family",
        recorded_at="2026-01-01",
        method="Synthetic permission",
        informant_source_id=src,
    )
    for scope, expected in [
        ([citation], False),
        ([row["id"]], False),
        ([citation, row["id"]], True),
    ]:
        write_record(corpus, {**consent, "scope": scope})
        assert (row["id"] in str(outputs(tmp_path, inputs, STORIES)[1])) is expected


def test_linked_claim_cannot_introduce_an_undeclared_living_person(tmp_path):
    inputs, row, _ = setup_story(tmp_path, "family")
    corpus = tmp_path / "corpus"
    pid = identifier("person", 753, historical=True)
    aid = identifier("assertion", 753, historical=True)
    write_record(
        corpus, dict(type="person", id=pid, schema_version=1, visibility="family", retired=False)
    )
    original = json.loads((corpus / "assertion" / (row["assertions"][0] + ".json")).read_text())
    claim = {
        **original,
        "id": aid,
        "visibility": "family",
        "subject_id": pid,
        "value": {"raw": "Invented letter reader"},
    }
    write_record(corpus, claim)
    consent = dict(
        type="consent",
        id=identifier("consent", 753, historical=True),
        schema_version=1,
        visibility="admin",
        retired=False,
        decision="grant",
        audience="family",
        recorded_at="2026-01-01",
        method="Synthetic permission",
        person_id=pid,
        scope=[pid, aid],
    )
    write_record(corpus, consent)
    row["assertions"].append(aid)
    row["body"] += f"\n\n[[{aid}]]"
    approve(row, "family", corpus)
    write_record(corpus, row)
    doc = outputs(tmp_path, inputs, STORIES)[1]
    assert aid in {r["id"] for r in doc["assertions"]} and row["id"] not in str(doc)
    row["subjects"].append(pid)
    approve(row, "family", corpus)
    write_record(corpus, row)
    assert row["id"] not in str(outputs(tmp_path, inputs, STORIES)[1])
    write_record(corpus, {**consent, "scope": [pid, aid, row["id"]]})
    assert row["id"] in str(outputs(tmp_path, inputs, STORIES)[1])
    write_record(corpus, {**claim, "value": {"raw": "Revised letter reader"}})
    assert row["id"] not in str(outputs(tmp_path, inputs, STORIES)[1])
