"""A merge made by an import reinforces its row once.

An OKF import sends a concept the target merged into another key again on every run. A
write whose `source_trace` is an import's (`okf:`) records the merge's `evidence` usage
event only while its agent has none on the row, stored or still buffered; in a batch,
every entry must be an import's. Any other write records as before and sends no read."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

import pytest

from server.memory.api.models_bulk import MemoryBulkSetInput
from server.memory.api.models_crud import MemorySetInput
from server.memory.app import bulk_set, conflicts
from server.memory.app.bulk_rows import _BulkWriteState
from server.memory.app.bulk_verdicts import BulkVerdictPlan
from server.memory.app.namespace_types import TypeConfig
from server.memory.domain.conflicts import WriteConfig
from server.memory.domain.delete_marks import move_trace, set_aside_trace
from server.memory.domain.provenance import OKF_TRACE_PREFIX, class_from_trace, is_okf_trace
from server.memory.store import usage
from server.settings import settings
from tests.unit.ch_fake import RecordingCH

ORG, NS = "acme", "team"
PEER = "6b47c9b7-0000-0000-0000-0000000000a1"
OTHER = "6b47c9b7-0000-0000-0000-0000000000a2"
IMPORT_AGENT = "okf-dev-b"
OKF = "okf:concepts/deploy-window.md"
EVENTS = "FROM loom.memory_usage_events"
# The type and the namespace both leave the policy at its default: no type read.
_CFG = WriteConfig(
    policy=conflicts.DEFAULT_CONFLICT_POLICY,
    type_config=TypeConfig(retention_days=0, dedup_threshold=None, hot_quota=0, conflict_policy=""),
    memory_type="semantic",
)


@pytest.fixture
def ledger(monkeypatch: pytest.MonkeyPatch) -> RecordingCH:
    """The usage ledger with no flusher: a recorded event stays in the buffer until the
    test flushes it, and the read is answered from the rows the flushes inserted, by the
    statement's own parameters and, when it states the usage window, inside it (an
    event's credit time is its `ts`)."""
    monkeypatch.setattr(usage, "_ensure_usage_flusher_started", lambda: None)
    ch = RecordingCH()

    def stored(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        start = params["usage_from"] if usage.USAGE_WINDOW in sql else datetime.min
        hit = {
            (e["namespace"], e["memory_id"])
            for e in ch.inserted("memory_usage_events")
            if (e["namespace"], e["memory_id"]) in params["pairs"]
            and (e["org"], e["agent"]) == (params["org"], params["agent"])
            and e["event_type"] == "evidence"
            and not e["actor"]
            and e["ts"] >= start
        }
        return [{"namespace": ns, "mid": mid} for ns, mid in sorted(hit)][: params["lim"]]

    return ch.on(EVENTS, stored).install(monkeypatch)


async def _flush(ch: RecordingCH) -> None:
    await usage._flush_once(ch, background=True)
    assert usage._USAGE_BUFFER == []


def _evidence(ch: RecordingCH) -> list[tuple[str, str]]:
    """(memory_id, agent) of every `evidence` event recorded, stored ones first."""
    events = [*ch.inserted("memory_usage_events"), *usage._USAGE_BUFFER]
    return [(e["memory_id"], e["agent"]) for e in events if e["event_type"] == "evidence"]


# ---- memory.set: the merge verdict ----


async def _merge(
    ch: RecordingCH, trace: str, *, agent: str = IMPORT_AGENT, peer: str = PEER
) -> None:
    write = MemorySetInput(
        org=ORG,
        namespace=NS,
        agent=agent,
        memory_key="deploy_window_copy",
        value="Deploys run on Tuesday and Thursday.",
        source_trace=trace,
    )
    await conflicts.auto_reinforce_peer(write, peer, ch=ch, cfg=_CFG)


async def test_the_first_merge_of_an_import_records_one_event(ledger: RecordingCH) -> None:
    await _merge(ledger, OKF)
    assert _evidence(ledger) == [(PEER, IMPORT_AGENT)]
    (read,) = ledger.statements()
    assert (read.params["pairs"], read.params["agent"]) == ([(NS, PEER)], IMPORT_AGENT)


async def test_a_repeat_records_none_while_the_first_is_buffered(ledger: RecordingCH) -> None:
    await _merge(ledger, OKF)
    await _merge(ledger, OKF)
    assert _evidence(ledger) == [(PEER, IMPORT_AGENT)]
    # The buffer answered the second write: only the first asked ClickHouse.
    assert len(ledger.statements()) == 1


async def test_a_repeat_records_none_once_the_first_is_stored(ledger: RecordingCH) -> None:
    """Eleven runs with nothing changed, the first one's event flushed between them."""
    await _merge(ledger, OKF)
    await _flush(ledger)
    for _ in range(10):
        await _merge(ledger, OKF)
    assert _evidence(ledger) == [(PEER, IMPORT_AGENT)]
    assert usage._USAGE_BUFFER == []


@pytest.mark.parametrize("trace", ["", "conversation:c1", "curated_doc://handbook#deploys"])
async def test_a_write_with_another_trace_records_every_time_and_reads_nothing(
    ledger: RecordingCH, trace: str
) -> None:
    for _ in range(3):
        await _merge(ledger, trace)
    await _flush(ledger)
    await _merge(ledger, trace)
    assert _evidence(ledger) == [(PEER, IMPORT_AGENT)] * 4
    assert ledger.statements() == []


async def test_another_agents_import_records_its_own_one(ledger: RecordingCH) -> None:
    await _merge(ledger, OKF)
    await _flush(ledger)
    for _ in range(2):
        await _merge(ledger, OKF, agent="okf-dev-c")
        await _merge(ledger, OKF)
    assert _evidence(ledger) == [(PEER, IMPORT_AGENT), (PEER, "okf-dev-c")]


async def test_each_row_an_import_merges_into_is_reinforced_once(ledger: RecordingCH) -> None:
    for _ in range(2):
        await _merge(ledger, OKF)
        await _merge(ledger, "okf:concepts/rollback.md", peer=OTHER)
    assert _evidence(ledger) == [(PEER, IMPORT_AGENT), (OTHER, IMPORT_AGENT)]


async def test_an_event_that_left_the_usage_window_does_not_hold_the_next_merge_back(
    ledger: RecordingCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With a retention on the events table, readers count its last N - 1 days: once is
    once per window."""
    monkeypatch.setattr(settings, "retention_memory_usage_events_days", 31)
    clock = [datetime(2026, 6, 1, 12, 0, 0)]
    monkeypatch.setattr(usage, "naive_utc_now", lambda: clock[0])
    await _merge(ledger, OKF)
    await _flush(ledger)
    clock[0] += timedelta(days=30)  # the first event's last instant inside the window
    await _merge(ledger, OKF)
    assert _evidence(ledger) == [(PEER, IMPORT_AGENT)]
    clock[0] += timedelta(seconds=1)
    await _merge(ledger, OKF)
    await _flush(ledger)
    await _merge(ledger, OKF)
    assert _evidence(ledger) == [(PEER, IMPORT_AGENT)] * 2
    assert [e["ts"] for e in ledger.inserted("memory_usage_events")] == [
        datetime(2026, 6, 1, 12, 0, 0),
        datetime(2026, 7, 1, 12, 0, 1),
    ]


async def test_a_failed_read_records_nothing_and_the_write_stands(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(usage, "_ensure_usage_flusher_started", lambda: None)

    def away(_sql: str, _params: dict[str, Any]) -> list[dict[str, Any]]:
        raise ConnectionError("clickhouse is away")

    ch = RecordingCH().on(EVENTS, away).install(monkeypatch)
    await _merge(ch, OKF)  # returns: the merge it follows has been answered
    assert _evidence(ch) == [] and len(ch.statements()) == 1
    # A write that is not an import's never depended on the read.
    await _merge(ch, "")
    assert _evidence(ch) == [(PEER, IMPORT_AGENT)] and len(ch.statements()) == 1


# ---- memory.bulk_set: merges, identity duplicates and restatements ----


def _batch(*traces: str, agent: str = IMPORT_AGENT) -> MemoryBulkSetInput:
    return MemoryBulkSetInput(
        org=ORG,
        namespace=NS,
        agent=agent,
        entries=[
            {"memory_key": f"k{i}", "value": f"fact {i}", "source_trace": trace}
            for i, trace in enumerate(traces)
        ],
    )


async def _settle(
    ch: RecordingCH,
    batch: MemoryBulkSetInput,
    *,
    merged: tuple[str, ...] = (),
    duplicated: tuple[str, ...] = (),
    restated: tuple[str, ...] = (),
) -> None:
    state, plan = _BulkWriteState(), BulkVerdictPlan()
    plan.reinforced = [(NS, mid) for mid in merged]
    state.identity_dup_ids = list(duplicated)
    state.restated = [(NS, mid) for mid in restated]
    await bulk_set._bulk_settle_verdicts(ch, batch, state, plan)


async def test_two_entries_of_an_imports_batch_that_merge_into_one_row_record_one(
    ledger: RecordingCH,
) -> None:
    await _settle(ledger, _batch(OKF, "okf:concepts/release-days.md"), merged=(PEER, PEER))
    assert _evidence(ledger) == [(PEER, IMPORT_AGENT)]


async def test_an_imports_batch_records_one_event_a_row_across_its_three_kinds(
    ledger: RecordingCH,
) -> None:
    """A row that is a merge's peer, an identity duplicate's keeper and a restated row in
    one batch takes one event, and the batch sent again takes none: buffered, then
    stored."""
    batch = _batch(OKF, "okf:concepts/rollback.md", "okf:concepts/oncall.md")
    for flushed in (False, True, True):
        await _settle(
            ledger, batch, merged=(PEER,), duplicated=(PEER, OTHER), restated=(OTHER, PEER)
        )
        if flushed:
            await _flush(ledger)
    assert _evidence(ledger) == [(PEER, IMPORT_AGENT), (OTHER, IMPORT_AGENT)]
    # One statement for a batch's rows; the buffer answered the second batch.
    both = sorted([(NS, PEER), (NS, OTHER)])
    assert [s.params["pairs"] for s in ledger.statements()] == [both, both]


@pytest.mark.parametrize("traces", [(OKF, ""), ("conversation:c1", OKF), ("", "")])
async def test_a_batch_that_is_not_all_an_imports_is_unchanged(
    ledger: RecordingCH, traces: tuple[str, str]
) -> None:
    """One event per merged entry and per listed row, repeats included, and no read."""
    for _ in range(2):
        await _settle(ledger, _batch(*traces), merged=(PEER, PEER), restated=(PEER, OTHER))
    one_batch = [(PEER, IMPORT_AGENT)] * 3 + [(OTHER, IMPORT_AGENT)]
    assert _evidence(ledger) == one_batch * 2
    assert ledger.statements() == []


async def test_a_batch_with_nothing_to_reinforce_sends_no_read(ledger: RecordingCH) -> None:
    await _settle(ledger, _batch(OKF))
    assert ledger.calls == [] and usage._USAGE_BUFFER == []


async def test_a_failed_read_records_nothing_for_an_imports_batch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(usage, "_ensure_usage_flusher_started", lambda: None)

    def away(_sql: str, _params: dict[str, Any]) -> list[dict[str, Any]]:
        raise ConnectionError("clickhouse is away")

    ch = RecordingCH().on(EVENTS, away).install(monkeypatch)
    await _settle(ch, _batch(OKF), merged=(PEER,), duplicated=(OTHER,), restated=(OTHER,))
    assert _evidence(ch) == [] and len(ch.statements()) == 1


# ---- the read ----


def _buffered(**fields: Any) -> dict[str, Any]:
    event = {
        "memory_id": PEER,
        "org": ORG,
        "namespace": NS,
        "event_type": "evidence",
        "event_count": 1,
        "agent": IMPORT_AGENT,
        "consumer": "",
        "run_id": "",
        "actor": "",
    }
    return {**event, **fields}


async def test_the_read_is_a_key_range_of_its_pairs_filtered_to_the_agent_and_the_window() -> None:
    ch = RecordingCH().on(EVENTS, [{"namespace": NS, "mid": OTHER}])
    rows = [(NS, PEER), (NS, OTHER), (NS, PEER), (NS, "")]
    found = await usage.evidence_recorded_by(ORG, rows, IMPORT_AGENT, ch=ch)
    assert found == {(NS, OTHER)}
    (read,) = ch.statements()
    sql = " ".join(read.sql.split())
    # The table's sort key is (org, namespace, memory_id, ts). Each (name, id) is bound as
    # one pair, so the read names no other pairing and its LIMIT, one row a pair, cuts no
    # answer.
    assert (
        "WHERE org = {org:String}"
        " AND (namespace, memory_id) IN {pairs:Array(Tuple(String, UUID))}" in sql
    )
    assert "event_type = 'evidence' AND agent = {agent:String} AND actor = ''" in sql
    assert usage.USAGE_WINDOW in sql and sql.endswith("LIMIT {lim:UInt32}")
    assert read.params == {
        "org": ORG,
        "pairs": sorted([(NS, PEER), (NS, OTHER)]),
        "agent": IMPORT_AGENT,
        "lim": 2,
        "usage_from": read.params["usage_from"],
    }
    assert read.params["usage_from"] is not None


async def test_no_id_sends_no_statement() -> None:
    ch = RecordingCH()
    assert await usage.evidence_recorded_by(ORG, [], IMPORT_AGENT, ch=ch) == set()
    assert ch.calls == []


async def test_an_id_the_buffer_answers_is_not_asked_for(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(usage, "_USAGE_BUFFER", [_buffered()])
    ch = RecordingCH().on(EVENTS, [])
    rows = [(NS, PEER), (NS, OTHER)]
    assert await usage.evidence_recorded_by(ORG, rows, IMPORT_AGENT, ch=ch) == {(NS, PEER)}
    (read,) = ch.statements()
    assert (read.params["pairs"], read.params["lim"]) == ([(NS, OTHER)], 1)
    # The buffer alone answers: no statement.
    assert await usage.evidence_recorded_by(ORG, [(NS, PEER)], IMPORT_AGENT, ch=ch) == {(NS, PEER)}
    assert len(ch.statements()) == 1


@pytest.mark.parametrize(
    "other",
    [
        {"org": "globex"},
        {"namespace": "ops"},
        {"agent": "okf-dev-c"},
        {"event_type": "recall"},
        {"memory_id": OTHER},
        # An agent's label of a positive outcome, not a restatement the server recorded.
        {"actor": "human:ana", "run_id": "r1"},
    ],
)
async def test_a_buffered_event_of_another_kind_or_scope_answers_nothing(
    monkeypatch: pytest.MonkeyPatch, other: dict[str, Any]
) -> None:
    monkeypatch.setattr(usage, "_USAGE_BUFFER", [_buffered(**other)])
    ch = RecordingCH().on(EVENTS, [])
    assert await usage.evidence_recorded_by(ORG, [(NS, PEER)], IMPORT_AGENT, ch=ch) == set()
    assert [s.params["pairs"] for s in ch.statements()] == [[(NS, PEER)]]


# ---- what an import's trace is ----


@pytest.mark.parametrize(
    ("trace", "imports"),
    [
        (OKF, True),
        (OKF_TRACE_PREFIX, True),
        # A set-aside copy and a moved copy stay copies.
        (set_aside_trace(OKF), True),
        (move_trace(OKF, "m", "k"), True),
        ("", False),
        (None, False),
        ("conversation:okf:c1", False),
        ("curated_doc://handbook", False),
        ("OKF:concepts/a.md", False),
        (" " + OKF, False),
    ],
)
def test_an_imports_trace_starts_with_the_okf_prefix(trace: str | None, imports: bool) -> None:
    assert is_okf_trace(trace) is imports


def test_the_source_class_reads_the_prefix_the_import_writes() -> None:
    assert class_from_trace(OKF) == "imported"
