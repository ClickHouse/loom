"""The weighted reciprocal-rank fusion of a document search's legs: under the default
weights and k it ranks every pool exactly as the fusion of fixed weights did, and a
search that prefers nothing serves that order; a leg's weight and the fusion's k scale
its terms as set."""

from __future__ import annotations

import dataclasses
import math
import random
from typing import Any

import pytest

from server.core.evidence import hit_ref
from server.knowledge.app import search, search_legs
from server.knowledge.app.search import ChunkHit, fuse_rrf, fused_order, key_of
from server.knowledge.domain.lifecycle import LifecycleMap
from server.knowledge.store import source_candidates
from server.settings import settings
from tests.unit.fusion_fake import DEFAULT_WEIGHTS
from tests.unit.test_knowledge_search_evidence import _row, _search


def _fixed_fusion(
    semantic: list[ChunkHit],
    lexical: list[ChunkHit],
    *,
    top_k: int,
    w_lex: float = 1.0,
    keyed: list[ChunkHit] | None = None,
    literal: list[ChunkHit] | None = None,
) -> list[ChunkHit]:
    """The fusion with every weight 1 but the lexical leg's and k = 60, as it ranked
    before its weights were settings: the oracle the default weights must reproduce."""
    keyed, literal = keyed or [], literal or []
    by_key: dict[source_candidates.VersionKey, ChunkHit] = {}
    for h in [*semantic, *lexical, *keyed, *literal]:
        key = key_of(h)
        prev = by_key.get(key)
        if prev is None:
            by_key[key] = h
        else:
            by_key[key] = dataclasses.replace(
                prev if h.unread else h,
                distance=min(prev.distance, h.distance),
                section_path=prev.section_path or h.section_path,
                lexical_score=max(prev.lexical_score, h.lexical_score),
                ingested_at=prev.ingested_at or h.ingested_at,
                keys_matched=prev.keys_matched or h.keys_matched,
            )

    def rank(leg: list[ChunkHit]) -> dict[source_candidates.VersionKey, int]:
        return {key_of(h): r + 1 for r, h in enumerate(leg)}

    sem_rank, lex_rank, key_rank, lit_rank = (
        rank(semantic),
        rank(lexical),
        rank(keyed),
        rank(literal),
    )
    fused: list[ChunkHit] = []
    for key, h in by_key.items():
        score = 0.0
        matched: list[str] = []
        if key in lit_rank:
            score += 1.0 / (60.0 + lit_rank[key])
            matched.append("literal")
        if key in sem_rank:
            score += 1.0 / (60.0 + sem_rank[key])
            matched.append("meaning")
        if key in lex_rank and h.lexical_score > 0:
            score += w_lex / (60.0 + lex_rank[key])
            matched.append("words")
        if key in key_rank:
            score += 1.0 / (60.0 + key_rank[key])
            matched.append("key")
        fused.append(dataclasses.replace(h, score=score, matched=tuple(matched)))
    fused.sort(key=fused_order)
    return fused[:top_k]


def _pool(
    rng: random.Random, uris: list[str], *, lexical: bool = False, as_read: bool = False
) -> list[ChunkHit]:
    """A leg's pool: a random sample of `uris`, some chunks in two versions, a lexical
    hit sometimes with no score of its own, and sometimes unread; with `as_read`, every
    lexical hit scored and read, as a page reaches its render (`LegPools.read`)."""
    out = []
    for uri in rng.sample(uris, rng.randint(0, len(uris))):
        unread = lexical and not as_read and rng.random() < 0.2
        scores = (1.5, 3.0) if as_read else (0.0, 1.5, 3.0)
        out.append(
            ChunkHit(
                "team",
                uri,
                rng.randint(0, 2),
                "" if unread else f"text of {uri}",
                [],
                math.inf if unread else round(rng.random(), 2),
                doc_version=rng.choice((1, 2)),
                lexical_score=rng.choice(scores) if lexical else 0.0,
                unread=unread,
            )
        )
    return out


def _view(hits: list[ChunkHit]) -> list[tuple[object, ...]]:
    return [(*key_of(h), h.score, h.matched, h.distance, h.lexical_score) for h in hits]


@pytest.mark.parametrize("seed", range(200))
def test_the_default_weights_rank_every_pool_as_the_fixed_fusion_did(seed: int) -> None:
    """Fails when the default weights and k move a hit, change a score by any bit, or
    change what matched it, on any mix of legs."""
    rng = random.Random(seed)
    uris = [f"doc-{i}.md" for i in range(12)]
    semantic, lexical = _pool(rng, uris), _pool(rng, uris, lexical=True)
    keyed = _pool(rng, uris) if rng.random() < 0.5 else []
    literal = _pool(rng, uris) if rng.random() < 0.3 else None
    w_lex = rng.choice((1.0, 0.5, 0.25))
    pools: dict[source_candidates.Leg, list[ChunkHit]] = {
        "semantic": semantic,
        "lexical": lexical,
        "keys": keyed,
    }
    if literal is not None:
        pools["literal"] = literal
    weights = {**DEFAULT_WEIGHTS, "lexical": DEFAULT_WEIGHTS["lexical"] * w_lex}
    top_k = rng.randint(1, 40)
    want = _fixed_fusion(semantic, lexical, top_k=top_k, w_lex=w_lex, keyed=keyed, literal=literal)
    assert _view(fuse_rrf(pools, top_k=top_k, weights=weights, k=60.0)) == _view(want)


@pytest.mark.parametrize("lifecycle", ["include", "exclude_archived"])
@pytest.mark.parametrize("seed", range(20))
async def test_a_search_that_prefers_nothing_serves_the_fixed_fusions_order(
    monkeypatch: pytest.MonkeyPatch, seed: int, lifecycle: str
) -> None:
    """Fails when the render of a fused page under the default fusion, with no
    preference, no literal pass, no dedupe and no copies, serves another order than the
    fixed fusion ranked: the reads of the head, the lifecycle option, the reranker's
    place and the cut keep it."""
    rng = random.Random(seed)
    uris = [f"doc-{i}.md" for i in range(12)]
    semantic, lexical = _pool(rng, uris), _pool(rng, uris, lexical=True, as_read=True)
    keyed = _pool(rng, uris) if rng.random() < 0.5 else []
    pools: dict[source_candidates.Leg, list[ChunkHit]] = {
        "semantic": semantic,
        "lexical": lexical,
        "keys": keyed,
    }
    page = fuse_rrf(pools, top_k=sum(map(len, pools.values())), weights=DEFAULT_WEIGHTS, k=60.0)
    out = await _search(
        monkeypatch,
        [_row(uri, {}) for uri in uris],
        page,
        lifecycles=LifecycleMap(),
        prefer=[],
        literal="off",
        dedupe=False,
        collapse_sections=False,
        lifecycle=lifecycle,
    )
    want = _fixed_fusion(semantic, lexical, top_k=20, keyed=keyed)
    assert out.applied == []
    assert [h.ref for h in out.results] == [
        hit_ref(h.namespace, h.source_uri, h.chunk_idx, h.doc_version) for h in want
    ]


def test_the_merged_row_does_not_depend_on_the_order_of_the_pools() -> None:
    """Fails when a chunk two legs return is served with another leg's row as the caller
    orders its pools otherwise."""
    sem = ChunkHit("acme", "a.md", 0, "a", ["semantic"], 0.2)
    keyed = ChunkHit("acme", "a.md", 0, "a", ["keys"], 0.3, keys_matched=("K-1",))
    forward = fuse_rrf({"semantic": [sem], "keys": [keyed]}, top_k=5, weights=DEFAULT_WEIGHTS, k=60)
    backward = fuse_rrf(
        {"keys": [keyed], "semantic": [sem]}, top_k=5, weights=DEFAULT_WEIGHTS, k=60
    )
    assert forward == backward
    assert forward[0].matched == ("meaning", "key")


def test_a_legs_weight_scales_its_term() -> None:
    """Fails when a weight of 2 on the lexical leg does not double its term, or touches
    another leg's."""
    sem = [ChunkHit("acme", "a.md", 0, "a", [], 0.1), ChunkHit("acme", "b.md", 0, "b", [], 0.2)]
    lex = [ChunkHit("acme", "b.md", 0, "b", [], 0.2, lexical_score=2.0)]
    pools: dict[source_candidates.Leg, list[ChunkHit]] = {"semantic": sem, "lexical": lex}
    base = {
        h.source_uri: h.score for h in fuse_rrf(pools, top_k=5, weights=DEFAULT_WEIGHTS, k=60.0)
    }
    doubled = {**DEFAULT_WEIGHTS, "lexical": 2.0}
    scored = {h.source_uri: h.score for h in fuse_rrf(pools, top_k=5, weights=doubled, k=60.0)}
    assert scored["a.md"] == base["a.md"] == 1 / 61
    assert math.isclose(scored["b.md"] - 1 / 62, 2 * (base["b.md"] - 1 / 62))


def test_every_fused_hit_keeps_its_distance_from_the_query() -> None:
    """Fails when a hit of the rewrite leg, ranked by the rewrite's vector, is served with
    that vector's distance over its distance from the query, whether another leg found it
    too or the rewrite leg alone did."""
    asked = ChunkHit("acme", "a.md", 0, "a", [], 0.4)
    rewritten = [
        dataclasses.replace(asked, distance=0.1, query_distance=0.4),
        ChunkHit("acme", "r.md", 0, "r", [], 0.05, query_distance=0.3),
    ]
    pools: dict[source_candidates.Leg, list[ChunkHit]] = {"semantic": [asked], "rewrite": rewritten}
    by = {h.source_uri: h for h in fuse_rrf(pools, top_k=5, weights=DEFAULT_WEIGHTS, k=60.0)}
    assert by["a.md"].distance == 0.4 and by["a.md"].matched == ("meaning",)
    assert by["a.md"].score == 1 / 61 + 1 / 61
    assert by["r.md"].distance == 0.3 and by["r.md"].score == 1 / 62
    assert by["r.md"].query_distance is None


def test_k_is_read_from_the_settings_at_each_search(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when the fusion's k or a leg's weight is captured once rather than read when
    a search starts, or the request's `lexical_weight` stops scaling the lexical leg."""
    monkeypatch.setattr(settings, "search_fusion_rrf_k", 10)
    monkeypatch.setattr(settings, "search_fusion_weights", '{"keys": 0.5}')
    weights, k = search_legs.read_fusion(0.5)
    assert k == 10.0
    assert weights == {**DEFAULT_WEIGHTS, "keys": 0.5, "lexical": 0.5}
    sem = [ChunkHit("acme", "a.md", 0, "a", [], 0.1)]
    (hit,) = search.fuse_rrf({"semantic": sem}, top_k=1, weights=weights, k=k)
    assert hit.score == 1 / 11


@pytest.mark.parametrize(("sent", "lexical"), [({}, 0.5), ({"lexical_weight": 1.0}, 1.0)])
async def test_a_search_fuses_its_lexical_leg_by_the_request_s_weight(
    monkeypatch: pytest.MonkeyPatch, sent: dict[str, Any], lexical: float
) -> None:
    """Fails when `knowledge.search` leaves its measured default of 0.5, or stops fusing
    the BM25 leg by the request's `lexical_weight`: the hit both legs rank first scores
    1/61 from the vector leg and the weight over 61 from the BM25 leg."""
    sem = [ChunkHit("team", "a.md", 0, "a", [], 0.1), ChunkHit("team", "b.md", 0, "b", [], 0.2)]
    lex = [dataclasses.replace(sem[0], lexical_score=2.0)]

    async def legs(
        query: search.HybridSearchQuery, mode: str, *, fusion: search_legs.Fusion, **_k: object
    ) -> search_legs.LegPools:
        assert mode == "hybrid"
        pools: dict[source_candidates.Leg, list[ChunkHit]] = {"semantic": sem, "lexical": lex}
        return search_legs.LegPools(query, pools, query.top_k, fusion)

    monkeypatch.setattr(search_legs, "collect", legs)
    rows = [_row("a.md", {}), _row("b.md", {})]
    out = await _search(monkeypatch, rows, None, search_mode="hybrid", **sent)
    scores = {hit.source_uri: hit.score for hit in out.results}
    assert scores == {"a.md": pytest.approx((1 + lexical) / 61), "b.md": 1 / 62}
