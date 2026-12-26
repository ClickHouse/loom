"""The grouped statement of a reduction: its text holds no name or value of the plan,
only placeholders whose parameters are the 1-based positions; the plan's order comes
first and every group key after it; and, run on clickhouse-local over pages the handle
store wrote, it counts every stored row once, a page an insert retry stored twice
included, adds 64-bit integers without wrapping, sorts numbers as numbers, says how
many rows it read across every group, past its limit too, and holds the groups it answers
to the byte bound, never the rows they reduce."""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from server.core.ch_errors import error_code
from server.live.app import handles
from server.live.app.handles import HandleOrigin, HandleRows
from server.live.domain import outcomes
from server.live.domain.reduce import Aggregate, Order, Plan, Resolved, resolve, row_of
from server.live.store import handles as handles_store
from tests.fixtures.live.handles import MemoryHandles
from tests.fixtures.live.registrations import reach
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl, run

_COLUMNS = (
    ("n", "UInt64"),
    ("status", "String"),
    ("delta", "Int64"),
    ("price", "Nullable(Decimal(18, 4))"),
    ("seen", "DateTime64(3)"),
)


def _resolved(
    group_by: tuple[str, ...],
    aggregates: tuple[tuple[str, str | None], ...] = (("count", None),),
    order: tuple[tuple[str, bool], ...] = (),
    limit: int = 1000,
) -> Resolved:
    plan = Plan(
        group_by,
        tuple(Aggregate(fn, c) for fn, c in aggregates),
        tuple(Order(c, d) for c, d in order),
        limit,
    )
    got = resolve(plan, _COLUMNS)
    assert isinstance(got, Resolved), got
    return got


# ---- the text


def test_the_text_holds_placeholders_and_no_name_or_value_of_the_plan() -> None:
    got = _resolved(
        ("status", "n"),
        (("count", None), ("sum", "delta"), ("max", "price"), ("uniq", "seen")),
        (("sum_delta", True),),
        limit=77,
    )
    sql, positions = handles_store.reduce_statement(got)
    for name in ("status", "delta", "price", "seen", "77", "sum_delta"):
        assert not re.search(rf"\b{name}\b", sql), name
    # Only the column positions and the store's own filters are bound.
    assert set(re.findall(r"\{(\w+):(\w+(?:\(\w+\))?)\}", sql)) == {
        ("p_g0", "Int32"),
        ("p_g1", "Int32"),
        ("p_a1", "Int32"),
        ("p_a2", "Int32"),
        ("p_a3", "Int32"),
        ("org", "String"),
        ("namespaces", "Array(String)"),
        ("id", "String"),
        ("principal", "String"),
        ("limit", "UInt32"),
    }
    assert positions == {"p_g0": 2, "p_g1": 1, "p_a1": 3, "p_a2": 4, "p_a3": 5}
    assert "count() AS a0" in sql
    assert "toInt128(" in sql
    assert "LIMIT 1 BY page" in sql
    assert "sum(count()) OVER () AS rows_in" in sql


def test_the_order_items_come_first_then_every_group_key_ascending() -> None:
    got = _resolved(("status", "n"), (("count", None),), (("count", True), ("n", True)))
    sql, _ = handles_store.reduce_statement(got)
    order = sql.split("ORDER BY ", 1)[1].split("\n", 1)[0]
    assert order == (
        "a0 DESC, any(JSONExtract(r, {p_g1:Int32}, 'Nullable(Float64)')) DESC, "
        "any(JSONExtract(r, {p_g0:Int32}, 'Nullable(String)')) ASC, g0 ASC, "
        "any(JSONExtract(r, {p_g1:Int32}, 'Nullable(Float64)')) ASC, g1 ASC"
    )


def test_with_no_group_column_there_is_no_group_by_or_order() -> None:
    sql, positions = handles_store.reduce_statement(_resolved((), (("sum", "n"),)))
    assert "GROUP BY" not in sql and "ORDER BY" not in sql
    assert positions == {"p_a0": 1}


async def test_the_read_binds_one_limit_past_the_plan_and_its_bounds() -> None:
    seen: dict[str, Any] = {}

    class Recorder:
        async def query_all(self, sql: str, params: Any = None, *, settings: Any = None) -> Any:
            seen.update(params=params, settings=settings)
            return [
                {"g0": '"open"', "a0": 3, "rows_in": 5},
                {"g0": '"done"', "a0": 2, "rows_in": 5},
            ]

    got = _resolved(("status",), limit=9)
    rows, rows_in = await handles_store.reduce_rows(
        got,
        org="acme",
        namespaces=("team",),
        handle_id="lh_x",
        principal="p",
        max_execution_s=7,
        max_bytes=1024,
        ch=Recorder(),  # type: ignore[arg-type]
    )
    assert (rows, rows_in) == ([('"open"', 3), ('"done"', 2)], 5)
    assert seen["params"] == {
        "p_g0": 2,
        "org": "acme",
        "namespaces": ["team"],
        "id": "lh_x",
        "principal": "p",
        "limit": 10,
    }
    assert seen["settings"] == {
        "max_execution_time": 7,
        "max_result_bytes": 1024,
        "result_overflow_mode": "throw",
    }


# ---- on clickhouse-local, over pages the handle store wrote

needs_clickhouse = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")


@pytest.fixture
def kept(tmp_path: Path) -> Iterator[KeptCH]:
    yield KeptCH(tmp_path, ddl("live_handles"))


_WHO = reach()


def _write(kept: KeptCH, pages: list[dict[str, Any]]) -> None:
    """`pages` inserted into `kept` in one statement, pages of a mebibyte included."""
    cols = ", ".join(pages[0])
    data = "\n".join(json.dumps(p, default=str) for p in pages)
    insert = (
        f"INSERT INTO loom.live_handles ({cols}) SELECT {cols} FROM format(JSONEachRow, $${data}$$)"
    )
    run(["SET max_query_size = 1073741824", insert], "SELECT 1", path=kept.path)


async def _stored(
    kept: KeptCH,
    monkeypatch: pytest.MonkeyPatch,
    rows: list[list[Any]],
    columns: tuple[tuple[str, str], ...] = _COLUMNS,
    *,
    twice: int | None = None,
) -> str:
    """The id of a handle of `rows` that `handles.store` paged, its pages written to
    `kept`; with `twice`, that page written again, as an insert retry would."""
    memory = MemoryHandles().install(monkeypatch)
    [ref] = await handles.store(
        "acme",
        [
            HandleRows(
                rows_by_namespace={"team": rows},
                columns=columns,
                origin=HandleOrigin(op_address="a"),
            )
        ],
        owner=handles.owner_of(_WHO),
        ttl_s=900,
    )
    assert ref is not None
    pages = memory.of(ref.handle_id)
    if twice is not None:
        pages.append(pages[twice])
    _write(kept, pages)
    return ref.handle_id


async def _reduce_counted(
    kept: KeptCH, handle_id: str, got: Resolved, max_bytes: int = 64 << 20
) -> tuple[list[tuple[Any, ...]], int]:
    """The reduced rows, parsed, and the rows read."""
    raw, rows_in = await handles_store.reduce_rows(
        got,
        org="acme",
        namespaces=["team"],
        handle_id=handle_id,
        principal=_WHO.principal,
        max_execution_s=30,
        max_bytes=max_bytes,
        ch=kept,  # type: ignore[arg-type]
    )
    return [row_of(got, r) for r in raw], rows_in


async def _reduce(kept: KeptCH, handle_id: str, got: Resolved) -> list[tuple[Any, ...]]:
    return (await _reduce_counted(kept, handle_id, got))[0]


def _bulk(n: int) -> list[list[Any]]:
    return [[i, f"s{i % 3}", i - 50_000, None, "2026-01-01T00:00:00.000Z"] for i in range(n)]


@needs_clickhouse
async def test_every_stored_row_is_counted_once(
    kept: KeptCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    rows = [[i, f"s{i % 3}", 0, None, "2026-01-01T00:00:00.000Z", "x" * 30] for i in range(100_000)]
    columns = (*_COLUMNS, ("pad", "String"))
    # An insert retry stored the second page twice; the pages hold over 1 MiB each.
    handle_id = await _stored(kept, monkeypatch, rows, columns, twice=1)
    plan = Plan(("status",), (Aggregate("count", None),), (), 1000)
    got = resolve(plan, columns)
    assert isinstance(got, Resolved)
    reduced, rows_in = await _reduce_counted(kept, handle_id, got)
    assert [(key, int(n)) for key, n in reduced] == [("s0", 33_334), ("s1", 33_333), ("s2", 33_333)]
    assert rows_in == 100_000


@needs_clickhouse
async def test_another_principal_or_namespace_reduces_nothing(
    kept: KeptCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    handle_id = await _stored(kept, monkeypatch, _bulk(10))
    got = _resolved(("status",))
    for principal, namespaces in (("p-bob@example.com", ["team"]), (_WHO.principal, ["other"])):
        got_rows = await handles_store.reduce_rows(
            got,
            org="acme",
            namespaces=namespaces,
            handle_id=handle_id,
            principal=principal,
            max_execution_s=30,
            max_bytes=64 << 20,
            ch=kept,  # type: ignore[arg-type]
        )
        assert got_rows == ([], 0)


@needs_clickhouse
async def test_sums_widen_and_nulls_are_left_out(
    kept: KeptCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    big = 2**63 - 1
    rows = [
        [big, "a", big, "12.3400", "2026-01-02T00:00:00.000Z"],
        [big, "a", big, None, "2026-01-01T00:00:00.000Z"],
        [1, "b", -5, "0.0001", "2025-06-01T00:00:00.000Z"],
    ]
    handle_id = await _stored(kept, monkeypatch, rows)
    got = _resolved(
        ("status",),
        (
            ("count", None),
            ("count", "price"),
            ("sum", "n"),
            ("sum", "delta"),
            ("sum", "price"),
            ("avg", "delta"),
            ("min", "seen"),
            ("max", "price"),
            ("uniq", "price"),
        ),
    )
    reduced = await _reduce(kept, handle_id, got)
    # Each sum past 2**64 is exact text, not a wrapped number; JSON output quotes it.
    assert [(r[0], int(r[1]), int(r[2]), int(r[3]), int(r[4])) for r in reduced] == [
        ("a", 2, 1, 2 * big, 2 * big),
        ("b", 1, 1, 1, -5),
    ]
    assert [Decimal(str(r[5])) for r in reduced] == [Decimal("12.34"), Decimal("0.0001")]
    assert [float(r[6]) for r in reduced] == [float(big), -5.0]
    # The earliest time, as its rows hold it.
    assert [r[7] for r in reduced] == ["2026-01-01T00:00:00.000Z", "2025-06-01T00:00:00.000Z"]
    assert [Decimal(str(r[8])) for r in reduced] == [Decimal("12.34"), Decimal("0.0001")]
    assert [int(r[9]) for r in reduced] == [1, 1]


@needs_clickhouse
async def test_numbers_sort_as_numbers_and_the_limit_reads_one_more(
    kept: KeptCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    rows = [[n, "s", 0, None, "2026-01-01T00:00:00.000Z"] for n in (9, 10, 100, 2, 10)]
    handle_id = await _stored(kept, monkeypatch, rows)
    ascending, rows_in = await _reduce_counted(kept, handle_id, _resolved(("n",), limit=2))
    assert (ascending, rows_in) == ([(2, 1), (9, 1), (10, 2)], 5)
    by_count = await _reduce(kept, handle_id, _resolved(("n",), order=(("count", True),)))
    assert by_count == [(10, 2), (2, 1), (9, 1), (100, 1)]


@needs_clickhouse
async def test_with_no_group_column_one_row_aggregates_every_row(
    kept: KeptCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    handle_id = await _stored(kept, monkeypatch, _bulk(1000))
    reduced, rows_in = await _reduce_counted(
        kept, handle_id, _resolved((), (("count", None), ("max", "n")))
    )
    assert ([(int(a), int(b)) for a, b in reduced], rows_in) == ([(1000, 999)], 1000)


@needs_clickhouse
async def test_the_byte_bound_holds_the_groups_not_the_rows_they_reduce(
    kept: KeptCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    rows = [[i, f"s{i % 3}", 0, None, "2026-01-01T00:00:00.000Z", "x" * 100] for i in range(2000)]
    columns = (*_COLUMNS, ("pad", "String"))
    handle_id = await _stored(kept, monkeypatch, rows, columns)
    by_status = resolve(Plan(("status",), (Aggregate("count", None),), (), 1000), columns)
    by_n = resolve(Plan(("n",), (Aggregate("count", None),), (), 1000), columns)
    assert isinstance(by_status, Resolved) and isinstance(by_n, Resolved)
    bound = 4096
    # The stored rows pass the bound many times over; three groups do not.
    reduced, rows_in = await _reduce_counted(kept, handle_id, by_status, bound)
    assert ([(key, int(n)) for key, n in reduced], rows_in) == (
        [("s0", 667), ("s1", 667), ("s2", 666)],
        2000,
    )
    # A thousand groups pass it.
    with pytest.raises(AssertionError) as stopped:
        await _reduce_counted(kept, handle_id, by_n, bound)
    assert error_code(stopped.value) == outcomes.TOO_MANY_ROWS_OR_BYTES
