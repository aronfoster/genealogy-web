"""Synthetic versions of the six parallel merges. No historical approvals are implied."""

from copy import deepcopy
from dataclasses import replace
from subprocess import CalledProcessError, check_output
from types import SimpleNamespace

import pytest
import release_admission as admission
import release_integration as integration
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from test_release_admission import repository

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
        pr["base"] = dict(link["base"], sha=git("rev-parse", commit + "^1"))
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


def test_current_commands_still_reject_parallel(case):
    with pytest.raises(ValueError):
        admission.history(
            case.api.__getitem__, case.revision, case.source, case.key.public_key(), case.anchor
        )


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
