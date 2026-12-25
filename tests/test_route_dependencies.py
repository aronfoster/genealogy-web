"""Use independently cited invented material for same-audience controls."""

import hashlib
from pathlib import Path

import pytest
from browser_scenarios.records import identifier
from route_dependencies import dependencies
from test_projection_contract import outputs
from test_stories import STORIES, approve, setup_story

from genealogy.model import read_records, write_record


def rid(kind, n):
    return identifier(kind, n, historical=True)


def fixture_pair():
    scripts = Path(__file__).resolve().parents[1] / "scripts"
    return {
        name: hashlib.sha256((scripts / name).read_bytes()).hexdigest()
        for name in ("split_gateway.py", "split_serving.py")
    }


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


class Native:
    VARIANTS = [("GET", ()), ("HEAD", ())]

    async def request(self, app, path, state, *, family, method, headers):
        assert not family
        return None, None, f"{method} {path}", None


def test_refine_measured_results(tmp_path, monkeypatch):
    import asyncio

    import route_dependencies as routes

    from genealogy.projection_contract import COLLECTIONS

    inputs, story, asset, other = independent_story(tmp_path, "public")
    doc = outputs(tmp_path, inputs, STORIES)[0]
    # This second source and its portrait have no link to the workshop except
    # the identical bytes. Neither URL can escape a restriction on the first.
    alias = dict(doc["assets"][0], id=rid("asset", 920), source_id=rid("source", 2))
    assert alias["sha256"] == asset["sha256"]
    doc["assets"].append(alias)
    items = sorted(r["id"] for c in COLLECTIONS for r in doc[c])
    paths = dependencies(doc, "public")
    original = {f"GET {path}": "audience" for path in paths}
    original.update(
        {f"HEAD {path}": "audience" for path in paths if path.startswith("/portraits/")}
    )
    original["GET /stories"] = "audience"

    def measure(results):
        coverage = dict(items=items, results=results)
        return asyncio.run(
            routes.refine(
                Native(),
                coverage,
                None,
                {},
                "public",
                {"public": doc},
                dict(recovery=False, projection_profile=STORIES),
                reviewed=set(items),
            )
        )["results"]

    first = "/stories/" + story["id"]
    second = "/stories/" + other["id"]
    measured = measure(original)
    assert set(original.values()) == {"audience"}
    assert measured.keys() == original.keys()
    assert measured["GET /stories"] == "audience"
    assert measured["GET " + first] == sorted(paths[first])
    assert measured["GET " + second] == sorted(paths[second])
    assert paths[first].isdisjoint(paths[second])
    for aid in (asset["id"], alias["id"]):
        for method in ("GET", "HEAD"):
            for suffix in ("", "/thumbnail"):
                refs = measured[f"{method} /portraits/public/{aid}{suffix}"]
                assert refs == sorted(paths[first])
                assert {asset["id"], alias["id"], alias["source_id"]} <= set(refs)

    changed = original.copy()
    del changed["GET " + first]
    with pytest.raises(ValueError, match="native measurement changed"):
        measure(changed)

    with monkeypatch.context() as m:
        m.setattr(routes, "MAX_EXTRA_BYTES", 1)
        assert measure(original) == original
    monkeypatch.setattr(routes, "MAX_COMPONENT", 1)
    limited = measure(original)
    source = rid("source", 3)
    assert limited["GET /sources/" + source] == "audience"
    assert limited["GET /api/sources/" + source] == [source]
    assert limited["GET " + first] == "audience"


def test_protected_review(tmp_path):
    from route_review import checked, prepare

    from genealogy.projection_contract import COLLECTIONS

    inputs, story, asset, other = independent_story(tmp_path, "public")
    doc, family = outputs(tmp_path, inputs, STORIES)
    records = {r["id"]: r for _, r in read_records(tmp_path / "corpus")}
    ids = sorted(r["id"] for c in COLLECTIONS for r in doc[c])
    pin = dict(recovery=False, projection_profile=STORIES, epoch=5)
    generation = "a" * 64
    path = "/stories/" + other["id"]
    selected = dependencies(doc, "public")[path]
    # The projection omits a permission edge across otherwise isolated stories.
    person = other["subjects"][0]
    records[asset["id"]]["portrait"]["depicted_people"].append(person)
    review = prepare(generation, "public", doc, pin, records, reviewed=selected, extra_links=())
    approved, links = checked(review, generation, "public", doc, pin, ids)
    assert (asset["id"], person) in links
    assert (rid("assertion", 901), rid("assertion", 900)) in links
    joined = dependencies(doc, "public", links)
    assert story["id"] in joined[path] and not joined[path] <= approved
    assert other["id"] in joined["/stories/" + story["id"]]
    for row, gen, scope, view, reader in [
        (review, "b" * 64, "public", doc, pin),
        (review, generation, "family", family, pin),
        (review, generation, "public", doc, pin | dict(epoch=6)),
        (review, generation, "public", doc | dict(people=[]), pin),
        (review | dict(links=[]), generation, "public", doc, pin),
        (review | dict(reviewed=ids), generation, "public", doc, pin),
    ]:
        with pytest.raises(ValueError, match="stale"):
            checked(row, gen, scope, view, reader, ids)
    with pytest.raises(ValueError, match="untracked"):
        prepare(
            generation,
            "public",
            doc,
            pin,
            records,
            reviewed=selected,
            extra_links=((person, "absent"),),
        )


def hidden_support(root):
    rows = {r["id"]: r for _, r in read_records(root / "corpus")}
    hidden = dict(rows[rid("assertion", 900)], id=rid("assertion", 903), visibility="admin")
    hidden["value"] = {"raw": "Confidential alias"}
    claim = rows[rid("assertion", 901)]
    claim["dependencies"].append(hidden["id"])
    write_record(root / "corpus", hidden)
    write_record(root / "corpus", claim)
    return hidden["id"]


def test_hidden_support(tmp_path):
    import json

    from route_review import prepare

    inputs, _, asset, other = independent_story(tmp_path, "public")
    hidden = hidden_support(tmp_path)
    records = {r["id"]: r for _, r in read_records(tmp_path / "corpus")}
    for doc in outputs(tmp_path, inputs, STORIES):
        scope = doc["audience"]
        selected = dependencies(doc, scope)["/stories/" + other["id"]]

        def review():
            return prepare("a" * 64, scope, doc, {}, records, reviewed=selected, extra_links=())

        result = review()
        assert hidden not in json.dumps([doc, result])
        assert selected - set(result["reviewed"]) == {rid("assertion", 901)}
        assert [rid("assertion", 901), rid("assertion", 900)] in result["links"]
        for key, change in [
            (asset["id"], dict(portrait=None)),
            (asset["id"], dict(portrait=dict(depicted_people=None))),
            (asset["id"], dict(portrait=dict(depicted_people=["absent"]))),
            (rid("assertion", 901), dict(dependencies=None)),
            (rid("assertion", 901), dict(dependencies=["missing"])),
        ]:
            original = records[key]
            records[key] = original | change
            with pytest.raises(ValueError):
                review()
            records[key] = original


@pytest.mark.parametrize("hidden", [False, True])
def test_installed_measurement(tmp_path, database, monkeypatch, hidden):
    """Run the paired native worker path in public CI without a host receiver."""
    import asyncio
    from contextlib import ExitStack, nullcontext

    import split_routes
    from route_review import prepare
    from test_stories import stage

    from genealogy.web.app import create_app
    from genealogy.web.repository import PostgresStore

    monkeypatch.chdir(tmp_path)
    inputs, story, asset, other = independent_story(tmp_path, "public")
    if hidden:
        hidden_support(tmp_path)
    admin, dsns = database
    docs = {d["audience"]: d for d in stage(tmp_path, inputs, admin, STORIES)}
    (tmp_path / "portraits").symlink_to(tmp_path / "assets")
    records = {r["id"]: r for _, r in read_records(tmp_path / "corpus")}
    generation = "a" * 64
    pin = dict(epoch=5, projection_profile=STORIES, recovery=False)
    path = "/stories/" + other["id"]
    control = "/api/sources/" + rid("source", 3)
    paths = dependencies(docs["public"], "public")
    selected = paths[path] | paths[control]

    with ExitStack() as stack:
        store = PostgresStore(*dsns)
        views = {a: stack.enter_context(store.open(a)) for a in docs}
        tokens = {a: view.listing_token() for a, view in views.items()}

        class Snapshot:
            def open(self, audience):
                return nullcontext(views[audience])

        app = create_app(
            store=Snapshot(),
            authorize_family=lambda req: bool(req.cookies.get("session")),
            portrait_root=tmp_path / "portraits",
        )
        apps = {a: (app, {}) for a in docs}

        def measure(links, wrong=False, pair=None):
            review = prepare(
                generation,
                "public",
                docs["public"],
                pin,
                records,
                reviewed=selected,
                extra_links=links,
            )
            inventory = dict(
                assets=[asset["id"]],
                stories=[story["id"], other["id"]],
                generation=generation,
                route_reviews={"public": review},
            )
            approvals = {"public": "0" * 64 if wrong else review["binding"]}
            return asyncio.run(
                split_routes.measure_reader(
                    apps,
                    tokens,
                    docs,
                    inventory,
                    pin,
                    accepted_reviews=approvals,
                    accepted_pair=fixture_pair() if pair is None else pair,
                )
            )

        for name in fixture_pair():
            with pytest.raises(ValueError, match="serving pair"):
                measure((), pair=fixture_pair() | {name: "0" * 64})
        for name in ("Policy", "RouteResult", "eligible"):
            with monkeypatch.context() as m:
                # Simulate a stale imported helper despite matching files on disk.
                m.setattr(split_routes.split_gateway, name, object())
                with pytest.raises(ValueError, match="serving pair"):
                    measure(())
        with pytest.raises(ValueError, match="unapproved"):
            measure((), wrong=True)
        exact = measure(())
        _, _, key, _ = asyncio.run(split_routes.request(app, path, {}))
        assert exact["public"]["results"][key] == ("audience" if hidden else sorted(paths[path]))
        _, _, independent, _ = asyncio.run(split_routes.request(app, control, {}))
        assert exact["public"]["results"][independent] == sorted(paths[control])
        assert not (tmp_path / "fence.json").exists() and not (tmp_path / "fence.lock").exists()
        assert set(exact["family"]["results"].values()) == {"audience"}
        joined = measure(((other["subjects"][0], asset["id"]),))
        assert joined["public"]["results"][key] == "audience"
