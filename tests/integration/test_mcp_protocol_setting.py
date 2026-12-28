"""`mcp_protocol_versions` narrows the revisions `/mcp` serves, against a live server.

Set to `2026-07-28` alone through the admin settings route, a process that adopted the
change refuses a 2025-11-25 `initialize`: 400 -32022 naming the one served revision. The
change is recorded with its actor, and once cleared every process serves the session
revision again, which the tests after this one need.
"""

from __future__ import annotations

import uuid
from typing import Any

import httpx
import pytest

from tests.integration._eventually import eventually, overrides_adopted
from tests.integration._mcp_revisions import MODERN, SESSION
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio

NAME = "mcp_protocol_versions"
# Each answering process serves the session revision again: with several web workers,
# this many in a row land on each of them with high odds.
SERVED_IN_A_ROW = 12


def _admin(control_plane_url: str, mint: Any) -> httpx.AsyncClient:
    """A client of the platform operator, who may change a platform setting."""
    operator = mint(
        org="*",
        namespaces=["*"],
        roles=["platform_admin"],
        subject="operator@example.com",
        is_service_account=False,
    )
    headers = {"Authorization": f"Bearer {operator}"}
    return httpx.AsyncClient(base_url=control_plane_url, timeout=30.0, headers=headers)


async def _initialize(c: httpx.AsyncClient, token: str) -> httpx.Response:
    body = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {"protocolVersion": SESSION, "capabilities": {}, "clientInfo": {"name": "acme"}},
    }
    headers = {"Authorization": f"Bearer {token}", "Mcp-Session-Id": uuid.uuid4().hex}
    return await c.post("/mcp", json=body, headers=headers)


async def test_the_setting_narrows_the_served_revisions_and_is_recorded(
    control_plane_url: str, mint_test_token: Any
) -> None:
    token = mint_test_token(org=unique_org("mcp-revisions"), namespaces=["desk"], roles=["viewer"])
    async with (
        _admin(control_plane_url, mint_test_token) as admin,
        httpx.AsyncClient(base_url=control_plane_url, timeout=30.0) as c,
    ):
        assert (await _initialize(c, token)).status_code == 200
        try:
            r = await admin.post("/v1/admin/settings.set", json={"name": NAME, "value": MODERN})
            assert r.status_code == 200, r.text
            await overrides_adopted()

            async def refused() -> dict[str, Any] | None:
                r = await _initialize(c, token)
                return r.json()["error"] if r.status_code == 400 else None

            error = await eventually(refused, max_wait=30, description="initialize refused")
            assert error["code"] == -32022
            assert error["data"]["supported"] == [MODERN]
            assert error["data"]["requested"] == SESSION
        finally:
            r = await admin.post("/v1/admin/settings.set", json={"name": NAME, "clear": True})
            assert r.status_code == 200, r.text

        async def two() -> list[dict[str, Any]] | None:
            r = await admin.post("/v1/admin/settings.history", json={"name": NAME, "limit": 2})
            assert r.status_code == 200, r.text
            changes = r.json()["changes"]
            return changes if len(changes) == 2 and changes[0]["cleared"] else None

        cleared, made = await eventually(two, max_wait=30, description="two recorded changes")
        assert (made["value"], made["cleared"], cleared["cleared"]) == (MODERN, False, True)
        assert made["actor"] == cleared["actor"] != ""

        await overrides_adopted()

        async def served_again() -> bool:
            for _ in range(SERVED_IN_A_ROW):
                if (await _initialize(c, token)).status_code != 200:
                    return False
            return True

        await eventually(served_again, max_wait=30, description="every process serves 2025-11-25")
