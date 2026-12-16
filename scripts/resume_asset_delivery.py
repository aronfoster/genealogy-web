"""Finish an existing, certificate-backed archive setup from an operator workstation."""

import argparse
import base64
import hashlib
import json
import os
import re
import shlex
import ssl
import stat
import subprocess
import time
from datetime import datetime, timedelta, timezone
from http.client import HTTPSConnection
from pathlib import Path

IAM = "iam.googleapis.com"
STORAGE = "storage.googleapis.com"
RESOURCE = "cloudresourcemanager.googleapis.com"
COMPUTE = "compute.googleapis.com"


class Stop(Exception):
    pass


def check(ok, reason):
    if not ok:
        raise Stop(reason)


def protected(path):
    info = path.lstat()
    check(
        path.absolute() == path.resolve(strict=True)
        and stat.S_ISREG(info.st_mode)
        and stat.S_IMODE(info.st_mode) == 0o600
        and info.st_uid == os.geteuid()
        and info.st_nlink == 1
        and info.st_size < 2_000_000,
        "Unsafe operator input",
    )
    return json.loads(path.read_bytes())


def gcloud(*args):
    return subprocess.check_output(
        ["gcloud", "--quiet", *args],
        env=dict(os.environ, CLOUDSDK_CORE_LOG_HTTP="false"),
        stderr=subprocess.PIPE,
        stdin=subprocess.DEVNULL,
        timeout=60,
        text=True,
    ).strip()


def request(token, host, path, *, method="GET", data=None, allow_missing=False):
    conn = HTTPSConnection(host, timeout=35)
    try:
        headers = {"Authorization": "Bearer " + token, "Content-Type": "application/json"}
        conn.request(method, path, None if data is None else json.dumps(data), headers)
        response = conn.getresponse()
        if allow_missing and response.status == 404:
            return None
        check(response.status == 200, f"{host} {method} returned HTTP {response.status}")
        result = json.loads(response.read(3_000_000))
        check(isinstance(result, dict), "Invalid API response")
        return result
    finally:
        conn.close()


def inventory(bucket, project, objects, batch, expected):
    check(objects.get("items") and not objects.get("nextPageToken"), "Empty or paginated archive")
    prefix = objects["items"][0]["name"].rsplit("/sha256/", 1)[0]
    check(re.fullmatch(r"[A-Za-z0-9_-]+(?:/[A-Za-z0-9_-]+)*", prefix), "Invalid object prefix")
    source = dict(version=1, project=project, bucket=bucket, prefix=prefix)
    canonical = json.dumps(source, sort_keys=True, separators=(",", ":")) + "\n"
    check(
        batch["status"] == "completed"
        and batch["source_config_sha256"] == hashlib.sha256(canonical.encode()).hexdigest(),
        "Intake source changed",
    )
    rows = batch["assets"]
    sizes = sorted((r["sha256"], r["byte_size"]) for r in rows)
    digest = hashlib.sha256(json.dumps(sizes, separators=(",", ":")).encode()).hexdigest()
    check(digest == expected, "Intake differs from approved hashes and sizes")
    check(
        all(
            r["status"] == "completed"
            and re.fullmatch("[0-9a-f]{64}", r["sha256"])
            and re.fullmatch("[1-9][0-9]*", r["generation"])
            for r in rows
        ),
        "Incomplete object receipt",
    )
    want = sorted(
        (prefix + "/sha256/" + r["sha256"], r["byte_size"], r["generation"]) for r in rows
    )
    got = sorted((r["name"], int(r["size"]), r["generation"]) for r in objects["items"])
    check(want == got, "Object inventory or generations changed")
    smallest = min(rows, key=lambda r: r["byte_size"])
    return source, {k: smallest[k] for k in ("sha256", "generation", "byte_size")}


def stable_key(get, account, uid, number, prior=None):
    """Only absence is retryable. Remember the first ID even if its GET returns 404."""
    kid = prior[0] if prior else None
    consecutive = 0
    for delay in (0, 1, 2, 4, 8, 16, 30, 30):
        time.sleep(delay)
        listing = get(IAM, account + "/keys?keyTypes=USER_MANAGED")
        keys = listing.get("keys", [])
        check(isinstance(keys, list) and not listing.get("nextPageToken"), "Incomplete key list")
        if not keys:
            consecutive = 0
            continue
        check(len(keys) == 1, "Multiple user keys")
        key = keys[0]
        current = key["name"].split("/")[-1]
        check(re.fullmatch("[0-9a-f]{40}", current) and kid in (None, current), "Key ID mismatch")
        kid = current
        # API URLs start with /v1/. Returned resource names start with projects/.
        resource, email = account.removeprefix("/v1/").split("/serviceAccounts/")
        names = {
            f"{project}/serviceAccounts/{who}/keys/{kid}"
            for project in (resource, "projects/" + number)
            for who in (email, uid)
        }
        check(
            key["name"] in names
            and key.get("disabled", False) is False
            and key["keyAlgorithm"] == "KEY_ALG_RSA_2048"
            and key["keyOrigin"] == "USER_PROVIDED"
            and key["keyType"] == "USER_MANAGED",
            "Unexpected key owner, type or status",
        )
        expiry = datetime.fromisoformat(key["validBeforeTime"])
        start = datetime.fromisoformat(key["validAfterTime"])
        now = datetime.now(timezone.utc)
        check(start <= now and expiry > now + timedelta(hours=1), "Key inactive or expiring")
        obj = get(
            IAM, account + "/keys/" + kid + "?publicKeyType=TYPE_X509_PEM_FILE", allow_missing=True
        )
        if obj is None:
            consecutive = 0
            continue
        check(
            obj["name"] in names
            and obj.get("disabled", False) is False
            and all(obj.get(k) == key[k] for k in ("keyAlgorithm", "keyOrigin", "keyType"))
            and datetime.fromisoformat(obj["validAfterTime"]) == start
            and datetime.fromisoformat(obj["validBeforeTime"]) == expiry,
            "Key lookup mismatch",
        )
        pem = base64.b64decode(obj["publicKeyData"], validate=True).decode("ascii")
        fingerprint = hashlib.sha256(ssl.PEM_cert_to_DER_cert(pem)).hexdigest()
        sample = kid, fingerprint, expiry, start
        check(prior is None or sample == prior, "Certificate or expiry mismatch")
        prior = sample
        consecutive += 1
        if consecutive == 2:
            return sample
    raise Stop("No stable key listing and certificate. No key created or replaced")


def isolation(api, project, runtime, member, role):
    info = api(RESOURCE, project)
    check(
        info["lifecycleState"] == "ACTIVE" and project == "/v1/projects/" + info["projectId"],
        "Unexpected project",
    )
    parent = info.get("parent")
    path = project
    for _ in range(12):
        policy = api(
            RESOURCE,
            path + ":getIamPolicy",
            method="POST",
            data={"options": {"requestedPolicyVersion": 3}},
        )
        check(policy.get("etag"), "Missing project policy version")
        for binding in policy.get("bindings", []):
            for who in binding["members"]:
                check(
                    who != member
                    and binding["role"] != role
                    and who.startswith(("user:", "serviceAccount:", "deleted:")),
                    "Unexpected project or inherited access",
                )
                if who == "serviceAccount:" + runtime:
                    check(
                        binding["role"]
                        in {
                            "roles/logging.logWriter",
                            "roles/monitoring.metricWriter",
                            "roles/serviceusage.serviceUsageConsumer",
                            "roles/cloudtrace.agent",
                        },
                        "Unexpected website role",
                    )
        if not parent:
            return str(info["projectNumber"])
        if isinstance(parent, dict):
            parent = parent["type"] + "s/" + parent["id"]
        check(re.fullmatch("(folders|organizations)/[0-9]+", parent), "Unknown project parent")
        path = "/v3/" + parent
        parent = None if parent.startswith("organizations/") else api(RESOURCE, path)["parent"]
    raise Stop("Project hierarchy too deep")


def policy(api, path, role, member, owners):
    doc = api(STORAGE, path + "/iam?optionsRequestedPolicyVersion=3")
    check(doc.get("etag"), "Missing bucket policy version")
    found = False
    owner_roles = set()
    for binding in doc["bindings"]:
        check("condition" not in binding, "Conditional archive policy")
        if binding["role"] == role:
            check(not found and binding["members"] == [member], "Unexpected reader access")
            found = True
        else:
            check(
                len(binding["members"]) == 1
                and binding["members"][0] in owners
                and binding["role"] not in owner_roles,
                "Unexpected bucket access",
            )
            owner_roles.add(binding["role"])
    check(
        owner_roles == {"roles/storage.legacyBucketOwner", "roles/storage.legacyObjectOwner"},
        "Project owner grants differ",
    )
    return doc, found


def host(code, q, action):
    python = "/srv/genealogy/releases/" + q["runtime_commit"] + "/checkout/.venv/bin/python"
    command = shlex.join(["sudo", "-n", "-H", python, "-I", "-B", "-c", code])
    result = subprocess.run(
        [
            "gcloud",
            "compute",
            "ssh",
            q["instance"],
            "--project=" + q["project"],
            "--zone=" + q["zone"],
            "--quiet",
            "--tunnel-through-iap",
            "--strict-host-key-checking=yes",
            "--ssh-flag=-T",
            "--ssh-flag=-oBatchMode=yes",
            "--command=" + command,
        ],
        input=json.dumps(dict(q, action=action)).encode(),
        env=dict(os.environ, CLOUDSDK_CORE_LOG_HTTP="false"),
        capture_output=True,
        timeout=600,
    )
    check(result.stdout.strip(), "No response from the protected host")
    reply = json.loads(result.stdout)
    if reply.get("stop") in {
        "host",
        "release",
        "isolation",
        "inventory",
        "certificate",
        "binding",
        "credential",
        "download",
        "source",
    }:
        raise Stop("Host stopped at " + reply["stop"])
    check(result.returncode == 0 and reply == {"ok": action}, "Host did not confirm " + action)


def resume(api, remote, q, batch, expected, grant):
    name = q["project"]
    project = "/v1/projects/" + name
    reader = "genealogy-asset-reader@" + name + ".iam.gserviceaccount.com"
    check(reader != q["runtime_sa"], "Website cannot be the reader")
    account = project + "/serviceAccounts/" + reader
    role = "projects/" + name + "/roles/genealogyAssetReader"
    member = "serviceAccount:" + reader
    bucket = "/storage/v1/b/" + q["bucket"]
    uid = api(IAM, account)["uniqueId"]
    number = str(api(RESOURCE, project)["projectNumber"])
    check(re.fullmatch("[0-9]+", uid), "Invalid account ID")

    def verify(prior):
        # Re-read the access controls after any wait for matching key observations.
        identity = stable_key(api, account, uid, number, prior)
        check(
            isolation(api, project, q["runtime_sa"], member, role) == number,
            "Project number changed",
        )
        vm = api(COMPUTE, f"/compute{project}/zones/{q['zone']}/instances/{q['instance']}")
        (attached,) = vm["serviceAccounts"]
        check(
            vm["name"] == q["instance"]
            and vm["zone"].endswith("/" + q["zone"])
            and vm["status"] == "RUNNING"
            and attached["email"] == q["runtime_sa"]
            and "https://www.googleapis.com/auth/cloud-platform" in attached["scopes"],
            "Server or attached account changed",
        )
        user = api(IAM, account)
        check(
            user["uniqueId"] == uid
            and user["email"] == reader
            and user["projectId"] == name
            and user.get("disabled", False) is False,
            "Download account changed",
        )
        direct = api(IAM, account + ":getIamPolicy?options.requestedPolicyVersion=3", method="POST")
        check(not direct.get("bindings"), "Direct account permissions")
        custom = api(IAM, "/v1/" + role)
        check(
            custom["name"] == role
            and custom["stage"] == "GA"
            and not custom.get("deleted")
            and sorted(custom["includedPermissions"])
            == ["storage.buckets.get", "storage.objects.get"],
            "Reader role must allow only bucket metadata and object reads",
        )
        b = api(STORAGE, bucket)
        access = b["iamConfiguration"]
        check(
            b["name"] == q["bucket"]
            and str(b["projectNumber"]) == number
            and access["publicAccessPrevention"] == "enforced"
            and access["uniformBucketLevelAccess"]["enabled"] is True
            and not any(
                x["action"]["type"] == "Delete" for x in b.get("lifecycle", {}).get("rule", [])
            ),
            "Archive ownership, privacy or retention changed",
        )
        folders = api(STORAGE, bucket + "/managedFolders?maxResults=1")
        check(not folders.get("items") and not folders.get("nextPageToken"), "Managed folders")
        listing = api(
            STORAGE, bucket + "/o?maxResults=1000&fields=nextPageToken,items(name,size,generation)"
        )
        source, probe = inventory(q["bucket"], name, listing, batch, expected)
        doc, bound = policy(
            api, bucket, role, member, {"projectOwner:" + x for x in (name, number)}
        )
        return identity, source, probe, doc, bound

    print("Checking existing identity, archive and protected host", flush=True)
    identity, source, probe, doc, bound = verify(None)
    check(bound or grant, "Grant absent. Explicit authorization required")
    job = dict(
        q,
        source=source,
        probe=probe,
        uid=uid,
        reader=reader,
        kid=identity[0],
        fingerprint=identity[1],
        bound=bound,
        allow_grant=grant,
    )
    remote(job, "prepare")
    if not bound:
        print("Rechecking identity and applying the single bucket grant", flush=True)
        again, current, item, latest, exists = verify(identity)
        check(
            not exists
            and latest["etag"] == doc["etag"]
            and (again, current, item) == (identity, source, probe),
            "State changed before grant",
        )
        doc["bindings"].append({"role": role, "members": [member]})
        try:
            api(STORAGE, bucket + "/iam", method="PUT", data=doc)
        except Exception:
            raise Stop(
                "Grant unconfirmed. Retry without --grant to resume installation if already bound"
            ) from None
    print("Verifying the grant and a generation-bound download", flush=True)
    for delay in (0,) if bound else (0, 2, 5, 10, 20):
        time.sleep(delay)
        after, checked, sample, observed, visible = verify(identity)
        check((after, checked, sample) == (identity, source, probe), "Source changed after grant")
        if visible:
            break
        check(observed["etag"] == doc["etag"], "Archive policy changed during verification")
    else:
        raise Stop(
            "Grant not visible. Retry without --grant to resume installation if already bound"
        )
    remote(dict(job, bound=True), "install")
    print("Download configuration verified. Rotate before", identity[2].date().isoformat())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True, type=Path)
    parser.add_argument("--receipts", required=True, type=Path)
    parser.add_argument("--inventory-sha256", required=True)
    parser.add_argument("--bucket", required=True)
    parser.add_argument("--staged-name", required=True)
    parser.add_argument("--adapter-blob", required=True)
    parser.add_argument("--installed-count", required=True, type=int)
    parser.add_argument("--receiver-sha256", required=True)
    parser.add_argument(
        "--grant", action="store_true", help="Allow adding the absent reader binding"
    )
    args = parser.parse_args()
    code = Path(__file__).with_name("asset_receiver.py").read_bytes()
    check(hashlib.sha256(code).hexdigest() == args.receiver_sha256, "Unrecognized host code")
    cfg = protected(args.config)
    q = {
        k: cfg[k]
        for k in (
            "project",
            "zone",
            "instance",
            "runtime_sa",
            "domain",
            "runtime_commit",
            "corpus_commit",
            "build_year",
        )
    }
    check(
        all(
            re.fullmatch("[a-z][a-z0-9-]{0,61}[a-z0-9]", q[k])
            for k in ("project", "zone", "instance")
        )
        and re.fullmatch("[a-z0-9][a-z0-9._-]{1,220}[a-z0-9]", args.bucket)
        and re.fullmatch(r"\.[a-zA-Z0-9_-]+\.json", args.staged_name)
        and re.fullmatch("[0-9a-f]{40}", q["runtime_commit"])
        and re.fullmatch("[0-9a-f]{40}", args.adapter_blob)
        and re.fullmatch("[0-9a-f]{64}", args.inventory_sha256),
        "Invalid operator arguments",
    )
    check(args.installed_count >= 0, "Invalid installed count")
    q.update(
        bucket=args.bucket,
        staged=args.staged_name,
        adapter=args.adapter_blob,
        installed=args.installed_count,
    )
    folder = args.config.parent / "updates"
    check(
        not any(
            os.path.lexists(folder / f"{item}.json")
            for item in ("pending", "split-installation", "split-pending", "split-receipt")
        ),
        "Pending or split update",
    )
    batches = [
        protected(p)
        for depth in range(4)
        for p in args.receipts.glob("*/" * depth + "batch.json")
        if not {".git", ".venv", "repo"}.intersection(p.relative_to(args.receipts).parts)
    ]
    check(batches and all(b == batches[0] for b in batches), "Need one unambiguous intake batch")
    operator = gcloud("auth", "list", "--filter=status:ACTIVE", "--format=value(account)")
    check("user:" + operator == cfg["operator_member"], "Unexpected active operator")
    token = gcloud("--project=" + q["project"], "auth", "print-access-token")
    check(token, "Missing operator access token")
    resume(
        lambda *a, **kw: request(token, *a, **kw),
        lambda job, action: host(code.decode("utf-8"), job, action),
        q,
        batches[0],
        args.inventory_sha256,
        args.grant,
    )


if __name__ == "__main__":
    try:
        main()
    except Stop as exc:
        raise SystemExit(str(exc)) from None
    except Exception:
        raise SystemExit(
            "Invalid input, unavailable command or provider response. Preserve staged state."
        ) from None
