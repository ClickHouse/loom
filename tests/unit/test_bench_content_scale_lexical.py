"""bench/content_scale_lexical.py, rung H2's lexical leg: the labelled set written among the
first namespace's text and dealt over the namespaces placed beside it on its shard, and the
questions whose relevant passage's namespace the cap on pair reads cut; a search's legs read
as it fuses them, a search that fuses with no completed leg or completes twice refused; the
exact BM25 top from the chunk versions holding a drawn term when its bound decides it, from
every posting when it does not; the cost pass's figures from each search's tagged
statements; each answer's nDCG@10; and the leg with the pair reads at their setting and at
0, a share no grant reaches recorded, a failed query, question or cost read counted or left
out, each question's figures kept and saved as they are measured, writing the section the
lexical gate reads. Fakes stand in for the services: no server and no spend."""

from __future__ import annotations

import json
import math
from types import SimpleNamespace
from typing import Any

import numpy as np
import pytest

from bench import content_scale_corpus as corpus
from bench import content_scale_gates as gates
from bench import content_scale_hosted as hosted
from bench import content_scale_lexical as lexical
from bench import content_scale_load as load
from server.core import bm25, ch, content_directory
from server.embedding import content as content_embedding
from server.knowledge.app import content_search
from server.knowledge.domain import content_search as search_domain
from server.knowledge.domain.content_postings import LexicalPlan, PairRead, Summed, TermRead
from server.knowledge.domain.content_seal import doc_address
from server.settings import settings
from server.settings.catalog import OP_SHAPE_BUDGETS_P99_MS
from tests.unit.embedder_tokens import TokenEmbedder, unit_vector
from tests.unit.test_bench_content_scale_gates import passing_model
from tests.unit.test_bench_content_scale_hosted import _content, _h2_run, _labelled_set


async def test_the_labelled_set_is_written_among_the_first_namespaces_text_and_dealt_beside(
    tmp_path, monkeypatch
) -> None:
    embedder = TokenEmbedder(limit=64, dim=8)
    monkeypatch.setattr(content_embedding, "content_embedder", lambda model: embedder)
    monkeypatch.setattr(content_embedding, "query_embedder", lambda model: embedder)
    written: list[tuple[str, list[corpus.Document]]] = []

    # Each passage written as a resumed load writes it: not again once a killed run wrote it.
    async def write_again(entry, docs, layout):
        assert layout is run.layouts[hosted.FIXED]
        written.append((entry.namespace, list(docs)))
        return load.Loaded(documents=len(docs), chunks=sum(len(d.texts) for d in docs))

    monkeypatch.setattr(load, "write_again", write_again)
    run = _h2_run(batch=2, embed_concurrency=2, labelled_questions=5)
    run.args.labelled = _labelled_set(tmp_path)
    beside: Any = [SimpleNamespace(namespace=f"lexical-{i}", ns_id=100 + i) for i in range(2)]

    found = await lexical.write_labelled(run, np.random.default_rng(0), beside)

    def docs_of(ns: str) -> list[corpus.Document]:
        return sorted((d for n, part in written if n == ns for d in part), key=lambda d: d.index)

    docs = docs_of(hosted.FIXED)
    # the empty passage is not written; each passage is a document past the corpus's
    assert [d.index - lexical.LABELLED_FROM for d in docs] == [0, 1, 3]
    assert [(d.texts, d.contexts) for d in docs] == [
        (("alpha beta gamma",), ("Alpha",)),
        (("delta epsilon",), ("",)),
        (("zeta eta theta",), ("",)),
    ]
    # each chunk embedded with its context, as a write embeds it
    want = unit_vector("Alpha\n\nalpha beta gamma", 8)
    assert np.allclose(docs[0].vectors[0], corpus.unit(np.asarray(want, dtype=np.float32)))
    # and each document, vectors and all, in one namespace beside it, dealt in turn
    assert {ns for ns, _ in written} == {hosted.FIXED, "lexical-0", "lexical-1"}
    assert docs_of("lexical-0") == [docs[0]]
    assert docs_of("lexical-1") == docs[1:]
    assert found.passages == {
        doc_address(d.uri)[:8]: p for d, p in zip(docs, ("p1", "p2", "p4"), strict=True)
    }
    # the namespaces holding each drawn question's relevant passage
    first = run.entries[hosted.FIXED].ns_id
    assert found.homes == {"p1": frozenset({first, 100}), "p4": frozenset({first, 101})}
    assert (found.holding("q1"), found.holding("q2")) == ({first, 100}, {first, 101})
    # the first namespace's rows alone are the ladder's
    assert run.rows[hosted.FIXED] == 3
    assert sum(run.group_rows[hosted.FIXED].values()) + run.wide_rows[hosted.FIXED] == 3
    # the questions with a relevant passage, each as a search embeds its text
    assert found.questions == {"q1": "question 1", "q2": "question 2"}
    assert found.qrels == {"q1": {"p1": 1}, "q2": {"p4": 1}}
    assert set(found.vectors) == {"question 1", "question 2"}

    run.args.labelled_questions = 1
    found = await lexical.write_labelled(run, np.random.default_rng(0), beside)
    assert len(found.questions) == 1 and set(found.questions) <= {"q1", "q2"}
    # only the drawn question's passage is kept a home
    assert set(found.homes) == {d for q in found.questions for d in found.qrels[q]}

    async def refusing(entry, docs, layout):
        return load.Loaded(documents=len(docs), refused=int(entry.namespace == "lexical-1"))

    monkeypatch.setattr(load, "write_again", refusing)
    with pytest.raises(RuntimeError, match="lexical-1: 1 passages refused"):
        await lexical.write_labelled(run, np.random.default_rng(0), beside)


@pytest.mark.parametrize(("pair_reads", "placed"), [(16, 9), (10, 6), (3, 2), (1, 1), (0, 1)])
async def test_one_more_than_half_the_pair_reads_a_statement_holds_are_placed_beside(
    monkeypatch, pair_reads: int, placed: int
) -> None:
    asked: list[tuple[int, list[str]]] = []

    async def place(shard, namespaces):
        asked.append((shard, list(namespaces)))
        return {ns: SimpleNamespace(namespace=ns) for ns in namespaces}

    monkeypatch.setattr(load, "place", place)
    monkeypatch.setattr(settings, "knowledge_content_lexical_pair_reads", pair_reads)

    beside = await lexical.placed_beside(_h2_run())

    names = [f"lexical-{i}" for i in range(placed)]
    assert asked == [(1, names)]  # the first namespace's shard
    assert [e.namespace for e in beside] == names


def _plan(idfs: dict[int, float], drawn: tuple[int, ...], avgdl: float = 4.0) -> LexicalPlan:
    return LexicalPlan(Summed(10, avgdl, idfs), tuple(TermRead(0, t) for t in drawn), (), {}, {})


def _legs(idfs: dict[int, float], drawn: tuple[int, ...]) -> lexical.Legs:
    """Legs with nothing fused, whose plan counted no average length."""
    return lexical.Legs([], [], 100, 60.0, {}, _plan(idfs, drawn, avgdl=0.0))


async def test_a_searchs_legs_are_read_as_it_fuses_them(monkeypatch) -> None:
    full = [bytes([k]) * 16 for k in (1, 2, 3)]
    plan = _plan({7: 1.5, 8: 0.5}, (7,))
    seen: list[Any] = []

    async def complete(org_id, hits, plan_, lost, until, synonyms=None):
        seen.append(hits)
        return ["completed"]

    async def search(org, namespaces, text, caller, *, limit, lexical_weight):
        assert (org, namespaces, limit) == (load.ORG, ["ns0", "ns9"], 10)
        assert await content_search._complete(1, ["hit"], plan, None, 0.0, None) == ["completed"]
        vector = [search_domain.Ranked(1, (0, full[0], 0, 0), 0.9, False, 0)]
        rows = [
            search_domain.Ranked(1, (0, full[1], 0, 0), 3.0, False, 0),
            search_domain.Ranked(1, (0, full[2], 0, 0), 2.0, False, 0),
        ]
        search_domain.fuse(vector, rows, depth=100, k=60.0, weights={"semantic": 1.0})
        return _content(("partial", "deadline") if text == "cut" else ("partial", "lexical_capped"))

    monkeypatch.setattr(content_search, "_complete", complete)
    monkeypatch.setattr(content_search, "search", search)

    legs = await lexical.lexical_legs(["ns0", "ns9"], frozenset(), "a b")

    assert seen == [["hit"]]
    assert [r.key for r in legs.vector] == [(0, full[0][:8], 0, 0)]
    assert [r.key for r in legs.lexical] == [(0, full[1][:8], 0, 0), (0, full[2][:8], 0, 0)]
    assert (legs.depth, legs.k, legs.weights) == (100, 60.0, {"semantic": 1.0})
    # the words' IDFs, the capped one's too, and the terms read
    assert (legs.idfs, legs.avgdl, legs.drawn) == ({7: 1.5, 8: 0.5}, 4.0, frozenset({7}))
    # outside the search, fusion is the search's own
    assert [f.key for f in legs.fused()][:1] == [(0, full[0][:8], 0, 0)]
    with pytest.raises(RuntimeError, match="lost a part: deadline"):
        await lexical.lexical_legs(["ns0", "ns9"], frozenset(), "cut")


@pytest.mark.parametrize("completions", [0, 2])
async def test_a_search_that_fuses_without_one_completed_leg_is_refused(
    monkeypatch, completions: int
) -> None:
    plan = _plan({7: 1.0}, (7,))

    async def complete(*args: Any) -> list[Any]:
        return []

    async def search(org, namespaces, text, caller, *, limit, lexical_weight):
        for _ in range(completions):
            await content_search._complete(1, [], plan, None, 0.0)
        search_domain.fuse([], [], depth=10, k=60.0, weights={})
        return _content()

    monkeypatch.setattr(content_search, "_complete", complete)
    monkeypatch.setattr(content_search, "search", search)

    match = "fused with no lexical leg" if completions == 0 else "completed its lexical leg twice"
    with pytest.raises(RuntimeError, match=match):
        await lexical.lexical_legs(["ns0"], frozenset(), "a b")


def _ranked(key: int, score: float) -> Any:
    return search_domain.Ranked(1, (0, key.to_bytes(8, "big"), 0, 0), score, False, 0)


def test_the_legs_top_orders_equal_scores_by_key_at_the_scores_digits() -> None:
    # the first two sum to one score in another order: at the last bit the first is higher
    rows = [_ranked(3, 2.0), _ranked(1, 2.0 - 1e-12), _ranked(2, 5.0), _ranked(4, 0.0)]

    assert lexical.top_keys(rows, 10) == [rows[2].key, rows[1].key, rows[0].key]
    assert lexical.top_keys(rows, 2) == [rows[2].key, rows[1].key]


class _Shard:
    """A search service that answers the exact top's statements from fixed rows: the drawn
    terms' read, the keyed read of every term and the full read."""

    def __init__(self, drawn: list[float], scored: list[float], every: list[float]) -> None:
        self.rows = {"drawn": drawn, "scored": scored, "every": every}
        self.sent: list[tuple[str, str, dict[str, Any]]] = []

    async def query_all(
        self, sql: str, params: dict[str, Any], *, settings: dict[str, Any]
    ) -> list[dict[str, Any]]:
        # the grouping of a common term's postings spills rather than fails
        assert settings == {"max_bytes_before_external_group_by": 1 << 28}
        kind = "scored" if "x_keys" in params else "drawn" if params["x_terms"] == [11] else "every"
        self.sent.append((kind, sql, params))
        return [
            {"ns_id": 4, "doc_key8": 2**63 + i, "content_version": 0, "chunk": 3, "score": s}
            for i, s in enumerate(self.rows[kind])
        ]


_ENTRY: Any = SimpleNamespace(org_id=9, ns_id=4, shard_ids=lambda: (6,))
# Term 11 drawn, term 12 capped: a chunk version holding 12 alone scores below 12's IDF
# times k1 + 1.
_LEGS = _legs({11: 2.0, 12: 0.25}, (11,))
_CAPPED = 0.25 * (bm25.K1 + 1)


async def test_the_exact_top_reads_the_chunks_holding_a_drawn_term_when_its_bound_decides() -> None:
    shard = _Shard(drawn=[7.0, 4.0, 0.5], scored=[7.5, 4.2, 0.7], every=[])

    found = await lexical.exact_lexical_top(shard, [_ENTRY], frozenset(), _LEGS, 2)

    key = (4, (2**63).to_bytes(8, "big"), 0, 3)
    assert found[0] == search_domain.Ranked(6, key, 7.5, False, 0)
    assert [r.score for r in found] == [7.5, 4.2]
    assert [kind for kind, _, _ in shard.sent] == ["drawn", "scored"]
    (_, sql, first), (_, _, keyed) = shard.sent
    assert "FROM postings" in sql and "pair_postings" not in sql
    assert "bitmapContains(_r0, group_index)" in sql and "access_principal_groups" in sql
    assert "round(sum(" in sql and f", {lexical.SCORE_DIGITS}) AS score" in sql
    # the drawn terms alone, as deep as many times the top
    assert (first["x_ns"], first["x_terms"], first["x_idfs"]) == ([4], [11], [2.0])
    assert first["x_depth"] == lexical.DRAWN_WIDTH * 2
    # then every term of the chunk versions read, each key as a posting holds it
    assert (keyed["x_terms"], keyed["x_idfs"]) == ([11, 12], [2.0, 0.25])
    assert keyed["x_keys"] == [(4, 2**63 + i, 0, 3) for i in range(3)]
    # no average length counted: 1, as completion scores
    assert keyed["x_avgdl"] == 1.0


async def test_the_exact_top_reads_every_posting_when_its_bound_does_not_decide() -> None:
    # the second score is not above what a chunk version holding the capped term alone
    # could score
    shard = _Shard(drawn=[7.0, 0.1], scored=[7.1, _CAPPED], every=[7.1, 0.6])

    found = await lexical.exact_lexical_top(shard, [_ENTRY], frozenset(), _LEGS, 2)

    assert [r.score for r in found] == [7.1, 0.6]
    assert [kind for kind, _, _ in shard.sent] == ["drawn", "scored", "every"]
    (_, sql, every) = shard.sent[-1]
    assert (every["x_terms"], every["x_depth"]) == ([11, 12], 2)
    assert "x_keys" not in every and "IN {x_keys" not in sql

    # a first read as long as it may be leaves chunk versions out: the bound adds the last
    # drawn weight read
    many = lexical.DRAWN_WIDTH * 2
    drawn = [9.0] * (many - 1) + [3.0]
    shard = _Shard(drawn=drawn, scored=[9.1, 3.0 + _CAPPED], every=[9.1, 3.2])
    found = await lexical.exact_lexical_top(shard, [_ENTRY], frozenset(), _LEGS, 2)
    assert [kind for kind, _, _ in shard.sent] == ["drawn", "scored", "every"]
    shard = _Shard(drawn=drawn, scored=[9.1, 3.0 + _CAPPED + 0.01], every=[])
    found = await lexical.exact_lexical_top(shard, [_ENTRY], frozenset(), _LEGS, 2)
    assert [kind for kind, _, _ in shard.sent] == ["drawn", "scored"]

    # fewer than the depth found while a capped term may score others: every posting
    shard = _Shard(drawn=[7.0], scored=[7.2], every=[7.2, 0.3])
    found = await lexical.exact_lexical_top(shard, [_ENTRY], frozenset(), _LEGS, 2)
    assert [r.score for r in found] == [7.2, 0.3]


async def test_the_exact_top_of_terms_drawn_or_capped_alone() -> None:
    # no capped term: the chunk versions holding a drawn term are every one that scores
    drawn_only = _legs({11: 2.0}, (11,))
    shard = _Shard(drawn=[2.0], scored=[2.0], every=[])
    found = await lexical.exact_lexical_top(shard, [_ENTRY], frozenset(), drawn_only, 10)
    assert [r.score for r in found] == [2.0]
    assert [kind for kind, _, _ in shard.sent] == ["drawn", "scored"]

    # every term capped: no candidate was drawn, so every posting is read
    capped = _legs({12: 0.25}, ())
    shard = _Shard(drawn=[], scored=[], every=[0.4])
    found = await lexical.exact_lexical_top(shard, [_ENTRY], frozenset(), capped, 10)
    assert [r.score for r in found] == [0.4]
    assert [kind for kind, _, _ in shard.sent] == ["every"]

    no_terms = _legs({}, ())
    assert await lexical.exact_lexical_top(shard, [_ENTRY], frozenset(), no_terms, 10) == []
    assert len(shard.sent) == 1


async def test_the_exact_top_of_several_namespaces_reads_each_by_its_own_bitmap() -> None:
    other: Any = SimpleNamespace(org_id=9, ns_id=5, shard_ids=lambda: (6,))
    shard = _Shard(drawn=[7.0], scored=[7.0], every=[])

    await lexical.exact_lexical_top(shard, [_ENTRY, other], frozenset(), _LEGS, 1)

    (_, sql, params) = shard.sent[0]
    assert params["x_ns"] == [4, 5]
    assert "bitmapContains(_r0, group_index)" in sql and "bitmapContains(_r1, group_index)" in sql
    # both namespaces' namespace-wide rows are the reader's
    assert params["r_ordinary"] == [4, 5]


class _Parts:
    """A search service whose namespace partition holds 3 parts of `postings` and 2 of
    `pair_postings`."""

    async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        assert "FROM system.parts" in sql and params == {"ns_id": 0}
        return [{"table": "postings", "parts": 3}, {"table": "pair_postings", "parts": 2}]


async def test_the_lexical_legs_cost_is_read_from_each_arms_tagged_statements(
    monkeypatch,
) -> None:
    run = _h2_run(latency_queries=2)
    source: Any = SimpleNamespace(
        queries=[SimpleNamespace(text=t) for t in ("alpha beta", "beta gamma")]
    )
    run.source = source
    monkeypatch.setattr(settings, "knowledge_content_lexical_pair_reads", 16)
    every = load.reader(range(run.layouts[hosted.FIXED].groups))
    terms = {"alpha": 1, "beta": 2, "gamma": 3}
    cut = {"alpha"}
    sent: list[tuple[str, int, str, Any]] = []
    caps: list[float] = []

    async def searched_legs(namespaces, caller, text):
        assert namespaces == [hosted.FIXED] and caller == every
        pairs = settings.knowledge_content_lexical_pair_reads
        vector = await content_embedding.documents_vector(text, "m", reads=None)
        sent.append((text, pairs, ch.current_query_tag(), vector))
        caps.append(settings.knowledge_content_lexical_df_share_cap)
        if text == "gamma":
            raise RuntimeError("timeout")
        # under the cap that draws nothing, every word the shard holds reads nothing
        drawn = caps[-1] != lexical.NO_DRAW_CAP
        words = [w for w in text.split() if w in terms and drawn]
        reads = tuple(TermRead(0, terms[w], 0 if w in cut else None) for w in words)
        # the second query holds two pairs, the first one
        pair_reads = tuple(PairRead(0, i, 10) for i in range(len(words) - 1 + ("gamma" in words)))
        plan = LexicalPlan(Summed(10, 4.0, {}), reads, pair_reads if pairs else (), {}, {})
        return _content(), lexical.Legs([], [], 100, 60.0, {}, plan)

    def statement(cpu_ms: float, rows: int = 0, kind: str = "candidates", failed: bool = False):
        return load.Statement("r1", kind, 5.0, 0, 0, cpu_ms / 1000, failed, rows)

    passes: list[str] = []

    async def statements(client, pass_id):
        passes.append(pass_id)
        return {
            0: [statement(10.0), statement(500.0, kind="heads")],
            1: [statement(8.0)],
            # a statement that failed beside the one that answered is not the search's work
            2: [statement(20.0), statement(900.0, failed=True)],
            # 3: no statement of the search without pairs reached the log
            4: [statement(2.0, rows=5_100)],
            5: [statement(3.0, rows=99_999)],  # a word read whole
            6: [statement(4.0, rows=10**9)],  # a search that failed
            7: [statement(1.0, rows=100)],  # what a statement reads beside the postings
        }

    monkeypatch.setattr(lexical, "searched_legs", searched_legs)
    monkeypatch.setattr(hosted, "statements", statements)

    found = await lexical.lexical_cost(run, _Parts())

    # each query with the pair reads at their setting then at 0, each word alone, then the
    # first word read cut with every word drawing nothing; every search with no query
    # vector, each tagged as the pass's next
    assert [(text, pairs) for text, pairs, _, _ in sent] == [
        ("alpha beta", 16),
        ("alpha beta", 0),
        ("beta gamma", 16),
        ("beta gamma", 0),
        ("alpha", 0),
        ("beta", 0),
        ("gamma", 0),
        ("alpha", 0),
    ]
    cap = settings.knowledge_content_lexical_df_share_cap
    assert caps == [cap] * 7 + [lexical.NO_DRAW_CAP]
    assert [tag for _, _, tag, _ in sent] == [hosted.tag_of(passes[0], i) for i in range(8)]
    assert {vector for _, _, _, vector in sent} == {None}
    # ranges: a part of `postings` a word read, of `pair_postings` a pair read
    assert found["cpu"] == [
        {"arm": "pairs", "searches": 2, "ranges": (8 + 10) / 2, "cpu_ms": 15.0},
        {"arm": "without_pairs", "searches": 1, "ranges": 6.0, "cpu_ms": 8.0},
    ]
    # the one word read cut at a level, less what a statement reads beside the postings
    assert found["rows_a_term"] == [{"parts": 3, "rows": 5_000, "words": 1}]

    # no word read cut at a level: no rows a term, and no search to take them from
    cut.clear()
    sent.clear()
    assert (await lexical.lexical_cost(run, _Parts()))["rows_a_term"] == []
    assert len(sent) == 7


def test_a_labelled_answer_scores_its_passages_and_its_corpus_documents() -> None:
    passage = doc_address(corpus.uri_of(lexical.LABELLED_FROM))[:8]
    labelled = lexical.Labelled("s", {passage: "p1"}, {"q1": "x"}, {"q1": {"p1": 1}}, {}, {})

    def fused(*keys: bytes) -> list[Any]:
        return [
            search_domain.Fused(1, (0, k, 0, c), 1.0, 1, None, False, 0) for c, k in enumerate(keys)
        ]

    assert labelled.ndcg("q1", fused(passage)) == 1.0
    # two chunks of one corpus document rank it once, the passage second
    other = b"\x01" * 8
    assert labelled.ndcg("q1", fused(other, other, passage)) == pytest.approx(1 / math.log2(3))


def test_a_labelled_arm_sums_its_questions_and_those_the_cap_bound_on() -> None:
    assert lexical.labelled_summary({}) == {
        "questions": 0,
        "ndcg@10": {},
        "against_exact": {},
        "capped": 0,
    }
    ndcg = {"pairs": 0.5, "without_pairs": 0.25, "exact": 0.5}
    found = lexical.labelled_summary(
        {
            # the cap cut the pairs of namespaces that hold no relevant passage of q1
            "q1": {**ndcg, "pairs_needed": 9, "pairs_read": 4, "capped": False},
            "q2": {**ndcg, "pairs_needed": 6, "pairs_read": 4, "capped": True},
        }
    )
    assert found["questions"] == 2
    assert found["ndcg@10"] == ndcg
    assert found["against_exact"]["without_pairs"]["mean"] == -0.25
    assert found["capped"] == 1


def test_the_pair_reads_a_search_needed_are_its_pairs_in_each_namespace_cut() -> None:
    # three pairs; a word's read cut in namespaces 0 and 5, read whole in 9; under the cap
    # namespace 0 read all three pairs and namespace 5 one
    reads = (TermRead(0, 7, 2), TermRead(5, 7, 0, 123), TermRead(9, 7), TermRead(0, 8, 1))
    pair_reads = (*(PairRead(0, t, 10) for t in range(3)), PairRead(5, 0, 10))
    plan = LexicalPlan(Summed(10, 4.0, {}), reads, pair_reads, {}, {})
    legs = lexical.Legs([], [], 100, 60.0, {}, plan)
    text = "which river flows north"
    assert lexical.pair_reads_needed(legs, text) == 2 * 3
    # a query of no pair needs none
    assert lexical.pair_reads_needed(legs, "river") == 0
    # the cap bound where a namespace holding a relevant passage read fewer than it needed;
    # a namespace whose words were read whole needs none
    assert lexical.capped(legs, text, {5}) and lexical.capped(legs, text, {0, 5})
    assert not lexical.capped(legs, text, {0, 9})
    assert not lexical.capped(legs, text, set())


@pytest.mark.parametrize("cost_read", [True, False])
async def test_h2s_lexical_leg_runs_with_pairs_and_without_and_writes_its_section(
    monkeypatch, cost_read: bool
) -> None:
    run = _h2_run()
    # a fixed namespace of 4,096 groups a row each, so a grant reaches every share but the
    # narrowest, which no grant reaches here
    run.layouts = {**run.layouts, hosted.FIXED: corpus.Layout(10_000)}
    run.group_rows[hosted.FIXED].update(dict.fromkeys(range(4096), 1))
    real_grant = corpus.grant
    monkeypatch.setattr(
        corpus,
        "grant",
        lambda rows, share, rng, held: (
            None if share == 0.001 else real_grant(rows, share, rng, held=held)
        ),
    )
    events: list[Any] = []
    truth = [_ranked(k, 10.0 - k) for k in range(10)]
    passage = truth[0].key[1]
    beside: Any = [SimpleNamespace(namespace=f"lexical-{i}", ns_id=100 + i) for i in range(2)]

    # each question holds three pairs
    questions = {"q1": "which river flows north", "q2": "question one about rivers"}

    async def write_labelled(run_, rng, beside_):
        assert beside_ is beside  # placed first, so the set is dealt over them
        events.append("written")
        qrels = {"q1": {"p1": 1}, "q2": {"p1": 1}}
        # the passage in the first namespace and in the second beside it
        homes = {"p1": frozenset({0, 101})}
        return lexical.Labelled("tiny", {passage: "p1"}, questions, qrels, {}, homes)

    async def placed_beside(run_):
        events.append("beside")
        return beside

    async def term_statistics(shard):
        events.append(("statistics", shard))

    async def search_client(shard: int) -> Any:
        assert shard == 1  # the first namespace's
        return "search"

    readers: list[frozenset[bytes]] = []

    async def lexical_legs(namespaces, caller, text):
        readers.append(caller)
        pairs = settings.knowledge_content_lexical_pair_reads
        budget = OP_SHAPE_BUDGETS_P99_MS[content_search.OP][content_search.ONE]
        events.append(("search", tuple(namespaces), text, pairs, budget))
        if text == questions["q2"] and len(namespaces) > 1 and not pairs:
            raise RuntimeError("a search of the lexical leg lost a part: deadline")
        # with pairs the leg finds the exact top 10; without, four of it and others
        rows = truth if pairs else [*truth[1:5], *(_ranked(k, 0.5) for k in range(20, 26))]
        vector = [_ranked(k, 1.0) for k in range(30, 40)]
        weights = {"semantic": 1.0, "lexical": 1.0}
        # a word's read cut in every namespace; under the cap, the first namespace searched
        # reads all three pairs and the second one
        ns_ids = [0 if ns == hosted.FIXED else 100 + int(ns[-1]) for ns in namespaces]
        reads = tuple(TermRead(ns, 7, 0) for ns in ns_ids)
        taken = zip(ns_ids, (3, 1), strict=False)
        pair_reads = tuple(PairRead(ns, t, 10) for ns, k in taken for t in range(k))
        plan = LexicalPlan(Summed(10, 4.0, {7: 1.0}), reads, pair_reads if pairs else (), {}, {})
        return lexical.Legs(vector, rows, 100, 60.0, weights, plan)

    async def lexical_cost(run_, client):
        assert client == "search"
        events.append("cost")
        if not cost_read:
            raise RuntimeError("timeout")
        return {
            "cpu": [
                {"arm": "pairs", "searches": 3, "ranges": 4.0, "cpu_ms": 14.0},
                {"arm": "without_pairs", "searches": 3, "ranges": 3.0, "cpu_ms": 11.0},
            ],
            "rows_a_term": [{"parts": 3, "rows": 20_000, "words": 4}],
        }

    exacts = []

    async def exact_lexical_top(client, entries, caller, legs, depth):
        assert client == "search" and legs.idfs == {7: 1.0}
        exacts.append((len(entries), depth))
        if len(exacts) == 2:
            raise RuntimeError("timeout")  # the second query at f = 1
        return truth[:depth]

    monkeypatch.setattr(lexical, "write_labelled", write_labelled)
    monkeypatch.setattr(lexical, "placed_beside", placed_beside)
    monkeypatch.setattr(load, "term_statistics", term_statistics)
    monkeypatch.setattr(content_directory, "search_client", search_client)
    monkeypatch.setattr(lexical, "lexical_legs", lexical_legs)
    monkeypatch.setattr(lexical, "exact_lexical_top", exact_lexical_top)
    monkeypatch.setattr(lexical, "lexical_cost", lexical_cost)
    monkeypatch.setattr(lexical, "SAVE_EVERY", 1)
    monkeypatch.setattr(settings, "knowledge_content_lexical_pair_reads", 16)
    saved: list[dict[str, Any]] = []
    run.save = lambda r: saved.append(json.loads(json.dumps(r)))

    await lexical.leg(run, np.random.default_rng(0))

    assert events[:3] == ["beside", "written", ("statistics", 1)]
    searches = [e for e in events if e[0] == "search"]
    # each query searched with the pair reads at their setting, then at 0, every one uncut
    assert [e[3] for e in searches] == [16, 0] * (len(searches) // 2)
    assert {e[4] for e in searches} == {int(hosted.UNCUT_S * 1000)}
    measured = (*gates.LEXICAL_JUDGED, gates.LEXICAL_RECORDED[0])
    section = run.results["lexical"]
    assert section["queries"] == len(run.query_texts)
    assert section["recall"] == {str(s): 1.0 for s in measured}
    assert section["recall_without_pairs"] == {str(s): pytest.approx(0.4) for s in measured}
    # the query whose exact statement failed is counted and left out
    assert section["failed"] == {str(s): int(s == 1.0) for s in measured}
    assert section["ungranted"] == ["0.001"]
    # the whole namespace's reader at f = 1 and in the labelled arms, the exact top as deep
    # as the search fuses each leg
    every = load.reader(range(4096))
    assert readers[0] == every and readers[-1] == every
    alone = section["labelled"]
    assert (alone["set"], alone["passages"], alone["namespaces"]) == ("tiny", 1, 1)
    assert (alone["questions"], alone["failed"]) == (2, 0)
    # the passage first by its lexical rank with pairs and in the exact top; lost without;
    # one namespace cut, whose three pairs all fit the cap
    assert alone["by_question"]["q1"] == {
        "pairs": 1.0,
        "without_pairs": 0.0,
        "exact": 1.0,
        "pairs_needed": 3,
        "pairs_read": 3,
        "capped": False,
    }
    assert (alone["pair_reads"], alone["capped"]) == (16, 0)
    assert alone["ndcg@10"] == {"pairs": 1.0, "without_pairs": 0.0, "exact": 1.0}
    assert alone["against_exact"]["pairs"] == {"mean": 0.0, "lower": 0.0, "upper": 0.0}
    assert alone["against_exact"]["without_pairs"]["lower"] == -1.0
    # the namespaces the set is dealt over, where a question's search failed
    shared = section["labelled_beside"]
    assert [e[1] for e in searches][-1] == ("lexical-0", "lexical-1")
    assert exacts[-1] == (2, 100)
    assert (shared["namespaces"], shared["questions"], shared["failed"]) == (2, 1, 1)
    assert set(shared["by_question"]) == {"q1"}
    # two namespaces cut needed six pair reads and read four, and the one holding the
    # relevant passage read one of its three: the cap bound
    q1 = shared["by_question"]["q1"]
    assert (q1["pairs_needed"], q1["pairs_read"], q1["capped"]) == (6, 4, True)
    assert shared["capped"] == 1
    # the cost read after the recall, before the labelled arms, and a failed one ends
    # nothing
    cost = events.index("cost")
    texts = [(i, e[2]) for i, e in enumerate(events) if e[0] == "search"]
    assert max(i for i, t in texts if t in run.query_texts) < cost
    assert min(i for i, t in texts if t in questions.values()) > cost
    # each share saved as it is measured or found ungranted, the cost, then each question
    assert len(saved) == len(measured) + 1 + 1 + 4
    assert set(saved[len(measured) + 2]["lexical"]["labelled"]["by_question"]) == {"q1"}
    # each figure the gate reads at H2, the cost's as the leg read it
    line = gates.lexical({"lexical": section}, gates.Model.from_json(passing_model()))
    missing = [c.name for c in line.checks if c.detail == "not measured"]
    assert missing == ([] if cost_read else ["lexical CPU", "rows a term"])
    verdicts = {c.name: c.verdict for c in line.checks}
    if cost_read:
        assert verdicts["CPU at 4 ranges, with pairs"] == "pass"
        assert verdicts["rows a term at 3 parts"] == "pass"
    assert verdicts["fused with pairs against the exact lexical leg"] == "pass"
    # one of three queries and one of two questions failed: not measured
    details = {c.name: c.detail for c in line.checks}
    assert details["recall at f=1"] == "not measured: 1 of 3 queries failed"
    capped = "fused with pairs against the exact lexical leg, the pair reads capped"
    assert (verdicts[capped], details[capped]) == ("fail", "not measured: 1 of 2 questions failed")
    assert verdicts["recall without pairs at f=1"] == "recorded"
    assert verdicts["recall at f=0.001: grant"] == "fail"
    assert line.then == "recall at f=0.001: load more documents, so whole groups can read f"
