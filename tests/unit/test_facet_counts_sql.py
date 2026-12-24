"""A search's facet counts as statements (`document_facets.counts`, `facet_reads.count_set`)
and as answers (`facet_counts.fold_counts`, `item_key_sql`). A defect these fail on: a count
set that binds the query's vector or page size, so a ranking input could move a count; a
facet arm and an item arm that read different count sets; a mirror copy counted apart from
its home's item; `other_count` or `missing` derived from the listed values instead of the
field's totals; and a counted field with no value dropped from the answer."""

from __future__ import annotations

from typing import Any

import pytest

from server.knowledge.app import facet_reads
from server.knowledge.app.search import HybridSearchQuery
from server.knowledge.domain.docset import DocSetFilter, FacetPredicate
from server.knowledge.domain.facet_counts import fold_counts, item_key_sql
from server.knowledge.store import document_facets
from tests.unit.ch_fake import RecordingCH


def _query(**over: Any) -> HybridSearchQuery:
    fields: dict[str, Any] = {
        "org": "acme",
        "namespaces": ("eng", "ops"),
        "embedding_model": "fake-ngram-1024",
        "query_vec": [],
        "top_k": 1,
        "docset": DocSetFilter(facets=(FacetPredicate("component", values=("A",)),)),
    }
    return HybridSearchQuery(**(fields | over))


async def test_the_counts_statement_reads_one_count_set_twice() -> None:
    ch = RecordingCH().on("FROM loom.document_facets", [])
    where = ["org = {org:String}", "namespace IN {nss:Array(String)}", "hidden = 0"]
    params = {"org": "acme", "nss": ["eng"]}
    await document_facets.counts(
        where, params, fields=["component"], values=7, mirrors=False, ch=ch
    )
    (st,) = ch.statements("FROM loom.document_facets")
    csw = " AND ".join(where)
    # The facet arm keeps the count set's items; the item arm counts them.
    assert st.sql.count(f"FROM loom.chunks WHERE {csw}") == 2
    assert st.sql.count("FROM loom.document_facets FINAL") == 1
    assert "uniqExactMerge(st) OVER (PARTITION BY field)" in st.sql
    assert "LIMIT {values:UInt32} BY field" in st.sql
    assert st.params == {"org": "acme", "nss": ["eng"], "fields": ["component"], "values": 7}


def test_a_mirror_copy_counts_under_its_homes_address() -> None:
    assert item_key_sql(mirrors=False) == "(namespace, source_uri)"
    keyed = item_key_sql(mirrors=True)
    for bound in (
        "{mirrors:Array(String)}",
        "{home_from:Array(String)}",
        "{home_to:Array(String)}",
    ):
        assert bound in keyed
    # The address less `#` and its 36-character source id.
    assert "substring(source_uri, 1, length(source_uri) - 37)" in keyed


async def test_the_count_set_binds_no_ranking_input(monkeypatch: pytest.MonkeyPatch) -> None:
    RecordingCH(strict=False).install(monkeypatch)
    got = await facet_reads.count_set(_query(query_vec=[0.5, 0.5], top_k=40), None)
    assert "q" not in got.params and "top_k" not in got.params
    assert got.params["nss"] == ["eng", "ops"]
    assert got.params["fct0_v"] == ["A"]
    assert any("loom.document_facets" in term for term in got.where)
    assert (got.mirrors, got.partial) == ((), None)


def test_folding_lists_the_values_and_counts_the_rest_from_the_totals() -> None:
    rows = [
        {"part": "v", "field": "component", "value": f"v{i:03d}", "n": 300 - i, "pairs": 0}
        for i in range(10)
    ]
    pairs = sum(300 - i for i in range(300))
    for r in rows:
        r.update(pairs=pairs, distinct_values=300, f=280)
    rows.append({"part": "t", "field": "", "value": "", "n": 290})
    folded = fold_counts(rows, ["component", "severity"])
    component = folded["component"]
    assert [v for v, _ in component.values] == [f"v{i:03d}" for i in range(10)]
    assert component.other_count == pairs - sum(300 - i for i in range(10))
    assert (component.distinct_values, component.missing) == (300, 10)
    # A counted field no item of the count set holds: every item is missing.
    assert folded["severity"] == ((), 0, 0, 290)


def test_folding_orders_ties_by_value() -> None:
    rows = [
        {"part": "v", "field": "c", "value": v, "n": 2, "pairs": 5, "distinct_values": 3, "f": 3}
        for v in ("B", "A")
    ]
    rows.append({"part": "t", "field": "", "value": "", "n": 4})
    assert fold_counts(rows, ["c"])["c"] == ((("A", 2), ("B", 2)), 1, 3, 1)
