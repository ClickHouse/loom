"""A memory or record read of the present answers the shared coverage block: one `memory`
leg counting the rows served, read partly when the request's audience cut a namespace,
the namespaces withheld for their default label, and the absence sentence on an empty
answer. A read at another time keeps its past-time block, and a row the caller or the
request's audience cannot read is counted nowhere: a read by id answers it as an id nothing
holds."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any

import pytest

import server.memory.app.records as records
import server.memory.store as memory_repo
from server.auth import authz, reach
from server.core import label_scope, pg
from server.core.label_scope import LabelScope
from server.core.read_envelope import Coverage
from server.knowledge.app import coverage_tally
from server.memory.api.models_crud import (
    MemoryGetByIdInput,
    MemoryGetByIdOutput,
    MemoryGetInput,
    MemoryGetOutput,
    MemoryListInput,
    MemoryListOutput,
)
from server.memory.api.models_records import (
    MemoryRecordHistoryInput,
    MemoryRecordQueryInput,
    MemoryRecordQueryOutput,
    MemoryRecordRow,
)
from server.memory.api.models_temporal import MemoryHistoryInput
from server.memory.app import curation, handlers, id_namespace, past_time, query
from server.memory.app.past_time import HistoryGuard
from server.memory.app.read_coverage import present_read_coverage
from server.memory.app.search import pg_validation
from server.memory.store.history import HistoryVersion

ABSENCE = "An empty result is not evidence of absence."
RID = "11111111-1111-4111-8111-111111111111"
MID = "6f1f0a52-6f5b-4f0c-9d5e-0d4b8f1f2a10"
# A past-time block names the clock it read by; a block of the present names none.
PAST = Coverage(
    complete=True,
    summary="Read as recorded.",
    clock="record",
    known_as_of=datetime(2026, 1, 1, tzinfo=UTC),
)


def test_a_read_with_nothing_withheld_is_complete() -> None:
    cov = present_read_coverage(2)
    assert cov.complete
    assert cov.summary == "Searched memory."
    assert [(leg.leg, leg.state, leg.hits) for leg in cov.legs] == [("memory", "searched", 2)]
    assert cov.withheld == {}


def test_an_empty_read_says_absence_proves_nothing() -> None:
    cov = present_read_coverage(0)
    assert cov.complete
    assert cov.summary == f"Searched memory. {ABSENCE}"
    # An answer that holds something other than rows is not empty.
    assert ABSENCE not in present_read_coverage(0, empty=False).summary


def _audience_bound() -> Any:
    return reach.bound(
        reach.Reach(org="acme", audience=reach.Audience("group", "support", "group:support"))
    )


def test_a_namespace_withheld_for_its_label_is_counted() -> None:
    with _audience_bound():
        reach.note_withheld("acme-finance", "labelled_namespace")
        cov = present_read_coverage(1)
    assert not cov.complete
    assert cov.withheld == {"labelled_namespace": 1}
    assert cov.legs[0].state == "partial"


def test_a_namespace_the_audience_cut_reads_the_leg_partly_and_counts_nothing() -> None:
    with _audience_bound():
        reach.note_withheld("acme-finance")
        cov = present_read_coverage(1)
    assert not cov.complete
    assert cov.withheld == {}
    assert cov.legs[0].state == "partial"


def test_a_read_that_counted_for_its_audience_reads_partly_only_for_what_went_uncounted() -> None:
    """A record read for an audience counts what the audience withheld for its label in
    its tally: the count is the answer's, and the leg reads searched whatever namespace
    the label sets named that the audience cut, unless part of the cost went uncounted or
    no count covers it (`lost`). Fails when a counted read still reads partial, or an
    uncounted one reads searched."""
    with _audience_bound(), coverage_tally.collect() as tally:
        reach.note_withheld("acme-finance")
        reach.note_label_withheld(frozenset({"support~derived"}))
        coverage_tally.add_withheld("label", {("support", "r1")})
        uncounted = present_read_coverage(1, tally=tally)
        coverage_tally.labels_counted({"support~derived"})
        counted = present_read_coverage(1, tally=tally)
        lost = present_read_coverage(1, tally=tally, lost=True)
    assert [leg.state for leg in uncounted.legs] == ["partial"]
    assert [leg.state for leg in counted.legs] == ["searched"]
    assert [leg.state for leg in lost.legs] == ["partial"]
    assert uncounted.withheld == counted.withheld == lost.withheld == {"label": 1}
    assert not counted.complete


# An id held where the request's audience does not read, one held where the caller does
# not read, and one nothing holds.
CUT_ID, LACKED_ID, NO_ID = MID, RID, "22222222-2222-4222-8222-222222222222"


@pytest.fixture
def held_ids(monkeypatch: pytest.MonkeyPatch) -> None:
    """The holders of each id, the caller's own check refusing `acme-hr` and the audience
    not reading `acme-finance`, so both refusals run through the gate's own steps."""
    holders = {CUT_ID: ["acme-finance"], LACKED_ID: ["acme-hr"]}

    async def namespaces_of_id(org: str, memory_id: str, **_: Any) -> list[str]:
        return holders.get(memory_id, [])

    async def live(org: str, namespaces: Any) -> list[str]:
        return list(namespaces)

    async def own_check(
        auth: Any, role: Any, org: Any = None, namespace: Any = None, **_: Any
    ) -> None:
        if namespace == "acme-hr":
            raise PermissionError(f"cannot access {org}/{namespace}")

    async def audience_withholds(org: str, namespace: str) -> bool:
        return reach.narrowed() and namespace == "acme-finance"

    monkeypatch.setattr(memory_repo, "namespaces_of_id", namespaces_of_id)
    monkeypatch.setattr(id_namespace, "without_soft_deleted", live)
    monkeypatch.setattr(authz, "_check_caller", own_check)
    monkeypatch.setattr(authz, "audience_withholds", audience_withholds)


@pytest.mark.usefixtures("held_ids")
def test_a_row_out_of_reach_is_counted_nowhere() -> None:
    """Fails when `memory.get_by_id` tells an id held where the caller or the request's
    audience does not read from an id nothing holds: all three answer the block of a
    miss, with no mark of the namespace the audience cut while the id was looked up."""

    def get(memory_id: str) -> dict[str, Any]:
        ask = MemoryGetByIdInput(org="acme", memory_id=memory_id)
        return asyncio.run(handlers.handle_memory_get_by_id_op(ask)).model_dump()

    with _audience_bound():
        cut, lacked, missing = get(CUT_ID), get(LACKED_ID), get(NO_ID)
        # The audience did cut the holder, as a read over namespaces counts it.
        assert reach.withheld_namespaces() == {"acme-finance"}
    assert cut == lacked == missing
    assert missing["found"] is False
    assert missing["coverage"]["complete"] is True
    assert missing["coverage"]["withheld"] == {}
    assert [(leg["state"], leg["hits"]) for leg in missing["coverage"]["legs"]] == [("searched", 0)]


def _served(
    monkeypatch: pytest.MonkeyPatch, owner: Any, name: str, answer: Any
) -> Callable[..., Awaitable[Any]]:
    async def _answer(*_: Any, **__: Any) -> Any:
        return answer.model_copy(deep=True)

    monkeypatch.setattr(owner, name, _answer)
    return _answer


def _complete(out: Any, hits: int) -> None:
    assert out.coverage is not None
    assert out.coverage.model_dump() == present_read_coverage(hits).model_dump()


def test_memory_get_answers_the_block(monkeypatch: pytest.MonkeyPatch) -> None:
    ask = MemoryGetInput(org="acme", namespace="support", agent="bot", memory_key="refunds")
    _served(monkeypatch, handlers, "_memory_get_op", MemoryGetOutput(found=True))
    _complete(asyncio.run(handlers.handle_memory_get_op(ask)), 1)
    _served(monkeypatch, handlers, "_memory_get_op", MemoryGetOutput(found=False))
    out = asyncio.run(handlers.handle_memory_get_op(ask))
    assert out.coverage is not None and out.coverage.summary.endswith(ABSENCE)
    _served(monkeypatch, handlers, "_memory_get_op", MemoryGetOutput(found=True, coverage=PAST))
    assert asyncio.run(handlers.handle_memory_get_op(ask)).coverage == PAST


def test_memory_get_by_id_answers_the_block(monkeypatch: pytest.MonkeyPatch) -> None:
    ask = MemoryGetByIdInput(org="acme", memory_id=MID)
    _served(monkeypatch, handlers, "handle_memory_get_by_id", MemoryGetByIdOutput(found=True))
    _complete(asyncio.run(handlers.handle_memory_get_by_id_op(ask)), 1)
    # An audience cut noted during the read marks no read by id.
    with _audience_bound():
        reach.note_withheld("acme-finance", "labelled_namespace")
        out = asyncio.run(handlers.handle_memory_get_by_id_op(ask))
    _complete(out, 1)
    _served(monkeypatch, handlers, "handle_memory_get_by_id", MemoryGetByIdOutput(found=False))
    _complete(asyncio.run(handlers.handle_memory_get_by_id_op(ask)), 0)
    _served(
        monkeypatch,
        handlers,
        "handle_memory_get_by_id",
        MemoryGetByIdOutput(found=True, coverage=PAST),
    )
    assert asyncio.run(handlers.handle_memory_get_by_id_op(ask)).coverage == PAST


def test_memory_list_answers_the_block(monkeypatch: pytest.MonkeyPatch) -> None:
    ask = MemoryListInput(org="acme", namespace="support", agent="bot")
    _served(monkeypatch, query, "_list_op", MemoryListOutput(entries=[], total=0, truncated=False))
    out = asyncio.run(query.handle_memory_list_op(ask))
    assert out.coverage is not None and out.coverage.summary == f"Searched memory. {ABSENCE}"
    # A count with no entries on the page holds something.
    _served(monkeypatch, query, "_list_op", MemoryListOutput(entries=[], total=4, truncated=True))
    out = asyncio.run(query.handle_memory_list_op(ask))
    assert out.coverage is not None and ABSENCE not in out.coverage.summary
    _served(
        monkeypatch, query, "_list_op", MemoryListOutput(entries=[], truncated=False, coverage=PAST)
    )
    assert asyncio.run(query.handle_memory_list_op(ask)).coverage == PAST


def test_memory_history_answers_the_block(monkeypatch: pytest.MonkeyPatch) -> None:
    listed: list[HistoryVersion] = []

    async def _listed(*_: Any, **__: Any) -> list[HistoryVersion]:
        return listed

    async def _no(*_: Any, **__: Any) -> bool:
        return False

    async def _guard(*_: Any) -> HistoryGuard:
        return HistoryGuard("refunds", frozenset(), {}, frozenset())

    async def _no_audit(*_: Any) -> None:
        return None

    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr(pg_validation, "admit", _no)
    monkeypatch.setattr(memory_repo, "list_history", _listed)
    monkeypatch.setattr(curation, "history_guard", _guard)
    monkeypatch.setattr(curation, "_audit_high_history", _no_audit)
    ask = MemoryHistoryInput(org="acme", namespace="support", agent="bot", memory_key="refunds")
    out = asyncio.run(curation.handle_memory_history(ask))
    assert out.rows == []
    _complete(out, 0)
    listed.append(
        HistoryVersion.from_row(
            {
                "memory_id": MID,
                "version": 3,
                "value": "Refunds take five days.",
                "agent": "bot",
                "confidence": 1.0,
                "source_trace": "",
                "source_class": "",
                "created_at": datetime(2026, 1, 2, tzinfo=UTC),
            }
        )
    )
    out = asyncio.run(curation.handle_memory_history(ask))
    assert [r.version for r in out.rows] == [3]
    _complete(out, 1)


class _Rows:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = rows

    async def query_all(self, *_: Any, **__: Any) -> list[dict[str, Any]]:
        return self.rows


def test_record_reads_answer_the_block(monkeypatch: pytest.MonkeyPatch) -> None:
    served = [MemoryRecordRow(record_id=RID, memory_key="refunds")]

    async def _by_ids(*_: Any, **__: Any) -> list[MemoryRecordRow]:
        return served

    async def _versions(*_: Any, **__: Any) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        writer = {"identity_agent": "a", "user_id": "-", "session_id": "-"}
        rows = [{"rid": r.record_id, "memory_key": r.memory_key, **writer} for r in served]
        return [{**row, "status": "active"} for row in rows], {}

    async def _scope(*_: Any, **__: Any) -> LabelScope:
        return LabelScope(targets=("support",))

    async def _fence(*_: Any) -> past_time.Fence:
        return past_time.Fence()

    monkeypatch.setattr(records, "_records_by_ids", _by_ids)
    monkeypatch.setattr(records, "_record_rows", _versions)
    monkeypatch.setattr(past_time, "_fence", _fence)
    monkeypatch.setattr(label_scope, "scope", _scope)
    monkeypatch.setattr(records, "_build_record_query", lambda *_, **__: ("SELECT 1", {}))
    monkeypatch.setattr(
        records, "get_client", lambda: _Rows([{"record_id": RID, "memory_key": "refunds"}])
    )
    ask = MemoryRecordQueryInput(org="acme", namespace="support", schema_name="ticket")
    _complete(asyncio.run(records.handle_memory_record_query(ask)), 1)
    history = MemoryRecordHistoryInput(org="acme", namespace="support", record_id=RID)
    _complete(asyncio.run(records.handle_memory_record_history(history)), 1)
    served.clear()
    _complete(asyncio.run(records.handle_memory_record_query(ask)), 0)
    out = asyncio.run(records.handle_memory_record_history(history))
    assert out.coverage is not None and out.coverage.summary.endswith(ABSENCE)
    # A query at a time answers the block of the time it read.
    _served(monkeypatch, records, "query_at", MemoryRecordQueryOutput(rows=[], coverage=PAST))
    at = ask.model_copy(update={"known_as_of": datetime(2026, 1, 1, tzinfo=UTC)})
    assert asyncio.run(records.handle_memory_record_query(at)).coverage == PAST
