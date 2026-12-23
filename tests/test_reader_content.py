"""Invented evidence through compilation, SQL, HTML, JSON and asset delivery."""

import hashlib
import subprocess
import sys

import pytest
from browser_scenarios.records import identifier
from check_synthetic_browser import materialize
from starlette.testclient import TestClient
from test_projection_contract import png
from test_stories import setup_story, stage

from genealogy.model import read_records, write_record
from genealogy.projection_contract import STORIES
from genealogy.publication import compile_publications
from genealogy.reader_content import contains_tracker
from genealogy.validation import CorpusValidator
from genealogy.web.app import create_app
from genealogy.web.repository import PostgresStore

TRACKER_TARGETS = (
    "linear_export.pdf",
    "notes_LINEAR.pdf",
    "doc_12345678-1234-1234-1234-123456789abc.md",
    "attachment_12345678-1234-1234-1234-123456789abc",
    "go?to=https%253A%252F%252F%256C%2569%256E%2565%2561%2572.app",
    "FOS%26%2345%3B104",
    "ＦＯＳ-104",
    "Ｌｉｎｅａｒ",
    "https://example.youtrack.cloud/issue/OTHER-42",
    "GEN-42",
)


@pytest.mark.parametrize("target", TRACKER_TARGETS)
def test_encoded_header_pairs(target):
    assert contains_tracker([("location", target)])


def test_unrelated_terms_and_identifiers():
    assert not contains_tracker(
        (
            "Gen. 42, Gen 42, Gen42, generation-42",
            "progen-42",
            "Genealogy",
            "collinear",
            "https://example.org/folio/12345678-1234-1234-1234-123456789abc",
        )
    )
    assert not contains_tracker("https://example.org/notes%2520folder")
    assert contains_tracker("https://example.org/notes%2525252520folder")


@pytest.mark.parametrize(
    "text",
    [
        "Linear",
        "https://uploads.LINEAR.app/file",
        "FOS104",
        "fos-104",
        "FOS 104",
        "FOS—104",
        "FOS‑104",
        "FOS_104",
        "doc-12345678-1234-1234-1234-123456789abc.md",
        "attachment-12345678-1234-1234-1234-123456789abc",
        '<a href="/go?to=linear%2Eapp">',
        '<span aria-label="FOS&#45;104">',
        '<img title="Lin&#101;ar">',
    ],
)
def test_tracker_forms(text):
    assert contains_tracker({"nested": [None, {"label": text}]})
    assert contains_tracker({text: 1})
    assert not contains_tracker("Fossil inventory 104, curvilinear design")


def test_compile_rejects_visible_locator_only(tmp_path):
    inputs = materialize(tmp_path, historical=False)
    corpus = tmp_path / "corpus"
    page = next(r for _, r in read_records(corpus) if r["id"] == identifier("citation", 1))
    page.update(transcription="Original wording: FOS-104", transcription_visibility="admin")
    write_record(corpus, page)

    def compile_page():
        return subprocess.run(
            [
                sys.executable,
                "-m",
                "genealogy.cli",
                "compile",
                "corpus",
                "out.json",
                "--inputs",
                inputs,
                "--audience",
                "public",
            ],
            cwd=tmp_path,
            capture_output=True,
            text=True,
        )

    clean = compile_page()
    assert clean.returncode == 0, clean.stderr
    output = tmp_path / "out.json"
    assert page["locator"] in output.read_text() and "FOS-104" not in output.read_text()
    output.unlink()
    page["locator"] = "See FOS-104"
    write_record(corpus, page)
    dirty = compile_page()
    assert dirty.returncode == 2 and not output.exists()
    assert dirty.stderr.strip() == "tracker reference in public reader output"
    assert page == next(r for _, r in read_records(corpus) if r["id"] == page["id"])


def rid(kind):
    return identifier(kind, 1, historical=True)


def add_slip(root, label, visibility="family"):
    data = b"Glassharbor workshop slip\n"
    (root / "assets/slip.txt").write_bytes(data)
    slip = dict(
        type="asset",
        id=rid("asset"),
        schema_version=1,
        retired=False,
        visibility=visibility,
        source_id=rid("source"),
        label=label,
        redistribution="permitted",
        rights_basis="permission",
        media_type="text/plain",
        storage_key="slip.txt",
        sha256=hashlib.sha256(data).hexdigest(),
        byte_size=len(data),
    )
    write_record(root / "corpus", slip)
    return slip


@pytest.mark.parametrize("target", ("Scan FOS104", *TRACKER_TARGETS))
def test_family_only_asset_blocks_paired_compilation(tmp_path, target):
    inputs, _, _ = setup_story(tmp_path, "public")
    add_slip(tmp_path, target)
    records = CorpusValidator().validate(tmp_path / "corpus", tmp_path / "assets")
    with pytest.raises(ValueError, match="tracker reference in family reader output"):
        compile_publications(records, inputs=inputs)


@pytest.mark.parametrize("visibility", ["public", "family"])
def test_reader_surfaces(tmp_path, database, visibility):
    inputs, story, image = setup_story(tmp_path, "public")
    corpus = tmp_path / "corpus"
    rows = {r["id"]: r for _, r in read_records(corpus)}
    page = rows[rid("citation")]
    page["transcription"] = "Workshop reading: Ｇｅｎ． 42 [uncertain]"
    write_record(corpus, page)
    slip = add_slip(tmp_path, "Workshop slip", visibility)
    admin, dsns = database
    public, family = stage(tmp_path, inputs, admin, STORIES)
    assert not contains_tracker([public, family])
    for approved in (False, True):
        visible = approved or visibility == "public"
        target = "https://example.invalid/slip.txt"
        client = TestClient(
            create_app(
                store=PostgresStore(*dsns),
                authorize_family=lambda _: approved,
                asset_url=lambda *_: target,
                portrait_root=tmp_path / "assets",
            ),
            follow_redirects=False,
        )

        def read(path, status=200):
            response = client.get(path)
            assert response.status_code == status, path
            assert not contains_tracker(response.headers.multi_items()), path
            body = response.json() if path.startswith("/api/") else response.text
            assert not contains_tracker(body), path
            return response

        for path in ("/", "/about", "/access", "/stories", "/robots.txt"):
            read(path)
        assert read("/me", 303).headers["location"] == "/access"
        read("/sitemap.xml", 404)
        read("/missing", 404)
        letter = read("/stories/" + story["id"]).text
        assert "We lifted the wet ledger together." in letter
        assert story["story"]["figures"][0]["caption"] in letter
        for prefix in ("", "/api"):
            for path in (
                "/people?scope=all",
                "/sources?q=Kilnglass",
                "/people/" + rid("person"),
                "/family/" + rid("person"),
                "/assertions/" + story["assertions"][0],
                "/records/" + rid("persona"),
            ):
                response = read(prefix + path)
                if path.startswith("/sources?"):
                    assert rows[rid("source")]["title"] in response.text
            source = read(prefix + "/sources/" + rid("source")).text
            assert rows[rid("citation")]["locator"] in source
            assert rows[rid("citation")]["transcription"] in source
            assert (slip["label"] in source) == visible
        scope = "family" if approved else "public"
        for suffix in ("", "/thumbnail"):
            photo = client.get(f"/portraits/{scope}/{image['id']}{suffix}")
            assert photo.status_code == 200 and photo.content.startswith(b"\x89PNG")
            if not suffix:
                assert photo.content == png()
            assert not contains_tracker(photo.headers.multi_items())
        download = "/assets/" + slip["id"]
        redirect = read(download, 303 if visible else 404)
        if visible:
            assert redirect.headers["location"] == target
            assert not contains_tracker((tmp_path / "assets" / slip["storage_key"]).read_text())
            for candidate in ("https://linear.app/attachment/file", *TRACKER_TARGETS):
                target = (
                    candidate
                    if candidate.startswith("https:")
                    else "https://example.invalid/" + candidate
                )
                assert "location" not in read(download, 404).headers
