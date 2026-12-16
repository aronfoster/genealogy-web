"""Protected host half of resume_asset_delivery. Invoked over authenticated stdin."""

import hashlib
import json
import os
import re
import socket
import stat
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path("/srv/genealogy")
BASE = Path("/etc/genealogy/operator")
ASSETS = Path("/srv/genealogy-assets")
phase = "host"


def require(ok):
    if not ok:
        raise ValueError("host check failed")


def isolation(q):
    from google.auth.compute_engine import Credentials
    from google.auth.transport.requests import AuthorizedSession

    # Test the attached identity's permissions without fetching any object as that identity.
    with AuthorizedSession(Credentials()) as session:
        session.trust_env = False
        rights = [
            "storage.buckets.get",
            "storage.buckets.setIamPolicy",
            "storage.objects.get",
            "storage.objects.list",
            "storage.objects.delete",
            "storage.objects.create",
        ]
        result = session.get(
            "https://storage.googleapis.com/storage/v1/b/" + q["bucket"] + "/iam/testPermissions",
            params={"permissions": rights},
            timeout=20,
            allow_redirects=False,
        )
        require(result.status_code == 200 and result.json().get("permissions", []) == [])
        require(session.credentials.service_account_email == q["runtime_sa"])
        rights = [
            "iam.serviceAccounts." + item
            for item in (
                "actAs",
                "getAccessToken",
                "signBlob",
                "signJwt",
                "setIamPolicy",
                "implicitDelegation",
            )
        ]
        rights.append("iam.serviceAccountKeys.create")
        result = session.post(
            "https://iam.googleapis.com/v1/projects/"
            + q["project"]
            + "/serviceAccounts/"
            + q["reader"]
            + ":testIamPermissions",
            json={"permissions": rights},
            timeout=20,
            allow_redirects=False,
        )
        require(result.status_code == 200 and result.json().get("permissions", []) == [])


def receive(q, assets, private_read):
    global phase
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    def read(path):
        return json.loads(private_read(path))

    def publish(path, value):
        if not os.path.lexists(path):
            fd, name = tempfile.mkstemp(dir=BASE)
            try:
                with os.fdopen(fd, "wb") as stream:
                    stream.write(json.dumps(value, sort_keys=True).encode() + b"\n")
                    stream.flush()
                    os.fsync(stream.fileno())
                assets.install_no_replace(name, path)
            finally:
                Path(name).unlink(missing_ok=True)
        require(read(path) == value)
        assets.sync_directory(BASE)

    phase = "certificate"
    require(re.fullmatch(r"\.[a-zA-Z0-9_-]+\.json", q["staged"]))
    staged = BASE / q["staged"]
    key = BASE / "asset-reader-key.json"
    config = BASE / "asset-source.json"
    pin = BASE / "asset-reader-pin.json"
    for p in (staged, key, config, pin):
        if os.path.lexists(p):
            require(stat.S_ISREG(p.lstat().st_mode))
    source = dict(q["source"], credentials_file=str(key))
    identity = {k: q[k] for k in ("reader", "uid", "kid", "fingerprint", "source")}
    if staged.exists():
        pair = read(staged)
        require(pair["uid"] == q["uid"])
        cert = x509.load_pem_x509_certificate(pair["certificate"].encode("ascii"))
        require(cert.fingerprint(hashes.SHA256()).hex() == q["fingerprint"])
        secret = pair["private_key"]
        require(isinstance(cert.public_key(), rsa.RSAPublicKey))
        public = cert.public_key().public_numbers()
        require(public.e == 65537)
        identity["modulus"] = str(public.n)
    else:
        require(q["bound"] and pin.exists() and config.exists() and key.exists())
        secret = read(key)["private_key"]
        identity["modulus"] = read(pin)["modulus"]
    private = serialization.load_pem_private_key(secret.encode("ascii"), password=None)
    require(isinstance(private, rsa.RSAPrivateKey) and private.key_size == 2048)
    require(
        private.public_key().public_numbers()
        == rsa.RSAPublicNumbers(65537, int(identity["modulus"]))
    )
    credential = dict(
        type="service_account",
        project_id=q["project"],
        private_key_id=q["kid"],
        private_key=secret,
        client_email=q["reader"],
        client_id=q["uid"],
        token_uri="https://oauth2.googleapis.com/token",
    )
    phase = "binding"
    if key.exists() or config.exists():
        require(q["bound"] and pin.exists() and read(key) == credential)
    if config.exists():
        require(read(config) == source)
    if q["action"] == "prepare":
        # An interrupted pre-grant check may have pinned this exact pair already.
        # A credential on disk, however, means an absent grant may be a revocation.
        require(q["bound"] or q["allow_grant"])
        publish(pin, identity)
        return
    require(q["action"] == "install" and q["bound"] and read(pin) == identity)
    phase = "credential"
    publish(key, credential)
    phase = "download"
    for delay in (0, 3, 7, 15, 30, 60, 90):
        time.sleep(delay)
        try:
            with tempfile.TemporaryFile(dir=BASE) as stream:
                generation = assets.GCS(source).fetch(q["probe"], stream)
        except assets.Stop as exc:
            if not str(exc).startswith(
                ("Private asset permission denied", "Private asset authentication failed")
            ):
                raise
            continue
        require(generation == q["probe"]["generation"])
        break
    else:
        raise ValueError("access did not propagate")
    phase = "source"
    publish(config, source)
    require(assets.source_config(config) == source)
    staged.unlink(missing_ok=True)
    assets.sync_directory(BASE)


def audit(assets, checkout, expected):
    report = assets.audit(checkout / "corpus", ASSETS)
    require(report["status"] == "completed" and report["verified"] == expected)


def run(q):
    global phase
    os.umask(0o077)
    require(os.geteuid() == 0 and socket.gethostname().split(".")[0] == q["instance"])
    require(re.fullmatch("[0-9a-f]{40}", q["runtime_commit"]))
    checkout = ROOT / "releases" / q["runtime_commit"] / "checkout"
    provisioning = BASE / "provision"
    for path in (BASE, provisioning, ROOT, checkout, checkout / "scripts"):
        st = path.lstat()
        require(
            path.resolve(strict=True) == path
            and stat.S_ISDIR(st.st_mode)
            and st.st_uid == 0
            and not st.st_mode & 0o022
        )
    require(stat.S_IMODE(BASE.stat().st_mode) == 0o700)
    script = checkout / "scripts/private_assets.py"
    require(script.resolve(strict=True) == script)
    raw = script.read_bytes()
    require(
        hashlib.sha1(b"blob " + str(len(raw)).encode() + b"\0" + raw).hexdigest() == q["adapter"]
    )
    sys.path.insert(0, str(checkout / "scripts"))
    import private_assets
    from provisioning.core import locked, private_read

    with locked(provisioning / "operation.lock"), locked(ROOT / "deploy.lock"):
        phase = "release"
        active = json.loads(private_read(BASE / "config.json"))
        fields = (
            "project",
            "zone",
            "instance",
            "domain",
            "runtime_sa",
            "runtime_commit",
            "corpus_commit",
            "build_year",
        )
        require(all(active[k] == q[k] for k in fields))
        require((ROOT / "current").resolve(strict=True) == checkout.parent)
        release = json.loads((checkout.parent / "release.json").read_bytes())
        require(all(release[k] == q[k] for k in ("runtime_commit", "corpus_commit")))
        state = provisioning / "updates"
        require(
            not any(
                os.path.lexists(state / f"split-{k}.json")
                for k in ("pending", "installation", "receipt")
            )
        )
        if os.path.lexists(state / "pending.json"):
            pending = json.loads(private_read(state / "pending.json"))
            require(pending["phase"] == "completed" and pending.get("config", active) == active)
        op = json.loads((ROOT / "operation.json").read_bytes())
        require(
            op["runtime_commit"] == q["runtime_commit"]
            and op["phase"] == "locally_ready_live_acceptance_pending"
        )
        phase = "isolation"
        isolation(q)
        phase = "inventory"
        audit(private_assets, checkout, q["installed"])
        receive(q, private_assets, private_read)


if __name__ == "__main__":
    try:
        job = json.load(sys.stdin)
        run(job)
        print(json.dumps({"ok": job["action"]}))
    except Exception:
        print(json.dumps({"stop": phase}))
        sys.exit(1)
