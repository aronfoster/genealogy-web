"""Approve an independently reviewed request on the owner's separate machine."""

import argparse
import hashlib
import os
from pathlib import Path

from asset_transfer import BoundedWriter, transfer
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from operation_files import Stop, private_read
from release_documents import document

from genealogy.model import canonical_bytes
from genealogy.publication_inputs import MAX_INPUT_BYTES

DOMAIN = b"genealogy/split-owner-approval/v1\0"


def approve(request: Path, reviewed_sha256: str, owner_key: Path, approval: Path) -> None:
    raw = private_read(request, max_bytes=MAX_INPUT_BYTES)
    if hashlib.sha256(raw).hexdigest() != reviewed_sha256:
        raise Stop("Request digest mismatch")
    value = document(raw)
    if canonical_bytes(value) != raw:
        raise Stop("Noncanonical request")
    key = Ed25519PrivateKey.from_private_bytes(private_read(owner_key, max_bytes=32))
    data = canonical_bytes({"request": value, "signature": key.sign(DOMAIN + raw).hex()})
    if len(data) > MAX_INPUT_BYTES:
        raise Stop("Oversized approval")

    def write(stream: BoundedWriter) -> str:
        stream.write(data)
        return "approval"

    try:
        transfer(approval, len(data), hashlib.sha256(data).hexdigest(), write)
    except Stop:
        raise Stop("Conflicting approval or unsafe output path") from None
    if private_read(approval, max_bytes=MAX_INPUT_BYTES) != data:
        raise Stop("Conflicting approval")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--request", required=True, type=Path)
    parser.add_argument("--reviewed-sha256", required=True)
    parser.add_argument("--owner-key", required=True, type=Path)
    parser.add_argument("--approval", required=True, type=Path)
    args = parser.parse_args()
    os.umask(0o077)
    try:
        approve(**vars(args))
    except Stop as exc:
        parser.error(f"Owner approval failed: {exc}")
    except Exception:
        parser.error("Owner approval failed")
