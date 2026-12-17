"""Independent source checks for the off-host controller. Never run from a candidate."""

from __future__ import annotations

import hashlib
import importlib
import json
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

Doc = dict[str, Any]
API = Callable[[str], Doc]
DOMAIN = b"genealogy/reviewed-merge/v1\0"


def require(ok: bool) -> None:
    if not ok:
        raise ValueError("release evidence mismatch")


def encode(obj: Any) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def oid(value: str) -> str:
    require(bool(re.fullmatch("[a-f0-9]{40}", value)))
    return value


def number(value: int) -> int:
    require(type(value) is int and value > 0)
    return value


def identity(repo: Doc) -> list[Any]:
    return [number(repo["id"]), repo["full_name"]]


def merge(api: API, sha: str, base: str, head: str) -> str:
    commit = api("git/commits/" + oid(sha))
    require(commit["sha"] == sha and [p["sha"] for p in commit["parents"]] == [base, head])
    return oid(commit["tree"]["sha"])


def jobs(api: API, run: Doc, expected: Doc) -> list[int]:
    """Pin every job and ordered step, including explicitly inactive branches."""
    path = f"actions/runs/{run['id']}/attempts/{run['run_attempt']}/jobs"
    seen: dict[str, int] = {}
    require(any(steps for steps in expected.values()))
    for page in range(1, 101):
        batch = api(f"{path}?per_page=100&page={page}")
        require(number(batch["total_count"]) == len(expected))
        for job in batch["jobs"]:
            name = job["name"]
            steps = expected[name]
            require(
                name not in seen
                and number(job["id"]) not in seen.values()
                and number(job["run_id"]) == run["id"]
                and number(job["run_attempt"]) == run["run_attempt"]
                and job["head_sha"] == run["head_sha"]
                and job["status"] == "completed"
                and job["conclusion"] == ("skipped" if steps is None else "success")
            )
            observed = []
            for step in job["steps"]:
                require(
                    step["status"] == "completed" and step["conclusion"] in ("success", "skipped")
                )
                observed.append([step["name"], step["conclusion"]])
            if steps is not None:
                require(any(s[1] == "success" for s in observed))
            require(observed == ([] if steps is None else steps))
            seen[name] = job["id"]
        if len(batch["jobs"]) < 100:
            break
    require(seen.keys() == expected.keys())
    return sorted(seen.values())


def workflow_blob(api: API, revision: str, path: str) -> str:
    # Contents can dereference symlinks. Inspect the actual Git tree instead.
    commit = api("git/commits/" + oid(revision))
    require(commit["sha"] == revision)
    sha = oid(commit["tree"]["sha"])
    for name, mode in zip(path.split("/"), ("040000", "040000", "100644"), strict=True):
        tree = api("git/trees/" + sha)
        require(tree["sha"] == sha and tree["truncated"] is False)
        (item,) = [node for node in tree["tree"] if node["path"] == name]
        require(item["mode"] == mode)
        sha = oid(item["sha"])
    return sha


def check_run(api: API, repo: list[Any], change: Doc, check: Doc, *, capture: bool) -> Doc:
    event = check["event"]
    push = event == "push"
    target = event == "pull_request_target"
    require(push or target or event == "pull_request")
    run_id = number(check["run"])
    path = f"actions/runs/{run_id}"
    run = api(path)
    require(
        number(run["id"]) == run_id
        and number(run["run_attempt"]) == number(check["attempt"])
        and run["event"] == event
        and run["head_sha"] == (change["commit"] if push else change["head"])
        and (not push or run["head_branch"] == "main")
        and identity(run["repository"]) == identity(run["head_repository"]) == repo
        and run["status"] == "completed"
        and run["conclusion"] == "success"
        and run["path"] == check["path"]
        and number(run["workflow_id"]) == number(check["workflow"])
        and run.get("referenced_workflows", []) == check["references"]
    )
    for ref in check["references"]:
        oid(ref["sha"])
    if not push and (capture or run["pull_requests"]):
        # GitHub can remove this association after the branch is deleted.
        (link,) = run["pull_requests"]
        require(number(link["number"]) == change["pull"])
        for side in ("head", "base"):
            require(
                link[side]["sha"] == change[side] and number(link[side]["repo"]["id"]) == repo[0]
            )
    revision = change["base"] if target else change["commit"]
    workflow = check["path"]
    require(bool(re.fullmatch(r"\.github/workflows/[\w.-]+\.ya?ml", workflow)))
    require(workflow_blob(api, revision, workflow) == oid(check["blob"]))
    ids = jobs(api, run, check["jobs"])
    latest = api(path)
    require(
        number(latest["id"]) == run_id
        and number(latest["run_attempt"]) == run["run_attempt"]
        and latest["status"] == "completed"
        and latest["conclusion"] == "success"
    )
    return {"check": check, "jobs": ids}


def review_payload(api: API, source: Doc, entry: Doc, *, capture: bool = True) -> Doc:
    """Capture before merge. The independent reviewer signs DOMAIN + encode(payload)."""
    repo = identity(source)
    pull = number(entry["pull"])
    pr = api(f"pulls/{pull}")
    require(
        number(pr["number"]) == pull
        and pr["base"]["ref"] == "main"
        and identity(pr["base"]["repo"]) == identity(pr["head"]["repo"]) == repo
    )
    base, head = (oid(pr[side]["sha"]) for side in ("base", "head"))
    commit = oid(pr["merge_commit_sha"])
    tree = merge(api, commit, base, head)
    change = dict(pull=pull, base=base, head=head, tree=tree, repository=repo)
    if capture:
        require(pr["state"] == "open" and pr["merged"] is False and not pr["draft"])
    else:
        require(
            pr["merged"] is True
            and entry["commit"] == commit
            and number(pr["merged_by"]["id"]) == number(source["owner_id"])
            and pr["merged_by"]["login"] == source["owner"]
        )
    checks = entry["checks"]
    keys = [(c["event"], number(c["workflow"])) for c in checks]
    require(len(keys) == len(set(keys)) and bool(keys))
    require(all(e in ("pull_request", "pull_request_target") for e, _ in keys))
    results = [
        check_run(api, repo, dict(change, commit=commit), c, capture=capture) for c in checks
    ]
    return dict(change, results=results)


def profile(entry: Doc) -> str:
    """Hash the full independently approved route without run-specific IDs."""
    checks = {
        lane: [{k: v for k, v in c.items() if k not in ("run", "attempt")} for c in entry[lane]]
        for lane in ("checks", "pushes")
    }
    return hashlib.sha256(encode(checks)).hexdigest()


def history(api: API, revision: Doc, source: Doc, reviewer: Ed25519PublicKey, anchor: Doc) -> None:
    repo = identity(source)
    require(repo == [number(revision["repository_id"]), revision["repository"]])
    cursor = oid(source["accepted"])
    require(cursor == anchor["commit"] and repo == identity(anchor))
    require(number(source["owner_id"]) == number(anchor["owner_id"]))
    for entry in source["merges"]:
        require(profile(entry) in anchor["profiles"])
        payload = review_payload(api, source, entry, capture=False)
        reviewer.verify(bytes.fromhex(entry["signature"]), DOMAIN + encode(payload))
        require(payload["base"] == cursor)
        cursor = oid(entry["commit"])
        pushes = entry["pushes"]
        require(bool(pushes) and len({c["workflow"] for c in pushes}) == len(pushes))
        for check in pushes:
            require(check["event"] == "push")
            check_run(api, repo, dict(payload, commit=cursor), check, capture=False)
    require(cursor == oid(revision["commit"]))
    tip = api("commits/main")
    require(tip["sha"] == cursor and tip["commit"]["tree"]["sha"] == oid(revision["tree"]))


def verify(config: Doc, sources: Doc, website: API, records: API, anchors: Doc) -> str:
    """Enrollment is operator-controlled and hashed into the owner-signed request."""
    policy = config["admission"]
    require(policy["reviewer"] == anchors["reviewer"])
    require(policy["accepted_recovery"] == anchors["accepted_recovery"])
    require(config["installation"] == anchors["installation"])
    key = bytes.fromhex(policy["reviewer"])
    require(key not in (bytes.fromhex(config["owner_key"]), bytes.fromhex(config["issuer_key"])))
    reviewer = Ed25519PublicKey.from_public_bytes(key)
    for role, api in (("software", website), ("data", records)):
        source = policy[role]
        require(number(source["id"]) == config["public_id" if role == "software" else "private_id"])
        history(api, sources[role], source, reviewer, anchors[role])
    software = policy["software"]
    if software["merges"]:
        require(software["merges"][-1]["pull"] == sources["review"]["pull"])
    recovery = sources["recovery"]
    require(
        [number(recovery["repository_id"]), recovery["repository"]] == identity(software)
        and [oid(recovery["commit"]), oid(recovery["tree"])] == policy["accepted_recovery"]
    )
    actual = website("git/commits/" + recovery["commit"])
    require(actual["sha"] == recovery["commit"] and actual["tree"]["sha"] == recovery["tree"])
    return hashlib.sha256(encode(policy)).hexdigest()


def admitted_controller(controller: type[Any], read_anchors: Callable[[], Doc]) -> type[Any]:
    """Bind the trusted registration controller at proposal and locked reservation."""

    class Admitted(controller):  # type: ignore[misc]
        def authorize(self, approval: Doc, key: Any) -> Doc:
            config: Doc = super().authorize(approval, key)
            # A registration allocated by the older controller cannot be resumed here.
            expected = hashlib.sha256(encode(config["admission"])).hexdigest()
            require(approval["request"]["admission"] == expected)
            return config

        def sources(self, config: Doc, authority: Doc, proof: Doc, pull: int) -> Doc:
            result: Doc = super().sources(config, authority, proof, pull)
            anchors = read_anchors()
            require(anchors["predecessor"] == authority["predecessor"])
            reviewer = bytes.fromhex(anchors["reviewer"])
            require(hashlib.sha256(reviewer).hexdigest() != authority["recovery_issuer"])
            result["admission"] = verify(config, result, self.website, self.records.api, anchors)
            return result

    return Admitted


def main() -> None:
    """Dedicated process using the installed, independently trusted registration CLI."""
    from release_documents import read

    registration: Any = importlib.import_module("split_registration")
    original = registration.Controller
    registration.Controller = admitted_controller(
        original, lambda: read(Path("/etc/genealogy/accepted-release.json"))
    )
    try:
        registration.main()
    finally:
        registration.Controller = original


if __name__ == "__main__":
    main()
