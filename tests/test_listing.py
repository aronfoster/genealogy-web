"""Synthetic listing contracts through the importer, audience views and HTTP reader."""

import argparse
from urllib.parse import parse_qs, urlsplit

import pytest
from browser_scenarios.records import identifier
from check_synthetic_browser import materialize
from starlette.testclient import TestClient

from genealogy.auth.http import AuthUnavailable
from genealogy.importer import import_corpus
from genealogy.input_options import load_publication_inputs
from genealogy.model import read_records, write_record
from genealogy.web.app import create_app
from genealogy.web.repository import PostgresStore, Repository


def person(n):
    return identifier("person", n)


@pytest.fixture
def readers(tmp_path, database):
    inputs = load_publication_inputs(
        argparse.Namespace(inputs=materialize(tmp_path, historical=False))
    )
    corpus = tmp_path / "corpus"
    records = [row for _, row in read_records(corpus)]
    # Case-insensitive ties straddle a page boundary in either direction.
    names = {person(n): n for n in range(10, 57)}
    titles = {identifier("source", n): n for n in range(3, 37)}
    for row in records:
        if row.get("assertion_type") == "relationship.parent_child" and row["value"][
            "child_id"
        ] == person(2):
            row["value"]["relationship_kind"] = "unknown"
            write_record(corpus, row)
        if row["id"] in titles:
            n = titles[row["id"]]
            title = {3: "A", 35: "Z"}.get(n, "TIE" if n % 2 else "tie")
            row["title"] = f"Tally %_ {title}"
            if n == 36:
                row["visibility"] = "family"
            write_record(corpus, row)
        if row.get("subject_id") not in names:
            continue
        n = names[row["subject_id"]]
        if row["assertion_type"] == "person.name":
            name = {25: "A", 56: "Z"}.get(n, "TIE" if n % 2 else "tie")
            row["value"]["raw"] = f"Year sample {n}" if n < 25 else f"Tally {name}"
            write_record(corpus, row)
        if row["assertion_type"] == "person.death" and n >= 25:
            year = {25: 1870, 56: 1890}.get(n, 1880)
            row["value"]["date"] = {"raw": str(year), "normalized": f"{year}-01-01"}
            write_record(corpus, row)

    template = next(r for r in records if r.get("assertion_type") == "person.death")
    for n, year, precision in (
        (10, 1700, "after"),
        (11, 1700, "between"),
        (12, 1700, "exact"),  # unknown calendar
        (13, 1700, "exact"),  # candidate only
        (14, 1700, "exact"),  # accepted plus a competing candidate
        (14, 1710, "exact"),
        (15, 1790, "about"),
        (16, 1790, "exact"),
        (17, 1750, "exact"),
        (18, 1810, "exact"),
        (19, 1700, "before"),
        (20, 1700, "exact"),  # raw only
        (21, 1700, "exact"),  # non-Gregorian
        (22, 1740, "exact"),  # only one audience may use this year
        (24, 1710, "exact"),
        (24, 1720, "exact"),
    ):
        date = {"raw": str(year), "precision": precision}
        if n != 20:
            date["normalized"] = f"{year}-03-12"
        if n in (12, 21):
            date["calendar"] = "unknown" if n == 12 else "julian"
        birth = dict(
            template,
            subject_id=person(n),
            id=identifier("assertion", n * 10000 + year),
            assertion_type="person.birth",
            value={"date": date},
            visibility="family" if n == 22 else "public",
        )
        if n == 13 or (n == 14 and year == 1710):
            birth["status"] = "candidate"
        if n == 24:
            birth.update(status="conflicting", conflict_group="cfg_workshop-disputed-year")
        write_record(corpus, birth)

    admin, dsns = database
    import_corpus(
        corpus,
        admin,
        "0" * 40,
        asset_root=tmp_path / "assets",
        build_year=inputs.build_year,
        publication_inputs=inputs,
        name_policy=inputs.name_policy,
    )
    store = PostgresStore(*dsns)
    return TestClient(create_app(store=store)), TestClient(
        create_app(store=store, authorize_family=lambda _: True)
    )


def test_scopes_are_audience_local_and_never_promote_candidates(readers):
    for client, possible in zip(readers, ([88], [88, 89]), strict=True):
        default = client.get("/api/people").json()
        assert (default["scope"], default["sort"], default["total"]) == ("tree", "name_asc", 87)
        assert {s["value"]: s["count"] for s in default["scopes"]} == {
            "tree": 87,
            "possible": len(possible),
            "tree_possible": 87 + len(possible),
            "other": 6,
            "all": 93 + len(possible),
        }
        assert "sort" not in parse_qs(urlsplit(default["next_url"]).query)
        sources = client.get("/api/sources").json()
        assert "sort" not in parse_qs(urlsplit(sources["next_url"]).query)
        assert client.get("/api/people?q=088").json()["total"] == 0
        combined = client.get("/api/people?scope=tree_possible&sort=name_desc").json()
        assert combined["total"] == 87 + len(possible)
        assert combined["scopes"] == default["scopes"]
        other = client.get("/api/people?scope=other&q=Wayfarer&sort=birth_desc").json()
        assert [p["id"] for p in other["people"]] == [person(90)]
        assert [s["count"] for s in other["scopes"]] == [0, 0, 0, 1, 1]
        assert client.get("/api/people?scope=tree_possible&q=Wayfarer").json()["total"] == 0
        assert client.get("/api/people?scope=all&q=Wayfarer").json()["total"] == 1
        candidates = client.get("/api/people?scope=possible&q=member").json()
        assert [row["id"] for row in candidates["people"]] == [person(n) for n in possible]
        assert candidates["total"] == len(possible)
        assert candidates["next"] is candidates["next_url"] is None
        for row in candidates["people"]:
            assert row["membership"]["scope"] == "possible"
            assert not row.get("context")
            links = client.get("/api/family/" + row["id"]).json()
            assert not links["groups"]
            assert links["uncertain"][0]["relationship"] == "Possible spouse"
        page = client.get("/?scope=tree_possible&q=088&sort=birth_desc").text
        assert '<span class="badge alternatives">Possible family connection</span>' in page
        assert "Spouse of" not in page
        empty = client.get("/people?scope=possible&q=Wayfarer").text
        assert "No matching people" in empty and "Next page" not in empty
        assert 'value="possible" selected>Possible connections only (0)' in empty
        assert "Other people in records (1)" in empty
        source = client.get("/sources?q=tally&kind=website&sort=title_desc&offset=25").text
        assert 'value="website" selected>' in source
        assert 'href="?q=tally&amp;sort=title_desc">Show all types' in source
        assert 'href="?kind=website&amp;sort=title_desc">Clear search' in source


def test_facets_reauthorize_each_request(readers, database):
    _, dsns = database
    approved = True

    def authorize(_):
        if approved is None:
            raise AuthUnavailable()
        return approved

    client = TestClient(create_app(store=PostgresStore(*dsns), authorize_family=authorize))
    for path, facet in (
        ("/people?scope=other&q=089", "scopes"),
        ("/sources?kind=research_report&q=tally", "kinds"),
    ):
        approved = True
        api = "/api" + path
        family = client.get(api).json()
        approved = False
        public = client.get(api).json()
        assert public["audience"] == "public"
        assert family[facet] != public[facet] == readers[0].get(api).json()[facet]
        approved = None
        denied = client.get(api)
        assert denied.status_code == 503 and set(denied.json()) == {"error"}
        fallback = client.get(path).text
        assert 'data-listing-audience="public"' in fallback
        assert "listing.js" not in fallback
        assert ("Possible connections only (0)" if facet == "scopes" else "(33)") in fallback


def test_years_keep_uncertainty_and_unknowns_last(readers):
    for family, client in enumerate(readers):
        unknown = [10, 11, 12, 13, 14] + ([19, 20, 21, 23, 24] if family else list(range(19, 25)))
        earliest = [22] if family else []
        for sort, known in (
            ("birth_asc", earliest + [17, 16, 15, 18]),
            ("birth_desc", [18, 16, 15, 17] + earliest),
        ):
            data = client.get("/api/people", params={"sort": sort, "q": "year sample"}).json()
            assert [p["id"] for p in data["people"]] == [person(n) for n in known + unknown]
            approximate = next(p for p in data["people"] if p["id"] == person(15))
            assert "Born c. 1790" in approximate["compact_dates"]


def test_stable_pages_and_literal_filters(readers):
    public, family = readers
    for listing, filters, field, low, high in (
        ("people", {"q": "tally", "scope": "tree_possible"}, "name", 25, 56),
        ("people", {"q": "tally", "scope": "tree_possible"}, "death", 25, 56),
        ("sources", {"q": "%_ tally", "kind": "research_report"}, "title", 3, 35),
    ):
        url = "/api/" + listing
        for direction in ("asc", "desc"):
            params = {**filters, "sort": field + "_" + direction}
            first = public.get(url, params=params).json()
            assert (first["next"], first["previous"], first["total"]) == (25, None, high - low + 1)
            assert first["sort"] == params["sort"]
            assert parse_qs(urlsplit(first["next_url"]).query) == {
                k: [v] for k, v in dict(params, offset="25").items()
            }
            last = public.get(first["next_url"]).json()
            assert (last["next"], last["previous"], last["total"]) == (None, 0, first["total"])
            assert public.get(last["previous_url"]).json()[listing] == first[listing]
            ends = [low, high] if direction == "asc" else [high, low]
            order = [ends[0], *range(low + 1, high), ends[1]]
            kind = "person" if listing == "people" else "source"
            assert [r["id"] for r in first[listing] + last[listing]] == [
                identifier(kind, n) for n in order
            ]
            if listing == "sources":
                assert first["kinds"] == last["kinds"]
                assert family.get(url, params=params).json()["total"] == first["total"] + 1
            beyond = public.get(url, params=dict(params, offset=100)).json()
            facet = "scopes" if listing == "people" else "kinds"
            assert first[facet] == last[facet] == beyond[facet]
            assert not beyond[listing] and beyond["total"] == first["total"]
            assert beyond["previous"] == 75
            assert parse_qs(urlsplit(beyond["previous_url"]).query)["offset"] == ["75"]
            assert beyond["next"] is beyond["next_url"] is None


def test_owner_search_returns_name_ordered_person_documents(readers, database):
    _, dsns = database
    with PostgresStore(*dsns).open("family") as repo:
        assert repo.search("Wayfarer", 0) == [repo.get(person(90), ["people"])]
        rows = repo.search("tally", 0) + repo.search("tally", 26)
        assert [r["id"] for r in rows] == [person(n) for n in range(25, 57)]


def test_invalid_repository_sorts():
    repo = Repository(None, "public")
    with pytest.raises(ValueError):
        repo.people_page("", 0, "tree", "name_up")
    with pytest.raises(ValueError):
        repo.sources("", "", 0, "title_down")


def test_invalid_listing_options_rejected_before_access():
    client = TestClient(
        create_app(store=object(), authorize_family=lambda _: pytest.fail("access"))
    )
    for path in ("/", "/people", "/api/people", "/sources", "/api/sources"):
        invalid = "birth_asc" if "sources" in path else "title_desc"
        field = "title" if "sources" in path else "name"
        for sort in ("", invalid, "unknown", f"{field}_desc&sort={field}_asc"):
            assert client.get(f"{path}?sort={sort}").status_code == 400
        if "sources" not in path:
            for scope in ("", "unknown", "tree&scope=all"):
                assert client.get(f"{path}?scope={scope}").status_code == 400


def test_rendered_parent_labels(readers):
    for client in readers:
        for subject, role in ((1, "Child"), (2, "Parent")):
            for route in ("people", "family"):
                response = client.get(f"/{route}/{person(subject)}")
                assert response.status_code == 200
                assert f'<p class="relationship-label">{role}</p>' in response.text
                assert "type of relationship not recorded" not in response.text
                assert "Unknown relationship" not in response.text
