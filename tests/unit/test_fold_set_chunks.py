"""memory.set chunks fold onto their parent fact before the window is cut.

A long memory.set value is also written as verbatim chunks so the chunk plane
can lift the parent fact. Served as rows of their own
(`chunk:memory.set:<key>:<n>`), those chunks would crowd a fact-only window
with chunk ids; folded, a chunk is a path to its fact, not a result.
"""

from __future__ import annotations

import asyncio
from dataclasses import replace
from types import SimpleNamespace
from typing import Any

import pytest

from server.memory.api.models_search import _MemorySearchHit
from server.memory.app.retrieval import SearchHit, fusion
from server.memory.app.retrieval import pool as S
from server.memory.app.retrieval.pool import (
    ChunkId,
    SetChunkRow,
    fold_set_chunks,
)
from server.memory.app.search.vector_legs import _stamp_row_fields
from server.memory.domain.probation import is_probationary
from server.memory.domain.search_types import hit_row_key, row_key_of


def _hit(
    key: str, score: float, source: str = "fact", *, parent: str = "", excerpt: str = ""
) -> SearchHit:
    return SearchHit(
        memory_key=key,
        memory_type="semantic",
        content_excerpt=excerpt or key,
        distance=1.0 - score,
        rank_score=score,
        source=source,
        parent_memory_key=parent,
        row_namespace="n",
    )


def _set_chunk(parent: str, idx: int, score: float, excerpt: str = "") -> SearchHit:
    chunk = _hit(
        f"chunk:memory.set:{parent}:{idx}",
        score,
        "chunk",
        parent=parent,
        excerpt=excerpt or f"passage {idx} of {parent}",
    )
    return replace(chunk, identity=("a", "u", "memory.set:" + parent), chunk_sha256="5" * 64)


def _promotions(hits: list[SearchHit]) -> dict[ChunkId, SetChunkRow]:
    promoted = SetChunkRow(("_shared", "-", "-"), 7, (), "asserted", False, "d" * 64, "semantic")
    return {cid: promoted for hit in hits if (cid := S._chunk_id(hit)) is not None}


def _fold_shared(hits: list[SearchHit]) -> list[SearchHit]:
    return fold_set_chunks(hits, _promotions(hits), shared=True)


def test_a_pool_without_set_chunks_is_returned_as_is() -> None:
    hits = [_hit("a", 0.9), _hit("chunk:sess-1:0", 0.8, "chunk"), _hit("b", 0.7)]
    assert _fold_shared(hits) is hits


def test_chunk_with_parent_in_pool_merges_and_lifts_the_parent() -> None:
    parent = _hit("lesson_a", 0.60, excerpt="head of the value")
    chunk = _set_chunk("lesson_a", 2, 0.85, excerpt="the matching passage")
    other = _hit("lesson_b", 0.70)
    out = _fold_shared([chunk, other, parent])
    assert [h.memory_key for h in out] == ["lesson_a", "lesson_b"]
    folded = out[0]
    assert folded.source == "fact"
    assert folded.rank_score == pytest.approx(0.85)  # the better score
    assert folded.content_excerpt == "the matching passage"  # the passage that matched
    assert folded.distance == pytest.approx(0.15)
    assert folded.score_components["folded_chunks"] == 1.0


def test_a_lower_scored_chunk_keeps_the_parents_excerpt_and_score() -> None:
    parent = _hit("lesson_a", 0.90, excerpt="head")
    chunk = _set_chunk("lesson_a", 0, 0.40, excerpt="tail passage")
    out = _fold_shared([parent, chunk])
    assert [h.memory_key for h in out] == ["lesson_a"]
    assert out[0].rank_score == pytest.approx(0.90)
    assert out[0].content_excerpt == "head"
    assert out[0].score_components["folded_chunks"] == 1.0


def test_chunk_without_parent_in_pool_becomes_the_parent_hit() -> None:
    chunk = _set_chunk("lesson_z", 3, 0.75, excerpt="only the tail matched")
    out = _fold_shared([_hit("lesson_b", 0.8), chunk])
    assert [h.memory_key for h in out] == ["lesson_b", "lesson_z"]
    z = out[1]
    assert z.source == "fact" and z.parent_memory_key == ""
    assert z.content_excerpt == "only the tail matched"
    assert z.rank_score == pytest.approx(0.75)
    assert z.score_components["folded_from_chunk"] == 3.0
    assert z.score_components["folded_chunks"] == 1.0


def test_several_chunks_of_one_absent_parent_collapse_to_one_row() -> None:
    out = _fold_shared(
        [
            _set_chunk("lesson_z", 0, 0.70),
            _set_chunk("lesson_z", 4, 0.80),
            _set_chunk("lesson_z", 1, 0.60),
        ]
    )
    assert [h.memory_key for h in out] == ["lesson_z"]
    assert out[0].rank_score == pytest.approx(0.80)
    assert out[0].content_excerpt == "passage 4 of lesson_z"
    assert out[0].score_components["folded_chunks"] == 3.0


def test_conversation_chunks_and_chunks_without_a_parent_pass_through() -> None:
    conv = _hit("chunk:sess-9:2", 0.9, "chunk")
    orphan = _hit("chunk:memory.set:lesson_q:0", 0.8, "chunk")  # no parent_memory_key
    out = _fold_shared([conv, orphan, _hit("lesson_a", 0.5)])
    assert [h.memory_key for h in out] == [
        "chunk:sess-9:2",
        "chunk:memory.set:lesson_q:0",
        "lesson_a",
    ]


def test_order_is_reestablished_by_the_shared_sort_key() -> None:
    out = _fold_shared(
        [_hit("lesson_b", 0.70), _set_chunk("lesson_a", 0, 0.95), _hit("lesson_c", 0.80)]
    )
    assert [h.memory_key for h in out] == ["lesson_a", "lesson_c", "lesson_b"]


def test_finish_pool_folds_before_the_chunk_cap_and_floor(monkeypatch: pytest.MonkeyPatch) -> None:
    """The fold runs before the chunk cap and floor: a fact-only namespace under the
    deployment floor sees no chunk ids at all."""
    from server.settings import settings

    async def no_backfill(ch, q, hits):
        return hits

    async def promotions(ch, q, hits, set_rows):
        return _promotions(hits)

    monkeypatch.setattr(S, "_recency_backfill", no_backfill)
    monkeypatch.setattr(S, "_set_chunk_rows", promotions)
    monkeypatch.setattr(settings, "memory_search_chunk_min_share", 0.4)
    # shared scope folds the chunks by key: the order of fold and cap is the subject
    q = SimpleNamespace(
        scope="shared", top_k=5, recency_intent=False, recency_pool_weight=0.0, chunk_max_share=None
    )
    pool = [_set_chunk(f"lesson_{i}", 0, 0.9 - i * 0.01) for i in range(4)]
    pool += [_hit(f"fact_{i}", 0.6 - i * 0.01) for i in range(6)]

    window = asyncio.run(S._finish_pool(None, list(pool), q))  # type: ignore[arg-type]
    assert [h.memory_key for h in window] == [
        "lesson_0",
        "lesson_1",
        "lesson_2",
        "lesson_3",
        "fact_0",
    ]
    assert all(h.source == "fact" for h in window)


def test_rrf_rewrap_keeps_the_parent_key() -> None:
    """The RRF branch re-scores every hit and must keep parent_memory_key."""
    from tests.unit.test_memory_search_service import _q

    chunk, fact = _set_chunk("lesson_a", 1, 0.5), _hit("lesson_b", 0.4)
    out = {h.memory_key: h for h in fusion._rerank_fact_pool([chunk, fact], _q(search_mode="rrf"))}
    assert (out[chunk.memory_key].source, out[chunk.memory_key].parent_memory_key) == (
        "chunk",
        "lesson_a",
    )
    assert (out["lesson_b"].source, out["lesson_b"].parent_memory_key) == ("fact", "")


def test_the_floor_keeps_a_folded_parents_seat_but_the_cap_does_not_count_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A folded parent is the passage match the precision floor protects, so
    the floor promotes it like the chunk it came from; the chunk-share cap
    limits verbatim chunk ROWS, and a folded parent is a fact row — a
    fact-only read keeps it."""
    from server.memory.app.retrieval.pool import cap_chunk_share, floor_chunk_share

    facts = [_hit(f"fact_{i}", 0.9 - i * 0.01) for i in range(6)]
    folded = _fold_shared([_set_chunk("lesson_z", 0, 0.30, excerpt="passage")])[0]
    assert folded.source == "fact" and folded.score_components["folded_chunks"] == 1.0
    pool = facts + [folded]  # folded parent ranks last on score
    window = floor_chunk_share(list(pool), 5, 0.4)[:5]
    assert "lesson_z" in [h.memory_key for h in window]  # promoted like a chunk
    capped = cap_chunk_share(list(pool), 5, 0.0)
    assert "lesson_z" in [h.memory_key for h in capped]  # never dropped as a chunk


def test_a_folded_row_is_rank_neutral_no_asserted_tiebreak() -> None:
    """The chunk never had the asserted-fact +0.03 tie-break; the row that
    inherits the chunk's score does not gain it either (with it every folded
    parent would leapfrog the relied-on facts just above it)."""
    from dataclasses import replace

    from server.memory.app.search.scoring import asserted_component

    converted = replace(_fold_shared([_set_chunk("lesson_z", 0, 0.7)])[0], source_class="asserted")
    assert converted.score_components["folded_lift"] == 1.0
    lifted = replace(
        _fold_shared([_hit("lesson_a", 0.5), _set_chunk("lesson_a", 1, 0.8)])[0],
        source_class="asserted",
    )
    assert lifted.score_components["folded_lift"] == 1.0
    kept = replace(
        _fold_shared([_hit("lesson_b", 0.9), _set_chunk("lesson_b", 1, 0.4)])[0],
        source_class="asserted",
    )
    assert "folded_lift" not in kept.score_components  # the parent's own score stood
    plain = replace(_hit("lesson_c", 0.6), source_class="asserted")
    n = asserted_component([converted, lifted, kept, plain])
    assert n == 2
    assert "asserted" not in converted.score_components
    assert "asserted" not in lifted.score_components
    assert kept.score_components["asserted"] == 1.0 and plain.score_components["asserted"] == 1.0


_SHA = "5" * 64  # a chunk row's own content_sha256


def _writer_chunk(user: str, excerpt: str = "") -> SearchHit:
    # a set chunk is written under `memory.set:<key>`, never its row's session
    return replace(
        _set_chunk("lesson_a", 0, 0.9, excerpt),
        identity=("a", user, "memory.set:lesson_a"),
        session_id="memory.set:lesson_a",
        chunk_sha256=_SHA,
    )


def test_a_chunk_folds_onto_the_row_it_was_cut_from() -> None:
    mine = replace(_hit("lesson_a", 0.5), identity=("a", "u1", "s1"))
    theirs = replace(_hit("lesson_a", 0.4), identity=("a", "u2", "s2"))
    rows = {
        ChunkId("a", "u2", "lesson_a", 0, _SHA, "n"): SetChunkRow(
            ("a", "u2", "s2"), 7, (), "", False
        )
    }
    out = fold_set_chunks([mine, theirs, _writer_chunk("u2")], rows)
    by_writer = {h.identity: h for h in out}
    assert len(out) == 2
    assert by_writer[("a", "u2", "s2")].rank_score == 0.9  # lifted by its own chunk
    assert by_writer[("a", "u1", "s1")].rank_score == 0.5


def test_a_chunk_of_a_newer_value_leaves_an_older_session_row_alone() -> None:
    # the chunks hold the writer's newest value (s2); only the s1 row is pooled
    older = replace(_hit("lesson_a", 0.5), identity=("a", "u", "s1"))
    rows = {
        ChunkId("a", "u", "lesson_a", 0, _SHA, "n"): SetChunkRow(("a", "u", "s2"), 7, (), "", False)
    }
    out = fold_set_chunks([older, _writer_chunk("u", "the s2 passage")], rows)
    by_session = {h.identity[2]: h for h in out}
    assert by_session["s1"].content_excerpt == "lesson_a"
    assert by_session["s2"].content_excerpt == "the s2 passage"
    assert (by_session["s2"].session_id, by_session["s2"].version) == ("s2", 7)


def test_a_hit_made_from_a_chunk_carries_its_rows_tags() -> None:
    rows = {
        ChunkId("a", "u", "lesson_a", 0, _SHA, "n"): SetChunkRow(
            ("a", "u", "s2"), 7, ("t",), "", False
        )
    }
    (hit,) = fold_set_chunks([_writer_chunk("u")], rows)
    assert hit.tags == ["t"]


def test_a_named_chunk_never_folds_onto_a_fact_that_names_no_row() -> None:
    bare = _hit("lesson_a", 0.5)  # a leg that read no identity
    rows = {
        ChunkId("a", "u", "lesson_a", 0, _SHA, "n"): SetChunkRow(("a", "u", "s2"), 7, (), "", False)
    }
    out = fold_set_chunks([bare, _writer_chunk("u")], rows)
    assert {h.identity for h in out} == {None, ("a", "u", "s2")}


def test_under_shared_scope_a_chunk_folds_onto_a_fact_of_its_key() -> None:
    shared = replace(_hit("lesson_a", 0.5), identity=("_shared", "-", "-"))
    (folded,) = _fold_shared([shared, _writer_chunk("u", "the passage")])
    assert (folded.identity, folded.content_excerpt) == (("_shared", "-", "-"), "the passage")


@pytest.mark.parametrize(
    ("fact", "chunk", "served"),
    [
        # Another writer's copied chunk lifted onto an asserted fact: its class goes with it.
        ("asserted", "imported", "imported"),
        ("asserted", "external", "external"),
        ("external", "imported", "imported"),
        ("imported", "external", "imported"),
        # A chunk of Loom's own text names '': the fact keeps the class it stores.
        ("asserted", "", "asserted"),
        ("extracted", "", "extracted"),
    ],
)
def test_a_lifted_passage_keeps_the_class_of_its_copied_text(
    fact: str, chunk: str, served: str
) -> None:
    """Under shared scope a chunk folds onto a fact of its key whoever wrote it, so a copied
    passage that out-scores the fact is served under the stricter class of the two, and a
    lower chunk, whose passage is not served, leaves the fact's class alone."""
    shared = replace(_hit("lesson_a", 0.5), identity=("_shared", "-", "-"), source_class=fact)
    lifted = replace(_writer_chunk("u", "the passage"), source_class=chunk)
    (folded,) = _fold_shared([shared, lifted])
    assert (folded.content_excerpt, folded.source_class) == ("the passage", served)
    (kept,) = _fold_shared([replace(shared, rank_score=0.95), lifted])
    assert (kept.content_excerpt, kept.source_class) == ("lesson_a", fact)


def _held(h: SearchHit) -> bool:
    """Whether memory.ask's probation holds `h` out, read from its wire hit."""
    wire = _MemorySearchHit(
        memory_key=h.memory_key,
        memory_type=h.memory_type,
        content_excerpt=h.content_excerpt,
        distance=h.distance,
        similarity=1.0 - h.distance,
        rank_score=h.rank_score,
        source_class=h.source_class,
        verified=h.verified,
    )
    return is_probationary(_stamp_row_fields(h, wire))


@pytest.mark.parametrize(("chunk", "repeats"), [("imported", False), ("external", True)])
def test_under_private_scope_a_lifted_passage_keeps_the_row_s_class_and_attestation(
    chunk: str, repeats: bool
) -> None:
    """Under private scope a chunk folds only onto the row whose current value cuts it
    (`_set_chunk_rows`), so its passage is that row's text: the row keeps its own class and
    attestation, where the chunk's are read over every writer's rows at the key."""
    row = replace(
        _hit("lesson_a", 0.5), identity=("a", "u", "s2"), source_class="asserted", verified=True
    )
    copied = replace(
        _writer_chunk("u", "the passage"), source_class=chunk, repeats_unattested_external=repeats
    )
    rows = {
        ChunkId("a", "u", "lesson_a", 0, _SHA, "n"): SetChunkRow(("a", "u", "s2"), 7, (), "", False)
    }
    (folded,) = fold_set_chunks([row, copied], rows)
    assert (folded.content_excerpt, folded.rank_score) == ("the passage", 0.9)
    assert (folded.source_class, folded.verified, folded.repeats_unattested_external) == (
        "asserted",
        True,
        None,
    )
    assert not _held(folded)


@pytest.mark.parametrize(
    ("fact", "verified", "chunk", "repeats", "held"),
    [
        # The chunk's key holds an `external` row nobody attested: held, whatever the fact's
        # attestation and whatever class the passage names.
        ("external", True, "external", True, True),
        ("asserted", True, "imported", True, True),
        # An unattested `external` fact that shows an imported passage names `imported`,
        # and is still held.
        ("external", False, "imported", False, True),
        ("external", False, "imported", True, True),
        # An attested `external` fact or key beside an imported row is kept.
        ("external", True, "imported", False, False),
        ("external", True, "external", False, False),
        ("asserted", False, "imported", False, False),
    ],
)
def test_a_lifted_copied_passage_is_held_when_it_or_its_fact_repeats_an_unattested_external_row(
    fact: str, verified: bool, chunk: str, repeats: bool, held: bool
) -> None:
    """Under shared scope the passage a copied chunk lifts onto a fact may be another
    writer's text, so the fact hit is held when the chunk's key holds an `external` row
    nobody attested, or the fact is one, whatever the stricter class of the two names."""
    shared = replace(
        _hit("lesson_a", 0.5),
        identity=("_shared", "-", "-"),
        source_class=fact,
        verified=verified,
    )
    copied = replace(
        _writer_chunk("u", "the passage"), source_class=chunk, repeats_unattested_external=repeats
    )
    (folded,) = _fold_shared([shared, copied])
    assert (folded.content_excerpt, folded.repeats_unattested_external) == ("the passage", held)
    assert _held(folded) is held


def test_a_passage_of_loom_s_own_text_or_a_lower_chunk_leaves_the_fact_to_its_own_class() -> None:
    """A passage of Loom's own text, or a chunk that does not out-score the fact, sets no
    flag: the fact is held as any memory row is, by its own class and attestation."""
    shared = replace(_hit("lesson_a", 0.5), identity=("_shared", "-", "-"), source_class="external")
    own = replace(_writer_chunk("u", "the passage"), source_class="")
    (folded,) = _fold_shared([shared, own])
    assert (folded.content_excerpt, folded.repeats_unattested_external) == ("the passage", None)
    assert _held(folded)
    copied = replace(own, source_class="imported", repeats_unattested_external=False)
    (kept,) = _fold_shared([replace(shared, rank_score=0.95, verified=True), copied])
    assert (kept.content_excerpt, kept.repeats_unattested_external) == ("lesson_a", None)
    assert not _held(kept)


@pytest.mark.parametrize(("chunk", "repeats"), [("imported", False), ("external", True)])
def test_under_shared_scope_a_copied_set_chunk_made_its_row_s_hit_keeps_its_class(
    chunk: str, repeats: bool
) -> None:
    """Under shared scope a copied set chunk that becomes its key's hit, no fact of its key
    being pooled, names the copied class of its text and whether that repeats an unattested
    `external` row."""
    copied = replace(
        _writer_chunk("u", "the passage"), source_class=chunk, repeats_unattested_external=repeats
    )
    (hit,) = _fold_shared([copied])
    assert (hit.memory_key, hit.source, hit.content_excerpt) == ("lesson_a", "fact", "the passage")
    assert (hit.source_class, hit.repeats_unattested_external) == (chunk, repeats)
    assert _held(hit) is repeats


@pytest.mark.parametrize(
    ("stored", "verified", "held"),
    [("asserted", False, False), ("external", True, False), ("external", False, True)],
)
@pytest.mark.parametrize("chunk", ["imported", "external"])
def test_under_private_scope_a_set_chunk_made_its_row_s_hit_takes_its_row_s_class(
    stored: str, verified: bool, held: bool, chunk: str
) -> None:
    """Under private scope a set chunk is cut from the caller's own current value
    (`_set_chunk_rows`), so the hit it becomes names that row's class and attestation, read
    with it, not the chunk's, read over every writer's rows at the key."""
    copied = replace(
        _writer_chunk("u", "the passage"), source_class=chunk, repeats_unattested_external=True
    )
    row = SetChunkRow(("a", "u", "s2"), 7, (), stored, verified)
    (hit,) = fold_set_chunks([copied], {ChunkId("a", "u", "lesson_a", 0, _SHA, "n"): row})
    assert (hit.memory_key, hit.source, hit.content_excerpt) == ("lesson_a", "fact", "the passage")
    assert (hit.source_class, hit.verified, hit.repeats_unattested_external) == (
        stored,
        verified,
        None,
    )
    assert _held(hit) is held


def test_a_chunk_no_row_is_named_for_is_dropped() -> None:
    # the read found no served row whose value cuts it, or the read failed
    pooled = replace(_hit("lesson_a", 0.5), identity=("a", "u", "s1"))
    assert fold_set_chunks([pooled, _writer_chunk("u", "a stale passage")], {}) == [pooled]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "state",
    [
        "live",
        "slash_session",
        "slash_agent",
        "long_key",
        "long_session",
        "other_namespace",
        "partial_key",
        "short_identity",
        "missing_entry",
        "renamed",
        "filtered",
        "other_source",
        "changed",
        "other_type",
        "retired",
    ],
)
async def test_only_a_passage_of_the_current_shared_copy_can_supply_a_result(
    monkeypatch: pytest.MonkeyPatch, state: str
) -> None:
    import json

    from server.core.hashing import sha256_value
    from server.memory.app.set_chunks import set_chunk_identities
    from server.memory.domain.search_types import SearchQuery

    key = "/".join(["section"] * 20) if state == "long_key" else "lesson_a"
    value = "Read the settlement schedule before issuing an invoice. " * 100
    index, sha = min(set_chunk_identities(value, "semantic", key))
    chunk = replace(_set_chunk(key, 0, 0.9), session_id="memory.set:" + key, chunk_sha256=sha)
    assert index == 0
    row = {
        "agent": "_shared",
        "user_id": "-",
        "session_id": "-",
        "memory_key": key,
        "version": 8,
        "tags": [],
        "memory_type": "semantic",
        "content_sha256": sha256_value(value),
        "source_class": "external",
        "verified": 0,
    }

    class Reader:
        async def query_all(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
            assert "loom.memory_embeddings" in sql
            assert params["scope"] == "shared" and params["set_rows"] == [("_shared", "-", key)]
            return [] if state == "filtered" else [row]

    async def copies(org, namespace, keys, *, ch):
        assert (org, namespace) == ("o", "n")
        if state == "filtered":
            assert not keys
            return {}
        assert keys == [key]
        if state == "retired":
            return {}
        source = "lesson_b" if state == "other_source" else key
        promoted_from = {
            "slash_session": ["o/n/a/u/run/7/lesson_a"],
            "slash_agent": ["o/n/bot/sub/u/s/lesson_a"],
            "long_session": ["o/n/a/u/" + "part/" * 24 + key],
            "other_namespace": ["o/ns/a/u/s/lesson_a"],
            "partial_key": ["o/n/a/u/s/another_lesson_a"],
            "short_identity": ["o/n/a/u/lesson_a"],
            "missing_entry": [],
        }.get(state, [f"o/n/a/u/s/{source}"])
        return {
            "alias" if state == "renamed" else key: {
                "memory_key": key,
                "promoted_from": promoted_from,
                "memory_type": "reflection" if state == "other_type" else "semantic",
                "value": json.dumps(value + ("Changed tail." if state == "changed" else "")),
                "version": 8,
            }
        }

    monkeypatch.setattr(S.shared_store, "live_copies", copies)
    q = SearchQuery(
        org="o",
        namespace="n",
        scope="shared",
        agent="a",
        embedding_model="m",
        query_vec=[0.1],
        top_k=5,
    )
    rows = await S._set_chunk_rows(Reader(), q, [chunk])
    folded = fold_set_chunks([chunk], rows, shared=True)
    if state not in {"live", "slash_session", "slash_agent", "long_key", "long_session"}:
        assert not rows and not folded
        return
    (hit,) = folded
    assert hit.identity == ("_shared", "-", "-") and hit.version == 8
    assert hit.content_sha256 == sha256_value(value) and hit.memory_type == "semantic"
    assert _held(hit) and not hit.verified
    stale = replace(_hit(key, 0.4), content_sha256="e" * 64)
    assert fold_set_chunks([stale, chunk], rows, shared=True) == [stale]


@pytest.mark.asyncio
async def test_a_failed_row_read_names_no_row_and_its_chunks_drop() -> None:
    from server.memory.app.retrieval.pool import _set_chunk_rows
    from server.memory.domain.search_types import SearchQuery

    class _Down:
        async def query_all(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
            raise RuntimeError("ClickHouse is unreachable")

    chunk = _writer_chunk("u", "a passage")
    q = SearchQuery(
        org="o",
        namespace="n",
        scope="private",
        agent="a",
        embedding_model="m",
        query_vec=[0.1],
        top_k=5,
    )
    rows = await _set_chunk_rows(_Down(), q, [chunk])
    assert rows == {}
    pooled = replace(_hit("lesson_a", 0.5), identity=("a", "u", "s1"))
    assert fold_set_chunks([pooled, chunk], rows) == [pooled]


def test_under_shared_scope_a_converted_chunk_names_the_promoted_row() -> None:
    # the chunk names its private writer; the hit made from it is the key's shared row
    chunk = replace(
        _set_chunk("lesson_z", 0, 0.7, "a passage"),
        identity=("a", "u", "memory.set:lesson_z"),
        session_id="memory.set:lesson_z",
    )
    (hit,) = _fold_shared([chunk])
    assert (hit.memory_key, hit.identity, hit.session_id) == (
        "lesson_z",
        ("_shared", "-", "-"),
        "-",
    )
    # so a later leg that reads that row (key-match, digest descent) finds it pooled
    promoted = {"agent": "_shared", "user_id": "-", "session_id": "-", "memory_key": "lesson_z"}
    assert hit_row_key(hit, "n") == row_key_of("n", promoted)
