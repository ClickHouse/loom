"""A stored answer (`Idempotency-Key` over HTTP, `_idempotency_key` over MCP) is kept for
the caller and each party its call runs through: the caller acting for the subject
(`impersonated_by`: a trusted caller, an end user's issuer), the bot of a delegation token
(`act`) and the agent an end user's token names (`agent_principal`).

Calls of one org and subject through two parties, or one through a party and one through
none, are two callers: under one key each runs its own call and is answered from its own
stored answer. A repeat through the same parties, under any token of them, is answered as
the first, over either transport."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Any
from unittest.mock import AsyncMock

import pytest
from pydantic import BaseModel

import server.auth.bearer as bearer_mod
import server.transport.mcp_call as mcp_call
from server.auth import authz, field_access
from server.auth.context import current_auth
from server.auth.jwt import AuthInfo, TokenError
from server.core import grant_cache
from server.core.field_classes import MASKED
from server.identity.domain import read_scope
from server.operations.base import Operation, Role
from server.settings import settings
from tests.unit.nesting_transports import Transports, probe, tool, wire
from tests.unit.principals import principal

ORG, NS = "org-a", "a"
_ARGUMENTS = {"org": ORG, "namespace": NS, "agent": "-"}


def _person(token_id: str = "t1", **claims: Any) -> AuthInfo:
    """A token of the person `u1`: their own, or with `claims` one a party carries."""
    return principal(
        Role.VIEWER,
        org=ORG,
        namespaces=(NS,),
        subject="u1",
        service_account=False,
        token_id=token_id,
        **claims,
    )


def _delegation(token_id: str, delegation_id: str) -> AuthInfo:
    """A delegation token: the bot `sa:ci` reads as `u1` under one consent."""
    return _person(
        token_id,
        act="sa:ci",
        creator="u1",
        reads_as_creator=True,
        ceiling_bound=True,
        delegation_id=delegation_id,
    )


def _end_user(agent: str) -> AuthInfo:
    """The token an issuer signs for the end user `u2` running `agent`."""
    return AuthInfo(
        subject="user:u2",
        org=ORG,
        namespaces=(),
        roles=(Role.VIEWER,),
        is_service_account=False,
        impersonated_by="issuer",
        read_scope="own_user",
        read_user_id="u2",
        agent_principal=agent,
    )


# Bearer -> the token it verifies as.
_TOKENS = {
    "u1": _person(),
    "u1-second-token": _person("t2"),
    "delegation": _delegation("t3", "d1"),
    "delegation-second-consent": _delegation("t4", "d2"),
    "ci": principal(Role.VIEWER, org=ORG, namespaces=(NS,), subject="sa:ci", token_id="t5"),
    "agent-a": _end_user("agent:a"),
    "agent-b": _end_user("agent:b"),
}
# Caller -> its bearer, and the person a trusted caller names in `X-Loom-On-Behalf-Of`.
_CALLERS = {**{name: (name, "") for name in _TOKENS if name != "ci"}, "trusted": ("ci", "u1")}
# Caller -> the parties its call runs through, as the probe's answer names them.
_OWN = "-"
_BOT = "act=sa:ci"
_TRUSTED = "impersonated_by=sa:ci"
_THROUGH = {
    "u1": _OWN,
    "u1-second-token": _OWN,
    "delegation": _BOT,
    "delegation-second-consent": _BOT,
    "trusted": _TRUSTED,
    "agent-a": "impersonated_by=issuer agent_principal=agent:a",
    "agent-b": "impersonated_by=issuer agent_principal=agent:b",
}


class _In(BaseModel):
    org: str
    namespace: str
    agent: str = "-"
    text: str = ""


class _Out(BaseModel):
    through: str
    text: str


def _through(auth: AuthInfo | None) -> str:
    """The parties of a run: each claim that is set with its value, `-` for none."""
    claims = ("impersonated_by", "act", "agent_principal")
    held = [f"{claim}={getattr(auth, claim)}" for claim in claims if getattr(auth, claim, "")]
    return " ".join(held) or _OWN


@dataclass
class _Callers:
    """Both transports around one probe write, and the parties each run of its handler
    ran through."""

    wired: Transports
    op: Operation
    ran: list[str]

    def send(self, transport: str, caller: str, key: str, text: str = "t") -> tuple[str, str]:
        """One call under `key`: whether its handler `ran`, a stored answer was served
        (`replay`) or the key was refused (`conflict`), and what the answer names."""
        bearer, on_behalf_of = _CALLERS[caller]
        arguments = {**_ARGUMENTS, "text": text}
        if transport == "http":
            headers = {"Authorization": f"Bearer {bearer}", "Idempotency-Key": key}
            if on_behalf_of:
                headers["X-Loom-On-Behalf-Of"] = on_behalf_of
            answer = self.wired.http.post(f"/v1/{self.op.name}", json=arguments, headers=headers)
            if answer.status_code == 409:
                assert answer.json()["detail"]["code"] == "IDEMPOTENT_CONFLICT"
                return "conflict", ""
            assert answer.status_code == 200, answer.text
            replayed = answer.headers.get("X-Idempotent-Replay") == "true"
            return "replay" if replayed else "ran", answer.json()["through"]
        assert not on_behalf_of, "a trusted caller names its person in an HTTP header"
        params = {"name": tool(self.op), "arguments": {**arguments, "_idempotency_key": key}}
        result = asyncio.run(mcp_call._call_tool(1, params, auth=_TOKENS[bearer]))["result"]
        if result["isError"]:
            assert result["structuredContent"]["code"] == "IDEMPOTENT_CONFLICT", result
            return "conflict", ""
        replayed = result.get("_meta", {}).get("idempotentReplay") is True
        return "replay" if replayed else "ran", result["structuredContent"]["through"]


def _wired(monkeypatch: pytest.MonkeyPatch, handler: Any) -> _Callers:
    """The probe behind the real router, the real MCP tool call, the real read scope gate
    and the real idempotency decision, over a store stand-in keyed as the decision keys
    it. The MCP tool call is entered below the endpoint's bearer verification
    (`mcp_auth._verify_bearer`), which refuses an end user's token. Each bearer verifies
    as its made-up token, `sa:ci` is a trusted caller, no bot has a daily cost bound and a
    token pinned to an end user may call the probe."""
    ran: list[str] = []

    async def _run(inp: Any) -> _Out:
        ran.append(_through(current_auth()))
        return _Out(through=await handler(), text=inp.text)

    def _verify(bearer: str) -> AuthInfo:
        if bearer not in _TOKENS:
            raise TokenError("bad token")
        return _TOKENS[bearer]

    async def _no_bound(*_a: Any, **_k: Any) -> None:
        return None

    op = probe("test.answer_by_party", _In, _Out, _run)
    wired = wire(monkeypatch, [op])
    monkeypatch.setattr(bearer_mod, "authenticate_token", AsyncMock(side_effect=_verify))
    monkeypatch.setattr(settings, "trusted_callers", "sa:ci")
    monkeypatch.setattr("server.transport.gates.bot_cost", _no_bound)
    monkeypatch.setitem(read_scope.NARROW_SAFE_OPS, op.name, "a probe: it reads no memory")
    return _Callers(wired, op, ran)


@pytest.fixture
def callers(monkeypatch: pytest.MonkeyPatch) -> _Callers:
    """The probe answers the parties its run went through."""

    async def _names_its_parties() -> str:
        return _through(current_auth())

    return _wired(monkeypatch, _names_its_parties)


@pytest.mark.parametrize(
    ("transport", "first", "second"),
    [
        ("http", "u1", "delegation"),
        ("mcp", "u1", "delegation"),
        ("http", "u1", "trusted"),
        ("http", "delegation", "u1"),
        ("mcp", "delegation", "u1"),
        ("http", "trusted", "u1"),
        ("http", "agent-a", "agent-b"),
        ("mcp", "agent-a", "agent-b"),
    ],
)
def test_a_call_through_another_party_with_the_same_key_and_body_runs(
    callers: _Callers, transport: str, first: str, second: str
) -> None:
    """A call sent with a key through one party runs its handler and is answered with its
    own result, whatever a call of the same org and subject through another party, or
    through none, stored under that key and body. A key that holds no party fails this at
    the second call."""
    assert callers.send(transport, first, "k") == ("ran", _THROUGH[first])
    assert callers.send(transport, second, "k") == ("ran", _THROUGH[second])
    assert callers.ran == [_THROUGH[first], _THROUGH[second]]


@pytest.mark.parametrize(
    ("transport", "parties"),
    [
        ("http", ("u1", "delegation")),
        ("mcp", ("u1", "delegation")),
        ("http", ("u1", "trusted")),
        ("http", ("agent-a", "agent-b")),
        ("mcp", ("agent-a", "agent-b")),
    ],
)
def test_each_party_gets_its_own_stored_answer(
    callers: _Callers, transport: str, parties: tuple[str, str]
) -> None:
    """After two parties each ran a call under one key, a repeat by either is answered from
    its own stored answer. Another body under a key is refused for the party that used the
    key, and runs for the other. A key that holds no party fails this at the second party's
    first call."""
    first, second = parties
    for caller in parties:
        assert callers.send(transport, caller, "k") == ("ran", _THROUGH[caller])
    for caller in parties:
        assert callers.send(transport, caller, "k") == ("replay", _THROUGH[caller])
    assert callers.ran == [_THROUGH[first], _THROUGH[second]]

    assert callers.send(transport, first, "of-first") == ("ran", _THROUGH[first])
    assert callers.send(transport, first, "of-first", text="other") == ("conflict", "")
    assert callers.send(transport, second, "of-first", text="other") == ("ran", _THROUGH[second])


@pytest.mark.parametrize(
    ("caller", "second_token"),
    [("u1", "u1-second-token"), ("delegation", "delegation-second-consent"), ("agent-a", "")],
)
def test_a_key_sent_over_one_transport_replays_over_the_other_through_the_same_parties(
    callers: _Callers, caller: str, second_token: str
) -> None:
    """One caller is answered from its stored answer over either transport, and so is a
    second token through the same parties: a person's second token, and the token of a
    second consent for the same bot."""
    through = _THROUGH[caller]
    assert callers.send("http", caller, "k1") == ("ran", through)
    assert callers.send("mcp", caller, "k1") == ("replay", through)
    assert callers.send("mcp", caller, "k2") == ("ran", through)
    assert callers.send("http", caller, "k2") == ("replay", through)
    assert callers.ran == [through] * 2
    if second_token:
        for transport in ("http", "mcp"):
            assert callers.send(transport, second_token, "k1") == ("replay", through)


@pytest.mark.parametrize("first", ["trusted", "delegation"])
def test_a_trusted_caller_and_a_delegation_token_of_one_bot_share_no_stored_answer(
    callers: _Callers, first: str
) -> None:
    """`impersonated_by` and `act` are two claims: a trusted caller's call and a delegation
    token's call for the same person through the same bot are two callers, in either order,
    and each is then answered from its own stored answer. A key that holds the bot under no
    claim fails this at the second caller's first call."""
    second = "delegation" if first == "trusted" else "trusted"
    for caller in (first, second):
        assert callers.send("http", caller, "k") == ("ran", _THROUGH[caller])
    for caller in (first, second):
        assert callers.send("http", caller, "k") == ("replay", _THROUGH[caller])
    assert callers.send("mcp", "delegation", "k") == ("replay", _BOT)
    assert callers.ran == [_THROUGH[first], _THROUGH[second]]


# ------------------------------------------------------------ an answer built by class


@pytest.fixture
def by_class(monkeypatch: pytest.MonkeyPatch) -> _Callers:
    """The probe answers `clear` where its request reads the class `contact` on the
    namespace and the masked form where it does not, by the real `field_access.held` over
    stand-in grants: `u1`'s grant lists `contact`, `sa:ci`'s lists no class, and neither is
    an admin of the namespace."""
    classes = {"u1": frozenset({"contact"}), "sa:ci": frozenset[str]()}

    async def _served() -> str:
        held = await field_access.held(ORG, NS)
        return "clear" if held.sees("contact") else MASKED

    async def _no_admin(org: str, namespace: str, role: Role) -> bool | None:
        return False

    async def _no_grant_role(org: str, namespace: str, subject: str) -> Role | None:
        return None

    async def _grant_map(org: str, subject: str) -> grant_cache.GrantMap:
        held = classes.get(subject)
        if held is None:
            return grant_cache.GrantMap(ranks={}, classes={})
        return grant_cache.GrantMap(ranks={NS: 1}, classes={NS: held} if held else {})

    wired = _wired(monkeypatch, _served)
    monkeypatch.setattr(authz, "row_reach", _no_admin)
    monkeypatch.setattr(authz, "subject_grant_role", _no_grant_role)
    monkeypatch.setattr(grant_cache, "grant_map", _grant_map)
    return wired


@pytest.mark.parametrize(
    ("transport", "party"), [("http", "delegation"), ("mcp", "delegation"), ("http", "trusted")]
)
def test_an_answer_built_for_a_person_is_not_the_answer_of_a_call_through_a_bot(
    by_class: _Callers, transport: str, party: str
) -> None:
    """A person who reads a field class and a bot that does not are two callers under one
    key and body: the person's call is answered in clear, the call through the bot runs and
    is answered masked, and each repeat is answered from its own stored answer. A key that
    holds no party fails this at the bot's first call."""
    assert by_class.send(transport, "u1", "k") == ("ran", "clear")
    assert by_class.send(transport, party, "k") == ("ran", MASKED)
    assert by_class.send(transport, "u1", "k") == ("replay", "clear")
    assert by_class.send(transport, party, "k") == ("replay", MASKED)
    assert by_class.ran == [_OWN, _THROUGH[party]]
