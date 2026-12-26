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

from asset_transfer import sync_directory
from combined_preflight import held_lock, legacy_state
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

    def start(self, target, previous, recovery):
        link = self.root / "current.next"
        if link.is_symlink():
            link.unlink()
        link.symlink_to(release(self.root, target))
        link.replace(self.root / "current")
        state = dict(runtime_commit=target, previous_commit=previous, phase="starting")
        write_json(self.journal, dict(state, recovery=recovery))
        self.control("start")
        self.probe()
        write_json(self.journal, dict(state, phase=READY))

    def update(self, action):
        state = self.operator / "provision"
        self.journal = self.root / "operation.json"
        self.units = ["genealogy.service"]
        if self.owner_unit.exists():
            self.units.append("genealogy-owner.service")
        lock = self.root / "deploy.lock"
        with locked(state / "operation.lock"), locked(lock) as fd:
            held_lock(lock, fd)
            legacy_state(state / "updates", host=True)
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
    parser.add_argument("action", choices=("deploy", "rollback"))
    args = parser.parse_args()
    signal.signal(signal.SIGHUP, signal.SIG_IGN)
    os.umask(0o077)
    for key in list(os.environ):
        if key.startswith(("PG", "PYTHON", "UV_")):
            del os.environ[key]
    try:
        Site().update(args.action)
    except Stop as error:
        raise SystemExit(str(error)) from None
    except Exception:
        raise SystemExit(
            "Update failed. Check service readiness and the last reported phase."
        ) from None


if __name__ == "__main__":
    main()
