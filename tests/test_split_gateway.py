"""Exact operational routes need both installed and signed declarations."""

import asyncio
import hashlib
import json

import pytest
from split_gateway import ReleaseGateway
from split_routes import request
from starlette.responses import Response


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
        return asyncio.run(request(gateway, target, {}, family=family))[0]

    assert check() == check(family=True) == 200
    assert check("/untrusted") == 404
    assert check(epoch=4) == check(processed=False) == check(deadline=1) == 404
    _, _, key, _ = asyncio.run(request(app, path, {}))
    row["results"][key] = []
    assert check() == 404
    row["results"].clear()
    row["item_free_routes"].clear()
    assert check() == 404
