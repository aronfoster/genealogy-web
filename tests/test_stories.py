"""A single invented letter through the producer, SQL audience views and reader."""

import copy
import hashlib
import json
import os
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path

import pytest
from browser_scenarios.records import identifier
from markupsafe import escape
from starlette.testclient import TestClient
from test_projection_contract import TARGET, outputs, png, samples

from genealogy.importer import import_corpus
from genealogy.model import canonical_bytes, read_records, write_record
from genealogy.projection_contract import (
    BASELINE,
    COLLECTIONS,
    ENHANCED,
    STORIES,
    assertion_subjects,
    descriptor,
    digest,
    validate_output,
)
from genealogy.stories import review_digest
from genealogy.validation import CorpusInvalid, CorpusValidator
from genealogy.web.app import create_app
from genealogy.web.repository import PostgresStore

EXAMPLE = Path(__file__).parent / "fixtures/stories/workshop-letter.json"


def approve(row, audience, corpus):
    indexed = {r["id"]: r for _, r in read_records(corpus)}
    row["visibility"] = audience
    row["story"]["review"] = {"audience": audience, "sha256": review_digest(row, audience, indexed)}


def setup_story(root, audience, *, keep_photo_claim=False):
    inputs, _, asset = samples(root, audience)
    # A group photograph can belong solely to a story. Its cited source page
    # already has independent publication rights in this synthetic collection.
    corpus = root / "corpus"
    if not keep_photo_claim:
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


def stage(tmp_path, inputs, admin, profile, *, expected_counts=None):
    docs = outputs(tmp_path, inputs, profile)
    raw = canonical_bytes(descriptor(*docs, profile, TARGET, inputs.digest))
    counts = import_corpus(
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
    if expected_counts is not None:
        assert expected_counts.items() <= counts.items()
    return docs


def assert_image_denied(client, url):
    for response in (
        client.get(url),
        client.head(url),
        client.get(url, headers={"Range": "bytes=0-3"}),
    ):
        assert response.status_code == 404
        assert "content-range" not in response.headers
        assert "image/png" not in response.headers["content-type"]
        assert "private" in response.headers["cache-control"]
        assert "no-store" in response.headers["cache-control"]
        assert response.headers["vary"] == "Cookie, Authorization"


@pytest.mark.parametrize("audience", ["family", "public"])
@pytest.mark.parametrize(
    "caption, credited",
    [
        ("A view\nWorkshop artist", True),
        ("Workshop artist\n", True),
        ("A view\nWorkshop artist\n", True),
        ("A view\r\nWorkshop artist\r\n", True),
        ("A view\nWorkshop artist\n\n", False),
        ("A view\nWorkshop artist\r\n\r\n", False),
        ("A view\nWorkshop artist \r\n", False),
        ("A view by Workshop artist\n", False),
        ("A view\nWorkshop artist\r", False),
    ],
)
def test_story_caption_credit(tmp_path, audience, caption, credited):
    inputs, row, asset = setup_story(tmp_path, audience)
    row["story"]["figures"][0]["caption"] = caption
    approve(row, audience, tmp_path / "corpus")
    write_record(tmp_path / "corpus", row)
    docs = {doc["audience"]: doc for doc in outputs(tmp_path, inputs, STORIES)}

    class Store:
        @contextmanager
        def open(self, selected):
            assert selected == audience
            yield self

        def get(self, rid, categories):
            return next((r for c in categories for r in docs[audience][c] if r["id"] == rid), None)

        def claims(self, ids):
            return [
                dict(r, collection="assertions")
                for r in docs[audience]["assertions"]
                if r["subject_id"] in ids
            ]

    client = TestClient(create_app(store=Store(), authorize_family=lambda _: audience == "family"))
    response = client.get("/stories/" + row["id"])
    assert response.status_code == 200
    credit = "" if credited else "Workshop artist · "
    citation = row["story"]["figures"][0]["citation_id"]
    link = f'<a href="/sources/{asset["source_id"]}#{citation}">'
    assert f"<figcaption>{caption}<small>{credit}{link}" in response.text


@pytest.mark.parametrize("audience", ["family", "public"])
def test_story_database_reader(tmp_path, database, audience):
    inputs, row, asset = setup_story(tmp_path, audience)
    admin, dsns = database
    session = {"approved": False}
    # Configure document delivery so denial of the private original tests the
    # audience/rights boundary even on installations with working downloads.
    original_id = identifier("asset", 935, historical=True)
    original_bytes = b"Invented private album PDF"
    checksum = hashlib.sha256(original_bytes).hexdigest()
    (tmp_path / "assets" / checksum).write_bytes(original_bytes)
    original = {
        **asset,
        "id": original_id,
        "visibility": "admin",
        "label": "Private original",
        "media_type": "application/pdf",
        "rights_basis": "unknown",
        "redistribution": "restricted",
        "storage_key": checksum,
        "sha256": checksum,
        "byte_size": len(original_bytes),
    }
    del original["portrait"]
    write_record(tmp_path / "corpus", original)
    client = TestClient(
        create_app(
            store=PostgresStore(*dsns),
            authorize_family=lambda _: session["approved"],
            asset_url=lambda *_: "https://example.invalid/permitted-download",
            portrait_root=tmp_path / "assets",
        )
    )

    corpus = tmp_path / "corpus"
    row["body"] += (
        "\n\nAn editorial mark reads <i>water</i>. ![link](https://example.invalid/image)"
    )
    row["story"]["figures"][0]["caption"] += (
        " <script>privateMark()</script> [note](javascript:void(0))"
    )
    approve(row, audience, corpus)
    write_record(corpus, row)
    path = "/stories/" + row["id"]
    page = row["story"]["figures"][0]["citation_id"]
    for profile in (BASELINE, ENHANCED):
        for doc in stage(tmp_path, inputs, admin, profile):
            assert row["id"] not in str(doc) and asset["id"] not in str(doc)
        assert client.get(path).status_code == 404

    for doc in stage(tmp_path, inputs, admin, STORIES):
        validate_output(doc, doc["audience"], STORIES)
        assert "sha256" not in str([s["story"] for s in doc["narratives"] if "story" in s])
    for signed_in in (True, False):
        session["approved"] = signed_in
        visible = signed_in or audience == "public"
        story = client.get(path)
        if not signed_in:
            assert_image_denied(client, "/portraits/family/" + asset["id"])
        if audience == "family":
            assert_image_denied(client, "/portraits/public/" + asset["id"])
        assert story.status_code == (200 if visible else 404)
        catalogue = client.get("/stories")
        assert (row["title"] in catalogue.text) is visible
        for response in (story, catalogue):
            assert "private" in response.headers["cache-control"]
            assert "no-store" in response.headers["cache-control"]
            assert response.headers["vary"] == "Cookie, Authorization"
        if not visible:
            assert row["title"] not in story.text
            assert asset["id"] not in story.text
        assert ('href="/stories"' in client.get("/about").text) is visible
        assert ('href="/stories"' in client.get("/access").text) is (audience == "public")
        assert '<nav aria-label="Main">' not in client.get("/missing").text
        assert (
            client.get("/api/people", params={"q": "We lifted", "scope": "all"}).json()["people"]
            == []
        )
        assert client.get("/api/sources", params={"q": "We lifted"}).json()["sources"] == []
        assert client.get("/sitemap.xml").status_code == 404
        assert client.get("/assets/" + asset["id"]).status_code == 404
        assert client.get("/assets/" + original_id, follow_redirects=False).status_code == 404
        assert original_id not in client.get("/api/sources/" + asset["source_id"]).text
        assert "noindex" in story.headers["x-robots-tag"]
        for subject in row["subjects"]:
            assert (path in client.get("/people/" + subject).text) is visible
            assert "We lifted" not in client.get("/api/people/" + subject).text
        if visible:
            assert "&lt;i&gt;water&lt;/i&gt;" in story.text and 'src="https://' not in story.text
            assert "<h2>From the workshop letter</h2>" in story.text
            assert "<blockquote>One lamp above the door,\ntwo shadows" in story.text
            assert "&lt;script&gt;privateMark()&lt;/script&gt;" in story.text
            assert (
                "<script>privateMark()" not in story.text and 'href="javascript:' not in story.text
            )
            assert "Workshop artist" in story.text and "#" + page in story.text
            assert all("/people/" + p in story.text for p in row["subjects"])
            scope = "family" if signed_in else "public"
            image = "/portraits/" + scope + "/" + asset["id"]
            response = client.get(image)
            assert image in story.text and response.content == png()
            assert "no-store" in response.headers["cache-control"]
            assert response.headers["vary"] == "Cookie, Authorization"
            partial = client.get(image, headers={"Range": "bytes=0-3"})
            assert partial.status_code == 206 and partial.content == png()[:4]
            assert partial.headers["cache-control"] == response.headers["cache-control"]
            assert partial.headers["vary"] == response.headers["vary"]
    session["approved"] = True
    assert client.get(path + "?public=1").status_code == (200 if audience == "public" else 404)
    second = copy.deepcopy(row)
    second.update(id=identifier("narrative", 641, historical=True), title="Another workshop letter")
    approve(second, audience, corpus)
    write_record(corpus, second)
    row["story"].pop("review")
    write_record(corpus, row)
    stage(tmp_path, inputs, admin, STORIES)
    image = "/portraits/family/" + asset["id"]
    assert client.get(path).status_code == 404
    assert client.get("/stories/" + second["id"]).status_code == 200
    assert client.get(image).content == png()
    second["story"].pop("review")
    write_record(corpus, second)
    stage(tmp_path, inputs, admin, STORIES)
    assert client.get(path).status_code == 404 and row["title"] not in client.get("/stories").text
    assert row["title"] not in client.get("/api/people/" + row["subjects"][0]).text
    assert_image_denied(client, image)
    assert_image_denied(client, "/portraits/public/" + asset["id"])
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


@pytest.mark.parametrize("dependency", ["claim", "figure", "both"])
def test_living_consent_must_cover_the_letter_itself(tmp_path, dependency):
    from genealogy.policy import effective_visibility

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
    if dependency == "claim":
        row["story"]["figures"] = []
        row["body"] = row["body"].replace("[[ast_01755555-1111-7000-8000-000000000258]]", "")
    elif dependency == "figure":
        row["assertions"] = []
        row["body"] = row["body"].split("Editorial note:")[0]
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
        if expect_family:
            records = [r for _, r in read_records(corpus)]
            assert effective_visibility(records, inputs.build_year)[row["id"]] == "family"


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


@pytest.mark.parametrize("state", ["rejected", "retired", "superseded"])
def test_shared_page_survives_unselected_profile_claim(tmp_path, state):
    inputs, row, asset = setup_story(tmp_path, "family", keep_photo_claim=True)
    corpus = tmp_path / "corpus"
    original = identifier("assertion", 601, historical=True)
    claim = json.loads((corpus / "assertion" / (original + ".json")).read_text())
    if state == "retired":
        claim.update(retired=True, retirement_reason="Private research correction")
    elif state == "superseded":
        claim.update(
            id=identifier("assertion", 910, historical=True), supersedes=original, status="rejected"
        )
    else:
        claim["status"] = "rejected"
    write_record(corpus, claim)
    page = row["story"]["figures"][0]["citation_id"]
    for doc in outputs(tmp_path, inputs, ENHANCED):
        assert page not in str(doc)
    public, family = outputs(tmp_path, inputs, STORIES)
    assert page not in str(public) and row["id"] in str(family)
    assert asset["id"] in str(family) and "profile_photo" not in str(family)
    # A still-reviewed story cannot retain a page when its derivative loses rights.
    grant_path = next((corpus / "consent").glob("*000000000259.json"))
    grant = json.loads(grant_path.read_text())
    write_record(corpus, {**grant, "decision": "withdraw"})
    denied = outputs(tmp_path, inputs, STORIES)[1]
    assert all(rid not in str(denied) for rid in (page, asset["id"], asset["source_id"], row["id"]))
    write_record(corpus, grant)
    # Withdrawing the authorizing story restores the old pruning decision.
    row["story"].pop("review")
    write_record(corpus, row)
    for doc in outputs(tmp_path, inputs, STORIES):
        assert all(
            rid not in str(doc) for rid in (page, asset["id"], asset["source_id"], row["id"])
        )


def test_draft_cannot_retain_profile_only_page(tmp_path):
    inputs, row, asset = setup_story(tmp_path, "family")
    corpus = tmp_path / "corpus"
    cid = row["story"]["figures"][0]["citation_id"]
    page = json.loads((corpus / "citation" / (cid + ".json")).read_text())
    write_record(corpus, {**page, "profile_only": True})
    for reviewed in [True, False]:
        if reviewed:
            approve(row, "family", corpus)
        else:
            row["story"].pop("review")
        write_record(corpus, row)
        for doc in outputs(tmp_path, inputs, STORIES):
            assert cid not in str(doc) and row["id"] not in str(doc) and asset["id"] not in str(doc)


@pytest.mark.parametrize(
    "rule",
    [
        "figure_not_portrait",
        "figure_source_mismatch",
        "figure_people_not_subjects",
        "review_audience_mismatch",
    ],
)
def test_story_authoring_diagnostics(tmp_path, rule):
    inputs, row, asset = setup_story(tmp_path, "family")
    corpus = tmp_path / "corpus"
    if rule == "figure_not_portrait":
        del asset["portrait"]
        write_record(corpus, asset)
    elif rule == "figure_source_mismatch":
        row["story"]["figures"][0]["citation_id"] = identifier("citation", 1, historical=True)
    elif rule == "figure_people_not_subjects":
        row["subjects"].pop()
    else:
        row["visibility"] = "admin"
    write_record(corpus, row)
    validator = CorpusValidator()
    validator.validate(corpus, tmp_path / "assets")
    assert "story." + rule in {w.rule_id for w in validator.warnings if w.entity_id == row["id"]}
    assert row["id"] not in str(outputs(tmp_path, inputs, STORIES))


def test_private_review_and_status_commands(tmp_path, database):
    inputs, row, asset = setup_story(tmp_path, "family")
    corpus = tmp_path / "corpus"
    row["story"].pop("review")
    path = write_record(corpus, row)

    def run(*args):
        return subprocess.run(
            [sys.executable, "-m", "genealogy.cli", *args],
            capture_output=True,
            text=True,
            check=True,
        )

    review = run("story-review", corpus, row["id"], "--audience", "family")
    assert json.loads(path.read_text()) == row
    proposed = json.loads(review.stdout)

    def compile_status():
        result = run(
            "compile",
            corpus,
            tmp_path / "projection.json",
            "--audience",
            "family",
            "--asset-root",
            tmp_path / "assets",
            "--inputs",
            tmp_path / "inputs.json",
            "--projection-profile",
            STORIES,
            "--story-status",
        )
        assert row["title"] not in result.stderr
        return json.loads(result.stderr.splitlines()[-1])[row["id"]], json.loads(
            (tmp_path / "projection.json").read_text()
        )

    assert compile_status()[0] == "draft"
    write_record(corpus, proposed)
    assert compile_status()[0] == "published"
    source = json.loads((corpus / "source" / (asset["source_id"] + ".json")).read_text())
    write_record(corpus, {**source, "title": "Updated workshop description"})
    state, doc = compile_status()
    assert state == "stale_review" and row["id"] not in str(doc)
    write_record(corpus, source)
    grant = next((corpus / "consent").glob("*000000000259.json"))
    write_record(corpus, {**json.loads(grant.read_text()), "decision": "withdraw"})
    assert compile_status()[0] == "withheld_ineligible"
    stage(
        tmp_path,
        inputs,
        database[0],
        STORIES,
        expected_counts={
            "family_stories_stale_review": 0,
            "family_stories_withheld_ineligible": 1,
            "public_stories_withheld_ineligible": 0,
        },
    )


@pytest.mark.skipif(not os.getenv("STORY_CHROME"), reason="set STORY_CHROME to a Chrome executable")
def test_long_story_layout(tmp_path, database):
    from playwright.sync_api import sync_playwright

    inputs, row, asset = setup_story(tmp_path, "public")
    corpus = tmp_path / "corpus"
    blob = png(size=960)
    checksum = hashlib.sha256(blob).hexdigest()
    (tmp_path / "assets" / checksum).write_bytes(blob)
    asset.update(sha256=checksum, storage_key=checksum, byte_size=len(blob))
    write_record(corpus, asset)
    figure = row["story"]["figures"][0]
    figure["caption"] = "Proof    one\n" + "Mill" * 45
    row["body"] = "The water rose along the bank.\n\n" * 60 + row["body"]
    approve(row, "public", corpus)
    write_record(corpus, row)
    admin, dsns = database
    stage(tmp_path, inputs, admin, STORIES)
    app = create_app(store=PostgresStore(*dsns), portrait_root=tmp_path / "assets")
    with TestClient(app) as client, sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=os.environ["STORY_CHROME"])
        page = browser.new_page()

        def serve(route):
            response = client.get(route.request.url)
            route.fulfill(
                status=response.status_code, headers=response.headers, body=response.content
            )

        page.route("**/*", serve)
        for width in (1280, 320):
            page.set_viewport_size({"width": width, "height": 740})
            page.goto("http://testserver/stories/" + row["id"])
            image = page.locator("figure img")
            image.scroll_into_view_if_needed()
            image.evaluate("img => img.decode()")
            assert image.get_attribute("alt") == figure["alt"]
            assert image.evaluate("img => img.naturalWidth === 960 && img.width === img.height")
            assert image.bounding_box()["width"] <= width
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            caption = page.locator("figcaption")
            assert caption.inner_text().startswith(figure["caption"] + "\nWorkshop artist · ")
            caption.locator("a").click()
            assert page.locator(".citation:target").get_attribute("id") == figure["citation_id"]
        browser.close()


def test_album_letter_and_catalogue_pagination(tmp_path, database):
    inputs, _, asset = setup_story(tmp_path, "family")
    corpus = tmp_path / "corpus"
    row = json.loads(EXAMPLE.with_name("album-letter.json").read_text())
    figures = row["story"]["figures"]
    figures[2]["alt"] = 'A sign reading "Open" & a wheel'
    figures[2]["caption"] += "\nNotice compositor"
    first_page = json.loads(
        (corpus / "citation" / (figures[0]["citation_id"] + ".json")).read_text()
    )
    first_page.pop("locations")
    for i in (1, 2):
        write_record(
            corpus,
            {
                **first_page,
                "id": identifier("citation", 600 + i, historical=True),
                "locator": f"Mill album, page {7 + i}",
            },
        )
    for i, figure in enumerate(figures[1:], 1):
        blob = png(bytes([0, 128, 128 + i]))
        sha = hashlib.sha256(blob).hexdigest()
        (tmp_path / "assets" / sha).write_bytes(blob)
        write_record(
            corpus,
            {
                **asset,
                "id": figure["asset_id"],
                "sha256": sha,
                "byte_size": len(blob),
                "storage_key": sha,
                "portrait": {
                    **asset["portrait"],
                    "attribution": ["Mill printer", "Notice compositor", "Inset photographer"][
                        i - 1
                    ],
                },
            },
        )
    for grant in (corpus / "consent").glob("*.json"):
        record = json.loads(grant.read_text())
        if asset["id"] in record["scope"]:
            write_record(corpus, {**record, "scope": [f["asset_id"] for f in figures]})
    approve(row, "family", corpus)
    write_record(corpus, row)
    # 25 text-only stories plus the album and the original illustrated letter.
    for i in range(25):
        entry = copy.deepcopy(row)
        entry.update(
            id=identifier("narrative", 950 + i, historical=True),
            title=f"Workshop note {i:02d}",
            body=f"A loose leaf. [[{first_page['id']}]]",
        )
        entry["story"]["figures"] = []
        approve(entry, "family", corpus)
        write_record(corpus, entry)
    admin, dsns = database
    _, family = stage(tmp_path, inputs, admin, STORIES)
    bad = copy.deepcopy(family)
    unavailable = next(a for a in bad["assets"] if a["id"] == asset["id"])
    unavailable["bytes_available"] = False
    del unavailable["sha256"]
    with pytest.raises(ValueError, match="invalid story photograph"):
        validate_output(bad, "family", STORIES)
    client = TestClient(
        create_app(
            store=PostgresStore(*dsns),
            authorize_family=lambda _: True,
            portrait_root=tmp_path / "assets",
        )
    )
    html = client.get("/stories/" + row["id"]).text
    positions = [html.index("/portraits/family/" + f["asset_id"]) for f in figures]
    assert positions == sorted(positions)
    source = "/sources/" + asset["source_id"]
    source_html = client.get(source).text
    credits = ["Workshop artist", "Mill printer", "Notice compositor", "Inset photographer"]
    for fragment, figure, credit in zip(html.split("<figure>")[1:], figures, credits, strict=True):
        markup = fragment.split("</figure>")[0]
        assert f'alt="{escape(figure["alt"])}"' in markup
        target = figure["citation_id"]
        assert f'id="{target}"' in source_html
        assert markup.count(credit) == 1
        assert (
            markup.index("<figcaption>")
            <= markup.index(credit)
            < markup.index(f'href="{source}#{target}"')
        )
        assert "<figcaption>" + figure["caption"] in markup
    assert html.count("Both photographs by the mill printer.") == 1
    assert positions[1] < html.index("Both photographs by the mill printer.") < positions[2]
    assert "Notice compositor" in html and "Inset photographer" in html
    assert (
        html.count("<blockquote>") == 3 and "Fold the white sheet,\nleave it by the seat." in html
    )
    assert all("#" + identifier("citation", n, historical=True) in html for n in (600, 601, 602))
    first = client.get("/stories").text
    last = client.get("/stories?offset=25").text
    assert 'href="?offset=25"' in first and 'href="?offset=0"' in last and "Next page" not in last
    assert "Workshop note 22" in first and "Workshop note 23" not in first
    assert "Workshop note 22" not in last and "Workshop note 24" in last


@pytest.mark.parametrize("deceased", [False, True])
def test_public_story_private_subject(tmp_path, deceased):
    inputs, row, _ = setup_story(tmp_path, "public")
    corpus = tmp_path / "corpus"
    pid = identifier("person", 753, historical=True)
    write_record(
        corpus, dict(type="person", id=pid, schema_version=1, visibility="family", retired=False)
    )
    if deceased:
        death = next(
            r for _, r in read_records(corpus) if r.get("assertion_type") == "person.death"
        )
        write_record(
            corpus,
            {
                **death,
                "id": identifier("assertion", 753, historical=True),
                "subject_id": pid,
                "visibility": "family",
            },
        )
    grant = dict(
        type="consent",
        id=identifier("consent", 753, historical=True),
        schema_version=1,
        visibility="admin",
        retired=False,
        decision="grant",
        audience="public",
        recorded_at="2026-01-01",
        method="Synthetic permission",
        person_id=pid,
        scope=[pid, row["id"]],
    )
    write_record(corpus, grant)
    row["subjects"] = [pid]
    row["assertions"] = []
    row["story"]["figures"] = []
    row["body"] = "From the workshop. [[cit_01755555-1111-7000-8000-000000000258]]"
    approve(row, "public", corpus)
    write_record(corpus, row)
    public, family = outputs(tmp_path, inputs, STORIES)
    assert pid not in str(public)
    for doc, subjects in [(public, []), (family, [pid])]:
        story = next(r for r in doc["narratives"] if r["id"] == row["id"])
        assert story["subjects"] == subjects
        assert story["body"] == row["body"]
    if deceased:
        return
    for change in [{"audience": "family"}, {"decision": "deny"}]:
        write_record(corpus, {**grant, **change})
        assert row["id"] not in str(outputs(tmp_path, inputs, STORIES)[0])


class _DocumentRepository:
    def __init__(self, document):
        self.document = document
        self.by_category = {
            category: {row["id"]: row for row in document[category]} for category in COLLECTIONS
        }

    def get(self, record_id, categories):
        for category in categories:
            row = self.by_category[category].get(record_id)
            if row is not None:
                if category in ("assertions", "alternatives", "history"):
                    return {**row, "collection": category}
                return dict(row)
        return None

    def claims(self, ids):
        wanted = set(ids)
        return [
            {**row, "collection": category}
            for category in ("assertions", "alternatives", "history")
            for row in self.document[category]
            if any(ref in wanted for _, ref in assertion_subjects(row))
        ]

    def has_stories(self):
        return any("story" in row for row in self.document["narratives"])


class _DocumentStore:
    def __init__(self, public_doc, family_doc):
        self.docs = {"public": public_doc, "family": family_doc}

    @contextmanager
    def open(self, audience):
        yield _DocumentRepository(self.docs[audience])


def _add_family_subject(corpus, story_id, *, deceased):
    records = [r for _, r in read_records(corpus)]
    pid = identifier("person", 753, historical=True)
    name_id = identifier("assertion", 754, historical=True)
    sample_name = next(
        r
        for r in records
        if r.get("assertion_type") == "person.name"
        and r.get("subject_id") == identifier("person", 1, historical=True)
    )
    write_record(
        corpus, dict(type="person", id=pid, schema_version=1, visibility="family", retired=False)
    )
    write_record(
        corpus,
        {
            **sample_name,
            "id": name_id,
            "subject_id": pid,
            "visibility": "family",
            "value": {"raw": "Alder Fenwick", "normalized": "alder fenwick", "name_kind": "birth"},
        },
    )
    if deceased:
        death = next(r for r in records if r.get("assertion_type") == "person.death")
        write_record(
            corpus,
            {
                **death,
                "id": identifier("assertion", 753, historical=True),
                "subject_id": pid,
                "visibility": "family",
            },
        )
    else:
        write_record(
            corpus,
            dict(
                type="consent",
                id=identifier("consent", 753, historical=True),
                schema_version=1,
                visibility="admin",
                retired=False,
                decision="grant",
                audience="public",
                recorded_at="2026-01-01",
                method="Synthetic permission",
                person_id=pid,
                scope=[pid, name_id, story_id],
            ),
        )
    return pid, "Alder Fenwick"


def _story_readers(public_doc, family_doc):
    store = _DocumentStore(public_doc, family_doc)
    return (
        TestClient(create_app(store=store)),
        TestClient(create_app(store=store, authorize_family=lambda _: True)),
    )


@pytest.mark.parametrize("deceased", [False, True])
def test_story_subject_label_suppressed_when_all_subjects_hidden_from_public(tmp_path, deceased):
    inputs, row, _ = setup_story(tmp_path, "public")
    corpus = tmp_path / "corpus"
    private_pid, private_name = _add_family_subject(corpus, row["id"], deceased=deceased)
    row["subjects"] = [private_pid]
    row["assertions"] = []
    row["story"]["figures"] = []
    row["body"] = "From the workshop. [[cit_01755555-1111-7000-8000-000000000258]]"
    approve(row, "public", corpus)
    write_record(corpus, row)

    public_doc, family_doc = outputs(tmp_path, inputs, STORIES)
    public_client, family_client = _story_readers(public_doc, family_doc)
    path = "/stories/" + row["id"]

    for response in (public_client.get(path), family_client.get(path + "?public=1")):
        assert response.status_code == 200
        assert "People in this story" not in response.text
        assert private_pid not in response.text and private_name not in response.text
        assert "From the workshop." in response.text
        assert "#cit_01755555-1111-7000-8000-000000000258" in response.text

    family_response = family_client.get(path)
    assert family_response.status_code == 200
    assert (
        f'<p>People in this story: <a href="/people/{private_pid}">{private_name}</a></p>'
        in family_response.text
    )
    assert "From the workshop." in family_response.text


@pytest.mark.parametrize("audience", ["public", "family"])
def test_story_subject_label_suppressed_with_zero_visible_subjects_per_audience(tmp_path, audience):
    inputs, row, _ = setup_story(tmp_path, audience)
    corpus = tmp_path / "corpus"
    row["subjects"] = [identifier("person", 1, historical=True)]
    row["assertions"] = []
    row["story"]["figures"] = []
    row["body"] = "From the workshop. [[cit_01755555-1111-7000-8000-000000000258]]"
    approve(row, audience, corpus)
    write_record(corpus, row)

    public_doc, family_doc = outputs(tmp_path, inputs, STORIES)
    target_doc = public_doc if audience == "public" else family_doc
    story = next(r for r in target_doc["narratives"] if r["id"] == row["id"])
    story["subjects"] = []
    validate_output(target_doc, audience, STORIES)

    public_client, family_client = _story_readers(public_doc, family_doc)
    client = public_client if audience == "public" else family_client
    response = client.get("/stories/" + row["id"])
    assert response.status_code == 200
    assert "People in this story" not in response.text
    assert "From the workshop." in response.text
    assert "#cit_01755555-1111-7000-8000-000000000258" in response.text


@pytest.mark.parametrize("deceased", [False, True])
def test_story_subject_label_retains_partial_visible_subjects(tmp_path, deceased):
    inputs, row, _ = setup_story(tmp_path, "public")
    corpus = tmp_path / "corpus"
    public_pid = identifier("person", 1, historical=True)
    private_pid, private_name = _add_family_subject(corpus, row["id"], deceased=deceased)
    row["subjects"] = [public_pid, private_pid]
    row["assertions"] = []
    row["story"]["figures"] = []
    row["body"] = "From the workshop. [[cit_01755555-1111-7000-8000-000000000258]]"
    approve(row, "public", corpus)
    write_record(corpus, row)

    public_doc, family_doc = outputs(tmp_path, inputs, STORIES)
    public_client, family_client = _story_readers(public_doc, family_doc)
    path = "/stories/" + row["id"]

    public_response = public_client.get(path)
    assert public_response.status_code == 200
    assert (
        f'<p>People in this story: <a href="/people/{public_pid}">Lark Flintsail</a></p>'
        in public_response.text
    )
    assert private_pid not in public_response.text and private_name not in public_response.text

    family_response = family_client.get(path)
    assert family_response.status_code == 200
    assert (
        f'<p>People in this story: <a href="/people/{public_pid}">Lark Flintsail</a>, '
        f'<a href="/people/{private_pid}">{private_name}</a></p>' in family_response.text
    )


@pytest.mark.parametrize("audience", ["public", "family"])
def test_story_subject_label_retains_all_visible_subjects(tmp_path, audience):
    inputs, row, _ = setup_story(tmp_path, audience)
    corpus = tmp_path / "corpus"
    first_pid = identifier("person", 1, historical=True)
    second_pid = identifier("person", 2, historical=True)
    row["subjects"] = [first_pid, second_pid]
    row["assertions"] = []
    row["story"]["figures"] = []
    row["body"] = "From the workshop. [[cit_01755555-1111-7000-8000-000000000258]]"
    approve(row, audience, corpus)
    write_record(corpus, row)

    public_doc, family_doc = outputs(tmp_path, inputs, STORIES)
    public_client, family_client = _story_readers(public_doc, family_doc)
    path = "/stories/" + row["id"]
    expected = (
        f'<p>People in this story: <a href="/people/{first_pid}">Lark Flintsail</a>, '
        f'<a href="/people/{second_pid}">Wren Flintsail</a></p>'
    )

    public_response = public_client.get(path)
    if audience == "public":
        assert public_response.status_code == 200
        assert expected in public_response.text
    else:
        assert public_response.status_code == 404

    family_response = family_client.get(path)
    assert family_response.status_code == 200
    assert expected in family_response.text
