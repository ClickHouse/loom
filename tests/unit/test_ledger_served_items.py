"""A read's ledger row counts the items its reply carried (`out_served_n`): the transports
fit the reply to its budget (`reply_budget.fit_answer`), which notes the lists it held
less of, and the ledger counts those of the handler's answer the reply held. A cut reply
counts what it kept, and each page that continues it counts its own slice."""

from __future__ import annotations

from typing import Any

import pytest

from server.core import request_work
from server.core.read_envelope import ReplyBudget, bind_budget
from server.memory.api.models_crud import MemoryListInput
from server.observability import ledger
from server.observability.events import AgentEvent
from server.operations.registry import OPERATIONS_BY_NAME
from server.transport.reply_budget import HTTP_MEASURE, Fitted, fit_answer

IDENTITY = {"org": "acme", "namespace": "team", "agent": "a", "user_id": "-", "session_id": "-"}
ENTRIES = 200
CHARS = 6_000


class _Emitter:
    def __init__(self) -> None:
        self.events: list[AgentEvent] = []

    def emit(self, event: AgentEvent) -> None:
        self.events.append(event)


@pytest.fixture
def emitter(monkeypatch: pytest.MonkeyPatch) -> _Emitter:
    em = _Emitter()
    monkeypatch.setattr(ledger, "get_emitter", lambda: em)
    return em


def _answer() -> dict[str, Any]:
    entries = [{"memory_key": f"k{i:03d}", "value": "v" * 80} for i in range(ENTRIES)]
    return {"entries": entries, "truncated": False, "total": ENTRIES}


async def _call(emitter: _Emitter, arguments: dict[str, Any]) -> tuple[Fitted, AgentEvent]:
    """One `memory.list` call as a transport serves it: its reply fitted under `CHARS`, then
    its ledger row, in the call's own work bag."""
    op = OPERATIONS_BY_NAME["memory.list"]
    asked = MemoryListInput(**arguments)
    answer = _answer()
    with request_work.bind(request_work.RequestWork()), bind_budget(ReplyBudget(CHARS, "call")):
        fitted = await fit_answer(
            op, answer, dict(answer), input_obj=asked, auth=None, measure=HTTP_MEASURE
        )
        ledger.emit_agent_event(
            op_name=op.name,
            identity=IDENTITY,
            request_id=f"r{len(emitter.events)}",
            latency_ms=3,
            success=True,
            error_code="",
            raw_args=arguments,
            result=answer,
        )
    return fitted, emitter.events[-1]


async def test_a_cut_reply_counts_the_items_it_kept_and_each_page_its_slice(
    emitter: _Emitter,
) -> None:
    first, row = await _call(emitter, {"org": "acme", "namespace": "team", "agent": "a"})
    kept = len(first.payload["entries"])
    assert 0 < kept < ENTRIES and first.kept == {"entries": (0, kept, ENTRIES)}
    assert row.args["out_served_n"] == str(kept)
    # `out_hits` still counts the handler's answer, as the assistant's label reads it.
    assert row.args["out_hits"] == str(ENTRIES)
    served, pages = kept, 1
    arguments = first.payload["cut"]["next"]["arguments"]
    while True:
        page, row = await _call(emitter, arguments)
        start, end, held = page.kept["entries"]
        assert (start, held) == (served, ENTRIES)
        assert [e["memory_key"] for e in page.payload["entries"]] == [
            f"k{i:03d}" for i in range(start, end)
        ]
        assert row.args["out_served_n"] == str(end - start)
        served, pages = end, pages + 1
        if "cut" not in page.payload:
            break
        arguments = page.payload["cut"]["next"]["arguments"]
    # Every item counted once across the pages.
    assert served == ENTRIES and pages > 2
    counts = [int(event.args["out_served_n"]) for event in emitter.events]
    assert sum(counts) == ENTRIES


async def test_a_reply_that_holds_the_whole_answer_counts_all_of_it(emitter: _Emitter) -> None:
    op = OPERATIONS_BY_NAME["memory.list"]
    arguments = {"org": "acme", "namespace": "team", "agent": "a"}
    answer = {"entries": [{"memory_key": "a"}, {"memory_key": "b"}], "truncated": False}
    with request_work.bind(request_work.RequestWork()), bind_budget(ReplyBudget(CHARS, "call")):
        fitted = await fit_answer(
            op,
            answer,
            dict(answer),
            input_obj=MemoryListInput(**arguments),
            auth=None,
            measure=HTTP_MEASURE,
        )
        # A row of another op in the same request reads no kept list of this one.
        assert request_work.reply_kept("memory.search") == {}
        ledger.emit_agent_event(
            op_name=op.name,
            identity=IDENTITY,
            request_id="whole",
            latency_ms=3,
            success=True,
            error_code="",
            raw_args=arguments,
            result=answer,
        )
    assert fitted.kept == {}
    assert emitter.events[-1].args["out_served_n"] == "2"
