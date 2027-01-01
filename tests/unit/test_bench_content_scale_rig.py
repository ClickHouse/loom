"""bench/content_scale_rig.py: the exact top 10 and the sign-code scores as the server
counts them, the lists and their coarse level as the training and its recompute leave them,
the IVF records probing only under a query's best coarse lists, each query's probe order and
the records made from it with or without a reach, the code records with equal scores by row,
the term counts and weights as the writer's postings hold them, and the streamed exact
hybrid truth against a direct score of every row, namespace-wide chunks read by every reader
and counted alone, equal scores at the fusion depth's cut kept by key, and the transitions:
a cluster absent at training under the target at its calibrated probes and at the probes
the recall check raises them to, which a raise to every list restores, the raise's growth up
to every list, a row added since listed as the writer lists it, of the ways a transition
goes the one with the lowest `after` taken, every transition written when every input is
given, and one whose input is not left out for the gate to fail as not measured; a
document's rows placed on one shard, a slice over shards against the same slice lone, and a
slice whose inserts land far from its centres drifting past the gate's bound, its inserts
short of the growth that makes a training due. Pure: no server."""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict

import numpy as np
import pytest

from bench import content_scale as cli
from bench import content_scale_corpus as corpus
from bench import content_scale_fit as fits
from bench import content_scale_gates as gates
from bench import content_scale_rig as rig
from server.core import bm25, content_directory
from server.knowledge.api.models_knowledge import KnowledgeSearchInput
from server.knowledge.app import content_search
from server.knowledge.app.search_legs import read_fusion
from server.knowledge.domain import content_postings, content_vectors, vector_lists
from server.knowledge.domain import content_search as search_domain
from server.knowledge.domain.content_seal import doc_address
from server.settings import settings
from server.settings.catalog import parse_probe_table

SPEC = corpus.Spec(seed=3, dims=32, topics=16, words=20)


def _corpus(n_docs: int = 400) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    docs = list(corpus.documents(SPEC, 0, n_docs))
    values, scales = corpus.int8_rows(np.concatenate([d.vectors for d in docs]))
    queries = np.asarray([q.vector for q in corpus.queries(SPEC, 12)])
    return values, scales, queries


def _brute_top(values, scales, q, readable=None) -> list[int]:
    scores = (values.astype(np.float32) @ q.astype(np.float32)) * scales
    rows = [i for i in range(len(values)) if readable is None or readable[i]]
    return sorted(rows, key=lambda i: (-scores[i], i))[: rig.TOP]


def test_top_k_is_the_exact_int8_top_over_the_readable_rows(monkeypatch) -> None:
    monkeypatch.setattr(rig, "BLOCK", 97)  # several blocks
    values, scales, queries = _corpus()
    readable = np.random.default_rng(0).random(len(values)) < 0.3

    found = rig.top_k(values, scales, queries, readable=readable)

    for i, q in enumerate(queries):
        assert list(found[i]) == _brute_top(values, scales, q, readable)
    assert list(rig.top_k(values[:3], scales[:3], queries[:1])[0][3:]) == [-1] * 7


def test_top_k_breaks_equal_scores_by_row() -> None:
    values = np.ones((30, 4), dtype=np.int8)
    scales = np.ones(30, dtype=np.float32)

    assert list(rig.top_k(values, scales, np.ones((1, 4)))[0]) == list(range(10))


def _server_code_scores(values: np.ndarray, q: np.ndarray) -> np.ndarray:
    codes = np.asarray([content_vectors.sign_code(row) for row in values], dtype=np.uint64)
    return content_vectors.code_scores(codes, content_vectors.query_levels(q))


def test_code_scores_are_the_servers(monkeypatch) -> None:
    monkeypatch.setattr(rig, "BLOCK", 7)  # several blocks
    values, _, queries = _corpus(20)
    wide = np.random.default_rng(1).integers(-127, 128, (30, 100)).astype(np.int8)
    wide_queries = np.random.default_rng(2).standard_normal((4, 100))

    for rows, asked in ((values, queries), (wide, wide_queries)):
        found = rig.code_scores(rows, asked)
        assert found.shape == (len(asked), len(rows))
        for i, q in enumerate(asked):
            assert found[i].tolist() == _server_code_scores(rows, q).tolist()


def _code_records_by_sort(values, scales, queries, tops, readable=None) -> np.ndarray:
    """The code records from a stable sort of the server's scores of each row."""
    truth = rig.top_k(values, scales, queries, rig.TOP, readable)
    out = np.zeros((len(queries), len(tops)), dtype=np.float32)
    for i, q in enumerate(queries):
        scores = _server_code_scores(values, q).astype(np.float64)
        if readable is not None:
            scores[~readable] = -np.inf
        order = np.argsort(-scores, kind="stable")
        found = {int(x) for x in truth[i] if x >= 0}
        for j, n in enumerate(tops):
            out[i, j] = len(found & {int(x) for x in order[:n]}) / len(found)
    return out


def test_code_records_rank_equal_scores_by_row_as_a_stable_sort_does() -> None:
    # Four dimensions leave 16 codes for 300 rows: most scores are tied.
    rng = np.random.default_rng(4)
    values = rng.integers(-127, 128, (300, 4)).astype(np.int8)
    scales = rng.random(300).astype(np.float32) + 0.5
    queries = rng.standard_normal((6, 4))
    readable = rng.random(300) < 0.5
    tops = (1, 5, 10, 40, 300)

    for r in (None, readable):
        assert np.array_equal(
            rig.code_records(values, scales, queries, tops, r),
            _code_records_by_sort(values, scales, queries, tops, r),
        )


def test_code_records_reach_the_whole_top_once_n_holds_every_row() -> None:
    values, scales, queries = _corpus(20)

    records = rig.code_records(values, scales, queries, tops=(5, 10, len(values)))

    assert records.shape == (len(queries), 3)
    assert np.all(records[:, 2] == 1.0)
    assert np.all(np.diff(records, axis=1) >= 0)


def test_lists_are_the_servers_training_at_the_catalogs_size(monkeypatch) -> None:
    values, _, _ = _corpus(3000)
    whole = rig.train_lists(values, seed=2)
    monkeypatch.setattr(rig, "BLOCK", 1000)  # the recompute's sums a page at a time
    n = len(values)

    lists = rig.train_lists(values, seed=2)

    want = vector_lists.lists_for(
        n, list_rows=settings.content_list_rows, sample_rows=settings.content_training_sample_rows
    )
    # A list under the minimum rows is merged into its nearest, as the training does.
    assert 1 < len(lists.ids) <= want
    assert list(lists.ids) == sorted(lists.ids)
    assert set(np.unique(lists.rows)) <= set(lists.ids)
    assert lists.centres.shape == (len(lists.ids), values.shape[1])
    assert np.array_equal(lists.ids, whole.ids)
    assert np.array_equal(lists.rows, whole.rows)
    assert np.allclose(lists.centres, whole.centres)
    # Each fine list sits under a coarse list, each coarse centre its fine centres' mean
    # weighted by their rows, as the recompute stores it.
    assert lists.parents.shape == (len(lists.ids),)
    assert set(lists.parents) <= set(range(len(lists.coarse)))
    counts = np.bincount(np.searchsorted(lists.ids, lists.rows), minlength=len(lists.ids))
    for j in range(len(lists.coarse)):
        under = lists.parents == j
        mean = (lists.centres[under] * counts[under][:, None]).sum(axis=0)
        if np.linalg.norm(mean) and np.linalg.norm(lists.coarse[j]):
            cosine = mean @ lists.coarse[j] / np.linalg.norm(mean) / np.linalg.norm(lists.coarse[j])
            assert cosine > 0.999


def test_ivf_records_scan_every_list_to_full_recall() -> None:
    values, scales, queries = _corpus(3000)
    lists = rig.train_lists(values, seed=2)

    records = rig.ivf_records(values, scales, lists, queries)

    assert records.shape == (len(queries), 2, len(lists.ids))
    assert np.all(np.diff(records[:, 0, :], axis=1) >= 0)
    assert np.all(records[:, 0, -1] == 1.0)
    assert np.all(records[:, 1, -1] == len(values))
    rows = fits.rows_for_recall(0.9)(records)
    assert 0 < rows <= len(values)


def test_ivf_records_probe_only_the_lists_under_the_best_coarse_lists() -> None:
    values, scales, queries = _corpus(3000)
    lists = rig.train_lists(values, seed=2)
    assert len(lists.coarse) > 1

    records = rig.ivf_records(values, scales, lists, queries, coarse=1)

    sizes = np.bincount(np.searchsorted(lists.ids, lists.rows), minlength=len(lists.ids))
    for i, q in enumerate(queries):
        best = rig._best(lists.coarse @ q)[0]
        under = lists.parents == best
        # Past the lists under its best coarse list, nothing more is scanned or found.
        probed = int(under.sum())
        assert records[i, 1, -1] == sizes[under].sum()
        assert np.all(records[i, :, probed - 1 :] == records[i, :, -1:])
        # Within them, the fine lists go by their centres' score, best first.
        order = np.argsort(-(lists.centres[under] @ q), kind="stable")
        steps = np.diff(records[i, 1, :probed], prepend=0)
        assert steps.tolist() == sizes[under][order].tolist()
    assert np.all(records[:, 0, -1] <= 1.0)
    whole = rig.ivf_records(values, scales, lists, queries, coarse=len(lists.coarse))
    assert np.all(whole[:, 0, -1] == 1.0)


def test_ivf_records_read_the_readable_rows_truth_and_scan_every_row() -> None:
    values, scales, queries = _corpus(3000)
    lists = rig.train_lists(values, seed=2)
    readable = np.arange(len(values)) % 10 == 0

    records = rig.ivf_records(values, scales, lists, queries, readable)

    assert np.all(records[:, 0, -1] == 1.0)
    assert np.all(records[:, 1, -1] == len(values))
    with pytest.raises(ValueError, match="reads no row"):
        rig.ivf_records(values, scales, lists, queries, np.zeros(len(values), dtype=bool))


def test_probe_orders_rank_the_lists_under_the_best_coarse_lists_equal_scores_by_position() -> None:
    centres = np.asarray([[1.0, 0.0], [0.0, 1.0], [0.0, 1.0], [1.0, 0.0]], dtype=np.float32)
    parents = np.asarray([0, 0, 0, 1])
    coarse = np.asarray([[0.0, 1.0], [1.0, 0.0]], dtype=np.float32)
    query = np.asarray([[0.0, 1.0]])
    sizes = np.asarray([5.0, 7.0, 11.0, 13.0])
    truth = [np.asarray([2, 2, 0, 1, 3])]

    [order] = rig.probe_orders(centres, query, parents, coarse, 1)
    records = rig.probe_records([order], sizes, truth)

    # Lists 1 and 2 tie on the query, so list 1 comes first, then list 2, then list 0;
    # list 3 is under the other coarse list, so its row is never found and its rows never
    # scanned.
    assert order.tolist() == [1, 2, 0]
    assert records[0, 0].tolist() == pytest.approx([0.2, 0.6, 0.8, 0.8])
    assert records[0, 1].tolist() == [7.0, 18.0, 23.0, 23.0]
    both = rig.probe_records(rig.probe_orders(centres, query, parents, coarse, 2), sizes, truth)
    assert both[0, 0].tolist() == pytest.approx([0.2, 0.6, 0.8, 1.0])
    assert both[0, 1].tolist() == [7.0, 18.0, 23.0, 36.0]


def test_probe_records_stop_where_the_mean_recall_reaches_the_reach() -> None:
    values, scales, queries = _corpus(3000)
    lists = rig.train_lists(values, seed=2)
    whole = rig.ivf_records(values, scales, lists, queries)
    truth = rig.top_k(values, scales, queries)
    position = np.searchsorted(lists.ids, lists.rows)
    sizes = np.bincount(position, minlength=len(lists.ids)).astype(np.float64)
    found = [position[t] for t in truth]
    coarse = parse_probe_table(settings.content_probe_table).coarse
    orders = rig.probe_orders(lists.centres, queries, lists.parents, lists.coarse, coarse)

    cut = rig.probe_records(orders, sizes, found, reach=0.9)

    probes = int(np.flatnonzero(whole[:, 0, :].mean(axis=0) >= 0.9)[0]) + 1
    assert np.array_equal(cut, whole[:, :, :probes])
    assert fits.rows_for_recall(0.9)(cut) == fits.rows_for_recall(0.9)(whole)
    never = rig.probe_records(orders, sizes, found, reach=1.5)
    assert np.array_equal(never, whole)


def test_term_counts_and_weights_are_the_writers_postings() -> None:
    doc = corpus.document(SPEC, 5)
    rows, _ = content_postings.posting_rows(
        org_id=1,
        ns_id=2,
        doc_key=bytes(16),
        content_version=1,
        group_index=0,
        chunks=[content_postings.Chunk(i, t) for i, t in enumerate(doc.texts)],
    )

    for i, text in enumerate(doc.texts):
        counts, length = rig.term_counts(text)
        mine = [r for r in rows if r.chunk == i and r.term != content_postings.CORPUS_TERM]
        assert {r.term: r.term_count for r in mine} == {
            content_postings.term_id(t): n for t, n in counts.items()
        }
        assert {r.chunk_length for r in mine} == {length}


@pytest.mark.parametrize("avgdl", [1.0, 37.5, 400.0])
def test_weights_are_the_lexical_legs_bm25_term_at_an_idf_of_one(avgdl: float) -> None:
    tf = np.asarray([[0, 1, 2, 7], [3, 0, 1, 40]], dtype=np.float32)
    lengths = np.asarray([[12.0], [400.0]], dtype=np.float32)

    got = rig.weights(tf, lengths, avgdl)

    for r in range(2):
        for j in range(4):
            want = bm25.term(float(tf[r, j]), 1.0, dl=float(lengths[r, 0]), avgdl=avgdl)
            assert got[r, j] == pytest.approx(want, rel=1e-5)


def test_a_scope_with_no_counted_chunk_scores_at_an_average_length_of_one() -> None:
    # As `content_search.lexical_sql` reads a summed average of 0.
    assert rig.Frequencies(0, 0, {}).avgdl == 1.0
    assert rig.Frequencies(4, 90, {}).avgdl == 22.5


def test_query_terms_are_the_lexical_legs_distinct_terms() -> None:
    assert rig.query_terms("Alpha beta, alpha GAMMA a") == list(
        dict.fromkeys(bm25.query_tokens("alpha beta alpha gamma a", min_len=bm25.MIN_TERM_LEN))
    )


def _key(index: int, chunk: int) -> search_domain.ChunkKey:
    # A doc_key whose order is not the ids': the truth must order equal scores by key.
    return (index % 3 + 1, hashlib.blake2b(str(index).encode(), digest_size=16).digest(), 0, chunk)


def _chunks(wide) -> list[rig.Chunk]:
    out = []
    for d in corpus.documents(SPEC, 0, 60):
        for c, text in enumerate(d.texts):
            out.append(
                rig.Chunk(
                    d.index * 100 + c,
                    f"ns{d.index % 3}",
                    None if wide(d.index) else d.index % 4,
                    d.vectors[c],
                    text,
                    _key(d.index, c),
                )
            )
    return out


def _direct(chunks, queries, case, scopes) -> list[list[int]]:
    """The exact hybrid top 10, scored row by row with the server's own helpers: the
    statistics over the scope's namespace-wide chunks, which every reader reads, equal
    scores by key, the legs fused at the lexical weight `knowledge.search` serves."""
    namespaces = scopes[case.scope]
    in_scope = [c for c in chunks if c.namespace in namespaces]
    rows = [c for c in in_scope if case.groups is None or c.group is None or c.group in case.groups]
    df: dict[str, int] = {}
    with_terms = length = 0
    for c in in_scope:
        counts, n = rig.term_counts(c.text)
        if c.group is not None or not counts:
            continue
        with_terms += 1
        length += n
        for t in counts:
            df[t] = df.get(t, 0) + 1
    avgdl = length / with_terms if with_terms else 1.0
    depth = content_search.fusion_depth(rig.TOP)
    fusion = read_fusion(KnowledgeSearchInput.model_fields["lexical_weight"].default)
    ids = {c.key: c.id for c in chunks}
    out = []
    for vector, text in queries:
        terms = rig.query_terms(text)
        v, lex = [], []
        for c in rows:
            record = content_vectors.int8_of(c.vector)
            score = float(
                np.dot(record.values.astype(np.float32), vector) * np.float32(record.scale)
            )
            v.append((c.key, score))
            counts, n = rig.term_counts(c.text)
            s = sum(
                bm25.term(counts[t], bm25.idf(df.get(t, 0), with_terms), dl=n, avgdl=avgdl)
                for t in terms
                if counts[t]
            )
            if s > 0:
                lex.append((c.key, s))
        tops = []
        for leg in (v, lex):
            ranked = sorted(leg, key=lambda r: (-r[1], r[0]))[:depth]
            tops.append([search_domain.Ranked(0, key, s, False, 0) for key, s in ranked])
        fused = search_domain.fuse(*tops, depth=depth, k=fusion.k, weights=fusion.weights)
        out.append([ids[f.key] for f in fused[: rig.TOP]])
    return out


# 15 is below `fused_rows(TOP)`, 30, and 40 above it: each side of the rule decides once.
@pytest.mark.parametrize("setting", [15, 40])
@pytest.mark.parametrize(
    "wide",
    [lambda d: d % 5 == 0, lambda d: False],
    ids=["a fifth namespace-wide", "all-access-listed"],
)
def test_hybrid_truth_streamed_equals_a_direct_score_of_every_row(
    monkeypatch, wide, setting
) -> None:
    monkeypatch.setattr(settings, "knowledge_content_fusion_depth", setting)
    chunks = _chunks(wide)
    queries = [(q.vector, q.text) for q in corpus.queries(SPEC, 8)]
    scopes = {"one": frozenset({"ns0"}), "all": frozenset({"ns0", "ns1", "ns2"})}
    cases = [
        rig.Case("one@1", "one", None),
        rig.Case("all@1", "all", None),
        rig.Case("all@half", "all", frozenset({0, 2})),
    ]
    terms = [t for _, text in queries for t in rig.query_terms(text)]
    batches = [chunks[i : i + 37] for i in range(0, len(chunks), 37)]

    stats = rig.frequencies(batches, scopes, terms)
    truth = rig.hybrid_truth(batches, queries, cases, scopes, stats)

    for case in cases:
        assert truth[case.name] == _direct(chunks, queries, case, scopes), case.name
    readable = {c.id for c in chunks if c.group is None or c.group in {0, 2}}
    assert all(set(page) <= readable for page in truth["all@half"])
    counted = [c for c in chunks if c.group is None and rig.term_counts(c.text)[0]]
    assert stats["all"].chunks == len(counted)
    assert stats["all"].length == sum(rig.term_counts(c.text)[1] for c in counted)
    # The statistics read only the namespace-wide chunks: those alone give the same.
    alone = [[c for c in batch if c.group is None] for batch in batches]
    assert rig.frequencies(alone, scopes, terms) == stats


def test_equal_scores_at_the_cut_keep_the_least_keys() -> None:
    top = rig._Top(1, 2)
    # id, ns_id, key8, chunk: equal scores, keys out of id order.
    cols = np.asarray([[1, 2, 3, 4], [1, 1, 1, 0], [9, 5, 5, 7], [0, 1, 0, 3]], dtype=np.int64)

    top.add(np.asarray([[0.5, 0.5, 0.5, 0.5]], dtype=np.float32), cols)
    top.add(np.asarray([[0.5, -np.inf]], dtype=np.float32), cols[:, :2] * [[10], [1], [1], [1]])

    ranked = top.ranked(0)
    assert [(i, r.score) for i, r in ranked] == [(4, 0.5), (3, 0.5)]
    # Each row's key: its ns_id, its doc_key's first 8 bytes, version 0 and its chunk.
    assert ranked[0][1].key == (0, rig._key8(7), 0, 3)
    assert rig._key8(-(1 << 63)) == bytes(8)


def test_recall_at_reads_the_first_ten() -> None:
    truth = list(range(10))

    assert rig.recall_at(truth, truth) == 1.0
    assert rig.recall_at([*range(5), *range(100, 105)], truth) == 0.5
    assert rig.recall_at([], []) == 1.0


def _unit(x: np.ndarray) -> np.ndarray:
    return (x / np.linalg.norm(x, axis=-1, keepdims=True)).astype(np.float32)


def _planted(rng: np.random.Generator, dims: int = 16) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """24 tight clusters of 120 rows and a looser one of 300 far from them all, the last
    rows; 25 queries about the tight ones and 25 about the loose one."""
    centres = _unit(rng.normal(size=(24, dims)))
    far = _unit(rng.normal(size=dims))
    rows = [_unit(c + 0.1 * rng.normal(size=(120, dims))) for c in centres]
    rows.append(_unit(far + 0.3 * rng.normal(size=(300, dims))))
    asked = _unit(centres[rng.integers(0, 24, 25)] + 0.1 * rng.normal(size=(25, dims)))
    queries = np.concatenate([asked, _unit(far + 0.3 * rng.normal(size=(25, dims)))])
    return np.concatenate(rows), np.arange(24 * 120), queries


def test_a_cluster_absent_at_training_stays_under_the_target_once_the_recall_check_raised(
    monkeypatch,
) -> None:
    monkeypatch.setattr(settings, "content_list_rows", 40)
    monkeypatch.setattr(settings, "content_list_min_rows", 4)
    vectors, trained, queries = _planted(np.random.default_rng(1))
    real = rig.Slice(*corpus.int8_rows(vectors))
    every = np.arange(len(vectors))
    kept = rig._kept(trained, every)

    found = rig.transition(real.rows(trained), real, kept, queries, seed=0)

    # Its rows joined the nearest of lists trained without them, centres far from them: the
    # recall check's raise covers more of them, not enough, and the gate fails it.
    assert found.before < found.after < gates.RECALL
    assert found.p_calibrated >= 1
    section = {"transitions": {name: asdict(found) for name in gates.TRANSITIONS}}
    assert gates.transitions(section, gates.Model()).verdict == "fail"
    # The added rows scan more at the probes calibrated without them.
    assert found.rows_scanned_over_trained > 1.0
    # A raise to every list covers every row of the exact top 10.
    monkeypatch.setattr(settings, "content_recall_probe_growth", 1e6)
    every_list = rig.transition(real.rows(trained), real, kept, queries, seed=0)
    assert (every_list.before, every_list.after) == (found.before, 1.0)
    # Calibrated: the lists the probes of the training reach cover the target there.
    lone = real.rows(trained)
    again = rig.transition(lone, lone, np.arange(len(trained)), queries, seed=0)
    assert again.before >= gates.RECALL and again.rows_scanned_over_trained == 1.0


def test_the_recall_check_raises_a_slices_probes_by_its_growth_up_to_every_list(
    monkeypatch,
) -> None:
    monkeypatch.setattr(settings, "content_recall_probe_growth", 1.5)

    assert [rig.raised(p, 70) for p in (1, 4, 5, 50, 69, 70)] == [2, 6, 8, 70, 70, 70]


def test_a_row_added_after_a_training_joins_its_nearest_stored_centre(monkeypatch) -> None:
    monkeypatch.setattr(settings, "content_list_rows", 40)
    monkeypatch.setattr(settings, "content_list_min_rows", 4)
    vectors, _, _ = _planted(np.random.default_rng(2))
    values, _ = corpus.int8_rows(vectors)
    lists = rig.train_lists(values[:2000], seed=0)

    found = rig.listed(lists, values[2000:])

    scores = values[2000:].astype(np.float64) @ lists.centres.astype(np.float64).T
    assert list(found) == [int(lists.ids[i]) for i in scores.argmax(axis=1)]
    # A training's own rows sit on the lists it assigned them.
    assert (rig.listed(lists, values[:2000]) == lists.rows).mean() > 0.95


def test_of_the_ways_a_transition_goes_the_worst_is_the_one_with_the_lowest_after(
    monkeypatch,
) -> None:
    # Tenfold growth in write order, then in random order: the first way has the lower
    # `before`, the second the lower `after`, which alone fails the gate.
    ways = iter([rig.Transition(0.90, 0.97, 3, 1.0), rig.Transition(0.93, 0.94, 3, 1.0)])

    def transition(trained, now, kept, queries, *, seed):
        return next(ways, rig.Transition(0.96, 0.99, 1, 1.0))

    monkeypatch.setattr(rig, "transition", transition)
    real = rig.Slice(np.zeros((160, 4), dtype=np.int8), np.ones(160, dtype=np.float32))

    found = rig.transitions(real, np.zeros((1, 4)), seed=0)

    assert found[rig.TENFOLD] == rig.Transition(0.93, 0.94, 3, 1.0)
    section = {"transitions": {name: asdict(t) for name, t in found.items()}}
    checks = {c.name: c for c in gates.transitions(section, gates.Model()).checks}
    assert checks[rig.TENFOLD].verdict == "fail"
    assert checks[rig.FIRST_HOUR].verdict == "pass"


def test_kept_names_each_held_rows_place_in_the_training() -> None:
    trained = np.asarray([2, 5, 7])

    assert list(rig._kept(trained, np.asarray([1, 2, 5, 6, 7, 9]))) == [-1, 0, 1, -1, 2, -1]


def _inputs(tmp_path, rng: np.random.Generator, n: int = 1600, dims: int = 16) -> list[str]:
    """The transitions command's arguments for `n` rows of 100 documents, a language label
    a row, the same rows at 24 dimensions and 40 renamed chunks."""
    vectors, _, queries = _planted(rng, dims)
    vectors = vectors[rng.permutation(len(vectors))[:n]]
    wide = np.concatenate([vectors, _unit(rng.normal(size=(n, 8))) * 0.1], axis=1)
    files = {
        "vectors": vectors,
        "real-queries": queries,
        "real-documents": np.arange(n) // (n // 100),
        "languages": (rng.random(n) < 0.05).astype(np.int64),
        "wide-vectors": _unit(wide),
        "wide-queries": _unit(rng.normal(size=(len(queries), dims + 8))),
    }
    argv = ["transitions"]
    for name, array in files.items():
        path = tmp_path / f"{name}.npy"
        np.save(path, array)
        argv += [f"--{name}", str(path)]
    renamed = tmp_path / "renamed.npz"
    np.savez(renamed, rows=np.arange(0, n, n // 40), vectors=_unit(rng.normal(size=(40, dims))))
    return [*argv, "--renamed", str(renamed), "--queries", "20"]


def test_the_transitions_command_writes_each_transition_whose_input_is_given(tmp_path) -> None:
    argv = _inputs(tmp_path, np.random.default_rng(3))
    out = tmp_path / "transitions.json"

    assert cli.main([*argv, "--out", str(out)]) == 0

    section = json.loads(out.read_text())["transitions"]
    assert list(section) == list(gates.TRANSITIONS)
    for figures in section.values():
        assert set(figures) == {"before", "after", "p_calibrated", "rows_scanned_over_trained"}
        assert 0.0 <= figures["before"] <= figures["after"] <= 1.0
        assert figures["p_calibrated"] >= 1
    # The section is what the gate reads.
    found = gates.transitions(json.loads(out.read_text()), gates.Model())
    assert {c.name for c in found.checks} == set(gates.TRANSITIONS)
    assert "not measured" not in {c.detail for c in found.checks}

    # Without a language label a row, that transition is left out, and the gate fails it.
    at = argv.index("--languages")
    assert cli.main([*argv[:at], *argv[at + 2 :], "--out", str(out)]) == 0
    section = json.loads(out.read_text())["transitions"]
    assert rig.LANGUAGES not in section and len(section) == len(gates.TRANSITIONS) - 1
    found = gates.transitions({"transitions": section}, gates.Model())
    languages = next(c for c in found.checks if c.name == rig.LANGUAGES)
    assert (found.verdict, languages.verdict, languages.detail) == ("fail", "fail", "not measured")


@pytest.mark.parametrize(
    ("flag", "array", "why"),
    [
        ("--real-documents", np.arange(5), "holds 5 documents, the vectors 1,600 rows"),
        ("--languages", np.zeros(7), "holds 7 labels, the vectors 1,600 rows"),
        ("--real-queries", np.zeros((3, 9)), "are 9 wide, their vectors 16"),
    ],
)
def test_the_transitions_command_refuses_inputs_of_another_shape(tmp_path, flag, array, why):
    argv = _inputs(tmp_path, np.random.default_rng(4))
    bad = tmp_path / "bad.npy"
    np.save(bad, array)
    argv[argv.index(flag) + 1] = str(bad)

    with pytest.raises(SystemExit, match=why):
        cli.main([*argv, "--out", str(tmp_path / "out.json")])
    at = argv.index("--wide-queries")
    with pytest.raises(SystemExit, match="go together"):
        cli.main([*argv[:at], *argv[at + 2 :], "--out", str(tmp_path / "out.json")])


def test_a_documents_rows_share_the_shard_its_key_places_it_on() -> None:
    documents = np.repeat(np.arange(60), 3)

    shards = rig.placed(documents, 3)

    want = [content_directory.doc_bucket(doc_address(str(d)), 3) for d in range(60)]
    assert list(shards) == [w for w in want for _ in range(3)]
    assert set(shards.tolist()) == {0, 1, 2}


def test_a_slice_over_shards_is_judged_against_the_same_slice_lone(monkeypatch) -> None:
    monkeypatch.setattr(settings, "content_list_rows", 40)
    monkeypatch.setattr(settings, "content_list_min_rows", 4)
    monkeypatch.setattr(fits, "RESAMPLES", 50)
    vectors, _, queries = _planted(np.random.default_rng(5))
    real = rig.Slice(*corpus.int8_rows(vectors))

    spread = rig.across_shards(real, rig.placed(np.arange(len(vectors)), 3), queries, seed=0)

    assert 0.0 < spread.recall <= 1.0 and spread.lone >= gates.RECALL
    assert spread.interval[0] <= spread.interval[1]
    # On one shard the slice is the lone one, trained and probed alike.
    one = rig.across_shards(real, np.zeros(len(vectors), dtype=np.int64), queries, seed=0)
    assert one.recall == pytest.approx(one.lone) and one.lone == spread.lone
    assert one.interval == pytest.approx((0.0, 0.0), abs=1e-6)


def test_a_slice_whose_added_rows_land_far_from_its_centres_drifts(monkeypatch) -> None:
    monkeypatch.setattr(settings, "content_list_rows", 40)
    monkeypatch.setattr(settings, "content_list_min_rows", 4)
    vectors, _, queries = _planted(np.random.default_rng(1))
    real = rig.Slice(*corpus.int8_rows(vectors))

    # The last 300 rows, the loose cluster far from the rest, are the inserts.
    found = rig.drift(real, queries, 300, seed=0)

    assert found.fresh - found.after_30_days > gates.DRIFT_MAX
    section = {"vector_growth": {"drift": asdict(found)}}
    checks = {c.name: c for c in gates.vector_growth(section, gates.Model()).checks}
    assert checks["recall after 30 days"].verdict == "fail"
    # With no inserts the centres are the fresh ones.
    none = rig.drift(real, queries, 0, seed=0)
    assert none.fresh == none.after_30_days


def test_the_drift_inserts_stop_short_of_the_growth_that_makes_a_training_due(
    monkeypatch,
) -> None:
    trained: list[int] = []

    def transition(before, now, kept, queries, *, seed):
        trained.append(len(before.values))
        return rig.Transition(0.96, 0.99, 1, 1.0)

    monkeypatch.setattr(rig, "transition", transition)
    monkeypatch.setattr(rig, "fresh", lambda slice_, queries, *, seed: 0.97)
    real = rig.Slice(np.zeros((1001, 4), dtype=np.int8), np.ones(1001, dtype=np.float32))

    assert rig.drift(real, np.zeros((1, 4)), 1e9, seed=0) == rig.Drift(0.97, 0.96)
    rig.drift(real, np.zeros((1, 4)), 120.7, seed=0)
    monkeypatch.setattr(settings, "content_retrain_growth", 4.0)
    rig.drift(real, np.zeros((1, 4)), 1e9, seed=0)

    # At growth 2 the 1,001 rows hold 501 trained and 500 inserted, short of the 1,002 rows
    # that make a training due.
    assert trained == [501, 881, 251]
