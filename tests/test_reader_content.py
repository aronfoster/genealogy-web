"""Invented evidence through compilation, SQL, HTML, JSON and asset delivery."""

import hashlib
import subprocess
import sys
from contextlib import contextmanager
from html import escape
from urllib.parse import parse_qsl, quote, urlsplit

import pytest
from browser_scenarios.records import identifier
from check_synthetic_browser import materialize
from starlette.testclient import TestClient
from test_projection_contract import outputs, png
from test_stories import setup_story, stage

from genealogy.model import read_records, write_record
from genealogy.projection_contract import BASELINE, STORIES
from genealogy.publication import compile_publication, compile_publications
from genealogy.reader_content import contains_tracker, tracker_finding, tracker_problem
from genealogy.validation import CorpusValidator
from genealogy.web.app import create_app
from genealogy.web.presentation import locator_segments
from genealogy.web.repository import PostgresStore

UUID = "12345678-1234-4234-8234-123456789abc"
LIST_KEYS = (
    "attachmentIds",
    "documentIds",
    "attachments[0][ids]",
    "documents.12.uuids[1]",
    "docs%5B2%5D.guid",
    "disposition=attachment&attachmentIds",
    "type=attachment&ids",
    "kind=document&uuids[0]",
    "entityType=attachment&guid",
    "resource%E2%80%91type=document&ids",
)
LIST_VALUES = (
    f"123,{UUID}",
    f"missing%2C%22{UUID}%22",
    f"123%2C{UUID}.pdf",
    f"123%2C%20{UUID}_scan.pdf",
    f"missing,123,{UUID}/view",
    f"1,{UUID.replace('-', '–')}",
    f"1%2C{UUID.replace('-', '%E2%80%91')}",
)
BLOCKED_PATHS = (
    *(f"download?{key}={value}" for key in LIST_KEYS for value in LIST_VALUES),
    "FOS:104",
    "FOS.104",
    "FOS\u2043104",
    "GEN%E2%81%8342",
    "word\u200bF\u200bOS-104",
    "word\u200bLi\u200bnear",
    f"doc\u2011{UUID}",
    f"doc\u00ad{UUID}",
    f"word\u200batt\u2060achment_id={UUID}",
    f"Attachment ID: {UUID}",
    f"Attachment IDs: missing, “{UUID}”",
    f"Attachment IDs: 123, urn:uuid:{UUID}",
    f"Attachment #{UUID}",
    f"Attachment ID: “{UUID}”",
    f"Document ID: ‘{UUID}’",
    f"Attachment ID: «{UUID}»",
    f"Attachment ID: „{UUID}“",
    f"Attachment ID: 「{UUID}」",
    f"download?attachmentId=%E2%80%9C{UUID}%E2%80%9D",
    f"document_{UUID}.md",
    f"download?attachmentId={UUID}",
    f"download?q=Attachment+ID%253A+{UUID}",
    f"document%255F{UUID}.md",
    f"download?attachment%49d%3D{UUID}",
    f"download?document_id={UUID}",
    f"download?attachment-id=%7B{UUID.upper()}%7D",
    f"download?attachmentIds%5B%5D={UUID}",
    f"download?attachmentIds%5B0%5D={UUID}",
    f"download?documentIds[12]={UUID}",
    f"download?attachmentIds%255B21%255D={UUID}",
    f"download?attachments%5B0%5D%5Bid%5D={UUID}",
    f"download?documents[12].id={UUID}",
    f"download?documents[2][uuid]={UUID}",
    f"download?attachments.0.guid={UUID}",
    f"download?attachments[1][2][ids][3]={UUID}",
    f"download?documents.12.uuids.0={UUID}",
    f"download?docs%255B0%255D%252Eguid%255B1%255D={UUID}",
    f"attachments/0/{UUID}",
    f"download?disposition=attachment&attachmentId={UUID}",
    f"download?linearDocumentId={UUID}",
    f"download?issueAttachmentId={UUID}",
    f"download?attachmentGuid={UUID}",
    f"download?type=attachment&id={UUID}",
    f"download?id={UUID}&type=attachment",
    f"download?id={UUID}&type=document",
    f"download?id={UUID}&return=/search?sort=date&type=attachment",
    f"download?type=attachment&return=/search?sort=date&id={UUID}",
    f"download?uuid={UUID}&return=/search%3Fsort%3Ddate&kind=document",
    f"download/a=b&c=d?kind=document&uuid={UUID}",
    f"download?next=https%3A%2F%2Fexample.invalid%2F%3Ftype%3Ddocument%26id%3D{UUID}",
    f"download?next=https://example.invalid/f?type=attachment&id={UUID}",
    f"download?next=/scan?documents[0][ids]=123,{UUID}",
    f"download#/view?type=attachment&id={UUID}",
    f"download?next={quote('/scan?attachmentIds=missing,' + UUID, safe='')}",
    f"download?type=attachment&ids={UUID},{UUID}",
    f"download?type=attachment&ids=missing%2C{UUID}",
    f"download?type=attachment&id={UUID}.pdf",
    f"download?id={UUID}/view&type=document",
    f'download?type=attachment&id={UUID}","label":"scan"',
    f"download?kind=attachment&preview=1&uuid={UUID}",
    f"download?uuid={UUID}&lang=en&entityType=document",
    f"download?resourceType=attachment&mode=raw&id={UUID}",
    f"download?guid={UUID}&amp;resource_type=doc",
    f'download?type="attachment"&id={UUID}',
    f"download?kind=record&kind=document&id=none&id={UUID}",
    f"download?%69d={UUID}&file=a%20b&%74ype=%22attachment%22",
    f"download?kind=document&amp;name=example%20page&amp;uuid={UUID}",
    f"download?type=attachment&name=example%20page&%2569d={UUID}",
    f"download%253Fuuid%253D{UUID}%2526kind%253Ddocument",
    f"download?type=attachment&ids%5B0%5D={UUID}",
    f"download?uuid={UUID}&entity\u200bType=document",
    f"attachment(id={UUID})",
    f"Attachment ID is {UUID}",
    f"download?data=%7B%22documentId%22%3A%22{UUID}%22%7D",
    f"documents/{UUID}",
    f"download?doc={UUID}",
    f"attachment?id={UUID}",
    f"Document UUID: {UUID.replace('-', '')}",
    f"Attachment ID: &lt;urn:uuid:{UUID}&gt;",
)
TRACKER_TARGETS = (
    *BLOCKED_PATHS,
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
    "GEN_42.pdf",
    "GEN%E2%80%9142",
    "attachments/12345678-1234-1234-1234-123456789abc",
    "go?q=doc+12345678-1234-1234-1234-123456789abc",
    "go?q=attachment+12345678-1234-1234-1234-123456789abc",
    "go?q=FOS+104",
)

ARCHIVAL_LOCATORS = ("Parish register, fos 104-105", "Workshop papers, 3 linear feet, box 2")
FOLIO_REFERENCES = ("Parish register, fos. 104-105", "MS 12, fos. 12-14")


@pytest.mark.parametrize("target", TRACKER_TARGETS)
def test_encoded_header_pairs(target):
    assert contains_tracker([("location", target)])


def test_unrelated_terms_and_identifiers():
    assert not contains_tracker(
        (
            "Gen. 42, Gen 42, Gen42, generation-42",
            "Gen:42, GEN-42a, FOS-104b, OTHER-42",
            *FOLIO_REFERENCES,
            "progen-42",
            "Genealogy",
            "collinear",
            "collinear.appendix.pdf",
            "nonlinear.application",
            "coLi\u200bne\u200bar",
            "wordF\u200bOS-1\u200b04",
            "https://example.org/folio/12345678-1234-1234-1234-123456789abc",
            f"reattachmentId={UUID}",
            f"documentary_{UUID}.md",
            f"documents/search?collectionId={UUID}",
            f"attachmentId={UUID}a",
            f"attachmentIds[0]={UUID}a",
            f"attachmentIds[other]={UUID}",
            f"attachments[other][id]={UUID}",
            f"documents.12.collectionId={UUID}",
            f"documents[0].id={UUID}a",
            f"documents[0] from shelf {UUID}",
            f"collections[0][id]={UUID}",
            f"download?disposition=attachment&id={UUID}",
            f"download?response-content-disposition=attachment&uuid={UUID}",
            f"download?id={UUID}&disposition=attachment",
            f"download?type=attachment&collectionId={UUID}",
            f"download?id={UUID}&type=collection",
            f"download?id={UUID}&fileType=attachment",
            f"download?id={UUID}a&kind=document",
            f"download?type=attachment#section&id={UUID}",
            f"download?type=document&next=https://example.invalid/?id={UUID}",
            f"download?id={UUID}&next=/search?type=document",
            f"download?type=document&next=%2Fsearch%3Fx%3D1%26id%3D{UUID}",
            f"download?id={UUID}&next=%2Fsearch%3Fx%3D1%26type%3Ddocument",
            f"download?type=document&id=prefix{UUID}.pdf",
            f"download?type=document&id={UUID}a.pdf",
            f"download?type=document#id={UUID}",
            f"download?id={UUID} other?type=attachment",
            f"Attachment ID: unknown; shelf “{UUID}”",
            f"collectionIds[0]=“{UUID}”",
            f"collectionIds=123,{UUID}",
            f"Attachment IDs: 123, collection: urn:uuid:{UUID}",
            f"disposition=attachment&ids=123,{UUID}",
            f"attachmentIds=123,{UUID}a",
            f"type=document&next=%2Fsearch%3Fx%3D1%26ids%3D123%2C{UUID}",
            f"attachments[other][ids]=123,{UUID}",
            f"download?attachmentIds=missing&collectionIds=123,{UUID}",
            f"download?attachmentIds=missing#section,123,{UUID}",
            f"[a](https://a.invalid/?type=document)[b](https://b.invalid/?x=1&id={UUID})",
            f"download?type=document#/view?ids=123,{UUID}",
            f"download?type=document&next=https://e.invalid/?ids=123,{UUID}",
            f"download?next=/a?type=document&other=/b?ids=123,{UUID}",
            f"Attachment ID: “{UUID[:-1]}”",
        )
    )
    assert not contains_tracker("https://example.org/notes%2520folder")
    assert contains_tracker("https://example.org/notes%2525252520folder")


@pytest.mark.parametrize("key", LIST_KEYS)
def test_single_and_nested_list_queries(key):
    for value in LIST_VALUES:
        query = f"{key}={value}"
        assert contains_tracker(query)
        assert contains_tracker(f"({query})")
        assert contains_tracker(f"[a](https://a.invalid/)[b](https://b.invalid/?{query})")
        assert contains_tracker(f"download?next={quote('/scan?' + query, safe='')}")
    for value in (f"123,{UUID}a", f"missing,prefix{UUID}", f"123,{UUID[:-1]}"):
        assert not contains_tracker(f"download?{key}={value}")


@pytest.mark.parametrize("type_first", [True, False])
@pytest.mark.parametrize(
    "destination", ["/search?sort=date", "/a?b=c?d=e", "/search%3Fsort%3Ddate"]
)
def test_typed_outer_query_with_return_path(type_first, destination):
    parts = ["type=attachment", f"return={destination}", f"id={UUID}"]
    query = "&".join(parts if type_first else reversed(parts))
    url = f"https://example.invalid/download?{query}#page"
    pairs = parse_qsl(urlsplit(url).query)
    assert len(pairs) == 3 and ("type", "attachment") in pairs and ("id", UUID) in pairs
    assert contains_tracker(url)
    assert contains_tracker(query)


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
        "FOS #104",
        "FOS/104",
        "FOS%253A104",
        "GEN\u204342",
        "FOS\u00ad104",
        "FOS&shy;104",
        "F\u200bOS-104",
        "GEN\u00ad42",
        "See GEN–42",
        "GEN—42",
        "GEN ‑ 42",
        "G%25E2%2580%258BEN-42",
        "Li\u2060near",
        "word\u200bGEN-42",
        "GEN-42\u200bword",
        "word\u200bG\u200bEN-42\u200bword",
        "G\u200bEN\u00ad42",
        "GEN\u201542",
        "word%25E2%2580%258bYou%25E2%2580%258bTrack",
        "docs/12345678-1234-1234-1234-123456789abc",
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


@pytest.mark.parametrize(
    "locator",
    [
        "gen-3",
        "https://example.invalid/?id=gen-1204",
        "linear descendant",
        "Parish register, FOS 104-105",
        "Baptism Register, fos 104-105",
        "Parish register, fos-104",
        "Parish register, fos 104",
        "Parish register, fos 104-105.pdf",
        "See tickets, fos 104-105",
        "Workshop papers, 3 linear.app",
        "Workshop papers, 3 linear feet, Linear",
        "Parish register, fos 104-105; GEN_42",
        "Parish register, fos 104-105; FOS.104",
        "MS 12, fos. 12-14; FOS:104",
        "Parish register, fos 104-105; %2546OS-42",
        "[Original GEN-42?](https://archive.invalid/folio)",
        f'type=document&next="https://archive.invalid/folio"&id={UUID}',
        f"https://archive.invalid/folio | Register type=document&ids=123,{UUID}",
    ],
)
def test_ambiguous_or_mixed_locator_still_blocks(locator):
    assert contains_tracker({"citations": [{"locator": locator}]})


@pytest.mark.parametrize(
    "wrapper",
    [
        "[Original scan?]({})",
        "{}|Register",
        "Plate?(({}).);,",
        "Index?'{}'",
        'Scan?"{}"',
        "Copy?<{}>",
        "https://example.invalid/first|[Second?]({})|https://example.invalid/third",
    ],
)
def test_each_rendered_locator_destination_is_checked(wrapper):
    for path, reason in (
        (f"download?type=document&id={UUID}", "tracker reference"),
        (f"download?ids=123,{UUID}&type=attachment", "tracker reference"),
        (f"download?kind=document&return=/scan?sort=date&guid={UUID}", "tracker reference"),
        (f"download?attachments[0][ids]=123,{UUID}", "tracker reference"),
        ("scan(1)?q=GEN%2D42", "tracker reference"),
        ("scan(2)?q=%2525252520", "excessive encoding"),
        (f"archive?disposition=attachment&id={UUID}", None),
    ):
        target = "https://example.invalid/" + path
        locator = wrapper.format(target)
        segments = locator_segments(locator)
        assert "".join(s.get("url", s.get("text")) for s in segments) == locator
        urls = [s["url"] for s in segments if "url" in s]
        assert target in urls
        for url in urls:
            assert tracker_problem(url) == (reason if url == target else None)
        expected = (reason, "$.citations[0].locator") if reason else None
        assert tracker_finding({"citations": [{"locator": locator}]}) == expected


@pytest.mark.parametrize("scheme", ["https", "http", "HtTpS", "HTTP"])
@pytest.mark.parametrize("wrapper", ["[Scan?]({})", "{}|Register", 'Copy?"{}"', "Plate?(({}).);,"])
def test_pasted_links_in_reader_text(scheme, wrapper):
    for query, blocked in (
        (f"id={UUID}&type=attachment", True),
        (f"type=document&id={UUID}", True),
        (f"kind=attachment&return=/search?sort=date&uuid={UUID}", True),
        (f"guids[0]=missing,{UUID}.pdf&resourceType=document", True),
        (f"entityType=attachment&ids=123,{UUID}", True),
        (f"documents[0][ids]=123,{UUID}", True),
        (f"kind=document&collectionId={UUID}", False),
        (f"disposition=attachment&id={UUID}", False),
        (f"kind=document&id={UUID}a", False),
        (f"type=attachment#id={UUID}", False),
        (f"type=document&next=https://other.invalid/?id={UUID}", False),
    ):
        url = f"{scheme}://example.invalid/download?{query}"
        text = wrapper.format(url)
        assert (url in [s.get("url") for s in locator_segments(text)]) == (scheme == "https")
        delimiter = "://"
        for _ in range(3):
            delimiter = quote(delimiter, safe="")
            assert contains_tracker(wrapper.format(url.replace("://", delimiter, 1))) == blocked
        for _ in range(4):
            for value in {text, wrapper.format(url)}:
                for group, field in (
                    ("citations", "locator"),
                    ("citations", "transcription"),
                    ("sources", "title"),
                    ("assets", "label"),
                    ("narratives", "body"),
                ):
                    expected = ("tracker reference", f"$.{group}[0].{field}") if blocked else None
                    assert tracker_finding({group: [{field: value}]}) == expected, value
            url = quote(url, safe="")
            text = quote(text, safe="")
        assert tracker_problem(text) == "excessive encoding"


def test_encoded_nested_link_does_not_supply_an_outer_id():
    for inner, blocked in (
        (f"https://archive.invalid/?x=1&id={UUID}", False),
        (f"https://archive.invalid/?kind=attachment&id={UUID}", True),
    ):
        value = f"[Scan?](HTTP://example.invalid/?type=document&next={quote(inner, safe='')})"
        for _ in range(3):
            assert contains_tracker(value) == blocked
            value = quote(value, safe="")


@pytest.mark.parametrize("separator", ["|", '"', "'"])
def test_encoded_paste_beside_an_unrelated_link(separator):
    other = "https://archive.invalid/scan?type=document&lang=en"
    for key, blocked in (("type=attachment", True), ("kind=collection", False)):
        url = f"HTTP://example.invalid/download?{key}&id={UUID}"
        for _ in range(3):
            url = quote(url, safe="")
            paste = f"[Scan?]({url})"
            assert contains_tracker(paste + separator + other) == blocked
            assert contains_tracker(other + separator + paste) == blocked


@pytest.mark.parametrize("separator", ["|", '"', "'", "><", " ", ")\n("])
def test_distinct_locator_links_do_not_share_parameters(separator):
    first = "https://example.invalid/scan?type=document&lang=en"
    second = f"https://archive.invalid/view?mode=raw&id={UUID}"
    for a, b in ((first, second), (second, first)):
        locator = a + separator + b
        assert [s["url"] for s in locator_segments(locator) if "url" in s] == [a, b]
        assert not contains_tracker({"citations": [{"locator": locator}]})
        mixed = locator.replace("https://example.", "HtTp://example.")
        for text in (locator, mixed, quote(mixed, safe="")):
            assert not contains_tracker({"citations": [{"transcription": text}]})


@pytest.mark.parametrize(
    "wrapper",
    ["[Original scan?]({})", "{}|Register", "https://example.invalid/first|[Copy?]({})", None],
)
def test_blocked_citation_destinations(tmp_path, wrapper):
    inputs, _, _ = setup_story(tmp_path, "public")
    corpus = tmp_path / "corpus"
    page = next(r for _, r in read_records(corpus) if r["id"] == rid("citation"))
    for query in (f"type=document&id={UUID}", f"ids=123,{UUID}&type=attachment"):
        target = "https://example.invalid/download?" + query
        if wrapper:
            page["locator"] = wrapper.format(target)
            field = "locator"
        else:
            page["locations"] = [dict(kind="external_original", label="Original scan?", url=target)]
            field = "locations[0].url"
        write_record(corpus, page)
        records = CorpusValidator().validate(corpus, tmp_path / "assets")
        for audience in ("public", "family"):
            with pytest.raises(ValueError) as error:
                compile_publication(records, audience, inputs=inputs)
            assert str(error.value) == (
                f"tracker reference in {audience} reader output at $.citations[0].{field}"
            )
        with pytest.raises(ValueError, match="tracker reference in public reader output"):
            compile_publications(records, inputs=inputs)
        assert next(r for r in records if r["id"] == page["id"]) == page


def test_diagnostics_omit_values_ids_and_untrusted_keys():
    row = {"id": "unreported", "locations": [{"url": "https://example.invalid/GEN_42"}]}
    doc = {"citations": [{}, row]}
    assert tracker_finding(doc) == ("tracker reference", "$.citations[1].locations[0].url")
    row["locations"] = [{"private-key": "FOS-104"}]
    assert tracker_finding(doc) == ("tracker reference", "$.citations[1].locations[0][field 0]")
    row["locations"] = [{"private-key-GEN-42": 1}]
    assert tracker_finding(doc) == ("tracker reference", "$.citations[1].locations[0][key 0]")
    row["locations"] = [{"url": "https://example.invalid/secret%2525252520folder"}]
    assert tracker_finding(doc) == ("excessive encoding", "$.citations[1].locations[0].url")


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
    assert (
        dirty.stderr.strip()
        == "tracker reference in public reader output at $.citations[0].locator"
    )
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


@pytest.mark.parametrize("visibility", ["public", "family"])
@pytest.mark.parametrize("target", ("Scan FOS104", *TRACKER_TARGETS))
def test_visible_asset_blocks_paired_compilation(tmp_path, target, visibility):
    inputs, _, _ = setup_story(tmp_path, "public")
    slip = add_slip(tmp_path, target, visibility)
    records = CorpusValidator().validate(tmp_path / "corpus", tmp_path / "assets")
    with pytest.raises(ValueError) as error:
        compile_publications(records, inputs=inputs)
    assert (
        str(error.value) == f"tracker reference in {visibility} reader output at $.assets[0].label"
    )
    assert next(r for r in records if r["id"] == slip["id"])["label"] == target


@pytest.mark.parametrize("locator", ARCHIVAL_LOCATORS)
def test_archival_exceptions_require_a_citation_locator(locator):
    assert contains_tracker({"citations": [{"transcription": locator}]})
    assert contains_tracker({"sources": [{"locator": locator}]})


def source_store(public, family):
    class Store:
        @contextmanager
        def open(self, audience):
            self.doc = family if audience == "family" else public
            yield self

        def get(self, key, categories):
            return next((r for c in categories for r in self.doc[c] if r["id"] == key), None)

        def source_items(self, key, category):
            return [r for r in self.doc[category] if r["source_id"] == key]

        def source_claims(self, key):
            return []

        def has_stories(self):
            return False

    return Store()


@pytest.mark.parametrize("visibility", ["public", "family", "admin"])
@pytest.mark.parametrize(
    "text,blocked",
    [
        (f"[Scan?](https://example.invalid/download?id={UUID}&type=attachment)", True),
        (f"[Scan?](HTTP://example.invalid/download?type=document&id={UUID})", True),
        (quote(f"[Scan?](hTtPs://example.invalid/?type=document&ids=123,{UUID})", safe=""), True),
        (f"[Scan?](https://example.invalid/download?type=collection&id={UUID})", False),
        (
            f"Original? http://a.invalid/?type=document&lang=en|HTTPS://b.invalid/?x=1&id={UUID}",
            False,
        ),
    ],
)
def test_transcription_links_obey_visibility(tmp_path, visibility, text, blocked):
    inputs, _, _ = setup_story(tmp_path, "public")
    corpus = tmp_path / "corpus"
    page = next(r for _, r in read_records(corpus) if r["id"] == rid("citation"))
    page.update(transcription=text, transcription_visibility=visibility)
    write_record(corpus, page)
    records = CorpusValidator().validate(corpus, tmp_path / "assets")
    if blocked and visibility != "admin":
        with pytest.raises(ValueError) as error:
            compile_publications(records, inputs=inputs)
        assert str(error.value) == (
            f"tracker reference in {visibility} reader output at $.citations[0].transcription"
        )
    else:
        compile_publications(records, inputs=inputs)
    for audience in ("public", "family"):
        visible = visibility in ("public", audience)
        if visible and blocked:
            with pytest.raises(ValueError) as error:
                compile_publication(records, audience, inputs=inputs)
            assert str(error.value) == (
                f"tracker reference in {audience} reader output at $.citations[0].transcription"
            )
            continue
        doc = compile_publication(records, audience, inputs=inputs)
        assert doc["citations"][0].get("transcription") == (text if visible else None)
        app = create_app(
            store=source_store(doc, doc), authorize_family=lambda _: audience == "family"
        )
        client = TestClient(app)
        path = "/sources/" + page["source_id"]
        api, html = client.get("/api" + path), client.get(path)
        assert api.status_code == html.status_code == 200
        assert api.json()["citations"][0].get("transcription") == (text if visible else None)
        assert (f"<blockquote>{escape(text)}</blockquote>" in html.text) == visible
        if not visible:
            assert UUID not in api.text and UUID not in html.text
    assert next(r for r in records if r["id"] == page["id"]) == page


def test_independent_archive_links_preserve_wording_and_targets(tmp_path):
    inputs, _, _ = setup_story(tmp_path, "public")
    corpus = tmp_path / "corpus"
    page = next(r for _, r in read_records(corpus) if r["id"] == rid("citation"))
    first = "https://example.invalid/scan(1)?type=document&lang=en"
    second = f"https://example.invalid/scan?mode=raw&id={UUID}"
    original = f"https://archive.invalid/scan?disposition=attachment&id={UUID}"
    locator = f"{first}|{second}; see [First?]({first})."
    page.update(
        locator=locator,
        locations=[dict(kind="external_original", label="Supplied scan?", url=original)],
    )
    write_record(corpus, page)
    public, family = outputs(tmp_path, inputs, BASELINE)
    segments = locator_segments(locator)
    assert [s["url"] for s in segments if "url" in s] == [first, second, first]
    for approved, doc in ((False, public), (True, family)):
        assert doc["citations"][0]["locator"] == locator
        app = create_app(store=source_store(public, family), authorize_family=lambda _: approved)
        client = TestClient(app)
        path = "/sources/" + page["source_id"]
        data = client.get("/api" + path).json()
        citation = data["citations"][0]
        assert citation["locator"] == locator and citation["segments"] == segments
        assert citation["locations"][0]["url"] == original
        html = client.get(path).text
        assert (
            f'href="{escape(original)}" target="_blank" rel="noopener noreferrer">Supplied scan?'
            in html
        )
        rendered = html.split('<p class="locator">', 1)[1].split("</p>", 1)[0]
        for index, url in enumerate((first, second, first), 1):
            link = (
                f'<a href="{escape(url)}" target="_blank" rel="noopener noreferrer">'
                f'example.invalid record ({index} of 3)<span class="sr-only">'
                " (external site, opens in new tab)</span></a>"
            )
            assert link in rendered
            rendered = rendered.replace(link, url, 1)
        assert rendered == locator


@pytest.mark.parametrize("visibility", ["public", "family"])
@pytest.mark.parametrize("locator", (*ARCHIVAL_LOCATORS, *FOLIO_REFERENCES))
def test_archive_citation_and_blocked_redirect(tmp_path, locator, visibility, caplog):
    inputs, _, _ = setup_story(tmp_path, "public")
    corpus = tmp_path / "corpus"
    page = next(r for _, r in read_records(corpus) if r["id"] == rid("citation"))
    page.update(locator=locator, transcription="FOS-104", transcription_visibility="admin")
    write_record(corpus, page)
    slip = add_slip(tmp_path, f"Workshop slip {UUID}", visibility)
    public, family = outputs(tmp_path, inputs, BASELINE)

    for approved in (False, True):
        visible = approved or visibility == "public"
        client = TestClient(
            create_app(
                store=source_store(public, family),
                authorize_family=lambda _: approved,
                asset_url=lambda *_: target,
            ),
            follow_redirects=False,
        )
        for prefix in ("", "/api"):
            response = client.get(prefix + "/sources/" + page["source_id"])
            assert response.status_code == 200
            assert locator in response.text and "FOS-104" not in response.text
            assert (slip["label"] in response.text) == visible
        download = "/assets/" + slip["id"]
        for query in (
            f"id={UUID}",
            f"collectionIds%5B0%5D={UUID}",
            f"collections%5B0%5D%5Bid%5D={UUID}",
            f"disposition=attachment&id={UUID}",
            f"response-content-disposition=attachment&uuid={UUID}",
            f"type=collection&id={UUID}",
            f"kind=document&collectionId={UUID}",
            f"fileType=attachment&id={UUID}",
            f"type=document&next=https://example.invalid/?id={UUID}",
            f"collectionIds=123,{UUID}",
            f"disposition=attachment&ids=123,{UUID}",
            f"attachmentIds=123,{UUID}a",
        ):
            target = f"https://example.invalid/download?{query}"
            response = client.get(download)
            assert response.status_code == (303 if visible else 404)
            assert response.headers.get("location") == (target if visible else None)
        for path, reason in (
            *((candidate, "tracker reference") for candidate in BLOCKED_PATHS),
            ("download?q=FOS+104", "tracker reference"),
            ("download?q=%2525252520", "excessive encoding"),
        ):
            target = f"https://example.invalid/{path}"
            if "?" not in path:
                target += "?signature=private"
            caplog.clear()
            response = client.get(download)
            assert response.status_code == 404 and "location" not in response.headers, path
            assert "signature" not in response.text and reason not in response.text
            assert caplog.messages == ([f"Blocked asset redirect: {reason}"] if visible else [])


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
