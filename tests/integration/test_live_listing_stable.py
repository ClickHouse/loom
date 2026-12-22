# ruff: noqa: F811 — the fixtures are imported and named in signatures
"""Approving a live spec of twenty operations changes no MCP listing, through the real
MCP endpoint in this process, against a registered source on the test's own ClickHouse:
the `initialize` and `tools/list` answers of every toolset, alone and joined to
`context`, on every schema profile, are the same bytes before the source exists and once
its operations serve, and the registry holds as many ops. Agents find operations through
search, never through the listing. The handshake's mentor line and startup recall follow
the caller's usage rather than the registry and warm in the background, so both are held
at none here."""

from __future__ import annotations

import copy
from typing import Any

import httpx
import pytest

from tests.integration._live_targets import LiveTargets, live_targets, token  # noqa: F401
from tests.integration._resources import unique_org
from tests.integration.fixtures_live import (  # noqa: F401 — fixture reuse
    ADMIN,
    NAMESPACE,
    OPERATION,
    live_app,
    registered,
    spec,
)

pytestmark = pytest.mark.lite_differs(
    "creates ClickHouse users; chDB runs every statement as its one user"
)

_HELLO = {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "lister"}}
OPERATIONS = 20


def _toolsets() -> list[str]:
    """Every toolset, and each curated one joined to `context`."""
    from server.operations.toolsets import CONTEXT_TOOLSET, CURATED_TOOLSETS, MCP_TOOLSETS

    joined = [f"{t}+{CONTEXT_TOOLSET}" for t in sorted(CURATED_TOOLSETS - {CONTEXT_TOOLSET})]
    return [*MCP_TOOLSETS, *joined]


def _profiles() -> list[str]:
    from server.transport.mcp_schemas import PLUGIN_SCHEMA_PROFILE, SCHEMA_PROFILES

    return [*SCHEMA_PROFILES, PLUGIN_SCHEMA_PROFILE]


@pytest.fixture
def usage_held(monkeypatch: pytest.MonkeyPatch) -> None:
    """No mentor line and no startup recall on the handshake."""
    from server.transport import mcp, mcp_primer

    async def no_line(*args: Any, **kwargs: Any) -> str:
        return ""

    async def as_answered(method: str, answer: Any, *args: Any) -> Any:
        return answer

    monkeypatch.setattr(mcp_primer, "_mentor_line", no_line)
    monkeypatch.setattr(mcp, "_with_startup_recall", as_answered)


async def _listings(client: httpx.AsyncClient, bearer: str) -> dict[tuple[str, str], bytes]:
    """The `initialize` and `tools/list` answer bytes of every toolset and profile that
    answers both, by (toolset, profile)."""
    out: dict[tuple[str, str], bytes] = {}
    headers = {
        "Authorization": f"Bearer {bearer}",
        "Accept": "application/json, text/event-stream",
    }
    for toolset in _toolsets():
        for profile in _profiles():
            query = {"toolset": toolset, "schema_profile": profile}
            answers = []
            for method, params in (("initialize", _HELLO), ("tools/list", {})):
                body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
                r = await client.post(
                    "/mcp", params=query, json=body, headers=headers, timeout=60.0
                )
                served = r.status_code == 200 and "error" not in r.json()
                answers.append(r.content if served else b"")
            if all(answers):
                out[(toolset, profile)] = b"\n".join(answers)
    return out


def _twenty(raw: dict[str, Any]) -> dict[str, Any]:
    """The parity spec with its operation repeated as `op_01` to `op_20`."""
    [op] = raw["operations"]
    assert op["id"] == OPERATION
    raw = copy.deepcopy(raw)
    raw["operations"] = [
        {**copy.deepcopy(op), "id": f"op_{i:02d}", "title": f"{op['title']} {i:02d}"}
        for i in range(1, OPERATIONS + 1)
    ]
    return raw


async def test_twenty_operations_leave_every_listing_byte_identical(
    live_app: httpx.AsyncClient,
    live_targets: LiveTargets,
    mint_test_token: Any,
    usage_held: None,
) -> None:
    """Fails when approving a spec changes any toolset's `initialize` or `tools/list`
    bytes on any profile, or the number of registered ops."""
    from server.operations.registry import OPERATIONS_BY_NAME

    org = unique_org("live-listing")
    admin = token(mint_test_token, org, NAMESPACE, ADMIN)
    ops = len(OPERATIONS_BY_NAME)
    before = await _listings(live_app, admin)
    assert {("core", "standard"), ("context", "standard"), ("all", "standard")} <= set(before)

    reg = await registered(
        live_app, mint_test_token, live_targets, org=org, raw=_twenty(spec(live_targets))
    )
    assert reg.admin == admin
    after = await _listings(live_app, admin)
    assert set(after) == set(before)
    changed = sorted(key for key in before if before[key] != after[key])
    assert changed == []
    assert len(OPERATIONS_BY_NAME) == ops
    listed = b"".join(after.values())
    assert b"op_01" not in listed and reg.address().encode() not in listed
