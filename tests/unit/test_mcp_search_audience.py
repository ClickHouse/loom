"""An unaddressed `loom_search` over MCP under an audience reads only what the audience
reads: MCP resolves the caller's fan-out to address the search before it binds the
call's reach, and the search's plan and memory leg must not reuse that fan-out under
the audience."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

import server.auth.context as ctx
from server.auth import authz, reach, sharing
from server.auth.jwt import AuthInfo
from server.core.grant_cache import GrantMap
from server.core.read_envelope import Coverage
from server.operations.base import Role
from server.settings import settings
from tests.unit._search_plan import answered

ORG = "acme"
# The caller reads both; the audience `group:q` reads the first alone.
SHARED, CALLERS_ONLY = "team-x", "finance-y"


def _caller() -> AuthInfo:
    return AuthInfo(
        subject="alice",
        org=ORG,
        namespaces=(SHARED, CALLERS_ONLY),
        roles=(Role.VIEWER,),
        is_service_account=False,
    )


@pytest.fixture
def reads(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """MCP wired to a caller who reads both namespaces through the real gate and its
    audience step; the sections record what the plan and the memory leg read."""
    import server.auth.fanout as fanout_mod
    import server.core.ratelimit as ratelimit_mod
    import server.identity.app.namespace_autoregister as autoreg
    import server.identity.app.restricted_access as restricted
    import server.identity.app.traffic_class_registry as tcr
    import server.transport.mcp_call as mcp_call
    import server.transport.mcp_outcome as mcp_outcome
    from server.memory.app.loom_search import handler as handler_mod

    seen: dict[str, Any] = {}

    async def _caller_reads(auth: Any, *_a: Any, **_k: Any) -> None:
        return None  # the caller's own check admits both namespaces

    async def _audience_reads(org: str, audience: reach.Audience) -> frozenset[str]:
        return frozenset({SHARED})

    async def _mine(org: str, subject: str | None = None) -> list[str]:
        # The caller's namespaces, each kept where the gate lets the token read it.
        auth = ctx.current_auth()
        assert auth is not None
        return await ctx._gate_readable(auth, org, [SHARED, CALLERS_ONLY])

    async def _kinds(org: str, readable: list[str], kinds: str | None) -> list[str]:
        return readable

    async def _sections(plan: Any, *_a: Any) -> tuple[dict[str, Any], Coverage]:
        seen["plan"] = plan.namespaces
        # The memory search's own read (`search.scope`): the request's fan-out.
        seen["memory"] = (await fanout_mod.resolve_fanout(plan.input.org)).namespaces
        # What the legs then report cut (`loom_search.fanout`).
        seen["withheld"] = reach.withheld_namespaces()
        return answered({k: {"results": []} for k in ("memory", "knowledge", "profile")})

    async def _noop(*_a: Any, **_k: Any) -> None:
        return None

    async def _classify(*_a: Any) -> tuple[str, str]:
        return "interactive", "registry"

    async def _defaults(auth: Any, client_name: str | None = None) -> dict[str, str]:
        return {"org": ORG, "namespace": SHARED, "agent": "a"}

    class _Limiter:
        def check_caller(self, *_a: Any, **_k: Any) -> None:
            return None

        def check(self, *_a: Any, **_k: Any) -> None:
            return None

    monkeypatch.setattr(authz, "_check_caller", _caller_reads)
    monkeypatch.setattr(reach, "_namespaces", _audience_reads)
    monkeypatch.setattr(reach, "state", AsyncMock(return_value="enforced"))
    monkeypatch.setattr(sharing, "groups_with_members", AsyncMock(return_value={"group:q"}))
    monkeypatch.setattr(
        "server.core.grant_cache.grant_map", AsyncMock(return_value=GrantMap(ranks={}))
    )
    monkeypatch.setattr(
        "server.auth.service_accounts.inheriting_creator", AsyncMock(return_value=None)
    )
    monkeypatch.setattr(ctx, "resolve_my_namespaces", _mine)
    monkeypatch.setattr(fanout_mod, "directory", lambda: SimpleNamespace(fanout_namespaces=_kinds))
    monkeypatch.setattr("server.auth.personal_namespace.ensure_personal_namespace_cached", _noop)
    monkeypatch.setattr(restricted, "note_restricted_access", AsyncMock(return_value=True))
    monkeypatch.setattr(autoreg, "maybe_autoregister", _noop)
    monkeypatch.setattr(tcr, "classify", _classify)
    monkeypatch.setattr(ratelimit_mod, "get_limiter", lambda: _Limiter())
    monkeypatch.setattr(handler_mod, "search_sections", _sections)
    monkeypatch.setattr(
        "server.memory.app.loom_search.plan._prepare_knowledge", AsyncMock(return_value=None)
    )
    monkeypatch.setattr(mcp_call, "_caller_defaults", _defaults)
    for mod in (mcp_call, mcp_outcome):
        monkeypatch.setattr(mod, "_emit_mcp_event", lambda *a, **k: None)
    monkeypatch.setattr(settings, "auth_required", True)
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)
    monkeypatch.setattr(settings, "policy_mode", "off")
    return seen


def _search(arguments: dict[str, Any]) -> dict[str, Any]:
    from server.transport import mcp_call

    params = {"name": "loom_search", "arguments": {"query": "coffee", **arguments}}
    out = asyncio.run(mcp_call._call_tool(1, params, auth=_caller()))
    assert out["result"]["isError"] is False, out
    answer: dict[str, Any] = out["result"]["structuredContent"]
    return answer


def test_an_unaddressed_search_under_an_audience_reads_only_what_the_audience_reads(
    reads: dict[str, Any],
) -> None:
    """Fails when the fan-out MCP resolved for the caller to address the search is served
    again once the audience is bound, so the plan and the memory leg read a namespace the
    audience does not and no leg reports the cut."""
    answer = _search({"audience": "group:q"})
    assert (reads["plan"], reads["memory"]) == ((SHARED,), (SHARED,))
    assert reads["withheld"] == {CALLERS_ONLY}
    assert answer["audience"] == "group:q"


def test_with_no_audience_the_search_reads_every_namespace_of_the_caller(
    reads: dict[str, Any],
) -> None:
    _search({})
    assert (reads["plan"], reads["memory"]) == ((SHARED, CALLERS_ONLY), (SHARED, CALLERS_ONLY))
    assert reads["withheld"] == frozenset()
