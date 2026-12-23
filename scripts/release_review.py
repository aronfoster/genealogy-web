"""Read-only, off-host reviewer handoff. No signing keys or register writes."""

from __future__ import annotations

import argparse
import json
import re
import subprocess
from pathlib import Path

import release_admission as admission
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from operation_files import Stop
from operator_settings import absolute_path
from release_admission import API, DOMAIN, Doc, encode, number, oid, require
from release_documents import read


def github(repo: str) -> API:
    require(bool(re.fullmatch(r"[\w-]+/[\w-]+", repo, re.ASCII)))

    def get(path: str) -> Doc:
        raw = subprocess.check_output(
            ["gh", "api", "--hostname", "github.com", "--method", "GET", f"repos/{repo}/{path}"],
            stderr=subprocess.DEVNULL,
            timeout=60,
        )
        result: Doc = json.loads(raw)
        return result

    return get


def notice(api: API, run: Doc) -> bool:
    if (
        run["event"] == "push"
        or run["display_title"] != "Metadata only (no validation)"
        or run["status"] != "completed"
        or run["conclusion"] not in ("success", "skipped")
    ):
        return False
    jobs = api(
        f"actions/runs/{number(run['id'])}/attempts/{number(run['run_attempt'])}/jobs?per_page=100"
    )
    return number(jobs["total_count"]) == len(jobs["jobs"]) and all(
        j["status"] == "completed" and j["conclusion"] == "skipped" for j in jobs["jobs"]
    )


def current(api: API, check: Doc) -> None:
    """Reject a superseding run as well as a new attempt of the selected run."""
    require(check["event"] in ("push", "pull_request", "pull_request_target"))
    run = api(f"actions/runs/{number(check['run'])}")
    require(
        run["id"] == check["run"]
        and run["run_attempt"] == check["attempt"]
        and run["status"] == "completed"
        and run["conclusion"] == "success"
    )
    path = (
        f"actions/workflows/{number(check['workflow'])}/runs?"
        f"event={check['event']}&head_sha={oid(run['head_sha'])}&per_page=100"
    )
    batch = api(path)
    runs = batch["workflow_runs"]
    require(number(batch["total_count"]) == len(runs))
    require(any(r["id"] == run["id"] and r["run_attempt"] == check["attempt"] for r in runs))
    for other in runs:
        if number(other["run_number"]) > number(run["run_number"]):
            require(notice(api, other))


def review(api: API, register: Doc, role: str, request: Doc, mode: str) -> Doc:
    from release_integration import recheck
    from release_qualification import Qualification

    anchor = register[role]
    key = Ed25519PublicKey.from_public_bytes(bytes.fromhex(register["reviewer"]))
    source, entry = request["source"], request["entry"]
    require(bool(entry["pushes"]) and all(c["event"] == "push" for c in entry["pushes"]))
    if mode != "after":
        require(mode in ("prepare", "before") and "commit" not in entry)
        require(admission.profile(entry) in anchor["profiles"])
    tip = api("commits/main")
    revision = dict(
        repository_id=anchor["id"],
        repository=anchor["full_name"],
        commit=tip["sha"],
        tree=tip["commit"]["tree"]["sha"],
    )
    result: Doc = {"mode": mode, "pull": number(entry["pull"]), "main": tip["sha"]}
    if mode == "after":
        require(entry["commit"] == tip["sha"])
        source = dict(source, merges=[*source["merges"], entry])
    classifier = Qualification(anchor)
    plan = classifier.plan(api, revision, source, key)
    if mode == "after":
        payload = entry["original"]
        result["pending_integration"] = sum(map(len, plan["pending"]))
    elif mode == "before":
        # Keep the reviewed tree and signature and check the open PR's current test merge.
        payload = classifier.preview(api, source, entry, key, request["test_merge"])
    else:
        payload = admission.review_payload(api, source, entry)
        require(payload["base"] == tip["sha"])
        message = DOMAIN + encode(payload)
        result.update(unsigned=True, payload=payload, message_hex=message.hex())
    require(all(payload[k] == oid(request[k]) for k in ("base", "head", "tree")))
    recheck(api, source, plan["target"])
    if mode != "after":
        for check in entry["checks"]:
            current(api, check)
        pr = api(f"pulls/{entry['pull']}")
        require(
            number(pr["number"]) == entry["pull"]
            and pr["base"]["ref"] == "main"
            and admission.identity(pr["base"]["repo"]) == admission.identity(anchor)
            and admission.identity(pr["head"]["repo"]) == admission.identity(anchor)
            and pr["state"] == "open"
            and pr["merged"] is False
            and pr["draft"] is False
            and pr["head"]["sha"] == payload["head"]
            and pr["base"]["sha"] == tip["sha"]
            and pr["merge_commit_sha"] == oid(request["test_merge"])
        )
        if mode == "prepare":
            require(
                admission.merge(api, request["test_merge"], tip["sha"], payload["head"])
                == payload["tree"]
            )
    require(api("commits/main")["sha"] == tip["sha"])
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("prepare", "before", "after"))
    parser.add_argument("role", choices=("software", "data"))
    parser.add_argument("request", type=Path)
    parser.add_argument("--register", required=True, help="Trusted absolute register path")
    args = parser.parse_args()
    try:
        register_path = absolute_path(args.register)
        register = read(register_path)
        api = github(register[args.role]["full_name"])
        result = review(api, register, args.role, read(args.request), args.mode)
        print(encode(result).decode())
    except Stop as exc:
        parser.error(f"Release review failed: {exc}")
    except Exception:
        parser.error("Release review failed")


if __name__ == "__main__":
    main()
