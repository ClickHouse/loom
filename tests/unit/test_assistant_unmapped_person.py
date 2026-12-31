"""The chat route files its ledger row under the upstream person a trusted caller acting as
itself answers (`X-Loom-Unmapped-Person`), as `user_id` `unmapped:<id>`, on every exit
under an org, a mirrored answer's marked row included, and under no one for any other
caller, for an org-wide token or for a malformed id."""

from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.settings import settings
from tests.unit.test_assistant_authorization import HEADERS, NS, ORG, QUESTION, ROUTE, _caller
from tests.unit.test_assistant_authorization import client as client  # the fixture
from tests.unit.test_assistant_authorization import world as world  # the fixture

GATEWAY = "gateway"
_UNMAPPED = "X-Loom-Unmapped-Person"


@pytest.fixture
def ledger(client: Any, monkeypatch: pytest.MonkeyPatch) -> tuple[Any, list[dict[str, str]]]:
    """The route's client, and the identity each ledger row is filed under."""
    from server.assistant.app import routes

    http, _ = client
    rows: list[dict[str, str]] = []

    def emit(*, identity: dict[str, str], **_kw: Any) -> None:
        rows.append(identity)

    monkeypatch.setattr(routes, "emit_agent_event", emit)
    monkeypatch.setattr(settings, "trusted_callers", GATEWAY)
    return http, rows


def _as(monkeypatch: pytest.MonkeyPatch, subject: str, org: str = ORG) -> None:
    from server.assistant.app import routes

    bearer = _caller(subject=subject, org=org, is_service_account=True)
    monkeypatch.setattr(
        routes, "verify_bearer_header", AsyncMock(side_effect=lambda *_a, **_k: bearer)
    )


def test_a_trusted_caller_acting_as_itself_files_a_completed_answer_under_the_person(
    ledger: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    http, rows = ledger
    _as(monkeypatch, GATEWAY)
    headers = {**HEADERS, _UNMAPPED: " U123:ada@example.com "}
    r = http.post(ROUTE, headers=headers, json={"messages": QUESTION})
    assert r.status_code == 200, r.text
    (identity,) = rows
    assert identity["user_id"] == "unmapped:U123:ada@example.com"


def test_a_refused_answer_is_filed_under_the_person_too(
    ledger: Any, world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the person is filed only once the answer is admitted: a refusal is the
    person's call as well."""
    http, rows = ledger
    _as(monkeypatch, GATEWAY)
    world.denied = True
    r = http.post(ROUTE, headers={**HEADERS, _UNMAPPED: "U123"}, json={"messages": QUESTION})
    assert r.status_code == 403
    (identity,) = rows
    assert identity["user_id"] == "unmapped:U123"


@pytest.mark.parametrize(
    ("subject", "org", "extra"),
    [
        ("sa:other", ORG, {_UNMAPPED: "U123"}),  # not a trusted caller
        # acting for a person
        (GATEWAY, ORG, {_UNMAPPED: "U123", "X-Loom-On-Behalf-Of": "ada@example.com"}),
        (GATEWAY, ORG, {_UNMAPPED: "U 123"}),  # malformed
        (GATEWAY, ORG, {_UNMAPPED: "x" * 257}),  # past the bound
        (GATEWAY, ORG, {_UNMAPPED: "  "}),
        # An org-wide token is refused, and its row is under no org, which no erasure reaches.
        (GATEWAY, "*", {_UNMAPPED: "U123"}),
    ],
)
def test_the_row_is_filed_under_no_person_for_any_other_request(
    ledger: Any, monkeypatch: pytest.MonkeyPatch, subject: str, org: str, extra: dict[str, str]
) -> None:
    http, rows = ledger
    _as(monkeypatch, subject, org)
    http.post(ROUTE, headers={**HEADERS, **extra}, json={"messages": QUESTION})
    (identity,) = rows
    assert identity["user_id"] == "-"


def test_a_mirrored_answers_marked_row_keeps_the_person(
    ledger: Any, world: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The namespace's mirrored sources mark the answer, so its row goes to the private
    ledger, which keeps the row's identity and only counts and a status of its arguments.
    Fails when the person is not on that row: the bots listing reads it there, and a user
    erasure of `unmapped:<id>` finds it there."""
    from server.assistant.app import routes
    from server.core.diagnostics import private_work
    from server.observability import events
    from server.observability import ledger as op_ledger

    http, _ = ledger
    _as(monkeypatch, GATEWAY)
    world.mirror_sources = [{"namespace": NS, "source_id": "source"}]
    dispatched: list[Any] = []
    # The real row, as the ledger builds it, held at its dispatch.
    monkeypatch.setattr(op_ledger, "_dispatch_event", lambda e: dispatched.append(e) or False)
    monkeypatch.setattr(routes, "emit_agent_event", op_ledger.emit_agent_event)
    r = http.post(ROUTE, headers={**HEADERS, _UNMAPPED: "U123"}, json={"messages": QUESTION})
    assert r.status_code == 200, r.text
    (event,) = dispatched
    assert event.mirror_marked is True

    inserted: list[tuple[str, list[dict[str, Any]]]] = []

    class Private:
        async def insert(self, table: str, rows: list[dict[str, Any]], **_kw: Any) -> None:
            inserted.append((table, rows))

    async def commit() -> None:
        with private_work():
            await events.write_marked_request_event(event)

    monkeypatch.setattr(events, "get_client", lambda: Private())
    asyncio.run(commit())
    [(table, [row])] = inserted
    assert table == "loom.agent_events_private"
    assert (row["operation"], row["agent"], row["user_id"], row["subject"]) == (
        "assistant.ask",
        "-",
        "unmapped:U123",
        GATEWAY,
    )
