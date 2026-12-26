"""A recount of many receipt-sealed windows reads each window as its seal read it, in one
statement per run of contiguous windows, and a window too large for one grouped statement
reads the same one hash bucket at a time; the audit rows are recounted per run too. On a
month merged into one part, the case no part's time range narrows, a seal and a recount
each read that month's records once per statement. On clickhouse-local."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from server.insights.domain import audit_chain as chain
from server.insights.domain import audit_checkpoints as svc
from server.insights.store import audit as audit_repo
from server.insights.store import audit_markers
from tests.unit import clickhouse_local
from tests.unit.clickhouse_local import KeptCH, ddl

pytestmark = pytest.mark.skipif(
    clickhouse_local.CLICKHOUSE is None, reason="clickhouse not installed"
)

T0 = datetime(2026, 12, 1, 10, 0, 0)


class _Counted(KeptCH):
    def __init__(self, path: Path, *extra: str) -> None:
        super().__init__(
            path,
            ddl("read_receipts"),
            ddl("read_receipts_private"),
            ddl("audit_removal_markers"),
            *extra,
        )
        self.reads = 0

    async def query_all(self, sql: str, params: Any = None, **kw: Any) -> list[Any]:
        self.reads += 1
        return await super().query_all(sql, params, **kw)


class _Measured(_Counted):
    """Also records the rows ClickHouse read for each statement."""

    def __init__(self, path: Path) -> None:
        super().__init__(path)
        self.read_rows: list[int] = []

    async def query_all(self, sql: str, params: Any = None, **kw: Any) -> list[Any]:
        self.read_rows.append(self.rows_read(sql, params))
        return await super().query_all(sql, params, **kw)


def _at(hour: int, minute: int = 0) -> datetime:
    return T0 + timedelta(hours=hour, minutes=minute)


def _receipt(at: datetime, key: str) -> dict[str, Any]:
    return {"ts": at, "org": "acme", "namespace": "team", "kind": "memory", "item_key": key}


async def _fill(ch: KeptCH) -> None:
    """Uneven windows: three receipts in the first, none in the second, a receipt and an
    erased marker in the third, and a receipt and a revoked marker on the fourth's opening
    second."""
    await ch.insert(
        "loom.read_receipts",
        [_receipt(_at(0, 5), "a"), _receipt(_at(0, 50), "b"), _receipt(_at(2, 10), "c")],
    )
    await ch.insert(
        "loom.read_receipts_private", [_receipt(_at(0, 20), "d"), _receipt(_at(3), "e")]
    )
    await ch.insert(
        "loom.audit_removal_markers",
        [
            {
                "stream": "receipts",
                "reason": "erased",
                "record_ts": _at(2, 30),
                "record_hash": "a" * 64,
            },
            {
                "stream": "receipts",
                "reason": "revoked",
                "record_ts": _at(3),
                "record_hash": "b" * 64,
            },
            # an expired marker and another stream's are no records
            {"stream": "receipts", "reason": "expired", "record_ts": _at(2, 40)},
            {
                "stream": "audit",
                "reason": "erased",
                "record_ts": _at(2, 45),
                "record_hash": "c" * 64,
            },
        ],
    )


async def _sealed(
    ch: KeptCH, hours: list[int], *, expected: int | None = 0
) -> list[svc.Checkpoint]:
    out = []
    for h in hours:
        cp = svc.seal(_at(h), _at(h + 1), 0, "", "")
        obs = await audit_markers.receipt_seal(
            cp.window_start, cp.window_end, expected=expected, ch=ch
        )
        out.append(replace(cp, receipt_count=obs.count, receipts_digest=obs.digest))
    return out


@pytest.mark.asyncio
async def test_one_statement_recounts_contiguous_windows_as_each_was_sealed(
    tmp_path: Path,
) -> None:
    ch = _Counted(tmp_path)
    await _fill(ch)
    cps = await _sealed(ch, [0, 1, 2, 3])
    assert [cp.receipt_count for cp in cps] == [3, 0, 2, 2]
    assert cps[1].receipts_digest == chain.receipts_digest({})
    ch.reads = 0
    many = await audit_markers.receipt_stats_many(cps, ch=ch)
    assert ch.reads == 1
    for cp in cps:
        assert (many[cp.window_start].count, many[cp.window_start].digest) == (
            cp.receipt_count,
            cp.receipts_digest,
        )
    assert [many[cp.window_start].removed_seen for cp in cps] == [0, 0, 1, 1]
    assert [many[cp.window_start].reasons for cp in cps] == [
        frozenset(),
        frozenset(),
        frozenset({"erased"}),
        frozenset({"revoked"}),
    ]


@pytest.mark.asyncio
async def test_windows_apart_take_a_statement_each(tmp_path: Path) -> None:
    ch = _Counted(tmp_path)
    await _fill(ch)
    cps = await _sealed(ch, [0, 2])
    ch.reads = 0
    many = await audit_markers.receipt_stats_many(cps, ch=ch)
    assert ch.reads == 2
    assert [many[cp.window_start].digest for cp in cps] == [cp.receipts_digest for cp in cps]


@pytest.mark.asyncio
async def test_a_bounded_recount_reads_the_newest_runs_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The runs one verifier pass recounts are bounded: the newest are read, a statement
    each, the windows before them are left out, and so is a window with no receipt seal.
    A bound of none reads none, and one past the runs reads them all."""
    ch = _Counted(tmp_path)
    await _fill(ch)
    cps = await _sealed(ch, [0, 1, 2, 3])
    unsealed = svc.seal(_at(4), _at(5), 0, "", "")
    monkeypatch.setattr(chain, "ONE_PASS_MAX", 2)  # runs: [0], [1, 2], [3]
    ch.reads = 0
    many = await audit_markers.receipt_stats_many([*cps, unsealed], max_runs=2, ch=ch)
    assert ch.reads == 2
    assert sorted(many) == [_at(1), _at(2), _at(3)]
    assert [many[cp.window_start].digest for cp in cps[1:]] == [
        cp.receipts_digest for cp in cps[1:]
    ]
    ch.reads = 0
    assert await audit_markers.receipt_stats_many(cps, max_runs=0, ch=ch) == {}
    assert ch.reads == 0
    assert sorted(await audit_markers.receipt_stats_many(cps, max_runs=9, ch=ch)) == [
        cp.window_start for cp in cps
    ]


@pytest.mark.asyncio
async def test_a_window_past_the_bound_reads_the_same_by_hash_bucket(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ch = _Counted(tmp_path)
    await _fill(ch)
    ch.reads = 0
    (whole,) = await _sealed(ch, [0])
    assert ch.reads == 1  # no count first: the seal before it tells how to read it
    monkeypatch.setattr(chain, "ONE_PASS_MAX", 2)
    for expected in (3, None):  # after a seal past the bound, or with none to go by
        ch.reads = 0
        (bucketed,) = await _sealed(ch, [0], expected=expected)
        assert ch.reads == len(chain.BUCKETS)
        assert bucketed == whole
    ch.reads = 0
    many = await audit_markers.receipt_stats_many([whole], ch=ch)
    assert ch.reads == len(chain.BUCKETS)
    assert (many[whole.window_start].count, many[whole.window_start].digest) == (
        whole.receipt_count,
        whole.receipts_digest,
    )


@pytest.mark.asyncio
async def test_a_window_whose_one_statement_fails_is_read_again_by_bucket(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A window grown far past the seal before it can fail one grouped statement: it is
    read again one hash bucket at a time, to the same seal, before the pass gives up its
    receipts."""
    ch = _Counted(tmp_path)
    await _fill(ch)
    (whole,) = await _sealed(ch, [0])
    read = ch.query_all

    async def _grouped_fails(sql: str, params: Any = None, **kw: Any) -> list[Any]:
        if "{b:String}" not in sql:
            raise RuntimeError("memory limit exceeded")
        return await read(sql, params, **kw)

    monkeypatch.setattr(ch, "query_all", _grouped_fails)
    ch.reads = 0
    assert await _sealed(ch, [0]) == [whole]
    assert ch.reads == len(chain.BUCKETS)


@pytest.mark.asyncio
async def test_a_receipt_moved_to_the_next_window_breaks_both(tmp_path: Path) -> None:
    """A receipt's time is in its hash: moved into the next window, it is a deletion from
    its own window and a late insert into the next."""
    ch = _Counted(tmp_path)
    await _fill(ch)
    cps = await _sealed(ch, [0, 1, 2, 3])
    await ch.execute(
        "ALTER TABLE loom.read_receipts DELETE WHERE item_key = 'a' SETTINGS mutations_sync = 2"
    )
    await ch.insert("loom.read_receipts", [_receipt(_at(1, 5), "a")])
    many = await audit_markers.receipt_stats_many(cps, ch=ch)
    found = [
        chain.classify_window(cp, (0, svc.EMPTY_DIGEST), many[cp.window_start], {}, "ok")
        for cp in cps
    ]
    assert [(v.state, v.breaks[0]["stream"] if v.breaks else "") for v in found] == [
        ("deletion", "receipts"),
        ("late_insert", "receipts"),
        ("verified", ""),
        ("verified", ""),
    ]


def _audit_row(at: datetime, n: int) -> dict[str, Any]:
    return {
        "ts": at,
        "event_type": "memory.set",
        "org": "acme",
        "namespace": "team",
        "actor": "alice@example.com",
        "subject": "{}",
        "request_id": f"r{n}",
        "row_hash": f"{n:064x}",
    }


@pytest.mark.asyncio
async def test_the_audit_rows_of_a_run_are_recounted_in_one_statement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ch = _Counted(tmp_path, ddl("audit_log"))
    rows = [_audit_row(_at(0, 5), 1), _audit_row(_at(0, 59), 2), _audit_row(_at(2), 3)]
    await ch.insert("loom.audit_log", [*rows, _audit_row(_at(3, 30), 4)])
    cps = []
    for h in range(3):
        n, digest = await audit_repo.window_stats(_at(h), _at(h + 1), ch=ch)
        cps.append(svc.seal(_at(h), _at(h + 1), n, digest, cps[-1].checkpoint_hash if cps else ""))
    assert [cp.row_count for cp in cps] == [2, 0, 1]
    ch.reads = 0
    many = await audit_repo.window_stats_many(cps, ch=ch)
    assert ch.reads == 1
    assert [many[cp.window_start] for cp in cps] == [(cp.row_count, cp.rows_digest) for cp in cps]
    monkeypatch.setattr(chain, "ONE_PASS_MAX", 2)
    ch.reads = 0
    assert await audit_repo.window_stats_many(cps, ch=ch) == many
    assert ch.reads == 2  # [0, 1] fit the bound together, [2] does not join them


# ----------------------------------------------------------------------
# What a seal and a recount read on a merged month
# ----------------------------------------------------------------------

WINDOWS = 72  # three days of hourly windows, all in one month
PER_WINDOW = {"loom.read_receipts": 40, "loom.read_receipts_private": 20}


def _fill_windows(path: Path) -> None:
    """Each window's receipts as one insert, a part each, as steady state writes them, and
    an erased marker in every eighth window."""
    inserts = [
        f"INSERT INTO {table} (ts, org, namespace, kind, item_key, request_id) "
        f"SELECT toDateTime('{_at(w):%Y-%m-%d %H:%M:%S}') + toIntervalSecond(number * 50), "
        f"'acme', concat('ns', toString(number % 5)), 'memory', "
        f"concat('k', toString(number % 13)), concat('r{w}-', toString(number)) "
        f"FROM numbers({n})"
        for w in range(WINDOWS)
        for table, n in PER_WINDOW.items()
    ]
    markers = (
        "INSERT INTO loom.audit_removal_markers (stream, reason, record_ts, record_hash) "
        f"SELECT 'receipts', 'erased', toDateTime64('{_at(0):%Y-%m-%d %H:%M:%S}', 3) "
        "+ toIntervalHour(number * 8), lower(hex(SHA256(toString(number)))) "
        f"FROM numbers({WINDOWS // 8})"
    )
    clickhouse_local.run([*inserts, markers], "SELECT 1", path=path)


@pytest.mark.asyncio
async def test_on_a_merged_month_a_seal_and_a_recount_read_it_once_a_statement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Merged into one part, a receipt table's key scatters every window over the whole
    month, so a statement reads the month; a seal is one statement and a recount of the
    last day one per run, so a pass reads the month once a statement and never more."""
    ch = _Measured(tmp_path)
    _fill_windows(tmp_path)
    month = WINDOWS * sum(PER_WINDOW.values()) + WINDOWS // 8
    last_day = await _sealed(ch, list(range(WINDOWS - 24, WINDOWS)))
    (steady,) = ch.read_rows[-1:]
    for table in PER_WINDOW:
        clickhouse_local.run([f"OPTIMIZE TABLE {table} FINAL"], "SELECT 1", path=tmp_path)
    parts = await ch.query_all(
        "SELECT table, count() AS n FROM system.parts "
        "WHERE database = 'loom' AND active AND table LIKE 'read_receipts%' GROUP BY table"
    )
    assert {r["table"]: r["n"] for r in parts} == {"read_receipts": 1, "read_receipts_private": 1}
    ch.read_rows.clear()
    (sealed,) = await _sealed(ch, [WINDOWS - 1])
    assert sealed == last_day[-1] and len(ch.read_rows) == 1
    assert steady <= ch.read_rows[0] <= month
    ch.read_rows.clear()
    many = await audit_markers.receipt_stats_many(last_day, ch=ch)
    assert all(many[cp.window_start].digest == cp.receipts_digest for cp in last_day)
    assert len(ch.read_rows) == 1 and ch.read_rows[0] <= month
    # past the bound, a run of 8 windows a statement: each still reads the month once
    monkeypatch.setattr(chain, "ONE_PASS_MAX", 8 * sum(PER_WINDOW.values()))
    ch.read_rows.clear()
    assert await audit_markers.receipt_stats_many(last_day, ch=ch) == many
    assert len(ch.read_rows) == 3 and max(ch.read_rows) <= month
