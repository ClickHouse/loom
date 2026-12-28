"""The rows open publication requests let a holder read (`LabelScope.requested`): each by the
(memory id, label set, content hash) of the version it names, rendered only under `admitted`
and only on the live heads, bound as ClickHouse `Array(Tuple(UUID, UInt64, FixedString(64)))`
and as Postgres `unnest(uuid[], bigint[], text[])` over the signed ids the `bigint` column
stores."""

from __future__ import annotations

import re
import uuid
from typing import Any

import pytest

from server.core import label_scope
from server.core.label_scope import LabelScope, RequestedRow, Rows
from server.core.set_ids import pg_int64
from tests.unit import clickhouse_local

ROW = "0190f3b4-5d1c-7e2a-9b3c-4d5e6f708192"
OTHER = "0190f3b4-5d1c-7e2a-9b3c-4d5e6f708193"
# A label set id past the signed range, which Postgres stores signed.
SET = 2**63 + 5
SHA = "a" * 64
SHADOW = "t~derived"


def _scope(**more: Any) -> LabelScope:
    return LabelScope(
        targets=("t",),
        org="acme",
        requested={SHADOW: (RequestedRow(ROW, SET, SHA, "t"),)},
        **more,
    )


def test_the_clickhouse_term_binds_the_versions_as_tuples() -> None:
    params: dict[str, Any] = {}
    sql = label_scope.namespaces_sql(_scope(), params, table="loom.memory")
    (name,) = re.findall(
        r"\(memory_id, label_set_id, content_sha256\)"
        r" IN \{(\w+):Array\(Tuple\(UUID, UInt64, FixedString\(64\)\)\)\}",
        sql,
    )
    assert params[name] == [(ROW, SET, SHA)]


def test_the_postgres_term_binds_uuid_signed_bigint_and_text_arrays() -> None:
    args: list[Any] = []
    sql = label_scope.pg_namespaces(_scope(), label_scope.binder(args), row="", table="loom.memory")
    (ids, sets, shas) = re.findall(
        r"\(memory_id, label_set_id, content_sha256\) IN \(SELECT \* FROM"
        r" unnest\(\$(\d+)::uuid\[\], \$(\d+)::bigint\[\], \$(\d+)::text\[\]\)\)",
        sql,
    )[0]
    assert args[int(ids) - 1] == [uuid.UUID(ROW)]
    assert args[int(sets) - 1] == [pg_int64(SET)]
    assert args[int(shas) - 1] == [SHA]
    assert pg_int64(SET) < 0


def test_the_postgres_term_over_a_jsonb_head_compares_the_unsigned_id() -> None:
    args: list[Any] = []
    sql = label_scope.pg_namespaces(_scope(), label_scope.binder(args), table="loom.memory")
    assert "unnest(" in sql and "::uuid[]" in sql and "::numeric[]" in sql
    assert [uuid.UUID(ROW)] in args and [SET] in args and [SHA] in args


@pytest.mark.parametrize(
    "table", ["", "loom.memory_versions", "loom.memory_tags", "loom.label_sets"]
)
def test_a_table_other_than_the_live_heads_renders_no_requested_term(table: str) -> None:
    params: dict[str, Any] = {}
    args: list[Any] = []
    assert "memory_id" not in label_scope.namespaces_sql(_scope(), params, table=table)
    assert "memory_id" not in label_scope.pg_namespaces(
        _scope(), label_scope.binder(args), row="", table=table
    )
    assert not any(v == [(ROW, SET, SHA)] for v in params.values())


@pytest.mark.parametrize("mode", [Rows.NONE, Rows.OWN])
def test_a_read_that_leaves_per_item_rows_out_renders_no_requested_term(mode: Rows) -> None:
    params: dict[str, Any] = {}
    assert "memory_id" not in label_scope.namespaces_sql(
        _scope(), params, table="loom.memory", per_item=mode
    )
    with label_scope.per_item_ceiling(mode):
        assert "memory_id" not in label_scope.namespaces_sql(_scope(), {}, table="loom.memory")


def test_a_requested_row_is_admitted_only_at_its_version_on_the_live_heads() -> None:
    scope = _scope()
    row = {
        "namespace": SHADOW,
        "label_set_id": SET,
        "memory_id": ROW,
        "content_sha256": SHA.encode(),  # a FixedString read hands bytes
        "reach_removed": [],
    }
    assert label_scope.admits(row, scope, table="loom.memory")
    assert not label_scope.admits({**row, "label_set_id": SET + 1}, scope, table="loom.memory")
    assert not label_scope.admits({**row, "memory_id": OTHER}, scope, table="loom.memory")
    assert not label_scope.admits({**row, "content_sha256": "b" * 64}, scope, table="loom.memory")
    assert not label_scope.admits(row, scope, table="loom.memory_versions")
    assert not label_scope.admits(row, scope)


def test_the_scope_cache_key_moves_with_the_requested_versions() -> None:
    other = LabelScope(
        targets=("t",), org="acme", requested={SHADOW: (RequestedRow(ROW, SET, "b" * 64, "t"),)}
    )
    keys = {_scope().cache_key, other.cache_key, LabelScope(targets=("t",), org="acme").cache_key}
    assert len(keys) == 3


@pytest.mark.skipif(clickhouse_local.CLICKHOUSE is None, reason="needs clickhouse-local")
def test_clickhouse_reads_the_requested_version_alone() -> None:
    params: dict[str, Any] = {}
    condition = label_scope.namespaces_sql(_scope(), params, table="loom.memory")
    other = "b" * 64
    got = clickhouse_local.run(
        [
            "CREATE TABLE loom.t (i UInt32, namespace String, memory_id UUID,"
            " label_set_id UInt64, content_sha256 FixedString(64), reach_removed Array(String))"
            " ENGINE = Memory",
            f"INSERT INTO loom.t VALUES (1, '{SHADOW}', '{ROW}', {SET}, '{SHA}', []),"
            f" (2, '{SHADOW}', '{ROW}', {SET + 1}, '{SHA}', []),"
            f" (3, '{SHADOW}', '{OTHER}', {SET}, '{SHA}', []),"
            f" (4, 't', '{OTHER}', 0, '{SHA}', []),"
            f" (5, '{SHADOW}', '{ROW}', {SET}, '{other}', [])",
        ],
        f"SELECT i FROM loom.t WHERE {condition} ORDER BY i",
        params,
    )
    assert [int(r["i"]) for r in got] == [1, 4]
