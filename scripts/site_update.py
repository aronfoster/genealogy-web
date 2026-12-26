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
import stat
import subprocess
import sys
import tempfile
import time
import zlib
from contextlib import nullcontext
from pathlib import Path

from asset_transfer import open_verified, sync_directory
from combined_preflight import (
    COMBINED_STOPPED,
    MAX_INPUT_BYTES,
    PUBLICATION_PENDING,
    SPLIT_ABORTED,
    SPLIT_AUTHORITY,
    SPLIT_DELIVERIES,
    SPLIT_INSTALLATION,
    SPLIT_ONLY,
    SPLIT_PENDING,
    SPLIT_RECEIPT,
    PolicyPending,
    authority_identity,
    check_grants,
    combined_identity,
    compare_backup,
    held_lock,
    legacy_state,
    read_private_json,
    validate_legacy_journals,
)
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


def protected(path, *, directory=False):
    info = path.lstat()
    if (
        info.st_uid != os.geteuid()
        or info.st_mode & 0o022
        or not (stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode))
        or (not directory and info.st_nlink != 1)
    ):
        raise Stop("Unsafe installed release")


def installed_release(root, commit):
    path = release(root, commit)
    env = path / "checkout/.venv"
    for directory in (root, root / "releases", path, path / "checkout", env, env / "bin"):
        protected(directory, directory=True)
    protected(path / "installed")
    protected(env / "bin/uvicorn")
    return path


def split_release(root: Path, slot: dict[str, str]) -> Path:
    path = installed_release(root, slot["commit"])
    if (
        set(slot) != {"commit", "generation"}
        or not re.fullmatch("[0-9a-f]{64}", slot["generation"])
        or read_private_json(path / "installed") != slot
    ):
        raise Stop("Installed split release does not match expected commit and generation")
    return path


def adoption_runtime(root, active):
    """Use only the journaled predecessor, never current or a plan-selected interpreter."""
    path = installed_release(root, active)
    repo = path / "checkout"
    env = repo / ".venv"
    python = env / "bin/python"
    system = Path("/usr/bin/python3")
    protected(env / "pyvenv.cfg")
    if (
        not python.is_symlink()
        or python.readlink() not in (system, system.resolve(strict=True))
        or git(repo, "rev-parse", "--verify", "HEAD^{commit}") != active
    ):
        raise Stop("Unverified combined release interpreter")
    # Site.install uses a non-editable, copy-mode venv. Do not execute .pth
    # files, user site hooks, checkout code, or symlinks into other trees.
    lib = env / "lib" / f"python{sys.version_info.major}.{sys.version_info.minor}"
    packages = lib / "site-packages"
    for directory in (lib.parent, lib, packages):
        protected(directory, directory=True)
    for item in packages.rglob("*"):
        protected(item, directory=item.is_dir())
    return python, packages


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
        self.journal = self.root / "operation.json"
        self.units = ["genealogy.service"]
        if self.owner_unit.exists():
            self.units.append("genealogy-owner.service")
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
    database_wait = 60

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

    def check_visibility(self, corpus, repo):
        # Only the scalar visibility staged by importer.deterministic_rows is
        # constrained. Nested labels and governance records work on 009.
        for path in corpus.rglob("*.json"):
            row = json.loads(path.read_bytes())
            if (
                row["type"] not in {"consent", "research_question"}
                and row["visibility"] == "unpublished"
            ):
                break
        else:
            return

        # The importer cannot read the migration ledger. Use the same local
        # endpoint as the backup, without granting it any additional privileges.
        migration = repo / "src/genealogy/sql/010_unpublished_visibility.sql"
        try:
            applied = run(
                *ADMIN,
                "psql",
                "-XwAt",
                *self.db_args,
                "-c",
                "SELECT sha256 FROM operations.schema_migration "
                "WHERE version = '010_unpublished_visibility.sql'",
                output=subprocess.PIPE,
                timeout=15,
            )
            if applied.strip() == hashlib.sha256(migration.read_bytes()).hexdigest().encode():
                return
        except (OSError, subprocess.SubprocessError):
            pass
        raise Stop(
            "Cannot verify migration 010 for unpublished records. No changes imported; "
            "pending withdrawals have not taken effect. Have the operator verify or apply "
            "010_unpublished_visibility.sql before retrying."
        )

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
        self.check_visibility(corpus, repo)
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

    def probe(self, *, split=False):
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
        paths = ("/static/site.css",) if split else ("/", "/api/people", "/robots.txt")
        probes = [["-H", "Host: " + domain, self.address + path] for path in paths]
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

    def measure_serving(self, role, slot):
        self.measure_slot(self.address, self.config["domain"], self.root, role, slot)

    def confirm_split(self, role, slot):
        if not self._selected(slot):
            raise Stop("Unexpected split release pointer")
        self._check_grants(slot)
        self.probe(split=True)
        self.measure_serving(role, slot)
        self.await_database(role, slot)

    def _check_grants(self, slot):
        check_grants(self.operator / "provision/updates" / SPLIT_AUTHORITY, slot["generation"])

    def _selected(self, slot):
        target = split_release(self.root, slot)
        return all((self.root / n).resolve() == target for n in ("current", "split-current"))

    def _proven(self, role, slot):
        """Whether the selected slot already serves correctly, without touching it."""
        try:
            if not self._selected(slot):
                return False
            self.control("is-active")
            self.confirm_split(role, slot)
        except (Stop, OSError, subprocess.SubprocessError):
            return False
        return True

    def _start_split(self, role, slot):
        target = split_release(self.root, slot)
        self._check_grants(slot)  # Never start a reader that forgot a restriction.
        self.control("stop")
        self.switch_link("split-current", target)
        self.switch_link("current", target)
        self.control("start")
        self.confirm_split(role, slot)

    def await_database(self, role, slot):
        """The stylesheet proves identity; this proves the slot can read its records."""
        deadline = time.monotonic() + self.database_wait
        while True:
            try:
                self.measure_slot(
                    self.address, self.config["domain"], self.root, role, slot, database=True
                )
                return
            except (Stop, subprocess.SubprocessError):
                if time.monotonic() >= deadline:
                    raise Stop("Split reader cannot read its database") from None
            time.sleep(1)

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
        if not re.fullmatch("[0-9a-f]{40}", corpus_commit):
            raise Stop("Invalid active corpus commit")
        assets = {}
        for path in sorted(self.assets.rglob("*")):
            if path.is_file() and not path.is_symlink():
                entry = dict(byte_size=path.stat().st_size, sha256=backup_archive.digest(path))
                with open_verified(path, entry):
                    assets[str(Path("assets") / path.relative_to(self.assets))] = entry
        if not assets:
            raise Stop("Combined predecessor asset inventory is empty")
        return dict(
            previous=dict(
                commit=active_commit,
                corpus_commit=corpus_commit,
                generation=generation,
                rows=row_count,
            ),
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
        updates = self.operator / "provision/updates"
        authority = updates / SPLIT_AUTHORITY
        with locked(authority / "policy.lock") if os.path.lexists(authority) else nullcontext():
            self._check_combined(updates)
            self.switch_link("current", release(self.root, target))
            state = dict(runtime_commit=target, previous_commit=previous, phase="starting")
            write_json(self.journal, dict(state, recovery=recovery))
            self.control("start")
        self.probe()
        self._check_combined(updates)
        write_json(self.journal, dict(state, phase=READY))

    def _check_combined(self, updates):
        try:
            legacy_state(updates, host=True)
        except PolicyPending:
            # The policy receiver has no service-management authority. Only
            # an authorized updater operation can stop an already running
            # legacy reader after a withdrawal arrives following an abort.
            self._block_combined()
            # An interrupted software change cannot resume. Its last working
            # release is the predecessor that a later signed plan must match.
            journal = read_private_json(self.journal)
            if "recovery" in journal:
                write_json(self.journal, dict(journal["recovery"], phase=READY))
            raise

    def _block_combined(self):
        """Stop serving and leave no boot target. Only adoption can continue."""
        say("Active restrictions: keeping the combined reader off. Adopt with a current plan.")
        authority = self.operator / "provision/updates" / SPLIT_AUTHORITY
        atomic(authority / SPLIT_ONLY, b"restricted adoption\n")
        self._remove_boot_links()
        self.control("stop")
        atomic(authority / COMBINED_STOPPED, b"stopped\n")

    def _stop_legacy(self, updates):
        """A withdrawal may arrive during a long combined deploy or rollback."""
        authority = updates / SPLIT_AUTHORITY
        if os.path.lexists(authority):
            with locked(authority / "policy.lock"):
                self._check_combined(updates)
                self._remove_boot_links()
        self.control("stop")

    def _remove_boot_links(self):
        for name in ("current", "split-current"):
            link = self.root / name
            if link.is_symlink():
                link.unlink()
        sync_directory(self.root)

    @staticmethod
    def measure_slot(
        address: str,
        domain: str,
        root: Path,
        role: str,
        slot: dict[str, str],
        *,
        database: bool = False,
    ) -> None:
        """Check slot identity, and on request a read of that slot's own database.

        Withdrawal acknowledgement uses identity alone: a database outage must
        not stop the host from confirming a restriction it already enforces.
        """
        nonce = os.urandom(32).hex()
        no_links(root / "policy.lock")
        pin = (root / "policy.lock").read_bytes()
        if not re.fullmatch(b"[0-9a-f]{64}", pin):
            raise Stop("Serving policy is fenced")
        result = run(
            "curl",
            "-q",
            "--noproxy",
            "*",
            "--silent",
            "--max-time",
            "20" if database else "5",
            "--output",
            "/dev/null",
            "--write-out",
            "%{http_code}:%header{x-genealogy-" + ("database}" if database else "slot}"),
            "-H",
            "Host: " + domain,
            "-H",
            "X-Genealogy-Probe: " + nonce,
            *(["-H", "X-Genealogy-Check: database"] if database else []),
            address + "/static/site.css",
            output=subprocess.PIPE,
            timeout=25 if database else 10,
        )
        claim = f"{nonce}:{role}:{slot['generation']}:".encode() + pin
        proof = hashlib.sha256(claim + (b":database" if database else b"")).hexdigest()
        if result != f"200:{proof}".encode() or (root / "policy.lock").read_bytes() != pin:
            raise Stop("Unexpected serving generation or role")

    def _finish_adoption(self, updates, pending):
        # The decision was committed under policy.lock. Replay metadata only;
        # a later withdrawal belongs to the live authority, never this journal.
        installation = pending["installation"]
        receipt = pending["receipt"]
        if (
            pending["operation"] != "adopt"
            or receipt["phase"] != READY
            or receipt["active_role"] != "primary"
            or receipt["active_commit"] != installation["primary"]["commit"]
            or receipt["active_generation"] != installation["primary"]["generation"]
            or any(
                receipt[k] != installation[k]
                for k in ("installation", "primary", "recovery", "backup_sha256")
            )
        ):
            raise Stop("Inconsistent final adoption journal")
        for name, document in ((SPLIT_INSTALLATION, installation), (SPLIT_RECEIPT, receipt)):
            path = updates / name
            if os.path.lexists(path) and read_private_json(path) != document:
                raise Stop("Conflicting split adoption records")
        write_json(updates / SPLIT_INSTALLATION, installation)
        write_json(updates / SPLIT_RECEIPT, receipt)
        (updates / SPLIT_ABORTED).unlink(missing_ok=True)
        (updates / SPLIT_PENDING).unlink()
        sync_directory(updates)

    def _abort_adoption(self, updates, pending, *, restart):
        predecessor = pending["predecessor_commit"]
        path = release(self.root, predecessor)
        authority = updates / SPLIT_AUTHORITY
        if not os.path.lexists(authority):
            if restart or any(
                os.path.lexists(self.root / n)
                for n in ("policy.json", "policy.lock", "split-current")
            ):
                raise Stop("Missing split authority")
            if (self.root / "current").resolve() != path:
                raise Stop("Unexpected combined release pointer")
            (updates / SPLIT_PENDING).unlink()
            sync_directory(updates)
            return
        with locked(authority / "policy.lock"):
            try:
                identity = combined_identity(authority)
                if "installation" not in identity and (
                    restart
                    or any(os.path.lexists(self.root / n) for n in ("policy.json", "policy.lock"))
                ):
                    raise Stop("Missing live policy after setup")
                if restart:
                    write_json(updates / SPLIT_PENDING, dict(pending, phase="aborting"))
                    self._remove_boot_links()
                    self.control("stop")
                    # A deadline can pass while the old services are stopping.
                    identity = combined_identity(authority)
            except PolicyPending:
                # Even a staged cancellation can cross a deadline. Journal
                # recovery before removing the first link or stopping anything.
                write_json(updates / SPLIT_PENDING, dict(pending, phase="aborting"))
                self._block_combined()
                self._record_abort(updates, authority_identity(authority))
                raise
            if restart:
                self.switch_link("current", path)
                self.control("start")
                self.probe()
            if (self.root / "current").resolve() != path or os.path.lexists(
                self.root / "split-current"
            ):
                raise Stop("Unexpected combined release pointer")
            self._record_abort(updates, identity)

    def _record_abort(self, updates, identity):
        write_json(
            updates / SPLIT_ABORTED,
            dict(operation="adopt", phase="aborted", identity=identity),
        )
        (updates / SPLIT_PENDING).unlink()
        sync_directory(updates)

    def _split_rollback(self, updates):
        pending_path = updates / SPLIT_PENDING
        install_path = updates / SPLIT_INSTALLATION
        receipt_path = updates / SPLIT_RECEIPT

        pending = read_private_json(pending_path) if os.path.lexists(pending_path) else None
        if pending is not None and pending.get("phase") == "finalizing":
            self._finish_adoption(updates, pending)
            pending = None
        if pending is not None and not os.path.lexists(install_path):
            old = read_json(self.journal)
            predecessor = pending.get("predecessor_commit")
            if (
                pending.get("operation") != "adopt"
                or pending.get("phase") not in ("staged", "switching", "starting", "aborting")
                or os.path.lexists(receipt_path)
                or old.get("phase") != READY
                or not isinstance(predecessor, str)
                or predecessor != old["runtime_commit"]
            ):
                raise Stop("Check previous adoption operation")
            self._abort_adoption(updates, pending, restart=pending["phase"] != "staged")
            say(f"Recovered combined predecessor. {predecessor[:12]} is serving.")
            return

        if not os.path.lexists(install_path) or not os.path.lexists(receipt_path):
            raise Stop("Inconsistent split installation state")

        installation = read_private_json(install_path)
        receipt = read_private_json(receipt_path)
        role = receipt.get("active_role")
        authority = updates / SPLIT_AUTHORITY
        identity = authority_identity(authority)
        if (
            receipt.get("phase") != READY
            or role not in ("primary", "recovery")
            or identity["installation"]["id"] != installation["installation"]
            or identity["installation"]["policy_key"] != installation["policy_key"]
            or identity["verification"]["public_key"] != installation["adoption_key"]
            or any(
                receipt[k] != installation[k]
                for k in ("installation", "primary", "recovery", "backup_sha256")
            )
            or receipt[role]
            != dict(commit=receipt["active_commit"], generation=receipt["active_generation"])
        ):
            raise Stop("Check previous split operation")
        if os.path.lexists(authority / "policy-next"):
            raise Stop(PUBLICATION_PENDING)
        if time.time() >= read_private_json(authority / "policy.json")["state"]["deadline"]:
            raise Stop("Policy deadline has expired; deliver a signed renewal before rollback")
        # Shared authority failures are fatal, unlike an unusable slot on disk.
        for slot in ("primary", "recovery"):
            self._check_grants(receipt[slot])

        # Interrupted split rollback: keep a reader that already proves itself.
        # Otherwise prefer the last working one, but never strand a working
        # recovery behind the broken primary that made rollback necessary.
        if pending is not None:
            if (
                pending.get("operation") != "rollback"
                or pending.get("phase") not in ("stopping", "starting")
                or pending.get("recovery")
                != dict(
                    active_role="primary",
                    active_commit=receipt["primary"]["commit"],
                    active_generation=receipt["primary"]["generation"],
                )
            ):
                raise Stop("Check previous split operation")
            # A recorded recovery never rolls forward.
            roles = ("primary", "recovery") if role == "primary" else ("recovery",)
            role = next((r for r in roles if self._proven(r, receipt[r])), None)
            if role is None:
                role = roles[0]
                try:
                    self._start_split(role, receipt[role])
                except Exception:
                    if role == "recovery":
                        raise
                    say("Primary reader is not ready. Trying the recovery reader.")
                    role = "recovery"
                    self._start_split(role, receipt[role])
            self._record_split(updates, receipt, role)
            say(f"Confirmed split {role} reader.")
            return

        if role != "primary":
            raise Stop("No previous release")
        recovery_slot = receipt["recovery"]
        target_path = split_release(self.root, recovery_slot)
        # Only recovery will be started. A missing primary executable must
        # not prevent leaving the journaled primary for that verified slot.
        commit = receipt["primary"]["commit"]
        if not re.fullmatch("[0-9a-f]{40}", commit) or any(
            (self.root / name).resolve() != self.root / "releases" / commit
            for name in ("current", "split-current")
        ):
            raise Stop("Unexpected split release pointer")
        recovery_state = dict(
            active_role=receipt["active_role"],
            active_commit=receipt["active_commit"],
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
            self.confirm_split("recovery", recovery_slot)
        except BaseException:
            say("Split rollback failed. Restarting active split reader on current database.")
            self._start_split("primary", receipt["primary"])
            pending_path.unlink(missing_ok=True)
            sync_directory(updates)
            say("Original split reader ready.")
            raise
        self._record_split(updates, receipt, "recovery")
        say("Split recovery baseline ready.")

    def _record_split(self, updates, receipt, role):
        """Commit the proven slot before closing the journal that protects it."""
        if receipt["active_role"] != role:
            slot = receipt[role]
            write_json(
                updates / SPLIT_RECEIPT,
                dict(
                    receipt,
                    active_role=role,
                    active_commit=slot["commit"],
                    active_generation=slot["generation"],
                ),
            )
        (updates / SPLIT_PENDING).unlink()
        sync_directory(updates)

    def adopt(self, plan_path, trust_path, backup_path):
        state = self.operator / "provision"
        updates = state / "updates"
        lock = self.root / "deploy.lock"
        with locked(state / "operation.lock") as op, locked(lock) as fd:
            held_lock(lock, fd)
            validate_legacy_journals(updates)
            if os.path.lexists(updates / SPLIT_DELIVERIES):
                raise Stop("Existing split state requires reconciliation")
            self.config = read_json(self.operator / "config.json")
            if os.path.lexists(updates / SPLIT_PENDING):
                pending = read_private_json(updates / SPLIT_PENDING)
                if pending.get("phase") == "finalizing":
                    self.confirm_split("primary", pending["installation"]["primary"])
                    self._finish_adoption(updates, pending)
                    say("Split adoption ready.")
                    return
            elif os.path.lexists(updates / SPLIT_ABORTED):
                try:
                    legacy_state(updates, host=True)
                except PolicyPending:
                    # Starting the split reader is the safe way forward. Leave
                    # the service alone until a plan proves the current policy.
                    pass
            if os.path.lexists(updates / SPLIT_INSTALLATION) or os.path.lexists(
                updates / SPLIT_RECEIPT
            ):
                raise Stop("Split installation already adopted")
            old = read_private_json(self.journal)
            if old.get("phase") != READY:
                raise Stop("Check previous operation")
            self._run_adoption(old["runtime_commit"], op, fd, plan_path, trust_path, backup_path)

    def _run_adoption(self, active, op, fd, *paths):
        python, packages = adoption_runtime(self.root, active)
        child = subprocess.Popen(
            [
                python,
                "-ISB",
                "-c",
                "import sys; sys.path.insert(0, sys.argv[1]); import site_update; "
                "sys.path.append(sys.argv[2]); site_update.adoption_worker(*sys.argv[3:])",
                WEB / "scripts",
                packages,
                active,
                str(op),
                str(fd),
                *paths,
            ],
            pass_fds=(op, fd),
            stdin=subprocess.DEVNULL,
        )
        # Ctrl-C goes to both processes. subprocess.run would kill a child
        # that is still restarting the predecessor after KeyboardInterrupt.
        previous = signal.signal(signal.SIGTERM, signal.default_int_handler)
        try:
            while True:
                try:
                    status = child.wait()
                    break
                except KeyboardInterrupt:
                    continue
        finally:
            signal.signal(signal.SIGTERM, previous)
        if status:
            raise Stop("Adoption failed; check the last reported phase")

    def _adopt_locked(self, active, op, fd, plan_path, trust_path, backup_path):
        from combined_adoption import (
            bootstrap_authority,
            check_current_policy,
            load_trust,
            verify_adoption_plan,
        )

        state = self.operator / "provision"
        updates = state / "updates"
        lock = self.root / "deploy.lock"
        held_lock(state / "operation.lock", op)
        held_lock(lock, fd)
        self.config = read_json(self.operator / "config.json")
        old_path = release(self.root, active)
        trust = load_trust(trust_path)
        plan = verify_adoption_plan(plan_path, trust)
        if plan.predecessor_commit != active:
            raise Stop("Adoption predecessor does not match active combined release")

        primary = vars(plan.primary)
        recovery = vars(plan.recovery)
        primary_path = split_release(self.root, primary)
        split_release(self.root, recovery)
        pending_path = updates / SPLIT_PENDING
        pending = read_private_json(pending_path) if os.path.lexists(pending_path) else None
        record = dict(
            operation="adopt",
            phase="staged",
            adoption_sha256=plan.adoption_sha256,
            predecessor_commit=active,
            backup_sha256=plan.backup_sha256,
            primary=primary,
            recovery=recovery,
            policy_epoch=plan.policy_epoch,
        )
        phase = pending.get("phase") if pending is not None else None
        if pending is not None and (
            pending.get("operation") != "adopt"
            or pending.get("predecessor_commit") != active
            or phase not in ("staged", "switching", "starting", "aborting")
            or (phase in ("switching", "starting") and pending != dict(record, phase=phase))
        ):
            raise Stop("Conflicting unfinished split adoption; run rollback, then retry")
        staged = phase in (None, "staged")
        current = (self.root / "current").resolve()
        blocked = not os.path.lexists(self.root / "current") and (
            os.path.lexists(updates / SPLIT_ABORTED) or phase in ("switching", "aborting")
        )
        if staged and (
            (current != old_path and not blocked) or os.path.lexists(self.root / "split-current")
        ):
            raise Stop("Unexpected combined release pointer")

        def check_backup():
            with tempfile.TemporaryDirectory() as directory:
                live = self.export_live_authz(Path(directory))
                compare_backup(backup_path, plan.backup_sha256, plan.predecessor, live)

        before_switch = current == old_path or blocked
        if before_switch:
            self.database()
            if self.measure_predecessor(active) != plan.predecessor:
                raise Stop("Inconsistent combined predecessor")
            check_backup()
        elif current == primary_path:
            import backup_archive

            backup_archive.verify_copy(backup_path, plan.backup_sha256)
        else:
            raise Stop("Unexpected release pointer during adoption recovery")

        inventory = dict(
            version=1,
            installation=plan.installation,
            adopted_from=plan.predecessor,
            backup_sha256=plan.backup_sha256,
            primary=primary,
            recovery=recovery,
        )
        finalizing = dict(
            operation="adopt",
            phase="finalizing",
            installation=dict(
                inventory, adoption_key=trust.adoption_key, policy_key=trust.policy_key
            ),
            receipt=dict(
                version=1,
                installation=plan.installation,
                phase=READY,
                active_role="primary",
                active_commit=primary["commit"],
                active_generation=primary["generation"],
                primary=primary,
                recovery=recovery,
                predecessor_commit=active,
                adoption_sha256=plan.adoption_sha256,
                backup_sha256=plan.backup_sha256,
                policy_epoch=plan.policy_epoch,
            ),
        )
        authority = updates / SPLIT_AUTHORITY
        group = grp.getgrnam(self.group).gr_gid
        info = self.root.stat()
        if not info.st_mode & (0o010 if info.st_gid == group else 0o001):
            raise Stop("Release root is not traversable by the reader group")
        if len(json.dumps(finalizing, indent=2)) + 1 > MAX_INPUT_BYTES:
            raise Stop("Adoption journal exceeds the supported size")

        def begin_switch():
            # Under policy.lock after preflight, including both grants. Fence
            # the old boot target even if a withdrawal races the stop below.
            write_json(pending_path, dict(record, phase="switching"))
            try:
                combined_identity(authority)
            except PolicyPending:
                atomic(authority / SPLIT_ONLY, b"restricted adoption\n")
            if before_switch:
                self._remove_boot_links()

        if pending is None:
            write_json(pending_path, record)
        try:
            bootstrap_authority(self.root, authority, trust, plan.policy_envelope, group=group)
            check_current_policy(self.root, authority, plan)
            write_json(self.root / "stage-inventory.json", inventory)
            held_lock(lock, fd)
            split_release(self.root, primary)
            split_release(self.root, recovery)
            self._check_grants(primary)
            self._check_grants(recovery)
            check_current_policy(self.root, authority, plan, before_switch=begin_switch)
        except Stop:
            # A refused preflight never manages services. Close a new stage
            # when possible, preserving the authority even if restricted.
            # Any interrupted stage can be retried with a current plan.
            if (
                pending is None
                and before_switch
                and read_private_json(pending_path)["phase"] == "staged"
                and os.path.lexists(authority)
            ):
                try:
                    with locked(authority / "policy.lock"):
                        identity = (
                            authority_identity(authority)
                            if os.path.lexists(authority / "policy.json")
                            else combined_identity(authority)
                        )
                        self._record_abort(updates, identity)
                except Stop:
                    pass  # Leave the staged journal intact for retry.
            raise

        say("Switching combined host to split primary reader")
        try:
            self.control("stop")
            if before_switch:
                # Members may have written until the services stopped.
                check_backup()
            check_current_policy(self.root, authority, plan)
            self.switch_link("split-current", primary_path)
            self.switch_link("current", primary_path)
            write_json(pending_path, dict(record, phase="starting"))
            self.control("start")
            self.confirm_split("primary", primary)
            check_current_policy(
                self.root,
                authority,
                plan,
                on_current=lambda: write_json(pending_path, finalizing),
            )
        except BaseException:
            # A rename can succeed even when its directory fsync reports an
            # error. Never undo a published decision or discard its journal.
            if read_private_json(pending_path).get("phase") != "finalizing":
                say("Adoption failed. Checking whether the combined predecessor may restart.")
                try:
                    self._abort_adoption(updates, record, restart=True)
                    say("Combined predecessor ready.")
                except PolicyPending:
                    pass  # Recorded with the combined reader off. Report the cause.
            raise
        self._finish_adoption(updates, finalizing)
        say("Split adoption ready.")

    def update(self, action):
        state = self.operator / "provision"
        updates = state / "updates"
        lock = self.root / "deploy.lock"
        with locked(state / "operation.lock"), locked(lock) as fd:
            held_lock(lock, fd)
            if action == "rollback" and any(
                os.path.lexists(updates / name)
                for name in (SPLIT_PENDING, SPLIT_INSTALLATION, SPLIT_RECEIPT)
            ):
                validate_legacy_journals(updates)
                self.config = read_json(self.operator / "config.json")
                self._split_rollback(updates)
                return
            self._check_combined(updates)
            self.config = read_json(self.operator / "config.json")
            old = read_json(self.journal)
            if (
                old["phase"] in ("stopping", "starting")
                and action == "rollback"
                and "recovery" in old
            ):
                recovery = old["recovery"]
                release(self.root, recovery["runtime_commit"])
                self._stop_legacy(updates)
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
                    self._stop_legacy(updates)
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
                except PolicyPending:
                    # A restricted combined installation has no safe legacy
                    # restart target, including the original software.
                    raise
                except BaseException:
                    say(
                        "Switch failed. Restarting original software on current database.",
                    )
                    self._stop_legacy(updates)
                    self.start(active, previous, recovery)
                    say("Original software ready.")
                    raise
                say("Service ready.")


def adoption_worker(active, op, fd, *paths):
    def interrupt(signum, frame):
        # One interruption requests cancellation. Let recovery run to its
        # durable boundary even if the operator repeats the signal.
        signal.signal(signal.SIGINT, signal.SIG_IGN)
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        raise KeyboardInterrupt

    signal.signal(signal.SIGINT, interrupt)
    signal.signal(signal.SIGTERM, interrupt)
    try:
        Site()._adopt_locked(active, int(op), int(fd), *map(Path, paths))
    except KeyboardInterrupt:
        raise SystemExit("Adoption interrupted; check the last reported phase") from None
    except Stop as error:
        raise SystemExit(str(error)) from None
    except Exception:
        raise SystemExit(
            "Check installed dependencies, protected inputs and service readiness"
        ) from None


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
