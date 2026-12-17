"""Explicit companion to withdraw_consumer.py with the installed policy receiver.

The receiver shares the rehearsal deployment lock. Gateway requests use its
synthetic route fixture, separate from the three public PostgreSQL readers.
"""

import pytest
import split_policy
from test_first_switch import cluster, rehearse  # noqa: F401
from test_release_admission import sample  # noqa: F401
from test_withdraw import ITEMS, issuer_fixture, run  # noqa: F401
from withdraw_consumer import enroll, family, reader


def test_late_fence(tmp_path, request, issuer):
    root, authority, before = enroll(issuer)
    control = dict(
        policy_epoch=before["epoch"], policy=before["policy"], policy_deadline=before["deadline"]
    )
    pins = dict(data=dict(commit=before["head"]), recovery=dict(proof=before["proof"]))
    proof = {role: dict(generation=g) for role, g in before["targets"].items()}

    def check():
        split_policy.require_current(root, authority, control, pins, proof)

    check()
    for baseline in (False, True):
        assert reader(root, baseline).get("/" + ITEMS[0], headers=family).status_code == 200

    def receiver(*, pending):
        if pending:
            # The fence must land even though the inherited deployment lock
            # prevents the receiver from acknowledging publication.
            assert run(issuer).returncode
            assert not list(issuer.glob("*.ack"))
        else:
            assert split_policy.acknowledged(root, authority)["epoch"] == before["epoch"] + 1
        with pytest.raises(split_policy.Pending if pending else split_policy.Superseded):
            check()
        for baseline in (False, True):
            client = reader(root, baseline)
            for item in ITEMS:
                assert client.get("/" + item, headers=family).status_code == 404
            assert client.get("/other", headers=family).status_code == (404 if baseline else 200)
            assert client.get("/other").status_code == 200

    rehearse(request.getfixturevalue("cluster"), tmp_path, request, issuer, receiver=receiver)
