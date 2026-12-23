"""Visibility transitions on invented records, including pre-rename review evidence."""

import json
import subprocess
import sys
from dataclasses import replace
from importlib.resources import files

import psycopg
import pytest
from browser_scenarios.records import identifier
from starlette.testclient import TestClient
from test_projection_contract import TARGET, outputs
from test_stories import EXAMPLE, approve, setup_story, stage

from genealogy.database import migrate_database
from genealogy.importer import import_corpus
from genealogy.model import canonical_bytes, read_records, write_record
from genealogy.policy import effective_visibility
from genealogy.projection_contract import STORIES, descriptor, digest
from genealogy.publication import compile_publication
from genealogy.stories import story_status
from genealogy.validation import CorpusInvalid, CorpusValidator
from genealogy.web.app import create_app
from genealogy.web.repository import PostgresStore


def rid(kind, n):
    return identifier(kind, n, historical=True)


def test_legacy_inventory_and_exact_review_binding(tmp_path):
    inputs, story, asset = setup_story(tmp_path, "public")
    corpus = tmp_path / "corpus"
    rows = {r["id"]: r for _, r in read_records(corpus)}
    source = rows[asset["source_id"]]
    source.update(reader_description="Private annotations", reader_description_visibility="admin")
    write_record(corpus, source)
    page = rows[rid("citation", 1)]
    page.update(transcription="Private handwriting", transcription_visibility="admin")
    write_record(corpus, page)
    # Receipt produced by the pre-rename compiler for this exact workshop example.
    story["story"]["review"]["sha256"] = (
        "33bfd881d91c80043e650182a60532debd63deae2d2b96af5107f018a7cb35da"
    )
    write_record(corpus, story)
    before = {p: p.read_bytes() for p, _ in read_records(corpus)}
    report = subprocess.run(
        [sys.executable, "-m", "genealogy.cli", "validate", corpus, "--legacy-visibility"],
        capture_output=True,
        check=True,
    )
    assert json.loads(report.stderr.splitlines()[-1]) == {
        source["id"]: ["reader_description_visibility"],
        page["id"]: ["transcription_visibility"],
        rid("consent", 600): ["visibility"],
        rid("consent", 601): ["visibility"],
    }
    original = outputs(tmp_path, inputs, STORIES)
    for doc in original:
        assert story["id"] in {r["id"] for r in doc["narratives"]}
        assert source["reader_description"] not in str(doc)
        assert page["transcription"] not in str(doc)
    assert {p: p.read_bytes() for p, _ in read_records(corpus)} == before

    # Changing a non-story page preserves both outputs. Changing signed evidence
    # requires another review, even for an equivalent visibility label.
    write_record(corpus, dict(page, transcription_visibility="unpublished"))
    assert outputs(tmp_path, inputs, STORIES) == original
    write_record(corpus, dict(source, reader_description_visibility="unpublished"))
    records = CorpusValidator().validate(corpus)
    for doc in outputs(tmp_path, inputs, STORIES):
        assert story_status(records, doc)[story["id"]] == "stale_review"
        assert story["id"] not in str(doc) and asset["id"] not in str(doc)
        assert source["reader_description"] not in str(doc)


def test_intake_holds_and_withdrawal(tmp_path, database):
    inputs, story, asset = setup_story(tmp_path, "family")
    corpus = tmp_path / "corpus"
    admin, dsns = database
    session = {"approved": False}
    client = TestClient(
        create_app(
            store=PostgresStore(*dsns),
            authorize_family=lambda _: session["approved"],
            portrait_root=tmp_path / "assets",
        )
    )
    path = "/stories/" + story["id"]
    photo = "/portraits/family/" + asset["id"]
    profile = "/people/" + story["subjects"][0]
    grant = next(r for _, r in read_records(corpus) if r["id"] == rid("consent", 601))
    grant["visibility"] = "unpublished"
    write_record(corpus, grant)

    def check(published):
        public, family = stage(tmp_path, inputs, admin, STORIES)
        assert story["id"] not in str(public) and asset["id"] not in str(public)
        assert (story["id"] in str(family)) == published
        assert (asset["id"] in str(family)) == published
        for signed_in in (True, False):
            session["approved"] = signed_in
            visible = signed_in and published
            assert client.get(path).status_code == (200 if visible else 404)
            assert client.get(photo).status_code == (200 if visible else 404)
            assert (story["title"] in client.get("/stories").text) == visible
            assert (path in client.get(profile).text) == visible
            assert (asset["id"] in client.get("/api/sources/" + asset["source_id"]).text) == visible
        return family

    draft = json.loads(EXAMPLE.read_text())
    assert draft["visibility"] == "family" and "review" not in draft["story"]
    for label, expected in (
        ("admin", "unpublished"),
        ("unpublished", "unpublished"),
        ("withheld", "withheld"),
        ("family", "unpublished"),
    ):
        write_record(corpus, dict(draft, visibility=label))
        rows = CorpusValidator().validate(corpus)
        assert effective_visibility(rows, inputs.build_year)[story["id"]] == expected
        family = check(False)
        if label in {"admin", "unpublished"}:
            assert story_status(rows, family)[story["id"]] == "unpublished"
            with pytest.raises(ValueError, match="audience"):
                compile_publication(rows, label, inputs=inputs)
    write_record(corpus, story)
    check(True)
    write_record(corpus, dict(grant, decision="withdraw"))
    check(False)
    for label in ("family", "public"):
        write_record(corpus, dict(grant, visibility=label))
        with pytest.raises(CorpusInvalid, match="privacy.governance"):
            CorpusValidator().validate(corpus)


def test_upgrade_from_009_preserves_staged_records(tmp_path, monkeypatch, request):
    # Exercise the actual versioned scripts and checksum ledger against an old database.
    sql = tmp_path / "old" / "sql"
    sql.mkdir(parents=True)
    for migration in files("genealogy").joinpath("sql").iterdir():
        if migration.name.endswith(".sql") and migration.name < "010":
            (sql / migration.name).write_bytes(migration.read_bytes())
    with monkeypatch.context() as old:
        old.setattr("genealogy.database.files", lambda _: sql.parent)
        admin, _ = request.getfixturevalue("database")
    inputs, story, _ = setup_story(tmp_path, "family")
    story["story"].pop("review")
    story["visibility"] = "admin"
    write_record(tmp_path / "corpus", story)
    before = stage(tmp_path, inputs, admin, STORIES)
    query = "SELECT visibility, document FROM genealogy.entity WHERE id=%s"
    assert admin.execute(query, (story["id"],)).fetchone() == ("admin", story)
    write_record(tmp_path / "corpus", dict(story, visibility="unpublished"))
    with pytest.raises(psycopg.errors.CheckViolation):
        stage(tmp_path, inputs, admin, STORIES)
    applied = migrate_database(admin)
    assert applied[0] == "010_unpublished_visibility.sql"
    assert migrate_database(admin) == []
    assert admin.execute(query, (story["id"],)).fetchone() == ("admin", story)
    assert stage(tmp_path, inputs, admin, STORIES) == before
    assert admin.execute(query, (story["id"],)).fetchone() == (
        "unpublished",
        dict(story, visibility="unpublished"),
    )


def test_relationship_is_visible_from_both_ends_only_in_its_audience(tmp_path, database):
    inputs, _, _ = setup_story(tmp_path, "family")
    corpus = tmp_path / "corpus"
    admin, dsns = database
    parent, child = rid("person", 1), rid("person", 3)
    link = next(
        r
        for _, r in read_records(corpus)
        if r.get("assertion_type") == "relationship.parent_child"
        and r["value"]["child_id"] == child
        and r["value"]["parent_id"] == parent
    )
    session = {"approved": False}
    client = TestClient(
        create_app(store=PostgresStore(*dsns), authorize_family=lambda _: session["approved"])
    )
    for label in ("admin", "unpublished", "family", "withheld"):
        write_record(corpus, dict(link, visibility=label))
        public, family = stage(tmp_path, inputs, admin, STORIES)
        assert link["id"] not in str(public)
        assert (link["id"] in str(family)) == (label == "family")
        for signed_in in (True, False):
            session["approved"] = signed_in
            for person, relative in ((parent, child), (child, parent)):
                response = client.get("/api/family/" + person)
                assert response.status_code == 200
                assert (relative in response.text) == (signed_in and label == "family")


def test_historical_namesake_preserves_text_without_private_links(tmp_path, database):
    inputs, story, asset = setup_story(tmp_path, "public")
    corpus = tmp_path / "corpus"
    living = rid("person", 780)
    name = "Rill Thistledown"
    write_record(
        corpus,
        dict(type="person", id=living, visibility="unpublished", schema_version=1, retired=False),
    )
    claim = next(r for _, r in read_records(corpus) if r["id"] == rid("assertion", 1001))
    write_record(
        corpus,
        dict(
            claim,
            id=rid("assertion", 780),
            subject_id=living,
            visibility="admin",
            value={"raw": name},
        ),
    )
    passage = f"“{name} set [illegible] by the kiln.”"
    story["body"] = passage + "\n\n" + story["body"]
    approve(story, "public", corpus)
    write_record(corpus, story)
    with pytest.raises(ValueError, match="publication text leak"):
        outputs(tmp_path, inputs, STORIES)
    policy = {
        "version": 1,
        "occurrences": [
            dict(
                audience=audience,
                collection="narratives",
                record_id=story["id"],
                path=["body"],
                value=story["body"],
                names=[name],
            )
            for audience in ("public", "family")
        ],
    }
    inputs = replace(inputs, name_policy_bytes=canonical_bytes(policy))
    docs = outputs(tmp_path, inputs, STORIES)
    inputs.name_policy.assert_all_used(*docs)
    for doc in docs:
        assert living not in str(doc) and rid("assertion", 780) not in str(doc)
        assert next(r for r in doc["narratives"] if r["id"] == story["id"])["body"] == story["body"]
    admin, dsns = database
    raw = canonical_bytes(descriptor(*docs, STORIES, TARGET, inputs.digest))
    import_corpus(
        corpus,
        admin,
        "1" * 40,
        publication_inputs=inputs,
        build_year=inputs.build_year,
        asset_root=tmp_path / "assets",
        profile=STORIES,
        descriptor_bytes=raw,
        descriptor_sha256=digest(raw),
        target_runtime=TARGET,
        name_policy=inputs.name_policy,
    )
    session = {"approved": False}
    client = TestClient(
        create_app(
            store=PostgresStore(*dsns),
            authorize_family=lambda _: session["approved"],
            portrait_root=tmp_path / "assets",
        )
    )
    figure = story["story"]["figures"][0]
    for signed_in in (False, True, False):
        session["approved"] = signed_in
        html = client.get("/stories/" + story["id"]).text
        for text in (
            story["title"],
            story["story"]["byline"],
            passage,
            figure["caption"],
            asset["portrait"]["attribution"],
            "#" + figure["citation_id"],
        ):
            assert text in html
        assert living not in html
        assert client.get("/people/" + living).status_code == 404
        assert client.get("/api/people", params={"q": name, "scope": "all"}).json()["people"] == []
