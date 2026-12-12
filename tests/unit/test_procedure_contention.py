"""A procedure write that other writers of its row beat on every attempt answers the
retryable 503 `ADMISSION_CONTENDED`. Each attempt is refused by its precondition before
it stores a version, so the same call can be sent again."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from fastapi import HTTPException

import server.memory.app.write as memory_write
from server.core.errors import LoomServerError, classified, handler_failure_detail
from server.knowledge.api.ops_corrections import knowledge_corrections_apply
from server.knowledge.app import corrections_apply
from server.memory.api.models_procedure import ProcedureEvolveInput, ProcedureReviseInput
from server.memory.api.ops_procedure import procedure_evolve, procedure_revise
from server.memory.app.procedure_evolve import handle_procedure_evolve, handle_procedure_revise
from server.memory.domain.procedure_graph import ProcedureGraph, graph_digest
from server.memory.store.pg_memory import AdmissionContendedError
from server.operations.base import Operation
from tests.unit.test_procedure_found_identity import (
    _ASKED,
    KEY,
    SHA,
    VERSION,
    _graph,
    _stored_under,
)

AT = ("reader", "-", "-")
LONGER = _graph("a", "b", "verify")
# What each lost attempt waits, the sixth before the error: a quarter second more each time.
WAITS = [0.25, 0.5, 0.75, 1.0, 1.25, 1.5]


def _raced(
    monkeypatch: pytest.MonkeyPatch, *reads: str
) -> tuple[list[str], list[float], list[Any]]:
    """A stored procedure whose reads serve the hashes `reads` in turn, then the last of
    them. A write conditioned on another hash than `SHA` is refused 409
    `PRECONDITION_FAILED`, as one another writer beat is. Answers the hash each attempted
    write was conditioned on, the waits made after a lost attempt and the writes that
    landed."""
    landed = _stored_under(monkeypatch, AT, reads=reads)
    store = memory_write.handle_memory_set
    attempts: list[str] = []
    waits: list[float] = []

    async def _set(inp: Any) -> Any:
        attempts.append(inp.if_match_sha256)
        return await store(inp)

    async def _wait(seconds: float) -> None:
        waits.append(seconds)

    monkeypatch.setattr(memory_write, "handle_memory_set", _set)
    monkeypatch.setattr("asyncio.sleep", _wait)
    return attempts, waits, landed


def _call(op: Operation) -> Any:
    """`op` called on the stored procedure."""
    if op is procedure_revise:
        return handle_procedure_revise(ProcedureReviseInput(**_ASKED, graph=LONGER))
    return handle_procedure_evolve(ProcedureEvolveInput(**_ASKED))


def _answered(error: LoomServerError, op: Operation) -> tuple[int, dict[str, Any]]:
    """The status and body both transports answer a handler's `error` on `op` with."""
    status = error.status_code
    detail = handler_failure_detail(error.to_detail(), status, op.idempotent)
    return status, classified(detail, status)


@pytest.mark.parametrize("op", [procedure_revise, procedure_evolve], ids=lambda op: op.name)
def test_six_lost_writes_answer_the_retryable_503(
    monkeypatch: pytest.MonkeyPatch, op: Operation
) -> None:
    """Fails when the sixth loss ends the call in an error the transports answer as 500
    `INTERNAL_ERROR`, or as a 503 a client does not send again: neither op is
    idempotent, so its 503 is retryable only when the error says the call stored
    nothing."""
    attempts, waits, landed = _raced(monkeypatch, "moved")
    with pytest.raises(AdmissionContendedError) as lost:
        asyncio.run(_call(op))
    status, body = _answered(lost.value, op)
    assert (status, body["code"], body["category"]) == (503, "ADMISSION_CONTENDED", "capacity")
    assert body["retryable"] is True and body["retry_after_s"] == 1
    # The message names the procedure and none of its content.
    assert KEY in body["message"]
    assert "verify" not in body["message"] and "when shipping" not in body["message"]
    # Six attempts, each conditioned on a fresh read, a longer wait after each; no version.
    assert attempts == ["moved"] * 6 and waits == WAITS and landed == []


def test_a_write_that_lands_on_the_sixth_attempt_answers_its_version(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when five losses end the call: the sixth attempt reads the row again, its
    write lands and the answer is that write's version."""
    attempts, waits, landed = _raced(monkeypatch, *["moved"] * 5, SHA)
    out = asyncio.run(_call(procedure_revise))
    assert attempts == ["moved"] * 5 + [SHA] and waits == WAITS[:5]
    (write,) = landed
    assert write.value["steps"] == ["a", "b", "verify"]
    assert (out.version, out.revision, out.outcome) == (VERSION, 2, "opened")


def test_a_refusal_of_another_code_is_raised_as_it_came(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when a write refused for another reason than a lost race is tried again or
    answered as contention: a locked row's 423 leaves the call as the write raised it."""
    _, waits, _ = _raced(monkeypatch, SHA)
    locked = HTTPException(status_code=423, detail={"code": "LOCKED", "message": "locked"})
    attempts: list[Any] = []

    async def _set(inp: Any) -> Any:
        attempts.append(inp)
        raise locked

    monkeypatch.setattr(memory_write, "handle_memory_set", _set)
    with pytest.raises(HTTPException) as refused:
        asyncio.run(_call(procedure_revise))
    assert refused.value is locked and len(attempts) == 1 and waits == []


def test_a_plan_item_whose_revision_keeps_losing_ends_the_accept_with_the_503(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the accept of a correction plan stores a lost race as the item's
    refusal, or ends in an internal error: the 503 leaves the accept as it came, and
    the accept, which is idempotent, is sent again and goes on from the item."""
    _raced(monkeypatch, "moved")
    serving = graph_digest(ProcedureGraph.model_validate(_graph("a", "b")))
    target = dict(zip(("agent", "user_id", "session_id"), AT, strict=True))
    item = {
        "item": "steps",
        "action": "procedure",
        "target": {**target, "memory_key": KEY, "graph_digest": serving},
        "value": LONGER,
    }
    plan = {"org": "o", "namespace": "ns", "correction_id": "c1"}
    with pytest.raises(AdmissionContendedError) as lost:
        asyncio.run(corrections_apply._revise(plan, item))
    status, body = _answered(lost.value, knowledge_corrections_apply)
    assert (status, body["code"], body["retryable"]) == (503, "ADMISSION_CONTENDED", True)
