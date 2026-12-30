"""A bot's own quota against servers that check bearers, on the suite's store: a platform
admin sets a daily request quota, and the bot's call past it answers 429
`bot_daily_requests` over HTTP and is refused over MCP; an org admin cannot set one; a bot
of another org answers 404 and keeps no quota of its own; a clear binds a second process
within one override refresh; and ledger rows naming the bot past its daily cost refuse its
next call with `bot_daily_cost`. The tokens are signed with the secret this process and
the servers both read.

A delegation token that reads as a person for the bot, and the bot acting strictly for the
person, spend the same daily cap through the real routes in this process, where the
consent that issues a delegation token runs: the call past it answers 429 with a
`Retry-After` header over HTTP, the delegation token's MCP call past it is refused with
`retry_after_s`, and another bot of the org is admitted. MCP names no person to act for
(`X-Loom-On-Behalf-Of` is an HTTP header), so a strict bot calls it with its own token,
which the first case checks."""

from __future__ import annotations

import time
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest

from server.auth.jwt import mint_token
from server.core import ratelimit
from server.core import runtime_overrides as ro
from server.core.ratelimit import Limiter
from server.settings import settings
from tests.integration._delegation import World, add_bot, call_op
from tests.integration._delegation import world as world  # the fixture
from tests.integration._eventually import budget_read_bound_s, overrides_adopted_sync
from tests.integration._resources import unique_org
from tests.integration._spawn import loom_server
from tests.integration.test_delegation_tokens import _grant_ada, _keyed_bot, _search, _tokens
from tests.integration.test_delegation_tokens import served as served

pytestmark = pytest.mark.slow

AUTH_ON = {"LOOM_AUTH_REQUIRED": "true"}
OPERATOR = "quota-operator@example.com"
SET = "/v1/admin/ratelimit.set"


@pytest.fixture(scope="module")
def base(control_plane_url: str) -> Iterator[str]:
    """A server of its own that checks bearers, beside the suite's server on its store: a
    bot is known by its verified token only."""
    with loom_server("bot-quota", AUTH_ON) as url:
        yield url


def _person(org: str, roles: list[str], subject: str = OPERATOR) -> str:
    return mint_token(
        subject=subject, org=org, namespaces=["*"], roles=roles, is_service_account=False
    )


def _admin() -> str:
    return _person("ops", ["platform_admin"])


def _post(base: str, token: str, path: str, body: dict[str, Any]) -> httpx.Response:
    return httpx.post(
        f"{base}{path}", json=body, headers={"Authorization": f"Bearer {token}"}, timeout=30.0
    )


def _namespace(ch_client: Any, org: str, ns: str) -> None:
    now = datetime.now(UTC).replace(tzinfo=None, microsecond=0)
    ch_client.insert(
        "loom.namespaces",
        [[org, ns, OPERATOR, "bot quota e2e", True, now, now]],
        column_names=[
            "org",
            "namespace",
            "owner_email",
            "description",
            "active",
            "created_at",
            "updated_at",
        ],
    )


def _bot(base: str, ch_client: Any) -> tuple[str, str, str]:
    """A bot of an org of its own, a writer on one namespace there: (org, namespace, name)."""
    org, ns, name = unique_org("bot-quota"), f"q-{uuid.uuid4().hex[:6]}", f"q{uuid.uuid4().hex[:6]}"
    _namespace(ch_client, org, ns)  # a bot is given namespaces that exist
    body = {"name": name, "org": org, "namespace_roles": [f"{ns}=writer"], "generate_key": True}
    r = _post(base, _admin(), "/v1/admin/bots.create", body)
    assert r.status_code == 200, r.text
    return org, ns, name


def _bot_token(org: str, ns: str, name: str) -> str:
    return mint_token(
        subject=f"sa:{name}", org=org, namespaces=[ns], roles=["writer"], ttl_seconds=600
    )


def _fact(org: str, ns: str, n: int) -> dict[str, Any]:
    return {
        "org": org,
        "namespace": ns,
        "agent": "quota-it",
        "memory_key": f"fact/{n}",
        "value": f"fact number {n}",
        "labels": [],  # from outside Loom: the bot read nothing
    }


def _write(base: str, token: str, org: str, ns: str, n: int) -> httpx.Response:
    return _post(base, token, "/v1/memory.set", _fact(org, ns, n))


def _mcp_write(base: str, token: str, org: str, ns: str, n: int) -> httpx.Response:
    call = {"name": "loom_op", "arguments": {"op": "memory.set", "arguments": _fact(org, ns, n)}}
    headers = {
        "Authorization": f"Bearer {token}",
        "Mcp-Session-Id": uuid.uuid4().hex,
        "Accept": "application/json, text/event-stream",
    }
    rpc = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": call}
    return httpx.post(f"{base}/mcp", json=rpc, headers=headers, timeout=30.0)


def _quota(base: str, name: str) -> dict[str, Any]:
    """The bot's quota as `bots.list` shows it."""
    r = _post(base, _admin(), "/v1/admin/bots.list", {})
    assert r.status_code == 200, r.text
    [quota] = [b["quota"] for b in r.json()["bots"] if b["name"] == name]
    return dict(quota)


def test_a_bot_past_its_daily_requests_is_refused_on_http_and_mcp(
    base: str, ch_client: Any
) -> None:
    org, ns, name = _bot(base, ch_client)
    r = _post(base, _admin(), SET, {"org": org, "subject": f"sa:{name}", "daily_requests": 3})
    assert r.status_code == 200, r.text
    assert (r.json()["scope"], r.json()["daily_requests"]) == ("subject", 3)
    assert _quota(base, name)["own"] is True
    token = _bot_token(org, ns, name)

    wrote = [_write(base, token, org, ns, n) for n in range(3)]
    assert [r.status_code for r in wrote] == [200, 200, 200], [r.text[:300] for r in wrote]
    refused = _write(base, token, org, ns, 3)
    mcp = _mcp_write(base, token, org, ns, 4)

    assert refused.status_code == 429, refused.text
    detail = refused.json()["detail"]
    assert (detail["code"], detail["reason"]) == ("RATE_LIMITED", "bot_daily_requests")
    assert repr(name) in detail["message"] and "3 requests" in detail["message"]
    assert mcp.status_code == 200, mcp.text
    result = mcp.json()["result"]
    assert result["isError"] is True
    shown = result["structuredContent"]
    assert (shown["code"], shown["reason"]) == ("RATE_LIMITED", "bot_daily_requests")


def test_an_org_admin_sets_no_bot_quota(base: str, ch_client: Any) -> None:
    org, _ns, name = _bot(base, ch_client)
    org_admin = _person(org, ["org_admin"], subject="quota-org-admin@example.com")

    r = _post(base, org_admin, SET, {"org": org, "subject": f"sa:{name}", "daily_requests": 3})

    assert r.status_code == 403, r.text
    assert _quota(base, name)["own"] is False


def test_a_bot_of_another_org_is_not_found_and_keeps_no_quota(base: str, ch_client: Any) -> None:
    _org, _ns, name = _bot(base, ch_client)
    other = unique_org("bot-quota")

    r = _post(base, _admin(), SET, {"org": other, "subject": f"sa:{name}", "daily_requests": 3})

    assert r.status_code == 404, r.text
    assert r.json()["detail"]["code"] == "NOT_FOUND"
    assert _quota(base, name) == {
        "rate_per_s": None,
        "burst": None,
        "daily_requests": 0,
        "daily_cost_usd": 0.0,
        "own": False,
    }


def test_a_clear_binds_a_second_process_within_one_refresh(base: str, ch_client: Any) -> None:
    org, ns, name = _bot(base, ch_client)
    quota = {"org": org, "subject": f"sa:{name}", "daily_requests": 1}
    assert _post(base, _admin(), SET, quota).status_code == 200
    token = _bot_token(org, ns, name)
    with loom_server("bot-quota-second", AUTH_ON) as second:
        overrides_adopted_sync()
        assert _write(second, token, org, ns, 0).status_code == 200
        held = _write(second, token, org, ns, 1)
        assert held.status_code == 429, held.text
        assert held.json()["detail"]["reason"] == "bot_daily_requests"

        cleared = _post(base, _admin(), SET, {"org": org, "subject": f"sa:{name}", "clear": True})
        assert cleared.status_code == 200, cleared.text
        assert cleared.json()["cleared"] is True
        overrides_adopted_sync()

        again = _write(second, token, org, ns, 2)
        assert again.status_code == 200, again.text


def _spend(ch_client: Any, org: str, ns: str, bot: str, amount: float) -> None:
    """One ledger row of `amount` USD that names `bot`."""
    ch_client.insert(
        "loom.agent_events",
        [
            [
                datetime.now(UTC),
                org,
                ns,
                "quota-it",
                "-",
                "-",
                "memory.ask",
                uuid.uuid4().hex,
                1,
                True,
                amount,
                bot,
            ]
        ],
        column_names=[
            "ts",
            "org",
            "namespace",
            "agent",
            "user_id",
            "session_id",
            "operation",
            "request_id",
            "latency_ms",
            "success",
            "upstream_cost_usd",
            "bot",
        ],
    )


def test_ledger_rows_naming_the_bot_past_its_daily_cost_refuse_its_next_call(
    base: str, ch_client: Any
) -> None:
    org, ns, name = _bot(base, ch_client)
    quota = {"org": org, "subject": f"sa:{name}", "daily_cost_usd": 0.02}
    assert _post(base, _admin(), SET, quota).status_code == 200
    _spend(ch_client, org, ns, name, 0.015)
    _spend(ch_client, org, ns, name, 0.015)
    token = _bot_token(org, ns, name)

    # A process answers from the spend it last read until it reads the bot again.
    deadline = time.monotonic() + budget_read_bound_s()
    n = 0
    while (r := _write(base, token, org, ns, n)).status_code != 429 and time.monotonic() < deadline:
        n += 1
        time.sleep(0.25)

    assert r.status_code == 429, r.text
    detail = r.json()["detail"]
    assert (detail["reason"], detail["bot"], detail["limit_usd"]) == ("bot_daily_cost", name, 0.02)
    assert detail["spent_usd"] == pytest.approx(0.03)


async def _token_for_ada(w: World, bot: str, shape: str) -> str:
    """A token of `bot` that reads as ada: a delegation token she consented to, or the
    bot's own token, flagged to act strictly for a person, which the server trusts to
    name her."""
    if shape == "delegation":
        token, _ = await _tokens(w, bot, await _keyed_bot(w, bot))
        return token
    await add_bot(w, bot, delegation="")
    return mint_token(
        subject=f"sa:{bot}",
        org=w.org,
        namespaces=[w.ordinary, w.restricted],
        roles=["viewer"],
        ttl_seconds=600,
        bot_flags={"acting_for": "strict"},
    )


async def _search_as_ada(w: World, token: str, shape: str) -> httpx.Response:
    if shape == "delegation":
        return await _search(w, token, w.ordinary)
    body = {"org": w.org, "namespace": w.ordinary, "query": "refund"}
    return await call_op(w, token, "memory.search", body, **{"X-Loom-On-Behalf-Of": w.ada})


async def _mcp_search_as_ada(w: World, token: str) -> dict[str, Any]:
    """The tool result of a delegation token's search over MCP."""
    search = {"org": w.org, "namespace": w.ordinary, "query": "refund"}
    call = {"name": "loom_search", "arguments": search}
    rpc = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": call}
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
    r = await w.client.post("/mcp", json=rpc, headers=headers)
    assert r.status_code == 200, r.text[:400]
    return dict(r.json()["result"])


async def _capped_bots(
    w: World, monkeypatch: pytest.MonkeyPatch, shape: str
) -> tuple[str, str, dict[str, str]]:
    """Two bots of the org, each with a daily cap of three requests, and each one's token of
    `shape` that reads as ada: (the bot the test spends, the other, the tokens by bot)."""
    bot, other = (f"q{uuid.uuid4().hex[:6]}x" for _ in range(2))
    monkeypatch.setattr(settings, "trusted_callers", f"sa:{bot},sa:{other}")
    await _grant_ada(w, w.ordinary)
    tokens = {name: await _token_for_ada(w, name, shape) for name in (bot, other)}
    # The caps bind once the tokens are made: the consent link a delegation starts from is
    # a call of the bot too.
    limiter = Limiter()
    limiter.adopt({ro.RATELIMIT_SUBJECT: {(w.org, n): {"daily_requests": 3} for n in tokens}})
    monkeypatch.setattr(ratelimit, "get_limiter", lambda: limiter)
    return bot, other, tokens


@pytest.mark.parametrize("shape", ["delegation", "strict"])
async def test_a_delegation_and_a_strict_call_spend_the_bots_daily_cap(
    world: World, monkeypatch: pytest.MonkeyPatch, shape: str
) -> None:
    w = world
    bot, other, tokens = await _capped_bots(w, monkeypatch, shape)

    answered = [(await _search_as_ada(w, tokens[bot], shape)).status_code for _ in range(3)]
    assert answered == [200, 200, 200]
    refused = await _search_as_ada(w, tokens[bot], shape)
    assert refused.status_code == 429, refused.text[:400]
    assert int(refused.headers["Retry-After"]) >= 1
    detail = refused.json()["detail"]
    assert (detail["reason"], detail["bot"]) == ("bot_daily_requests", bot)
    admitted = await _search_as_ada(w, tokens[other], shape)
    assert admitted.status_code == 200, admitted.text[:400]


async def test_a_delegation_token_spends_the_bots_daily_cap_on_mcp(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    w = world
    bot, other, tokens = await _capped_bots(w, monkeypatch, "delegation")

    answered = [await _mcp_search_as_ada(w, tokens[bot]) for _ in range(3)]
    assert [a["isError"] for a in answered] == [False, False, False], answered
    refused = await _mcp_search_as_ada(w, tokens[bot])
    assert refused["isError"] is True, refused
    shown = refused["structuredContent"]
    assert (shown["code"], shown["reason"], shown["bot"]) == (
        "RATE_LIMITED",
        "bot_daily_requests",
        bot,
    )
    assert shown["retry_after_s"] >= 1
    admitted = await _mcp_search_as_ada(w, tokens[other])
    assert admitted["isError"] is False, admitted
