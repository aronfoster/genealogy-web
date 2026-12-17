"""Installation inputs for the operator tools. No implicit host defaults."""

from __future__ import annotations

import re
from dataclasses import dataclass, fields
from pathlib import Path
from typing import Any, get_type_hints

from operation_files import Stop, private_read

from genealogy.publication_inputs import strict_json


def protected_object(path: Path) -> dict[str, Any]:
    try:
        value = strict_json(private_read(path, max_bytes=65536))
    except ValueError:
        raise Stop("Invalid protected JSON document") from None
    if not isinstance(value, dict):
        raise Stop("Expected a protected JSON object")
    return value


def absolute_path(value: str) -> Path:
    path = Path(value)
    if (
        not re.fullmatch(r"/[A-Za-z0-9_./-]+", value)
        or path.anchor != "/"
        or ".." in path.parts
        or str(path) != value
        or path == Path("/")
    ):
        raise Stop("Expected a normalized absolute installation path")
    return path


@dataclass(frozen=True)
class OperatorSettings:
    project: str
    region: str
    zone: str
    instance: str
    domain: str
    runtime_sa: str
    reader_account: str
    reader_role: str
    release_root: Path
    asset_root: Path
    asset_mount: Path
    data_mount: Path
    operator_dir: Path
    asset_source: Path
    reader_key: Path
    reader_pin: Path
    web_environment: Path
    database_service: Path

    @property
    def reader(self) -> str:
        return f"{self.reader_account}@{self.project}.iam.gserviceaccount.com"

    @property
    def role(self) -> str:
        return f"projects/{self.project}/roles/{self.reader_role}"

    @classmethod
    def load(cls, path: Path) -> OperatorSettings:
        obj = protected_object(path)
        version = obj.pop("version", None)
        if (
            type(version) is not int
            or version != 1
            or set(obj) != {f.name for f in fields(cls)}
            or not all(isinstance(v, str) for v in obj.values())
        ):
            raise Stop("Invalid operator settings fields or version")
        for name, kind in get_type_hints(cls).items():
            if kind is Path:
                obj[name] = (
                    Path("/")
                    if name == "asset_mount" and obj[name] == "/"
                    else absolute_path(obj[name])
                )
        settings = cls(**obj)
        settings.validate()
        return settings

    def validate(self) -> None:
        label = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
        if not (
            re.fullmatch(r"[a-z][a-z0-9-]{4,61}[a-z0-9]", self.project)
            and re.fullmatch(r"[a-z]+(?:-[a-z]+)+[0-9]+", self.region)
            and re.fullmatch(re.escape(self.region) + r"-[a-z]", self.zone)
            and re.fullmatch(r"[a-z](?:[a-z0-9-]{0,61}[a-z0-9])?", self.instance)
            and len(self.domain) <= 253
            and "." in self.domain
            and all(re.fullmatch(label, part) for part in self.domain.split("."))
            and re.fullmatch(r"[a-z][a-z0-9-]{4,28}[a-z0-9]", self.reader_account)
            and re.fullmatch(r"[A-Za-z0-9_.]{3,64}", self.reader_role)
            and re.fullmatch(
                r"(?:[a-z0-9-]+@[a-z0-9-]+\.iam|[0-9]+-compute@developer)\.gserviceaccount\.com",
                self.runtime_sa,
            )
            and self.runtime_sa != self.reader
        ):
            raise Stop("Invalid operator identity or location")
        # Direct callers can construct settings without using the JSON loader.
        for name, kind in get_type_hints(type(self)).items():
            if kind is Path:
                value = getattr(self, name)
                if not isinstance(value, Path):
                    raise Stop("Invalid installation path")
                if name != "asset_mount" or value != Path("/"):
                    absolute_path(str(value))
        roots = (self.release_root, self.asset_root, self.operator_dir)
        files = (
            self.asset_source,
            self.reader_key,
            self.reader_pin,
            self.web_environment,
            self.database_service,
        )
        if (
            any(
                a.is_relative_to(b)
                for i, a in enumerate(roots)
                for j, b in enumerate(roots)
                if i != j
            )
            or any(self.data_mount.is_relative_to(root) for root in roots)
            or self.asset_mount not in self.asset_root.parents
            or (
                self.data_mount in self.asset_root.parents
                and not self.asset_mount.is_relative_to(self.data_mount)
            )
            or len(set(files)) != len(files)
            or any(p.parent != self.operator_dir for p in files)
        ):
            raise Stop("Conflicting managed installation paths")
