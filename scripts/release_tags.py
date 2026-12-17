"""Create or resume immutable annotated deployment tags via an authenticated adapter."""

from __future__ import annotations

import re
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any

from operation_files import Stop, read_json, write_json


class ReleaseTags(ABC):
    @abstractmethod
    def api(self, path: str, body: dict[str, str] | None = None) -> Any:
        """Use a repository-scoped transport that raises on any failed request."""

    def pages(self, path: str, key: str | None = None) -> list[Any]:
        result: list[Any] = []
        for page in range(1, 101):
            data = self.api(path + ("&" if "?" in path else "?") + f"per_page=100&page={page}")
            rows = data[key] if key else data
            if not isinstance(rows, list):
                raise Stop("Unexpected GitHub collection response")
            result.extend(rows)
            if len(rows) < 100:
                return result
        raise Stop("GitHub pagination limit reached; inspect before deployment")

    def tag(self, commit: str, state: Path) -> str:
        if not re.fullmatch(r"[0-9a-f]{40}", commit):
            raise Stop("Full runtime SHA required")
        name = "deploy-" + commit
        # Matching-refs returns [] for absence. Never interpret a failed GET as absence.
        refs = self.pages("git/matching-refs/tags/" + name)
        exact = [r for r in refs if r["ref"] == "refs/tags/" + name]
        if exact:
            obj = exact[0]["object"]
            if obj["type"] != "tag":
                raise Stop(
                    "Deployment tag is lightweight; immutable tag conflict requires inspection"
                )
            self.verify_tag(obj["sha"], name, commit)
            return name
        receipt = state / (name + ".json")
        if receipt.exists():
            tag_sha = read_json(receipt)["tag_object"]
            self.verify_tag(tag_sha, name, commit)
        else:
            # GitHub supplies tagger metadata from gh authentication. No local identity.
            created = self.api(
                "git/tags",
                {
                    "tag": name,
                    "message": "Reviewed runtime " + commit,
                    "object": commit,
                    "type": "commit",
                },
            )
            tag_sha = created["sha"]
            self.verify_tag(tag_sha, name, commit)
            write_json(receipt, {"tag_object": tag_sha})
        self.api("git/refs", {"ref": "refs/tags/" + name, "sha": tag_sha})
        # Lost responses and races are retried through exact-ref verification above.
        ref = self.api("git/ref/tags/" + name)
        if ref["object"].get("type") != "tag" or ref["object"].get("sha") != tag_sha:
            raise Stop("Deployment ref differs from the created annotated tag")
        self.verify_tag(tag_sha, name, commit)
        return name

    def verify_tag(self, sha: str, name: str, commit: str) -> None:
        if not re.fullmatch(r"[0-9a-f]{40}", sha):
            raise Stop("Invalid annotated tag object SHA")
        obj = self.api("git/tags/" + sha)
        if (
            obj.get("sha") != sha
            or obj.get("tag") != name
            or obj.get("object", {}).get("type") != "commit"
            or obj["object"]["sha"] != commit
        ):
            raise Stop("Immutable deployment tag conflict; never move or overwrite it")
