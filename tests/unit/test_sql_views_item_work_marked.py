"""The rows a per-item source's item work books as marked reach the SQL surface's ledger
views as marked rows: a re-derivation's call (`cost_event.write_marked_cost_event_for`),
and a source worker's call of the source's turn, first or replayed from its stored answer
(`gates._replay_marked`), which the ledger files as a marked request. Each is written by its
real writer into clickhouse-local, then read through `sql_v1_agent_events`, which shows who
called, which operation and when with every measure zero, and `sql_v1_usage_daily`, which
names none of their operations or agents and sums them under `-`."""

from __future__ import annotations

import asyncio
import time
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

import pytest

from server.core import request_tail, request_work
from server.knowledge.domain import mining
from server.memory.domain.decision_rederive import OPERATION as REDERIVE
from server.observability import cost_accumulator, events, ledger
from server.transport import gates
from server.workers import cost_event
from tests.fixtures.ledger_rows import insert_sql
from tests.unit import clickhouse_local
from tests.unit.clickhouse_local import (
    CLICKHOUSE,
    SURFACE_SOURCES,
    VIEWER,
    ddl,
    migration,
    schema_view,
)

ORG, NS = "acme", "team"
WORKER_CALLS = tuple(op for op in mining.ITEM_WORK_OPERATIONS if op.startswith("knowledge."))
# One call's spend: a model call of 1,000 input and 100 output tokens.
MODEL, INPUT, OUTPUT = "gpt-4.1-mini", 1000, 100

if TYPE_CHECKING:
    from server.core.idempotency import CacheHit

needs_clickhouse = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")


def _views() -> list[str]:
    """Both ledger views as the latest migration defines them."""
    return [
        s
        for s in migration("564_ledger_row_labels.sql")
        if any(f"VIEW loom.{name}\n" in s for name in ("sql_v1_agent_events", "sql_v1_usage_daily"))
    ]


def _spend() -> None:
    """One model call on a fresh accumulator, as the call's work reports it."""
    cost_accumulator.begin_op()
    cost_accumulator.report_llm(MODEL, INPUT, OUTPUT)


async def _request(operation: str, request_id: str, *, replay: bool, marked: bool = True) -> None:
    """A request's ledger row through `ledger.emit_agent_event` and the required tail that
    commits a marked one: marked by its handler (`request_work.mark_mirrored`), or as the
    replay of a stored answer that carries `mirrored`."""
    request_work.begin()
    if replay:
        hit = SimpleNamespace(body={"status": "committed", "mirrored": True})
        gates._replay_marked(cast("CacheHit", hit))
    elif marked:
        assert request_work.mark_mirrored()
    _spend()
    tail = request_tail._Tail(ends_response=True)
    token = request_tail._tail.set(tail)
    try:
        ledger.emit_agent_event(
            op_name=operation,
            identity={
                "org": ORG,
                "namespace": NS,
                "agent": "source-worker",
                "user_id": "-",
                "session_id": "-",
            },
            request_id=request_id,
            latency_ms=41,
            success=True,
            error_code="",
            transport="http",
        )
        await request_tail.settle(tail)
    finally:
        request_tail._tail.reset(token)


async def _rederived() -> None:
    """A re-derivation's call booked to a per-item source: its marked worker row."""
    _spend()
    await cost_event.write_marked_cost_event_for(
        org=ORG, namespace=NS, operation=REDERIVE, started=time.monotonic()
    )


class _Ledger:
    """The ledger's client over a clickhouse-local database kept under `path`: each insert
    stores its rows with their columns' declared types."""

    def __init__(self, path: Path, *setup: str) -> None:
        self.path = path
        clickhouse_local.run(list(setup), "SELECT 1", path=path)

    async def insert(self, table: str, rows: list[dict[str, Any]], *_: Any, **__: Any) -> None:
        clickhouse_local.run([insert_sql(table, rows)], "SELECT 1", path=self.path)


@needs_clickhouse
def test_the_marked_rows_of_item_work_read_as_marked_in_both_ledger_views(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a re-derivation's marked call, a source worker's marked call of a turn
    or the replay of one reaches `sql_v1_agent_events` with its tokens, cost, latency,
    bytes, model or outcome, or `sql_v1_usage_daily` under its own operation or agent: a
    user granted the namespace would read what work on a source's items spent, and how it
    went, though each item is read only by the people its list admits. An ordinary call
    beside them shows whole."""
    kept = _Ledger(
        tmp_path,
        ddl("agent_events"),
        ddl("agent_events_private"),
        *(ddl(t) for t in ("sql_access", "namespaces", "code_repos")),
        *(schema_view(v) for v in SURFACE_SOURCES),
        VIEWER,
        *_views(),
        "INSERT INTO loom.sql_access (user_name, org, namespace, granted) "
        f"SELECT user_name, '{ORG}', '{NS}', true FROM loom.viewer",
    )
    monkeypatch.setattr(events, "get_client", lambda: kept)
    queued: list[events.AgentEvent] = []
    monkeypatch.setattr(ledger, "get_emitter", lambda: SimpleNamespace(emit=queued.append))

    async def run() -> None:
        await asyncio.create_task(_rederived())
        for i, operation in enumerate(WORKER_CALLS):
            await asyncio.create_task(_request(operation, f"call-{i}", replay=False))
        await asyncio.create_task(_request(WORKER_CALLS[1], "replay", replay=True))
        await asyncio.create_task(_request("memory.search", "plain", replay=False, marked=False))

    asyncio.run(run())
    # The ordinary call goes through the queue, which this test writes by hand.
    (plain,) = queued
    assert plain.mirror_marked is False
    asyncio.run(kept.insert("loom.agent_events", [plain.to_row()]))
    marked_ops = [REDERIVE, *WORKER_CALLS, WORKER_CALLS[1]]

    shown = clickhouse_local.run(
        [],
        "SELECT operation, agent, input_tokens, output_tokens, embedding_tokens, llm_calls, "
        "toFloat64(upstream_cost_usd) AS cost, latency_ms, bytes_written, success, model, "
        "error_code, status_class FROM loom.sql_v1_agent_events ORDER BY operation, request_id",
        path=tmp_path,
    )
    masked = [r for r in shown if r["operation"] != "memory.search"]
    assert sorted(r["operation"] for r in masked) == sorted(marked_ops)
    measures = "input_tokens output_tokens embedding_tokens llm_calls cost latency_ms bytes_written"
    for r in masked:
        assert [int(r[m]) for m in measures.split()] == [0] * 7, r
        outcome = (r["success"] in (False, 0), r["model"], r["error_code"], r["status_class"])
        assert outcome == (True, "", "", ""), r
    (whole,) = [r for r in shown if r["operation"] == "memory.search"]
    assert (int(whole["input_tokens"]), int(whole["output_tokens"])) == (INPUT, OUTPUT)
    assert whole["cost"] > 0 and whole["model"] == MODEL

    daily = clickhouse_local.run(
        [],
        "SELECT agent, operation, kind, ops, errors, input_tokens, output_tokens, llm_calls, "
        "toFloat64(upstream_cost_usd) AS cost, bytes_written, latency_sum_ms "
        "FROM loom.sql_v1_usage_daily ORDER BY operation",
        path=tmp_path,
    )
    assert not {r["operation"] for r in daily} & set(marked_ops)
    (folded,) = [r for r in daily if r["operation"] == "-"]
    assert (folded["agent"], folded["kind"], int(folded["ops"])) == ("-", "-", len(marked_ops))
    # Their spend counts in the namespace's day, as marked spend does, and nothing else.
    assert int(folded["input_tokens"]) == INPUT * len(marked_ops)
    assert folded["cost"] == pytest.approx(whole["cost"] * len(marked_ops))
    other = (folded["errors"], folded["llm_calls"], folded["bytes_written"])
    assert [int(m) for m in (*other, folded["latency_sum_ms"])] == [0, 0, 0, 0]
