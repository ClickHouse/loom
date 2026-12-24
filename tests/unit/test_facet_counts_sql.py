"""A search's facet counts as statements (`document_facets.counts`, `facet_reads.count_set`)
and as answers (`facet_counts.fold_counts`, `item_key_sql`). A defect these fail on: a count
set that binds the query's vector or page size, so a ranking input could move a count; a
count set without the copy-freshness term or the label condition, or a counts, presence or
facets dataset statement that reads the chunks outside them; a facet arm and an item arm
that read different count sets; a mirror copy counted apart from
its home's item; `other_count` or `missing` derived from the listed values instead of the
field's totals; a counted field with no value dropped from the answer; and a hidden
field's values counted apart, or a masking parameter bound when nothing is masked."""

from __future__ import annotations

from typing import Any

import pytest

from server.core import label_scope
from server.knowledge.api.models_query import KnowledgeQueryInput
from server.knowledge.app import copy_freshness, facet_reads
from server.knowledge.app.search import HybridSearchQuery
from server.knowledge.domain.docset import DocSetFilter, FacetPredicate
from server.knowledge.domain.facet_counts import DeclaredField, fold_counts, item_key_sql
from server.knowledge.domain.facet_query import resolve_facets
from server.knowledge.store import document_facets
from server.knowledge.store import facet_query as facet_query_store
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


async def test_a_masked_field_counts_under_masked_by_where_each_row_is_stored() -> None:
    ch = RecordingCH().on("FROM loom.document_facets", [])
    pairs = [("acl-x", "customer"), ("eng", "customer")]
    for masked in ((), pairs):
        await document_facets.counts(
            ["hidden = 0"], {}, fields=["customer"], values=7, mirrors=False, masked=masked, ch=ch
        )
    plain, hidden = ch.statements("FROM loom.document_facets")
    assert "masked" not in plain.sql and "masked" not in plain.params
    assert (
        "SELECT field, if((namespace, field) IN {masked:Array(Tuple(String, String))}, "
        "'masked', value) AS value, uniqExactState("
    ) in hidden.sql
    assert hidden.params["masked"] == pairs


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


async def test_every_facet_statement_reads_the_chunks_under_the_withhold_and_label_terms(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The count set holds the copy-freshness term and the label condition of a search's
    scope (`search._where`), and the counts, the presence read and a facets dataset's
    statement read `loom.chunks` only under all of its terms: a copy of a source past the
    bound, or a row the reader's labels leave out, reaches no count."""
    ch = RecordingCH(strict=False).install(monkeypatch)
    label = "label_admits(namespace, {ls_test:Array(String)})"

    async def labelled(params: dict[str, Any], *, org: str, targets: Any, **_: Any) -> str:
        params["ls_test"] = list(targets)
        return label

    async def withheld(org: str, namespaces: Any, **_: Any) -> copy_freshness.Withheld:
        return copy_freshness.Withheld(pairs=frozenset({("eng", "s" * 36)}))

    monkeypatch.setattr(label_scope, "where", labelled)
    monkeypatch.setattr(copy_freshness, "withheld", withheld)
    cs = await facet_reads.count_set(_query(), None)
    held = [t for t in cs.where if "{wh_pairs:Array(Tuple(String, String))}" in t]
    assert label in cs.where and len(held) == 1 and held[0].startswith("NOT (")
    assert cs.params["wh_pairs"] == [("eng", "s" * 36)]
    await document_facets.counts(cs.where, cs.params, fields=["component"], values=5, mirrors=False)
    await document_facets.presence(
        cs.where, cs.params, columns=[("component", "keyword")], mirrors=False
    )
    body = {
        "org": "acme",
        "namespace": "eng",
        "datasets": [{"kind": "facets", "fields": ["component"]}],
        "aggregates": [{"fn": "count", "name": "items"}],
    }
    plan = resolve_facets(
        KnowledgeQueryInput.model_validate(body).model_dump(exclude={"org", "namespace"}),
        {"component": DeclaredField(frozenset({"keyword"}))},
    )
    sql, _ = facet_query_store.compile_facet_plan(plan, cs.where, cs.params, mirrors=False)
    csw = f"FROM loom.chunks WHERE {' AND '.join(cs.where)}"
    statements = [s.sql for s in ch.statements("FROM loom.document_facets")] + [sql]
    assert len(statements) == 3
    for statement in statements:
        assert statement.count("FROM loom.chunks") == statement.count(csw) == 2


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
