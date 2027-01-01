"""The receipt page statements: bound filters, the private branch, the keyset and the
month slices of `read_page`, and the key-order walk of `read_export_page`.

The statements are read as text, and against clickhouse-local with both receipt tables as
schema.sql has them: a walk of `read_page` and a walk of `read_export_page` over one row
set return the same receipts, each once.

A defect these fail on: a value spliced into the SQL text, the private store read for a
caller whose view lacks it, a later slice carrying the keyset or reading above its
position, a slice widened to the whole remaining window, a branch whose plan reads its
wide columns for every row it sorts, or an export walk that skips or repeats a row at a
page's edge.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import Any

import pytest

from server.core.naming import not_reserved_sql
from server.insights.store import receipts
from server.insights.store.receipts import ExportPosition, ReadsScope
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl, run

ORG = "acme"
MIRROR = "acl-0123456789abcdef01234567"
SCOPE = ReadsScope(" AND namespace IN {ns_list:Array(String)}", {"ns_list": ["n1"]})
PLATFORM = ReadsScope(
    f" AND {not_reserved_sql()} AND namespace NOT IN {{ns_hidden:Array(String)}}",
    {"ns_hidden": ["r1"]},
    private=True,
)


def _at(*parts: int) -> datetime:
    return datetime(*parts, tzinfo=UTC)


class Recording:
    """A client that records each statement and answers the next of `answers`, empty once
    they run out."""

    def __init__(self, *answers: list[dict[str, Any]]) -> None:
        self.answers = list(answers)
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.settings: list[Any] = []

    async def query_all(
        self, sql: str, params: dict[str, Any] | None = None, *, settings: Any = None
    ) -> Any:
        self.calls.append((sql, dict(params or {})))
        self.settings.append(settings)
        return self.answers.pop(0) if self.answers else []


def test_every_filter_value_is_bound() -> None:
    values = {
        "actor": ["Ada@Example.com"],
        "bot": "desk-bot",
        "person": ["ben@example.com"],
        "source_id": "src-17",
        "item": ("document", "https://example.com/doc/9"),
        "request_id": "req-42",
        "run_id": "run-7",
    }
    sql, params = receipts.filter_where(**values)  # type: ignore[arg-type]
    for value in ("Ada@Example.com", "ada@example.com", "desk-bot", "ben@example.com"):
        assert value not in sql
    for value in ("src-17", "https://example.com/doc/9", "req-42", "run-7"):
        assert value not in sql
    assert " AND run_id = {f_run:String}" in sql and params["f_run"] == "run-7"
    assert params["f_actor"] == ["Ada@Example.com"] and params["f_actor_lc"] == ["ada@example.com"]
    assert params["f_person"] == ["ben@example.com"]
    assert params["f_audience"] == ["user:ben@example.com"]
    # Each person term compares the expression its bloom index is on.
    for column in ("person", "actor", "user_id"):
        assert f"lowerUTF8({column}) IN {{f_person:Array(String)}}" in sql
    assert "hasAny(arrayMap(a -> lowerUTF8(a), audience), {f_audience:Array(String)})" in sql
    assert receipts.filter_where() == ("", {})


def test_the_private_branch_is_read_only_for_a_view_that_holds_it() -> None:
    ordinary = receipts.page_sql(SCOPE, "", upper=receipts.UPPER_SLICE)
    assert "loom.read_receipts_private" not in ordinary
    both = receipts.page_sql(PLATFORM, "", upper=receipts.UPPER_SLICE)
    assert both.count("FROM loom.read_receipts ") == 1
    assert both.count("FROM loom.read_receipts_private ") == 1
    private = both.split("UNION ALL", 1)[1]
    # A reserved name's rows (a mirror's, a code store's, a derived shadow's or the org
    # layer's, which `is_private_answer` routes here), or a row the same scope admits.
    reserved = "match(namespace, '^((acl|crs)-[0-9a-f]{24}|.+~derived|_org)$')"
    assert f"({reserved} OR (1 = 1{PLATFORM.where}))" in private


def test_each_branch_and_the_merge_sort_and_limit_in_one_keyset_order() -> None:
    sql = receipts.page_sql(PLATFORM, "", upper=receipts.UPPER_NEXT, keyset=receipts.KEYSET)
    order = "ORDER BY ts DESC, receipt_id DESC LIMIT {limit:UInt32}"
    assert sql.count(order) == 3 and sql.endswith(order)
    for branch in sql.split("UNION ALL"):
        prewhere = branch.split(" PREWHERE ", 1)[1].split(" WHERE ", 1)[0]
        assert (
            "org = {org:String} AND ts >= {lo:DateTime} AND ts <= {before_ts:DateTime}" in prewhere
        )
        assert (
            "(ts < {before_ts:DateTime} OR (ts = {before_ts:DateTime}"
            " AND toString(receipt_id) < {before_id:String}))"
        ) in branch


async def test_a_first_page_reads_month_slices_down_to_since() -> None:
    ch = Recording([], [{"ts": 1}, {"ts": 2}])
    await receipts.read_page(
        ORG,
        SCOPE,
        "",
        {},
        since=_at(2026, 3, 15),
        until=_at(2026, 12, 10, 12),
        before=None,
        limit=10,
        ch=ch,  # type: ignore[arg-type]
    )
    bounds = [(p["lo"], p.get("hi"), p["limit"]) for _, p in ch.calls]
    assert bounds == [
        (_at(2026, 12, 1), _at(2026, 12, 10, 12), 10),
        (_at(2026, 10, 1), _at(2026, 12, 1), 10),
        (_at(2026, 6, 1), _at(2026, 10, 1), 8),
        (_at(2026, 3, 15), _at(2026, 6, 1), 8),
    ]
    for sql, params in ch.calls:
        assert "before_ts" not in sql and "before_ts" not in params
        assert params["org"] == ORG and params["ns_list"] == ["n1"]


async def test_a_continuation_reads_from_its_position_with_the_keyset_on_its_first_slice() -> None:
    ch = Recording()
    position = (_at(2026, 11, 20, 8), "7f00ab00-0000-0000-0000-000000000000")
    await receipts.read_page(
        ORG,
        PLATFORM,
        "",
        {},
        since=_at(2026, 8, 20),
        until=_at(2026, 12, 10),
        before=position,
        limit=5,
        ch=ch,  # type: ignore[arg-type]
    )
    (first_sql, first), *later = ch.calls
    assert first["lo"] == _at(2026, 11, 1) and "hi" not in first
    assert (first["before_ts"], first["before_id"]) == position
    assert first_sql.count(receipts.UPPER_NEXT) == 2 and first_sql.count(receipts.KEYSET) == 2
    assert [(p["lo"], p["hi"]) for _, p in later] == [
        (_at(2026, 9, 1), _at(2026, 11, 1)),
        (_at(2026, 8, 20), _at(2026, 9, 1)),
    ]
    for sql, params in later:
        assert "before_ts" not in sql and "before_id" not in params


async def test_a_full_page_stops_and_a_day_takes_at_most_two_statements() -> None:
    full = Recording([{"ts": i} for i in range(3)])
    await receipts.read_page(
        ORG, SCOPE, "", {}, since=_at(2026, 1, 1), until=_at(2026, 12, 10),
        before=None, limit=3, ch=full,  # type: ignore[arg-type]
    )  # fmt: skip
    assert len(full.calls) == 1
    day = Recording()
    await receipts.read_page(
        ORG, SCOPE, "", {}, since=_at(2026, 11, 30, 12), until=_at(2026, 12, 1, 12),
        before=None, limit=50, ch=day,  # type: ignore[arg-type]
    )  # fmt: skip
    assert [p["lo"] for _, p in day.calls] == [_at(2026, 12, 1), _at(2026, 11, 30, 12)]


async def test_a_window_ending_on_a_month_start_reads_the_month_before_first() -> None:
    ch = Recording()
    await receipts.read_page(
        ORG, SCOPE, "", {}, since=_at(2026, 11, 20), until=_at(2026, 12, 1),
        before=None, limit=50, ch=ch,  # type: ignore[arg-type]
    )  # fmt: skip
    assert [(p["lo"], p["hi"]) for _, p in ch.calls] == [(_at(2026, 11, 20), _at(2026, 12, 1))]


def test_the_export_keyset_compares_the_key_column_by_column_with_every_value_bound() -> None:
    assert receipts.export_keyset("private") == (
        " AND (namespace > {a0:String} OR (namespace = {a0:String} AND (ts > {a1:DateTime}"
        " OR (ts = {a1:DateTime} AND item_key > {a2:String}))))"
    )
    ordinary = receipts.export_sql("ordinary", SCOPE, "", resume=True)
    # A page ends at a key, its ties included: an order past the sort key would read on
    # to the end of the window.
    assert ordinary.endswith(
        "ORDER BY namespace, kind, item_key, ts LIMIT {limit:UInt32} WITH TIES"
    )
    assert "{a3:DateTime}" in ordinary and "receipt_id) >" not in ordinary
    assert "{a0" not in receipts.export_sql("ordinary", SCOPE, "", resume=False)


async def test_the_export_reads_the_private_store_once_the_ordinary_one_runs_out() -> None:
    row = {"store": "ordinary", "namespace": "n1", "kind": "memory", "item_key": "k",
           "ts": _at(2026, 12, 1), "receipt_id": "r1"}  # fmt: skip
    ch = Recording([row], [{**row, "store": "private"}])
    rows, position = await receipts.read_export_page(
        ORG, PLATFORM, "", {}, since=_at(2026, 11, 1), until=_at(2026, 12, 10),
        after=None, limit=3, ch=ch,  # type: ignore[arg-type]
    )  # fmt: skip
    assert [r["store"] for r in rows] == ["ordinary", "private"] and position is None
    assert [p["limit"] for _, p in ch.calls] == [3, 2]
    assert "FROM loom.read_receipts " in ch.calls[0][0]
    assert "FROM loom.read_receipts_private " in ch.calls[1][0]
    # Read in blocks of a granule with no read-ahead, so each stops near its page.
    assert (
        ch.settings
        == [{"max_block_size": receipts.GRANULE_ROWS, "read_in_order_use_buffering": 0}] * 2
    )

    resumed = Recording([{**row, "store": "private"}] * 2)
    after = ExportPosition("private", ("n1", _at(2026, 11, 30), "k"))
    rows, position = await receipts.read_export_page(
        ORG, PLATFORM, "", {}, since=_at(2026, 11, 1), until=_at(2026, 12, 10),
        after=after, limit=1, ch=resumed,  # type: ignore[arg-type]
    )  # fmt: skip
    ((sql, params),) = resumed.calls
    assert "FROM loom.read_receipts_private " in sql and "FROM loom.read_receipts " not in sql
    assert [params[f"a{i}"] for i in range(3)] == list(after.key)
    # Two receipts tie on the key at the page's end: both are its rows.
    assert len(rows) == 2
    assert position == ExportPosition("private", ("n1", _at(2026, 12, 1), "k"))


async def test_a_private_position_in_a_scope_without_the_private_store_ends_the_walk() -> None:
    """A walk past the ordinary store, continued by a caller whose scope no longer reads the
    private one, has no rows left and reads nothing."""
    ch = Recording()
    rows, position = await receipts.read_export_page(
        ORG, SCOPE, "", {}, since=_at(2026, 11, 1), until=_at(2026, 12, 10),
        after=ExportPosition("private", ("n1", _at(2026, 11, 30), "k")), limit=1,
        ch=ch,  # type: ignore[arg-type]
    )  # fmt: skip
    assert (rows, position) == ([], None) and ch.calls == []


@pytest.mark.parametrize("table", receipts.TABLES.values())
def test_the_export_block_is_the_receipt_tables_granule(table: str) -> None:
    """A block of `GRANULE_ROWS` is one granule of each receipt table: a granularity changed
    in a migration and not here would have the walk read past its page in each part."""
    _, name = table.split(".")
    assert re.findall(r"index_granularity = (\d+)", ddl(name)) == [str(receipts.GRANULE_ROWS)]


_ROWS = (
    "INSERT INTO loom.{table} (ts, org, namespace, kind, item_key, operation, actor)"
    " SELECT toDateTime('2026-09-20 00:00:00') + intDiv(number, 2) * 86400 * 3, '{org}',"
    " ['n1', 'n2', 'r1', '{last}'][number % 4 + 1], 'memory', toString(number % 5),"
    " '{op}', 'ada@example.com' FROM numbers(60)"
)


def _local() -> LocalCH:
    """Receipts of two orgs every three days from late September, in both tables; the
    private one also holds a mirror's, which the ordinary one refuses. A receipt is in one
    table: the two hold different reads, so no id is in both."""
    rows = [
        _ROWS.format(table=table, org=org, last=last, op=op)
        for table, last, op in (
            ("read_receipts", "n3", "memory.get"),
            ("read_receipts_private", MIRROR, "knowledge.get"),
        )
        for org in (ORG, "other")
    ]
    return LocalCH(ddl("read_receipts"), ddl("read_receipts_private"), *rows)


def _position(row: dict[str, Any]) -> tuple[datetime, str]:
    return datetime.fromisoformat(row["ts"]).replace(tzinfo=UTC), row["receipt_id"]


@pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")
@pytest.mark.parametrize("scope", [SCOPE, PLATFORM], ids=["member", "platform"])
async def test_the_page_walk_and_the_export_walk_read_the_same_receipts(
    scope: ReadsScope,
) -> None:
    ch = _local()
    since, until = _at(2026, 9, 25), _at(2026, 12, 20)
    where, params = receipts.filter_where(actor=["ada@example.com"])
    walked: list[dict[str, Any]] = []
    before = None
    while True:
        page = await receipts.read_page(
            ORG, scope, where, params, since=since, until=until, before=before, limit=8, ch=ch
        )
        walked += page
        if len(page) < 8:
            break
        before = _position(page[-1])
    keys = [_position(r) for r in walked]
    assert keys == sorted(keys, reverse=True) and len(set(keys)) == len(keys)
    stamps = [k[0] for k in keys]
    assert all(since <= t < until for t in stamps)

    exported: list[dict[str, Any]] = []
    after = None
    while True:
        rows, after = await receipts.read_export_page(
            ORG, scope, where, params, since=since, until=until, after=after, limit=7, ch=ch
        )
        exported += rows
        if after is None:
            break
    assert sorted(_position(r) for r in exported) == sorted(keys)
    assert len(exported) == len(keys) > 8
    shown = {(r["store"], r["namespace"]) for r in walked}
    if scope.private:
        assert ("private", MIRROR) in shown and ("ordinary", "n3") in shown
        assert not {ns for _, ns in shown} & {"r1"}
    else:
        assert shown == {("ordinary", "n1")}


@pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")
async def test_a_page_runs_on_the_receipt_tables_with_every_filter() -> None:
    sql, params = receipts.filter_where(
        actor=["ada@example.com"],
        bot="desk",
        person=["ben@example.com"],
        source_id="s1",
        item=("memory", "1"),
        request_id="q1",
        run_id="r1",
    )
    rows = await receipts.read_page(
        ORG, PLATFORM, sql, params, since=_at(2026, 9, 1), until=_at(2026, 12, 1),
        before=None, limit=5, ch=_local(),
    )  # fmt: skip
    assert rows == []


@pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")
async def test_a_page_filtered_by_run_answers_only_that_runs_receipts() -> None:
    ch = LocalCH(
        ddl("read_receipts"),
        "INSERT INTO loom.read_receipts (ts, org, namespace, kind, item_key, operation, run_id)"
        " SELECT toDateTime('2026-11-01 00:00:00') + number * 3600, 'acme', 'n1', 'memory',"
        " toString(number), 'memory.get', ['r1', 'r2', ''][number % 3 + 1] FROM numbers(30)",
    )
    where, params = receipts.filter_where(run_id="r1")
    rows = await receipts.read_page(
        ORG, SCOPE, where, params, since=_at(2026, 10, 1), until=_at(2026, 12, 1),
        before=None, limit=50, ch=ch,
    )  # fmt: skip
    assert len(rows) == 10 and {r["run_id"] for r in rows} == {"r1"}


@pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")
@pytest.mark.parametrize(
    ("upper", "keyset", "bounds"),
    [
        (receipts.UPPER_SLICE, "", {"hi": _at(2026, 12, 1)}),
        (
            receipts.UPPER_NEXT,
            receipts.KEYSET,
            {"before_ts": _at(2026, 11, 20), "before_id": "7f00ab00-0000-0000-0000-000000000000"},
        ),
    ],
    ids=["first", "continuation"],
)
def test_each_branch_reads_its_wide_columns_only_for_the_rows_it_returns(
    upper: str, keyset: str, bounds: dict[str, Any]
) -> None:
    """Each store's branch sorts and limits itself, so ClickHouse reads the columns it
    neither filters nor sorts on for the rows it returns alone (`LazilyReadFromMergeTree`),
    filtered or not."""
    for where, params in (("", {}), receipts.filter_where(person=["ada@example.com"])):
        sql = receipts.page_sql(PLATFORM, where, upper=upper, keyset=keyset)
        bound = {**PLATFORM.params, **params, **bounds, "org": ORG, "lo": _at(2026, 9, 1)}
        plan = "\n".join(
            r["explain"] for r in run(_local().setup, f"EXPLAIN {sql}", bound | {"limit": 51})
        )
        assert plan.count("LazilyReadFromMergeTree") == 2, plan
        for lazily in re.findall(r"Lazily read columns: (.*)", plan):
            assert {"content_sha256", "item_key", "op_digest"} <= set(lazily.split(", ")), plan


def test_the_page_columns_name_each_column_once() -> None:
    names = [re.split(r"\s+AS\s+", c.strip())[-1] for c in receipts.PAGE_COLUMNS.split(",")]
    assert len(names) == len(set(names))
