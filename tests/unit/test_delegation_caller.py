"""Who a delegation token's call is: the person, made by an agent. Its writes record
`process:<person>` (`provenance.writer_actor`), so every check that tells a person from an
agent judges the bot as an agent, the request ledger names the person as `subject` and the
bot as `impersonated_by`, over MCP as over HTTP, and the audit row of a restricted read is
the process's and names the bot.

A defect these fail on: a delegation token reading hidden text or setting protection as a
person, its write to a namespace under Agent drafts published past review, it deciding
drafts and proposals or verifying a memory as a person, or an MCP call's ledger row or a
restricted read's audit row leaving the bot out."""

from __future__ import annotations

import asyncio
import contextvars
from collections.abc import Iterator
from typing import Any

import pytest

from server.auth.context import set_current_auth
from server.auth.jwt import AuthInfo, mint_token, verify_token
from server.core.errors import AuthInsufficientError
from server.core.principals import process_caller
from server.identity.app import reviewers
from server.knowledge.app import document_rules
from server.knowledge.domain import document_review
from server.knowledge.domain.review_rules import review_rules_of
from server.memory.app import verify
from server.memory.app.provenance import writer_actor
from tests.unit.delegation_tokens import delegation_token


def _delegation() -> AuthInfo:
    """Ada's delegation token for the help desk bot, a writer in `support`."""
    return verify_token(delegation_token(ns_roles={"support": "writer"}))


@pytest.fixture
def bot_reading_as_ada() -> Iterator[AuthInfo]:
    auth = _delegation()
    set_current_auth(auth)
    try:
        yield auth
    finally:
        set_current_auth(None)


def test_a_delegation_token_writes_as_the_person_made_by_an_agent(
    bot_reading_as_ada: AuthInfo,
) -> None:
    assert process_caller(bot_reading_as_ada) and not bot_reading_as_ada.is_service_account
    assert writer_actor() == document_rules.review_actor() == "process:ada"
    assert verify._actor_for_caller("human:ada") == "process:ada"


def test_the_persons_own_token_still_writes_as_the_person() -> None:
    own = mint_token("ada", "acme", ["support"], ["writer"], is_service_account=False)
    set_current_auth(verify_token(own))
    try:
        assert writer_actor() == "human:ada" and reviewers.person() is not None
    finally:
        set_current_auth(None)


@pytest.mark.parametrize("act", ["include_hidden", "protection", "prefixes", "hidden_visible"])
def test_a_delegation_token_is_refused_every_persons_act_over_http(
    bot_reading_as_ada: AuthInfo, monkeypatch: pytest.MonkeyPatch, act: Any
) -> None:
    monkeypatch.setattr(document_rules.invocation, "call_transport", lambda: "http")
    with pytest.raises(AuthInsufficientError) as refused:
        document_rules.require_person(act)
    reason = "include_hidden_person_only" if act == "include_hidden" else "person_only"
    assert refused.value.extra["reason"] == reason


def test_a_delegation_tokens_write_is_judged_as_an_agents(bot_reading_as_ada: AuthInfo) -> None:
    """Under Agent drafts its edit of a live document waits as a draft, and a protected
    prefix locks it, as for any agent."""
    actor = document_rules.review_actor()
    assert document_review.rules_decide("knowledge.upsert", actor=actor)
    drafts = review_rules_of([], "on")
    verdict = document_review.decide(
        "knowledge.upsert", actor=actor, owner_kind="loom", uri="a.md", exists=True, rules=drafts
    )
    assert verdict.decision == "draft"
    protected = review_rules_of([{"prefix": "", "set_by": "human:bob", "set_at": None}])
    verdict = document_review.decide(
        "knowledge.upsert", actor=actor, owner_kind="loom", uri="a.md", rules=protected
    )
    assert verdict.decision == "locked"


def test_a_delegation_token_decides_no_draft_or_proposal(bot_reading_as_ada: AuthInfo) -> None:
    assert reviewers.person() is None


def test_an_mcp_call_with_a_delegation_token_names_the_bot_in_the_ledger(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The row an MCP `tools/call` files (a refused one here, through the real emitter):
    the person as `subject`, the bot as `impersonated_by`."""
    from server.observability import ledger
    from server.transport import mcp_call

    rows: list[Any] = []

    class _Emitter:
        def emit(self, event: Any) -> None:
            rows.append(event)

    async def _no_defaults(auth: Any, client_name: str | None = None) -> None:
        return None

    monkeypatch.setattr(ledger, "get_emitter", lambda: _Emitter())
    monkeypatch.setattr(mcp_call, "_caller_defaults", _no_defaults)
    params = {"name": "loom_memory_get", "arguments": {"memory_key": 5}}
    # A copied context: the call binds the token, which must not reach later tests.
    contextvars.copy_context().run(asyncio.run, mcp_call._call_tool(2, params, auth=_delegation()))
    [row] = rows
    assert (row.error_code, row.subject, row.impersonated_by) == (
        "VALIDATION_FAILED",
        "ada",
        "sa:helpdesk",
    )


def test_an_mcp_refusal_of_a_delegation_tokens_namespace_names_the_bot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The screen's refusal of a namespace outside the token's roles, the row MCP files
    before any op runs (`mcp_ledger.emit_token_refusal`): the bot as `impersonated_by`."""
    from server.auth import delegation
    from server.observability import ledger
    from server.transport import mcp_auth

    rows: list[Any] = []

    class _Emitter:
        def emit(self, event: Any) -> None:
            rows.append(event)

    async def _active(org: str, person: str) -> bool:
        return True

    monkeypatch.setattr(ledger, "get_emitter", lambda: _Emitter())
    monkeypatch.setattr(delegation, "creator_account_active", _active)
    arguments = {"org": "acme", "namespace": "billing", "memory_key": 5}
    req = {
        "id": 3,
        "method": "tools/call",
        "params": {"name": "loom_memory_get", "arguments": arguments},
    }
    refused = asyncio.run(mcp_auth._screen_tool_call(req, _delegation()))
    assert refused is not None and refused["result"]["isError"]
    [row] = rows
    assert (row.error_code, row.status_class) == ("NAMESPACE_NOT_ACCESSIBLE", "client")
    assert (row.subject, row.impersonated_by) == ("ada", "sa:helpdesk")


@pytest.mark.asyncio
async def test_a_restricted_read_with_a_delegation_token_is_audited_as_the_bots(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The `namespace.restricted_access` row records `process:ada`, as her writes do, and
    names the bot, so the trail never says Ada read the namespace herself."""
    from server.identity.app import namespace_classification, restricted_access
    from server.observability import audit

    rows: list[dict[str, Any]] = []

    async def _emit(event_type: str, **row: Any) -> str:
        rows.append(row)
        return "hash"

    monkeypatch.setattr(audit, "emit", _emit)
    monkeypatch.setitem(namespace_classification._cache, "acme", (1e12, frozenset({"support"})))
    assert await restricted_access.note_restricted_access(
        _delegation(), op="memory.search", org="acme", namespace="support", transport="http"
    )
    [row] = rows
    assert row["actor"] == "process:ada"
    assert row["subject"]["act"] == "sa:helpdesk"
