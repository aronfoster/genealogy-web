"""Private, content-addressed source intake and automatic release asset delivery.

Source bytes never enter Git, projections, logs or a public serving directory.
The existing reviewed corpus supplies the installation key, SHA256 and byte size.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import stat
import tempfile
from pathlib import Path, PurePosixPath
from typing import Any, BinaryIO

from asset_transfer import (
    BoundedWriter,
    install_no_replace,
    open_verified,
    sync_directory,
    transfer,
    verify,
)
from operation_files import Stop, locked, no_links, private_dir, private_read, write_json
from operator_settings import OperatorSettings, absolute_path, protected_object

SHA = re.compile(r"[0-9a-f]{64}")


def source_config(path: Path) -> dict[str, Any]:
    try:
        config = protected_object(path)
    except FileNotFoundError:
        raise Stop(
            "Private asset source is not configured; complete the one-time private source setup, then retry"
        ) from None
    if (
        not isinstance(config, dict)
        or set(config)
        not in (
            {"version", "project", "bucket", "prefix"},
            {"version", "project", "bucket", "prefix", "credentials_file"},
        )
        or type(config["version"]) is not int
        or config["version"] != 1
        or not isinstance(config["project"], str)
        or not re.fullmatch(r"[a-z][a-z0-9-]{4,61}[a-z0-9]", config["project"])
        or not isinstance(config["bucket"], str)
        or not re.fullmatch(r"[a-z0-9][a-z0-9._-]{1,220}[a-z0-9]", config["bucket"])
        or not isinstance(config["prefix"], str)
        or not re.fullmatch(r"[a-zA-Z0-9_-]+(?:/[a-zA-Z0-9_-]+)*", config["prefix"])
    ):
        raise Stop("Invalid private asset source configuration")
    if "credentials_file" in config:
        if (
            not isinstance(config["credentials_file"], str)
            or not Path(config["credentials_file"]).is_absolute()
        ):
            raise Stop("Private reader credentials_file must be an absolute protected path")
        try:
            private_read(absolute_path(config["credentials_file"]), max_bytes=65536)
        except OSError:
            raise Stop("Protected reader credential is unavailable") from None
    return config


def inventory(corpus: Path) -> list[dict[str, Any]]:
    # Validate the selected release's complete metadata before accepting any path.
    from genealogy.validation import CorpusInvalid, CorpusValidator

    try:
        records = CorpusValidator().validate(corpus)
    except CorpusInvalid:
        raise Stop("Asset delivery requires valid reviewed corpus metadata") from None
    return asset_rows(records)


def asset_rows(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Select originals and check their storage keys before opening any files."""
    rows = [r for r in records if r["type"] == "asset"]
    keys: dict[str, tuple[str, int]] = {}
    for row in rows:
        key = row["storage_key"]
        parts = PurePosixPath(key).parts
        if (
            not parts
            or PurePosixPath(key).is_absolute()
            or ".." in parts
            or ".git" in parts
            or key != "/".join(parts)
            or "\\" in key
            or any(ord(c) < 32 or ord(c) == 127 for c in key)
            or any(part.startswith(".asset-") for part in parts)
        ):
            raise Stop("Unsafe private asset storage key; correct the reviewed corpus")
        signature = (row["sha256"], row["byte_size"])
        if key in keys and keys[key] != signature:
            raise Stop("Conflicting private asset records share an installation key")
        keys[key] = signature
    if any(str(parent) in keys for key in keys for parent in PurePosixPath(key).parents):
        raise Stop("Private asset file/directory keys conflict")
    return rows


def source_failure(exc: Exception) -> Stop:
    # SDK exception messages can contain object names, request URLs and credentials.
    code = getattr(exc, "code", None)
    code = code if isinstance(code, int) else 0
    category = {
        401: "authentication failed",
        403: "permission denied",
        404: "accepted source is missing",
        412: "source generation changed",
    }.get(code, "source request failed")
    return Stop(f"Private asset {category}; verify durable intake and source access, then retry")


def reader_credentials(config: dict[str, Any], settings: OperatorSettings) -> Any:
    from google.oauth2 import service_account

    if not config.get("credentials_file"):
        raise Stop(
            "Delivery requires an explicit root-only asset-reader credential; VM ADC is forbidden"
        )
    try:
        settings.validate()
        if config["project"] != settings.project or config["credentials_file"] != str(
            settings.reader_key
        ):
            raise Stop("Source does not match the protected reader settings")
        info = protected_object(settings.reader_key)
        expected = settings.reader
        if info.get("type") != "service_account" or info.get("client_email") != expected:
            raise Stop(
                "Delivery requires the configured reader identity; runtime credentials are forbidden"
            )
        # Do not let a credential document redirect signed assertions or tokens.
        if info.get("token_uri") != "https://oauth2.googleapis.com/token":
            raise Stop("Private reader credential must use the Google token endpoint")
        credentials = service_account.Credentials.from_service_account_info(  # type: ignore[no-untyped-call]
            info, scopes=["https://www.googleapis.com/auth/devstorage.read_only"]
        )
        if credentials.service_account_email != expected:
            raise Stop("Runtime identity is forbidden for private delivery")
        return credentials
    except Stop:
        raise
    except Exception:
        raise Stop("Invalid protected private reader credential") from None


class GCS:
    def __init__(
        self,
        config: dict[str, Any],
        *,
        settings: OperatorSettings | None = None,
        client: Any = None,
        intake: bool = False,
    ):
        from google.cloud import storage  # type: ignore[import-untyped]
        from google.cloud.storage.retry import DEFAULT_RETRY  # type: ignore[import-untyped]

        self.retry = DEFAULT_RETRY.with_deadline(60)
        self.prefix = config["prefix"]
        try:
            if client is None:
                if os.environ.get("STORAGE_EMULATOR_HOST"):
                    raise Stop("Storage emulator configuration is forbidden for private delivery")
                if intake:
                    credentials = None
                elif settings is None:
                    raise Stop("Explicit operator settings required for delivery")
                else:
                    credentials = reader_credentials(config, settings)
                client = storage.Client(
                    project=config["project"],
                    credentials=credentials,
                    client_options={"api_endpoint": "https://storage.googleapis.com"},
                )
            self.bucket = client.bucket(config["bucket"])
            self.bucket.reload(timeout=30, retry=self.retry)
            iam = self.bucket.iam_configuration
            if (
                iam.public_access_prevention != "enforced"
                or not iam.uniform_bucket_level_access_enabled
            ):
                raise Stop(
                    "Private source bucket must enforce public access prevention and uniform bucket access"
                )
        except Stop:
            raise
        except Exception as exc:
            raise source_failure(exc) from None

    def blob(self, row: dict[str, Any]) -> Any:
        if not SHA.fullmatch(row["sha256"]):
            raise Stop("Invalid private asset digest")
        return self.bucket.blob(self.prefix + "/sha256/" + row["sha256"])

    def fetch(self, row: dict[str, Any], stream: BinaryIO) -> str:
        generation = self.download(row, BoundedWriter(stream, row["byte_size"]))
        verify(stream, row)
        return generation

    def download(self, row: dict[str, Any], writer: BoundedWriter) -> str:
        """The caller verifies the complete stream before publishing it."""
        try:
            blob = self.blob(row)
            blob.reload(timeout=30, retry=self.retry)
            if (
                blob.size != row["byte_size"]
                or type(blob.generation) is not int
                or blob.generation <= 0
            ):
                raise Stop("Private source metadata conflicts with the reviewed size/generation")
            generation = int(blob.generation)
            blob.download_to_file(
                writer,
                if_generation_match=generation,
                raw_download=True,
                checksum="auto",
                timeout=60,
                retry=self.retry,
            )
            return str(generation)
        except Stop:
            raise
        except Exception as exc:
            raise source_failure(exc) from None

    def accept(self, row: dict[str, Any], stream: BinaryIO) -> None:
        from google.api_core.exceptions import PreconditionFailed

        verify(stream, row)
        try:
            self.blob(row).upload_from_file(
                stream,
                size=row["byte_size"],
                content_type="application/octet-stream",
                if_generation_match=0,
                checksum="auto",
                timeout=60,
                retry=self.retry,
            )
        except PreconditionFailed:
            # Existing objects must pass byte verification below, never overwrite.
            pass
        except Exception as exc:
            raise source_failure(exc) from None


def destination(root: Path, key: str, *, create: bool = False) -> Path:
    target = root / key
    device = root.stat().st_dev
    for directory in reversed(target.parent.relative_to(root).parents):
        # Parents returned here exclude the leaf directory itself.
        managed_directory(root / directory, create=create, device=device)
    managed_directory(target.parent, create=create, device=device)
    no_links(target)
    return target


def managed_directory(path: Path, *, create: bool, device: int) -> None:
    no_links(path)
    if not path.exists() and not create:
        return
    if create and not path.exists():
        path.mkdir(mode=0o700)
        sync_directory(path.parent)
    info = path.stat()
    if (
        not stat.S_ISDIR(info.st_mode)
        or info.st_uid != os.geteuid()
        or stat.S_IMODE(info.st_mode) != 0o700
        or info.st_dev != device
    ):
        raise Stop("Unsafe private asset directory owner/type/mode/device")
    if os.path.lexists(path / ".git"):
        raise Stop("Asset path crosses a Git checkout")


def audit(corpus: Path, root: Path) -> dict[str, Any]:
    """Inspect existing bytes without locks, writes, directories or network."""
    rows = list({r["storage_key"]: r for r in inventory(corpus)}.values())
    outside_sources(root, corpus)
    no_links(root)
    root_safe = (
        root.is_dir()
        and root.stat().st_uid == os.geteuid()
        and stat.S_IMODE(root.stat().st_mode) == 0o700
    )
    unsafe, missing = [], []
    verified = 0
    for row in rows:
        try:
            if not root_safe:
                raise Stop("Unsafe asset root")
            target = destination(root, row["storage_key"])
            with open_verified(target, row):
                verified += 1
        except FileNotFoundError:
            missing.append(row["id"])
        except (Stop, OSError):
            unsafe.append(row["id"])
    return {
        "status": "completed" if root_safe and not unsafe and not missing else "failed",
        "verified": verified,
        "unsafe_ids": unsafe,
        "missing_ids": missing,
        "unsafe_root": not root_safe,
    }


def outside_sources(path: Path, corpus: Path) -> None:
    no_links(path)
    resolved = path.resolve()
    for source in (Path(__file__).resolve().parents[1], corpus.resolve().parent):
        if resolved.is_relative_to(source):
            raise Stop("Private asset bytes and receipts must remain outside source checkouts")
    if any(os.path.lexists(parent / ".git") for parent in (resolved, *resolved.parents)):
        raise Stop("Private asset output must remain outside Git repositories")


def deliver(corpus: Path, settings: OperatorSettings, *, client: Any = None) -> dict[str, Any]:
    settings.validate()
    root = settings.asset_root
    # Duplicate references to identical storage bytes need one installation.
    rows = list({r["storage_key"]: r for r in inventory(corpus)}.values())
    outside_sources(root, corpus)
    # The database and originals can occupy separate filesystems. Never
    # provision a missing mount or its asset directory during delivery.
    mount = settings.asset_mount
    if not os.path.ismount(mount) or not root.is_dir() or root.stat().st_dev != mount.stat().st_dev:
        raise Stop("Configured asset mount or asset root is unavailable")
    managed_directory(root, create=False, device=mount.stat().st_dev)
    with locked(root / ".asset-delivery.lock"):
        missing = []
        # Refuse every known conflict before downloading anything.
        for row in rows:
            try:
                target = destination(root, row["storage_key"])
                if target.exists():
                    with open_verified(target, row):
                        pass
                else:
                    missing.append(row)
            except Stop as exc:
                raise Stop(
                    f"{exc}; asset {row['id']}. A changed file needs a new reviewed storage_key"
                ) from None
        receipts = []
        if missing:
            source = GCS(source_config(settings.asset_source), settings=settings, client=client)
        for row in missing:
            target = destination(root, row["storage_key"], create=True)
            try:
                generation = transfer(
                    target,
                    row["byte_size"],
                    row["sha256"],
                    lambda writer: source.download(row, writer),
                )
            except Stop as exc:
                raise Stop(f"{exc}; asset {row['id']}") from None
            receipts.append(
                {
                    "asset_id": row["id"],
                    "sha256": row["sha256"],
                    "byte_size": row["byte_size"],
                    "generation": generation,
                }
            )
        return {
            "status": "completed",
            "verified": len(rows),
            "installed": len(receipts),
            "objects": receipts,
        }


def intake(
    corpus: Path, asset_id: str, file: Path, config: Path, receipt: Path, *, client: Any = None
) -> dict[str, Any]:
    outside_sources(file, corpus)
    outside_sources(receipt, corpus)
    rows = [r for r in inventory(corpus) if r["id"] == asset_id]
    if len(rows) != 1:
        raise Stop("Intake requires one existing reviewed asset ID")
    row = rows[0]
    private_dir(receipt.parent)
    config_data = source_config(config)
    if "credentials_file" in config_data:
        raise Stop("Intake requires a separate source configuration without reader credentials")
    with open_verified(file, row) as original:
        # Freeze the verified bytes in a private spool before network I/O. The
        # caller's original may change, but an accepted digest must never change.
        with tempfile.TemporaryFile(dir=receipt.parent) as spool:
            writer = BoundedWriter(spool, row["byte_size"])
            while chunk := original.read(1024 * 1024):
                writer.write(chunk)
            verify(spool, row)
            source = GCS(config_data, intake=True, client=client)
            source.accept(row, spool)
        with tempfile.TemporaryFile(dir=receipt.parent) as downloaded:
            generation = source.fetch(row, downloaded)
        result = {
            "status": "completed",
            "asset_id": asset_id,
            "sha256": row["sha256"],
            "byte_size": row["byte_size"],
            "generation": generation,
        }
        issue_receipt(receipt, result)
        return result


def issue_receipt(path: Path, result: dict[str, Any]) -> None:
    """Publish a new receipt or accept an identical retry. Never clobber another file."""

    private_dir(path.parent)
    with tempfile.TemporaryDirectory(dir=path.parent) as directory:
        staged = Path(directory) / "receipt"
        write_json(staged, result)
        try:
            install_no_replace(str(staged), path)
        except FileExistsError:
            if private_read(path) != private_read(staged):
                raise Stop("Conflicting receipt; use a fresh path") from None
        sync_directory(path.parent)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    action = parser.add_subparsers(dest="action", required=True)
    audit_parser = action.add_parser("audit")
    audit_parser.add_argument("--corpus", type=Path, required=True)
    audit_parser.add_argument("--assets", type=Path, required=True)
    for name in ("deliver", "intake"):
        sub = action.add_parser(name)
        sub.add_argument("--corpus", type=Path, required=True)

        sub.add_argument("--receipt", type=Path, required=True)
        if name == "deliver":
            sub.add_argument("--settings", type=Path, required=True)
        else:
            sub.add_argument("--source-config", type=Path, required=True)
            sub.add_argument("--asset-id", required=True)
            sub.add_argument("--file", type=Path, required=True)
    args = parser.parse_args()
    os.umask(0o077)
    try:
        if args.action == "audit":
            result = audit(args.corpus, args.assets)
            print(json.dumps(result))
            if result["status"] != "completed":
                raise SystemExit(1)
            return
        outside_sources(args.receipt, args.corpus)
        if args.action == "deliver":
            settings = OperatorSettings.load(args.settings)
            if any(
                args.receipt.resolve().is_relative_to(p.resolve())
                for p in (settings.asset_root, settings.operator_dir, settings.release_root)
            ):
                raise Stop("Use a separate receipt directory")
            result = deliver(args.corpus, settings)
            issue_receipt(args.receipt, result)
        else:
            result = intake(args.corpus, args.asset_id, args.file, args.source_config, args.receipt)
        # Object identities and generations remain in the protected receipt.
        print(
            json.dumps(
                {k: v for k, v in result.items() if k in ("status", "verified", "installed")}
            )
        )
    except Exception as exc:
        message = (
            str(exc)
            if isinstance(exc, Stop)
            else "Private asset operation failed; inspect protected source configuration and retry"
        )
        print(json.dumps({"status": "failed", "message": message}))
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
