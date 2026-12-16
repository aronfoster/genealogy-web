"""Only generated certificates, temporary files and simulated cloud responses."""

import base64
import hashlib
import json
import os
import stat
import sys
from contextlib import nullcontext
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import asset_receiver as receiver
import pytest
import resume_asset_delivery as setup
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa

PROJECT = "workshop-example"
NUMBER = "1234567"
UID = "7654321"
READER = f"genealogy-asset-reader@{PROJECT}.iam.gserviceaccount.com"
ROLE = f"projects/{PROJECT}/roles/genealogyAssetReader"
ACCOUNT = f"/v1/projects/{PROJECT}/serviceAccounts/{READER}"
BUCKET = "/storage/v1/b/workshop-archive"
KID = "a" * 40
Q = dict(
    project=PROJECT,
    zone="mock-a",
    instance="workshop",
    runtime_sa="site@example.invalid",
    bucket="workshop-archive",
    staged=".pair.json",
)
SOURCE = dict(project=PROJECT, bucket=Q["bucket"], version=1, prefix="incoming")
OBJECT = hashlib.sha256(b"sample").hexdigest()
EXPECTED = hashlib.sha256(f'[["{OBJECT}",6]]'.encode()).hexdigest()
BATCH = dict(
    status="completed",
    source_config_sha256=hashlib.sha256(
        (json.dumps(SOURCE, sort_keys=True, separators=(",", ":")) + "\n").encode()
    ).hexdigest(),
    assets=[dict(status="completed", generation="42", byte_size=6, sha256=OBJECT)],
)


@pytest.fixture(scope="module")
def pair():
    private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "test.invalid")])
    now = datetime.now(timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .issuer_name(name)
        .subject_name(name)
        .public_key(private.public_key())
        .serial_number(1)
        .not_valid_before(now - timedelta(minutes=1))
        .not_valid_after(now + timedelta(days=7))
        .sign(private, hashes.SHA256())
    )
    return dict(
        uid=UID,
        certificate=cert.public_bytes(serialization.Encoding.PEM).decode(),
        private_key=private.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        ).decode(),
    )


class Provider:
    def __init__(self, cert):
        self.cert = cert
        self.key = dict(
            name=f"projects/{PROJECT}/serviceAccounts/{UID}/keys/{KID}",
            keyType="USER_MANAGED",
            keyOrigin="USER_PROVIDED",
            keyAlgorithm="KEY_ALG_RSA_2048",
            validAfterTime="2020-01-01T00:00:00Z",
            validBeforeTime="2099-01-01T00:00:00Z",
        )
        self.policy = dict(
            etag="first",
            bindings=[
                dict(role="roles/storage.legacy" + r + "Owner", members=["projectOwner:" + PROJECT])
                for r in ("Bucket", "Object")
            ],
        )
        self.writes = 0
        self.reads = 0
        self.generation = "42"
        self.access = []
        self.role = ["storage.objects.get", "storage.buckets.get"]

    def __call__(self, service, path, *, method="GET", data=None, allow_missing=False):
        if method == "PUT":
            assert (service, path) == (setup.STORAGE, BUCKET + "/iam")
            assert (
                data["etag"] == self.policy["etag"]
                and data["bindings"][:-1] == self.policy["bindings"]
            )
            assert data["bindings"][-1] == dict(role=ROLE, members=["serviceAccount:" + READER])
            self.writes += 1
            self.policy = dict(data, etag="second")
            return {}
        if method == "POST":
            assert ":getIamPolicy" in path
            if service == setup.RESOURCE:
                return dict(etag="p", bindings=self.access)
            assert service == setup.IAM and path.startswith(ACCOUNT + ":") and data is None
            return {}
        assert method == "GET" and data is None
        if service == setup.RESOURCE:
            return dict(projectId=PROJECT, lifecycleState="ACTIVE", projectNumber=NUMBER)
        if service == setup.COMPUTE:
            return dict(
                name=Q["instance"],
                zone="zones/" + Q["zone"],
                status="RUNNING",
                serviceAccounts=[
                    dict(
                        email=Q["runtime_sa"],
                        scopes=["https://www.googleapis.com/auth/cloud-platform"],
                    )
                ],
            )
        if service == setup.IAM:
            if path == ACCOUNT:
                return dict(uniqueId=UID, email=READER, projectId=PROJECT)
            if path == "/v1/" + ROLE:
                return dict(name=ROLE, stage="GA", includedPermissions=self.role)
            if path == ACCOUNT + "/keys?keyTypes=USER_MANAGED":
                self.reads += 1
                return {"keys": [self.key]}
            assert (
                allow_missing
                and path == ACCOUNT + "/keys/" + KID + "?publicKeyType=TYPE_X509_PEM_FILE"
            )
            pem = self.cert if self.reads % 2 else self.cert.rstrip()
            return dict(
                self.key,
                name=f"projects/{NUMBER}/serviceAccounts/{READER}/keys/{KID}",
                publicKeyData=base64.b64encode(pem.encode()).decode(),
            )
        assert service == setup.STORAGE
        if path == BUCKET:
            return dict(
                name=Q["bucket"],
                projectNumber=NUMBER,
                iamConfiguration=dict(
                    publicAccessPrevention="enforced",
                    uniformBucketLevelAccess={"enabled": True},
                ),
            )
        if path == BUCKET + "/managedFolders?maxResults=1":
            return {}
        if path.startswith(BUCKET + "/o?"):
            return dict(
                items=[dict(name="incoming/sha256/" + OBJECT, size="6", generation=self.generation)]
            )
        assert path == BUCKET + "/iam?optionsRequestedPolicyVersion=3"
        return deepcopy(self.policy)


class Files:
    Stop = setup.Stop
    generation = "42"
    attempts = 0

    @staticmethod
    def install_no_replace(name, target):
        assert not os.path.lexists(target)
        os.rename(name, target)

    @staticmethod
    def sync_directory(path):
        assert path == receiver.BASE

    @staticmethod
    def source_config(path):
        return json.loads(path.read_bytes())

    def GCS(self, source):
        assert json.loads(Path(source["credentials_file"]).read_bytes())["client_id"] == UID
        self.attempts += 1
        if self.attempts == 1:
            raise self.Stop("Private asset permission denied")
        return self

    def fetch(self, row, stream):
        assert row["sha256"] == OBJECT
        return self.generation


@pytest.fixture
def env(monkeypatch, tmp_path, pair):
    monkeypatch.setattr(setup.time, "sleep", lambda _: None)
    monkeypatch.setattr(receiver, "BASE", tmp_path)
    stage = tmp_path / Q["staged"]
    stage.write_text(json.dumps(pair))
    stage.chmod(0o600)
    files = Files()

    def read(path):
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        return path.read_bytes()

    def remote(job, action):
        assert "private_key" not in json.dumps(job)
        receiver.receive(dict(job, action=action), files, read)

    return Provider(pair["certificate"]), remote, files


def test_grant_once_across_transient_missing_reads_and_retry(env, tmp_path):
    api, remote, files = env

    def missing(service, path, **kwargs):
        value = api(service, path, **kwargs)
        if "keys" in value and api.reads == 3:
            return {}
        if "publicKeyData" in value and api.reads == 5:
            return None
        return value

    setup.resume(missing, remote, Q, BATCH, EXPECTED, True)
    assert api.reads == 9 and files.attempts == 2
    assert not (tmp_path / Q["staged"]).exists()
    before = {p.name: p.stat().st_ino for p in tmp_path.iterdir()}
    setup.resume(api, remote, Q, BATCH, EXPECTED, False)
    assert api.writes == 1 and {p.name: p.stat().st_ino for p in tmp_path.iterdir()} == before
    api.policy["bindings"].pop()
    with pytest.raises(ValueError):
        setup.resume(api, remote, Q, BATCH, EXPECTED, True)
    assert api.writes == 1


@pytest.mark.parametrize(
    "failure",
    [
        "extra",
        "disabled",
        "certificate",
        "kid",
        "uid",
        "location",
        "generation",
        "role",
        "inherited",
        "binding",
        "absent",
        "denied",
        "etag",
    ],
)
def test_conflict_before_grant_never_writes(env, tmp_path, failure):
    api, remote, _ = env

    def change(service, path, **kwargs):
        result = api(service, path, **kwargs)
        if api.reads < 3:
            return result
        if "keys" in result:
            if failure == "absent":
                return {}
            if failure == "denied":
                raise setup.Stop("denied")
            if failure == "extra":
                result["keys"].append(api.key)
            if failure == "disabled":
                api.key["disabled"] = True
            if failure in ("uid", "location", "kid"):
                old = {"uid": UID, "location": PROJECT, "kid": KID}[failure]
                api.key["name"] = api.key["name"].replace(old, "b" * 40)
        if failure == "certificate" and "publicKeyData" in result:
            result["publicKeyData"] = base64.b64encode(
                b"-----BEGIN CERTIFICATE-----\nYWJj\n-----END CERTIFICATE-----\n"
            ).decode()
        if failure == "etag" and "etag" in result:
            result["etag"] = "different"
        return result

    if failure == "generation":
        api.generation = "43"
    if failure == "role":
        api.role.append("storage.objects.list")
    if failure == "inherited":
        api.access.append(dict(members=["serviceAccount:" + READER], role="roles/editor"))
    if failure == "binding":
        api.policy["bindings"].append(dict(members=["allUsers"], role="roles/storage.objectViewer"))
    with pytest.raises(setup.Stop):
        setup.resume(change, remote, Q, BATCH, EXPECTED, True)
    assert api.writes == 0 and not (tmp_path / "asset-reader-key.json").exists()


def test_first_id_survives_missing_get(env):
    api, _, _ = env

    def changed(service, path, **kwargs):
        if kwargs.get("allow_missing"):
            api.key["name"] = api.key["name"].replace(KID, "b" * 40)
            return None
        return api(service, path, **kwargs)

    with pytest.raises(setup.Stop, match="Key ID"):
        setup.stable_key(changed, ACCOUNT, UID, NUMBER)


def test_download_failure_leaves_stage_and_never_publishes_source(env, tmp_path):
    api, remote, files = env
    files.generation = "43"
    with pytest.raises(ValueError):
        setup.resume(api, remote, Q, BATCH, EXPECTED, True)
    assert (tmp_path / Q["staged"]).exists() and not (tmp_path / "asset-source.json").exists()
    files.generation = "42"
    setup.resume(api, remote, Q, BATCH, EXPECTED, False)
    assert api.writes == 1 and (tmp_path / "asset-source.json").exists()


@pytest.mark.parametrize("failure", ["uid", "link", "absent", "conflict", "different_key", "pin"])
def test_staged_evidence_required(env, tmp_path, pair, failure):
    api, remote, _ = env
    path = tmp_path / Q["staged"]
    if failure == "uid":
        path.write_text(json.dumps(dict(pair, uid="2")))
    if failure == "different_key":
        path.write_text(json.dumps(dict(pair, private_key="invalid")))
    if failure in ("link", "absent"):
        path.unlink()
        if failure == "link":
            path.symlink_to(tmp_path / "target")
    if failure == "conflict":
        (tmp_path / "asset-reader-key.json").write_text("{}")
    if failure == "pin":
        pin = tmp_path / "asset-reader-pin.json"
        pin.write_text("{}")
        pin.chmod(0o600)
    with pytest.raises(ValueError):
        setup.resume(api, remote, Q, BATCH, EXPECTED, True)
    assert api.writes == 0


@pytest.mark.parametrize(
    "field,value",
    [
        ("disabled", True),
        ("validAfterTime", "2090-01-01T00:00:00Z"),
        ("validBeforeTime", "2098-01-01T00:00:00Z"),
        ("keyOrigin", "GOOGLE_PROVIDED"),
        ("keyAlgorithm", "KEY_ALG_RSA_1024"),
        ("keyType", "SYSTEM_MANAGED"),
    ],
)
def test_get_must_match_list(env, field, value):
    api, remote, _ = env

    def inconsistent(*args, **kwargs):
        data = api(*args, **kwargs)
        if "publicKeyData" in data:
            data[field] = value
        return data

    with pytest.raises(setup.Stop, match="Key lookup"):
        setup.resume(inconsistent, remote, Q, BATCH, EXPECTED, True)
    assert api.writes == 0


def test_reordered_bindings_and_delayed_readback(env):
    api, remote, _ = env
    old = deepcopy(api.policy)
    replies = iter([old, dict(old, bindings=old["bindings"][::-1]), old])

    def delayed(*args, **kwargs):
        data = api(*args, **kwargs)
        return (
            deepcopy(next(replies, data))
            if "bindings" in data and args[0] == setup.STORAGE
            else data
        )

    setup.resume(delayed, remote, Q, BATCH, EXPECTED, True)
    assert api.writes == 1


def test_lost_write_response_then_confirm_existing_grant(env, tmp_path):
    api, remote, _ = env

    def lost(*args, **kwargs):
        data = api(*args, **kwargs)
        if kwargs.get("method") == "PUT":
            raise TimeoutError
        return data

    with pytest.raises(setup.Stop, match="without --grant"):
        setup.resume(lost, remote, Q, BATCH, EXPECTED, True)
    assert not (tmp_path / "asset-reader-key.json").exists()
    setup.resume(api, remote, Q, BATCH, EXPECTED, False)
    assert api.writes == 1


def test_no_grant_by_default(env, tmp_path):
    api, remote, _ = env
    with pytest.raises(setup.Stop, match="Grant absent"):
        setup.resume(api, remote, Q, BATCH, EXPECTED, False)
    assert not api.writes and not (tmp_path / "asset-reader-pin.json").exists()


def test_successful_but_incomplete_installed_audit(tmp_path):
    class Adapter:
        @staticmethod
        def audit(*args):
            return dict(status="completed", verified=1)

    with pytest.raises(ValueError):
        receiver.audit(Adapter, tmp_path, 2)


def test_post_grant_identity_change_stops_before_credential(env, tmp_path):
    api, remote, _ = env

    def changed(*args, **kwargs):
        result = api(*args, **kwargs)
        if api.writes:
            api.key["disabled"] = True
        return result

    with pytest.raises(setup.Stop, match="status"):
        setup.resume(changed, remote, Q, BATCH, EXPECTED, True)
    assert api.writes == 1 and not (tmp_path / "asset-reader-key.json").exists()


def test_role_change_during_key_retry_prevents_grant(env):
    api, remote, _ = env

    def delayed(*args, **kwargs):
        data = api(*args, **kwargs)
        if "keys" in data and api.reads == 3:
            api.role.append("storage.objects.list")
            return {}
        return data

    with pytest.raises(setup.Stop, match="role"):
        setup.resume(delayed, remote, Q, BATCH, EXPECTED, True)
    assert api.writes == 0


def test_inherited_permissions_stop_before_grant(env):
    api, remote, _ = env

    def inherited(service, path, **kwargs):
        if path == "/v3/organizations/123:getIamPolicy":
            return dict(
                etag="policy",
                bindings=[dict(role="roles/editor", members=["serviceAccount:" + Q["runtime_sa"]])],
            )
        response = api(service, path, **kwargs)
        if "projectNumber" in response:
            response["parent"] = dict(type="organization", id="123")
        return response

    with pytest.raises(setup.Stop, match="website role"):
        setup.resume(inherited, remote, Q, BATCH, EXPECTED, True)
    assert api.writes == 0


@pytest.mark.parametrize(
    "bucket,account",
    [(["storage.objects.get"], []), ([], ["iam.serviceAccounts.signBlob"]), ([], [])],
)
def test_runtime_permissions(monkeypatch, bucket, account):
    def reply(permissions):
        return SimpleNamespace(status_code=200, json=lambda: {"permissions": permissions})

    session = SimpleNamespace(
        credentials=SimpleNamespace(service_account_email=Q["runtime_sa"]),
        get=lambda *a, **kw: reply(bucket),
        post=lambda *a, **kw: reply(account),
    )
    monkeypatch.setattr("google.auth.compute_engine.Credentials", lambda: None)
    monkeypatch.setattr(
        "google.auth.transport.requests.AuthorizedSession", lambda _: nullcontext(session)
    )
    with pytest.raises(ValueError) if bucket or account else nullcontext():
        receiver.isolation(dict(Q, reader=READER))


def test_cli_to_receiver_payload(env, tmp_path, monkeypatch):
    api, remote, _ = env
    cfg = tmp_path / "config.json"
    cfg.write_text(
        json.dumps(
            dict(
                Q,
                runtime_commit="c" * 40,
                corpus_commit="d" * 40,
                build_year=2001,
                domain="example.invalid",
                operator_member="user:owner@example.invalid",
            )
        )
    )
    batch = tmp_path / "batch.json"
    batch.write_text(json.dumps(BATCH))
    for path in (cfg, batch):
        path.chmod(0o600)
    code = Path(receiver.__file__).read_bytes()
    args = [
        "resume",
        "--config",
        str(cfg),
        "--receipts",
        str(tmp_path),
        "--inventory-sha256",
        EXPECTED,
        "--bucket",
        Q["bucket"],
        "--staged-name",
        Q["staged"],
        "--adapter-blob",
        "b" * 40,
        "--installed-count",
        "3",
        "--receiver-sha256",
        hashlib.sha256(code).hexdigest(),
        "--grant",
    ]
    monkeypatch.setattr(sys, "argv", args)
    monkeypatch.setattr(
        setup, "gcloud", lambda *a: "owner@example.invalid" if "list" in a else "dummy"
    )
    monkeypatch.setattr(setup, "request", lambda token, *a, **kw: api(*a, **kw))

    def fake_ssh(command, *, input, **kw):
        job = json.loads(input)
        assert (
            command[:3] == ["gcloud", "compute", "ssh"]
            and "--strict-host-key-checking=yes" in command
        )
        assert job["installed"] == 3 and job["adapter"] == "b" * 40
        assert job["runtime_commit"] == "c" * 40 and job["domain"] == "example.invalid"
        assert "dummy" not in input.decode() and job["build_year"] == 2001
        remote(job, job["action"])
        return SimpleNamespace(stdout=json.dumps({"ok": job["action"]}).encode(), returncode=0)

    monkeypatch.setattr(setup.subprocess, "run", fake_ssh)
    setup.main()
    assert api.writes == 1


def test_multi_object_inventory():
    extra = dict(status="completed", generation="50", byte_size=8, sha256="0" * 64)
    rows = BATCH["assets"] + [extra]
    digest = hashlib.sha256(
        json.dumps(
            sorted((r["sha256"], r["byte_size"]) for r in rows), separators=(",", ":")
        ).encode()
    ).hexdigest()
    objects = [
        dict(
            name="incoming/sha256/" + r["sha256"],
            size=str(r["byte_size"]),
            generation=r["generation"],
        )
        for r in rows
    ]

    def check(**kw):
        return setup.inventory(Q["bucket"], PROJECT, kw, dict(BATCH, assets=rows), digest)

    assert check(items=objects[::-1])[1]["sha256"] == OBJECT
    with pytest.raises(setup.Stop):
        check(items=objects, nextPageToken="more")
    with pytest.raises(setup.Stop):
        check(items=objects + objects[:1])


@pytest.mark.parametrize(
    "fault,expected_phase",
    [
        ("none", "inventory"),
        ("wrong-blob", "host"),
        ("wrong-directory-mode", "host"),
        ("other-current", "release"),
        ("pending", "release"),
        ("split", "release"),
        ("operation", "release"),
        ("mismatched-config", "release"),
        ("wrong-host", "host"),
        ("busy", "host"),
        ("missing-asset", "inventory"),
    ],
)
def test_host_run_with_installed_layout(tmp_path, monkeypatch, fault, expected_phase):
    """Use real paths and the receiver's lock order with a simulated root and adapter."""
    base = tmp_path / "operator"
    state = base / "provision/updates"
    state.mkdir(parents=True)
    base.chmod(0o755 if fault == "wrong-directory-mode" else 0o700)
    root = tmp_path / "service"
    job = dict(
        Q,
        action="prepare",
        runtime_commit="c" * 40,
        corpus_commit="d" * 40,
        domain="example.invalid",
        build_year=2001,
        installed=3,
    )
    release = root / "releases" / job["runtime_commit"]
    scripts = release / "checkout/scripts"
    scripts.mkdir(mode=0o700, parents=True)
    for path in (root, base / "provision", release / "checkout"):
        path.chmod(0o700)
    (root / "current").symlink_to(root if fault == "other-current" else release)
    (base / "config.json").write_text(
        json.dumps(dict(job, build_year=2000) if fault == "mismatched-config" else job)
    )
    (release / "release.json").write_text(json.dumps(job))
    (root / "operation.json").write_text(
        json.dumps(
            dict(
                runtime_commit=job["runtime_commit"],
                phase="unfinished"
                if fault == "operation"
                else "locally_ready_live_acceptance_pending",
            )
        )
    )
    (state / "pending.json").write_text(
        json.dumps(dict(phase="started" if fault == "pending" else "completed"))
    )
    if fault == "split":
        (state / "split-pending.json").touch()
    raw = b"# synthetic adapter\n"
    (scripts / "private_assets.py").write_bytes(raw)
    job["adapter"] = (
        "f" * 40
        if fault == "wrong-blob"
        else hashlib.sha1(b"blob " + str(len(raw)).encode() + b"\0" + raw).hexdigest()
    )

    events = []

    def lock(path):
        if fault == "busy":
            raise ValueError("busy")
        events.append(path)
        return nullcontext()

    stub = SimpleNamespace(
        audit=lambda corpus, assets: dict(
            status="completed", verified=2 if fault == "missing-asset" else 3
        )
    )
    core = SimpleNamespace(locked=lock, private_read=Path.read_bytes)
    monkeypatch.setitem(sys.modules, "private_assets", stub)
    monkeypatch.setitem(sys.modules, "provisioning", SimpleNamespace(core=core))
    monkeypatch.setitem(sys.modules, "provisioning.core", core)
    monkeypatch.setattr(sys, "path", sys.path.copy())
    monkeypatch.setattr(receiver, "BASE", base)
    monkeypatch.setattr(receiver, "ROOT", root)
    monkeypatch.setattr(receiver, "ASSETS", tmp_path / "assets")
    monkeypatch.setattr(receiver, "phase", "host")
    monkeypatch.setattr(receiver, "isolation", lambda q: events.append("isolated"))
    monkeypatch.setattr(receiver, "receive", lambda *a: events.append("received"))
    # Simulate effective uid and ownership without changing the runner's uid or umask.
    monkeypatch.setattr(
        receiver, "os", SimpleNamespace(geteuid=lambda: 0, umask=lambda _: None, path=os.path)
    )
    monkeypatch.setattr(
        receiver,
        "socket",
        SimpleNamespace(gethostname=lambda: "other" if fault == "wrong-host" else Q["instance"]),
    )
    real_lstat = Path.lstat

    def owned(path):
        info = real_lstat(path)
        return (
            SimpleNamespace(st_mode=info.st_mode, st_uid=0)
            if path.is_relative_to(tmp_path)
            else info
        )

    monkeypatch.setattr(Path, "lstat", owned)
    with pytest.raises(ValueError) if fault != "none" else nullcontext():
        receiver.run(job)
    assert receiver.phase == expected_phase
    if fault == "none":
        assert events == [
            base / "provision/operation.lock",
            root / "deploy.lock",
            "isolated",
            "received",
        ]
    else:
        assert "received" not in events


@pytest.mark.parametrize(
    "result,code,error",
    [
        (b'{"stop":"download"}', 1, "Host stopped at download"),
        (b'{"stop":"unexpected detail"}', 1, "Host did not confirm"),
        (b'{"ok":"install"}', 1, "Host did not confirm"),
        (b'{"ok":"prepare"}', 0, "Host did not confirm"),
        (b"", 1, "No response"),
        (b'{"ok":"install"}', 0, None),
    ],
)
def test_host_reply(monkeypatch, result, code, error):
    reply = SimpleNamespace(stdout=result, returncode=code)
    monkeypatch.setattr(setup.subprocess, "run", lambda *a, **kw: reply)
    with pytest.raises(setup.Stop, match=error) if error else nullcontext():
        setup.host("# stub", dict(Q, runtime_commit="c" * 40), "install")


def test_host_install_timeout_never_retries_ssh_or_grant(env, monkeypatch):
    api, remote, _ = env
    calls = []

    def timeout(*args, **kwargs):
        calls.append("ssh")
        raise setup.subprocess.TimeoutExpired(cmd="ssh", timeout=kwargs["timeout"])

    monkeypatch.setattr(setup.subprocess, "run", timeout)

    def interrupted(job, action):
        if action == "prepare":
            remote(job, action)
        else:
            setup.host("# stub", dict(job, runtime_commit="c" * 40), action)

    with pytest.raises((setup.subprocess.TimeoutExpired, setup.Stop)):
        setup.resume(api, interrupted, Q, BATCH, EXPECTED, True)
    assert calls == ["ssh"] and api.writes == 1
    setup.resume(api, remote, Q, BATCH, EXPECTED, False)
    assert api.writes == 1
