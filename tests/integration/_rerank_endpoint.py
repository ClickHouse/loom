"""The fake rerank endpoint (`tests/fixtures/fake_rerank_endpoint.py`) as endpoint
`fixture` of an in-process test, added as `loom settings set` adds one: a platform admin
sets its URL and then its options through `/v1/admin/settings.set`, which this process
applies at once, with no restart, and clears both after. Runs inside `_archived.router`,
whose stores and token checks the route uses."""

from __future__ import annotations

import contextlib
import json
from collections.abc import AsyncIterator, Callable
from typing import Any

from tests.fixtures.fake_rerank_endpoint import FakeRerankEndpoint, serve
from tests.integration._resources import unique_org

NAME = "fixture"
# The endpoint's options: the common request shape, and a quarter-second timeout.
OPTIONS = {NAME: {"shape": "common", "timeout_s": 0.25}}


@contextlib.asynccontextmanager
async def live_endpoint(mint: Callable[..., str]) -> AsyncIterator[FakeRerankEndpoint]:
    """The fake, serving as endpoint `fixture` until the block ends."""
    import httpx
    from fastapi import FastAPI

    from server.insights.app.admin_routes import admin_router

    app = FastAPI()
    app.include_router(admin_router)
    admin = mint(
        org=unique_org("rerank-admin"),
        namespaces=["*"],
        roles=["platform_admin"],
        subject="settings-admin",
    )
    transport = httpx.ASGITransport(app=app)
    headers = {"Authorization": f"Bearer {admin}"}
    async with httpx.AsyncClient(transport=transport, base_url="http://test", headers=headers) as c:

        async def setting(name: str, **body: Any) -> dict[str, Any]:
            r = await c.post("/v1/admin/settings.set", json={"name": name, **body})
            assert r.status_code == 200, r.text[:300]
            return dict(r.json())

        with serve() as fake:
            added = await setting("rerank_endpoints_json", value=json.dumps({NAME: fake.url}))
            # A URL with no credential in it is listed in full.
            assert fake.url in added["setting"]["value"], added
            try:
                await setting("rerank_endpoint_options_json", value=json.dumps(OPTIONS))
                try:
                    yield fake
                finally:
                    # The options first: they may not name an endpoint the map lacks.
                    await setting("rerank_endpoint_options_json", clear=True)
            finally:
                await setting("rerank_endpoints_json", clear=True)
