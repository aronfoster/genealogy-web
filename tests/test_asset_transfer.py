import hashlib
import io

import asset_transfer as assets
import pytest
from operation_files import Stop


def test_bounded_download_and_atomic_install_no_replace(tmp_path):
    writer = assets.BoundedWriter(io.BytesIO(), 3)
    with pytest.raises(Stop, match="exceeded"):
        writer.write(b"four")
    old, new = tmp_path / "old", tmp_path / "new"
    old.write_bytes(b"preserve")
    new.write_bytes(b"new")
    with pytest.raises(FileExistsError):
        assets.install_no_replace(str(new), old)
    assert old.read_bytes() == b"preserve" and new.read_bytes() == b"new"


@pytest.mark.parametrize("failure", ["interrupt", "size", "hash", "overflow"])
def test_failed_transfer_leaves_no_partial_target_and_retries(tmp_path, failure):
    payload = b"invented"
    target = tmp_path / "output"

    def attempt(fetch):
        return assets.transfer(target, len(payload), hashlib.sha256(payload).hexdigest(), fetch)

    def broken(writer):
        if failure == "interrupt":
            writer.write(payload[:2])
            raise InterruptedError
        writer.write(
            {"size": payload[:-1], "hash": payload[::-1], "overflow": payload + b"!"}[failure]
        )
        return "7"

    with pytest.raises(InterruptedError if failure == "interrupt" else Stop):
        attempt(broken)
    assert not list(tmp_path.iterdir())

    def complete(writer):
        writer.write(payload)
        return "7"

    assert attempt(complete) == "7"
    assert target.read_bytes() == payload
    assert attempt(complete) == "7"
    target.write_bytes(b"conflict")
    with pytest.raises(Stop):
        attempt(complete)
    assert target.read_bytes() == b"conflict"
    assert list(tmp_path.iterdir()) == [target]
