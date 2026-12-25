"""Single-slot, disposable off-host rehearsal. No CLI, signing or delivery."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Any

from release_admission import Doc, encode, require
from release_documents import document
from release_qualification import runner_budget


@contextmanager
def transaction(path: Path) -> Iterator[sqlite3.Connection]:
    # Reserve the writer immediately; other writers fail busy and must retry.
    # A deferred transaction would allow publication during validation.
    with closing(sqlite3.connect(path, timeout=0)) as db, db:
        db.execute("PRAGMA synchronous=FULL")
        db.execute("BEGIN IMMEDIATE")
        yield db


def initialize(index: Path, ledger: Path) -> None:
    """Provision once in separate protected directories on local storage."""
    with transaction(index) as db:
        db.execute("CREATE TABLE evidence (request BLOB PRIMARY KEY, receipt BLOB NOT NULL)")
    with transaction(ledger) as db:
        db.execute(
            "CREATE TABLE slot (id INTEGER PRIMARY KEY CHECK(id=1), approval BLOB, seal BLOB)"
        )


def current(index: Path, request: Doc) -> Doc:
    with closing(sqlite3.connect(index)) as db:
        row = db.execute(
            "SELECT receipt FROM evidence WHERE request=?", (encode(request),)
        ).fetchone()
        return document(row[0]) if row else {}


def update(index: Path, receipt: Doc) -> None:
    """One writer path for queue, publication and invalidation; retain tombstones."""
    request = receipt["request"]
    state = receipt["conclusion"]
    with transaction(index) as db:
        prior = current(index, request)
        attempt = receipt["run"], receipt["attempt"]
        previous = (prior["run"], prior["attempt"]) if prior else (0, 0)
        if state == "queued":
            require(attempt > previous)
        else:
            require(attempt == previous and bool(prior))
            require(
                state == "invalidated"
                or (prior["conclusion"] == "queued" and state in ("success", "failure"))
            )
        db.execute(
            "INSERT OR REPLACE INTO evidence VALUES (?,?)", (encode(request), encode(receipt))
        )


def rehearse(
    index: Path,
    ledger: Path,
    controller: Callable[[], Any],
    approval: Doc,
    key: Any,
    proof: Doc,
    pull: int,
    make_seal: Callable[[bytes], bytes],
) -> bytes:
    """Bind one exact approval; a failed synthetic seal leaves a durable reservation."""
    identity = encode(approval)
    with transaction(index), transaction(ledger) as db:
        row = db.execute("SELECT approval, seal FROM slot WHERE id=1").fetchone()
        if row:
            require(row[0] == identity)
            if row[1] is not None:
                return bytes(row[1])
        with runner_budget():
            instance = controller()
            config = instance.authorize(approval, key)
            request = approval["request"]
            result = instance.sources(config, request["authority"], proof, pull)
            require(encode(dict(result, authority=request["authority"])) == encode(request))
            require(encode(approval) == identity)
        if not row:
            db.execute("INSERT INTO slot VALUES (1, ?, NULL)", (identity,))
            db.commit()  # Still holding the index writer reservation.
        seal = make_seal(identity)
        require(type(seal) is bytes and bool(seal))
        db.execute("UPDATE slot SET seal=? WHERE id=1 AND seal IS NULL", (seal,))
        return seal
