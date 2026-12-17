"""Use independently cited invented material for same-audience controls."""

from browser_scenarios.records import identifier
from route_dependencies import dependencies
from test_projection_contract import outputs
from test_stories import STORIES, approve, setup_story

from genealogy.model import read_records, write_record


def rid(kind, n):
    return identifier(kind, n, historical=True)


def independent_story(root, audience):
    inputs, story, asset = setup_story(root, audience)
    corpus = root / "corpus"
    rows = {r["id"]: r for _, r in read_records(corpus)}
    source = dict(rows[rid("source", 600)], id=rid("source", 900), title="Independent register")
    source.pop("profile_only")
    page = dict(
        rows[rid("citation", 600)],
        id=rid("citation", 900),
        source_id=source["id"],
        locator="Pier 17",
    )
    page.pop("locations")
    persona = dict(
        rows[rid("persona", 1)],
        id=rid("persona", 900),
        citation_id=page["id"],
        raw_name="Pier keeper",
        visibility=audience,
    )
    entry = dict(
        rows[rid("assertion", 1)],
        id=rid("assertion", 900),
        subject_id=persona["id"],
        value={"raw": "Pier keeper"},
        visibility=audience,
    )
    entry["evidence"][0]["citation_id"] = page["id"]
    person = dict(rows[rid("person", 5)], id=rid("person", 900), visibility=audience)
    for row in (source, page, persona, entry, person):
        write_record(corpus, row)
    for number, kind in enumerate(("person.name", "person.death"), 901):
        claim = next(
            r
            for r in rows.values()
            if r.get("subject_id") == rid("person", 5) and r["assertion_type"] == kind
        )
        claim.update(
            id=rid("assertion", number),
            subject_id=person["id"],
            dependencies=[entry["id"]],
            visibility=audience,
        )
        claim["evidence"][0]["citation_id"] = page["id"]
        if kind == "person.name":
            claim["value"] = {"raw": "Pier keeper"}
        write_record(corpus, claim)
    other = dict(
        story,
        id=rid("narrative", 900),
        title="The pier register",
        subjects=[person["id"]],
        assertions=[],
        body=f"The boat arrived early. [[{page['id']}]]",
        story=dict(story["story"], figures=[]),
    )
    approve(other, audience, corpus)
    write_record(corpus, other)
    return inputs, story, asset, other


def test_direct_routes(tmp_path):
    inputs, story, asset, other = independent_story(tmp_path, "public")
    for doc in outputs(tmp_path, inputs, STORIES):
        paths = dependencies(doc, doc["audience"])
        group = paths["/stories/" + story["id"]]
        assert {
            story["id"],
            *story["subjects"],
            asset["id"],
            asset["source_id"],
            rid("citation", 600),
        } <= group
        assert group.isdisjoint(paths["/stories/" + other["id"]])
        assert group <= paths["/sources/" + rid("source", 3)]
        assert paths["/api/sources/" + rid("source", 3)] == {rid("source", 3)}
        assert "/api/people" not in paths and "/stories" not in paths


def test_review_boundary(tmp_path):
    import asyncio

    import pytest
    from route_dependencies import refine

    from genealogy.projection_contract import COLLECTIONS

    inputs, story, _, _ = independent_story(tmp_path, "public")
    doc = outputs(tmp_path, inputs, STORIES)[0]
    items = sorted(r["id"] for category in COLLECTIONS for r in doc[category])
    coverage = dict(items=items, results={"key": "audience"})

    def check(row, reviewed, recovery=False):
        return asyncio.run(
            refine(
                None,
                row,
                None,
                {},
                "public",
                {"public": doc},
                dict(recovery=recovery, projection_profile=STORIES),
                reviewed=reviewed,
            )
        )

    assert check(coverage, set()) == coverage
    assert check(coverage, {story["id"]}) == coverage
    assert check(coverage, set(items), True) == coverage
    with pytest.raises(ValueError, match="membership"):
        check(coverage | dict(items=items[:-1]), set(items))
    with pytest.raises(ValueError, match="original"):
        check(coverage | dict(results={"key": []}), set(items))
