import pytest
from operation_files import Stop
from release_tags import ReleaseTags

A, B, C = "a" * 40, "b" * 40, "c" * 40


class API(ReleaseTags):
    def __init__(self):
        self.refs = []
        self.objects = {}
        self.posts = []
        self.fail_ref = False

    def api(self, path, body=None):
        if path.startswith("git/matching-refs/"):
            return self.refs
        if path == "git/tags":
            assert "tagger" not in body
            self.posts.append((path, body))
            self.objects[B] = {
                "sha": B,
                "tag": body["tag"],
                "object": {"type": "commit", "sha": body["object"]},
            }
            return self.objects[B]
        if path.startswith("git/tags/"):
            return self.objects[path.split("/")[-1]]
        if path == "git/refs":
            self.posts.append((path, body))
            if self.fail_ref:
                raise Stop("API authentication rejected; check gh auth status")
            self.refs = [{"ref": body["ref"], "object": {"type": "tag", "sha": body["sha"]}}]
            return self.refs[0]
        if path.startswith("git/ref/"):
            return self.refs[0]
        raise AssertionError(path)


def test_tag_creation_reuse_and_interrupted_object(tmp_path):
    api = API()
    api.fail_ref = True
    with pytest.raises(Stop, match="authentication"):
        api.tag(A, tmp_path)
    assert (tmp_path / ("deploy-" + A + ".json")).exists()
    api.fail_ref = False
    assert api.tag(A, tmp_path) == "deploy-" + A
    before = list(api.posts)
    assert api.tag(A, tmp_path) == "deploy-" + A
    assert api.posts == before
    assert len([p for p, _ in api.posts if p == "git/tags"]) == 1


@pytest.mark.parametrize("kind,target", [("commit", A), ("tag", C)])
def test_immutable_conflicts(tmp_path, kind, target):
    api = API()
    api.refs = [{"ref": "refs/tags/deploy-" + A, "object": {"type": kind, "sha": B}}]
    api.objects[B] = {"sha": B, "tag": "deploy-" + A, "object": {"type": "commit", "sha": target}}
    with pytest.raises(Stop, match="conflict"):
        api.tag(A, tmp_path)
    assert not api.posts


def test_api_failure_is_not_absence(tmp_path):
    class Denied(API):
        def api(self, path, body=None):
            raise Stop("authentication denied")

    api = Denied()
    with pytest.raises(Stop, match="authentication"):
        api.tag(A, tmp_path)
    assert not api.posts


def test_invalid_commit_cannot_select_a_journal_path(tmp_path):
    api = API()
    with pytest.raises(Stop, match="Full runtime SHA"):
        api.tag("/../other", tmp_path)
    assert not api.posts and not list(tmp_path.iterdir())
