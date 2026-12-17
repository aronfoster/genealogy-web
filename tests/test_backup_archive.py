import io
import json
import tarfile

import backup_archive as backup
import pytest
from operation_files import Stop, atomic

from genealogy.auth.operator import TABLES


def sample_package(root):
    payload = {"format": "genealogy-authz-v1", "tables": {table: [] for table in TABLES}}
    atomic(root / "authz.json", json.dumps(payload).encode())
    atomic(root / "authz.dump", b"PGDMPsynthetic-container-only")
    atomic(root / "source-manifest.json", b'{"source":"synthetic inventory"}')
    return backup.package(root, {"runtime_commit": "a" * 40}, backup.metadata(payload))


def test_archive_roundtrip_and_wrong_copy(tmp_path):
    sample_package(tmp_path)
    archive = tmp_path / "backup.tar"
    assert backup.verify_copy(archive, backup.digest(archive).upper())["archive_matches"]
    with pytest.raises(Stop):
        backup.verify_copy(archive, "0" * 64)
    result = backup.unpack(archive, tmp_path / "restored")
    assert result["archive_verified"] and not result["database_restored"]
    assert (tmp_path / "restored/authz.json").read_bytes() == (tmp_path / "authz.json").read_bytes()
    with pytest.raises(FileExistsError):
        backup.unpack(archive, tmp_path / "restored")


@pytest.mark.parametrize(
    "kind", ["tamper", "duplicate", "traversal", "symlink", "extra", "missing"]
)
def test_archive_rejection_without_output(tmp_path, kind):
    sample_package(tmp_path)
    path = tmp_path / "bad.tar"
    with tarfile.open(tmp_path / "backup.tar") as original, tarfile.open(path, "w") as changed:
        for member in original:
            if kind == "missing" and member.name == "authz.dump":
                continue
            data = original.extractfile(member).read()
            if kind == "tamper" and member.name == "authz.json":
                data += b" "
                member.size = len(data)
            changed.addfile(member, io.BytesIO(data))
            if kind == "duplicate" and member.name == "authz.json":
                changed.addfile(member, io.BytesIO(data))
        if kind in {"traversal", "symlink", "extra"}:
            member = tarfile.TarInfo("../escape" if kind == "traversal" else "extra")
            if kind == "symlink":
                member.type = tarfile.SYMTYPE
                member.linkname = "/etc/passwd"
            changed.addfile(member)
    with pytest.raises(Stop):
        backup.unpack(path, tmp_path / "output")
    assert not (tmp_path / "output").exists()


@pytest.mark.parametrize("payload", ["manifest.json", "authz.json"])
def test_non_object_json_rejected_without_output(tmp_path, payload):
    sample_package(tmp_path)
    if payload == "authz.json":
        (tmp_path / payload).write_text("[]")
        backup.package(
            tmp_path, {}, {"row_counts": dict.fromkeys(TABLES, 0), "latest_decision": None}
        )
    else:
        (tmp_path / payload).write_text("[]")
    archive = tmp_path / "invalid.tar"
    with tarfile.open(archive, "w") as tar:
        for name in backup.PAYLOADS | {"manifest.json"}:
            tar.add(tmp_path / name, arcname=name)
    with pytest.raises(Stop):
        backup.unpack(archive, tmp_path / "output")
    assert not (tmp_path / "output").exists()


def test_decision_marker_uses_instants_not_timestamp_strings():
    payload = {"format": "genealogy-authz-v1", "tables": {table: [] for table in TABLES}}
    payload["tables"]["decision"] = [
        {"id": "earlier", "occurred_at": "2026-10-01 14:00:00+03:00"},
        {"id": "later", "occurred_at": "2026-10-01 12:00:00+00:00"},
    ]
    assert backup.metadata(payload)["latest_decision"] == {
        "id": "later",
        "occurred_at": "2026-10-01T12:00:00+00:00",
    }


def test_legacy_decrypted_archive_remains_readable(tmp_path, monkeypatch):
    monkeypatch.setattr(backup, "FORMAT", backup.LEGACY_FORMAT)
    sample_package(tmp_path)
    monkeypatch.undo()
    assert backup.unpack(tmp_path / "backup.tar", tmp_path / "legacy")["archive_verified"]


def test_oversize_operational_archive_rejected_without_output(tmp_path, monkeypatch):
    sample_package(tmp_path)
    monkeypatch.setattr(backup, "LIMIT", 100)
    with pytest.raises(Stop, match="exceeds 64 MiB"):
        backup.unpack(tmp_path / "backup.tar", tmp_path / "output")
    assert not (tmp_path / "output").exists()


@pytest.mark.parametrize("name", ["authz.dump", "backup.tar"])
def test_package_refuses_linked_inputs_and_outputs(tmp_path, name):
    sample_package(tmp_path)
    archive = tmp_path / "backup.tar"
    assert archive.stat().st_mode & 0o777 == 0o600
    path = tmp_path / name
    saved = path.rename(tmp_path / "saved")
    before = saved.read_bytes()
    path.symlink_to(saved)
    with pytest.raises(Stop, match="Symlink"):
        backup.package(tmp_path, {}, {})
    assert saved.read_bytes() == before


def test_package_failure_keeps_previous_archive(tmp_path, monkeypatch):
    sample_package(tmp_path)
    archive = tmp_path / "backup.tar"
    before = archive.read_bytes()
    monkeypatch.setattr(backup, "LIMIT", 4096)
    with pytest.raises(Stop, match="Combined"):
        sample_package(tmp_path)
    assert archive.read_bytes() == before


@pytest.mark.parametrize(
    "row",
    [
        {"id": "private", "occurred_at": "private-date"},
        {"id": "private"},
        {"occurred_at": "2026-01-01T00:00:00Z"},
        {"id": "private", "occurred_at": None},
        {"id": "private", "occurred_at": "0001-01-01T00:00:00+01:00"},
    ],
    ids=["timestamp", "missing-time", "missing-id", "type", "overflow"],
)
def test_bad_decision_has_fixed_diagnostic(row):
    payload = {"format": "genealogy-authz-v1", "tables": {table: [] for table in TABLES}}
    payload["tables"]["decision"] = [row]
    with pytest.raises(Stop, match="^Invalid decision rows$"):
        backup.metadata(payload)


@pytest.mark.parametrize(
    "name", ["authz.json", "manifest.json", "source-manifest.json", "backup.tar"]
)
def test_corruption_has_fixed_diagnostic(tmp_path, name):
    sample_package(tmp_path)
    path = tmp_path / name
    path.write_bytes(b"\xffprivate" if name == "source-manifest.json" else b'{"private":')
    archive = tmp_path / "backup.tar"
    if name in backup.PAYLOADS:
        backup.package(
            tmp_path, {}, {"row_counts": dict.fromkeys(TABLES, 0), "latest_decision": None}
        )
    elif name == "manifest.json":
        with tarfile.open(archive, "w") as tar:
            for member in backup.PAYLOADS | {name}:
                tar.add(tmp_path / member, arcname=member)
    message = "Invalid backup archive" if name == "backup.tar" else "Invalid archive JSON"
    with pytest.raises(Stop, match=f"^{message}$"):
        backup.unpack(archive, tmp_path / "output")
    assert not (tmp_path / "output").exists()


def test_archive_directory_sync_failure_prevents_success(tmp_path, monkeypatch):
    import os

    sync = os.fsync

    def fail_after_replace(fd):
        if (tmp_path / "backup.tar").exists() and os.path.samestat(os.fstat(fd), tmp_path.stat()):
            raise OSError("directory sync failed")
        sync(fd)

    monkeypatch.setattr(os, "fsync", fail_after_replace)
    with pytest.raises(OSError, match="directory sync failed"):
        sample_package(tmp_path)
