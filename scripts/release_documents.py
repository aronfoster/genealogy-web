"""Protected release documents can include a complete review history."""

from pathlib import Path
from typing import Any

from operation_files import Stop, private_read

from genealogy.publication_inputs import MAX_INPUT_BYTES, strict_json


def document(raw: bytes) -> dict[str, Any]:
    value = strict_json(raw)
    if not isinstance(value, dict):
        raise Stop("Expected a release object")
    return value


def read(path: Path) -> dict[str, Any]:
    return document(private_read(path, max_bytes=MAX_INPUT_BYTES))
