"""Real disposable Git histories, in-memory GitHub transport and throwaway keys."""

import sys
from copy import deepcopy
from subprocess import check_output
from types import SimpleNamespace

import pytest
import release_admission as admission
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
        )
    return (config, sources, website, records, anchors), owner, issuer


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
        assert instance.authorize(approval, None) == config
        records["actions/runs/12"]["run_attempt"] = 2
        with pytest.raises(ValueError):
            instance.sources(config, authority, {}, 2)

    module = SimpleNamespace(Controller=Registration, main=issue, read=lambda _: anchors)
    monkeypatch.setitem(sys.modules, "split_registration", module)
    admission.main()
    assert module.Controller is Registration
