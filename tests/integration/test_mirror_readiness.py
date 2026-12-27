"""A settings write of the mirrored sources switch waits for mirror readiness: while
readiness is not green it is refused naming the prerequisites that are not green and the
restart step, and once green it meets the refusal of every setting read at startup. The
server's own readiness decides which, as Deployment settings shows it."""

from __future__ import annotations

import os
from collections.abc import AsyncIterator

import httpx
import pytest

SWITCH = "knowledge_mirrored_sources_enabled"
RESTART = "set LOOM_KNOWLEDGE_MIRRORED_SOURCES_ENABLED and restart"


@pytest.fixture
async def http(control_plane_url: str) -> AsyncIterator[httpx.AsyncClient]:
    token = os.environ.get("LOOM_API_KEY")
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=60.0, headers=headers) as c:
        yield c


async def test_a_switch_write_waits_for_readiness_and_names_what_is_not_green(
    http: httpx.AsyncClient,
) -> None:
    listed = await http.post("/v1/admin/settings.list", json={"prefix": SWITCH})
    assert listed.status_code == 200, listed.text
    readiness = listed.json()["mirror_readiness"]
    names = {p["name"] for p in readiness["prerequisites"]}
    assert {"census_complete", "sinks_checked", "fleet_mark"} <= names
    assert readiness["summary"].startswith(readiness["state"])

    written = await http.post("/v1/admin/settings.set", json={"name": SWITCH, "value": True})
    if readiness["state"] == "green":
        assert written.status_code == 422, written.text
        assert "read once at startup" in written.text
        return
    assert written.status_code == 409, written.text
    detail = written.json()["detail"]
    assert detail["code"] == "PRECONDITION_FAILED"
    assert detail["reason"] == "mirror_readiness_red"
    assert detail["setting"] == SWITCH
    # Readiness is evaluated again for the write: what it names is among the listed ones.
    assert detail["red"] and set(detail["red"]) <= names
    assert detail["message"].endswith(RESTART)
