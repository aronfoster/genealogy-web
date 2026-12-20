"""A portrait is a separately authorized, metadata-free RGB derivative."""

from __future__ import annotations

import hashlib
import struct
import zlib
from pathlib import Path
from typing import Any

MAX_BYTES = 8 * 1024 * 1024


def safe_png(data: bytes) -> bool:
    # Accept pre-stripped, noninterlaced RGB PNG. No ancillary chunks, palettes,
    # arbitrary trailing bytes, additional frames or embedded original metadata.
    if len(data) > MAX_BYTES or not data.startswith(b"\x89PNG\r\n\x1a\n"):
        return False
    offset = 8
    pixels = 0
    compressed = bytearray()
    while offset + 12 <= len(data):
        length, kind = struct.unpack_from(">I4s", data, offset)
        end = offset + 8 + length
        if end + 4 > len(data) or zlib.crc32(data[offset + 4 : end]) != int.from_bytes(
            data[end : end + 4], "big"
        ):
            return False
        chunk = data[offset + 8 : end]
        if offset == 8:
            if kind != b"IHDR" or length != 13 or chunk[8:] != bytes((8, 2, 0, 0, 0)):
                return False
            width, height = struct.unpack(">II", chunk[:8])
            if not (0 < width <= 2048 and 0 < height <= 2048):
                return False
            pixels = (3 * width + 1) * height
        elif kind == b"IDAT":
            compressed.extend(chunk)
        elif kind == b"IEND" and not chunk and end + 4 == len(data):
            try:
                decoder = zlib.decompressobj()
                rows = decoder.decompress(compressed, pixels + 1)
                return (
                    len(rows) == pixels
                    and decoder.eof
                    and not decoder.unused_data
                    and all(v <= 4 for v in rows[:: 3 * width + 1])
                )
            except zlib.error:
                return False
        else:
            return False
        offset = end + 4
    return False


def stage_portraits(
    destination: Path,
    asset_root: Path,
    records: list[dict[str, Any]],
    *documents: dict[str, Any],
) -> None:
    """Export only the union authorized by completed, byte-checked projections."""
    selected = {
        row["id"]: row["sha256"]
        for doc in documents
        for row in doc["assets"]
        if row.get("portrait_attribution") and row["bytes_available"]
    }
    base = asset_root.resolve()
    written: set[str] = set()
    destination.mkdir(mode=0o700)
    for row in records:
        if row["id"] not in selected:
            continue
        sha = selected.pop(row["id"])
        path = base / row["storage_key"]
        if (
            "portrait" not in row
            or row["sha256"] != sha
            or path.resolve() != path
            or not path.is_relative_to(base)
            or not path.is_file()
            or path.stat().st_size > MAX_BYTES
        ):
            raise ValueError("unsafe portrait input")
        with path.open("rb") as stream:
            data = stream.read(MAX_BYTES + 1)
        if hashlib.sha256(data).hexdigest() != sha or not safe_png(data):
            raise ValueError("invalid portrait bytes")
        if sha not in written:
            with (destination / sha).open("xb") as target:
                target.write(data)
            written.add(sha)
    if selected:
        raise ValueError("missing authorized portrait")
