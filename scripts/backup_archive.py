"""Build and inspect operational archives without connecting to a database."""

from __future__ import annotations

import hashlib
import json
import os
import re
import tarfile
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from asset_transfer import sync_directory
from operation_files import Stop, atomic, no_links

from genealogy.auth.operator import REVIEWED_INVENTORIES

FORMAT = "genealogy-operational-backup-v2"
LEGACY_FORMAT = "genealogy-operational-backup-v1"
LIMIT = 64 * 1024 * 1024

PAYLOADS = {"authz.dump", "authz.json", "source-manifest.json"}


def outside_repository(output: Path) -> None:
    no_links(output)
    repo = Path(__file__).resolve().parents[1]
    if output.resolve() == repo or repo in output.resolve().parents:
        raise Stop("Keep backup output outside the repository")


def digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def metadata(export: dict[str, Any]) -> dict[str, Any]:
    if (
        not isinstance(export, dict)
        or export.get("format") != "genealogy-authz-v1"
        or not isinstance(export.get("tables"), dict)
        or frozenset(export["tables"]) not in REVIEWED_INVENTORIES
    ):
        raise Stop("Operational export has an unsupported table inventory")
    tables = export["tables"]
    if any(not isinstance(rows, list) for rows in tables.values()):
        raise Stop("Invalid operational export rows")
    decisions = tables["decision"]

    def decision_time(row: dict[str, Any]) -> datetime:
        value = datetime.fromisoformat(row["occurred_at"])
        if value.tzinfo is None:
            raise Stop("Decision timestamp must include its timezone")
        return value.astimezone(timezone.utc)

    if any(not isinstance(row, dict) for row in decisions):
        raise Stop("Invalid decision rows")
    try:
        last = max(decisions, key=lambda row: (decision_time(row), row["id"]), default=None)
    except (KeyError, TypeError, ValueError, OverflowError):
        raise Stop("Invalid decision rows") from None
    return {
        "row_counts": {table: len(tables[table]) for table in tables},
        "latest_decision": (
            {"id": last["id"], "occurred_at": decision_time(last).isoformat()} if last else None
        ),
    }


def package(root: Path, release: dict[str, Any], summary: dict[str, Any]) -> dict[str, Any]:
    """Package a trusted private staging directory, replacing only a complete archive."""
    outside_repository(root)
    target = root / "backup.tar"
    no_links(target)
    files = {}
    for name in sorted(PAYLOADS):
        path = root / name
        no_links(path)
        if not path.is_file() or path.stat().st_size > LIMIT:
            raise Stop("Backup payload absent or exceeds the 64 MiB limit")
        files[name] = {"sha256": digest(path), "bytes": path.stat().st_size}
    manifest = {
        "format": FORMAT,
        "packaged_at": datetime.now(timezone.utc).isoformat(),
        "release": release,
        **summary,
        "files": files,
        "source_inventory": "operator-supplied; hashes preserved, source bytes not verified here",
        "independent_copy_verified": False,
    }
    atomic(root / "manifest.json", (json.dumps(manifest, sort_keys=True, indent=2) + "\n").encode())
    fd, name_tmp = tempfile.mkstemp(dir=root)
    try:
        with os.fdopen(fd, "wb") as stream:
            with tarfile.open(fileobj=stream, mode="w") as archive:
                for name in sorted(PAYLOADS | {"manifest.json"}):
                    archive.add(root / name, arcname=name, recursive=False)
            if stream.tell() > LIMIT:
                raise Stop("Combined operational archive exceeds 64 MiB")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name_tmp, target)
        sync_directory(root)
    finally:
        Path(name_tmp).unlink(missing_ok=True)
    return manifest


def verify_copy(path: Path, expected: str) -> dict[str, Any]:
    no_links(path)
    expected = expected.lower()
    if not re.fullmatch(r"[0-9a-f]{64}", expected) or digest(path) != expected:
        raise Stop("Copied archive does not match the expected SHA256")
    read_archive(path)
    return {
        "archive_matches": True,
        "archive_verified": True,
        "sha256": expected,
        "independent_location_assessed": False,
    }


def _load_json(data: bytes) -> Any:
    try:
        return json.loads(data)
    except (ValueError, RecursionError):
        raise Stop("Invalid archive JSON") from None


def read_archive(archive_path: Path) -> tuple[dict[str, Any], dict[str, bytes]]:
    no_links(archive_path)
    if archive_path.stat().st_size > LIMIT:
        raise Stop("Operational archive exceeds 64 MiB")
    payloads: dict[str, bytes] = {}
    try:
        # Never extractall: reject duplicate paths, links, special files and traversal.
        with tarfile.open(archive_path, "r:") as archive:
            for member in archive:
                if (
                    member.name not in PAYLOADS | {"manifest.json"}
                    or not member.isfile()
                    or member.name in payloads
                    or member.size > LIMIT
                ):
                    raise Stop("Unexpected archive member")
                stream = archive.extractfile(member)
                assert stream is not None
                payloads[member.name] = stream.read(LIMIT + 1)
    except (tarfile.TarError, ValueError, OverflowError):
        raise Stop("Invalid backup archive") from None
    if set(payloads) != PAYLOADS | {"manifest.json"}:
        raise Stop("Incomplete operational archive")
    manifest = _load_json(payloads["manifest.json"])
    if (
        not isinstance(manifest, dict)
        or manifest.get("format") not in (FORMAT, LEGACY_FORMAT)
        or not isinstance(manifest.get("files"), dict)
        or set(manifest["files"]) != PAYLOADS
    ):
        raise Stop("Unsupported backup manifest")
    for name in PAYLOADS:
        entry = manifest["files"][name]
        if entry != {
            "sha256": hashlib.sha256(payloads[name]).hexdigest(),
            "bytes": len(payloads[name]),
        }:
            raise Stop("Backup payload hash/size mismatch")
    if not payloads["authz.dump"].startswith(b"PGDMP"):
        raise Stop("Expected a native custom-format PostgreSQL archive")
    summary = metadata(_load_json(payloads["authz.json"]))
    if any(manifest.get(k) != value for k, value in summary.items()):
        raise Stop("Operational export disagrees with manifest")
    if not isinstance(_load_json(payloads["source-manifest.json"]), dict):
        raise Stop("Source manifest must be a JSON object")
    return manifest, payloads


def unpack(archive_path: Path, output: Path) -> dict[str, Any]:
    manifest, payloads = read_archive(archive_path)
    summary = metadata(_load_json(payloads["authz.json"]))
    outside_repository(output)
    output.mkdir(mode=0o700)
    for name, data in payloads.items():
        atomic(output / name, data)
    return {
        "archive_verified": True,
        **summary,
        "database_restored": False,
        "snapshot_at": manifest.get("snapshot_at"),
        "release": manifest.get("release"),
    }
