"""Usage fold-back worker — runs against a stub CH client.

The stub answers queries in order, per batch: totals (query_all), then one
identity read (query_all) per size chunk of its keys. A batch below the cap
ends the pass; a full batch is followed by another batch.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from clickhouse_connect.driver.binding import format_bind_value

from server.core import ch_params
from server.core.datetimes import UNIX_EPOCH
from server.memory.workers import usage_fold
from server.memory.workers.usage_fold import UsageFoldConfig, run_pass
from server.workers import pass_context
from server.workers.status import get_registry


class StubCH:
    def __init__(self) -> None:
        self.query_one_calls: list[tuple[str, dict[str, Any]]] = []
        self.query_one_returns: list[dict[str, Any] | None] = []
        self.query_all_calls: list[tuple[str, dict[str, Any]]] = []
        self.query_all_returns: list[list[dict[str, Any]]] = []
        self.execute_calls: list[tuple[str, dict[str, Any]]] = []
        self.insert_calls: list[tuple[str, list[dict[str, Any]], dict[str, Any]]] = []
        self.fail_inserts = False

    async def query_one(self, sql, params=None):
        self.query_one_calls.append((sql, params or {}))
        return self.query_one_returns.pop(0) if self.query_one_returns else None

    async def query_all(self, sql, params=None):
        self.query_all_calls.append((sql, params or {}))
        return self.query_all_returns.pop(0) if self.query_all_returns else []

    async def insert(self, table, rows, settings=None):
        if self.fail_inserts:
            raise RuntimeError("Code: 242. DB::Exception: Table is in readonly mode")
        self.insert_calls.append((table, list(rows), settings or {}))

    async def execute(self, sql, params=None):
        self.execute_calls.append((sql, params or {}))


@pytest.fixture
def pg_folds(monkeypatch) -> list[list[Any]]:
    """Postgres on, with each pg_memory.fold_usage call's rows recorded."""
    from server.core import pg
    from server.memory.store import pg_memory

    calls: list[list[Any]] = []

    async def _fold(rows: Any) -> None:
        calls.append(list(rows))

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_memory, "fold_usage", _fold)
    return calls


@pytest.fixture(autouse=True)
def _fresh_worker_state(monkeypatch):
    # The `acted` derivation reads its own two statements
    # ahead of the fold's batches; the fold tests script the fold's answers
    # only, so it is stubbed here and exercised in test_usage_fold_acted.py.
    async def _no_acted(ch, result):
        return None

    monkeypatch.setattr(usage_fold, "acted_pass", _no_acted)
    usage_fold.reset_watermark()
    get_registry().reset()
    yield
    usage_fold.reset_watermark()
    get_registry().reset()


T0 = datetime(2026, 6, 11, 12, 0, 0)  # naive, as the driver returns
MID = "6b47c9b7-0000-0000-0000-000000000001"
MID2 = "6b47c9b7-0000-0000-0000-000000000002"


def _totals_row(
    *,
    recall: int = 3,
    evidence: int = 0,
    used: int = 0,
    harm: int = 0,
    last_recalled: datetime | None = T0,
    bumped: datetime = T0,
    memory_id: str = MID,
    namespace: str = "ns",
) -> dict[str, Any]:
    return {
        "org": "clickhouse",
        "namespace": namespace,
        "memory_id": memory_id,
        "recall_total": recall,
        "evidence_total": evidence,
        "used_total": used,
        "harm_total": harm,
        "last_recalled": last_recalled,
        "bumped": bumped,
    }


def _ident_row(
    *,
    reinforcement_count: int = 1,
    memory_id: str = MID,
    memory_key: str = "k",
    namespace: str = "ns",
) -> dict[str, Any]:
    # The worker selects `toString(memory_id) AS mid` — the renamed alias.
    return {
        "mid": memory_id,
        "org": "clickhouse",
        "namespace": namespace,
        "agent": "bot",
        "user_id": "-",
        "memory_key": memory_key,
        "reinforcement_count": reinforcement_count,
    }


def _seed_active_pass(
    ch: StubCH, *, totals: list[dict[str, Any]], idents: list[dict[str, Any]]
) -> None:
    ch.query_all_returns.append(totals)
    ch.query_all_returns.append(idents)


REINF = "loom.memory_reinforcement"


def _reinf_batches(ch: StubCH) -> list[list[dict[str, Any]]]:
    """The fold's INSERT statements into loom.memory_reinforcement."""
    return [rows for t, rows, _ in ch.insert_calls if t == REINF]


def _reinf_rows(ch: StubCH) -> list[dict[str, Any]]:
    return [r for rows in _reinf_batches(ch) for r in rows]


def _rc(ch: StubCH, key: str = "k", agent: str = "bot") -> int:
    """The folded reinforcement_count inserted for one fold identity."""
    rows = [r for r in _reinf_rows(ch) if r["memory_key"] == key and r["agent"] == agent]
    assert len(rows) == 1, rows
    return int(rows[0]["reinforcement_count"])


def _key(memory_id: str, namespace: str = "ns") -> tuple[str, str, str]:
    """A memory's fold key: its org, namespace and id."""
    return ("clickhouse", namespace, memory_id)


async def test_noop_when_no_usage_at_all() -> None:
    """Empty totals → one totals read, nothing written."""
    ch = StubCH()
    result = await run_pass(ch=ch)
    assert result.candidates == 0
    assert result.folded == 0
    assert ch.query_one_calls == []
    assert len(ch.query_all_calls) == 1
    assert ch.execute_calls == [] and ch.insert_calls == []


async def test_identity_lookup_does_not_shadow_memory_id() -> None:
    """`AS memory_id` would make ClickHouse compare the String alias to the
    UUID array and fold nothing."""
    ch = StubCH()
    _seed_active_pass(ch, totals=[_totals_row()], idents=[_ident_row()])
    await run_pass(ch=ch)
    ident_sql = ch.query_all_calls[1][0]
    assert "toString(m.memory_id) AS mid" in ident_sql
    assert "AS memory_id" not in ident_sql
    assert "memory_id IN {ids:Array(UUID)}" in ident_sql


async def test_fold_writes_absolute_reinforcement_base_plus_live() -> None:
    """reinforcement_count := write-time base + recall + evidence, one row per key."""
    ch = StubCH()
    _seed_active_pass(
        ch,
        totals=[_totals_row(recall=3, evidence=2)],
        idents=[_ident_row(reinforcement_count=1)],
    )
    result = await run_pass(ch=ch)
    assert result.candidates == 1
    assert result.folded == 1
    assert result.statements == 1
    # loom.memory's counters are its readers' to raise to the totals: no statement here.
    assert ch.execute_calls == []

    # The reinforcement fold is an INSERT into the side table,
    # one complete row per fold identity (org, namespace, agent, user_id,
    # memory_key) — never a lightweight UPDATE on loom.memory_embeddings.
    batches = _reinf_batches(ch)
    assert len(batches) == 1 and len(batches[0]) == 1
    (row,) = batches[0]
    from server.memory.app.reinforcement import REINFORCEMENT_PERSISTED_COLS

    assert set(row) == set(REINFORCEMENT_PERSISTED_COLS)  # every column, the RMT rule
    assert (row["org"], row["namespace"], row["agent"], row["user_id"], row["memory_key"]) == (
        "clickhouse",
        "ns",
        "bot",
        "-",
        "k",
    )
    assert row["reinforcement_count"] == 1 + 3 + 2  # base + recall + evidence
    assert row["last_reinforced_at"] == T0  # naive, as ClickHouse stores it
    # The totals as folded, for the memory they are of (`usage_counters.folded_join`).
    assert (
        row["memory_id"],
        row["evidence_total"],
        row["recall_total"],
        row["last_recalled_at"],
    ) == (MID, 2, 3, T0)
    assert row["version"] > 0
    settings_used = [st for t, _, st in ch.insert_calls if t == REINF][0]
    assert settings_used == {"async_insert": 0, "wait_for_async_insert": 1}
    assert [t for t, _, _ in ch.insert_calls] == [REINF]


async def test_refold_converges_to_same_absolute_targets() -> None:
    """Re-folding the same totals produces identical targets — no double-counting."""
    first = StubCH()
    _seed_active_pass(
        first,
        totals=[_totals_row(recall=5, evidence=4)],
        idents=[_ident_row(reinforcement_count=7)],
    )
    await run_pass(ch=first)

    usage_fold.reset_watermark()  # simulate restart
    second = StubCH()
    _seed_active_pass(
        second,
        totals=[_totals_row(recall=5, evidence=4)],
        idents=[_ident_row(reinforcement_count=7)],
    )
    await run_pass(ch=second)

    assert _rc(second) == 7 + 5 + 4  # base + recall + evidence
    # the same absolute value twice: the RMT(version) side table collapses to it
    assert _rc(first) == _rc(second)


async def test_import_seeded_base_preserved_above_live_total() -> None:
    """Seeded base survives: the reinforcement adds live recalls on top."""
    ch = StubCH()
    _seed_active_pass(
        ch,
        totals=[_totals_row(recall=3, evidence=0)],
        idents=[_ident_row(reinforcement_count=500)],
    )
    await run_pass(ch=ch)

    assert _rc(ch) == 500 + 3


async def test_evidence_only_activity_feeds_embeddings_reinforcement() -> None:
    """Positive-outcome (evidence) events fold onto the search-side
    reinforcement signal too — so memory.outcome drives ranking, not just the
    promote gate. last_reinforced_at advances off the newest credit (the decay
    clock), not the totals' bumped_at, the time the events arrived."""
    ch = StubCH()
    _seed_active_pass(
        ch,
        totals=[
            _totals_row(recall=0, evidence=2, last_recalled=None, bumped=T0 + timedelta(hours=1))
        ],
        idents=[{**_ident_row(), "last_credited": T0}],
    )
    result = await run_pass(ch=ch)
    assert result.folded == 1
    rows = _reinf_rows(ch)
    assert len(rows) == 1
    assert rows[0]["reinforcement_count"] == 1 + 0 + 2  # base + recall + evidence
    assert rows[0]["last_reinforced_at"] == T0  # the credit's time


async def test_used_events_reinforce_by_weight_not_by_exposure(monkeypatch) -> None:
    """`used` (the agent relied on the row) folds onto the search-side
    reinforcement at LOOM_MEMORY_USED_REINFORCEMENT_WEIGHT recall-equivalents."""
    from server.settings import settings

    monkeypatch.setattr(settings, "memory_used_reinforcement_weight", 3)
    ch = StubCH()
    _seed_active_pass(
        ch,
        totals=[_totals_row(recall=1, evidence=0, used=2)],
        idents=[_ident_row(reinforcement_count=1)],
    )
    result = await run_pass(ch=ch)
    assert result.folded == 1
    assert _rc(ch) == 1 + 1 + 0 + 3 * 2  # base + recall + evidence + w*used


async def test_used_only_activity_still_folds() -> None:
    ch = StubCH()
    _seed_active_pass(
        ch,
        totals=[_totals_row(recall=0, evidence=0, used=1, last_recalled=None)],
        idents=[_ident_row()],
    )
    result = await run_pass(ch=ch)
    assert result.folded == 1
    assert len(_reinf_rows(ch)) == 1
    # the totals query sums the new column
    totals_sql = ch.query_all_calls[0][0]
    assert "sum(used_count)" in totals_sql and "AS used_total" in totals_sql


async def test_harm_subtracts_by_weight_and_floors_at_the_write_time_base(monkeypatch) -> None:
    """`harm` (relied on, run ended badly) takes back earned reinforcement at
    LOOM_MEMORY_HARM_REINFORCEMENT_WEIGHT recall-equivalents; the floor is the
    write-time base, so a much-harmed row lands on its cosine rank, never
    below it."""
    from server.settings import settings

    monkeypatch.setattr(settings, "memory_used_reinforcement_weight", 2)
    monkeypatch.setattr(settings, "memory_harm_reinforcement_weight", 2)
    ch = StubCH()
    _seed_active_pass(
        ch,
        totals=[_totals_row(recall=4, evidence=1, used=2, harm=1)],
        idents=[_ident_row(reinforcement_count=3)],
    )
    await run_pass(ch=ch)
    assert _rc(ch) == 3 + 4 + 1 + 2 * 2 - 2 * 1  # base + recall + evidence + w·used − w·harm

    # Floor: harm beyond the earned reinforcement stops at the base.
    usage_fold.reset_watermark()
    ch = StubCH()
    _seed_active_pass(
        ch,
        totals=[_totals_row(recall=1, evidence=0, used=0, harm=10)],
        idents=[_ident_row(reinforcement_count=3)],
    )
    await run_pass(ch=ch)
    assert _rc(ch) == 3


async def test_harm_is_charged_at_the_used_weight_by_default(monkeypatch) -> None:
    """Default weight None = the `used` weight: the totals
    query sums harm_count and the fold subtracts it, floored at the base."""
    from server.settings import settings

    monkeypatch.setattr(settings, "memory_harm_reinforcement_weight", None)
    monkeypatch.setattr(settings, "memory_used_reinforcement_weight", 2)
    ch = StubCH()
    _seed_active_pass(
        ch,
        totals=[_totals_row(recall=2, harm=5)],
        idents=[_ident_row(reinforcement_count=1)],
    )
    await run_pass(ch=ch)
    totals_sql = ch.query_all_calls[0][0]
    assert "sum(harm_count)" in totals_sql and "AS harm_total" in totals_sql
    assert _rc(ch) == 1  # 1 + 2 - 2*5 floors at the base


async def test_harm_weight_zero_counts_without_charging(monkeypatch) -> None:
    from server.settings import settings

    monkeypatch.setattr(settings, "memory_harm_reinforcement_weight", 0)
    ch = StubCH()
    _seed_active_pass(
        ch,
        totals=[_totals_row(recall=2, harm=5)],
        idents=[_ident_row(reinforcement_count=1)],
    )
    await run_pass(ch=ch)
    assert _rc(ch) == 1 + 2


async def test_harm_only_activity_still_folds() -> None:
    """A row that was only ever harmed still gets its embeddings row folded,
    so the floor is applied rather than skipped as 'no activity'."""
    ch = StubCH()
    _seed_active_pass(
        ch,
        totals=[_totals_row(recall=0, evidence=0, used=0, harm=1, last_recalled=None)],
        idents=[_ident_row(reinforcement_count=2)],
    )
    result = await run_pass(ch=ch)
    assert result.folded == 1
    assert len(_reinf_rows(ch)) == 1


async def test_no_activity_at_all_skips_the_reinforcement_insert() -> None:
    ch = StubCH()
    _seed_active_pass(
        ch,
        totals=[_totals_row(recall=0, evidence=0, used=0, last_recalled=None)],
        idents=[_ident_row()],
    )
    result = await run_pass(ch=ch)
    assert result.folded == 1
    assert ch.execute_calls == [] and _reinf_batches(ch) == []


async def test_batch_is_one_statement_per_table_not_per_identity_group() -> None:
    """Three memories, two fold identity prefixes, one (org, ns): one
    loom.memory_reinforcement INSERT — not 3 (one per identity group)."""
    mid3 = "6b47c9b7-0000-0000-0000-000000000003"
    ch = StubCH()
    idents = [
        _ident_row(memory_id=MID, memory_key="a"),
        _ident_row(memory_id=MID2, memory_key="b"),
        {**_ident_row(memory_id=mid3, memory_key="c"), "agent": "other-bot"},
    ]
    _seed_active_pass(
        ch,
        totals=[
            _totals_row(memory_id=MID, recall=1),
            _totals_row(memory_id=MID2, recall=2),
            _totals_row(memory_id=mid3, recall=3),
        ],
        idents=idents,
    )
    result = await run_pass(ch=ch)
    assert result.folded == 3
    batches = _reinf_batches(ch)
    assert len(batches) == 1
    assert [(r["agent"], r["memory_key"], r["reinforcement_count"]) for r in batches[0]] == [
        ("bot", "a", 1 + 1),
        ("bot", "b", 1 + 2),
        ("other-bot", "c", 1 + 3),
    ]
    assert result.statements == 1


async def test_write_chunk_bounds_each_reinforcement_insert() -> None:
    ch = StubCH()
    _seed_active_pass(
        ch,
        totals=[_totals_row(memory_id=MID), _totals_row(memory_id=MID2)],
        idents=[
            _ident_row(memory_id=MID, memory_key="a"),
            _ident_row(memory_id=MID2, memory_key="b"),
        ],
    )
    await run_pass(cfg=UsageFoldConfig(write_chunk_rows=1), ch=ch)
    assert len(_reinf_batches(ch)) == 2


async def test_totals_for_erased_memory_are_skipped() -> None:
    """Orphaned usage rows: nothing written, but the watermark still advances."""
    ch = StubCH()
    _seed_active_pass(ch, totals=[_totals_row()], idents=[])
    result = await run_pass(ch=ch)
    assert result.folded == 0
    assert result.skipped_no_memory == 1
    assert ch.execute_calls == [] and ch.insert_calls == []
    assert usage_fold.current_watermark() == (T0 - timedelta(seconds=1)).replace(tzinfo=UTC)


async def test_watermark_advances_to_max_bumped_of_batch() -> None:
    later = T0 + timedelta(minutes=2)
    ch = StubCH()
    _seed_active_pass(
        ch,
        totals=[
            _totals_row(bumped=T0),
            _totals_row(memory_id=MID2, bumped=later),
        ],
        idents=[_ident_row(), _ident_row(memory_id=MID2, memory_key="k2")],
    )
    result = await run_pass(ch=ch)
    assert result.folded == 2
    assert usage_fold.current_watermark() == (later - timedelta(seconds=1)).replace(tzinfo=UTC)
    # Filter AFTER aggregation: a row-level predicate undercounts unmerged parts.
    totals_sql = ch.query_all_calls[0][0]
    assert "HAVING bumped > {wm:DateTime}" in totals_sql
    assert "GROUP BY org, namespace, memory_id" in totals_sql


async def test_full_batch_keeps_the_boundary_and_pages_after_its_last_identity() -> None:
    """A full batch resumes past its last identity while retaining the boundary."""
    later = T0 + timedelta(minutes=5)
    ch = StubCH()
    _seed_active_pass(
        ch,
        totals=[
            _totals_row(bumped=T0),
            _totals_row(memory_id=MID2, bumped=later),
        ],
        idents=[_ident_row(), _ident_row(memory_id=MID2, memory_key="k2")],
    )
    # The next batch has no rows past the cursor.
    ch.query_all_returns.append([])
    result = await run_pass(cfg=UsageFoldConfig(max_memories_per_pass=2), ch=ch)
    assert result.batches == 1
    assert result.candidates == 2
    assert len(ch.query_all_calls) == 3
    assert ch.query_all_calls[2][1]["after"] == (
        later.replace(tzinfo=UTC),
        *usage_fold._cursor_identity(*_key(MID2)),
    )
    assert ch.query_all_calls[2][1]["wm"] == (later - timedelta(seconds=1)).replace(tzinfo=UTC)
    assert usage_fold.current_watermark() == (later - timedelta(seconds=1)).replace(tzinfo=UTC)


async def test_time_budget_ends_a_pass_between_batches() -> None:
    later = T0 + timedelta(minutes=5)
    ch = StubCH()
    _seed_active_pass(
        ch,
        totals=[_totals_row(bumped=T0), _totals_row(memory_id=MID2, bumped=later)],
        idents=[_ident_row(), _ident_row(memory_id=MID2, memory_key="k2")],
    )
    result = await run_pass(
        cfg=UsageFoldConfig(max_memories_per_pass=2, pass_time_budget_seconds=0.0), ch=ch
    )
    assert result.batches == 1  # full batch, but the budget was already spent
    assert len(ch.query_all_calls) == 2


async def test_failed_fold_leaves_watermark_for_idempotent_retry() -> None:
    """A mid-batch failure raises without advancing the watermark."""
    ch = StubCH()
    ch.fail_inserts = True
    _seed_active_pass(ch, totals=[_totals_row()], idents=[_ident_row()])
    with pytest.raises(RuntimeError):
        await run_pass(ch=ch)
    assert usage_fold.current_watermark() == UNIX_EPOCH
    status = get_registry().snapshot()["usage_fold"]
    assert status["consecutive_failures"] == 1


# ---- one write statement per chunk ---------------------------


@pytest.mark.asyncio
async def test_one_statement_per_table_across_many_namespaces() -> None:
    """60 memories in 60 namespaces are one reinforcement insert (chunk 500), not 60."""
    ch = StubCH()
    mids = [f"6b47c9b7-0000-0000-0000-0000000000{i:02d}" for i in range(10, 70)]
    _seed_active_pass(
        ch,
        totals=[
            _totals_row(memory_id=m, namespace=f"ns-{i}", recall=1) for i, m in enumerate(mids)
        ],
        idents=[
            _ident_row(memory_id=m, namespace=f"ns-{i}", memory_key=f"k{i}")
            for i, m in enumerate(mids)
        ],
    )
    result = await run_pass(ch=ch)
    assert result.folded == 60 and result.statements == 1
    batches = _reinf_batches(ch)
    assert len(batches) == 1 and len({r["namespace"] for r in batches[0]}) == 60


async def test_one_memory_id_in_two_namespaces_folds_into_each() -> None:
    """A namespace restored from another's snapshot holds the same memory id: each
    namespace's usage lands on its own row, not on whichever identity was read last."""
    ch = StubCH()
    _seed_active_pass(
        ch,
        totals=[
            _totals_row(namespace="a", recall=2),
            _totals_row(namespace="b", recall=7),
        ],
        idents=[
            _ident_row(namespace="a", memory_key="ka"),
            _ident_row(namespace="b", memory_key="kb"),
        ],
    )
    result = await run_pass(ch=ch)
    assert result.folded == 2
    by_ns = {r["namespace"]: r for r in _reinf_rows(ch)}
    assert by_ns["a"]["memory_key"] == "ka" and by_ns["b"]["memory_key"] == "kb"
    assert _rc(ch, "ka") == 1 + 2 and _rc(ch, "kb") == 1 + 7


async def test_a_total_whose_namespace_holds_no_live_row_is_skipped() -> None:
    """Usage for a namespace whose copy is gone folds onto nothing, not onto another
    namespace's row of the same id."""
    ch = StubCH()
    _seed_active_pass(
        ch,
        totals=[_totals_row(namespace="b", recall=4)],
        idents=[_ident_row(namespace="a")],
    )
    result = await run_pass(ch=ch)
    assert (result.folded, result.skipped_no_memory) == (0, 1)
    assert _reinf_rows(ch) == []


async def test_two_keys_holding_one_id_in_a_namespace_are_both_folded(pg_folds) -> None:
    """A namespace restored into itself under another agent holds the id under two
    keys; the totals cannot tell them apart, so both keys take them."""
    ch = StubCH()
    _seed_active_pass(
        ch,
        totals=[_totals_row(recall=3)],
        idents=[_ident_row(memory_key="k1"), _ident_row(memory_key="k2")],
    )
    result = await run_pass(ch=ch)
    assert (result.folded, result.skipped_no_memory) == (1, 0)
    assert _rc(ch, "k1") == _rc(ch, "k2") == 1 + 3
    # one memory: its Postgres counter row is folded once
    assert pg_folds == [[(*_key(MID), 1, 3, T0.replace(tzinfo=UTC))]]


async def test_under_postgres_the_fold_raises_the_counter_rows_per_chunk(pg_folds) -> None:
    """The fold's counters reach the Postgres counter rows straight from the totals,
    one statement per chunk; a memory never recalled sends no last-recall time."""
    rows = [
        _totals_row(memory_id="m1", evidence=1, last_recalled=None),
        _totals_row(memory_id="m2", evidence=1),
        _totals_row(memory_id="m3", evidence=1),
    ]
    await usage_fold._fold_postgres_counters(rows, 2)
    seen = T0.replace(tzinfo=UTC)
    assert pg_folds == [
        [("clickhouse", "ns", "m1", 2, 3, None), ("clickhouse", "ns", "m2", 2, 3, seen)],
        [("clickhouse", "ns", "m3", 2, 3, seen)],
    ]


LATER = T0 + timedelta(hours=1)


def _seed_later_batch(ch: StubCH) -> None:
    """One batch bumped at LATER: a batch that lands moves the watermark to LATER - 1s."""
    _seed_active_pass(ch, totals=[_totals_row(recall=3, bumped=LATER)], idents=[_ident_row()])


async def test_a_failing_clickhouse_insert_still_folds_postgres(pg_folds) -> None:
    """The Postgres counters do not wait on ClickHouse: a reinforcement insert that fails
    leaves them folded, and the pass retries both from the same watermark."""
    ch = StubCH()
    ch.fail_inserts = True
    _seed_later_batch(ch)
    with pytest.raises(RuntimeError, match="readonly"):
        await run_pass(ch=ch)
    assert pg_folds == [[(*_key(MID), 1, 3, T0.replace(tzinfo=UTC))]]
    assert usage_fold.current_watermark() == UNIX_EPOCH


async def test_a_failing_postgres_fold_still_folds_clickhouse(monkeypatch) -> None:
    """ClickHouse does not wait on Postgres: a Postgres fold that fails still leaves the
    batch's reinforcement inserted, then fails the pass and holds the watermark, so the
    next pass folds the batch into both again."""
    from server.core import pg
    from server.memory.store import pg_memory

    async def _fail(rows: Any) -> None:
        raise RuntimeError("postgres down")

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_memory, "fold_usage", _fail)
    ch = StubCH()
    _seed_later_batch(ch)
    with pytest.raises(RuntimeError, match="postgres down"):
        await run_pass(ch=ch)
    assert _rc(ch) == 1 + 3
    assert usage_fold.current_watermark() == UNIX_EPOCH


async def test_the_identity_read_is_cut_by_size_too() -> None:
    """Namespaces long enough that no two fit one parameter: the identity read takes
    them in chunks, each parameter within one field, and every memory still folds."""
    long = ["n" * 40_000 + str(i) for i in range(3)]
    ch = StubCH()
    _seed_active_pass(
        ch,
        totals=[_totals_row(namespace=ns) for ns in long],
        idents=[_ident_row(namespace=long[0])],
    )
    ch.query_all_returns += [[_ident_row(namespace=ns)] for ns in long[1:]]
    result = await run_pass(ch=ch)
    assert result.folded == 3
    reads = [p for sql, p in ch.query_all_calls if sql == usage_fold.IDENTITY_STATEMENT]
    assert [p["keys"] for p in reads] == [[("clickhouse", ns, MID)] for ns in long]
    for p in reads:
        for value in p.values():
            assert len(format_bind_value(value, top_level=False).encode()) <= ch_params.FIELD_BYTES


@pytest.mark.parametrize("recall,evidence", [(2, 0), (0, 2)])
async def test_late_usage_in_the_boundary_second_is_folded(recall: int, evidence: int) -> None:
    """A second totals part becomes visible after a short batch, without a new bump."""
    ch = StubCH()
    _seed_active_pass(ch, totals=[_totals_row(recall=1)], idents=[_ident_row()])
    await run_pass(ch=ch)

    late = StubCH()
    _seed_active_pass(
        late,
        totals=[_totals_row(recall=recall, evidence=evidence)],
        idents=[_ident_row()],
    )
    result = await run_pass(ch=late)
    assert result.folded == 1
    assert _rc(late) == 1 + recall + evidence
    assert late.query_all_calls[0][1]["wm"] < T0.replace(tzinfo=UTC)
    assert usage_fold.current_watermark() == (T0 - timedelta(seconds=1)).replace(tzinfo=UTC)


async def test_more_than_a_batch_of_tied_totals_all_fold() -> None:
    """Ties paginate by identity, so the boundary overlap cannot starve a memory."""
    from tests.unit.ch_fake import RecordingCH

    mids = [f"6b47c9b7-0000-0000-0000-{i:012d}" for i in range(1, 6)]

    def _page(_sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        candidates = [
            _totals_row(memory_id=mid)
            for mid in mids
            if T0.replace(tzinfo=UTC) > params["wm"]
            and (T0.replace(tzinfo=UTC), *usage_fold._cursor_identity("clickhouse", "ns", mid))
            > params.get("after", (datetime.min.replace(tzinfo=UTC), "", "", ""))
        ]
        return candidates[: params["lim"]]

    ch = (
        RecordingCH()
        .on("HAVING bumped >", _page)
        .on(
            "toString(m.memory_id) AS mid",
            lambda _sql, p: [_ident_row(memory_id=mid, memory_key=mid) for mid in p["ids"]],
        )
    )
    result = await run_pass(cfg=UsageFoldConfig(max_memories_per_pass=2), ch=ch)
    assert result.folded == len(mids)
    assert result.batches == 3
    assert {str(row["memory_key"]) for row in ch.inserted(REINF)} == set(mids)


async def test_a_time_limited_tie_scan_resumes_after_handover() -> None:
    cfg = UsageFoldConfig(max_memories_per_pass=1, pass_time_budget_seconds=0)
    ch = StubCH()
    _seed_active_pass(ch, totals=[_totals_row()], idents=[_ident_row()])
    ctx = pass_context.begin("usage_fold")
    try:
        await run_pass(cfg=cfg, ch=ch)
        cursor = ctx.cursor
        assert cursor
    finally:
        pass_context.clear()

    usage_fold.reset_watermark()  # Another replica resumes the stored cursor.
    next_ch = StubCH()
    _seed_active_pass(
        next_ch,
        totals=[_totals_row(memory_id=MID2)],
        idents=[_ident_row(memory_id=MID2)],
    )
    ctx = pass_context.begin("usage_fold", resume_cursor=cursor)
    try:
        await run_pass(ch=next_ch)
        assert next_ch.query_all_calls[0][1]["after"] == (
            T0.replace(tzinfo=UTC),
            *usage_fold._cursor_identity(*_key(MID)),
        )
        # A drained scan saves its watermark's next second with empty digests: a cold
        # start resumes there, with the rows this process folds next.
        ctx.resume_cursor = ctx.cursor
        assert usage_fold._saved_cursor() == (T0.replace(tzinfo=UTC), "", "", "")
    finally:
        pass_context.clear()


@pytest.mark.parametrize(
    "saved", ["broken", "null", "{}", "[1, 2, 3, 4]", '["bad", "o", "n", "m"]']
)
def test_invalid_resume_cursor_restarts_from_the_start(saved: str) -> None:
    pass_context.begin("usage_fold", resume_cursor=saved)
    try:
        assert usage_fold._saved_cursor() == (UNIX_EPOCH, "", "", "")
    finally:
        pass_context.clear()


async def test_a_cold_start_resumes_at_the_saved_cursor() -> None:
    """A new leader reads from where the last pass's saved cursor left off, not from the
    start of the totals."""
    saved = (T0, *usage_fold._cursor_identity(*_key(MID)))
    ch = StubCH()
    _seed_active_pass(ch, totals=[_totals_row(memory_id=MID2)], idents=[_ident_row(memory_id=MID2)])
    pass_context.begin("usage_fold", resume_cursor=json.dumps((T0.isoformat(), *saved[1:])))
    try:
        assert (await run_pass(ch=ch)).folded == 1
    finally:
        pass_context.clear()
    params = ch.query_all_calls[0][1]
    assert params["wm"] == (T0 - timedelta(seconds=1)).replace(tzinfo=UTC)
    assert params["after"] == (T0.replace(tzinfo=UTC), *saved[1:])


async def test_a_saved_cursor_behind_the_watermark_takes_it_back() -> None:
    """Another leader's saved cursor short of this process's watermark: the pass reads
    from it, so what that leader left unfolded is folded here; one ahead is skipped."""
    ch = StubCH()
    _seed_later_batch(ch)
    await run_pass(ch=ch)
    assert usage_fold.current_watermark() == (LATER - timedelta(seconds=1)).replace(tzinfo=UTC)
    for at, after in (
        (T0, (T0.replace(tzinfo=UTC), "", "", "")),
        (LATER + timedelta(hours=1), (UNIX_EPOCH, "", "", "")),
    ):
        next_ch = StubCH()
        pass_context.begin("usage_fold", resume_cursor=json.dumps((at.isoformat(), "", "", "")))
        try:
            await run_pass(ch=next_ch)
        finally:
            pass_context.clear()
        assert next_ch.query_all_calls[0][1]["after"] == after


async def test_a_shut_cell_gate_folds_nothing_and_keeps_the_watermark(monkeypatch) -> None:
    from server.core import org_registry

    async def shut() -> None:
        return None

    monkeypatch.setattr(org_registry, "work_refused", shut)
    before = usage_fold.current_watermark()
    ch = StubCH()
    _seed_active_pass(ch, totals=[_totals_row()], idents=[_ident_row()])
    result = await run_pass(ch=ch)
    assert result.candidates == 0 and ch.query_all_calls == [] and ch.insert_calls == []
    assert usage_fold.current_watermark() == before
