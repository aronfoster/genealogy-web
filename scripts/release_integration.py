"""Packet C revision 7. Independent verification only, never a trust initializer."""

from __future__ import annotations

import hashlib
import os
import re
import subprocess
from collections.abc import Callable
from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from release_admission import (
    API,
    DOMAIN,
    Doc,
    check_run,
    encode,
    identity,
    merge,
    number,
    oid,
    profile,
    require,
    workflow_blob,
)
from release_review import current


class ScopeReviewRequired(ValueError):
    """The integrated change exceeds the independently reviewed scope."""


@dataclass(frozen=True)
class Route:
    """Computed by the installed classifier, never read from a proposed entry."""

    original_profile: str
    integrated: Doc  # complete checks and pushes, without run IDs
    policy_sha256: str  # includes classifier, dependency pins and equivalence rules
    within_scope: bool
    # Integrated PR check index -> equivalent main push index. Never infer from job names.
    equivalents: dict[int, int]


def digest(value: Doc) -> str:
    return hashlib.sha256(encode(value)).hexdigest()


def check_route(route: Route) -> None:
    """Refuse an unusable matrix before merge as well as in the full history."""
    checks, pushes = route.integrated["checks"], route.integrated["pushes"]
    require(bool(checks) and bool(pushes))
    require(all(c["event"] in ("pull_request", "pull_request_target") for c in checks))
    require(all(c["event"] == "push" for c in pushes))
    require(len({number(c["workflow"]) for c in pushes}) == len(pushes))
    for check, push in route.equivalents.items():
        require(type(check) is int and 0 <= check < len(checks))
        require(type(push) is int and 0 <= push < len(pushes))


def replay(
    objects: Path,
    base: str,
    head: str,
    parent: str,
    commit: str,
    *,
    original_trees: dict[str, Doc] | None = None,
    paths: list[str] | None = None,
    names: set[str] | None = None,
) -> tuple[str, str]:
    """Use only objects from a trusted complete mirror. Ignore its refs, config and grafts."""
    with TemporaryDirectory() as scratch:
        env = dict(
            PATH=os.environ["PATH"],
            HOME=scratch,
            GIT_CONFIG_NOSYSTEM="1",
            GIT_NO_REPLACE_OBJECTS="1",
            GIT_ATTR_NOSYSTEM="1",
        )

        def git(*args: str) -> str:
            raw = subprocess.check_output(
                ["git", *args],
                cwd=scratch,
                env=env,
                timeout=120,
                stderr=subprocess.DEVNULL,
            )
            # Universal newline conversion would alias distinct Git path names.
            return raw.decode("utf-8", errors="surrogateescape").rstrip("\n")

        git("init", "--bare", "--template=", "-q")
        path = str(objects.resolve(strict=True))
        require(os.pathsep not in path)
        env["GIT_ALTERNATE_OBJECT_DIRECTORIES"] = path
        tree, first, second = git("show", "-s", "--format=%T %P", oid(commit)).split()
        require((first, second) == (oid(parent), oid(head)) and parent != head)
        # Nonzero exit (including a conflict with a plausible output tree) always stops.
        original = oid(git("merge-tree", "--write-tree", oid(base), head))
        actual = (
            original if parent == base else oid(git("merge-tree", "--write-tree", parent, head))
        )
        require(actual == tree)
        if paths is not None:
            # Compare full old/new blob IDs, modes and both rename endpoints.
            # The reconstructed original tree may exist only in this scratch repo.
            def delta(start: str, end: str) -> list[str]:
                return git(
                    "diff-tree", "--raw", "-r", "-z", "--no-renames", "--no-abbrev", start, end
                ).split("\0")[:-1]

            rows = delta(base, original)
            require(rows == delta(parent, actual))
            for metadata, name in zip(rows[::2], rows[1::2], strict=True):
                old, new, *_ = metadata.removeprefix(":").split()
                require({old, new} <= {"000000", "100644", "100755"})
                name.encode("utf-8", errors="strict")
                paths.append(name)
        if names is not None:
            # Files and directories on either side of the reviewed and actual merges.
            for side in (base, original, parent, actual):
                names.update(git("ls-tree", "-r", "-t", "-z", "--name-only", side).split("\0")[:-1])
        if original_trees is not None:
            # The test commit and even its tree may have disappeared from GitHub.
            # Preserve Git's modes and names for the same workflow_blob walk.
            for suffix in ("", ":.github", ":.github/workflows"):
                sha = oid(git("rev-parse", original + suffix))
                nodes = []
                for row in git("ls-tree", "-z", sha).split("\0")[:-1]:
                    metadata, name = row.split("\t", 1)
                    mode, _, child = metadata.split()
                    nodes.append(dict(mode=mode, path=name, sha=oid(child)))
                original_trees["git/trees/" + sha] = dict(sha=sha, truncated=False, tree=nodes)
        return original, actual


def verify_change(
    api: API,
    source: Doc,
    entry: Doc,
    key: Ed25519PublicKey,
    prefix: list[str],
    objects: Path,
    *,
    preview: bool = False,
    paths: list[str] | None = None,
    names: set[str] | None = None,
) -> Doc:
    signed = entry["original"]
    key.verify(bytes.fromhex(entry["signature"]), DOMAIN + encode(signed))
    pull, repo = number(entry["pull"]), identity(source)
    pr = api(f"pulls/{pull}")
    head, base = oid(signed["head"]), oid(signed["base"])
    commit, parent = oid(entry["commit"]), prefix[-1]
    require(
        number(pr["number"]) == pull == number(signed["pull"])
        and pr["base"]["ref"] == "main"
        and pr["base"]["sha"] in (base, parent)
        and identity(pr["base"]["repo"]) == identity(pr["head"]["repo"]) == repo
        and pr["head"]["sha"] == head
        and pr["merge_commit_sha"] == commit
        and base in prefix
    )
    if preview:
        # Replay and the GitHub commit below must both prove the current first parent.
        require(pr["state"] == "open" and pr["draft"] is False and pr["merged"] is False)
    else:
        require(
            pr["merged"] is True
            and number(pr["merged_by"]["id"]) == number(source["owner_id"])
            and pr["merged_by"]["login"] == source["owner"]
        )
    local: dict[str, Doc] = {}
    needs_tree = any(c["event"] == "pull_request" for c in entry["checks"])
    tested, tree = replay(
        objects,
        base,
        head,
        parent,
        commit,
        original_trees=local if needs_tree else None,
        paths=paths,
        names=names,
    )
    require(merge(api, commit, parent, head) == tree)
    original = dict(pull=pull, repository=repo, base=base, head=head, tree=tested)
    checks = entry["checks"]
    require(
        bool(checks) and len({(c["event"], number(c["workflow"])) for c in checks}) == len(checks)
    )
    require(all(c["event"] in ("pull_request", "pull_request_target") for c in checks))

    # v1 signed the test tree, not the ephemeral test commit. Resolve workflow blobs
    # from a synthetic root pointing at that exact tree, even after GitHub drops the ref.
    def original_api(path: str) -> Doc:
        if path == "git/commits/" + tested:
            return dict(sha=tested, tree=dict(sha=tested))
        return local[path] if path in local else api(path)

    results = [
        check_run(
            original_api if c["event"] == "pull_request" else api,
            repo,
            dict(original, commit=tested),
            c,
            capture=preview,
            replayed_parent=parent,
        )
        for c in checks
    ]
    require(encode(signed) == encode(dict(original, results=results)))
    return dict(
        original=signed,
        signature=entry["signature"],
        parent=parent,
        intervening=prefix[prefix.index(base) + 1 :],
        commit=commit,
        tree=tree,
    )


def run_checks(target: Doc, checks: list[str], execute: Callable[[Doc], Doc]) -> list[Doc]:
    """Invoke the independent executor for exact inputs. No receipt from the candidate."""
    require(len(checks) == len(set(checks)))
    receipts = []
    for check in checks:
        require(bool(re.fullmatch("[0-9a-f]{64}", check)))
        request = dict(target, check=check)
        receipt = execute(deepcopy(request))
        require(
            encode(receipt["request"]) == encode(request) and receipt["conclusion"] == "success"
        )
        number(receipt["attempt"])
        number(receipt["run"])
        receipts.append(receipt)
    return receipts


def history_plan(
    api: API,
    revision: Doc,
    source: Doc,
    reviewer: Ed25519PublicKey,
    anchor: Doc,
    objects: Path,
    classify: Callable[[Doc], Route],
    *,
    inspect_paths: bool = False,
    retained: tuple[str, ...] = (),
) -> Doc:
    """Verify a complete source without dispatching work from the read-only reviewer."""
    repo = identity(source)
    require(repo == identity(anchor) == [number(revision["repository_id"]), revision["repository"]])
    require(number(source["owner_id"]) == number(anchor["owner_id"]))
    require(oid(source["accepted"]) == anchor["commit"])
    policy = anchor.get("policy_sha256")
    require(isinstance(policy, str) and bool(re.fullmatch("[0-9a-f]{64}", policy)))
    prefix = [*retained, source["accepted"]]
    require(len(prefix) == len(set(prefix)))
    final = dict(
        policy=policy, repository=repo, commit=oid(revision["commit"]), tree=oid(revision["tree"])
    )

    def check_tip() -> None:
        tip = api("commits/main")
        require(tip["sha"] == final["commit"] and tip["commit"]["tree"]["sha"] == final["tree"])

    check_tip()
    decisions: list[Doc] = []
    pending: list[list[str]] = []
    for entry in source["merges"]:
        paths: list[str] | None = [] if inspect_paths else None
        change = verify_change(api, source, entry, reviewer, prefix, objects, paths=paths)
        if paths is not None:
            change["paths"] = paths
        route = classify(deepcopy(change))
        if route.within_scope is not True:
            raise ScopeReviewRequired("review affected change")
        require(route.policy_sha256 == policy)
        check_route(route)
        integrated = route.integrated
        require(
            route.original_profile in anchor["profiles"]
            and profile(integrated) in anchor["profiles"]
        )
        # The push route can legitimately change when the classifier sees the real parent.
        require(
            profile(dict(checks=entry["checks"], pushes=entry["original_pushes"]))
            == route.original_profile
        )
        pushes = entry["pushes"]
        require(bool(pushes) and len({number(c["workflow"]) for c in pushes}) == len(pushes))
        require(profile(dict(checks=integrated["checks"], pushes=pushes)) == profile(integrated))
        actual = dict(
            change["original"], base=change["parent"], commit=change["commit"], tree=change["tree"]
        )
        verified = []
        for check in pushes:
            require(check["event"] == "push")
            verified.append(check_run(api, repo, actual, check, capture=False))
        for check in entry["checks"] + pushes:
            current(api, check, entry["original"], anchor)
        required = integrated["checks"]
        missing = []
        for i, check in enumerate(required):
            revision_sha = (
                change["parent"] if check["event"] == "pull_request_target" else change["commit"]
            )
            require(bool(re.fullmatch(r"\.github/workflows/[\w.-]+\.ya?ml", check["path"])))
            require(workflow_blob(api, revision_sha, check["path"]) == oid(check["blob"]))
            if i not in route.equivalents and (
                change["intervening"] or profile(integrated) != route.original_profile
            ):
                missing.append(digest(check))
        target = dict(
            repository=repo,
            commit=change["commit"],
            tree=change["tree"],
            parent=change["parent"],
            policy=route.policy_sha256,
            profile=profile(integrated),
        )
        decisions.append(
            dict(
                change=change,
                target=target,
                original_profile=route.original_profile,
                pushes=verified,
                equivalents=[[i, j] for i, j in sorted(route.equivalents.items())],
            )
        )
        pending.append(missing)
        prefix.append(change["commit"])
    require(prefix[-1] == oid(revision["commit"]))
    if decisions:
        require(decisions[-1]["change"]["tree"] == final["tree"])
    check_tip()
    return dict(
        policy=policy, accepted=source["accepted"], merges=decisions, pending=pending, target=final
    )


def recheck(api: API, source: Doc, final: Doc, anchor: Doc) -> None:
    for entry in source["merges"]:
        for check in entry["checks"] + entry["pushes"]:
            current(api, check, entry["original"], anchor)
    tip = api("commits/main")
    require(tip["sha"] == final["commit"] and tip["commit"]["tree"]["sha"] == final["tree"])


def execute_plan(plan: Doc, execute: Callable[[Doc], Doc], required_final: list[str]) -> Doc:
    require(bool(required_final))
    decisions, pending = plan["merges"], plan["pending"]
    for decision, missing in zip(decisions, pending, strict=True):
        decision["integration"] = run_checks(decision["target"], missing, execute)
    results = run_checks(plan["target"], required_final, execute)
    return dict(policy=plan["policy"], accepted=plan["accepted"], merges=decisions, final=results)


def integrated_history(
    api: API,
    revision: Doc,
    source: Doc,
    reviewer: Ed25519PublicKey,
    anchor: Doc,
    objects: Path,
    classify: Callable[[Doc], Route],
    execute: Callable[[Doc], Doc],
    final_checks: Callable[[Doc], list[str]],
) -> Doc:
    """Recompute the decision under trusted policy. Bind returned evidence before signing."""
    plan = history_plan(api, revision, source, reviewer, anchor, objects, classify)
    decision = execute_plan(plan, execute, final_checks(deepcopy(plan["target"])))
    recheck(api, source, plan["target"], anchor)
    return decision
