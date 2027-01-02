"""A session erasure's receipt as `erasure.status`, `erasure.list` and `erasure.request`
answer it, and as its audit rows keep it: its state, steps and codes, never a count.

A session's census counts the org's instance-transfer rows, which only a platform admin
reads, and its steps delete the derived shadow's turns of every label set, which its
requester and the namespace's admins may not be served, so any count could tell them of
a row they cannot read, whoever reads it. A namespace erasure's receipt keeps its counts
with auth off alone (`test_erasure_receipt_counts.py`). CH-free."""

from __future__ import annotations

import json
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Any

import pytest

from server.auth.context import set_current_auth
from server.erasure.api.erasure import (
    ErasureListInput,
    ErasureRequestInput,
    ErasureRequestOutput,
    ErasureStatusInput,
)
from server.erasure.app import handlers, hold_waits, saga
from server.erasure.domain import receipts
from server.erasure.store import census as erasure_census
from server.erasure.store import ledger as erasure_ledger
from server.erasure.workers import recovery
from tests.unit.erasure_saga_stub import saga_runner

ORG = "acme"
SESSION = json.dumps({"namespace": "team", "session_id": "s1"}, sort_keys=True)
ENDED = datetime(2026, 12, 1, 12, 0, 0)
# What a failed census leaves in the reason: a hidden shadow turn and a transfer's org row.
RESIDUE = {"loom.conversations": 1, "loom.instance_transfer_orgs": 1}
RESIDUE_REASON = f"verify.residue: ErasureResidueError: residue after erasure: {RESIDUE}"
CUT_REASON = "verify.residue: ErasureResidueError"
CENSUS = {"loom.conversations": 1, "loom.instance_transfer_orgs": 1, "loom.memory_evidence": 0}
REACHED = [
    {"store": "loom.conversations", "residue": 1, "rows": 4, "step": "conversations.tombstone"},
    {
        "store": "loom.instance_transfer_orgs",
        "residue": 1,
        "rows": 3,
        "step": "instance_transfers.drop",
    },
]
# The stores reached as a session erasure's receipt answers them: (store, step, residue, rows).
UNCOUNTED_REACHED = [(r["store"], r["step"], None, None) for r in REACHED]

STEPS = [
    {"step": "conversations.tombstone", "rows_affected": 4},
    {"step": "instance_transfers.drop", "rows_affected": 3},
    {"step": "verify.residue", "rows_affected": 0},
]


def _uncounted(reached: Any) -> list[tuple[str, str, int | None, int | None]]:
    return [(c.store, c.step, c.residue, c.rows) for c in reached or []]


@pytest.fixture(autouse=True)
def _no_caller() -> Any:
    set_current_auth(None)
    yield
    set_current_auth(None)


def _ledger_row(scope_type: str, scope_value: str, *, reason: str = RESIDUE_REASON) -> dict:
    detail = {
        receipts.COPIES_REACHED: REACHED,
        receipts.REACHED_AT: receipts.reached_stamp(ENDED),
    }
    return {
        "id": "e1",
        "org": ORG,
        "scope_type": scope_type,
        "scope_value": scope_value,
        "requester": "human:ana@example.com",
        "status": "failed",
        "current_step": 14,
        "requested_at": ENDED,
        "completed_at": ENDED,
        "failure_reason": reason,
        "residue_count": sum(RESIDUE.values()),
        "residue": json.dumps(RESIDUE),
        "verified_at": ENDED,
        "census": json.dumps(CENSUS),
        "detail": json.dumps(detail),
    }


async def _status(monkeypatch: pytest.MonkeyPatch, row: dict[str, Any]) -> Any:
    async def fetch(erasure_id: str) -> dict[str, Any]:
        return row

    async def readable(row: Any, detail: Any) -> bool:
        return True

    monkeypatch.setattr(erasure_ledger, "fetch_request_status", fetch)
    monkeypatch.setattr(handlers, "_authorize_status_read", readable)
    return await handlers.handle_erasure_status(ErasureStatusInput(erasure_id="e1"))


@pytest.mark.parametrize(
    "reason",
    [RESIDUE_REASON, f"max_attempts (5) exceeded; last: {RESIDUE_REASON}"],
    ids=["a failed run", "an abandoned saga"],
)
async def test_the_status_of_a_session_erasure_answers_no_count(
    monkeypatch: pytest.MonkeyPatch, reason: str
) -> None:
    """Fails when `erasure.status` of a session erasure answers what its census left, the
    census, the stores reached with their rows, or the counts its residue failure wrote:
    each counts the derived shadow's turns of every label set and the org's transfer rows,
    so the requester would learn of a turn under a label they cannot read, and of the org's
    transfer bundles. Its state, step and reason code are answered."""
    out = await _status(monkeypatch, _ledger_row("session", SESSION, reason=reason))
    assert (out.found, out.status, out.current_step, out.verified_at) == (
        True,
        "failed",
        14,
        ENDED,
    )
    assert (out.residue_count, out.residue, out.census) == (0, {}, None)
    # The stores reached keep their names and steps, which no row sets, and no count.
    assert _uncounted(out.copies_reached) == UNCOUNTED_REACHED
    head = "max_attempts (5) exceeded; last: " if reason.startswith("max_attempts") else ""
    assert out.failure_reason == f"{head}{CUT_REASON}"


async def test_the_status_of_a_namespace_erasure_keeps_its_counts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The session's cut is for every reader, auth off too; a namespace erasure's receipt
    keeps its counts with auth off, where no reader is hidden a row."""
    out = await _status(monkeypatch, _ledger_row("namespace", "team"))
    assert (out.residue_count, out.residue, out.census) == (2, RESIDUE, CENSUS)
    assert out.copies_reached is not None and len(out.copies_reached) == len(REACHED)
    assert out.failure_reason == RESIDUE_REASON


async def test_the_list_answers_a_session_erasure_without_counts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when `erasure.list` answers a session erasure's residue count, or the counts its
    residue failure wrote, which `erasure.status` withholds; with auth off a namespace
    erasure's row keeps them."""

    async def scope(org: str) -> tuple[str, dict[str, Any]]:
        return "", {}

    async def rows(org: str, **_: Any) -> list[dict[str, Any]]:
        return [
            {**_ledger_row("session", SESSION), "id": "e1", "steps_completed_count": 14},
            {**_ledger_row("namespace", "team"), "id": "e2", "steps_completed_count": 14},
        ]

    monkeypatch.setattr(handlers, "_list_scope", scope)
    monkeypatch.setattr(erasure_ledger, "list_requests", rows)
    out = await handlers.handle_erasure_list(ErasureListInput(org=ORG))
    shown = {r.erasure_id: (r.residue_count, r.failure_reason) for r in out.rows}
    assert shown == {"e1": (0, CUT_REASON), "e2": (2, RESIDUE_REASON)}


async def test_a_session_erasure_request_answers_no_count(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when `erasure.request` of a session scope, an admin's, answers its steps' rows,
    its residue, its census or the stores reached: the steps delete the shadow's turns of
    every label set and drop the org's transfer bundles."""

    async def nothing(*_: Any, **__: Any) -> None:
        return None

    @asynccontextmanager
    async def no_session() -> Any:
        yield

    async def begin(input: ErasureRequestInput, **_: Any) -> Any:
        return input, {"mirror_marked": False}, "e1", ENDED

    async def run(input: Any, row: Any, erasure_id: str, now: Any, **_: Any) -> Any:
        return ErasureRequestOutput(
            erasure_id=erasure_id,
            status="failed",
            steps=STEPS,
            requested_at=ENDED,
            completed_at=ENDED,
            residue_count=2,
            residue=RESIDUE,
            verified_at=ENDED,
            census=CENSUS,
            copies_reached=REACHED,
        )

    monkeypatch.setattr(handlers, "require_session_rollout", nothing)
    monkeypatch.setattr(hold_waits, "require_holds_rollout", nothing)
    monkeypatch.setattr(handlers, "saga_session", no_session)
    monkeypatch.setattr(handlers, "begin_erasure", begin)
    monkeypatch.setattr(handlers, "_run_recorded", run)
    out = await handlers.handle_erasure_request(
        ErasureRequestInput(org=ORG, scope_type="session", scope_value=SESSION, requester="r")
    )
    assert (out.erasure_id, out.status, out.verified_at) == ("e1", "failed", ENDED)
    assert [(s.step, s.rows_affected) for s in out.steps] == [(s["step"], 0) for s in STEPS]
    assert (out.residue_count, out.residue, out.census) == (0, {}, None)
    assert _uncounted(out.copies_reached) == UNCOUNTED_REACHED


@pytest.mark.parametrize(
    ("subject", "kept"),
    [
        (
            {"erasure_id": "e1", "steps": STEPS, "census": CENSUS, "reach_extra": []},
            {
                "erasure_id": "e1",
                "steps": [{**s, "rows_affected": 0} for s in STEPS],
                "census": None,
                "reach_extra": [],
            },
        ),
        (
            {"erasure_id": "e1", "error": RESIDUE_REASON, "steps_completed": ["a"]},
            {"erasure_id": "e1", "error": CUT_REASON, "steps_completed": ["a"]},
        ),
        (
            {
                "erasure_id": "e1",
                "last_error": RESIDUE_REASON,
                "residue_count": 2,
                "completed_steps": ["a"],
            },
            {
                "erasure_id": "e1",
                "last_error": CUT_REASON,
                "residue_count": 0,
                "completed_steps": ["a"],
            },
        ),
    ],
    ids=["erasure.completed", "erasure.failed", "erasure.abandoned"],
)
def test_a_session_erasure_s_audit_rows_keep_no_count(
    subject: dict[str, Any], kept: dict[str, Any]
) -> None:
    """Fails when an audit row of a session erasure keeps its steps' rows, its census, its
    residue count or the counts its residue failure wrote: `audit.list` serves the row to
    the namespace's admins, who may not read every label set of its shadow nor the org's
    transfers. A speaker erasure's row is its own rule's and keeps them."""
    session = {"scope_type": "session", "mirror_marked": False}
    assert receipts.audit_subject(session, subject) == kept
    speaker = {"scope_type": "speaker", "mirror_marked": False}
    assert receipts.audit_subject(speaker, subject) == subject


def _emitted(monkeypatch: pytest.MonkeyPatch) -> dict[str, dict[str, Any]]:
    """Each audit row the saga or the recovery worker writes, by event type, its subject."""
    rows: dict[str, dict[str, Any]] = {}

    async def emit(*, event_type: str, subject: dict[str, Any], **_: Any) -> None:
        rows[event_type] = subject

    monkeypatch.setattr("server.observability.audit.emit", emit)
    monkeypatch.setattr("server.observability.audit.emit_strict", emit)
    return rows


async def _run_session_saga() -> Any:
    input = ErasureRequestInput(org="o", scope_type="session", scope_value=SESSION, requester="r")
    input, row, erasure_id, now = await saga.begin_erasure(input)
    return await saga.run_saga(
        input=input, row=row, erasure_id=erasure_id, requested_at=now, previously_completed=set()
    )


async def test_a_completed_session_saga_writes_its_audit_row_without_counts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the `erasure.completed` row a session saga writes keeps a step's rows or
    its census."""
    saga_runner(monkeypatch)
    rows = _emitted(monkeypatch)
    out = await _run_session_saga()
    assert out.status == "completed"
    subject = rows["erasure.completed"]
    assert subject["census"] is None
    assert [s["step"] for s in subject["steps"]] == [s.step for s in out.steps]
    assert {s["rows_affected"] for s in subject["steps"]} == {0}


async def test_a_failed_session_saga_writes_its_audit_row_without_counts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the `erasure.failed` row of a session saga whose census found rows keeps
    the counts its residue failure wrote."""
    saga_runner(monkeypatch)
    rows = _emitted(monkeypatch)

    async def left(*_: Any, **__: Any) -> dict[str, int]:
        return dict(RESIDUE)

    monkeypatch.setattr(erasure_census, "residue_census", left)
    out = await _run_session_saga()
    assert out.status == "failed"
    assert rows["erasure.failed"]["error"] == CUT_REASON


async def test_an_abandoned_session_saga_writes_its_audit_row_without_counts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the `erasure.abandoned` row of a session saga keeps its residue count or
    the counts of the residue failure it last ended with."""
    saga_runner(monkeypatch)
    rows = _emitted(monkeypatch)
    row: Any = {
        "id": "00000000-0000-0000-0000-000000000003",
        "org": "o",
        "scope_type": "session",
        "scope_value": SESSION,
        "requester": "r",
        "actor": "human:admin",
        "urgency": "normal",
        "purge": True,
        "mirror_marked": False,
        "attempts": 5,
        "steps_completed": [],
        "requested_at": ENDED,
        "failure_reason": RESIDUE_REASON,
        "residue": json.dumps(RESIDUE),
        "completed_at": ENDED,
    }
    await recovery._abandon(
        row=row,
        cfg=recovery.RecoveryConfig(),
        result=recovery.RecoveryResult(),
        attempts=5,
        last_error=RESIDUE_REASON,
        completed=set(),
        verify={"residue_count": 2, "residue": json.dumps(RESIDUE)},
    )
    subject = rows["erasure.abandoned"]
    assert (subject["residue_count"], subject["last_error"]) == (0, CUT_REASON)
