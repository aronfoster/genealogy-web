"""Owner and operator access decisions and request history."""

import json
import os
import sys

from psycopg import sql
from psycopg.conninfo import make_conninfo
from starlette.testclient import TestClient

from genealogy.auth import operator
from genealogy.auth.config import AuthConfig
from genealogy.auth.identity import Identity, InvalidIdentity
from genealogy.owner.app import CSRF, create_app

ORIGIN = "https://steward.example"


def test_legacy_purge_preserves_request_history(database, monkeypatch, capsys):
    db, _ = database
    for uid, email in [
        ("decided", "reader@example.org"),
        ("waiting", "waiting@example.org"),
        ("conflict", "reader@example.org"),
    ]:
        db.execute("SELECT authz.register_verified('demo',%s,%s,%s)", (uid, email, email))
        db.execute("SELECT authz.submit_request('demo',%s,%s,%s)", (uid, email, f"Note: {uid}"))
    db.execute(
        "SELECT authz.transition(member_id,1,'revoke','steward','Keep reservation') "
        "FROM authz.email_identity WHERE normalized_email='reader@example.org'"
    )
    # All three explanations would have qualified under the old 90/365-day policy.
    db.execute(
        "UPDATE authz.family_request SET created_at=now()-interval '500 days', "
        "decided_at=decided_at-interval '150 days'"
    )

    def history():
        tables = ("family_request", "member", "email_identity", "provider_binding", "decision")
        return [
            db.execute(f"SELECT * FROM authz.{table} ORDER BY id").fetchall() for table in tables
        ]

    assert db.execute(
        "SELECT explanation, decided_at IS NOT NULL, conflict_member_id IS NOT NULL "
        "FROM authz.family_request ORDER BY uid"
    ).fetchall() == [
        ("Note: conflict", False, True),
        ("Note: decided", True, False),
        ("Note: waiting", False, False),
    ]
    before = history()
    # Connect like production: an ordinary login with only the operator role.
    login = db.info.dbname + "_o"
    role = sql.Identifier(login)
    dsn = make_conninfo(
        os.environ["TEST_DATABASE_URL"], dbname=db.info.dbname, user=login, password="workshop"
    )
    monkeypatch.setenv("GENEALOGY_OPERATOR_DSN", dsn)
    monkeypatch.setattr(sys, "argv", ["genealogy-access", "purge-prose"])
    db.execute(sql.SQL("CREATE ROLE {} LOGIN PASSWORD 'workshop'").format(role))
    try:
        db.execute(sql.SQL("GRANT genealogy_authz_operator TO {}").format(role))
        operator.main()
    finally:
        db.execute(sql.SQL("DROP ROLE {}").format(role))
    assert json.loads(capsys.readouterr().out) == {"purged": 0}
    assert history() == before


def test_owner_session_requires_current_approval():
    actor = Identity("demo", "keeper", "keeper@example.org", "keeper@example.org")

    class Membership:
        allowed = True

        def require(self, identity):
            if not self.allowed or identity != actor:
                raise InvalidIdentity("denied")

    class Credentials:
        def identity(self, token, *, session):
            if token != ("cookie" if session else "login"):
                raise InvalidIdentity("unknown")
            return actor

        def mint(self, token):
            return "cookie"

    memberships = Membership()
    config = AuthConfig(ORIGIN, "demo", "key", "app", "demo.example", "a" * 32, "synthetic")
    client = TestClient(
        create_app(config=config, verifier=Credentials(), store=memberships, people=object()),
        base_url=ORIGIN,
    )
    assert client.get("/api/status").status_code == 403
    client.get("/api/bootstrap").raise_for_status()
    csrf = client.cookies[CSRF]
    assert (
        client.post(
            "/api/exchange",
            json={"idToken": "login"},
            headers={"origin": "https://reader.example", "x-csrf-token": csrf},
        ).status_code
        == 403
    )
    client.post(
        "/api/exchange", json={"idToken": "login"}, headers={"origin": ORIGIN, "x-csrf-token": csrf}
    ).raise_for_status()
    assert client.get("/api/status").json() == {"owner": True}
    memberships.allowed = False
    denied = client.get("/api/status")
    assert denied.status_code == 403
    assert "no-store" in denied.headers["cache-control"]
