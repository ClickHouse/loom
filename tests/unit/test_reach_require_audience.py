"""A bot registered to require an audience (`require_audience`): its call that answers
content and names no audience, by field, header or token, is refused 400
`audience_required` before anything is read for it, and counted as an auth refusal, a
write whose answer quotes memories included; the same call with an audience, any op that
answers no content, and an unflagged bot pass."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest

from server.auth import reach, sharing
from server.auth.bot_flags import BotFlags
from server.core import instances
from server.core.errors import AudienceRequestError, AudienceRequiredError
from server.operations.registry import OPERATIONS_BY_NAME
from server.transport import gates
from tests.unit.principals import principal

ORG = "acme"
CONTENT_OPS = (
    "search.query",
    "knowledge.get",
    "memory.search",
    "memory.record.query",
    "context.pack",
)
_FLAGGED = BotFlags(require_audience=True)


@pytest.fixture(autouse=True)
def members(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The org's one group with members, `group:g`; yields the orgs whose groups were read."""
    reads: list[str] = []

    async def _groups(org: str) -> set[str]:
        reads.append(org)
        return {"group:g"}

    async def _fleet(_migration: int) -> bool:
        return True

    monkeypatch.setattr(sharing, "groups_with_members", _groups)
    monkeypatch.setattr(instances, "fleet_at_cached", _fleet)
    return reads


@pytest.fixture
def refusals(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    from server.observability.metrics import auth_refusal_reason

    counted: list[str] = []

    def record(error: Any, *, transport: str, surface: str = "other", n: int = 1) -> None:
        counted.append(f"{auth_refusal_reason(error)} {transport} {surface}")

    monkeypatch.setattr(gates, "record_auth_refusal", record)
    return counted


def _audience(
    op: str,
    *,
    field: str | None = None,
    header: str | None = None,
    flags: BotFlags = _FLAGGED,
    **token: Any,
) -> reach.Reach:
    caller = principal("viewer", bot_flags=flags, **token)
    payload = SimpleNamespace(org=ORG, audience=field)
    resolved, _ = asyncio.run(
        gates.audience(OPERATIONS_BY_NAME[op], caller, payload, header, transport="http")
    )
    return resolved


@pytest.mark.parametrize("op", CONTENT_OPS)
def test_a_content_read_that_names_no_audience_is_refused(
    op: str, refusals: list[str], members: list[str]
) -> None:
    """Fails when a bot that must name an audience is served an answer kept to no one, or
    refused under another status or reason than a missing argument's, or uncounted."""
    with pytest.raises(AudienceRequiredError) as refused:
        _audience(op)
    error = refused.value
    assert isinstance(error, AudienceRequestError)
    assert (error.status_code, error.code) == (400, "VALIDATION_FAILED")
    assert error.extra == {"reason": "audience_required", "field": "audience"}
    # The argument first: MCP reads no header.
    assert str(error).startswith(
        "this bot must name an audience on every call that answers content: send the audience "
        "argument"
    )
    assert "X-Loom-Audience" in str(error)
    assert refusals == ["audience_required http op"]
    assert members == [], "refused before anything is read"


@pytest.mark.parametrize("op", CONTENT_OPS)
def test_the_field_the_header_or_a_bound_token_names_the_audience(
    op: str, refusals: list[str]
) -> None:
    for resolved in (
        _audience(op, field="group:g"),
        _audience(op, header="group:g"),
        _audience(op, aud_principal="group:g"),
    ):
        assert resolved.audience.wire() == "group:g" and resolved.narrowed
    assert refusals == []


def test_a_write_that_answers_content_is_refused_too(refusals: list[str]) -> None:
    """Fails when a bot that must name an audience is served, without one, a write whose
    answer carries content: `memory.set` answers excerpts of related memories."""
    assert not OPERATIONS_BY_NAME["memory.set"].read_only
    with pytest.raises(AudienceRequiredError):
        _audience("memory.set")
    assert _audience("memory.set", header="group:g").audience.wire() == "group:g"
    assert refusals == ["audience_required http op"]


def test_an_op_that_answers_no_content_and_an_unflagged_bot_pass(refusals: list[str]) -> None:
    assert _audience("ops.capabilities").audience is reach.SELF
    assert _audience("grants.list").audience is reach.SELF
    assert _audience("search.query", flags=BotFlags()).audience is reach.SELF
    assert _audience("search.query", flags=BotFlags(read_only=True)).audience is reach.SELF
    assert refusals == []


def test_the_bot_acting_for_a_person_or_holding_a_delegation_is_refused_too(
    refusals: list[str],
) -> None:
    """The bot's flags ride on the token a trusted bot acts for a person with, and on a
    delegation token, so neither reads content without an audience."""
    person = {"subject": "bob@example.com", "service_account": False}
    with pytest.raises(AudienceRequiredError):
        _audience("search.query", impersonated_by="sa:helper", **person)
    with pytest.raises(AudienceRequiredError):
        _audience("search.query", act="sa:helper", delegation_id="c1", **person)
    assert refusals == ["audience_required http op"] * 2


def test_a_grants_only_bot_is_refused_as_grants_only_before_its_missing_audience(
    refusals: list[str], members: list[str]
) -> None:
    """Fails when a bot that is grants-only and must name an audience is refused 400
    `audience_required` for a content read that names none, or has its audience read:
    the gate refuses its content read whatever it names (`bot_flags.refuses_op`), so the
    call reads for no audience and the grants-only refusal answers it, as for a namespace
    that does not exist, counted `grants_only_read`."""
    flags = BotFlags(grants_only=True, require_audience=True)
    for named in ({}, {"field": "group:g"}):
        assert _audience("search.query", flags=flags, **named).audience is reach.SELF
    assert refusals == [] and members == []

    from server.auth import authz

    caller = principal("viewer", bot_flags=flags)
    op = OPERATIONS_BY_NAME["search.query"]
    target = gates.Target(
        org=ORG, namespace="team", named_namespace="team", register_namespace="team"
    )
    with pytest.raises(PermissionError) as refused:
        gates.bot_flags_gate(op, caller, target, transport="http")
    assert str(refused.value) == authz.missing_namespace_message(
        caller, op.required_role, ORG, "team"
    )
    assert refusals == ["grants_only_read http op"]


def test_an_audience_that_resolves_to_nothing_still_refuses(members: list[str]) -> None:
    """A flagged bot whose audience cannot be resolved is refused, never served the
    caller's own reach."""
    from server.core.errors import ValidationError

    with pytest.raises(ValidationError) as refused:
        _audience("search.query", field="group:nobody")
    assert refused.value.extra["reason"] == "audience_unresolved"
    assert members == [ORG]
