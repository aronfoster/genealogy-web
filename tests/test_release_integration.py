"""Synthetic versions of the six parallel merges. No historical approvals are implied."""

import json
import sys
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
from subprocess import CalledProcessError, check_output
from types import SimpleNamespace

import pytest
import release_admission as admission
import release_integration as integration
import test_release_admission as fixtures
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from test_release_admission import (
    disposable_runner,
    install_policy,
    protected,
    repository,
)

installed = fixtures.installed
sample = fixtures.sample

# Each pair gives a change and the tip when it was reviewed. Zero is the anchor.
WEB = [(10, 0), (13, 0), (12, 0), (11, 10), (14, 11), (17, 14), (16, 14), (15, 14), (9, 15)]
DATA = [(128, 0), (130, 128), (129, 130), (132, 129), (131, 129)]


def scenario(root, schedule, edit=None):
    key = Ed25519PrivateKey.generate()
    # Reuse the GitHub transport fixture's run and job shapes.
    template, _, transport, _ = repository(root / "template", 2, key)
    repo = admission.identity(template)
    example = template["merges"][0]
    source = dict(template, merges=[])
    api = {}

    def git(*args):
        return check_output(["git", "-C", root, *args], text=True).strip()

    git("init", "-q", "-b", "main")
    git("config", "user.name", "Example")
    git("config", "user.email", "example@example.invalid")
    workflow = example["checks"][0]["path"]
    path = root / workflow
    path.parent.mkdir(parents=True)
    path.write_text("name: Example\n")
    git("add", workflow)
    git("commit", "-qm", "anchor")
    commits = {0: git("rev-parse", "HEAD")}
    source["accepted"] = commits[0]

    def record(commit):
        tree, *parents = git("show", "-s", "--format=%T %P", commit).split()
        api["git/commits/" + commit] = dict(
            sha=commit, tree=dict(sha=tree), parents=[dict(sha=p) for p in parents]
        )
        for directory in ("", ".github", ".github/workflows"):
            sha = git("rev-parse", commit + ":" + directory)
            nodes = []
            for line in git("ls-tree", sha).splitlines():
                mode, _, child, name = line.split()
                nodes.append(dict(mode=mode, sha=child, path=name))
            api["git/trees/" + sha] = dict(sha=sha, truncated=False, tree=nodes)
        return tree

    record(commits[0])
    for pull, start in schedule:
        base = commits[start]
        git("switch", "-qc", f"topic-{pull}", base)
        for name in (f"side{pull}", f"item{pull}"):
            (root / name).write_text(name)
            git("add", name)
            git("commit", "-qm", name)
        if pull == edit:
            path.write_text("name: Changed\n")
            git("commit", "-qam", "change workflow")
        head = git("rev-parse", "HEAD")
        test = git(
            "commit-tree",
            git("merge-tree", "--write-tree", base, head),
            "-p",
            base,
            "-p",
            head,
            "-m",
            "test",
        )
        record(test)
        git("switch", "-q", "main")
        git("merge", "--no-ff", "-qm", "owner", head)
        commit = commits[pull] = git("rev-parse", "HEAD")
        tree = record(commit)
        link = dict(
            number=pull,
            base=dict(ref="main", sha=base, repo=transport["pulls/1"]["base"]["repo"]),
            head=dict(sha=head, repo=transport["pulls/1"]["head"]["repo"]),
        )
        pr = api[f"pulls/{pull}"] = dict(
            **link, state="open", draft=False, merged=False, merge_commit_sha=test
        )
        entry = deepcopy(example)
        entry.update(pull=pull, commit=commit)
        for check in entry["checks"] + entry["pushes"]:
            old = check["run"]
            new = check["run"] = pull * 10 + old % 10
            push = check["event"] == "push"
            definition = (
                commit if push else base if check["event"] == "pull_request_target" else test
            )
            check["blob"] = git("rev-parse", definition + ":" + workflow)
            sha = commit if push else head
            run = api[f"actions/runs/{new}"] = dict(
                transport[f"actions/runs/{old}"],
                id=new,
                run_number=new,
                head_sha=sha,
                pull_requests=[] if push else [link],
            )
            listing = f"actions/workflows/{check['workflow']}/runs?event={check['event']}&head_sha={sha}&per_page=100"
            api[listing] = dict(total_count=1, workflow_runs=[run])
            suffix = "/attempts/1/jobs?per_page=100&page=1"
            jobs = api[f"actions/runs/{new}" + suffix] = deepcopy(
                transport[f"actions/runs/{old}" + suffix]
            )
            jobs["jobs"][0].update(id=new + 5000, run_id=new, head_sha=sha)
        entry["original_pushes"] = deepcopy(entry["pushes"])
        signed = entry["original"] = deepcopy(
            admission.review_payload(api.__getitem__, source, entry)
        )
        entry["signature"] = key.sign(admission.DOMAIN + admission.encode(signed)).hex()
        pr.update(
            merged=True,
            state="closed",
            merge_commit_sha=commit,
            merged_by=dict(id=42, login="example"),
        )
        # GitHub can keep the reviewed base on both the PR and its run links.
        pr["base"] = link["base"].copy()
        source["merges"].append(entry)
    api["commits/main"] = dict(sha=commit, commit=dict(tree=dict(sha=tree)))
    revision = dict(repository_id=repo[0], repository=repo[1], commit=commit, tree=tree)
    anchor = dict(
        id=repo[0],
        full_name=repo[1],
        owner_id=42,
        commit=commits[0],
        profiles=[admission.profile(example)],
        policy_sha256="a" * 64,
    )
    matrix = {
        lane: [{k: v for k, v in c.items() if k not in ("run", "attempt")} for c in example[lane]]
        for lane in ("checks", "pushes")
    }
    route = integration.Route(admission.profile(example), matrix, "a" * 64, True, {0: 0})
    return SimpleNamespace(
        root=root,
        api=api,
        revision=revision,
        source=source,
        anchor=anchor,
        route=route,
        commits=commits,
        key=key,
    )


def verify(case, calls, *, classify=None, execute=None, final_checks=None):
    def run(request):
        # Exercise an actual isolated read of the combined result, including both sides.
        calls.append(request)

        def git(*args):
            return check_output(["git", "-C", case.root, *args], text=True).strip()

        assert git("rev-parse", request["commit"] + "^{tree}") == request["tree"]
        assert "side" in git("ls-tree", "--name-only", request["tree"])
        return dict(request=request, run=len(calls), attempt=1, conclusion="success")

    return integration.integrated_history(
        case.api.__getitem__,
        case.revision,
        case.source,
        case.key.public_key(),
        case.anchor,
        case.root / ".git/objects",
        classify or (lambda change: case.route),
        execute or run,
        final_checks or (lambda final: ["b" * 64]),
    )


@pytest.mark.parametrize(
    "schedule,gaps",
    [(WEB, {13: [10], 12: [10, 13], 11: [13, 12], 16: [17], 15: [17, 16]}), (DATA, {131: [132]})],
)
def test_parallel_owner_merges(tmp_path, schedule, gaps):
    case = scenario(tmp_path, schedule)
    before = deepcopy(case.source)
    calls = []
    result = verify(case, calls)
    assert case.source == before
    assert len(calls) == len(gaps) + 1
    assert calls[-1]["commit"] == case.revision["commit"]
    for row in result["merges"]:
        change = row["change"]
        pull = change["original"]["pull"]
        assert change["intervening"] == [case.commits[n] for n in gaps.get(pull, [])]
        assert (change["tree"] != change["original"]["tree"]) == (pull in gaps)
        if pull in gaps:
            (receipt,) = row["integration"]
            assert receipt["request"]["commit"] == case.commits[pull]
            assert receipt["request"]["check"] == integration.digest(
                case.route.integrated["checks"][1]
            )
        else:
            assert row["integration"] == []


@pytest.mark.parametrize("record", ["pull", "run"])
def test_intermediate_base_stops_despite_verified_history(tmp_path, record):
    # Reviewed on 0, then main moved to 10 and 13 before the merge.
    case = scenario(tmp_path, WEB[:3])
    if record == "pull":
        base = case.api["pulls/12"]["base"]
    else:
        run = case.api["actions/runs/120"]
        run["pull_requests"] = deepcopy(run["pull_requests"])
        base = run["pull_requests"][0]["base"]
    for accepted in (0, 13):
        base["sha"] = case.commits[accepted]
        assert verify(case, [])
    base["sha"] = case.commits[10]
    calls = []
    with pytest.raises(ValueError, match="release evidence mismatch"):
        verify(case, calls)
    assert not calls


@pytest.fixture(scope="module")
def small(tmp_path_factory):
    return scenario(tmp_path_factory.mktemp("parallel"), WEB[:2])


@pytest.fixture
def case(small):
    return SimpleNamespace(**{k: deepcopy(v) if k != "key" else v for k, v in vars(small).items()})


@pytest.mark.parametrize(
    "fault",
    [
        "direct",
        "owner",
        "head",
        "target",
        "workflow",
        "attempt",
        "push",
        "superseded",
        "tree",
        "tip",
        "base",
        "signature",
        "scope",
        "profile",
        "missing",
    ],
)
def test_reject(case, fault):
    first, last = case.source["merges"]
    pr = case.api["pulls/13"]
    if fault == "direct":
        case.source["merges"].pop(0)
    elif fault == "owner":
        case.api["pulls/10"]["merged_by"]["id"] = 43
    elif fault == "head":
        pr["head"]["sha"] = "a" * 40
    elif fault == "target":
        pr["base"]["ref"] = "other"
    elif fault == "workflow":
        first["checks"][0]["blob"] = "a" * 40
    elif fault == "attempt":
        case.api["actions/runs/100"]["run_attempt"] = 2
    elif fault == "push":
        case.api["actions/runs/131"]["conclusion"] = "failure"
    elif fault == "superseded":
        listing = next(
            v
            for k, v in case.api.items()
            if k.startswith("actions/workflows/") and v["workflow_runs"][0]["id"] == 130
        )
        listing.update(total_count=2)
        listing["workflow_runs"].append(
            dict(id=999, run_number=999, display_title="validation", event="pull_request")
        )
    elif fault == "tree":
        case.api["git/commits/" + last["commit"]]["tree"]["sha"] = last["original"]["tree"]
    elif fault == "tip":
        case.api["commits/main"]["sha"] = first["commit"]
    elif fault == "base":
        last["original"]["base"] = first["original"]["head"]
        last["signature"] = case.key.sign(
            admission.DOMAIN + admission.encode(last["original"])
        ).hex()
    elif fault == "signature":
        last["signature"] = "00" * 64
    elif fault == "scope":
        case.route = replace(case.route, within_scope=False)
    elif fault == "profile":
        case.anchor["profiles"] = []
    elif fault == "missing":
        last["pushes"] = []
    with pytest.raises(
        InvalidSignature
        if fault == "signature"
        else integration.ScopeReviewRequired
        if fault == "scope"
        else ValueError
    ):
        verify(case, [])


@pytest.mark.parametrize("fault", ["failed", "stale", "wrong-check", "failed-final"])
def test_executor_failure(case, fault):
    def execute(request):
        if fault == "stale":
            request["tree"] = case.source["merges"][-1]["original"]["tree"]
        if fault == "wrong-check":
            request["check"] = "f" * 64
        failed = fault == "failed" or (fault == "failed-final" and "parent" not in request)
        return dict(
            request=request, run=1, attempt=1, conclusion="failure" if failed else "success"
        )

    with pytest.raises(ValueError):
        verify(case, [], execute=execute)


def test_unexpected_tree_and_conflict(tmp_path):
    case = scenario(tmp_path, WEB[:2])

    def git(*args):
        return check_output(["git", "-C", tmp_path, *args], text=True).strip()

    base, parent = case.commits[0], case.commits[10]
    head = case.source["merges"][-1]["original"]["head"]
    objects = tmp_path / ".git/objects"

    def forged(second):
        return git(
            "commit-tree",
            git("rev-parse", parent + "^{tree}"),
            "-p",
            parent,
            "-p",
            second,
            "-m",
            "unexpected",
        )

    with pytest.raises(ValueError):
        integration.replay(objects, base, head, parent, forged(head))
    git("switch", "-qc", "conflict", base)
    (tmp_path / "item10").write_text("incompatible")
    git("add", "item10")
    git("commit", "-qm", "conflict")
    conflict = git("rev-parse", "HEAD")
    with pytest.raises(CalledProcessError):
        integration.replay(objects, base, conflict, parent, forged(conflict))


def test_replay_rejects_changed_file_delta_despite_clean_merge(tmp_path):
    def git(*args):
        return check_output(["git", "-C", tmp_path, *args], text=True).strip()

    def commit(name, text):
        (tmp_path / name).write_text(text)
        git("add", name)
        git("commit", "-qm", name)
        return git("rev-parse", "HEAD")

    git("init", "-q", "-b", "main")
    git("config", "user.name", "Example")
    git("config", "user.email", "example@example.invalid")
    base = commit("story", "first\nmiddle\nlast\n")
    git("switch", "-qc", "topic")
    head = commit("story", "reviewed\nmiddle\nlast\n")
    git("switch", "-q", "main")

    def replay(parent):
        tree = git("merge-tree", "--write-tree", parent, head)
        merged = git("commit-tree", tree, "-p", parent, "-p", head, "-m", "merge")
        paths = []
        integration.replay(tmp_path / ".git/objects", base, head, parent, merged, paths=paths)
        return paths

    assert replay(commit("other", "independent\n")) == ["story"]
    # Git combines the two edits, but the reviewed old and new story blobs both changed.
    parent = commit("story", "first\nmiddle\nconcurrent\n")
    with pytest.raises(ValueError, match="release evidence mismatch"):
        replay(parent)


def test_installed_replay_preserves_names_and_rejects_nonregular_changes(tmp_path):
    case = scenario(tmp_path, WEB[:1])
    base, parent = case.commits[0], case.commits[10]

    def git(*args):
        return check_output(["git", "-C", tmp_path, *args], text=True).strip()

    git("switch", "-qc", "names", base)
    (tmp_path / "path\rname").write_text("example")
    git("add", "path\rname")
    git("commit", "-qm", "regular")

    def inspect():
        head = git("rev-parse", "HEAD")
        tree = git("merge-tree", "--write-tree", parent, head)
        merged = git("commit-tree", tree, "-p", parent, "-p", head, "-m", "merge")
        changed = []
        integration.replay(tmp_path / ".git/objects", base, head, parent, merged, paths=changed)
        return changed

    assert inspect() == ["path\rname"]
    (tmp_path / "alias").symlink_to("path\rname")
    git("add", "alias")
    git("commit", "-qm", "link")
    with pytest.raises(ValueError):
        inspect()


def test_no_dispatch_on_unverified_unchanged_tree(case):
    case.source["merges"] = []
    case.revision.update(commit=case.anchor["commit"], tree="a" * 40)
    case.api["commits/main"] = dict(
        sha=case.anchor["commit"], commit=case.api["git/commits/" + case.anchor["commit"]]
    )
    calls = []
    with pytest.raises(ValueError):
        verify(case, calls)
    assert calls == []


@pytest.mark.parametrize("bad_blob", [True, False])
def test_added_integrated_requirement(case, bad_blob):
    matrix = deepcopy(case.route.integrated)
    extra = dict(matrix["checks"][0], workflow=99)
    if bad_blob:
        extra["blob"] = "0" * 40
    matrix["checks"].append(extra)
    case.anchor["profiles"].append(admission.profile(matrix))

    def classify(change):
        if change["parent"] == case.commits[10]:
            return replace(case.route, integrated=matrix)
        return case.route

    calls = []
    if bad_blob:
        with pytest.raises(ValueError):
            verify(case, calls, classify=classify)
        assert calls == []
    else:
        verify(case, calls, classify=classify)
        assert [c["check"] for c in calls] == [
            integration.digest(c) for c in matrix["checks"][1:]
        ] + ["b" * 64]


def test_superseded_during_execution(case):
    def execute(request):
        case.api["actions/runs/100"]["run_attempt"] = 2
        return dict(request=request, run=1, attempt=1, conclusion="success")

    with pytest.raises(ValueError):
        verify(case, [], execute=execute)


def test_stale_policy(case):
    case.anchor["policy_sha256"] = "0" * 64
    with pytest.raises(ValueError):
        verify(case, [])


def test_missing_installed_policy_rejects_parallel(case):
    from release_qualification import Qualification

    with pytest.raises(KeyError):
        Qualification(case.anchor)


@pytest.mark.parametrize("wrong_blob", [False, True])
def test_original_checks_survive_dropped_test_merge(case, wrong_blob):
    entry = case.source["merges"][-1]
    signed = entry["original"]
    del case.api["git/trees/" + signed["tree"]]
    if wrong_blob:
        entry["checks"][0]["blob"] = signed["results"][0]["check"]["blob"] = "0" * 40
        entry["signature"] = case.key.sign(admission.DOMAIN + admission.encode(signed)).hex()
        with pytest.raises(ValueError):
            integration.verify_change(
                case.api.__getitem__,
                case.source,
                entry,
                case.key.public_key(),
                [case.commits[0], case.commits[10]],
                case.root / ".git/objects",
            )
    else:
        verify(case, [])


@pytest.mark.parametrize("wrong_target", [False, True])
def test_target_reads_parent_even_when_merge_changes_workflow(tmp_path, wrong_target):
    case = scenario(tmp_path, WEB[:2], edit=13)
    entry = case.source["merges"][-1]
    matrix = deepcopy(case.route.integrated)
    changed = entry["checks"][0]["blob"]
    assert changed != entry["checks"][1]["blob"]
    matrix["checks"][0]["blob"] = matrix["pushes"][0]["blob"] = changed
    if wrong_target:
        matrix["checks"][1]["blob"] = changed
    route = replace(case.route, original_profile=admission.profile(entry), integrated=matrix)
    case.anchor["profiles"].extend([route.original_profile, admission.profile(matrix)])

    def classify(change):
        return route if change["original"]["pull"] == 13 else case.route

    if wrong_target:
        with pytest.raises(ValueError):
            verify(case, [], classify=classify)
    else:
        verify(case, [], classify=classify)


@pytest.mark.parametrize("policy", [None, "bad", "a" * 64])
def test_unchanged_policy_binding(case, policy):
    case.source["merges"] = []
    case.source["accepted"] = case.anchor["commit"] = case.revision["commit"]
    calls = []
    if policy is None:
        del case.anchor["policy_sha256"]
    else:
        case.anchor["policy_sha256"] = policy
    if policy == "a" * 64:
        decision = verify(case, calls)
        assert decision["policy"] == calls[0]["policy"] == policy
        assert not decision["merges"]
    else:
        with pytest.raises(ValueError):
            verify(case, calls)
        assert not calls


@pytest.mark.parametrize(
    "mapping", [{False: 0}, {0: False}, {2: 0}, {0: 1}, {-1: 0}, {0: -1}, {0.0: 0}]
)
def test_invalid_equivalence(case, mapping):
    case.route = replace(case.route, equivalents=mapping)
    with pytest.raises(ValueError):
        verify(case, [])


def test_final_checks_required_before_dispatch(case):
    calls = []
    with pytest.raises(ValueError):
        verify(case, calls, final_checks=lambda _: [])
    assert not calls


def test_runner_matches_unsigned_linux_peer_uid(tmp_path, monkeypatch):
    import struct
    from unittest.mock import MagicMock

    import release_qualification

    uid = 2**31 + 1
    anchor = dict(runner_socket=str(tmp_path / "runner"), runner_uid=uid)
    receipt = dict(request={}, run=1, attempt=1, conclusion="success")
    socket = MagicMock()
    client = socket.return_value.__enter__.return_value
    client.getsockopt.return_value = struct.pack("iII", 1, uid, 2)
    client.recv.side_effect = [admission.encode(receipt), b""]
    monkeypatch.setattr(release_qualification.socket, "socket", socket)
    assert release_qualification.runner(anchor, {}, lookup=True) == receipt
    with pytest.raises(ValueError):
        release_qualification.runner(dict(anchor, runner_uid=1), {}, lookup=True)
    client.sendall.assert_called_once()


def test_runner_deadline_spans_requests_and_trickle(tmp_path, monkeypatch):
    import struct
    from unittest.mock import MagicMock

    import release_qualification as q

    now = 0
    monkeypatch.setattr(q, "monotonic", lambda: now)
    sock = MagicMock()
    client = sock.return_value.__enter__.return_value
    client.getsockopt.return_value = struct.pack("iII", 1, 42, 2)
    monkeypatch.setattr(q.socket, "socket", sock)
    receipt = admission.encode(dict(request={}, run=1, attempt=1, conclusion="success"))
    chunks = iter([receipt, b"", receipt[:1], receipt[1:], b""])

    def receive(size):
        nonlocal now
        now += 30
        return next(chunks)

    client.recv.side_effect = receive
    anchor = dict(runner_socket=str(tmp_path / "runner"), runner_uid=42)
    with pytest.raises(TimeoutError), q.runner_budget():
        q.runner(anchor, {}, lookup=False)
        q.runner(anchor, {}, lookup=True)
    assert client.recv.call_count == 4
    assert client.settimeout.call_args.args == (30,)


@pytest.mark.parametrize("invalidate_before_seal", [True, False])
def test_guarded_rehearsal(candidate, tmp_path, invalidate_before_seal):
    import sqlite3
    from contextlib import closing

    import release_rehearsal as r

    index, ledger = tmp_path / "index", tmp_path / "ledger"
    r.initialize(index, ledger)
    config, sources, website, records, anchors = candidate.values
    events = []
    pending = dict(request={"other": True}, run=1, attempt=1, conclusion="queued")
    r.update(index, pending)

    def blocked():
        assert r.current(index, pending["request"]) == pending
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            r.rehearse(index, ledger, pytest.fail, approval, None, {}, 2, pytest.fail)
        for change in (
            dict(pending, attempt=2),
            dict(pending, conclusion="success"),
            dict(pending, conclusion="invalidated"),
        ):
            with pytest.raises(sqlite3.OperationalError, match="locked"):
                r.update(index, change)

    class Registration:
        def __init__(self):
            self.website = website.__getitem__
            self.records = SimpleNamespace(api=records.__getitem__)

        def authorize(self, approval, key):
            events.append(("authorize", self))
            blocked()
            key.verify(bytes.fromhex(approval["signature"]), admission.encode(approval["request"]))
            return config

        def sources(self, *args):
            events.append(("sources", self))
            if self.admission_lookup:
                blocked()
            return deepcopy(sources)

    cls = admission.admitted_controller(Registration, lambda: anchors)
    authority = candidate.authority
    request = dict(cls().sources(config, authority, {}, 2), authority=authority)
    approval = dict(
        request=request, signature=candidate.owner.sign(admission.encode(request)).hex()
    )
    for receipt in candidate.executor.receipts.values():
        r.update(index, dict(receipt, conclusion="queued"))
        r.update(index, receipt)

    def attempt(envelope, seal):
        events.clear()
        return r.rehearse(index, ledger, cls, envelope, candidate.owner.public_key(), {}, 2, seal)

    def interrupt(identity):
        blocked()
        # A separate runner process can still read, but cannot invalidate.
        check_output(
            [
                sys.executable,
                "-c",
                """
import json, sqlite3, sys
from pathlib import Path
from release_rehearsal import current, update
index, receipt = Path(sys.argv[1]), json.loads(sys.argv[2])
assert current(index, receipt["request"]) == receipt
try:
    update(index, dict(receipt, conclusion="invalidated"))
except sqlite3.OperationalError as error:
    assert error.sqlite_errorcode == sqlite3.SQLITE_BUSY
else:
    raise AssertionError("writer bypassed reservation")
""",
                index,
                json.dumps(receipt),
            ],
            cwd=Path(admission.__file__).parent,
            timeout=10,
        )
        with closing(sqlite3.connect(ledger)) as db:
            assert db.execute("SELECT approval, seal FROM slot").fetchall() == [(identity, None)]
        raise InterruptedError

    with disposable_runner(current=lambda req: r.current(index, req)) as executor:
        for role in ("software", "data"):
            anchors[role]["runner_socket"] = executor.path
        with pytest.raises(InvalidSignature):
            attempt(dict(approval, signature="00" * 64), pytest.fail)
        assert [name for name, _ in events] == ["authorize"]
        assert not executor.calls
        with closing(sqlite3.connect(ledger)) as db:
            assert not db.execute("SELECT * FROM slot").fetchall()
        for _ in range(2):
            with pytest.raises(InterruptedError):
                attempt(approval, interrupt)
            assert events == [("authorize", events[0][1]), ("sources", events[0][1])]
            assert {call["operation"] for call in executor.calls} == {"current"}
            executor.calls.clear()
        if invalidate_before_seal:
            r.update(index, dict(receipt, conclusion="invalidated"))
            with pytest.raises(ValueError):
                attempt(approval, pytest.fail)
            assert [name for name, _ in events] == ["authorize"]
            assert {call["operation"] for call in executor.calls} == {"current"}
            return
        assert attempt(approval, lambda _: b"first") == b"first"
        executor.calls.clear()
        r.update(index, dict(receipt, conclusion="invalidated"))
        with pytest.raises(ValueError):
            r.update(index, receipt)
        assert attempt(approval, pytest.fail) == b"first"
        assert not events and not executor.calls
        with pytest.raises(ValueError):
            attempt(dict(approval, signature="00" * 64), pytest.fail)
        assert not events and not executor.calls


def parallel_policy(case):
    install_policy(
        case.anchor,
        case.root,
        case.source["merges"],
        changed=lambda e: [f"item{e['pull']}", f"side{e['pull']}"],
    )
    policy = case.anchor["qualification"]
    for scope in policy["reviews"].values():
        scope["equivalents"] = [[0, 0]]
    case.anchor["policy_sha256"] = integration.digest(policy)


def open_parallel(case):
    entry = case.source["merges"].pop()
    commit = entry.pop("commit")
    signed = entry["original"]
    parent = case.commits[10]
    api = case.api
    test = check_output(
        [
            "git",
            "-C",
            case.root,
            "commit-tree",
            case.revision["tree"],
            "-p",
            parent,
            "-p",
            signed["head"],
            "-m",
            "new test",
        ],
        text=True,
    ).strip()
    api["git/commits/" + test] = dict(api["git/commits/" + commit], sha=test)
    api["commits/main"] = dict(sha=parent, commit=api["git/commits/" + parent])
    api["pulls/13"].update(state="open", merged=False, merge_commit_sha=test)
    return dict(
        source=case.source,
        entry=entry,
        test_merge=test,
        **{k: signed[k] for k in ("base", "head", "tree")},
    )


@pytest.mark.parametrize("pr_base", [0, 10])
@pytest.mark.parametrize("link_base", [0, 10])
def test_before_uses_test_parents_despite_mutable_base_metadata(case, pr_base, link_base):
    import release_review

    parallel_policy(case)
    request = open_parallel(case)
    register = dict(data=case.anchor, reviewer=case.key.public_key().public_bytes_raw().hex())
    case.api["pulls/13"]["base"]["sha"] = case.commits[pr_base]
    for check in request["entry"]["checks"]:
        link = case.api[f"actions/runs/{check['run']}"]["pull_requests"][0]
        link["base"]["sha"] = case.commits[link_base]
    original = deepcopy(request)
    result = release_review.review(case.api.__getitem__, register, "data", request, "before")
    assert result["main"] == case.commits[10] != request["base"]
    assert request == original


@pytest.mark.parametrize(
    "fault",
    [
        "stale-test",
        "api-parent",
        "pr-base",
        "late-base",
        "link-base",
        "link-head",
        "link-repo",
        "link-target",
        "missing-link",
        "late-main",
    ],
)
def test_before_rejects_unverified_parallel_merge(case, fault):
    import release_review

    parallel_policy(case)
    request = open_parallel(case)
    register = dict(data=case.anchor, reviewer=case.key.public_key().public_bytes_raw().hex())
    api = case.api
    pr = api["pulls/13"]
    run = api["actions/runs/130"]
    link = deepcopy(run["pull_requests"][0])
    run["pull_requests"] = [link]
    if fault == "stale-test":
        # Both the request and GitHub point to the original, still clean test merge.
        pr["merge_commit_sha"] = request["test_merge"] = next(
            v["sha"]
            for k, v in api.items()
            if k.startswith("git/commits/")
            and v["parents"] == [dict(sha=request["base"]), dict(sha=request["head"])]
        )
    elif fault == "api-parent":
        api["git/commits/" + request["test_merge"]]["parents"][0]["sha"] = request["base"]
    elif fault == "pr-base":
        pr["base"]["sha"] = "f" * 40
    elif fault == "link-base":
        link["base"]["sha"] = "f" * 40
    elif fault == "link-head":
        link["head"]["sha"] = case.commits[10]
    elif fault == "link-repo":
        link["base"]["repo"]["id"] += 1
    elif fault == "link-target":
        link["base"]["ref"] = "other"
    elif fault == "missing-link":
        run["pull_requests"] = []

    reads = 0

    def get(path):
        nonlocal reads
        if path == "pulls/13":
            reads += 1
            if reads == 2 and fault == "late-base":
                return dict(pr, base=dict(pr["base"], sha="f" * 40))
        if path == "commits/main" and reads == 2 and fault == "late-main":
            return dict(api[path], sha="f" * 40)
        return api[path]

    with pytest.raises(ValueError):
        release_review.review(get, register, "data", request, "before")
    if fault.startswith("late-"):
        assert reads == 2


@pytest.mark.parametrize(
    "fault",
    [
        None,
        "check-blob",
        "push-blob",
        "check-event",
        "push-event",
        "duplicate-push",
        "check-index",
        "push-index",
        "negative-index",
        "boolean-index",
    ],
)
def test_before_rejects_unusable_parallel_route(case, fault):
    import release_review

    parallel_policy(case)
    policy = case.anchor["qualification"]
    latest = policy["reviews"][integration.digest(case.source["merges"][-1]["original"])]
    matrix = deepcopy(latest["matrix"])
    pairs = [[0, 0]]
    if fault == "check-blob":
        matrix["checks"][0]["blob"] = "a" * 40
    elif fault == "push-blob":
        matrix["pushes"][0]["blob"] = "a" * 40
    elif fault == "check-event":
        matrix["checks"][0]["event"] = "push"
    elif fault == "push-event":
        matrix["pushes"][0]["event"] = "pull_request"
    elif fault == "duplicate-push":
        matrix["pushes"] *= 2
    elif fault == "check-index":
        pairs = [[len(matrix["checks"]), 0]]
    elif fault == "push-index":
        pairs = [[0, len(matrix["pushes"])]]
    elif fault == "negative-index":
        pairs = [[0, -1]]
    elif fault == "boolean-index":
        pairs = [[0, False]]
    latest["parallel"] = dict(matrix=matrix, equivalents=pairs)
    case.anchor["profiles"].append(admission.profile(matrix))
    case.anchor["policy_sha256"] = integration.digest(policy)
    request = open_parallel(case)
    register = dict(data=case.anchor, reviewer=case.key.public_key().public_bytes_raw().hex())

    def before():
        return release_review.review(case.api.__getitem__, register, "data", request, "before")

    if fault is None:
        assert before()["planned_pushes"] == matrix["pushes"]
    else:
        with pytest.raises(ValueError, match="release evidence mismatch"):
            before()


def test_before_reports_absent_dependencies_without_refusing(case):
    import release_review

    parallel_policy(case)
    policy = case.anchor["qualification"]
    latest = policy["reviews"][integration.digest(case.source["merges"][-1]["original"])]
    request = open_parallel(case)
    register = dict(data=case.anchor, reviewer=case.key.public_key().public_bytes_raw().hex())

    def before(*dependencies):
        latest["dependencies"] = list(dependencies)
        case.anchor["policy_sha256"] = integration.digest(policy)
        return release_review.review(case.api.__getitem__, register, "data", request, "before")

    # An existing file, a directory and a file added by the reviewed change are known.
    known = (".github/workflows/test.yml", ".github", "item13")
    assert before(*known)["absent_dependencies"] == []
    planned = ("planned/file", ".github/workflows/tset.yml")
    assert before(*known, *planned)["absent_dependencies"] == sorted(planned)
    for wildcard in ("item1*", "item1?", "item[1]0"):
        with pytest.raises(ValueError, match="release evidence mismatch"):
            before(wildcard)
    # Real interactions still stop, whether the dependency is a file or directory.
    with pytest.raises(integration.ScopeReviewRequired, match="interacting changes"):
        before("item10")


def test_deleted_dependency_is_known(tmp_path):
    case = scenario(tmp_path, WEB[:1])

    def git(*args):
        return check_output(["git", "-C", tmp_path, *args], text=True).strip()

    parent = case.commits[10]
    git("switch", "-qc", "delete", parent)
    git("rm", "-q", "item10")
    git("commit", "-qm", "delete")
    head = git("rev-parse", "HEAD")
    merged = git("commit-tree", head + "^{tree}", "-p", parent, "-p", head, "-m", "merge")
    names = set()
    integration.replay(tmp_path / ".git/objects", parent, head, parent, merged, names=names)
    assert {"item10", "side10", ".github/workflows"} <= names


def test_installed_parallel_review(case, installed, tmp_path):
    parallel_policy(case)
    policy = case.anchor["qualification"]
    latest = policy["reviews"][integration.digest(case.source["merges"][-1]["original"])]
    matrix = deepcopy(latest["matrix"])
    matrix["pushes"][0]["jobs"]["validation"].append(["additional check", "success"])
    matrix["checks"].append(dict(matrix["checks"][0], workflow=99))
    latest["parallel"] = dict(matrix=matrix, equivalents=[[0, 0]])
    case.anchor["profiles"].append(admission.profile(matrix))
    case.anchor["policy_sha256"] = integration.digest(policy)
    run, directory, _ = installed("review")
    # Git replay must use the test's scratch volume, not fall back to /tmp.
    git = tmp_path / "git"
    real_git = git.resolve()
    git.unlink()
    git.write_text(f"""#!{sys.executable} -I
import os,sys
from pathlib import Path
assert Path.cwd().is_relative_to({str(tmp_path.resolve())!r})
os.execv({str(real_git)!r}, ['git', *sys.argv[1:]])
""")
    git.chmod(0o700)
    register = protected(
        tmp_path / "register",
        admission.encode(
            dict(data=case.anchor, reviewer=case.key.public_key().public_bytes_raw().hex())
        ),
    )
    api = case.api
    tip = api["commits/main"]
    request = open_parallel(case)
    entry = request["entry"]
    signed = entry["original"]
    gh = tmp_path / "gh"
    gh.write_text(f"""#!{sys.executable} -I
import json,sys
assert sys.argv[1:6] == ['api','--hostname','github.com','--method','GET']
with open('api.json') as f:
    print(json.dumps(json.load(f)[sys.argv[6].removeprefix('repos/example/template/')]))
""")
    gh.chmod(0o700)

    def invoke(mode, **kwargs):
        protected(tmp_path / "api.json", admission.encode(api))
        protected(tmp_path / "request", admission.encode(request))
        return run(mode, "data", "request", "--register", register, **kwargs)

    plan = json.loads(invoke("before"))
    assert plan["main"] == case.commits[10] and plan["planned_pushes"] == matrix["pushes"]
    request["tree"] = case.revision["tree"]
    invoke("before", success=False)
    request["tree"] = signed["tree"]
    api["commits/main"] = tip
    api["pulls/13"].update(state="closed", merged=True, merge_commit_sha=case.commits[13])
    entry["commit"] = case.commits[13]
    invoke("after", success=False)  # The planned original push no longer suffices.
    old = deepcopy(entry["original_pushes"])
    entry["pushes"] = [dict(plan["planned_pushes"][0], run=131, attempt=1)]
    invoke("after", success=False)  # The additional step must have actually run.
    api["actions/runs/131/attempts/1/jobs?per_page=100&page=1"]["jobs"][0]["steps"].append(
        dict(name="additional check", status="completed", conclusion="success")
    )
    assert json.loads(invoke("after"))["pending_integration"] == 2
    assert entry["original_pushes"] == old
    for name in ("release_integration.py", "release_qualification.py"):
        module = directory / name
        raw = module.read_bytes()
        module.write_bytes(b"raise SystemExit(0)")
        invoke("after", success=False, installation_error=True)
        module.write_bytes(raw)


@pytest.fixture
def candidate(case, sample):
    # A records-only candidate: approved software stays at its authenticated anchor.
    values, owner, _ = sample
    config, sources, website, _, anchors = deepcopy(values)
    config["admission"]["software"]["merges"] = []
    sources["software"] = sources["recovery"]
    accepted = sources["software"]["commit"]
    website["commits/main"] = dict(sha=accepted, commit=website["git/commits/" + accepted])
    config["admission"]["reviewer"] = anchors["reviewer"] = (
        case.key.public_key().public_bytes_raw().hex()
    )
    config["admission"]["data"] = case.source
    sources["data"] = case.revision
    parallel_policy(case)
    anchors["data"] = case.anchor
    with disposable_runner() as executor:
        for role in ("software", "data"):
            anchors[role].update(
                runner_socket=executor.path, runner_uid=values[-1]["data"]["runner_uid"]
            )
        yield SimpleNamespace(
            values=(config, sources, website, case.api, anchors),
            owner=owner,
            executor=executor,
            authority=dict(predecessor="previous", recovery_issuer="0" * 64),
        )


@pytest.mark.parametrize("mode", ["after", "admit"])
@pytest.mark.parametrize("fault", [None, "base", "ref", "head"])
def test_replayed_run_links_may_follow_actual_parent(candidate, case, mode, fault):
    import release_review

    first, entry = case.source["merges"]
    parent = first["commit"]
    signed = entry["original"]
    assert parent != signed["base"]
    case.api["pulls/13"]["base"]["sha"] = parent
    for check in entry["checks"]:
        run = case.api[f"actions/runs/{check['run']}"]
        run["pull_requests"] = deepcopy(run["pull_requests"])
        run["pull_requests"][0]["base"]["sha"] = parent
    link = case.api["actions/runs/132"]["pull_requests"][0]
    # Even current main (the merge itself) cannot replace its verified first parent.
    if fault == "base":
        link["base"]["sha"] = entry["commit"]
    elif fault == "ref":
        link["base"]["ref"] = "other"
    elif fault == "head":
        link["head"]["sha"] = parent

    def verify_links():
        if mode == "after":
            request = dict(
                source=dict(case.source, merges=[first]),
                entry=entry,
                **{k: signed[k] for k in ("base", "head", "tree")},
            )
            result = release_review.review(
                case.api.__getitem__, candidate.values[-1], "data", request, "after"
            )
            assert result["main"] == entry["commit"]
        else:
            result = json.loads(fixtures.controller(candidate.values)())
            change = result["admission"]["decisions"]["data"]["merges"][-1]["change"]
            assert change["parent"] == parent and change["original"] == signed

    if fault is None:
        verify_links()
    else:
        with pytest.raises(ValueError, match="release evidence mismatch"):
            verify_links()
        assert not candidate.executor.calls


@pytest.mark.parametrize("fault", ["sha", "ref"])
@pytest.mark.parametrize("capture", [True, False])
def test_unreplayed_payload_requires_exact_link_base(case, capture, fault):
    entry = case.source["merges"][0]
    if capture:
        case.api["pulls/10"].update(state="open", merged=False)
    assert admission.review_payload(case.api.__getitem__, case.source, entry, capture=capture)
    run = case.api["actions/runs/100"]
    run["pull_requests"] = deepcopy(run["pull_requests"])  # The PR's own base stays valid.
    run["pull_requests"][0]["base"][fault] = entry["commit"] if fault == "sha" else "other"
    with pytest.raises(ValueError, match="release evidence mismatch"):
        admission.review_payload(case.api.__getitem__, case.source, entry, capture=capture)


def test_installed_admission_reserved_retry(candidate, installed, tmp_path):
    import hashlib

    run, directory, package = installed("admit")
    sign, _, _ = installed("approve")
    assert not (directory / "release_owner.py").exists()
    # Only the external registration API and its fixed register location are
    # replaced. The installed verifier, Git, owner command and socket are real.
    (package.parent / "split_registration.py").write_text("""
import json, sys
from pathlib import Path
from types import SimpleNamespace
import release_documents
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from genealogy.model import canonical_bytes

config, sources, website, records, anchors = json.loads(Path('inputs').read_bytes())
release_documents.private_read = lambda path, **kw: canonical_bytes(anchors)
authority = json.loads(Path('authority').read_bytes())

class Controller:
    website = staticmethod(website.__getitem__)
    records = SimpleNamespace(api=records.__getitem__)
    def sources(self, *args):
        return dict(sources)
    def authorize(self, approval, key):
        key.verify(bytes.fromhex(approval['signature']),
                   b'genealogy/split-owner-approval/v1\\0' + canonical_bytes(approval['request']))
        return config

def main():
    instance = Controller()
    if sys.argv[1] == 'retry':
        approval = json.loads(Path('approval').read_bytes())
        key = Ed25519PublicKey.from_public_bytes(bytes.fromhex(config['owner_key']))
        instance.authorize(approval, key)
    result = instance.sources(config, authority, {}, 2)
    if sys.argv[1] == 'retry':
        assert result['admission'] == approval['request']['admission']
    sys.stdout.buffer.write(canonical_bytes(dict(result, authority=authority)))
""")
    protected(tmp_path / "inputs", admission.encode(candidate.values))
    protected(tmp_path / "authority", admission.encode(candidate.authority))
    proposal = run("propose")
    decisions = json.loads(proposal)["admission"]["decisions"]
    assert not decisions["software"]["merges"]
    assert all(len(d["final"]) == 1 for d in decisions.values())
    last = decisions["data"]["merges"][-1]
    assert last["change"]["intervening"] == [last["target"]["parent"]]
    assert last["equivalents"] == [[0, 0]]
    (receipt,) = last["integration"]
    assert (
        receipt["request"]["tree"] == last["change"]["tree"] != last["change"]["original"]["tree"]
    )
    key = protected(tmp_path / "owner", candidate.owner.private_bytes_raw())
    request = protected(tmp_path / "request", proposal)
    sign(
        "--owner-key",
        key,
        "--request",
        request,
        "--approval",
        tmp_path / "approval",
        "--reviewed-sha256",
        hashlib.sha256(proposal).hexdigest(),
    )
    candidate.executor.calls.clear()
    assert run("retry") == proposal
    assert all(call["operation"] == "current" for call in candidate.executor.calls)
    (directory / "release_qualification.py").unlink()
    run("retry", success=False, installation_error=True)


@pytest.mark.parametrize("stage", ["authorize", "reserve"])
@pytest.mark.parametrize("fault", ["integration", "final", "policy", "push", "owner", "authority"])
def test_signed_decision_cannot_drift(candidate, stage, fault):
    config, sources, website, records, anchors = candidate.values
    authority = candidate.authority

    class Registration:
        def __init__(self):
            self.website = website.__getitem__
            self.records = SimpleNamespace(api=records.__getitem__)

        def sources(self, *args):
            return deepcopy(sources)

        def authorize(self, approval, key):
            key.verify(approval["signature"], admission.encode(approval["request"]))
            return config

    cls = admission.admitted_controller(Registration, lambda: anchors)
    request = dict(cls().sources(config, authority, {}, 2), authority=authority)
    instance = cls()

    def authorize():
        approval = dict(request=request, signature=candidate.owner.sign(admission.encode(request)))
        instance.authorize(approval, candidate.owner.public_key())

    if stage == "reserve":
        authorize()
    if fault in ("integration", "final"):
        for receipt in candidate.executor.receipts.values():
            if ("parent" in receipt["request"]) == (fault == "integration"):
                receipt["attempt"] += 1
    elif fault == "policy":
        anchors["data"]["qualification"]["reviews"].clear()
    elif fault == "push":
        records["actions/runs/131"]["conclusion"] = "failure"
    elif fault == "owner":
        records["pulls/10"]["merged_by"]["id"] += 1
    elif fault == "authority":
        authority["epoch"] = 2
    candidate.executor.calls.clear()
    with pytest.raises(ValueError):
        if stage == "authorize":
            authorize()
        else:
            instance.sources(config, authority, {}, 2)
    assert all(call["operation"] == "current" for call in candidate.executor.calls)


@pytest.mark.parametrize("fault", ["signature", "evidence"])
def test_failed_authorization_clears_earlier_approval(candidate, fault):
    config, sources, website, records, anchors = candidate.values
    authority = candidate.authority

    class Registration:
        def __init__(self):
            self.website = website.__getitem__
            self.records = SimpleNamespace(api=records.__getitem__)

        def sources(self, *args):
            return deepcopy(sources)

        def authorize(self, approval, key):
            key.verify(approval["signature"], admission.encode(approval["request"]))
            return config

    instance = admission.admitted_controller(Registration, lambda: anchors)()
    request = dict(instance.sources(config, authority, {}, 2), authority=authority)
    approval = dict(request=request, signature=candidate.owner.sign(admission.encode(request)))
    key = candidate.owner.public_key()
    instance.authorize(approval, key)
    assert instance.approved == admission.encode(request["admission"])
    candidate.executor.receipts.clear()
    candidate.executor.calls.clear()
    if fault == "signature":
        approval["signature"] = bytes(64)
        error = InvalidSignature
    else:
        records["actions/runs/131"]["conclusion"] = "failure"
        error = ValueError
    with pytest.raises(error):
        instance.authorize(approval, key)
    assert instance.approved is None
    with pytest.raises(ValueError):
        instance.sources(config, authority, {}, 2)
    assert all(call["operation"] == "current" for call in candidate.executor.calls)


@pytest.mark.parametrize("evidence", [True, False])
def test_nested_sources_cannot_start_work_during_authorization(candidate, evidence):
    config, sources, website, records, anchors = candidate.values
    authority = candidate.authority
    nested = []

    class Registration:
        def __init__(self):
            self.website = website.__getitem__
            self.records = SimpleNamespace(api=records.__getitem__)

        def sources(self, *args):
            return deepcopy(sources)

        def authorize(self, approval, key):
            nested.append(self.sources(config, authority, {}, 2)["admission"])
            return config

    cls = admission.admitted_controller(Registration, lambda: anchors)
    request = dict(cls().sources(config, authority, {}, 2), authority=authority)
    calls = candidate.executor.calls
    assert "execute" in {call["operation"] for call in calls}
    calls.clear()
    if evidence:
        cls().authorize(dict(request=request), None)
        assert nested == [request["admission"]]
    else:
        candidate.executor.receipts.clear()
        with pytest.raises(ValueError, match="release evidence mismatch"):
            cls().authorize(dict(request=request), None)
        assert not nested
    assert {call["operation"] for call in calls} == {"current"}
    # A new instance can still propose and request missing work.
    calls.clear()
    assert cls().sources(config, authority, {}, 2)["admission"]["candidate"]
    assert "execute" in {call["operation"] for call in calls}


@pytest.mark.parametrize(
    "fault",
    [
        None,
        "predecessor",
        "recovery-issuer",
        "recovery-issuer-uppercase",
        "recovery-issuer-spaced",
        "unchanged-source-pin",
    ],
)
def test_register_identities_block_before_dispatch(candidate, fault):
    from hashlib import sha256

    config, sources, website, records, anchors = candidate.values
    authority = candidate.authority
    if fault == "predecessor":
        anchors["predecessor"] = "other"
    elif fault and fault.startswith("recovery-issuer"):
        issuer = sha256(bytes.fromhex(anchors["reviewer"]))
        authority["recovery_issuer"] = {
            "recovery-issuer": issuer.hexdigest(),
            "recovery-issuer-uppercase": issuer.hexdigest().upper(),
            "recovery-issuer-spaced": issuer.digest().hex(" "),
        }[fault]
    elif fault == "unchanged-source-pin":
        assert not config["admission"]["software"]["merges"]
        anchors["software"]["policy_sha256"] = "f" * 64

    def decide():
        return admission.verify(
            config,
            sources,
            website.__getitem__,
            records.__getitem__,
            anchors,
            authority,
            lookup=False,
        )

    if fault is None:
        assert decide()["decisions"]
    else:
        with pytest.raises(ValueError, match="release evidence mismatch"):
            decide()
        assert not candidate.executor.calls


@pytest.mark.parametrize("spell", [str.upper, lambda value: bytes.fromhex(value).hex(" ")])
def test_key_and_signature_hex_spellings(candidate, spell):
    config, _, _, _, anchors = candidate.values
    policy = config["admission"]
    policy["reviewer"] = anchors["reviewer"] = spell(anchors["reviewer"])
    for name in ("owner_key", "issuer_key"):
        config[name] = spell(config[name])
    entry = policy["data"]["merges"][-1]
    signature = entry["signature"]
    entry["signature"] = spell(signature)
    propose = fixtures.controller(candidate.values)
    decision = json.loads(propose())["admission"]["decisions"]["data"]
    # The supplied text is bound unchanged, never silently normalized.
    assert decision["merges"][-1]["change"]["signature"] == entry["signature"] != signature
    candidate.executor.calls.clear()
    for malformed in ("0x" + signature, signature[:-1], signature[:-2], signature + "00"):
        entry["signature"] = malformed
        with pytest.raises((ValueError, InvalidSignature)):
            propose()
    entry["signature"] = signature
    # Decoded comparison still catches a reused key under another spelling.
    config["owner_key"] = bytes.fromhex(anchors["reviewer"]).hex()
    with pytest.raises(ValueError, match="release evidence mismatch"):
        propose()
    assert not candidate.executor.calls


@pytest.mark.parametrize(
    "fault", ["missing", "scope", "dependency", "reverse", "empty", "untrusted"]
)
def test_installed_policy_blocks_before_dispatch(candidate, fault):
    config, _, _, _, anchors = candidate.values
    anchor = anchors["data"]
    policy = anchor["qualification"]
    earlier, last = policy["reviews"].values()
    if fault == "missing":
        policy["reviews"].clear()
    elif fault == "scope":
        last["paths"].pop()
    elif fault == "dependency":
        last["dependencies"] = ["item10"]
    elif fault == "reverse":
        earlier["dependencies"] = ["item13"]
    elif fault == "empty":
        policy["final_checks"] = []
    else:
        config["admission"]["data"]["qualification"] = deepcopy(policy)
        del anchor["qualification"]
    anchor["policy_sha256"] = integration.digest(policy)
    with pytest.raises((ValueError, KeyError)):
        fixtures.controller(candidate.values)()
    assert not candidate.executor.calls


def test_approved_parallel_route_runs_added_checks(candidate):
    config, _, _, _, anchors = candidate.values
    anchor = anchors["data"]
    policy = anchor["qualification"]
    entry = config["admission"]["data"]["merges"][-1]
    review = policy["reviews"][integration.digest(entry["original"])]
    matrix = deepcopy(review["matrix"])
    matrix["checks"].append(dict(matrix["checks"][0], workflow=99))
    review["parallel"] = dict(matrix=matrix, equivalents=[[0, 0]])
    anchor["profiles"].append(admission.profile(matrix))
    anchor["policy_sha256"] = integration.digest(policy)
    data = json.loads(fixtures.controller(candidate.values)())["admission"]["decisions"]["data"]
    row = data["merges"][-1]
    assert row["target"]["profile"] == admission.profile(matrix) != row["original_profile"]
    assert [r["request"]["check"] for r in row["integration"]] == [
        integration.digest(c) for c in matrix["checks"][1:]
    ]


@pytest.mark.parametrize(
    "fault",
    [
        None,
        "unlisted",
        "no-prefix",
        "gap",
        "wrong-tip",
        "signature",
        "paths",
        "dependency",
        "source-anchor",
        "candidate-prefix",
        "changed-pin",
        "revoked",
    ],
)
def test_outstanding_review_across_acceptance(candidate, case, fault):
    import release_review

    config, sources, _, api, anchors = candidate.values
    source, anchor = case.source, case.anchor
    policy = anchor["qualification"]
    # A and B both signed on X. Qualify A by itself, then advance acceptance to A.
    b = source["merges"].pop()
    a = source["merges"][0]
    tip = api["commits/main"]
    parent = a["commit"]
    api["commits/main"] = dict(sha=parent, commit=api["git/commits/" + parent])
    sources["data"] = dict(
        case.revision, commit=parent, tree=api["git/commits/" + parent]["tree"]["sha"]
    )
    accepted = json.loads(fixtures.controller(candidate.values)())["admission"]["decisions"]["data"]
    (decision,) = accepted["merges"]
    source["accepted"] = anchor["commit"] = parent
    source["merges"].clear()
    outstanding = integration.digest(b["original"])
    scope = policy["reviews"].pop(integration.digest(a["original"]))
    row = dict(change=decision["change"], dependencies=scope["dependencies"])
    retained = policy["retained"] = dict(outstanding=[outstanding], merges=[row])
    api["commits/main"] = tip
    sources["data"] = case.revision
    candidate.executor.calls.clear()
    if fault == "unlisted":
        retained["outstanding"] = ["d" * 64]
    elif fault == "no-prefix":
        del policy["retained"]
    elif fault == "gap":
        row["change"]["parent"] = case.commits[13]
    elif fault == "wrong-tip":
        row["change"]["commit"] = case.commits[13]
    elif fault == "signature":
        row["change"]["signature"] = "00" * 64
    elif fault == "paths":
        row["change"]["paths"] = ["unrelated"]
    elif fault == "dependency":
        row["dependencies"] = ["item13"]
    elif fault == "source-anchor":
        source["accepted"] = case.commits[0]
    elif fault == "candidate-prefix":
        source["retained"] = policy.pop("retained")
    elif fault == "revoked":
        del policy["reviews"][outstanding]
    if fault != "changed-pin":
        anchor["policy_sha256"] = integration.digest(policy)
    if fault is None:
        request = dict(
            source=source, entry=b, **{k: b["original"][k] for k in ("base", "head", "tree")}
        )
        result = release_review.review(api.__getitem__, anchors, "data", request, "after")
        assert result["pending_integration"] == 1
    source["merges"].append(b)
    if fault:
        with pytest.raises((ValueError, InvalidSignature)):
            fixtures.controller(candidate.values)()
        assert not candidate.executor.calls
    else:
        result = json.loads(fixtures.controller(candidate.values)())["admission"]["decisions"][
            "data"
        ]
        assert result["accepted"] == parent
        (new,) = result["merges"]
        assert new["change"]["intervening"] == [parent]
        assert new["change"]["original"] == b["original"]
        assert new["integration"][0]["request"]["commit"] == b["commit"]


def test_proposal_rechecks_software_after_data_execution(candidate, monkeypatch):
    import release_qualification

    anchors = candidate.values[-1]
    original = release_qualification.runner

    def run(anchor, request, *, lookup):
        result = original(anchor, request, lookup=lookup)
        if not lookup and anchor is anchors["data"]:
            # A newer success supersedes the software result already returned over the socket.
            for receipt in candidate.executor.receipts.values():
                if receipt["request"]["repository"][0] == anchors["software"]["id"]:
                    receipt["attempt"] = 2
        return result

    monkeypatch.setattr(release_qualification, "runner", run)
    propose = fixtures.controller(candidate.values)
    with pytest.raises(ValueError, match="release evidence mismatch"):
        propose()
    decisions = json.loads(propose())["admission"]["decisions"]
    assert decisions["software"]["final"][0]["attempt"] == 2


@pytest.mark.parametrize("fault", ["register", "superseded", "failed", "wrong-tree", "peer"])
def test_runner_or_register_changes_during_qualification(candidate, monkeypatch, fault):
    import release_qualification

    _, _, website, _, anchors = candidate.values
    original = release_qualification.runner

    def run(anchor, request, *, lookup):
        if fault == "peer":
            anchor = dict(anchor, runner_uid=anchor["runner_uid"] + 1)
        result = original(anchor, request, lookup=lookup)
        if not lookup and anchor is anchors["data"]:
            if fault == "register":
                anchors["predecessor"] = "changed"
            elif fault == "superseded":
                website["commits/main"]["sha"] = "0" * 40
            elif fault == "failed":
                result["conclusion"] = "failure"
            elif fault == "wrong-tree":
                result["request"]["tree"] = "0" * 40
        return result

    monkeypatch.setattr(release_qualification, "runner", run)
    with pytest.raises(ValueError):
        fixtures.controller(candidate.values)()
