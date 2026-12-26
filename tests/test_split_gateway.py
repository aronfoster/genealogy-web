"""Exact operational routes need both installed and signed declarations."""

import asyncio
import hashlib
import json
import re

import pytest
from split_gateway import ReleaseGateway
from split_routes import request
from starlette.responses import Response
from starlette.testclient import TestClient

from genealogy.web.app import render


@pytest.mark.parametrize("baseline", [False, True])
def test_family_unknown_requires_both_declarations(tmp_path, baseline):
    async def app(scope, receive, send):
        await Response(b"ready")(scope, receive, send)

    fence = tmp_path / "policy.json"
    path = "/static/site.css"
    public = dict(items=[], results={}, item_free_routes=[])
    family = dict(public, item_free_routes=["GET " + path])
    gateway = ReleaseGateway(
        app, fence, dict(epoch=5, public=public, family=family), "g", baseline=baseline
    )

    def get(target=path, signed_in=True):
        return asyncio.run(request(gateway, target, {}, family=signed_in))[:2]

    assert get() == (404, b"")
    grants = dict(
        public=dict(denied=[], deadlines={}), family=dict(denied=["unknown"], deadlines={})
    )
    raw = json.dumps(
        dict(epoch=5, processed_head=True, deadline=2**62, generations={"g": grants})
    ).encode()
    fence.write_bytes(raw)
    fence.with_suffix(".lock").write_text(hashlib.sha256(raw).hexdigest())
    assert get("/api/people", False) == (200, b"ready")
    assert get("/api/people") == (404, b"")
    assert get() == (404, b"")
    public["item_free_routes"].append("GET " + path)
    assert get() == (200, b"ready")
    fence.unlink()
    assert get() == get("/api/people", False) == (404, b"")


@pytest.mark.parametrize("baseline", [True, False])
@pytest.mark.parametrize("path", ["/static/site.css", "/api/access/status"])
def test_independent_route(tmp_path, baseline, path):
    async def app(scope, receive, send):
        await Response(b"ready")(scope, receive, send)

    fence = tmp_path / "policy.json"
    row = dict(results={}, items=["visible"], item_free_routes=["GET " + path, "GET /untrusted"])

    def check(target=path, *, family=False, epoch=5, processed=True, deadline=2**62):
        grants = dict(denied=["unknown"], deadlines={})
        raw = json.dumps(
            dict(
                processed_head=processed,
                deadline=deadline,
                epoch=epoch,
                generations={"g": dict(public=grants, family=grants)},
            )
        ).encode()
        fence.write_bytes(raw)
        fence.with_suffix(".lock").write_text(hashlib.sha256(raw).hexdigest())
        gateway = ReleaseGateway(
            app, fence, dict(public=row, family=row, epoch=5), "g", baseline=baseline
        )
        headers = {"cookie": "session=probe"} if family else {}
        return TestClient(gateway).get(target, headers=headers).status_code

    assert check() == check(family=True) == 200
    if path == "/static/site.css":
        for family in (False, True):
            html = render("base.html", family_access=family).body.decode()
            (stylesheet,) = re.findall(r'<link rel="stylesheet" href="([^"]+)"', html)
            assert stylesheet.startswith(path + "?v=")
            assert check(stylesheet, family=family) == 404
    assert check("/untrusted") == 404
    assert check(epoch=4) == check(processed=False) == check(deadline=1) == 404
    _, _, key, _ = asyncio.run(request(app, path, {}))
    row["results"][key] = []
    assert check() == 404
    row["results"].clear()
    row["item_free_routes"].clear()
    assert check() == 404


@pytest.mark.parametrize(
    "method,status,headers",
    [
        ("HEAD", 200, ()),
        ("GET", 304, ((b"if-none-match", b'"old"'),)),
        ("GET", 206, ((b"range", b"bytes=0-0"),)),
    ],
)
def test_unmeasured_variant(tmp_path, method, status, headers):
    calls = []

    async def app(scope, receive, send):
        calls.append(scope["method"])
        if len(calls) == 1:
            await Response(b"", status_code=status, headers={"etag": '"old"'})(scope, receive, send)
        else:
            await Response(b"full")(scope, receive, send)

    fence = tmp_path / "policy.json"
    raw = json.dumps(
        dict(
            processed_head=True,
            deadline=2**62,
            epoch=5,
            generations={"g": {"public": dict(denied=["blocked"], deadlines={})}},
        )
    ).encode()
    fence.write_bytes(raw)
    fence.with_suffix(".lock").write_text(hashlib.sha256(raw).hexdigest())
    row = dict(results={}, items=["blocked"])
    gateway = ReleaseGateway(app, fence, dict(public=row, epoch=5), "g", baseline=False)
    code, body, _, reply = asyncio.run(
        request(gateway, "/photo", {}, method=method, headers=headers)
    )
    assert code == 404 and not body and b"etag" not in dict(reply)
    assert calls == (["HEAD"] if method == "HEAD" else ["GET", "GET"])
