"""Local files shared by backup and release operations."""

from __future__ import annotations

import fcntl
import json
import os
import stat
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any


class Stop(Exception):
    """Safe fixed diagnostic, never a subprocess or secret payload."""


def no_links(path: Path) -> None:
    for parent in (path, *path.parents):
        if parent.is_symlink():
            raise Stop("Symlink in managed path")


def private_read(path: Path, *, max_bytes: int | None = None) -> bytes:
    no_links(path)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        st = os.fstat(stream.fileno())
        if (
            not stat.S_ISREG(st.st_mode)
            or st.st_uid != os.geteuid()
            or stat.S_IMODE(st.st_mode) != 0o600
            or st.st_nlink != 1
        ):
            raise Stop("Private file has unexpected owner, mode or link count")
        if max_bytes is not None and st.st_size > max_bytes:
            raise Stop("Private file exceeds the supported size")
        data = stream.read() if max_bytes is None else stream.read(max_bytes + 1)
        if max_bytes is not None and len(data) > max_bytes:
            raise Stop("Private file exceeds the supported size")
        return data


def atomic(path: Path, data: bytes, mode: int = 0o600, *, group: int | None = None) -> None:
    no_links(path)
    fd, name = tempfile.mkstemp(prefix=".provision-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            if group is not None:
                os.fchown(stream.fileno(), -1, group)
            os.fchmod(stream.fileno(), mode)
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def write_json(path: Path, value: Any) -> None:
    atomic(path, (json.dumps(value, sort_keys=True, indent=2) + "\n").encode())


def read_json(path: Path) -> dict[str, Any]:
    value = json.loads(private_read(path))
    if not isinstance(value, dict):
        raise Stop("Invalid updater state; inspect the protected journal")
    return value


def private_dir(path: Path) -> None:
    no_links(path)
    for parent in reversed(path.parents):
        if not parent.exists():
            parent.mkdir(mode=0o700, exist_ok=True)
    path.mkdir(exist_ok=True, mode=0o700)
    st = path.stat()
    if st.st_uid != os.geteuid() or stat.S_IMODE(st.st_mode) != 0o700:
        raise Stop("Private directory has unexpected owner or mode")


@contextmanager
def locked(path: Path) -> Iterator[int]:
    no_links(path)
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        st = os.fstat(fd)
        if (
            not stat.S_ISREG(st.st_mode)
            or st.st_nlink != 1
            or st.st_uid != os.geteuid()
            or stat.S_IMODE(st.st_mode) != 0o600
        ):
            raise Stop("Unsafe operation lock")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Stop("Another provisioning or release operation holds the lock") from None
        yield fd
    finally:
        os.close(fd)
