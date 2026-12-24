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


def check_run(
    api: API,
    repo: list[Any],
    change: Doc,
    check: Doc,
    *,
    capture: bool,
    replayed_parent: str | None = None,
) -> Doc:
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
        # Run links can follow the PR's base. Only independent replay establishes
        # an alternative first parent; target workflows still use the signed base.
        bases = [change["base"]]
        if replayed_parent is not None:
            bases.append(replayed_parent)
        require(
            number(link["number"]) == change["pull"]
            and link["head"]["sha"] == change["head"]
            and link["base"]["ref"] == "main"
            and link["base"]["sha"] in bases
            and number(link["head"]["repo"]["id"]) == number(link["base"]["repo"]["id"]) == repo[0]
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


def verify(
    config: Doc,
    sources: Doc,
    website: API,
    records: API,
    anchors: Doc,
    authority: Doc,
    *,
    lookup: bool,
) -> Doc:
    """Enrollment is operator-controlled and hashed into the owner-signed request."""
    from release_integration import digest
    from release_qualification import qualify

    policy = config["admission"]
    require(anchors["predecessor"] == authority["predecessor"])
    require(policy["reviewer"] == anchors["reviewer"])
    require(policy["accepted_recovery"] == anchors["accepted_recovery"])
    require(config["installation"] == anchors["installation"])
    key = bytes.fromhex(policy["reviewer"])
    # Compare bytes: another spelling of the same digest must not look like another key.
    require(hashlib.sha256(key).digest() != bytes.fromhex(authority["recovery_issuer"]))
    require(key not in (bytes.fromhex(config["owner_key"]), bytes.fromhex(config["issuer_key"])))
    reviewer = Ed25519PublicKey.from_public_bytes(key)
    apis = dict(software=website, data=records)
    for role in apis:
        source = policy[role]
        require(
            number(source["id"])
            == number(config["public_id" if role == "software" else "private_id"])
        )
    software = policy["software"]
    if software["merges"]:
        require(software["merges"][-1]["pull"] == number(sources["review"]["pull"]))
    recovery = sources["recovery"]
    require(
        [number(recovery["repository_id"]), recovery["repository"]] == identity(software)
        and [oid(recovery["commit"]), oid(recovery["tree"])] == policy["accepted_recovery"]
    )
    actual = website("git/commits/" + recovery["commit"])
    require(actual["sha"] == recovery["commit"] and actual["tree"]["sha"] == recovery["tree"])
    enrollment = digest(policy)
    candidate = digest(
        dict(
            installation=config["installation"],
            enrollment=enrollment,
            authority=authority,
            sources={k: sources[k] for k in ("software", "data", "review", "recovery")},
        )
    )
    decisions = qualify(policy, sources, anchors, apis, reviewer, candidate, lookup=lookup)
    return dict(enrollment=enrollment, candidate=candidate, decisions=decisions)


def admitted_controller(controller: type[Any], read_anchors: Callable[[], Doc]) -> type[Any]:
    """Bind the trusted registration controller at proposal and locked reservation."""

    class Admitted(controller):  # type: ignore[misc]
        approved: bytes | None = None
        admission_lookup = False

        def decision(self, config: Doc, sources: Doc, authority: Doc, *, lookup: bool) -> Doc:
            anchors = read_anchors()
            snapshot = encode(anchors)
            result = verify(
                config, sources, self.website, self.records.api, anchors, authority, lookup=lookup
            )
            require(snapshot == encode(read_anchors()))
            return result

        def authorize(self, approval: Doc, key: Any) -> Doc:
            # From here this instance may only read runner evidence, even if the inherited
            # method calls sources() or authorization fails. Propose on a new instance.
            self.admission_lookup = True
            self.approved = None  # A failed authorization must not retain an earlier approval.
            config: Doc = super().authorize(approval, key)
            request = approval["request"]
            signed = encode(request["admission"])
            # Reserved retries may only use the identical, still-current evidence.
            require(
                signed == encode(self.decision(config, request, request["authority"], lookup=True))
            )
            self.approved = signed
            return config

        def sources(self, config: Doc, authority: Doc, proof: Doc, pull: int) -> Doc:
            result: Doc = super().sources(config, authority, proof, pull)
            result["admission"] = self.decision(
                config, result, authority, lookup=self.admission_lookup
            )
            if self.approved is not None:
                require(self.approved == encode(result["admission"]))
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
