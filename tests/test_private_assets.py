"""Synthetic private asset intake/delivery using the real GCS SDK over local HTTP."""

from __future__ import annotations

import base64
import hashlib
import json
import threading
from email.parser import BytesParser
from email.policy import default
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

import private_assets as assets
import pytest
from browser_scenarios.records import identifier
from google.cloud import storage
from google.oauth2.credentials import Credentials
from operation_files import Stop, private_dir, write_json
from operator_settings import OperatorSettings

from genealogy.model import write_record

CONFIG = {
    "version": 1,
    "project": "synthetic-project",
    "bucket": "synthetic-private-bucket",
    "prefix": "accepted/v1",
}


@pytest.fixture
def source():
    """Actual SDK transport, auth headers, conditional reads and create-only uploads."""
    state = {
        "objects": {},
        "requests": [],
        "failure": None,
        "private": True,
        "interrupt": False,
        "generation_race": False,
    }

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def respond(self, code, data, *, raw=False, length=None):
            payload = data if raw else json.dumps(data).encode()
            self.send_response(code)
            self.send_header(
                "Content-Type", "application/octet-stream" if raw else "application/json"
            )
            self.send_header("Content-Length", str(len(payload) if length is None else length))
            self.end_headers()
            self.wfile.write(payload)
            self.wfile.flush()
            if length is not None:
                self.close_connection = True

        def checked_request(self):
            parsed = urlsplit(self.path)
            state["requests"].append(
                (
                    self.command,
                    parsed.path,
                    parse_qs(parsed.query),
                    self.headers.get("Authorization"),
                )
            )
            if self.headers.get("Authorization") != "Bearer synthetic-token":
                self.respond(401, {"error": {"code": 401, "message": "fixture-private-secret"}})
                return None
            if state["failure"]:
                code = state["failure"]
                self.respond(code, {"error": {"code": code, "message": "fixture-private-secret"}})
                return None
            return parsed

        def do_GET(self):
            parsed = self.checked_request()
            if parsed is None:
                return
            if "/o/" not in parsed.path:
                self.respond(
                    200,
                    {
                        "name": CONFIG["bucket"],
                        "iamConfiguration": {
                            "publicAccessPrevention": "enforced"
                            if state["private"]
                            else "inherited",
                            "uniformBucketLevelAccess": {"enabled": True},
                        },
                    },
                )
                return
            name = unquote(parsed.path.split("/o/", 1)[1])
            blob = state["objects"].get(name)
            if blob is None:
                self.respond(404, {"error": {"code": 404, "message": "fixture-private-secret"}})
                return
            data, generation = blob
            query = parse_qs(parsed.query)
            if "alt" in query:
                assert query.get("ifGenerationMatch") == [str(generation)]
                assert query.get("generation") == [str(generation)]
                if "ranges" in state:
                    header = self.headers.get("Range")
                    state["ranges"].append((header, query))
                    if header is None:
                        self.respond(200, data[: len(data) // 2], raw=True, length=len(data))
                    else:
                        start = int(header.removeprefix("bytes=").removesuffix("-"))
                        self.send_response(206)
                        self.send_header(
                            "Content-Range", f"bytes {start}-{len(data) - 1}/{len(data)}"
                        )
                        self.send_header("Content-Length", str(len(data) - start))
                        self.end_headers()
                        self.wfile.write(data[start:])
                elif state["generation_race"]:
                    self.respond(412, {"error": {"code": 412, "message": "fixture-private-secret"}})
                elif state["interrupt"]:
                    self.respond(200, data[:2], raw=True, length=len(data))
                else:
                    self.respond(200, data, raw=True)
            else:
                self.respond(
                    200,
                    {
                        "bucket": CONFIG["bucket"],
                        "name": name,
                        "size": str(len(data)),
                        "generation": str(generation),
                        "md5Hash": base64.b64encode(hashlib.md5(data).digest()).decode(),
                    },
                )

        def do_POST(self):
            parsed = self.checked_request()
            if parsed is None:
                return
            query = parse_qs(parsed.query)
            assert query.get("ifGenerationMatch") == ["0"]
            body = self.rfile.read(int(self.headers["Content-Length"]))
            message = BytesParser(policy=default).parsebytes(
                ("Content-Type: " + self.headers["Content-Type"] + "\r\n\r\n").encode() + body
            )
            parts = list(message.iter_parts())
            metadata = json.loads(parts[0].get_payload(decode=True))
            data = parts[1].get_payload(decode=True)
            name = metadata["name"]
            if name in state["objects"]:
                self.respond(412, {"error": {"code": 412, "message": "already accepted"}})
                return
            state["objects"][name] = (data, 7)
            import google_crc32c

            self.respond(
                200,
                {
                    "bucket": CONFIG["bucket"],
                    "name": name,
                    "size": str(len(data)),
                    "generation": "7",
                    "crc32c": base64.b64encode(google_crc32c.Checksum(data).digest()).decode(),
                },
            )

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()

    class LocalCredentials(Credentials):
        def refresh(self, request):
            # Exercise SDK authentication retries without contacting a token server.
            self.token = "synthetic-token"

    client = storage.Client(
        project=CONFIG["project"],
        credentials=LocalCredentials("synthetic-token"),
        client_options={"api_endpoint": f"http://127.0.0.1:{server.server_port}"},
    )
    client._http.trust_env = False  # Local disposable HTTP must not use external proxies.
    state["client"] = client
    yield state
    client.close()
    server.shutdown()
    server.server_close()
    worker.join()


SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"


@pytest.fixture
def settings_file(tmp_path):
    settings = json.loads((SCRIPTS / "operator-settings.example.json").read_bytes())
    for key, value in settings.items():
        if isinstance(value, str) and value.startswith("/"):
            settings[key] = str(tmp_path / value[1:])
    path = tmp_path / "site.json"
    write_json(path, settings)
    return path


@pytest.fixture
def release(tmp_path, settings_file, monkeypatch):
    settings = OperatorSettings.load(settings_file)
    private_dir(settings.operator_dir)
    private_dir(settings.asset_root)
    monkeypatch.setattr(assets.os.path, "ismount", lambda path: path == settings.asset_mount)
    write_json(settings.asset_source, CONFIG)
    checkout = tmp_path / "checkout"
    data = b"Invented workshop slip"
    (checkout / "assets").mkdir(parents=True)
    (checkout / "assets/slip.txt").write_bytes(data)
    shared = dict(
        schema_version=1,
        visibility="admin",
        retired=False,
        rights_basis="unknown",
        redistribution="restricted",
    )
    write_record(
        checkout / "corpus",
        dict(
            shared,
            type="source",
            id=identifier("source", 1),
            title="Invented source",
            source_kind="research_report",
        ),
    )
    write_record(
        checkout / "corpus",
        dict(
            shared,
            type="asset",
            id=identifier("asset", 1),
            source_id=identifier("source", 1),
            storage_key="slip.txt",
            label="Workshop slip",
            media_type="text/plain",
            sha256=hashlib.sha256(data).hexdigest(),
            byte_size=len(data),
        ),
    )
    return tmp_path / "checkout/corpus", settings


def seed(release, source):
    corpus, settings = release
    (row,) = assets.inventory(corpus)
    payload = (corpus.parent / "assets" / row["storage_key"]).read_bytes()
    key = CONFIG["prefix"] + "/sha256/" + row["sha256"]
    source["objects"][key] = (payload, 7)
    return row, key, payload, settings.asset_root / row["storage_key"]


def test_real_sdk_create_only_readback_delivery_audit(release, source, tmp_path):
    corpus, settings = release
    row, key, payload, target = seed(release, source)
    source["objects"].clear()
    original = tmp_path / "original"
    original.write_bytes(payload)
    receipt = tmp_path / "receipts" / "intake.json"
    client = source["client"]

    def accept():
        return assets.intake(
            corpus, row["id"], original, settings.asset_source, receipt, client=client
        )

    first = accept()
    assert first == accept() == json.loads(receipt.read_bytes())
    assert first["generation"] == "7"
    assert source["objects"] == {key: (payload, 7)}
    original.unlink()
    settings.asset_root.rmdir()
    assert assets.audit(corpus, settings.asset_root)["unsafe_root"]
    assert not settings.asset_root.exists()
    private_dir(settings.asset_root)
    report = assets.deliver(corpus, settings, client=client)
    assert report["objects"][0]["generation"] == "7"
    assert target.read_bytes() == payload and target.stat().st_nlink == 1
    assert target.stat().st_mode & 0o777 == 0o600
    assert assets.audit(corpus, settings.asset_root)["verified"] == 1
    assert all(r[3] == "Bearer synthetic-token" for r in source["requests"])
    settings.asset_source.unlink()
    assert assets.deliver(corpus, settings)["installed"] == 0
    target.write_bytes(b"conflict")
    assert assets.audit(corpus, settings.asset_root)["unsafe_ids"] == [row["id"]]
    with pytest.raises(Stop, match="conflict"):
        assets.deliver(corpus, settings)
    assert target.read_bytes() == b"conflict"


@pytest.mark.parametrize(
    "failure", [401, 403, 404, 412, "size", "hash", "interrupt", "generation", "zero"]
)
def test_download_failure_and_retry(release, source, failure, monkeypatch):
    corpus, settings = release
    row, key, payload, target = seed(release, source)
    # Keep retries deterministic on a truncated loopback response.
    from google.cloud.storage import retry

    monkeypatch.setattr(retry.DEFAULT_RETRY, "with_deadline", lambda _: None)
    if isinstance(failure, int):
        source["failure"] = failure
    elif failure == "size":
        source["objects"][key] = (payload + b"!", 7)
    elif failure == "hash":
        source["objects"][key] = (payload[::-1], 7)
    elif failure == "zero":
        source["objects"][key] = (payload, 0)
    else:
        source["interrupt"] = failure == "interrupt"
        source["generation_race"] = failure == "generation"
    with pytest.raises(Stop) as exc:
        assets.deliver(corpus, settings, client=source["client"])
    assert "fixture-private-secret" not in str(exc.value)
    assert str(exc.value).startswith(
        {
            401: "Private asset authentication failed",
            403: "Private asset permission denied",
            412: "Private asset source generation changed",
        }.get(failure, "Private")
    )
    assert not target.exists() and not list(settings.asset_root.rglob(".asset-transfer-*"))
    source.update(failure=None, interrupt=False, generation_race=False)
    source["objects"][key] = (payload, 7)
    assert assets.deliver(corpus, settings, client=source["client"])["installed"] == 1
    assert target.read_bytes() == payload


def test_conflicting_intake_never_issues_receipt(release, source, tmp_path):
    corpus, settings = release
    row, key, payload, _ = seed(release, source)
    source["objects"][key] = (payload[::-1], 7)
    original = tmp_path / "incoming"
    original.write_bytes(payload)
    receipt = tmp_path / "receipts/result"
    with pytest.raises(Stop, match="conflict"):
        assets.intake(
            corpus, row["id"], original, settings.asset_source, receipt, client=source["client"]
        )
    assert not receipt.exists() and source["objects"][key] == (payload[::-1], 7)


def test_public_bucket_and_emulator_rejected(source, monkeypatch):
    source["private"] = False
    with pytest.raises(Stop, match="public access"):
        assets.GCS(CONFIG, client=source["client"])
    monkeypatch.setenv("STORAGE_EMULATOR_HOST", "http://example.invalid")
    with pytest.raises(Stop, match="emulator"):
        assets.GCS(CONFIG)


@pytest.mark.parametrize(
    "key",
    [
        "",
        ".",
        "/abs",
        "../escape",
        ".git/config",
        "nested/.git/config",
        "a//b",
        "a/./b",
        "a\\b",
        "a\nb",
        "sub/.asset-delivery.lock",
    ],
)
def test_unsafe_storage_key(key):
    with pytest.raises(Stop):
        assets.asset_rows([dict(type="asset", storage_key=key, byte_size=1, sha256="0" * 64)])


@pytest.mark.parametrize("key,digest", [("a", "1"), ("a/b", "0")])
def test_conflicting_keys(key, digest):
    first = dict(type="asset", storage_key="a", sha256="0" * 64, byte_size=1)
    with pytest.raises(Stop):
        assets.asset_rows([first, dict(first, storage_key=key, sha256=digest * 64)])


def test_invalid_corpus_fails_before_disk_write(release):
    corpus, settings = release
    next(corpus.rglob("*.json")).write_bytes(b"{")
    with pytest.raises(Stop, match="metadata"):
        assets.deliver(corpus, settings)
    assert not list(settings.asset_root.iterdir())


def test_delivery_rejects_link_and_respects_lock(release, tmp_path):
    from operation_files import locked

    corpus, settings = release
    root = settings.asset_root
    private_dir(root)
    with locked(root / ".asset-delivery.lock"), pytest.raises(Stop, match="holds"):
        assets.deliver(corpus, settings)
    (root / "slip.txt").symlink_to(tmp_path / "absent")
    with pytest.raises(Stop, match="Symlink"):
        assets.deliver(corpus, settings)
    assert not (tmp_path / "absent").exists()


def test_reader_identity_and_token_endpoint(release, monkeypatch):
    from types import SimpleNamespace

    from google.oauth2 import service_account

    _, settings = release
    config = dict(CONFIG, credentials_file=str(settings.reader_key))
    info = dict(
        type="service_account",
        client_email=settings.reader,
        token_uri="https://oauth2.googleapis.com/token",
    )
    with pytest.raises(Stop, match="ADC"):
        assets.GCS(CONFIG, settings=settings)
    for change in (
        dict(client_email=settings.runtime_sa),
        dict(type="authorized_user"),
        dict(token_uri="https://example.invalid/token"),
    ):
        write_json(settings.reader_key, {**info, **change})
        with pytest.raises(Stop, match="identity|endpoint"):
            assets.reader_credentials(config, settings)
    write_json(settings.reader_key, info)
    for change in (dict(project="another-example"), dict(credentials_file="/other/key")):
        with pytest.raises(Stop, match="settings"):
            assets.reader_credentials({**config, **change}, settings)
    settings.reader_key.chmod(0o644)
    with pytest.raises(Stop, match="mode"):
        assets.reader_credentials(config, settings)
    settings.reader_key.chmod(0o600)

    def credentials(doc, *, scopes):
        assert doc == info
        assert scopes == ["https://www.googleapis.com/auth/devstorage.read_only"]
        return SimpleNamespace(service_account_email=email)

    monkeypatch.setattr(service_account.Credentials, "from_service_account_info", credentials)
    email = settings.runtime_sa
    with pytest.raises(Stop, match="Runtime"):
        assets.reader_credentials(config, settings)
    email = settings.reader
    assert assets.reader_credentials(config, settings).service_account_email == email


@pytest.mark.parametrize(
    "change",
    [
        dict(version=True),
        dict(extra=True),
        dict(prefix="../source"),
        dict(credentials_file="relative"),
        dict(project="Bad!"),
    ],
)
def test_source_config_rejects_unsafe_values(tmp_path, change):
    path = tmp_path / "source"
    write_json(path, {**CONFIG, **change})
    with pytest.raises(Stop):
        assets.source_config(path)


def test_receipts_never_overwrite(tmp_path):
    receipt = tmp_path / "protected" / "receipt"
    assets.issue_receipt(receipt, {"generation": "7"})
    with pytest.raises(Stop, match="Conflicting"):
        assets.issue_receipt(receipt, {"generation": "8"})
    assert json.loads(receipt.read_bytes()) == {"generation": "7"}


def test_source_checks_credential_file_before_use(release):
    _, settings = release
    write_json(settings.asset_source, dict(CONFIG, credentials_file=str(settings.reader_key)))
    with pytest.raises(Stop, match="unavailable") as error:
        assets.source_config(settings.asset_source)
    assert str(settings.reader_key) not in str(error.value)
    settings.reader_key.symlink_to(settings.asset_source)
    with pytest.raises(Stop, match="Symlink"):
        assets.source_config(settings.asset_source)
    settings.reader_key.unlink()
    write_json(settings.reader_key, {})
    settings.reader_key.chmod(0o644)
    with pytest.raises(Stop, match="mode"):
        assets.source_config(settings.asset_source)


def test_nested_repository_is_never_a_destination(tmp_path):
    repo = tmp_path / "nested"
    private_dir(repo)
    (repo / ".git").mkdir()
    with pytest.raises(Stop, match="Git"):
        assets.destination(tmp_path, "nested/file", create=True)


def test_explicit_reader_credentials_reach_sdk(release, source, monkeypatch):
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    corpus, settings = release
    seed(release, source)
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    write_json(
        settings.reader_key,
        dict(
            type="service_account",
            client_email=settings.reader,
            token_uri="https://oauth2.googleapis.com/token",
            private_key_id="synthetic-key",
            private_key=key.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption(),
            ).decode(),
        ),
    )
    write_json(settings.asset_source, dict(CONFIG, credentials_file=str(settings.reader_key)))
    seen = []

    def client(**kwargs):
        seen.append(kwargs)
        return source["client"]

    monkeypatch.setattr(storage, "Client", client)
    assert assets.deliver(corpus, settings)["installed"] == 1
    (call,) = seen
    assert call["project"] == settings.project
    assert call["credentials"].service_account_email == settings.reader
    assert call["credentials"].scopes == ["https://www.googleapis.com/auth/devstorage.read_only"]
    assert call["client_options"] == {"api_endpoint": "https://storage.googleapis.com"}


@pytest.mark.parametrize("missing", ["mount", "root"])
def test_missing_asset_storage_fails_before_any_writes(release, source, monkeypatch, missing):
    corpus, settings = release
    if missing == "root":
        settings.asset_root.rmdir()
    else:
        monkeypatch.setattr(assets.os.path, "ismount", lambda _: False)
    with pytest.raises(Stop, match="mount"):
        assets.deliver(corpus, settings, client=source["client"])
    assert not source["requests"]
    assert not list(settings.asset_root.glob("*"))
    assert settings.asset_root.exists() == (missing != "root")


@pytest.mark.parametrize("mode", [0o500, 0o600, 0o750, 0o755])
def test_exact_subdirectory_permissions(release, source, mode):
    corpus, settings = release
    (row,) = assets.inventory(corpus)
    write_record(corpus, dict(row, storage_key="nested/slip.txt"))
    folder = settings.asset_root / "nested"
    folder.mkdir()
    folder.chmod(mode)
    try:
        with pytest.raises(Stop, match="directory"):
            assets.deliver(corpus, settings, client=source["client"])
        assert assets.audit(corpus, settings.asset_root)["unsafe_ids"] == [row["id"]]
        assert not source["requests"]
    finally:
        folder.chmod(0o700)


def test_sdk_resumes_partial_download_on_pinned_generation(release, source):
    corpus, settings = release
    (row,) = assets.inventory(corpus)
    data = bytes(range(256)) * 2048
    digest = hashlib.sha256(data).hexdigest()
    write_record(corpus, dict(row, byte_size=len(data), sha256=digest))
    source["objects"][CONFIG["prefix"] + "/sha256/" + digest] = (data, 71)
    source["ranges"] = []
    result = assets.deliver(corpus, settings, client=source["client"])
    initial, resume = source["ranges"]
    assert initial[0] is None
    assert resume[0] == f"bytes={len(data) // 2}-"
    for _, query in source["ranges"]:
        assert query["ifGenerationMatch"] == query["generation"] == ["71"]
    assert result["objects"][0]["generation"] == "71"
    assert (settings.asset_root / row["storage_key"]).read_bytes() == data


def test_resumed_receipt_only_attests_new_downloads(release, source):
    corpus, settings = release
    first, _, payload, target = seed(release, source)
    other = b"Second invented asset"
    digest = hashlib.sha256(other).hexdigest()
    second = dict(
        first,
        id=identifier("asset", 2),
        storage_key="second.txt",
        byte_size=len(other),
        sha256=digest,
    )
    write_record(corpus, second)
    with pytest.raises(Stop, match="missing"):
        assets.deliver(corpus, settings, client=source["client"])
    assert target.read_bytes() == payload
    source["objects"].clear()
    source["objects"][CONFIG["prefix"] + "/sha256/" + digest] = (other, 9)
    result = assets.deliver(corpus, settings, client=source["client"])
    assert result["installed"] == 1 and result["verified"] == 2
    assert [(o["asset_id"], o["generation"]) for o in result["objects"]] == [(second["id"], "9")]


def test_intake_rejects_growth_before_upload(release, source, tmp_path, monkeypatch):
    corpus, settings = release
    row, _, payload, _ = seed(release, source)
    original = tmp_path / "original"
    original.write_bytes(payload)
    receipt = tmp_path / "protected/receipt"
    open_verified = assets.open_verified

    def grow(path, record):
        stream = open_verified(path, record)
        with path.open("ab") as f:
            f.write(b"unexpected growth")
        return stream

    monkeypatch.setattr(assets, "open_verified", grow)
    with pytest.raises(Stop, match="exceeded"):
        assets.intake(
            corpus, row["id"], original, settings.asset_source, receipt, client=source["client"]
        )
    assert not receipt.exists() and not source["requests"]


def test_nested_device_refused(tmp_path):
    with pytest.raises(Stop, match="device"):
        assets.managed_directory(tmp_path, create=False, device=tmp_path.stat().st_dev + 1)


def test_shared_storage_is_counted_once(release, source):
    corpus, settings = release
    first, _, _, _ = seed(release, source)
    second = dict(first, id=identifier("asset", 2))
    write_record(corpus, second)
    result = assets.deliver(corpus, settings, client=source["client"])
    assert result["installed"] == result["verified"] == 1
    assert result["objects"][0]["asset_id"] == second["id"]
