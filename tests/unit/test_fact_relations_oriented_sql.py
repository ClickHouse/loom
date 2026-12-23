"""The statements a facts read over a registered relation reads with: a `facts.list`
whose relation has more than one stored form or an inverse (`oriented_list_sql`), a
`facts.related` in a namespace with inverse forms, and a closure hop that walks the
facts stored under the relation's inverse too."""

from __future__ import annotations

import itertools
import re
from typing import Any

import pytest

from server.memory.store import fact_relations
from server.memory.store.fact_graph import _traverse_hop_sql
from server.memory.store.fact_relations import (
    interval_sql,
    oriented_list_sql,
    oriented_statements,
    related_sql,
    related_statements,
    related_window_sql,
)
from server.memory.store.graph_support import WINDOW

WHERE = ["org = {org:String}", "namespace = {ns:String}", interval_sql(past=False)]
# The columns of `loom.entity_triples` a served value must not shadow below the outermost
# SELECT, where the support test reads the stored ones.
STORED_COLUMNS = ("subject", "relation", "object", "co_occur", "last_seen", "provenance")
ANCHORS: dict[str, list[str]] = {
    "pair": ["subj", "obj"],
    "side": ["subj"],
    "entity": ["ent"],
    "none": [],
}
# (supported, scan): unsupported, the exact read under the support test, its window.
READS = [(False, 0), (True, 0), (True, WINDOW)]


def _flat(sql: str) -> str:
    return re.sub(r"\s+", " ", sql).strip()


# An oriented page of a verb with an inverse of its own, ordered by `co_occur`.
PAGE: dict[str, Any] = {
    "backward": True,
    "symmetric": False,
    "min_co": False,
    "sort_by": "co_occur",
}


def _oriented(anchor: str = "side", **kw: Any) -> str:
    return _flat(oriented_list_sql(WHERE, ends=ANCHORS[anchor], **(PAGE | kw)))


@pytest.mark.parametrize(
    ("anchor", "read", "sort_by"),
    list(itertools.product(ANCHORS, READS, ("co_occur", "recency"))),
)
def test_each_oriented_page_reads_both_halves_and_serves_one_relation(
    anchor: str, read: tuple[bool, int], sort_by: str
) -> None:
    supported, scan = read
    sql = _oriented(anchor, supported=supported, scan=scan, sort_by=sort_by)
    assert sql.count("FROM loom.entity_triples") == 2
    assert "relation IN {fwd:Array(String)}" in sql and "relation IN {bwd:Array(String)}" in sql
    assert "{shown:String} AS relation" in sql
    assert sql.endswith(
        f"ORDER BY {fact_relations._LIST_ORDER[sort_by]}, subject, object LIMIT {{lim:UInt32}}"
    )
    assert ("key_list AS source_keys" in sql) is supported
    assert ("cut AS short" in sql) is bool(scan)
    if scan:
        assert "rn <= {lim:UInt32} * 4" in sql
        assert fact_relations._ORIENTED_RANK[sort_by] in sql


def _halves(anchor: str, *, symmetric: bool) -> tuple[str, str]:
    """The forward and backward halves of an oriented page anchored by `anchor`."""
    halves = fact_relations._oriented_halves(
        WHERE, ANCHORS[anchor], backward=True, symmetric=symmetric, extra=""
    )
    forward, backward = _flat(halves).split(" UNION ALL ")
    return forward, backward


@pytest.mark.parametrize("anchor", list(ANCHORS))
def test_the_backward_half_binds_each_end_on_the_other_side(anchor: str) -> None:
    forward, backward = _halves(anchor, symmetric=False)
    expected = {
        "pair": (
            ["subject IN {subj:Array(String)}", "object IN {obj:Array(String)}"],
            ["object IN {subj:Array(String)}", "subject IN {obj:Array(String)}"],
        ),
        "side": (["subject IN {subj:Array(String)}"], ["object IN {subj:Array(String)}"]),
        "entity": (
            ["(subject IN {ent:Array(String)} OR object IN {ent:Array(String)})"],
            ["(subject IN {ent:Array(String)} OR object IN {ent:Array(String)})"],
        ),
        "none": ([], []),
    }[anchor]
    for half, tests, swapped in ((forward, expected[0], 0), (backward, expected[1], 1)):
        assert all(test in half for test in tests)
        assert f"{swapped} AS swapped" in half
        # An unanchored read binds no end: each half reads its forms alone.
        assert ("IN {subj" in half or "IN {obj" in half or "IN {ent" in half) is bool(tests)
    # The halves of a verb with another inverse share no form: no row is left out.
    assert "NOT (" not in forward + backward


@pytest.mark.parametrize("anchor", ["pair", "side"])
def test_a_symmetric_backward_half_leaves_out_the_rows_the_forward_half_reads(
    anchor: str,
) -> None:
    # Fails when a verb that is its own inverse, whose forms are in both halves, serves a
    # row both read twice: `cy married_to cy` from `cy`.
    forward, backward = _halves(anchor, symmetric=True)
    forward_ends = {
        "pair": "subject IN {subj:Array(String)} AND object IN {obj:Array(String)}",
        "side": "subject IN {subj:Array(String)}",
    }[anchor]
    assert f"NOT (relation IN {{fwd:Array(String)}} AND {forward_ends})" in backward
    assert "NOT (" not in forward
    sql = _oriented(anchor, symmetric=True)
    assert sql.count("NOT (relation IN {fwd:Array(String)}") == 1


def test_a_relation_with_no_inverse_reads_one_half() -> None:
    sql = _oriented(backward=False)
    assert sql.count("FROM loom.entity_triples") == 1
    assert "UNION ALL" not in sql and "{bwd:Array(String)}" not in sql


@pytest.mark.parametrize("read", READS)
def test_min_co_occur_tests_the_merged_sum(read: tuple[bool, int]) -> None:
    supported, scan = read
    sql = _oriented(min_co=True, supported=supported, scan=scan)
    assert "total_co_occur >= {min_co:UInt32}" in sql
    assert "HAVING co_occur" not in sql
    assert ("WHERE total >= {min_co:UInt32}" in sql) is bool(scan)


@pytest.mark.parametrize("read", READS)
def test_no_served_value_shadows_a_stored_column_below_the_outermost_select(
    read: tuple[bool, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    # Fails when a merge level names a served value after a stored column: the support
    # test, or a level above that groups by it, would read the served value.
    supported, scan = read
    monkeypatch.setattr(
        fact_relations, "support_sql", lambda inner, columns, **_: f"WITH reached AS ({inner})"
    )
    halves = fact_relations._oriented_halves(
        WHERE,
        ["subj"],
        backward=True,
        symmetric=False,
        extra=fact_relations._tested(past=False)[0] if supported else "",
    )
    sql = oriented_list_sql(
        WHERE,
        ends=["subj"],
        **(PAGE | {"min_co": True}),
        supported=supported,
        scan=scan,
    )
    merged = _flat(sql.replace(halves, ""))
    for column in STORED_COLUMNS:
        assert len(re.findall(rf"\bAS {column}\b", merged)) <= 1, column
    outermost = merged[merged.rindex("SELECT d_subject AS subject") :]
    assert "FROM (" in outermost and "AS subject" in outermost


def test_the_window_and_exact_reads_are_the_supported_pages() -> None:
    for symmetric in (False, True):
        page = PAGE | {"symmetric": symmetric}
        first, second = oriented_statements(WHERE, ends=["subj"], past=True, **page)
        assert first == oriented_list_sql(
            WHERE, ends=["subj"], supported=True, past=True, scan=WINDOW, **page
        )
        assert second == oriented_list_sql(WHERE, ends=["subj"], supported=True, past=True, **page)


INV = "has(['own_by'], relation)"


def test_a_related_read_counts_a_relation_stored_under_an_inverse_on_the_other_side() -> None:
    plain = _flat(related_sql())
    inverse = _flat(related_sql(inverse=INV))
    assert "'object' AS side" in plain and "GROUP BY object UNION" in plain
    assert f"if({INV}, 'subject', 'object') AS side" in inverse
    assert f"if({INV}, 'object', 'subject') AS side" in inverse
    assert "GROUP BY object, side UNION" in inverse and inverse.count("GROUP BY subject, side") == 1
    supported = _flat(related_sql(supported=True, inverse=INV))
    assert f"if({INV}, 'subject', 'object') AS side" in supported


def test_a_windowed_related_read_places_an_inverse_relations_neighbour_on_the_other_side() -> None:
    window = _flat(related_window_sql(inverse=INV))
    assert f"if((subject IN {{ent:Array(String)}}) != ({INV}), 'object', 'subject') AS side" in (
        window
    )
    assert related_statements(past=False, inverse=INV) == (
        related_window_sql(past=False, inverse=INV),
        related_sql(supported=True, past=False, inverse=INV),
    )
    assert related_statements(past=False) == (
        related_window_sql(past=False),
        related_sql(supported=True, past=False),
    )


@pytest.mark.parametrize("closure", ["out", "in"])
def test_a_closure_hop_walks_the_inverse_forms_from_the_other_end(closure: str) -> None:
    sql = _flat(
        _traverse_hop_sql(
            typed=True,
            relation_predicate="AND relation IN {rels:Array(String)}",
            validity_predicate=f"AND {interval_sql(past=False)}",
            closure=closure,  # type: ignore[arg-type]
            inverse_predicate="AND relation IN {irels:Array(String)}",
        )
    )
    forward, backward = sql.split(" UNION ALL ", 1)
    other = "in" if closure == "out" else "out"
    assert f"'{closure}' AS direction" in forward and "{rels:Array(String)}" in forward
    assert f"'{other}' AS direction" in backward and "{irels:Array(String)}" in backward
    end = "object" if closure == "out" else "subject"
    assert f"AND {end} IN {{frontier:Array(String)}}" in backward
    alone = _flat(
        _traverse_hop_sql(
            typed=True,
            relation_predicate="AND relation IN {rels:Array(String)}",
            validity_predicate=f"AND {interval_sql(past=False)}",
            closure=closure,  # type: ignore[arg-type]
        )
    )
    assert "irels" not in alone and f"'{other}' AS direction" not in alone
