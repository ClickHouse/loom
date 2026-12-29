"""One hop from the documents a knowledge search returned."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest
from pydantic import ValidationError

from server.core.field_classes import Masking
from server.knowledge.api.models_anchors import ReplacedByOut
from server.knowledge.api.models_knowledge import KnowledgeSearchInput, KnowledgeSearchOutput
from server.knowledge.app import (
    field_masking,
    hit_documents,
    knowledge_search,
    link_graph,
    links_expand,
    permission_recheck,
    source_access,
)
from server.knowledge.domain import link_ranking
from server.knowledge.store import document_parses
from server.observability import degradations
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl
from tests.unit.test_links_expand import P, Q, R, _hit
from tests.unit.test_links_expand import world as world


def _input(**args: Any) -> KnowledgeSearchInput:
    return KnowledgeSearchInput(org="acme", namespace="pub", query="release", **args)


async def test_graph_is_opt_in(monkeypatch: pytest.MonkeyPatch) -> None:
    answer = KnowledgeSearchOutput(results=[_hit(P)], embedding_model="test")
    monkeypatch.setattr(knowledge_search, "_ordinary_search", AsyncMock(return_value=answer))
    result = await knowledge_search.handle_knowledge_search(_input())
    assert "link_score" not in result.results[0].model_dump()
    assert "link_alerts" not in result.results[0].model_dump()
    assert _input(link_graph=True).model_dump()["link_graph"] is True


@pytest.mark.parametrize("args", [{"order": "recent"}, {"known_as_of": "2026-01-01T00:00:00Z"}])
def test_no_graph_over_historical_or_date_ordered_results(args: dict[str, Any]) -> None:
    with pytest.raises(ValidationError, match="link_graph"):
        _input(link_graph=True, **args)


async def test_two_seeds_one_hop(monkeypatch: pytest.MonkeyPatch) -> None:
    """Use both real search renders. Only the ranking legs and storage are fixtures."""
    from server.knowledge.app.link_filters import LinkFilterTerms
    from server.knowledge.app.source_access import ReadPlan
    from tests.unit.test_knowledge_search_evidence import _chunk, _row, _search

    second, weak = "docs/second.md", "docs/weak.md"
    rows = [_row(uri, {}) for uri in (P, second, weak, Q, R)]
    ordinary = await _search(
        monkeypatch,
        rows,
        [_chunk(P), _chunk(second), _chunk(weak, matched=("meaning",))],
        dedupe=False,
    )
    monkeypatch.setattr(knowledge_search, "_ordinary_search", AsyncMock(return_value=ordinary))
    monkeypatch.setattr(source_access, "prepare", AsyncMock(return_value=ReadPlan("acme")))
    monkeypatch.setattr(links_expand, "fleet_at_cached", AsyncMock(return_value=False))
    monkeypatch.setattr(knowledge_search, "readable_namespaces", AsyncMock(return_value=["team"]))
    monkeypatch.setattr(
        knowledge_search, "_search_private_first", AsyncMock(return_value=[("team", [_chunk(Q)])])
    )
    legs = Mock()
    monkeypatch.setattr(knowledge_search, "_namespaces_search", legs.call)
    monkeypatch.setattr(field_masking, "masking_for", AsyncMock(return_value=Masking()))
    params = KnowledgeSearchInput(
        org="acme",
        namespace="team",
        namespace_scope="this",
        query="lamp",
        top_k=3,
        link_graph=True,
        dedupe=False,
    )
    params._links = LinkFilterTerms(unlinked=(("team", "skip"),))
    for private in ([], [("restricted", R, ""), ("", "skip", "")]):
        targets = {("team", uri): [("", Q, ""), ("", Q, ""), *private] for uri in (P, second)}
        targets[("team", Q)] = [("", R, "")]
        monkeypatch.setattr(document_parses, "link_targets", AsyncMock(return_value=targets))
        result = await knowledge_search.handle_knowledge_search(params)
        assert [h.source_uri for h in result.results] == [P, second, Q], degradations.current()
        assert result.results[-1].link_score == pytest.approx(1.25)
        assert result.results[-1].ranked_by == "link_graph"
        assert result.results[-1].ref
        assert all(h.linked is None and not h.link_alerts for h in result.results)
        sent = legs.call.call_args.args
        assert sent[0]._links.linked == (("team", Q),)
        assert sent[0].top_k == 1
        assert sent[2] == ordinary.query_vec == [1.0]
        assert params._links.linked is None
    assert legs.call.call_count == 2

    # Exclude runs in the neighbor search, before a candidate can take a slot.
    params.machine_authored = "exclude"
    monkeypatch.setattr(
        knowledge_search,
        "_search_private_first",
        AsyncMock(return_value=[("team", [_chunk(Q, author_kind="agent")])]),
    )
    result = await knowledge_search.handle_knowledge_search(params)
    assert [h.source_uri for h in result.results] == [P, second, weak]
    assert legs.call.call_count == 3


async def test_explicit_contradiction(
    monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> None:
    from server.identity.domain import relations

    w = request.getfixturevalue("world")
    w.doc(Q)
    w.doc(R)
    w.registries["pub"] = relations.index(
        (relations.RelationDef("contradicts", inverse="contradicts"),)
    )
    w.link(P, P, Q, relation="contradicts")
    w.link(P, P, R, relation="contradicts", authority="lead")
    hits = [_hit(P), _hit(Q), _hit(R)]
    for h in hits:
        h.ref = "ref-" + h.source_uri
    monkeypatch.setattr(link_graph, "_markdown", AsyncMock(return_value={}))
    out = await link_graph._expand(
        KnowledgeSearchInput(org="acme", namespace="pub", query="release", link_graph=True),
        KnowledgeSearchOutput(results=hits, embedding_model="test"),
    )
    assert len(out.results) == 3
    assert [a.model_dump() for a in out.results[0].link_alerts] == [
        {"relation": "contradicts", "ref": "ref-" + Q}
    ]
    assert not out.results[2].link_alerts
    assert not hits[0].link_alerts


def test_hubs_rank_lower_and_only_visible_documents_count() -> None:
    seed, second, hub, page, private = [("pub", i) for i in (P, Q, R, "single", "private")]
    edges = {seed: {hub: "references", page: "references"}, second: {hub: "references"}}
    neighbors = {hub: {seed, second, private}, page: {private}}
    ranked = link_ranking.rank([seed, seed, second], edges, neighbors)
    assert [n.document for n in ranked] == [page, hub]
    assert ranked[0].score == 1
    assert ranked[1].score == pytest.approx(1.25 / 2**0.5)
    assert ranked == link_ranking.rank([seed, second], edges, {hub: {seed, second}, page: set()})
    assert link_ranking.rank([second, seed], {seed: {page: "extends"}}, neighbors)[
        0
    ].score == pytest.approx(1.1 / 2**0.5)


@pytest.mark.parametrize(("count", "readable"), [(50, True), (51, True), (51, False)])
async def test_replacement_alert_across_seed_limit(
    monkeypatch: pytest.MonkeyPatch, count: int, readable: bool
) -> None:
    monkeypatch.setattr(link_graph.settings, "knowledge_links_traverse_max_seeds", 50)
    monkeypatch.setattr(links_expand, "fleet_at_cached", AsyncMock(return_value=False))
    hits = [_hit(Q), *(_hit(f"docs/{i}.md") for i in range(count - 2)), _hit(P)]
    for i, hit in enumerate(hits):
        hit.ref = f"ref-{i}"
        hit.lexical_score = 1
    hits[-1].replaced_by = ReplacedByOut(readable=readable, namespace="pub", source_uri=Q)
    page = KnowledgeSearchOutput(results=hits, embedding_model="test")
    answer = await link_graph._expand(_input(link_graph=True, top_k=count, dedupe=False), page)
    assert [a.model_dump() for a in answer.results[-1].link_alerts] == (
        [{"relation": "supersedes", "ref": "ref-0"}] if readable else []
    )


@pytest.mark.parametrize("readable", [True, False])
async def test_replacement_must_be_readable_and_served(
    monkeypatch: pytest.MonkeyPatch, readable: bool
) -> None:
    old, new = _hit(P), _hit(Q)
    old.replaced_by = ReplacedByOut(readable=readable, namespace="pub", source_uri=Q)
    new.ref = "new-ref"
    dest = ("pub", Q)
    monkeypatch.setattr(links_expand, "fleet_at_cached", AsyncMock(return_value=False))
    edges = await link_graph._edges(_input(), [old])
    kept, added = link_graph._place(1, [old], edges, {dest: new}, {dest: set()})
    link_graph._alerts(kept, edges)
    assert not kept[0].link_alerts and not added
    kept, added = link_graph._place(2, [old], edges, {dest: new}, {dest: set()})
    assert bool(added) == readable
    page = kept + added
    link_graph._alerts(page, edges)
    assert [a.model_dump() for a in page[0].link_alerts] == (
        [{"relation": "supersedes", "ref": "new-ref"}] if readable else []
    )
    assert not old.link_alerts


@pytest.mark.parametrize(
    "field,value",
    [
        ("lexical_score", 1.0),
        ("keys_matched", ["key"]),
        ("matched_by", ["literal"]),
        ("matched_by", ["words"]),
        ("glossary_name", "test"),
    ],
)
def test_graph_does_not_evict_direct_evidence(field: str, value: Any) -> None:
    a, b = ("pub", P), ("pub", Q)
    direct = [_hit(P), _hit(R).model_copy(update={field: value})]
    kept, added = link_graph._place(2, direct, {a: {b: "references"}}, {b: _hit(Q)}, {b: set()})
    assert kept == direct and not added


async def test_current_parse_only(monkeypatch: pytest.MonkeyPatch) -> None:
    from tests.unit.test_knowledge_search_evidence import _row

    hits = [_hit(P), _hit(Q), _hit(R), _hit("masked", ns="other")]
    for h in hits:
        h.revision = 2
    monkeypatch.setattr(
        field_masking,
        "masking_for",
        AsyncMock(return_value=Masking(hidden={"other": {"title": "secret"}})),
    )
    rows = AsyncMock(
        return_value=[
            _row(P, {}, namespace="pub"),
            _row(Q, {}, namespace="pub", revision=3),
            _row(R, {}, namespace="pub", hidden_json="[[0,5]]"),
        ]
    )
    monkeypatch.setattr(hit_documents, "page_rows", rows)
    targets = AsyncMock(return_value={("pub", P): [("", Q, "q.md"), ("team", R, "")]})
    monkeypatch.setattr(document_parses, "link_targets", targets)
    result = await link_graph._markdown("acme", hits)
    assert ("other", "masked") not in rows.call_args.args[1]
    assert targets.call_args.args[1] == {("pub", P): ("c" * 64, 3)}
    primary, fallback, other = ("pub", Q), ("pub", "q.md"), ("team", R)
    assert link_graph._resolve(result["pub", P], {primary, fallback, other}) == {primary, other}
    assert link_graph._resolve(result["pub", P], {fallback}) == {fallback}
    assert not result["pub", Q] and not result["pub", R]


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_only_live_current_parses_in_the_org_supply_links() -> None:
    ch = LocalCH(
        ddl("document_parses"),
        """INSERT INTO loom.document_parses
        (org, namespace, source_uri, doc_version, content_sha256, parse_version,
         tombstoned_at, version, md_links) VALUES
        ('acme', 'pub', 'a', 2, 'current', 4, NULL, 1, [('',1,'','','next','alt')]),
        ('other', 'pub', 'a', 2, 'current', 4, NULL, 1, [('',1,'','','private','')]),
        ('acme', 'pub', 'b', 2, 'old', 4, NULL, 1, [('',1,'','','stale','')]),
        ('acme', 'pub', 'c', 1, '', 4, NULL, 1, []),
        ('acme', 'pub', 'd', 2, '', 4, NULL, 1, [('',1,'','team','plan','')]),
        ('acme', 'pub', 'e', 2, 'current', 3, NULL, 1, []),
        ('acme', 'pub', 'f', 2, 'current', 4, NULL, 1, [('',1,'','','gone','')]),
        ('acme', 'pub', 'f', 3, '', 4, now(), 2, [])""",
    )
    found = await document_parses.link_targets(
        "acme", {("pub", u): ("current", 2) for u in "abcdef"}, links_since=4, ch=ch
    )
    assert found == {("pub", "a"): [("", "next", "alt")], ("pub", "d"): [("team", "plan", "")]}


async def test_revoked_item_is_not_a_neighbor(monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace

    a, b = ("pub", P), ("pub", Q)
    hit = _hit(Q)
    hit.ref = "revoked"
    checked = SimpleNamespace(
        output=KnowledgeSearchOutput(results=[hit], embedding_model="test"), discard=Mock()
    )
    out = KnowledgeSearchOutput(results=[_hit(P)], embedding_model="test")
    monkeypatch.setattr(permission_recheck, "revoked", lambda auth: {b})
    monkeypatch.setattr(link_graph, "_edges", AsyncMock(return_value={a: {b: "contradicts"}}))
    monkeypatch.setattr(link_graph, "_markdown", AsyncMock(return_value={}))
    monkeypatch.setattr(link_graph, "_search_neighbors", AsyncMock(return_value=checked))
    result = await link_graph._expand(_input(), out)
    assert result.results == out.results
    checked.discard.assert_called_once()


async def test_timeout_keeps_the_original_page(monkeypatch: pytest.MonkeyPatch) -> None:
    out = KnowledgeSearchOutput(results=[_hit(P)], embedding_model="test")
    monkeypatch.setattr(link_graph, "_edges", AsyncMock(side_effect=TimeoutError))
    degradations.begin()
    assert await link_graph.expand(_input(), out) is out
    assert any("link_graph_unavailable" in note for note in degradations.current())


async def test_cut_does_not_leave_an_alert_for_an_absent_document() -> None:
    from server.knowledge.api.models_knowledge import LinkAlert
    from tests.unit.test_links_expand import _fit, _size

    source, target = _hit(P), _hit(Q)
    target.ref = "new-ref"
    target.content = "text " * 600
    source.link_alerts = [LinkAlert(relation="supersedes", ref=target.ref)]
    body = KnowledgeSearchOutput(results=[source, target], embedding_model="test").model_dump(
        mode="json"
    )
    short = await _fit(body, _size(body) - 1600, args={"link_graph": True})
    assert len(short["results"]) == 1
    assert "link_alerts" not in short["results"][0]
    assert body["results"][0]["link_alerts"]


async def test_no_neighbor_query_when_every_slot_is_protected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    a, b = ("pub", P), ("pub", Q)
    first, second = _hit(P), _hit(Q)
    second.lexical_score = 1
    second.ref = "new-ref"
    out = KnowledgeSearchOutput(results=[first, second], embedding_model="test")
    out._query_vec = [1.0]
    monkeypatch.setattr(
        link_graph,
        "_edges",
        AsyncMock(return_value={a: {b: "supersedes", ("pub", R): "references"}}),
    )
    search = AsyncMock(return_value=None)
    monkeypatch.setattr(link_graph, "_search_neighbors", search)
    answer = await link_graph._expand(_input(top_k=2), out)
    assert answer.results[0].link_alerts[0].ref == "new-ref"
    search.assert_not_awaited()


@pytest.mark.parametrize("original_last", [True, False])
def test_a_neighbor_preserves_both_ends_of_a_replacement_beyond_the_seeds(
    original_last: bool,
) -> None:
    old, new = _hit(P), _hit(Q)
    old.replaced_by = ReplacedByOut(readable=True, namespace="pub", source_uri=Q)
    new.ref = "new-ref"
    pair = [new, old] if original_last else [old, new]
    seed, target = ("pub", R), ("pub", "linked.md")
    edges = {seed: {target: "references"}}
    hits = [_hit(R), _hit("spare.md"), *pair]
    kept, added = link_graph._place(4, hits, edges, {target: _hit("linked.md")}, {target: set()})
    assert kept == [hits[0], *pair]
    assert [h.source_uri for h in added] == ["linked.md"]
    original = kept.index(old)
    link_graph._alerts(kept, edges)
    assert [a.ref for a in kept[original].link_alerts] == ["new-ref"]


def test_an_extra_chunk_can_make_room_without_losing_its_seed() -> None:
    a, b = ("pub", P), ("pub", Q)
    first, second = _hit(P), _hit(P)
    second.chunk_idx = 1
    kept, added = link_graph._place(
        2, [first, second], {a: {b: "references"}}, {b: _hit(Q)}, {b: set()}
    )
    assert kept == [first]
    assert [h.source_uri for h in added] == [Q]


def test_machine_authored_neighbor_cannot_evict_a_persons_passage() -> None:
    a, b = ("pub", P), ("pub", Q)
    candidate = _hit(Q)
    candidate.author_kind = "agent"
    direct = [_hit(P), _hit(R)]
    kept, added = link_graph._place(2, direct, {a: {b: "references"}}, {b: candidate}, {b: set()})
    assert kept == direct and not added
    kept, added = link_graph._place(
        2, direct, {a: {b: "references"}}, {b: candidate}, {b: set()}, machine_authored="include"
    )
    assert kept == direct[:1] and added[0].source_uri == Q


async def test_unrelated_relation_does_not_consume_the_typed_link_limit(
    monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> None:
    from server.identity.domain import relations
    from server.settings import settings

    w = request.getfixturevalue("world")
    w.registries["pub"] = relations.index(
        (
            relations.RelationDef("blocks"),
            relations.RelationDef("contradicts", inverse="contradicts"),
        )
    )
    monkeypatch.setattr(settings, "knowledge_links_expand_max", 1)
    w.doc("docs/a.md")
    w.doc(Q)
    w.link(P, P, "docs/a.md", relation="blocks")
    w.link(P, P, Q, relation="contradicts")
    assert await link_graph._edges(_input(), [_hit(P)]) == {("pub", P): {("pub", Q): "contradicts"}}


async def test_failed_degree_read_discards_the_unused_pass(monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace

    a, b = ("pub", P), ("pub", Q)
    hit = _hit(Q)
    hit.ref = "neighbor"
    checked = SimpleNamespace(
        output=KnowledgeSearchOutput(results=[hit], embedding_model="test"), discard=Mock()
    )
    out = KnowledgeSearchOutput(results=[_hit(P)], embedding_model="test")
    monkeypatch.setattr(link_graph, "_edges", AsyncMock(return_value={a: {b: "contradicts"}}))
    monkeypatch.setattr(link_graph, "_search_neighbors", AsyncMock(return_value=checked))
    monkeypatch.setattr(link_graph, "_markdown", AsyncMock(side_effect=[{}, TimeoutError]))
    degradations.begin()
    assert await link_graph.expand(_input(), out) is out
    assert not out.results[0].link_alerts
    checked.discard.assert_called_once()


async def test_unrechecked_linked_passage_is_named_in_coverage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace

    from tests.unit.test_permission_recheck import _hit as mirrored

    first = _hit(P)
    other = mirrored(Q)
    out = KnowledgeSearchOutput(results=[first], embedding_model="test")
    out._coverage_notes.rechecked = 1
    checked = SimpleNamespace(
        output=KnowledgeSearchOutput(results=[other], embedding_model="test"), proofs=None
    )
    seed, target = link_graph.stored_at(first), link_graph.stored_at(other)
    monkeypatch.setattr(link_graph, "_edges", AsyncMock(return_value={seed: {target: "extends"}}))
    monkeypatch.setattr(link_graph, "_markdown", AsyncMock(side_effect=[{}, {target: []}]))
    monkeypatch.setattr(link_graph, "_search_neighbors", AsyncMock(return_value=checked))
    answer = await link_graph._expand(_input(recheck_permissions=1), out)
    refs = [hit.ref for hit in answer.results]
    assert refs == [first.ref, other.ref]
    notes = permission_recheck.served_notes(answer._coverage_notes, refs)
    assert notes.recheck_unavailable == [other.ref]


@pytest.mark.parametrize("shared", ["neither", "link", "text"])
async def test_replacement_folds_before_displacing_another_hit(
    monkeypatch: pytest.MonkeyPatch, shared: str
) -> None:
    from types import SimpleNamespace

    old, new, other = _hit(P), _hit(Q), _hit(R)
    old.ref, new.ref, other.ref = "old", "new", "other"
    old.lexical_score = 1
    old.ranked_by = "fusion"
    if shared == "text":
        new.content = old.content
    if shared == "link":
        old.source_link = new.source_link = "https://example.org/plan"
    out = KnowledgeSearchOutput(results=[old, other], embedding_model="test")
    checked = SimpleNamespace(
        output=KnowledgeSearchOutput(results=[new], embedding_model="test"),
        proofs=None,
        discard=Mock(),
    )
    seed, target = ("pub", P), ("pub", Q)
    row = {"namespace": "pub", "source_uri": Q, "target_namespace": "pub", "target_uri": P}
    monkeypatch.setattr(
        link_graph, "_edges", AsyncMock(return_value={seed: {target: "supersedes"}})
    )
    monkeypatch.setattr(link_graph, "_markdown", AsyncMock(side_effect=[{}, {target: []}]))
    monkeypatch.setattr(link_graph, "_search_neighbors", AsyncMock(return_value=checked))
    monkeypatch.setattr(link_graph.links_read, "replaces_naming", AsyncMock(return_value=[row]))
    answer = await link_graph._expand(_input(top_k=2, dedupe=True), out)
    assert [hit.ref for hit in answer.results] == ["new", "other"]
    assert [a.ref for a in answer.results[0].alternates] == ["old"]
    assert answer.results[0].ranked_by == "link_graph"
    assert answer.results[0].link_score == 1.5
    assert not old.alternates


@pytest.mark.parametrize(("count", "fallback"), [(99, ""), (100, ""), (99, "0.md")])
@pytest.mark.parametrize("relation", ["supersedes", "contradicts"])
async def test_linked_alert_beyond_semantic_page(
    monkeypatch: pytest.MonkeyPatch, count: int, relation: str, fallback: str
) -> None:
    from server.knowledge.app.source_access import ReadPlan
    from tests.unit.test_knowledge_search_evidence import _chunk, _row, _search

    # The typed link points to the least similar passage.
    nearby = [f"docs/{i}.md" for i in range(count)]
    rows = [_row(uri, {}) for uri in [P, *nearby, Q, fallback] if uri]
    ordinary = await _search(monkeypatch, rows, [_chunk(P)], dedupe=False)
    monkeypatch.setattr(link_graph.settings, "search_top_k_max", 100)
    monkeypatch.setattr(source_access, "prepare", AsyncMock(return_value=ReadPlan("acme")))
    monkeypatch.setattr(knowledge_search, "readable_namespaces", AsyncMock(return_value=["team"]))
    monkeypatch.setattr(field_masking, "masking_for", AsyncMock(return_value=Masking()))
    seed, target = ("team", P), ("team", Q)
    monkeypatch.setattr(link_graph, "_edges", AsyncMock(return_value={seed: {target: relation}}))
    links = {seed: [("", uri, "") for uri in nearby]}
    links[seed][0] = ("", nearby[0], fallback)
    monkeypatch.setattr(document_parses, "link_targets", AsyncMock(return_value=links))

    async def ranked(asked: KnowledgeSearchInput, *args: Any, **kwargs: Any) -> Any:
        assert asked._links and asked._links.linked
        assert asked.top_k == 100
        # The first link's fallback must not displace another link.
        if fallback:
            assert ("team", nearby[-1]) in asked._links.linked
        chunks = [
            _chunk(uri, score=0.01 if uri == Q else 0.8, matched=("meaning",))
            for _, uri in asked._links.linked
        ]
        return [("team", chunks)]

    monkeypatch.setattr(knowledge_search, "_search_private_first", ranked)
    params = KnowledgeSearchInput(
        org="acme",
        namespace="team",
        namespace_scope="this",
        query="lamp",
        top_k=2,
        link_graph=True,
        dedupe=False,
    )
    degradations.begin()
    answer = await link_graph._expand(params, ordinary)
    assert [h.source_uri for h in answer.results] == [P, Q], degradations.current()
    assert answer.results[0].link_alerts[0].relation == relation
    assert answer.results[0].link_alerts[0].ref == answer.results[1].ref
    assert any("link_graph_cut" in n for n in degradations.current()) == (
        count == 100 or bool(fallback)
    )


def test_markdown_candidates_try_one_address_per_link_before_fallbacks() -> None:
    primary, fallback, other = ("pub", Q), ("pub", "q.md"), ("pub", R)
    links: dict[link_ranking.Document, list[link_graph.Addresses]] = {
        ("pub", P): [(primary, fallback), (other,)]
    }
    candidates = link_graph._markdown_candidates
    targets = {primary, fallback, other}
    assert list(candidates(links, targets, set())) == [primary, other, fallback]
    assert list(candidates(links, {fallback, other}, set())) == [fallback, other]
    assert list(candidates(links, {fallback, other}, {primary})) == [other]
