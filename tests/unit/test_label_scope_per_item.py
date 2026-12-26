"""How a read renders the rows whose label carries per-item entries (`label_scope`,
`per_item_scope.Rows`): `admitted` reads every readable one, `none` none, `own` only the
reader's own on a table that names its writer; past the id bound the subquery reads only
the sets that carry no items and the checked ones are bound beside it; a block's ceiling
bounds every read inside it; and `admits` keeps exactly the rows the statement keeps."""

from __future__ import annotations

import json
from typing import Any

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from server.core import label_scope
from server.core.label_scope import AdmitContext, LabelScope
from server.core.per_item_scope import Rows
from tests.unit import clickhouse_local

ORG = "acme"
PLAIN, ITEMS = 11, 12  # a set of entries alone, and one that carries items
SHADOW = "c~derived"


def _scope(
    ids: tuple[int, ...] = (PLAIN, ITEMS), per_item: tuple[int, ...] = (ITEMS,)
) -> LabelScope:
    return LabelScope(
        targets=("c",),
        shadows={SHADOW: ids},
        per_item={SHADOW: frozenset(per_item)},
        org=ORG,
        admit=AdmitContext(frozenset({"r1#0"})),
    )


def _render(scope: LabelScope, **kw: Any) -> tuple[str, dict[str, Any]]:
    params: dict[str, Any] = {}
    return label_scope.namespaces_sql(scope, params, **kw), params


def test_admitted_reads_every_readable_set() -> None:
    sql, params = _render(_scope())
    assert sql == (
        "(namespace = {ls_t0:String}"
        " OR (namespace = {ls_s0:String} AND label_set_id IN {ls_l0:Array(UInt64)}))"
    )
    assert params["ls_l0"] == [PLAIN, ITEMS]


def test_none_reads_no_set_that_carries_items() -> None:
    sql, params = _render(_scope(), per_item=Rows.NONE)
    assert params["ls_l0"] == [PLAIN]
    # A shadow whose readable sets all carry items is not read at all.
    sql, params = _render(_scope((ITEMS,)), per_item=Rows.NONE)
    assert sql == "(namespace = {ls_t0:String})" and "ls_s0" not in params
    assert label_scope.read_names(_scope((ITEMS,)), per_item=Rows.NONE) == ["c"]
    assert label_scope.read_names(_scope((ITEMS,))) == ["c", SHADOW]


def test_own_reads_the_readers_own_per_item_rows_by_actor() -> None:
    sql, params = _render(_scope(), per_item=Rows.OWN, own_actor="sa:x", table="loom.memory")
    assert sql == (
        "(namespace = {ls_t0:String} OR (namespace = {ls_s0:String}"
        " AND (label_set_id IN {ls_l0:Array(UInt64)}"
        " OR (label_set_id IN {ls_l0_k:Array(UInt64)} AND actor = {ls_o:String}))))"
    )
    assert (params["ls_l0"], params["ls_l0_k"], params["ls_o"]) == ([PLAIN], [ITEMS], "sa:x")
    # An own read binds its writer to its own per-item rows alone: no write's clause that
    # lets in every shadow row of that writer.
    assert "ls_w0" not in params


@pytest.mark.parametrize(
    "kw",
    [
        pytest.param({"own_actor": "", "table": "loom.memory"}, id="no writer"),
        pytest.param({"own_actor": "sa:x", "table": "loom.documents"}, id="no writer column"),
    ],
)
def test_own_without_a_writer_reads_as_none(kw: dict[str, Any]) -> None:
    assert _render(_scope(), per_item=Rows.OWN, **kw) == _render(_scope(), per_item=Rows.NONE)


def test_a_write_keeps_its_own_writer_clause_under_none() -> None:
    sql, params = _render(_scope(), per_item=Rows.NONE, own_actor="sa:x", table="loom.memory")
    assert params["ls_l0"] == [PLAIN] and params["ls_w0"] == SHADOW
    assert "(namespace = {ls_w0:String} AND actor = {ls_o:String})" in sql


def test_past_the_bound_the_subquery_reads_only_sets_without_items() -> None:
    plain = tuple(range(1, label_scope.SHADOW_IDS_BOUND_MAX + 2))
    sql, params = _render(_scope((*plain, ITEMS * 10_000), (ITEMS * 10_000,)))
    assert "AND removed = 0 AND item_set_id = 0 AND arrayAll(" in sql
    assert params["ls_l0_i"] == [ITEMS * 10_000]
    assert "label_set_id IN {ls_l0_i:Array(UInt64)}" in sql
    sql, params = _render(_scope((*plain, ITEMS * 10_000), (ITEMS * 10_000,)), per_item=Rows.NONE)
    assert "item_set_id = 0" in sql and "ls_l0_i" not in params


def test_a_ceiling_bounds_every_read_of_its_block() -> None:
    with label_scope.per_item_ceiling(Rows.NONE):
        assert _render(_scope()) == _render(_scope(), per_item=Rows.NONE)
        # A ceiling inside a stricter one never widens it.
        with label_scope.per_item_ceiling(Rows.ADMITTED):
            assert _render(_scope())[1]["ls_l0"] == [PLAIN]
    assert _render(_scope())[1]["ls_l0"] == [PLAIN, ITEMS]
    with label_scope.per_item_ceiling(Rows.OWN):
        _, params = _render(_scope(), own_actor="sa:x", table="loom.memory")
        assert (params["ls_l0"], params["ls_l0_k"]) == ([PLAIN], [ITEMS])
        # With no writer, `own` reads as `none`.
        assert _render(_scope())[1]["ls_l0"] == [PLAIN]


def test_postgres_renders_the_modes_as_clickhouse_does() -> None:
    args: list[Any] = []
    sql = label_scope.pg_namespaces(
        _scope(), label_scope.binder(args), per_item=Rows.OWN, own_actor="sa:x", table="loom.memory"
    )
    assert [PLAIN] in args and [ITEMS] in args and "sa:x" in args
    assert "row->>'actor' = $" in sql
    args = []
    label_scope.pg_namespaces(_scope(), label_scope.binder(args), per_item=Rows.NONE)
    assert [PLAIN] in args and [ITEMS] not in args


def test_without_shadows_drops_the_per_item_sets_too() -> None:
    assert label_scope.without_shadows(_scope()).per_item == {}


# The property: `admits` keeps exactly the rows the ClickHouse condition keeps, in every
# mode, for any writer.
_ROWS = st.lists(
    st.tuples(
        st.sampled_from(["c", "d", SHADOW, "d~derived"]),
        st.sampled_from([0, 5, 9, 13]),
        st.sampled_from(["sa:x", "sa:y"]),
    ),
    min_size=1,
    max_size=12,
)
_SETS = st.lists(st.sampled_from([5, 9, 13]), min_size=1, unique=True)
_SCOPES = st.builds(
    lambda targets, readable, items: LabelScope(
        targets=targets,
        shadows={f"{t}~derived": tuple(readable) for t in targets},
        per_item={f"{t}~derived": frozenset(items) & frozenset(readable) for t in targets},
    ),
    st.lists(st.sampled_from(["c", "d"]), min_size=1, unique=True).map(lambda t: tuple(sorted(t))),
    _SETS,
    st.frozensets(st.sampled_from([9, 13])),
)


@pytest.mark.skipif(clickhouse_local.CLICKHOUSE is None, reason="needs clickhouse-local")
@settings(max_examples=15, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(
    rows=_ROWS,
    scope=_SCOPES,
    mode=st.sampled_from(list(Rows)),
    writer=st.sampled_from(["", "sa:x"]),
    table=st.sampled_from(["loom.memory", "loom.documents"]),
)
def test_admits_keeps_the_rows_the_condition_keeps(
    rows: list[tuple[str, int, str]],
    scope: LabelScope,
    mode: Rows,
    writer: str,
    table: str,
) -> None:
    """Fails when `admits` and the statement disagree on a row in some mode: a keyed read
    and a scan of the same rows would answer differently."""
    kw: dict[str, Any] = {"per_item": mode, "own_actor": writer, "table": table}
    params: dict[str, Any] = {}
    condition = label_scope.namespaces_sql(scope, params, **kw)
    values = ", ".join(
        f"({i}, {json.dumps(ns)}, {label}, {json.dumps(actor)})".replace('"', "'")
        for i, (ns, label, actor) in enumerate(rows)
    )
    got = clickhouse_local.run(
        [
            "CREATE TABLE loom.t (i UInt32, namespace String, label_set_id UInt64,"
            " reach_removed Array(String), actor String) ENGINE = Memory",
            f"INSERT INTO loom.t (i, namespace, label_set_id, actor) VALUES {values}",
        ],
        f"SELECT i FROM loom.t WHERE {condition} ORDER BY i",
        params,
    )
    expected = [
        i
        for i, (ns, label, actor) in enumerate(rows)
        if label_scope.admits(
            {"namespace": ns, "label_set_id": label, "reach_removed": [], "actor": actor},
            scope,
            **kw,
        )
    ]
    assert [int(r["i"]) for r in got] == expected
