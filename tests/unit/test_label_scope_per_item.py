"""How a read renders the rows whose label carries per-item entries (`label_scope`,
`per_item_scope.Rows`): `admitted` reads every readable one, `none` none, `own` only the
reader's own on a table that names its writer; a set a collection limit refuses is read
on the reader's own rows alone there, under any mode but `none`; past the id bound the
subquery reads only the sets that carry no items and the checked ones are bound beside it;
a block's ceiling bounds every read inside it; and `admits` keeps exactly the rows the
statement keeps."""

from __future__ import annotations

import json
from dataclasses import replace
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
    assert label_scope.without_shadows(_clamped()).own_only == {}


CLAMPED = 13  # a set whose items' lists admit the reader and a collection limit refuses


def _clamped(*plain: int) -> LabelScope:
    return LabelScope(
        targets=("c",),
        shadows={SHADOW: plain} if plain else {},
        org=ORG,
        own_only={SHADOW: frozenset({CLAMPED})},
        own_actor="sa:x",
    )


def test_a_set_a_limit_refuses_is_read_on_the_readers_own_rows_alone() -> None:
    """Fails when a read serves a row of such a set that the reader did not write, or
    leaves out one it wrote on a table that names its writer."""
    sql, params = _render(_clamped(PLAIN), table="loom.memory")
    assert sql == (
        "(namespace = {ls_t0:String} OR (namespace = {ls_s0:String}"
        " AND (label_set_id IN {ls_l0:Array(UInt64)}"
        " OR (label_set_id IN {ls_l0_k:Array(UInt64)} AND actor = {ls_o:String}))))"
    )
    assert (params["ls_l0"], params["ls_l0_k"], params["ls_o"]) == ([PLAIN], [CLAMPED], "sa:x")
    # No write's clause: the reader's writer reads its rows of that set alone.
    assert "ls_w0" not in params
    keys: dict[str, Any] = {}
    label_scope.key_sql(_clamped(), keys, table="loom.memory")
    assert keys["lk_n"] == ["c", SHADOW]
    assert label_scope.reads_shadows(_clamped(), ["c"], table="loom.memory") == [SHADOW]
    row = {"namespace": SHADOW, "label_set_id": CLAMPED, "reach_removed": []}
    assert label_scope.admits({**row, "actor": "sa:x"}, _clamped(), table="loom.memory")
    assert not label_scope.admits({**row, "actor": "sa:y"}, _clamped(), table="loom.memory")


@pytest.mark.parametrize(
    "kw",
    [
        pytest.param({}, id="no table"),
        pytest.param({"table": "loom.documents"}, id="no writer column"),
        pytest.param({"table": "loom.memory", "per_item": Rows.NONE}, id="none"),
    ],
)
def test_a_set_a_limit_refuses_is_read_by_no_other_statement(kw: dict[str, Any]) -> None:
    assert _render(_clamped(), **kw)[0] == "(namespace = {ls_t0:String})"
    keys: dict[str, Any] = {}
    label_scope.key_sql(_clamped(), keys, **kw)
    assert keys["lk_n"] == ["c"]
    assert label_scope.reads_shadows(_clamped(), ["c"], **kw) == []
    row = {"namespace": SHADOW, "label_set_id": CLAMPED, "reach_removed": [], "actor": "sa:x"}
    assert not label_scope.admits(row, _clamped(), **kw)


def test_the_writer_a_set_a_limit_refuses_binds_keys_the_scope() -> None:
    """Fails when two readers whose scopes differ only by the writer their own-row terms
    bind share a cached answer, or when such a set is not noted as one the request may
    have served."""
    clamped = _clamped(PLAIN)
    assert not clamped.plain and clamped.reads_labels
    assert replace(clamped, own_actor="sa:y").cache_key != clamped.cache_key
    assert clamped.readable_sets == {SHADOW: (PLAIN, CLAMPED)}


def test_postgres_reads_a_set_a_limit_refuses_on_the_readers_own_rows() -> None:
    args: list[Any] = []
    sql = label_scope.pg_namespaces(_clamped(), label_scope.binder(args), table="loom.memory")
    assert [CLAMPED] in args and "sa:x" in args and "row->>'actor' = $" in sql
    args = []
    label_scope.pg_namespaces(_clamped(), label_scope.binder(args))
    assert [CLAMPED] not in args and "sa:x" not in args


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


def _scope_of(
    targets: tuple[str, ...],
    readable: list[int],
    items: frozenset[int],
    clamped: frozenset[int],
    reader: str,
) -> LabelScope:
    """A scope reading `readable` in each target's shadow, of which `items` carry items,
    and the sets of `clamped` it does not read on `reader`'s own rows alone."""
    own_only = frozenset(clamped) - frozenset(readable)
    shadows = [f"{t}~derived" for t in targets]
    return LabelScope(
        targets=targets,
        shadows=dict.fromkeys(shadows, tuple(readable)),
        per_item=dict.fromkeys(shadows, frozenset(items) & frozenset(readable)),
        own_only=dict.fromkeys(shadows, own_only) if own_only else {},
        own_actor=reader if own_only else "",
    )


_SCOPES = st.builds(
    _scope_of,
    st.lists(st.sampled_from(["c", "d"]), min_size=1, unique=True).map(lambda t: tuple(sorted(t))),
    _SETS,
    st.frozensets(st.sampled_from([9, 13])),
    st.frozensets(st.sampled_from([5, 13])),
    st.sampled_from(["sa:x", "sa:y"]),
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
