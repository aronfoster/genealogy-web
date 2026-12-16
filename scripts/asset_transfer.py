"""Verify and atomically install one object into a trusted Linux staging directory."""

from __future__ import annotations

import ctypes
import errno
import hashlib
import os
import stat
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any, BinaryIO

from operation_files import Stop, no_links


def verify(stream: BinaryIO, row: dict[str, Any]) -> None:
    stream.seek(0)
    digest = hashlib.sha256()
    size = 0
    while chunk := stream.read(1024 * 1024):
        size += len(chunk)
        if size > row["byte_size"]:
            raise Stop("Private asset size/hash conflict; existing files are never overwritten")
        digest.update(chunk)
    if size != row["byte_size"] or digest.hexdigest() != row["sha256"]:
        raise Stop("Private asset size/hash conflict; existing files are never overwritten")
    stream.seek(0)


def open_verified(path: Path, row: dict[str, Any]) -> BinaryIO:
    no_links(path)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    stream = os.fdopen(fd, "rb")
    try:
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_nlink != 1
            or info.st_uid != os.geteuid()
            or info.st_mode & 0o022
        ):
            raise Stop("Unsafe private asset file owner/type/mode/link count")
        verify(stream, row)
        return stream
    except BaseException:
        stream.close()
        raise


class BoundedWriter:
    def __init__(self, stream: BinaryIO, size: int):
        self.stream, self.size = stream, size

    def write(self, data: bytes) -> int:
        if self.stream.tell() + len(data) > self.size:
            raise Stop("Private source exceeded the recorded asset size")
        return self.stream.write(data)

    def tell(self) -> int:
        return self.stream.tell()

    def seek(self, offset: int, whence: int = 0) -> int:
        return self.stream.seek(offset, whence)


def sync_directory(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def install_no_replace(temporary: str, target: Path) -> None:
    # Linux renameat2 is atomic, durable after directory fsync, and never replaces
    # a conflicting path. Unlike link+unlink, a crash cannot leave nlink=2 and
    # strand a verified target on retry. Cloud Shell/host are supported Linux.
    libc = ctypes.CDLL(None, use_errno=True)
    rename = libc.renameat2
    rename.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    rename.restype = ctypes.c_int
    if rename(-100, os.fsencode(temporary), -100, os.fsencode(target), 1):
        error = ctypes.get_errno()
        if error == errno.EEXIST:
            raise FileExistsError(error, "Asset destination exists")
        raise OSError(error, "Atomic private asset installation failed")


def transfer(target: Path, size: int, sha256: str, fetch: Callable[[BoundedWriter], str]) -> str:
    """Fetch a pinned generation. The caller supplies the reviewed destination and identity."""
    no_links(target)
    row = {"byte_size": size, "sha256": sha256}
    fd, temporary = tempfile.mkstemp(prefix=".asset-transfer-", dir=target.parent)
    try:
        with os.fdopen(fd, "w+b") as stream:
            generation = fetch(BoundedWriter(stream, size))
            verify(stream, row)
            stream.flush()
            os.fsync(stream.fileno())
        try:
            install_no_replace(temporary, target)
        except FileExistsError:
            with open_verified(target, row):
                pass
        Path(temporary).unlink(missing_ok=True)
        sync_directory(target.parent)
        return generation
    finally:
        Path(temporary).unlink(missing_ok=True)
