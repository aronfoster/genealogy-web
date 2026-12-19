"""Synthetic publication tests for historical photographs and takedowns."""

import json

import pytest
from browser_scenarios.records import identifier
from test_projection_contract import outputs, samples
from test_stories import approve, setup_story

from genealogy.model import write_record
from genealogy.policy import superseded_ids
from genealogy.profile_fields import documented_deaths
from genealogy.projection_contract import BASELINE, ENHANCED, STORIES, validate_output
from genealogy.validation import CorpusInvalid, CorpusValidator
from genealogy.web.source_filters import SOURCE_KINDS


def historical(corpus, asset):
    for n in (600, 601):
        (corpus / "consent" / (identifier("consent", n, historical=True) + ".json")).unlink()
    asset["rights_basis"] = "unknown"
    asset["portrait"].update(
        historical_family_photo="unknown_photographer",
        attribution="Workshop album, photographer unknown",
    )
    write_record(corpus, asset)


@pytest.mark.parametrize("audience", ["family", "public"])
def test_standalone_photo_and_takedown(tmp_path, audience):
    inputs, person, asset = samples(tmp_path, audience)
    corpus = tmp_path / "corpus"
    historical(corpus, asset)
    source = json.loads((corpus / "source" / (asset["source_id"] + ".json")).read_text())
    source.update(rights_basis="unknown", redistribution="unknown")
    write_record(corpus, source)
    for profile in (BASELINE, ENHANCED, STORIES):
        for doc in outputs(tmp_path, inputs, profile):
            validate_output(doc, doc["audience"], profile)
            expected = profile != BASELINE and (audience == "public" or doc["audience"] == "family")
            row = next(r for r in doc["people"] if r["id"] == person)
            assert ("profile_photo" in row) == expected
            assert (asset["id"] in str(doc)) == expected
            assert ("Workshop album, photographer unknown" in str(doc)) == expected
            assert "historical_family_photo" not in str(doc)
    page_path = corpus / "citation" / (identifier("citation", 600, historical=True) + ".json")
    page = json.loads(page_path.read_text())
    page["transcription"] = "Private album inscription"
    write_record(corpus, page)
    denied = outputs(tmp_path, inputs, STORIES)
    assert asset["id"] not in str(denied) and page["transcription"] not in str(denied)
    page["transcription_visibility"] = "admin"
    write_record(corpus, page)
    allowed = outputs(tmp_path, inputs, STORIES)
    assert asset["id"] in str(allowed[1]) and page["transcription"] not in str(allowed)
    source["redistribution"] = "restricted"
    write_record(corpus, source)
    for doc in outputs(tmp_path, inputs, STORIES):
        assert asset["id"] not in str(doc) and source["id"] not in str(doc)


def test_story_review_is_independent_of_historical_photo_and_text_rights(tmp_path):
    inputs, row, asset = setup_story(tmp_path, "public")
    corpus = tmp_path / "corpus"
    historical(corpus, asset)
    assert row["id"] not in str(outputs(tmp_path, inputs, STORIES))
    approve(row, "public", corpus)
    write_record(corpus, row)
    for doc in outputs(tmp_path, inputs, STORIES):
        validate_output(doc, doc["audience"], STORIES)
        assert row["id"] in str(doc) and asset["id"] in str(doc)
    source = json.loads((corpus / "source" / (asset["source_id"] + ".json")).read_text())
    source.update(rights_basis="unknown", redistribution="unknown")
    write_record(corpus, source)
    approve(row, "public", corpus)
    write_record(corpus, row)
    for doc in outputs(tmp_path, inputs, STORIES):
        assert row["id"] not in str(doc) and asset["id"] not in str(doc)


@pytest.mark.parametrize("decision", ["grant", "deny", "withdraw", "expired", "retired_grant"])
def test_existing_decisions_still_limit_deceased_subjects(tmp_path, decision):
    inputs, _, asset = samples(tmp_path, "public")
    corpus = tmp_path / "corpus"
    grant = json.loads(
        (corpus / "consent" / (identifier("consent", 601, historical=True) + ".json")).read_text()
    )
    historical(corpus, asset)
    if decision == "retired_grant":
        grant.update(audience="family", retired=True, retirement_reason="Mistaken retirement")
    else:
        grant.update(audience="family", decision=decision)
    write_record(corpus, grant)
    public, family = outputs(tmp_path, inputs, STORIES)
    assert asset["id"] not in str(public)
    assert (asset["id"] in str(family)) == (decision == "grant")
    if decision == "retired_grant":
        grant["retired"] = False
        del grant["retirement_reason"]
        write_record(corpus, grant)
        public, family = outputs(tmp_path, inputs, STORIES)
        assert asset["id"] not in str(public) and asset["id"] in str(family)


def test_mixed_group_requires_scoped_family_consent(tmp_path):
    inputs, _, asset = samples(tmp_path, "public")
    corpus = tmp_path / "corpus"
    historical(corpus, asset)
    pid = identifier("person", 750, historical=True)
    common = dict(schema_version=1, retired=False)
    write_record(corpus, dict(**common, type="person", id=pid, visibility="public"))
    asset["portrait"]["depicted_people"].append(pid)
    write_record(corpus, asset)
    for scope in ([pid], [pid, asset["id"]]):
        write_record(
            corpus,
            dict(
                **common,
                type="consent",
                id=identifier("consent", 750, historical=True),
                visibility="admin",
                decision="grant",
                audience="public",
                recorded_at="2026-01-01",
                method="Invented workshop grant",
                person_id=pid,
                scope=scope,
            ),
        )
        public, family = outputs(tmp_path, inputs, STORIES)
        assert asset["id"] not in str(public)
        assert (asset["id"] in str(family)) == (asset["id"] in scope)


def test_unknown_is_not_a_blanket_license(tmp_path):
    inputs, _, asset = samples(tmp_path, "public")
    corpus = tmp_path / "corpus"
    historical(corpus, asset)
    del asset["portrait"]["historical_family_photo"]
    write_record(corpus, asset)
    assert asset["id"] not in str(outputs(tmp_path, inputs, STORIES))
    asset["portrait"]["historical_family_photo"] = "unknown_photographer"
    asset["rights_basis"] = "license"
    write_record(corpus, asset)
    with pytest.raises(CorpusInvalid, match="portrait.invalid_historical_photo"):
        outputs(tmp_path, inputs, STORIES)


def test_death_must_be_current_supported_and_uncontradicted(tmp_path):
    samples(tmp_path)
    records = CorpusValidator().validate(tmp_path / "corpus")
    death = next(r for r in records if r.get("assertion_type") == "person.death")
    person = death["subject_id"]
    assert person in documented_deaths(records, set())
    for extra in (
        {"assertion_type": "person.living"},
        {"supersedes": death["id"], "status": "candidate"},
    ):
        rows = [*records, {**death, "id": "other", **extra}]
        assert person not in documented_deaths(rows, superseded_ids(rows))
    for change in (
        {"retired": True},
        {"status": "candidate"},
        {"evidence": []},
        {"assertion_type": "person.birth"},
    ):
        rows = [{**r, **change} if r is death else r for r in records]
        assert person not in documented_deaths(rows, set())


def test_historical_photo_http_withdrawal(tmp_path, database):
    from starlette.testclient import TestClient
    from test_projection_contract import png
    from test_stories import stage

    from genealogy.web.app import create_app
    from genealogy.web.repository import PostgresStore

    inputs, person, asset = samples(tmp_path, "public")
    corpus = tmp_path / "corpus"
    historical(corpus, asset)
    admin, dsns = database
    stage(tmp_path, inputs, admin, STORIES)
    session = {"family": False}
    client = TestClient(
        create_app(
            store=PostgresStore(*dsns),
            authorize_family=lambda _: session["family"],
            portrait_root=tmp_path / "assets",
            asset_url=lambda *_: "https://example.invalid/document",
        )
    )
    for audience in ("public", "family"):
        session["family"] = audience == "family"
        url = f"/portraits/{audience}/" + asset["id"]
        assert url in client.get("/people/" + person).text
        assert url in client.get("/sources/" + asset["source_id"]).text
        assert client.get("/assets/" + asset["id"], follow_redirects=False).status_code == 404
        for path in (url, url + "/thumbnail"):
            image = client.get(path)
            assert image.content == png() and "no-store" in image.headers["cache-control"]
    asset["visibility"] = "withheld"
    write_record(corpus, asset)
    claim_path = corpus / "assertion" / (identifier("assertion", 601, historical=True) + ".json")
    write_record(corpus, json.loads(claim_path.read_text()) | {"visibility": "withheld"})
    stage(tmp_path, inputs, admin, STORIES)
    for audience in ("public", "family"):
        session["family"] = audience == "family"
        url = f"/portraits/{audience}/" + asset["id"]
        assert asset["id"] not in client.get("/people/" + person).text
        assert client.get("/sources/" + asset["source_id"]).status_code == 404
        for path in (url, url + "/thumbnail"):
            assert client.get(path).status_code == client.head(path).status_code == 404
            assert client.get(path, headers={"Range": "bytes=0-3"}).status_code == 404


@pytest.mark.parametrize("precision", ["exact", "before"])
def test_presumed_death_preserves_explicit_grant_only(tmp_path, precision):
    inputs, _, asset = samples(tmp_path, "public")
    corpus = tmp_path / "corpus"
    people = asset["portrait"]["depicted_people"]
    for path in (corpus / "assertion").glob("*.json"):
        rec = json.loads(path.read_text())
        if rec["assertion_type"] == "person.death" and rec["subject_id"] in people:
            year = inputs.build_year - 111
            rec.update(
                assertion_type="person.birth",
                value={
                    "date": {
                        "raw": str(year),
                        "normalized": f"{year}-01-01",
                        "precision": precision,
                        "calendar": "gregorian",
                    }
                },
            )
            write_record(corpus, rec)
    for doc in outputs(tmp_path, inputs, STORIES):
        assert asset["id"] in str(doc)
    birth = next(
        r
        for r in CorpusValidator().validate(corpus)
        if r.get("assertion_type") == "person.birth" and r["subject_id"] == people[0]
    )
    living = {
        **birth,
        "id": identifier("assertion", 770, historical=True),
        "assertion_type": "person.living",
        "value": {"as_of": "2025-01-01", "valid_through": "2026-12-31"},
    }
    write_record(corpus, living)
    public, family = outputs(tmp_path, inputs, STORIES)
    assert asset["id"] not in str(public) and asset["id"] in str(family)
    (corpus / "assertion" / (living["id"] + ".json")).unlink()
    (corpus / "consent" / (identifier("consent", 601, historical=True) + ".json")).unlink()
    for doc in outputs(tmp_path, inputs, STORIES):
        assert asset["id"] not in str(doc)
        assert all(p in str(doc) for p in people)


@pytest.mark.parametrize("kind", sorted(SOURCE_KINDS))
def test_historical_source_kinds(tmp_path, kind):
    inputs, _, asset = samples(tmp_path, "public")
    corpus = tmp_path / "corpus"
    historical(corpus, asset)
    source = json.loads((corpus / "source" / (asset["source_id"] + ".json")).read_text())
    source["source_kind"] = kind
    write_record(corpus, source)
    public, _ = outputs(tmp_path, inputs, STORIES)
    assert (asset["id"] in str(public)) == (kind in {"record_image", "compiled_genealogy"})
    source.update(rights_basis="unknown", redistribution="unknown")
    write_record(corpus, source)
    public, _ = outputs(tmp_path, inputs, STORIES)
    assert (asset["id"] in str(public)) == (kind == "record_image")


@pytest.mark.parametrize("kind", ["source", "citation"])
@pytest.mark.parametrize("reason", ["retired", "superseded"])
def test_death_requires_current_support(tmp_path, kind, reason):
    samples(tmp_path)
    records = CorpusValidator().validate(tmp_path / "corpus")
    death = next(r for r in records if r.get("assertion_type") == "person.death")
    cid = death["evidence"][0]["citation_id"]
    citation = next(r for r in records if r["id"] == cid)
    target = cid if kind == "citation" else citation["source_id"]
    if reason == "retired":
        next(r for r in records if r["id"] == target)["retired"] = True
    else:
        records.append({"type": kind, "id": "replacement", "supersedes": target, "retired": False})
    assert death["subject_id"] not in documented_deaths(records, superseded_ids(records))


@pytest.mark.parametrize(
    ("end", "date_change", "eligible"),
    [
        ("1931-01-01", {}, True),
        ("1950-01-01", {}, False),
        ("1950-01-02", {}, False),
        ("1931-01-01", {"precision": "about"}, False),
        ("1931-01-01", {"calendar": "julian"}, False),
        ("1931-01-01", {"normalized": None}, False),
    ],
)
def test_living_period_and_later_death(tmp_path, end, date_change, eligible):
    inputs, _, asset = samples(tmp_path, "public")
    corpus = tmp_path / "corpus"
    death = next(
        r
        for r in CorpusValidator().validate(corpus)
        if r.get("assertion_type") == "person.death"
        and r["subject_id"] == asset["portrait"]["depicted_people"][0]
    )
    death["value"] = {
        "date": {"raw": "1950", "normalized": "1950-01-01", "calendar": "gregorian", **date_change}
    }
    write_record(corpus, death)
    living = {
        **death,
        "id": identifier("assertion", 770, historical=True),
        "assertion_type": "person.living",
        "value": {"as_of": str(int(end[:4]) - 1) + "-01-01", "valid_through": end},
    }
    write_record(corpus, living)
    public, _ = outputs(tmp_path, inputs, STORIES)
    assert (asset["id"] in str(public)) == eligible
    historical(corpus, asset)
    for doc in outputs(tmp_path, inputs, STORIES):
        assert (asset["id"] in str(doc)) == eligible
