"""The erasure predicates and the `audit.reads` filters over the receipt stores are served
by their indexes: each person, user and actor term compares a lower-cased column with `IN`
of the bound spellings, or with `has` (`hasAny` for the audience entries) of an array built
from them, such as a person erasure's `has(SPEAKER_NAMES, lowerUTF8(actor))`: the forms the
`_lc` indexes on the lower-cased expressions skip granules for. The bot, source, request
and run filters compare the bare column, and an item filter is the ordinary table's sort
key and the private table's `item_key` index. Checked with the plan of a count over many
granules, in clickhouse-local with each table as schema.sql has it (a smaller granule, so a
few thousand rows span hundreds).

A defect these fail on: a term on the raw column, or one rewritten as `IN` of an array
built in the query (`lowerUTF8(actor) IN SPEAKER_NAMES`), which reads every granule of the
org, or a projection on a table whose erasure deletes are lightweight.
"""

from __future__ import annotations

import re
from datetime import datetime

import pytest

from server.erasure.store.predicates import (
    RECEIPT_READER,
    RECEIPT_READER_UP_TO,
    SPEAKER_RECEIPT_SQL,
)
from server.insights.store.receipts import filter_where
from tests.unit.clickhouse_local import CLICKHOUSE, ddl, run

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")

TABLES = ("read_receipts", "read_receipts_private")
READER_INDEXES = {
    "person_lc_bloom_idx",
    "actor_lc_bloom_idx",
    "user_id_lc_bloom_idx",
    "audience_lc_bloom_idx",
}


def _setup(table: str) -> list[str]:
    created = ddl(table).replace("index_granularity = 8192", "index_granularity = 64")
    return [
        created,
        f"INSERT INTO loom.{table} (ts, org, namespace, kind, item_key, operation, actor,"
        " user_id, person, audience, bot, source_id, request_id, run_id)"
        " SELECT toDateTime('2026-11-01 00:00:00') + number, 'acme', 'a', 'memory',"
        " toString(number), 'memory.search', concat('u', toString(number), '@acme.com'),"
        " concat('w', toString(number)), if(number % 997 = 0, 'unmapped:U1', ''),"
        " [concat('user:v', toString(number), '@acme.com')], concat('b', toString(number)),"
        " concat('s', toString(number)), concat('q', toString(number)),"
        " concat('r', toString(number)) FROM numbers(20000)",
    ]


def _plan(table: str, where: str, params: dict[str, object]) -> str:
    rows = run(
        _setup(table),
        f"EXPLAIN indexes = 1 SELECT count() FROM loom.{table} WHERE org = 'acme' AND {where}",
        params,
    )
    return "\n".join(r["explain"] for r in rows)


def _skips(plan: str) -> tuple[set[str], int, int]:
    """(the skip indexes the plan names, granules after them, granules of the part)."""
    names = set(re.findall(r"Name: (\w+)", plan))
    combined = plan.split("<Combined skip indexes>", 1)[1]
    kept, total = re.search(r"Granules: (\d+)/(\d+)", combined).groups()  # type: ignore[union-attr]
    return names, int(kept), int(total)


@pytest.mark.parametrize("table", TABLES)
@pytest.mark.parametrize(
    ("where", "params"),
    [
        (RECEIPT_READER, {"spellings": ["u5@acme.com"]}),
        (
            RECEIPT_READER_UP_TO,
            {"spellings": ["u5@acme.com"], "recorded_at": datetime(2100, 1, 1)},
        ),
    ],
)
def test_a_user_erasure_reads_only_the_granules_its_indexes_keep(
    table: str, where: str, params: dict[str, object]
) -> None:
    names, kept, total = _skips(_plan(table, where, params))
    assert READER_INDEXES <= names
    assert kept < total / 10


@pytest.mark.parametrize("table", TABLES)
def test_a_person_erasure_reads_only_the_granules_its_indexes_keep(table: str) -> None:
    names, kept, total = _skips(_plan(table, SPEAKER_RECEIPT_SQL, {"sp": ["unmapped:u1"]}))
    assert READER_INDEXES <= names
    assert kept < total / 5


@pytest.mark.parametrize("table", TABLES)
def test_no_receipt_table_carries_a_projection(table: str) -> None:
    [row] = run(
        [ddl(table)],
        f"SELECT create_table_query FROM system.tables WHERE database = 'loom' AND name = '{table}'",
    )
    assert "PROJECTION" not in row["create_table_query"]


@pytest.mark.parametrize("table", TABLES)
@pytest.mark.parametrize(
    ("filters", "indexes"),
    [
        ({"person": ["v5@acme.com"]}, READER_INDEXES),
        ({"actor": ["u5@acme.com"]}, {"actor_lc_bloom_idx"}),
        ({"bot": "b5"}, {"bot_bloom_idx"}),
        ({"source_id": "s5"}, {"source_id_bloom_idx"}),
        ({"request_id": "q5"}, {"request_id_bloom_idx"}),
        ({"run_id": "r5"}, {"run_id_bloom_idx"}),
    ],
    ids=["person", "actor", "bot", "source", "request", "run"],
)
def test_a_receipt_page_filter_reads_only_the_granules_its_index_keeps(
    table: str, filters: dict[str, object], indexes: set[str]
) -> None:
    where, params = filter_where(**filters)  # type: ignore[arg-type]
    plan = _plan(table, where.removeprefix(" AND "), params)
    assert indexes <= set(re.findall(r"Name: (\w+)", plan))
    assert _granules_read(plan) < _granules_of_part(plan) / 10


@pytest.mark.parametrize("table", TABLES)
def test_an_item_filter_reads_only_the_granules_of_the_item(table: str) -> None:
    """The ordinary table's sort key holds `(kind, item_key)`; the private one's puts `ts`
    before `item_key`, so its bloom index on `item_key` serves the filter."""
    where, params = filter_where(item=("memory", "5"))
    plan = _plan(table, where.removeprefix(" AND "), params)
    primary = plan.split("PrimaryKey", 1)[1].split("Skip", 1)[0]
    kept, total = map(int, re.search(r"Granules: (\d+)/(\d+)", primary).groups())  # type: ignore[union-attr]
    if table == "read_receipts":
        assert kept < total / 10
    else:
        assert kept == total
        assert "item_key_bloom_idx" in set(re.findall(r"Name: (\w+)", plan))
    assert _granules_read(plan) < _granules_of_part(plan) / 10


def _granules_read(plan: str) -> int:
    return int(re.search(r"Parts: \d+ \| Granules: (\d+)", plan).group(1))  # type: ignore[union-attr]


def _granules_of_part(plan: str) -> int:
    return max(int(n) for n in re.findall(r"Granules: \d+/(\d+)", plan))
