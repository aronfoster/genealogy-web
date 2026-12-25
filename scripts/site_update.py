"""Update an existing combined installation. Only software moves backwards."""

from __future__ import annotations

import argparse
import configparser
import grp
import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import tempfile
import time
import zlib
from pathlib import Path

from asset_transfer import open_verified, sync_directory
from combined_preflight import compare_backup, held_lock, legacy_state
from operation_files import (
    Stop,
    atomic,
    locked,
    no_links,
    private_dir,
    private_read,
    read_json,
    write_json,
)
from serving_statistics import STATISTICS_SQL

READY = "locally_ready_live_acceptance_pending"
WEB = Path(__file__).resolve().parents[1]
ADMIN = ["runuser", "-u", "postgres", "--"]


def say(message):
    try:
        print(message, flush=True)
    except OSError:
        # A disconnected operator must never interrupt service recovery.
        pass


def run(*args, timeout=600, output=subprocess.DEVNULL, **kwargs):
    return subprocess.run(
        args,
        stdin=subprocess.DEVNULL,
        stdout=output,
        stderr=subprocess.DEVNULL,
        timeout=timeout,
        check=True,
        **kwargs,
    ).stdout


def git(repo, *args):
    return run("git", "-C", repo, *args, output=subprocess.PIPE).decode().strip()


def release(root, commit):
    if not re.fullmatch("[0-9a-f]{40}", commit):
        raise Stop("Invalid release")
    path = root / "releases" / commit
    if path.resolve() != path or not (path / "checkout/.venv/bin/uvicorn").is_file():
        raise Stop("Missing installation")
    return path


def valid_favicon(image):
    """Check bounded, non-interlaced 32px RGB or RGBA PNGs using system Python."""
    if not image.startswith(b"\x89PNG\r\n\x1a\n"):
        return False
    offset = 8
    compressed = bytearray()
    stride = 0
    while offset + 12 <= len(image):
        length = int.from_bytes(image[offset : offset + 4], "big")
        kind = image[offset + 4 : offset + 8]
        end = offset + 8 + length
        if end + 4 > len(image) or zlib.crc32(image[offset + 4 : end]) != int.from_bytes(
            image[end : end + 4], "big"
        ):
            return False
        chunk = image[offset + 8 : end]
        if offset == 8:
            if kind != b"IHDR" or length != 13 or chunk[:8] != (32).to_bytes(4, "big") * 2:
                return False
            if chunk[8:] not in (bytes((8, 2, 0, 0, 0)), bytes((8, 6, 0, 0, 0))):
                return False
            stride = 1 + 32 * (4 if chunk[9] == 6 else 3)
        elif kind == b"IDAT":
            compressed.extend(chunk)
        elif kind == b"IEND":
            if length or end + 4 != len(image) or not compressed:
                return False
            decoder = zlib.decompressobj()
            try:
                rows = decoder.decompress(compressed, stride * 32 + 1)
            except zlib.error:
                return False
            return (
                decoder.eof
                and not decoder.unused_data
                and len(rows) == stride * 32
                and all(value <= 4 for value in rows[::stride])
            )
        elif kind[:1].isupper() and kind != b"PLTE":
            return False
        offset = end + 4
    return False


def install_favicon(data, env):
    """Keep optional site artwork outside the software distribution."""
    source = data.resolve()
    for part in Path("src/genealogy/web/static/favicon-32.png").parts:
        source = source / part
        if source.is_symlink():
            raise Stop("Invalid favicon path")
    if not source.exists():
        return
    if not source.is_file() or source.stat().st_size > 65536:
        raise Stop("Invalid favicon file")
    image = source.read_bytes()
    if not valid_favicon(image):
        raise Stop("Expected a 32 by 32 PNG favicon")
    icons = env / "site-icons"
    icons.mkdir()
    (icons / source.name).write_bytes(image)


class Site:
    def __init__(self, settings=WEB.parent / "genealogy-site.json"):
        layout = read_json(settings)

        def directory(name):
            path = Path(layout[name])
            if not path.is_absolute() or path == Path("/") or path.resolve() != path:
                raise Stop("Expected an absolute installation path")
            return path

        self.root = directory("release_root")
        self.operator = directory("operator_dir")
        self.assets = directory("asset_root")
        self.data = directory("private_clone")
        self.owner_unit = directory("owner_unit")
        self.owner_socket = directory("owner_socket")
        self.pg_host = str(directory("pg_host"))
        self.db_args = ["-h", self.pg_host, "-p", "5432", "-d", "genealogy"]
        self.delivery = {
            key: layout[key]
            for key in ("reader_account", "reader_role", "asset_mount", "data_mount")
        }

    web = WEB
    interpreter = "/usr/bin/python3"
    group = "genealogy"
    address = "http://127.0.0.1:8000"
    service = "service=genealogy_import"
    profile = "private-bytes"

    def install(self, target, data):
        path = self.root / "releases" / target
        if path.exists():
            if path.is_symlink() or not path.is_dir():
                raise Stop("Unsafe release directory")
            if (path / "installed").is_file():
                release(self.root, target)
                return
            current = read_json(self.journal)
            if (
                target in (current["runtime_commit"], current.get("previous_commit"))
                or (self.root / "current").resolve() == path
            ):
                raise Stop("Cannot replace a protected release")
            # Preserve interrupted builds for inspection. A venv cannot be relocated.
            path.rename(path.with_name(f".incomplete-{target}-{time.time_ns()}"))
        path.mkdir(mode=0o700)
        repo = path / "checkout"
        try:
            run("git", "clone", "--no-local", "--depth=1", "--branch=main", self.web, repo)
            if git(repo, "rev-parse", "HEAD") != target:
                raise Stop("Software changed during preparation")
            run(
                "uv",
                "sync",
                "--locked",
                "--no-dev",
                "--no-editable",
                "--python",
                self.interpreter,
                "--no-managed-python",
                "--link-mode",
                "copy",
                cwd=repo,
            )
            group = grp.getgrnam(self.group).gr_gid
            env = repo / ".venv"
            install_favicon(data, env)
            # Software rollback keeps the active database and its current images.
            (env / "site-portraits").symlink_to(self.root / "reader-portraits")
            for item in (repo, env, *env.rglob("*")):
                if not item.is_symlink():
                    os.chown(item, -1, group)
                    item.chmod(0o750 if item.is_dir() or item.stat().st_mode & 0o111 else 0o640)
            os.chown(path, -1, group)
            path.chmod(0o750)
            (path / "installed").touch()
        except BaseException:
            shutil.rmtree(path)
            raise

    def database(self):
        service = self.operator / "pg_service.conf"
        cfg = configparser.ConfigParser(interpolation=None)
        cfg.read_string(private_read(service).decode())
        db = cfg["genealogy_import"]
        if (
            (str(Path(db["host"]).resolve()), db.get("port", "5432"), db.get("dbname"))
            != (self.pg_host, "5432", "genealogy")
            or db.get("hostaddr")
            or db.get("service")
        ):
            raise Stop("Backup and import must use the same local database")
        os.environ["PGSERVICEFILE"] = str(service)
        if (
            run(
                "psql",
                "-XwAt",
                "-d",
                self.service,
                "-c",
                "SELECT current_user, current_database()",
                output=subprocess.PIPE,
                timeout=15,
            ).strip()
            != b"genealogy_deploy|genealogy"
        ):
            raise Stop("Unexpected importer role or database")

    def dump(self, stream):
        run(*ADMIN, "pg_dump", "-w", "-Fc", *self.db_args, output=stream)

    def backup(self):
        directory = self.root / "backups"
        private_dir(directory)
        path = directory / f"{time.time_ns()}.partial"
        with path.open("xb") as stream:
            self.dump(stream)
            stream.flush()
            os.fsync(stream.fileno())
        run("pg_restore", "--list", path)
        path.rename(path.with_suffix(".dump"))
        for partial in directory.glob("*.partial"):
            if (
                re.fullmatch(r"[0-9]+[.]partial", partial.name)
                and partial.is_file()
                and not partial.is_symlink()
            ):
                partial.unlink()
        sync_directory(directory)

    def statistics(self):
        run(
            *ADMIN,
            "psql",
            "-Xw",
            "-v",
            "ON_ERROR_STOP=1",
            *self.db_args,
            "-c",
            STATISTICS_SQL,
            timeout=120,
        )

    def prepare(self, work, target):
        self.database()
        say("Fetching private inputs")
        data = work / "inputs"
        run(
            "git",
            "clone",
            "--depth=1",
            "--branch=main",
            "--single-branch",
            "--",
            git(self.data, "remote", "get-url", "origin"),
            data,
        )
        say("Installing reader")
        self.install(target, data)
        repo = release(self.root, target) / "checkout"
        corpus = data / "corpus"
        inputs = data / "private_inputs"
        config = self.config
        op = self.operator
        settings = work / "settings.json"
        write_json(
            settings,
            dict(
                version=1,
                **{
                    k: config[k]
                    for k in ("domain", "project", "region", "zone", "instance", "runtime_sa")
                },
                **self.delivery,
                asset_root=str(self.assets),
                operator_dir=str(op),
                release_root=str(self.root),
                asset_source=str(op / "asset-source.json"),
                reader_key=str(op / "asset-reader-key.json"),
                reader_pin=str(op / "pin.json"),
                web_environment=str(op / "web.env"),
                database_service=str(op / "pg_service.conf"),
            ),
        )
        say("Checking private assets")
        bin_dir = repo / ".venv/bin"
        run(
            bin_dir / "python",
            "-B",
            repo / "scripts/private_assets.py",
            "deliver",
            "--settings",
            settings,
            "--corpus",
            corpus,
            "--receipt",
            work / "delivery.json",
            timeout=1800,
        )
        common = [
            "--build-year",
            str(config["build_year"]),
            "--asset-root",
            self.assets,
            "--name-policy",
            data / "scripts/canonical-shared-names.json",
            "--family-roots",
            inputs / "family-roots.json",
            "--historical-name-rules",
            inputs / "historical-names.json",
            "--reviewed-name-contexts",
            inputs / "reviewed-name-contexts.json",
            "--validation-profile",
            self.profile,
            "--projection-profile",
            "stories-v1",
            "--target-runtime",
            target,
        ]
        descriptor = work / "descriptor.json"
        cli = bin_dir / "genealogy"
        say("Validating both audiences")
        run(
            cli,
            "projection-descriptor",
            corpus,
            descriptor,
            "--portrait-output",
            work / "portraits",
            *common,
        )
        return [
            cli,
            "import",
            corpus,
            self.service,
            "--commit",
            git(data, "rev-parse", "HEAD"),
            "--descriptor",
            descriptor,
            "--descriptor-sha256",
            hashlib.sha256(descriptor.read_bytes()).hexdigest(),
            *common,
        ]

    def install_portraits(self, staged: Path) -> list[Path]:
        """Install verified additions without touching the active image set."""
        directory = self.root / "reader-portraits"
        no_links(directory)
        group = grp.getgrnam(self.group).gr_gid
        if not directory.exists():
            directory.mkdir(mode=0o700)
            os.chown(directory, -1, group)
            directory.chmod(0o750)
        st = directory.stat()
        if (st.st_uid, st.st_gid, st.st_mode & 0o7777) != (os.geteuid(), group, 0o750):
            raise Stop("Unsafe reader portrait directory")
        wanted = {item.name for item in staged.iterdir()}
        obsolete = []
        for item in directory.iterdir():
            if (
                not re.fullmatch("[0-9a-f]{64}", item.name)
                or item.is_symlink()
                or not item.is_file()
            ):
                raise Stop("Unexpected reader portrait entry")
            if item.name not in wanted:
                obsolete.append(item)
        for checksum in sorted(wanted):
            path = staged / checksum
            no_links(path)
            if not path.is_file() or path.stat().st_size > 8 * 1024 * 1024:
                raise Stop("Unsafe staged portrait")
            data = path.read_bytes()
            if hashlib.sha256(data).hexdigest() != checksum:
                raise Stop("Staged portrait changed")
            target = directory / checksum
            if target.exists():
                current = target.stat()
                if (
                    (current.st_uid, current.st_gid, current.st_mode & 0o7777)
                    == (os.geteuid(), group, 0o640)
                    and current.st_size == len(data)
                    and current.st_nlink == 1
                    and target.read_bytes() == data
                ):
                    continue
            # A hard stop can strand temporary files. Keep them out of the
            # serving inventory and on the same filesystem as the final file.
            with tempfile.TemporaryDirectory(dir=self.root) as scratch:
                ready = Path(scratch) / checksum
                atomic(ready, data, 0o640, group=group)
                ready.replace(target)
        sync_directory(directory)
        return obsolete

    def prune_portraits(self, obsolete: list[Path]) -> None:
        # SQL authorization already denies these after import. A restart or
        # interrupted cleanup cannot restore access to a withdrawn portrait.
        for path in obsolete:
            path.unlink()
        sync_directory(self.root / "reader-portraits")

    def control(self, action):
        if action == "is-active":
            for unit in self.units:
                run("systemctl", action, unit, timeout=15)
            return
        if action == "start":
            # Clear start limits after a crash loop. A stopped unit can already
            # be unloaded, in which case systemd has no failure state to reset.
            try:
                run("systemctl", "reset-failed", *self.units, timeout=15)
            except subprocess.CalledProcessError:
                pass
        run("systemctl", action, *self.units, timeout=180)

    def probe(self):
        args = [
            "curl",
            "-q",
            "--noproxy",
            "*",
            "--silent",
            "--max-time",
            "20",
            "--output",
            "/dev/null",
            "--write-out",
            "%{http_code}",
        ]
        domain = self.config["domain"]
        probes = [
            ["-H", "Host: " + domain, self.address + path]
            for path in ("/", "/api/people", "/robots.txt")
        ]
        if len(self.units) > 1:
            probes.append(
                [
                    "--unix-socket",
                    self.owner_socket,
                    "-H",
                    "Host: owner." + domain,
                    "http://localhost/internal/ready",
                ]
            )
        deadline = time.monotonic() + 90
        while True:
            try:
                if all(run(*args, *p, output=subprocess.PIPE) == b"200" for p in probes):
                    self.control("is-active")
                    return
            except subprocess.CalledProcessError:
                pass
            if time.monotonic() >= deadline:
                raise Stop("Readiness failed")
            time.sleep(1)

    def switch_link(self, name, target_path):
        link = self.root / f"{name}.next"
        if link.is_symlink():
            link.unlink()
        link.symlink_to(target_path)
        link.replace(self.root / name)
        sync_directory(self.root)

    def measure_predecessor(self, active_commit):
        import backup_archive

        row = (
            run(
                "psql",
                "-XwAt",
                "-d",
                self.service,
                "-c",
                "SELECT generation, corpus_commit, row_count "
                "FROM genealogy.active_generation JOIN operations.import_run USING(generation)",
                output=subprocess.PIPE,
                timeout=15,
            )
            .decode()
            .strip()
        )
        parts = row.split("|")
        if len(parts) != 3:
            raise Stop("Cannot measure active combined generation")
        generation, corpus_commit, row_count = parts[0], parts[1], int(parts[2])
        if corpus_commit != active_commit:
            raise Stop("Active database commit differs from combined release")
        assets = {}
        for path in sorted(self.assets.rglob("*")):
            if path.is_file() and not path.is_symlink():
                entry = dict(byte_size=path.stat().st_size, sha256=backup_archive.digest(path))
                with open_verified(path, entry):
                    assets[str(Path("assets") / path.relative_to(self.assets))] = entry
        if not assets:
            raise Stop("Combined predecessor asset inventory is empty")
        return dict(
            previous=dict(commit=active_commit, generation=generation, rows=row_count),
            previous_assets=assets,
        )

    def export_live_authz(self, work):
        import psycopg
        from psycopg.rows import dict_row

        from genealogy.auth import operator as authz_operator

        out = work / "live-authz.json"
        with psycopg.connect(self.service, row_factory=dict_row) as db:
            db.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            db.execute("SET LOCAL ROLE genealogy_authz_operator")
            db.execute("SET LOCAL timezone='UTC'")
            authz_operator.run(db, argparse.Namespace(command="export", output=out))
        return json.loads(out.read_bytes())

    def start(self, target, previous, recovery):
        self.switch_link("current", release(self.root, target))
        state = dict(runtime_commit=target, previous_commit=previous, phase="starting")
        write_json(self.journal, dict(state, recovery=recovery))
        self.control("start")
        self.probe()
        write_json(self.journal, dict(state, phase=READY))

    def _split_rollback(self, updates):
        from combined_adoption import (
            SPLIT_INSTALLATION,
            SPLIT_PENDING,
            SPLIT_RECEIPT,
            read_private_json,
        )

        pending_path = updates / SPLIT_PENDING
        install_path = updates / SPLIT_INSTALLATION
        receipt_path = updates / SPLIT_RECEIPT

        # Interrupted adoption before split-installation.json was finalized:
        # recover the combined predecessor while preserving split-authority and legacy journals.
        if os.path.lexists(pending_path) and not os.path.lexists(install_path):
            pending = read_private_json(pending_path)
            old = read_json(self.journal)
            predecessor = pending.get("predecessor_commit")
            if (
                pending.get("operation") != "adopt"
                or not isinstance(predecessor, str)
                or predecessor != old["runtime_commit"]
            ):
                raise Stop("Check previous adoption operation")
            predecessor_path = release(self.root, predecessor)
            self.control("stop")
            split_link = self.root / "split-current"
            if split_link.is_symlink():
                split_link.unlink()
            self.switch_link("current", predecessor_path)
            self.control("start")
            self.probe()
            pending_path.unlink()
            sync_directory(updates)
            say(f"Recovered combined predecessor. {predecessor[:12]} is serving.")
            return

        if not os.path.lexists(install_path) or not os.path.lexists(receipt_path):
            raise Stop("Inconsistent split installation state")

        receipt = read_private_json(receipt_path)

        # Interrupted split rollback: recover last working split reader first.
        if os.path.lexists(pending_path):
            pending = read_private_json(pending_path)
            if (
                pending.get("operation") != "rollback"
                or pending.get("phase") not in ("stopping", "starting")
                or not isinstance(pending.get("recovery"), dict)
            ):
                raise Stop("Check previous split operation")
            recovery = pending["recovery"]
            target_commit = recovery["active_commit"]
            target_path = release(self.root, target_commit)
            self.control("stop")
            self.switch_link("split-current", target_path)
            self.switch_link("current", target_path)
            self.control("start")
            self.probe()
            write_json(
                receipt_path,
                dict(
                    receipt,
                    active_role=recovery["active_role"],
                    active_commit=target_commit,
                    active_generation=recovery["active_generation"],
                    phase=READY,
                ),
            )
            pending_path.unlink()
            sync_directory(updates)
            say(f"Recovered the last working split reader. {target_commit[:12]} is serving.")
            return

        if receipt.get("phase") != READY:
            raise Stop("Check previous split operation")
        if receipt.get("active_role") != "primary":
            raise Stop("No previous release")
        recovery_slot = receipt["recovery"]
        target_commit = recovery_slot["commit"]
        target_path = release(self.root, target_commit)
        active_commit = receipt["active_commit"]
        active_path = release(self.root, active_commit)
        recovery_state = dict(
            active_role=receipt["active_role"],
            active_commit=active_commit,
            active_generation=receipt["active_generation"],
        )
        write_json(
            pending_path,
            dict(operation="rollback", phase="stopping", recovery=recovery_state),
        )
        try:
            self.control("stop")
            self.switch_link("split-current", target_path)
            self.switch_link("current", target_path)
            write_json(
                pending_path,
                dict(operation="rollback", phase="starting", recovery=recovery_state),
            )
            self.control("start")
            self.probe()
        except BaseException:
            say("Split rollback failed. Restarting active split reader on current database.")
            self.control("stop")
            self.switch_link("split-current", active_path)
            self.switch_link("current", active_path)
            self.control("start")
            self.probe()
            pending_path.unlink(missing_ok=True)
            sync_directory(updates)
            say("Original split reader ready.")
            raise
        write_json(
            receipt_path,
            dict(
                receipt,
                active_role="recovery",
                active_commit=target_commit,
                active_generation=recovery_slot["generation"],
                phase=READY,
            ),
        )
        pending_path.unlink()
        sync_directory(updates)
        say("Split recovery baseline ready.")

    def adopt(self, plan_path, trust_path, backup_path):
        import backup_archive
        from combined_adoption import (
            SPLIT_AUTHORITY,
            SPLIT_DELIVERIES,
            SPLIT_INSTALLATION,
            SPLIT_PENDING,
            SPLIT_RECEIPT,
            bootstrap_authority,
            check_current_policy,
            load_trust,
            read_private_json,
            validate_legacy_journals,
            verify_adoption_plan,
        )

        state = self.operator / "provision"
        updates = state / "updates"
        self.journal = self.root / "operation.json"
        self.units = ["genealogy.service"]
        if self.owner_unit.exists():
            self.units.append("genealogy-owner.service")
        lock = self.root / "deploy.lock"
        with locked(state / "operation.lock"), locked(lock) as fd:
            held_lock(lock, fd)
            validate_legacy_journals(updates)
            if os.path.lexists(updates / SPLIT_INSTALLATION) or os.path.lexists(
                updates / SPLIT_RECEIPT
            ):
                raise Stop("Split installation already adopted")
            if os.path.lexists(updates / SPLIT_DELIVERIES):
                raise Stop("Existing split state requires reconciliation")

            self.config = read_json(self.operator / "config.json")
            old = read_json(self.journal)
            active = old["runtime_commit"]
            if old.get("phase") != READY:
                raise Stop("Check previous operation")
            old_path = release(self.root, active)

            trust = load_trust(trust_path)
            plan = verify_adoption_plan(plan_path, trust)
            if plan.predecessor_commit != active:
                raise Stop("Adoption predecessor does not match active combined release")

            primary_path = release(self.root, plan.primary.commit)
            release(self.root, plan.recovery.commit)

            pending_path = updates / SPLIT_PENDING
            pending = None
            if os.path.lexists(pending_path):
                pending = read_private_json(pending_path)
                if (
                    pending.get("operation") != "adopt"
                    or pending.get("phase") not in ("staged", "switching", "starting")
                    or pending.get("adoption_sha256") != plan.adoption_sha256
                    or pending.get("predecessor_commit") != active
                    or pending.get("backup_sha256") != plan.backup_sha256
                    or pending.get("primary")
                    != dict(commit=plan.primary.commit, generation=plan.primary.generation)
                    or pending.get("recovery")
                    != dict(commit=plan.recovery.commit, generation=plan.recovery.generation)
                    or pending.get("policy_epoch") != plan.policy_epoch
                ):
                    raise Stop("Conflicting unfinished split adoption")
            else:
                if (self.root / "current").resolve() != old_path or os.path.lexists(
                    self.root / "split-current"
                ):
                    raise Stop("Unexpected combined release pointer")

            # Verify backup archive and live combined predecessor before cutover.
            with tempfile.TemporaryDirectory() as directory:
                if pending is None or pending["phase"] == "staged":
                    if (self.root / "current").resolve() != old_path:
                        raise Stop("Combined release pointer changed before switch")
                    self.database()
                    measured = self.measure_predecessor(active)
                    if measured != plan.predecessor:
                        raise Stop("Inconsistent combined predecessor")
                    live = self.export_live_authz(Path(directory))
                    compare_backup(backup_path, plan.backup_sha256, measured, live)
                else:
                    if (self.root / "current").resolve() not in (old_path, primary_path):
                        raise Stop("Unexpected release pointer during adoption recovery")
                    backup_archive.verify_copy(backup_path, plan.backup_sha256)

            authority = updates / SPLIT_AUTHORITY
            bootstrap_authority(self.root, authority, trust, plan.policy_envelope)
            check_current_policy(self.root, authority, plan)

            pending_record = dict(
                operation="adopt",
                phase="staged",
                adoption_sha256=plan.adoption_sha256,
                predecessor_commit=active,
                backup_sha256=plan.backup_sha256,
                primary=dict(commit=plan.primary.commit, generation=plan.primary.generation),
                recovery=dict(commit=plan.recovery.commit, generation=plan.recovery.generation),
                policy_epoch=plan.policy_epoch,
            )
            if pending is None:
                write_json(
                    self.root / "stage-inventory.json",
                    dict(
                        version=1,
                        installation=plan.installation,
                        adopted_from=plan.predecessor,
                        backup_sha256=plan.backup_sha256,
                        primary=pending_record["primary"],
                        recovery=pending_record["recovery"],
                    ),
                )
                write_json(pending_path, pending_record)

            # Final pre-switch guard under deploy.lock and policy.lock.
            held_lock(lock, fd)
            check_current_policy(self.root, authority, plan)
            write_json(pending_path, dict(pending_record, phase="switching"))

            say("Switching combined host to split primary reader")
            try:
                self.control("stop")
                # Recheck policy authority before pointing traffic to primary.
                check_current_policy(self.root, authority, plan)
                self.switch_link("split-current", primary_path)
                self.switch_link("current", primary_path)
                write_json(pending_path, dict(pending_record, phase="starting"))
                self.control("start")
                self.probe()
            except BaseException:
                say("Adoption failed. Restarting combined predecessor on current database.")
                self.control("stop")
                split_link = self.root / "split-current"
                if split_link.is_symlink():
                    split_link.unlink()
                self.switch_link("current", old_path)
                self.control("start")
                self.probe()
                pending_path.unlink(missing_ok=True)
                sync_directory(updates)
                say("Combined predecessor ready.")
                raise

            write_json(
                updates / SPLIT_INSTALLATION,
                dict(
                    version=1,
                    installation=plan.installation,
                    adoption_key=trust.adoption_key,
                    policy_key=trust.policy_key,
                    adopted_from=plan.predecessor,
                    backup_sha256=plan.backup_sha256,
                    primary=pending_record["primary"],
                    recovery=pending_record["recovery"],
                ),
            )
            write_json(
                updates / SPLIT_RECEIPT,
                dict(
                    version=1,
                    installation=plan.installation,
                    phase=READY,
                    active_role="primary",
                    active_commit=plan.primary.commit,
                    active_generation=plan.primary.generation,
                    primary=pending_record["primary"],
                    recovery=pending_record["recovery"],
                    predecessor_commit=active,
                    adoption_sha256=plan.adoption_sha256,
                    backup_sha256=plan.backup_sha256,
                    policy_epoch=plan.policy_epoch,
                ),
            )
            pending_path.unlink()
            sync_directory(updates)
            say("Split adoption ready.")

    def update(self, action):
        state = self.operator / "provision"
        updates = state / "updates"
        self.journal = self.root / "operation.json"
        self.units = ["genealogy.service"]
        if self.owner_unit.exists():
            self.units.append("genealogy-owner.service")
        lock = self.root / "deploy.lock"
        with locked(state / "operation.lock"), locked(lock) as fd:
            held_lock(lock, fd)
            if action == "rollback" and any(
                os.path.lexists(updates / name)
                for name in ("split-pending.json", "split-installation.json", "split-receipt.json")
            ):
                from combined_adoption import validate_legacy_journals

                validate_legacy_journals(updates)
                self.config = read_json(self.operator / "config.json")
                self._split_rollback(updates)
                return
            legacy_state(updates, host=True)
            self.config = read_json(self.operator / "config.json")
            old = read_json(self.journal)
            if (
                old["phase"] in ("stopping", "starting")
                and action == "rollback"
                and "recovery" in old
            ):
                recovery = old["recovery"]
                release(self.root, recovery["runtime_commit"])
                self.control("stop")
                self.start(recovery["runtime_commit"], recovery["previous_commit"], recovery)
                say(
                    f"Recovered the last working reader. {recovery['runtime_commit'][:12]} is serving."
                )
                if recovery["previous_commit"]:
                    say("To switch to the previous reader, run rollback again.")
                return
            active = old["runtime_commit"]
            previous = old.get("previous_commit")
            if old["phase"] != READY or (self.root / "current").resolve() != release(
                self.root, active
            ):
                raise Stop("Check previous operation")
            with tempfile.TemporaryDirectory() as directory:
                command = None
                if action == "deploy":
                    say("Preparing software and private inputs")
                    target = git(self.web, "rev-parse", "HEAD")
                    command = self.prepare(Path(directory), target)
                    say("Saving database")
                    self.backup()
                else:
                    if not previous or previous == active:
                        raise Stop("No previous release")
                    target = previous
                    release(self.root, target)
                say("Switching service")
                recovery = dict(runtime_commit=active, previous_commit=previous)
                write_json(self.journal, dict(old, phase="stopping", recovery=recovery))
                try:
                    self.control("stop")
                    if command:
                        obsolete = self.install_portraits(Path(directory) / "portraits")
                        run(*command, pass_fds=(fd,))
                        self.prune_portraits(obsolete)
                        self.statistics()
                    # Consume the rollback target. A retry must never roll forward.
                    next_previous = (
                        None if action == "rollback" else (active if active != target else previous)
                    )
                    self.start(target, next_previous, recovery)
                except BaseException:
                    say(
                        "Switch failed. Restarting original software on current database.",
                    )
                    self.control("stop")
                    self.start(active, previous, recovery)
                    say("Original software ready.")
                    raise
                say("Service ready.")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=("deploy", "adopt", "rollback"))
    parser.add_argument("--plan", type=Path)
    parser.add_argument("--trust", type=Path)
    parser.add_argument("--backup", type=Path)
    args = parser.parse_args()
    if args.action == "adopt":
        if not (args.plan and args.trust and args.backup):
            raise SystemExit("Adoption requires --plan, --trust and --backup")
    elif args.plan or args.trust or args.backup:
        raise SystemExit("Adoption options are only valid with adopt")
    signal.signal(signal.SIGHUP, signal.SIG_IGN)
    os.umask(0o077)
    for key in list(os.environ):
        if key.startswith(("PG", "PYTHON", "UV_")):
            del os.environ[key]
    try:
        site = Site()
        if args.action == "adopt":
            site.adopt(args.plan, args.trust, args.backup)
        else:
            site.update(args.action)
    except Stop as error:
        raise SystemExit(str(error)) from None
    except Exception:
        raise SystemExit(
            "Update failed. Check service readiness and the last reported phase."
        ) from None


if __name__ == "__main__":
    main()
