"""Fresh-process reader checks shared by synthetic and host consumer suites."""

import json
import subprocess
import sys
import uuid
from pathlib import Path

import psycopg
from psycopg import sql
from psycopg.conninfo import make_conninfo


def check_readers(dsns, root, rows, headers, photo, control):
    from split_gateway import ReleaseGateway
    from starlette.testclient import TestClient
    from test_withdraw import GENERATIONS

    from genealogy.web.app import create_app
    from genealogy.web.repository import PostgresStore

    for i, row in enumerate(rows):
        app = create_app(
            store=PostgresStore(*dsns),
            authorize_family=lambda req: bool(req.cookies.get("session")),
            portrait_root=Path.cwd() / "portraits",
        )
        # Ensure the backup itself still contains the withdrawn representation.
        assert TestClient(app, headers=headers).get(photo).status_code == 200
        gateway = ReleaseGateway(
            app, Path(root) / "policy.json", row, GENERATIONS[i], baseline=bool(i)
        )
        client = TestClient(gateway, headers=headers)
        denied = client.get(photo)
        assert denied.status_code == 404 and not denied.content
        assert client.get(control).status_code == (404 if i else 200)
        assert client.get("/static/site.css").status_code == 200


def restored_restart(admin, dsns, archive, root, coverage, original, headers, photo, control):
    def restart(connections):
        subprocess.run(
            [sys.executable, str(Path(__file__).resolve())],
            input=json.dumps(
                [connections, str(root), [coverage, original], headers, photo, control]
            ),
            text=True,
            check=True,
            timeout=30,
        )

    restart(dsns)
    name = "restored_" + uuid.uuid4().hex
    with psycopg.connect(admin.info.dsn, autocommit=True) as db:
        db.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
        try:
            dest = make_conninfo(admin.info.dsn, dbname=name)
            subprocess.run(["pg_restore", "--exit-on-error", "-d", dest, str(archive)], check=True)
            restart([make_conninfo(d, dbname=name) for d in dsns])
        finally:
            db.execute(sql.SQL("DROP DATABASE {}").format(sql.Identifier(name)))


if __name__ == "__main__":
    check_readers(*json.load(sys.stdin))
