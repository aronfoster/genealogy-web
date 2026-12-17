"""Withdrawal of ordinary claims backed by profile-only catalog entries."""

import json

import pytest
from browser_scenarios.records import identifier
from starlette.testclient import TestClient
from test_projection_contract import outputs, samples
from test_stories import stage

from genealogy.model import read_records, write_record
from genealogy.projection_contract import BASELINE, ENHANCED, STORIES
from genealogy.publication import compile_publications
from genealogy.validation import CorpusValidator
from genealogy.web.app import create_app
from genealogy.web.repository import PostgresStore


def rid(kind, n):
    return identifier(kind, n, historical=True)


PERSON = rid("person", 5)
SOURCE = rid("source", 700)
PAGE = rid("citation", 700)


def withdraw(root, reason, shared=None):
    inputs, _, _ = samples(root, "public")
    corpus = root / "corpus"
    rows = {r["id"]: r for _, r in read_records(corpus)}
    source = dict(rows[rid("source", 600)], id=SOURCE, title="Alabaster ledger")
    page = dict(rows[rid("citation", 600)], id=PAGE, source_id=SOURCE, locator="Copper slip")
    write_record(corpus, source)
    write_record(corpus, page)

    def cite(subject, typ, **changes):
        claim = next(
            r
            for r in rows.values()
            if r.get("subject_id") == subject and r["assertion_type"] == typ
        )
        claim["evidence"][0]["citation_id"] = PAGE
        write_record(corpus, dict(claim, **changes))

    if reason == "eligibility":
        cite(PERSON, "person.death", retired=True, retirement_reason="Unverified date")
        cite(PERSON, "person.name")
    elif reason == "claim":
        # An admin-only death still establishes eligibility.
        cite(PERSON, "person.death", visibility="admin")
    else:
        cite(PERSON, "person.death")
    if reason == "hidden":
        # The importer requires content references to respect declared visibility.
        for row in rows.values():
            if row["id"] == PERSON or row.get("subject_id") == PERSON:
                write_record(corpus, dict(row, visibility="admin"))
    elif reason == "retired":
        write_record(
            corpus, dict(rows[PERSON], retired=True, retirement_reason="Duplicate profile")
        )

    if shared == "claim":
        cite(rid("person", 2), "person.death", visibility="family")
    elif shared == "persona":
        write_record(
            corpus, dict(rows[rid("persona", 1)], id=rid("persona", 700), citation_id=PAGE)
        )
    elif shared == "source":
        page.pop("profile_only")
        write_record(corpus, dict(page, id=rid("citation", 701), locator="Tin slip"))
    return inputs


@pytest.mark.parametrize("profile", [BASELINE, ENHANCED, STORIES])
@pytest.mark.parametrize("reason", ["hidden", "retired", "eligibility", "claim"])
def test_profile_only_withdrawal(tmp_path, profile, reason):
    # Exercise a person-only visibility change directly at the compiler boundary.
    inputs = withdraw(tmp_path, "active" if reason == "hidden" else reason)
    records = CorpusValidator().validate(tmp_path / "corpus", tmp_path / "assets")
    if reason == "hidden":
        next(r for r in records if r["id"] == PERSON)["visibility"] = "admin"
    for doc in compile_publications(records, inputs=inputs, profile=profile)[:2]:
        assert (PERSON in json.dumps(doc)) == (reason == "claim")
        for excluded in (SOURCE, PAGE, "Alabaster ledger", "Copper slip"):
            assert excluded not in json.dumps(doc)


@pytest.mark.parametrize("shared", ["claim", "persona", "source"])
def test_profile_only_surviving_reference(tmp_path, shared):
    inputs = withdraw(tmp_path, "retired", shared)
    for doc in outputs(tmp_path, inputs, STORIES):
        retained = shared != "claim" or doc["audience"] == "family"
        assert (SOURCE in {r["id"] for r in doc["sources"]}) == retained
        assert (PAGE in {r["id"] for r in doc["citations"]}) == (retained and shared != "source")
        if shared == "source":
            assert "Tin slip" in json.dumps(doc)
            assert PAGE not in json.dumps(doc)


@pytest.mark.parametrize("reason", ["hidden", "retired"])
def test_profile_only_reader(tmp_path, database, reason):
    inputs = withdraw(tmp_path, reason)
    death = next(
        r["id"]
        for _, r in read_records(tmp_path / "corpus")
        if r.get("subject_id") == PERSON and r["assertion_type"] == "person.death"
    )
    admin, dsns = database
    stage(tmp_path, inputs, admin, STORIES)
    store = PostgresStore(*dsns)
    for app in (create_app(store=store), create_app(store=store, authorize_family=lambda _: True)):
        with TestClient(app) as client:
            for prefix in ("", "/api"):
                assert client.get(prefix + "/assertions/" + death).status_code == 404
            for route, key, query in (
                ("people", PERSON, "Keelmark"),
                ("sources", SOURCE, "Alabaster"),
            ):
                path = "/" + route
                assert (
                    client.get("/api" + path, params={"q": query, "scope": "all"}).json()["total"]
                    == 0
                )
                for prefix in ("", "/api"):
                    assert client.get(prefix + path + "/" + key).status_code == 404
                    listing = client.get(prefix + path + "?scope=all")
                    assert listing.status_code == 200
                    for excluded in (PERSON, SOURCE, PAGE, "Keelmark", "Alabaster", "Copper slip"):
                        assert excluded not in listing.text


@pytest.mark.parametrize("active", [True, False])
def test_profile_only_source_detail(tmp_path, database, active):
    inputs = withdraw(tmp_path, "active" if active else "retired", "source")
    admin, dsns = database
    stage(tmp_path, inputs, admin, STORIES)
    store = PostgresStore(*dsns)
    for app in (create_app(store=store), create_app(store=store, authorize_family=lambda _: True)):
        with TestClient(app) as client:
            assert client.get("/api/sources?q=Alabaster").json()["total"] == 1
            path = "/sources/" + SOURCE
            detail = client.get("/api" + path)
            html = client.get(path + "#" + PAGE)
            assert html.status_code == detail.status_code == 200
            for response in (html, detail):
                assert "Tin slip" in response.text
                for token in (PAGE, "Copper slip", "Keelmark"):
                    assert (token in response.text) == active
            assert len(detail.json()["citations"]) == 1 + active
            assert len(detail.json()["used_for"]) == int(active)
