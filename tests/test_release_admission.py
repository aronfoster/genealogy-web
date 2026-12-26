"""Real disposable Git histories, in-memory GitHub transport and throwaway keys."""

import json
import os
import socketserver
import sys
import threading
from contextlib import contextmanager
from copy import deepcopy
from pathlib import Path
from subprocess import check_output
from tempfile import TemporaryDirectory
from types import SimpleNamespace

import pytest
import release_admission as admission
import release_integration as integration
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey


def repository(root, repo_id, reviewer):
    root.mkdir()
    api = {}

    def git(*args):
        return check_output(["git", "-C", root, *args], text=True).strip()

    git("init", "-q", "-b", "main")
    git("config", "user.name", "Example")
    git("config", "user.email", "example@example.org")
    workflow = ".github/workflows/test.yml"
    file = root / workflow
    file.parent.mkdir(parents=True)
    file.write_text("name: Example\n")
    git("add", ".")
    git("commit", "-qm", "accepted")

    def record():
        sha = git("rev-parse", "HEAD")
        tree = git("rev-parse", "HEAD^{tree}")
        api["git/commits/" + sha] = dict(
            sha=sha,
            tree=dict(sha=tree),
            parents=[dict(sha=p) for p in git("show", "-s", "--format=%P").split()],
        )
        for directory in ("", ".github", ".github/workflows"):
            sha_tree = git("rev-parse", "HEAD:" + directory)
            items = []
            for row in git("ls-tree", sha_tree).splitlines():
                mode, _, child, name = row.split()
                items.append(dict(mode=mode, sha=child, path=name))
            api["git/trees/" + sha_tree] = dict(sha=sha_tree, truncated=False, tree=items)
        return sha, tree

    base, original = record()
    repo = dict(id=repo_id, full_name="example/" + root.name)
    source = dict(**repo, accepted=base, owner="example", owner_id=42, merges=[])
    for pull in (1, 2):
        git("switch", "-qc", f"change-{pull}")
        (root / "story").write_text(str(pull))
        git("add", ".")
        git("commit", "-qm", "edit")
        head, _ = record()
        git("switch", "-q", "main")
        git("merge", "--no-ff", "-qm", "reviewed", head)
        commit, tree = record()
        test_merge = git("commit-tree", tree, "-p", base, "-p", head, "-m", "temporary")
        api["git/commits/" + test_merge] = dict(api["git/commits/" + commit], sha=test_merge)
        link = dict(
            number=pull, base=dict(ref="main", sha=base, repo=repo), head=dict(sha=head, repo=repo)
        )
        pr = api[f"pulls/{pull}"] = dict(
            **link, merge_commit_sha=test_merge, state="open", merged=False, draft=False
        )
        entry = dict(pull=pull, commit=commit, checks=[], pushes=[])
        for event, offset in (("pull_request", 0), ("push", 1), ("pull_request_target", 2)):
            if offset == 2 and repo_id == 1:
                continue
            run = pull * 10 + offset
            path = f"actions/runs/{run}"
            sha = head if offset != 1 else commit
            api[path] = dict(
                id=run,
                run_number=run,
                event=event,
                head_branch="main",
                path=workflow,
                repository=repo,
                head_repository=repo,
                head_sha=sha,
                workflow_id=7 + offset,
                run_attempt=1,
                status="completed",
                conclusion="success",
                pull_requests=[link],
            )
            listing = (
                f"actions/workflows/{7 + offset}/runs?event={event}&head_sha={sha}&per_page=100"
            )
            api[listing] = dict(total_count=1, workflow_runs=[api[path]])
            job = dict(
                id=run + 100,
                name="validation",
                run_id=run,
                run_attempt=1,
                head_sha=sha,
                conclusion="success",
                status="completed",
                steps=[dict(name="check", status="completed", conclusion="success")],
            )
            api[path + "/attempts/1/jobs?per_page=100&page=1"] = dict(total_count=1, jobs=[job])
            entry["checks" if offset != 1 else "pushes"].append(
                dict(
                    run=run,
                    attempt=1,
                    workflow=7 + offset,
                    path=workflow,
                    event=event,
                    references=[],
                    blob=git("rev-parse", "HEAD:" + workflow),
                    jobs={"validation": [["check", "success"]]},
                )
            )
        payload = admission.review_payload(api.__getitem__, source, entry)
        entry["original"] = deepcopy(payload)
        entry["original_pushes"] = deepcopy(entry["pushes"])
        entry["signature"] = reviewer.sign(admission.DOMAIN + admission.encode(payload)).hex()
        pr.update(
            merge_commit_sha=commit,
            state="closed",
            merged=True,
            merged_by=dict(id=42, login="example"),
        )
        api[f"actions/runs/{pull * 10}"]["pull_requests"] = []
        source["merges"].append(entry)
        base = commit
    api["commits/main"] = dict(sha=commit, commit=dict(tree=dict(sha=tree)))
    revision = dict(repository=repo["full_name"], repository_id=repo_id, commit=commit, tree=tree)
    return source, revision, api, dict(revision, commit=source["accepted"], tree=original)


def install_policy(anchor, root, entries, *, changed=lambda _: ["story"]):
    reviews = {}
    for entry in entries:
        matrix = {
            lane: [{k: v for k, v in c.items() if k not in ("run", "attempt")} for c in entry[lane]]
            for lane in ("checks", "pushes")
        }
        reviews[integration.digest(entry["original"])] = dict(
            matrix=matrix, paths=changed(entry), dependencies=[], equivalents=[]
        )
    policy = dict(
        classifier="exact-paths-v1",
        dependencies_sha256="d" * 64,
        reviews=reviews,
        final_checks=["b" * 64],
    )
    anchor.update(
        objects=str(root / ".git/objects"),
        qualification=policy,
        policy_sha256=integration.digest(policy),
    )


@contextmanager
def disposable_runner(*, current=None):
    """An independent, disposable runner and its authoritative attempt index."""
    receipts, calls = {}, []

    class Handler(socketserver.StreamRequestHandler):
        def handle(self):
            raw = self.rfile.read()
            if not raw:
                return
            message = json.loads(raw)
            calls.append(message)
            request = message["request"]
            if current is not None:
                assert message["operation"] == "current"
                self.wfile.write(admission.encode(current(request)))
                return
            key = integration.digest(request)
            if message["operation"] == "execute":
                receipts.setdefault(
                    key,
                    dict(request=request, run=len(receipts) + 1, attempt=1, conclusion="success"),
                )
            self.wfile.write(admission.encode(receipts.get(key, {})))

    with TemporaryDirectory() as folder:
        path = str(Path(folder) / "runner")
        with socketserver.UnixStreamServer(path, Handler) as server:
            thread = threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True)
            thread.start()
            try:
                yield SimpleNamespace(path=path, calls=calls, receipts=receipts)
            finally:
                server.shutdown()
                thread.join()


@pytest.fixture(scope="module")
def sample(tmp_path_factory):
    root = tmp_path_factory.mktemp("repos")
    review, owner, issuer = (Ed25519PrivateKey.generate() for _ in range(3))
    software, public, website, recovery = repository(root / "site", 1, review)
    data, private, records, _ = repository(root / "records", 2, review)
    config = dict(
        installation="test",
        public_id=1,
        private_id=2,
        owner_key=owner.public_key().public_bytes_raw().hex(),
        issuer_key=issuer.public_key().public_bytes_raw().hex(),
        admission=dict(
            reviewer=review.public_key().public_bytes_raw().hex(),
            software=software,
            data=data,
            accepted_recovery=[recovery["commit"], recovery["tree"]],
        ),
    )
    sources = dict(software=public, data=private, recovery=recovery, review=dict(pull=2))
    policy = config["admission"]
    anchors = dict(
        installation="test",
        predecessor="previous",
        reviewer=policy["reviewer"],
        accepted_recovery=policy["accepted_recovery"].copy(),
    )
    for role in ("software", "data"):
        source = policy[role]
        anchors[role] = dict(
            id=source["id"],
            full_name=source["full_name"],
            commit=source["accepted"],
            owner_id=42,
            profiles=[admission.profile(source["merges"][0])],
            runner_uid=os.geteuid(),
        )
        install_policy(anchors[role], root / source["full_name"].split("/")[1], source["merges"])
    with disposable_runner() as executor:
        for role in ("software", "data"):
            anchors[role]["runner_socket"] = executor.path
        yield (config, sources, website, records, anchors), owner, issuer


def controller(values):
    config, sources, website, records, anchors = values

    class Registration:
        def __init__(self):
            self.website = website.__getitem__
            self.records = SimpleNamespace(api=records.__getitem__)

        def sources(self, *args):
            return deepcopy(sources)

    instance = admission.admitted_controller(Registration, lambda: anchors)()
    return lambda: admission.encode(
        instance.sources(config, dict(predecessor="previous", recovery_issuer="0" * 64), {}, 2)
    )


def test_review_then_reservation(sample):
    values, owner, issuer = sample
    read = controller(deepcopy(values))
    proposal = read()
    approval = owner.sign(proposal)
    reserved = read()
    owner.public_key().verify(approval, reserved)
    issuer.public_key().verify(issuer.sign(reserved), proposal)
    decision = json.loads(proposal)["admission"]
    for source in decision["decisions"].values():
        assert [r["request"]["candidate"] for r in source["final"]] == [decision["candidate"]]


JOBS = "actions/runs/10/attempts/1/jobs?per_page=100&page=1"


@pytest.mark.parametrize("role", ["software", "data"])
@pytest.mark.parametrize(
    "fault",
    [
        "direct",
        "gap",
        "rewrite",
        "squash",
        "stale-base",
        "unsigned",
        "wrong-owner",
        "failed",
        "skipped",
        "attempt",
        "workflow",
        "fork",
        "missing",
        "push",
        "extra",
        "recovery",
        "anchor",
        "lane",
        "tree",
        "head",
        "rerun",
    ],
)
def test_reject_at_reservation(sample, role, fault):
    original, owner, issuer = sample
    values = deepcopy(original)
    config, sources, website, records, anchors = values
    read = controller(values)
    approval = owner.sign(read())
    source = config["admission"][role]
    entries = source["merges"]
    api = website if role == "software" else records
    first = entries[0]["commit"]
    commit = api["git/commits/" + first]
    job = api[JOBS]["jobs"][0]
    if fault == "direct":
        entries.pop()
    elif fault == "gap":
        entries.pop(0)
    elif fault == "rewrite":
        commit["parents"][0]["sha"] = "a" * 40
    elif fault == "squash":
        api["git/commits/" + entries[1]["commit"]]["parents"].pop()
    elif fault == "stale-base":
        # The PR still reports the captured base, but main moved before merge.
        parents = api["git/commits/" + entries[1]["commit"]]["parents"]
        parents[0]["sha"] = "d" * 40
    elif fault == "unsigned":
        entries[0]["signature"] = "00" * 64
    elif fault == "wrong-owner":
        api["pulls/1"]["merged_by"]["id"] = 3
    elif fault == "failed":
        job["conclusion"] = "failure"
    elif fault == "skipped":
        job["steps"][0]["conclusion"] = "skipped"
    elif fault == "attempt":
        job["run_attempt"] = 2
    elif fault == "workflow":
        for path, value in api.items():
            if path.startswith("git/trees/"):
                for item in value["tree"]:
                    if item["path"] == "test.yml":
                        item["sha"] = "b" * 40
    elif fault == "fork":
        api["actions/runs/10"]["head_repository"] = dict(id=123, full_name=source["full_name"])
    elif fault == "missing":
        api[JOBS]["jobs"].clear()
    elif fault == "push":
        api["actions/runs/11"]["conclusion"] = "failure"
    elif fault == "extra":
        api[JOBS]["jobs"].append(job)
    elif fault == "recovery":
        sources["recovery"]["commit"] = first
    elif fault == "anchor":
        source["accepted"] = entries[-1]["commit"]
        entries.clear()
    elif fault == "lane":
        entries[0]["checks"].pop()
    elif fault == "tree":
        commit["tree"]["sha"] = "e" * 40
    elif fault == "head":
        api["pulls/1"]["head"]["sha"] = "f" * 40
    elif fault == "rerun":
        api["actions/runs/10"]["run_attempt"] = 2

    with pytest.raises((ValueError, InvalidSignature, KeyError)):
        reserved = read()
        owner.public_key().verify(approval, reserved)
        issuer.sign(reserved)


def test_valid_replacement_requires_fresh_owner_signature(sample):
    original, owner, _ = sample
    values = deepcopy(original)
    config, _, _, records, _ = values
    read = controller(values)
    approval = owner.sign(read())
    config["admission"]["data"]["merges"][0]["pushes"][0]["run"] = 99
    records["actions/runs/99"] = dict(records["actions/runs/11"], id=99)
    for path, batch in records.items():
        if path.startswith("actions/workflows/") and batch["workflow_runs"][0]["id"] == 11:
            batch["workflow_runs"] = [records["actions/runs/99"]]
    old = JOBS.replace("/10/", "/11/")
    records[old.replace("/11/", "/99/")] = dict(
        total_count=1, jobs=[dict(records[old]["jobs"][0], id=199, run_id=99)]
    )
    reserved = read()
    with pytest.raises(InvalidSignature):
        owner.public_key().verify(approval, reserved)


def test_launcher_and_legacy_approval(sample, monkeypatch):
    original, _, _ = sample
    config, sources, website, records, anchors = deepcopy(original)

    class Registration:
        def __init__(self):
            self.website = website.__getitem__
            self.records = SimpleNamespace(api=records.__getitem__)

        def sources(self, *args):
            return deepcopy(sources)

        def authorize(self, approval, key):
            return config

    def issue():
        instance = module.Controller()
        authority = dict(predecessor="previous", recovery_issuer="0" * 64)
        approval = dict(
            request=dict(instance.sources(config, authority, {}, 2), authority=authority)
        )
        with pytest.raises(KeyError):
            instance.authorize({"request": {}}, None)
        legacy = deepcopy(approval)
        legacy["request"]["admission"] = integration.digest(config["admission"])
        with pytest.raises(ValueError):
            instance.authorize(legacy, None)
        assert instance.authorize(approval, None) == config
        records["actions/runs/12"]["run_attempt"] = 2
        with pytest.raises(ValueError):
            instance.sources(config, authority, {}, 2)

    monkeypatch.setattr("release_documents.read", lambda _: anchors)
    module = SimpleNamespace(Controller=Registration, main=issue)
    monkeypatch.setitem(sys.modules, "split_registration", module)
    admission.main()
    assert module.Controller is Registration


@pytest.fixture
def review_inputs():
    return {}


@pytest.fixture
def handoff(tmp_path, review_inputs):
    import release_review

    key = Ed25519PrivateKey.generate()
    source, _, api, _ = repository(tmp_path / "review", 2, key)
    entries = deepcopy(source["merges"])
    entry = source["merges"].pop()
    commit = entry.pop("commit")
    del entry["signature"]
    del entry["original"]
    tip = api["commits/main"]
    pr = api["pulls/2"]
    link = api["actions/runs/22"]["pull_requests"][0]
    api["actions/runs/20"]["pull_requests"] = [link]
    base, head = link["base"]["sha"], link["head"]["sha"]
    test = next(
        v["sha"]
        for k, v in api.items()
        if k.startswith("git/commits/")
        and v["parents"] == api["git/commits/" + commit]["parents"]
        and v["sha"] != commit
    )
    api["commits/main"] = dict(sha=base, commit=api["git/commits/" + base])
    pr.update(merged=False, state="open", merge_commit_sha=test)
    anchor = dict(
        id=2,
        full_name=source["full_name"],
        owner_id=42,
        commit=source["accepted"],
        profiles=[admission.profile(entry)],
    )
    register = dict(data=anchor, reviewer=key.public_key().public_bytes_raw().hex())
    install_policy(anchor, tmp_path / "review", entries)
    request = dict(
        source=source,
        entry=entry,
        test_merge=test,
        base=base,
        head=head,
        tree=tip["commit"]["tree"]["sha"],
    )
    review_inputs.update(register=register, request=request)

    def invoke(mode, get=api.__getitem__):
        return release_review.review(get, register, "data", request, mode)

    def finish():
        api["commits/main"] = tip
        pr.update(merged=True, state="closed", merge_commit_sha=commit)
        entry["commit"] = commit
        api["actions/runs/20"]["pull_requests"] = []

    return invoke, finish, key, entry, api


def test_reviewer_roundtrip(handoff):
    invoke, finish, key, entry, api = handoff
    prepared = invoke("prepare")
    assert prepared["unsigned"] and "signature" not in entry
    message = bytes.fromhex(prepared["message_hex"])
    assert message == admission.DOMAIN + admission.encode(prepared["payload"])
    with pytest.raises(KeyError):
        invoke("before")
    entry["signature"] = key.sign(message).hex()
    entry["original"] = prepared["payload"]
    assert invoke("before")["mode"] == "before"
    finish()
    assert invoke("after")["main"] == entry["commit"]
    api["actions/runs/21"]["run_attempt"] += 1
    with pytest.raises(ValueError):
        invoke("after")


def test_missing_postmerge_signature(handoff):
    invoke, finish, _, entry, _ = handoff
    entry["original"] = invoke("prepare")["payload"]
    finish()
    with pytest.raises(KeyError, match="signature"):
        invoke("after")


@pytest.mark.parametrize("failure", ["concurrent", "attempt", "superseded", "workflow", "prior"])
def test_refuse_stale_input(handoff, failure):
    invoke, _, _, entry, api = handoff
    if failure == "concurrent":
        api["commits/main"] = dict(api["commits/main"], sha="0" * 40)
    elif failure == "attempt":
        api["actions/runs/20"]["run_attempt"] += 1
    elif failure == "workflow":
        entry["pushes"][0]["blob"] = "a" * 40
    elif failure == "prior":
        api["pulls/1"]["merged_by"]["id"] += 1
    else:
        for path, batch in list(api.items()):
            if path.startswith("actions/workflows/") and batch["workflow_runs"][0]["id"] == 20:
                batch.update(total_count=2)
                batch["workflow_runs"].append(
                    dict(
                        api["actions/runs/20"],
                        id=99,
                        run_number=99,
                        display_title="check",
                        conclusion="failure",
                    )
                )
    with pytest.raises(ValueError):
        invoke("prepare")


@pytest.mark.parametrize("change", ["retarget", "main"])
def test_race_during_capture(handoff, change):
    invoke, _, _, _, api = handoff
    reads = 0

    def get(path):
        nonlocal reads
        value = deepcopy(api[path])
        if path == "pulls/2":
            reads += 1
            if reads == 2 and change == "retarget":
                value["base"]["ref"] = "other"
        if path == "commits/main" and reads == 2 and change == "main":
            value["sha"] = "0" * 40
        return value

    with pytest.raises(ValueError):
        invoke("prepare", get)
    assert reads == 2


@pytest.mark.parametrize(
    "fault",
    [
        "absent",
        "base",
        "action",
        "blob",
        "review",
        "workflow",
        "head",
        "runner",
        "steps",
        "attempt",
        "evidence-attempt",
        "success",
        "queued",
        "failed",
        "rerun",
        "listed-references",
        "latest-references",
        "missing-references",
    ],
)
def test_only_authenticated_inactive_edits_can_follow_validation(handoff, review_inputs, fault):
    invoke, _, _, entry, api = handoff
    anchor = review_inputs["register"]["data"]
    run = api["actions/runs/20"]
    if fault == "missing-references":
        refs = [dict(path="example/site/.github/workflows/check.yml", sha="b" * 40)]
        run["referenced_workflows"] = entry["checks"][0]["references"] = refs
        anchor["profiles"].append(admission.profile(entry))
    payload = invoke("prepare")["payload"]
    batch = next(
        v
        for k, v in api.items()
        if k.startswith("actions/workflows/") and v["workflow_runs"] == [run]
    )
    batch.update(total_count=2)
    # Website #16 and #9: ordinary titles, no remaining PR association,
    # one entirely skipped job, no steps or runner allocated.
    other = dict(
        run,
        id=99,
        run_number=99,
        display_title="Update the example",
        conclusion="skipped",
        pull_requests=[],
    )
    batch["workflow_runs"].append(other)
    api["actions/runs/99"] = deepcopy(other)
    # A summary may omit references. The run detail still has to confirm the pin.
    other.pop("referenced_workflows", None)
    job = dict(
        name="validation",
        status="completed",
        conclusion="skipped",
        run_id=99,
        run_attempt=1,
        head_sha=run["head_sha"],
        steps=[],
        runner_id=None,
        runner_name=None,
    )
    api["actions/runs/99/attempts/1/jobs?per_page=100"] = dict(total_count=1, jobs=[job])
    policy = anchor["qualification"]
    evidence = dict(
        review=integration.digest(payload),
        attempt=1,
        action="edited",
        changes=["body"],
        blob=entry["checks"][0]["blob"],
        event="pull_request",
        workflow=run["workflow_id"],
    )
    policy["notices"] = {"99": evidence}
    anchor["policy_sha256"] = integration.digest(policy)
    assert invoke("prepare")["unsigned"]
    other["display_title"] = "Metadata only (no validation)"
    if fault == "absent":
        del policy["notices"]
    elif fault == "base":
        evidence["changes"].append("base")
    elif fault == "action":
        evidence["action"] = "synchronize"
    elif fault == "blob":
        evidence["blob"] = "a" * 40
    elif fault == "review":
        evidence["review"] = "a" * 64
    elif fault == "workflow":
        other["workflow_id"] += 1
    elif fault == "head":
        other["head_sha"] = "f" * 40
    elif fault == "runner":
        job["runner_id"] = 1
    elif fault == "steps":
        job["steps"] = [{"conclusion": "skipped"}]
    elif fault == "attempt":
        job["run_attempt"] += 1
    elif fault == "evidence-attempt":
        evidence["attempt"] += 1
    elif fault == "success":
        other["conclusion"] = "success"
    elif fault == "queued":
        other["status"] = "queued"
    elif fault == "failed":
        job["conclusion"] = "failure"
    elif fault == "rerun":
        api["actions/runs/99"]["run_attempt"] += 1
    elif fault == "listed-references":
        other["referenced_workflows"] = [dict(sha="f" * 40)]
    elif fault == "latest-references":
        api["actions/runs/99"]["referenced_workflows"] = [dict(sha="f" * 40)]
    elif fault == "missing-references":
        del api["actions/runs/99"]["referenced_workflows"]
    anchor["policy_sha256"] = integration.digest(policy)
    with pytest.raises(ValueError):
        invoke("prepare")


# Public Website run 50121187704, 50121164257 and 50121715176 checkout objects.
# Exercise the parent gate without constructing any signature for past work.
@pytest.mark.parametrize(
    "pull,base,head,tree,commit,actual_base,actual_tree",
    [
        [
            13,
            "a841d34ffb5c7be624f2cc54eeb437b0954504b9",
            "03843a51314facb0bef429f8afff711d9b4a579c",
            "c0ba4600782a88721b3449fc73f36e2118d6859f",
            "40a8004e36dcd73a63caf1ed246724afab4ab40c",
            "4e267accf2406d8d2b1d662fe65843d41d46be80",
            "fddecb221b8b51d93d52e1a25fda3974303a41b7",
        ],
        [
            12,
            "a841d34ffb5c7be624f2cc54eeb437b0954504b9",
            "735c4074ecbae84a2069aecca70df6dec9083fe5",
            "7a9a157b5d719af673b9a873a42193303aa4f337",
            "6a7d170d7b34a3f1af6820f17c95634b394fd972",
            "40a8004e36dcd73a63caf1ed246724afab4ab40c",
            "2c40b1d5716588f298e85a36942cb88595f8623a",
        ],
        [
            11,
            "4e267accf2406d8d2b1d662fe65843d41d46be80",
            "5f219a3cda24eb17ddf0b5c7c2984aee5f117402",
            "9ca251ec3a2d5c6f618ae4243de0dca2cb8e9028",
            "895dbc1d5d1a83a203e1edcbbf258355cdbf9d40",
            "6a7d170d7b34a3f1af6820f17c95634b394fd972",
            "6e64ec9f9420691a60c3aaeab600bccb2c089c5e",
        ],
    ],
)
# A moved base is valid only through a verified prefix and independent replay.
# The low-level parent check must still reject substituting the original base.
def test_cannot_substitute_tested_base_for_actual_parent(
    pull, base, head, tree, commit, actual_base, actual_tree
):
    api = {
        "git/commits/" + commit: dict(
            sha=commit, parents=[dict(sha=actual_base), dict(sha=head)], tree=dict(sha=actual_tree)
        )
    }
    assert admission.merge(api.__getitem__, commit, actual_base, head) != tree, pull
    with pytest.raises(ValueError):
        admission.merge(api.__getitem__, commit, base, head)


def test_review_cli_reads_explicit_register(tmp_path, monkeypatch, capsys):
    import release_review

    register = tmp_path / "trusted.json"
    request = tmp_path / "request.json"
    documents = {register: {"software": {"full_name": "example/site"}}, request: {"example": True}}
    reads = []

    def read(path):
        reads.append(path)
        return documents[path]

    def check(api, anchors, role, proposal, mode):
        assert anchors == documents[register]
        assert proposal == documents[request]
        assert api == "example/site" and role == "software" and mode == "prepare"
        return {"unsigned": True}

    monkeypatch.setattr(release_review, "read", read)
    monkeypatch.setattr(release_review, "github", lambda repo: repo)
    monkeypatch.setattr(release_review, "review", check)
    monkeypatch.setattr(
        sys,
        "argv",
        ["release_review", "prepare", "software", str(request), "--register", str(register)],
    )
    release_review.main()
    assert reads == [register, request]
    assert capsys.readouterr().out.strip() == '{"unsigned":true}'


@pytest.mark.parametrize("options", [[], ["--register", "relative"], ["--register", "/a/../b"]])
def test_review_cli_rejects_bad_register_before_read(options, monkeypatch):
    import release_review

    monkeypatch.setattr(sys, "argv", ["release_review", "prepare", "software", "request", *options])
    monkeypatch.setattr(release_review, "read", pytest.fail)
    with pytest.raises(SystemExit) as error:
        release_review.main()
    assert error.value.code == 2


def test_review_rejects_unsafe_api_inputs():
    import release_review

    with pytest.raises(ValueError, match="release evidence mismatch"):
        release_review.github("example/sité")
    with pytest.raises(ValueError, match="release evidence mismatch"):
        release_review.current(pytest.fail, {"event": "pull_request&created=2026-01-01"})


@pytest.mark.parametrize("mode", ["prepare", "before"])
def test_premerge_rejects_postmerge_entry(handoff, mode):
    invoke, _, key, entry, _ = handoff
    message = bytes.fromhex(invoke("prepare")["message_hex"])
    entry["signature"] = key.sign(message).hex()
    entry["commit"] = "0" * 40
    with pytest.raises(ValueError, match="release evidence mismatch"):
        invoke(mode)


@pytest.fixture
def installed(tmp_path):
    import hashlib
    import os
    import shutil
    import subprocess
    import sysconfig
    import venv
    from pathlib import Path

    import release_tools
    import resume_asset_delivery as loader

    import genealogy

    site = Path(sysconfig.get_path("purelib"))
    package = site / "genealogy"
    if not Path(genealogy.__file__).is_relative_to(package):
        if os.environ.get("REQUIRE_INSTALLED_WHEEL") == "1":
            pytest.fail("Expected installed wheel")
        pytest.skip("Requires installed wheel")
    pin = loader.package_digest(package)
    scripts = Path(release_tools.__file__).parent
    root = tmp_path / "installation"
    venv.EnvBuilder(with_pip=False).create(root)
    python = root / "bin/python"
    lib = Path(
        check_output(
            [python, "-I", "-c", "import sysconfig;print(sysconfig.get_path('purelib'))"], text=True
        ).strip()
    )
    # Use locked third-party dependencies, with our own disposable wheel copy first.
    (lib / "dependencies.pth").write_text(str(site) + "\n")
    shutil.copytree(package, lib / "genealogy", ignore=shutil.ignore_patterns("__pycache__"))
    for module in ("release_tools", "resume_asset_delivery"):
        shutil.copyfile(scripts / (module + ".py"), lib / (module + ".py"))
    (tmp_path / "split_registration.py").write_text("raise AssertionError")
    (tmp_path / "release_documents.py").write_text("raise AssertionError")
    (tmp_path / "git").symlink_to(shutil.which("git"))

    def install(role):
        directory = root / role
        directory.mkdir(mode=0o700)
        manifest = hashlib.sha256()
        for name in release_tools.ROLES[role]:
            file = directory / (name + ".py")
            shutil.copyfile(scripts / file.name, file)
            file.chmod(0o600)
            manifest.update(
                f"{hashlib.sha256(file.read_bytes()).hexdigest()}  {file.name}\n".encode()
            )

        def run(*args, success=True, installation_error=False):
            result = subprocess.run(
                [
                    python,
                    "-I",
                    "-B",
                    "-m",
                    "release_tools",
                    role,
                    directory,
                    manifest.hexdigest(),
                    pin,
                    *args,
                ],
                cwd=tmp_path,
                env={
                    "PYTHONPATH": str(tmp_path),
                    "PATH": str(tmp_path),
                    "TMPDIR": str(tmp_path),
                },
                capture_output=True,
                timeout=60,
            )
            if success:
                assert result.returncode == 0, result.stderr
            else:
                assert result.returncode == 2 and not result.stdout
                expected = (
                    b"Release installation check failed"
                    if installation_error
                    else (
                        b"Release review failed" if role == "review" else b"Owner approval failed"
                    )
                )
                assert expected in result.stderr
                assert b"Traceback" not in result.stderr and b"private-marker" not in result.stderr
            return result.stdout if success else result.stderr

        return run, directory, lib / "genealogy"

    return install


def protected(path, data):
    path.write_bytes(data)
    path.chmod(0o600)
    return path


def test_installed_review(installed, handoff, review_inputs, tmp_path):
    import json

    _, finish, key, entry, api = handoff
    run, directory, package = installed("review")
    assert not (directory / "release_owner.py").exists()
    gh = tmp_path / "gh"
    gh.write_text(f"""#!{sys.executable} -I
import json,sys
assert sys.argv[1:6] == ['api','--hostname','github.com','--method','GET']
assert sys.argv[6].startswith('repos/example/review/')
with open('api.json') as f:
    print(json.dumps(json.load(f)[sys.argv[6].removeprefix('repos/example/review/')]))
""")
    gh.chmod(0o700)
    register = protected(tmp_path / "register", admission.encode(review_inputs["register"]))
    request = tmp_path / "request"
    review_inputs["request"]["padding"] = "a" * 70000

    def check(mode):
        protected(tmp_path / "api.json", admission.encode(api))
        protected(request, admission.encode(review_inputs["request"]))
        return json.loads(run(mode, "data", request, "--register", register))

    prepared = check("prepare")
    assert prepared["unsigned"]
    entry["signature"] = key.sign(bytes.fromhex(prepared["message_hex"])).hex()
    entry["original"] = prepared["payload"]
    assert check("before")["mode"] == "before"
    finish()
    assert check("after")["main"] == entry["commit"]
    args = ("after", "data", request, "--register", register)
    gh.write_text(
        f"#!{sys.executable} -I\nimport sys\nopen('called','w').close()\nsys.exit('private-marker')\n"
    )
    called = tmp_path / "called"
    run(*args, success=False)
    assert called.exists()
    called.unlink()
    for raw in (b'{"a":1,"a":2}', b"[]", b'{"k":NaN}', b"private-marker", b" " * 4194305):
        protected(request, raw)
        run(*args, success=False)
        assert not called.exists()
    protected(request, admission.encode(review_inputs["request"]))
    request.chmod(0o644)
    assert b"Private file has unexpected owner, mode or link count" in run(*args, success=False)
    assert not called.exists()
    request.chmod(0o600)
    gh.unlink()
    run(*args, success=False)
    module = directory / "release_review.py"
    original = module.read_bytes()
    poison = b"raise SystemExit(0)"
    module.write_bytes(poison)
    run(*args, success=False, installation_error=True)
    module.write_bytes(original)
    init = package / "__init__.py"
    original = init.read_bytes()
    init.write_bytes(poison)
    run(*args, success=False, installation_error=True)
    init.write_bytes(original)
    (directory / "release_documents.py").unlink()
    run(*args, success=False, installation_error=True)


def test_installed_owner(installed, tmp_path):
    import hashlib
    import json

    from genealogy.model import canonical_bytes

    run, directory, _ = installed("approve")
    assert not (directory / "release_review.py").exists()
    key = Ed25519PrivateKey.generate()
    secret = protected(tmp_path / "owner", key.private_bytes_raw())
    raw = canonical_bytes({"example": "café"})
    request = protected(tmp_path / "request", raw)
    output = tmp_path / "approval"

    def sign(data=raw, success=False):
        return run(
            "--owner-key",
            secret,
            "--request",
            request,
            "--approval",
            output,
            "--reviewed-sha256",
            hashlib.sha256(data).hexdigest(),
            success=success,
        )

    assert b"Request digest mismatch" in sign(b"different")
    protected(request, raw.rstrip())
    assert b"Noncanonical request" in sign(raw.rstrip())
    for malformed in (b'{"a":1,"a":2}\n', b"[]\n", b'{"a":Infinity}\n'):
        protected(request, malformed)
        sign(malformed)
    protected(request, raw)
    secret.chmod(0o644)
    assert b"Private file has unexpected owner, mode or link count" in sign()
    secret.chmod(0o600)
    link = tmp_path / "alias"
    link.symlink_to(secret)
    secret, link = link, secret
    assert b"Symlink in managed path" in sign()
    secret, link = link, secret
    assert not output.exists()
    sign(success=True)
    approval = json.loads(output.read_bytes())
    assert approval["request"] == json.loads(raw)
    assert output.read_bytes() == canonical_bytes(approval)
    assert output.stat().st_mode & 0o777 == 0o600
    key.public_key().verify(
        bytes.fromhex(approval["signature"]), b"genealogy/split-owner-approval/v1\0" + raw
    )
    sign(success=True)
    protected(output, b"private-marker")
    assert b"Conflicting approval or unsafe output path" in sign()
    assert output.read_bytes() == b"private-marker"
