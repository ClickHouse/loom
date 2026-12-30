"""bench/content_scale_corpus.py: the generator's documents the same in any batch and nested
across sizes, its vectors of record as the server makes them, its calibration on real sizes
below the held-out one, the layout's namespace-wide documents and access groups, the
proportional layout's group count, and the share draws. Pure: no server."""

from __future__ import annotations

import numpy as np
import pytest

from bench import content_scale_corpus as corpus
from server.knowledge.domain import content_vectors

SMALL = corpus.Spec(seed=7, dims=16, topics=64, words=12)


def _same(a: corpus.Document, b: corpus.Document) -> bool:
    return (a.index, a.topic, a.texts) == (b.index, b.topic, b.texts) and np.array_equal(
        a.vectors, b.vectors
    )


def test_documents_are_the_same_in_any_batch_and_nested_across_sizes() -> None:
    by_three = [d for batch in corpus.batches(SMALL, 20, 3) for d in batch]
    by_seven = [d for batch in corpus.batches(SMALL, 20, 7) for d in batch]
    smaller = [d for batch in corpus.batches(SMALL, 11, 4) for d in batch]

    assert [d.index for d in by_three] == list(range(20))
    assert all(_same(a, b) for a, b in zip(by_three, by_seven, strict=True))
    assert all(_same(a, b) for a, b in zip(smaller, by_three[:11], strict=False))
    assert [len(b) for b in corpus.batches(SMALL, 20, 7)] == [7, 7, 6]
    with pytest.raises(ValueError):
        next(corpus.batches(SMALL, 5, 0))


def test_a_document_holds_unit_chunks_with_its_topics_word() -> None:
    docs = list(corpus.documents(SMALL, 0, 2000))

    assert np.mean([len(d.texts) for d in docs]) == pytest.approx(SMALL.chunks_mean, abs=0.2)
    for d in docs[:50]:
        assert d.vectors.shape == (len(d.texts), SMALL.dims)
        assert np.allclose(np.linalg.norm(d.vectors, axis=1), 1.0, atol=1e-5)
        assert all(corpus.topic_word(d.topic) in t.split() for t in d.texts)
        assert all(len(t.split()) == SMALL.words for t in d.texts)
        assert d.uri == f"ladder://doc/{d.index}"
    topics = np.bincount([d.topic for d in docs], minlength=SMALL.topics)
    assert topics[0] == topics.max()  # the Zipf skew's first topic is the most common


def test_a_documents_chunks_sit_nearer_its_topic_than_another() -> None:
    spec = corpus.Spec(seed=1, dims=256, topics=8, words=4)
    centres, _ = corpus._topic_table(spec.seed, spec.topics, spec.dims, spec.zipf)

    for d in corpus.documents(spec, 0, 30):
        nearest = np.argmax(d.vectors @ centres.T, axis=1)
        assert (nearest == d.topic).mean() >= 0.9


def test_queries_come_from_a_stream_of_their_own() -> None:
    q = corpus.query(SMALL, 0)

    assert q.vector.shape == (SMALL.dims,)
    assert q.text.split()[0] == corpus.topic_word(q.topic)
    assert len(q.text.split()) == corpus.QUERY_WORDS
    assert not np.allclose(q.vector, corpus.document(SMALL, 0).vectors[0])
    assert [x.text for x in corpus.queries(SMALL, 3)] == [
        corpus.query(SMALL, i).text for i in range(3)
    ]


def test_int8_rows_are_the_servers_vectors_of_record() -> None:
    rows = np.random.default_rng(0).standard_normal((50, 33)).astype(np.float32)
    rows[3] = 0.0

    values, scales = corpus.int8_rows(rows)

    for i, row in enumerate(rows):
        want = content_vectors.int8_of(row)
        assert np.array_equal(values[i], want.values)
        assert scales[i] == np.float32(want.scale)


def test_calibration_reads_only_the_real_sizes_below_the_held_out_one() -> None:
    real = {1e3: {"x": 10.0}, 2e3: {"x": 20.0}, 4e3: {"x": 999.0}}
    grid = [corpus.Spec(topics=t) for t in (1, 2, 3)]
    asked: list[float] = []

    def measure(spec: corpus.Spec, n: float) -> dict[str, float]:
        asked.append(n)
        return {"x": n / 100 * spec.topics / 2}

    best, sizes = corpus.calibrate(measure, real, grid, held_out=4e3)

    assert best.topics == 2
    assert sizes == [1e3, 2e3]
    assert 4e3 not in asked
    with pytest.raises(ValueError, match="below the held-out"):
        corpus.calibrate(measure, real, grid, held_out=1e3)
    with pytest.raises(ValueError, match="empty grid"):
        corpus.calibrate(measure, real, [], held_out=4e3)


def test_a_chunks_words_are_the_vocabularys() -> None:
    doc = corpus.document(SMALL, 3)

    assert all(
        w in set(corpus._vocabulary()) or w == corpus.topic_word(doc.topic)
        for t in doc.texts
        for w in t.split()
    )
    assert corpus._vocabulary()[:3] == [corpus.word(i) for i in range(3)]


def test_layouts_deal_documents_into_groups_as_at_random() -> None:
    layout = corpus.Layout(100_000)

    assert layout.groups == 4096
    assert corpus.Layout(100).groups == 100
    groups = [layout.group_of(d) for d in range(100_000)]
    dealt = [g for g in groups if g is not None]
    sizes = np.bincount(dealt, minlength=layout.groups)
    # Dealt as at random: the sizes spread as a Poisson count's, with no clumping.
    assert sizes.std() <= 1.2 * np.sqrt(sizes.mean())
    # A namespace's documents (every tenth index, as the loader deals the last namespaces)
    # fill groups of every residue, as at random, not a tenth of the groups.
    filled = {layout.group_of(d) for d in range(0, 100_000, 10)} - {None}
    assert {g % 10 for g in filled} == set(range(10))
    assert len(filled) >= 0.9 * layout.groups


def test_one_document_in_wide_every_is_namespace_wide_whatever_its_group() -> None:
    layout = corpus.Layout(400_000)

    wide = [d for d in range(400_000) if layout.group_of(d) is None]

    assert len(wide) == pytest.approx(400_000 / corpus.WIDE_EVERY, rel=0.15)
    # The pick is independent of the group the mix would deal: the picked documents' groups
    # are as spread as any documents'.
    assert len({corpus._mix(d) % layout.groups for d in wide}) >= 0.9 * len(wide)
    assert corpus.Layout(10, wide_every=1).group_of(3) is None


def test_the_proportional_layout_holds_one_group_a_per_group_documents() -> None:
    found = [corpus.proportional_layout(n) for n in (1, 10, 11, 800)]

    assert [layout.groups for layout in found] == [1, 1, 2, 800 // corpus.PER_GROUP]
    assert {layout.wide_every for layout in found} == {corpus.WIDE_EVERY}


def test_group_rows_count_the_namespace_wide_rows_apart() -> None:
    layout = corpus.Layout(4, fixed_groups=2, wide_every=10**9)

    rows, wide = corpus.group_rows(layout, [1, 2, 3, 4])

    assert set(rows) <= {0, 1}
    assert sum(rows.values()) == 10 and wide == 0
    rows, wide = corpus.group_rows(corpus.Layout(4, wide_every=1), [1, 2, 3, 4])
    assert (rows, wide) == ({}, 10)


def test_a_grant_reads_within_the_tolerance_of_its_share() -> None:
    layout = corpus.Layout(20_000)
    counts = [len(d.texts) for d in corpus.documents(SMALL, 0, 20_000)]
    rows, wide = corpus.group_rows(layout, counts)
    total = sum(rows.values()) + wide
    rng = np.random.default_rng(0)

    for f in (0.3, 0.1, 0.01, 0.001):
        granted = corpus.grant(rows, f, rng, held=wide)
        assert granted is not None
        held = wide + sum(rows[g] for g in granted)
        assert abs(held - f * total) <= corpus.SHARE_TOLERANCE * f * total
        assert granted == sorted(set(granted))
    assert corpus.grant({0: 100}, 0.5, rng) is None
    # Namespace-wide rows already at the share need no group; past it, none reaches it.
    assert corpus.grant({0: 100, 1: 100}, 0.5, rng, held=200) == []
    assert corpus.grant({0: 100, 1: 100}, 0.1, rng, held=200) is None
