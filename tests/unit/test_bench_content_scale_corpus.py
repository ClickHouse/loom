"""bench/content_scale_corpus.py: the generator's documents the same in any batch and nested
across sizes, its vectors of record as the server makes them, its calibration on real sizes
below the held-out one, the access-group layouts and share draws, and the slice sampler.
Pure: no server."""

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


def test_layouts_deal_documents_into_groups_as_at_random() -> None:
    fixed = corpus.Layout("fixed", 100_000)
    proportional = corpus.Layout("proportional", 1001)

    assert fixed.groups == 4096
    assert corpus.Layout("fixed", 100).groups == 100
    assert proportional.groups == 101
    sizes = np.bincount([fixed.group_of(d) for d in range(100_000)], minlength=fixed.groups)
    # Dealt as at random: the sizes spread as a Poisson count's, with no clumping.
    assert sizes.std() <= 1.2 * np.sqrt(sizes.mean())
    # A namespace's documents (every eighth index, as the loader deals them) fill groups
    # of every residue, as at random (1 - e^-3 of them), not an eighth of the groups.
    filled = {fixed.group_of(d) for d in range(0, 100_000, 8)}
    assert {g % 8 for g in filled} == set(range(8))
    assert len(filled) >= 0.9 * fixed.groups
    rows = corpus.group_rows(corpus.Layout("fixed", 4, fixed_groups=2), [1, 2, 3, 4])
    assert set(rows) <= {0, 1}
    assert sum(rows.values()) == 10


def test_a_grant_reads_within_the_tolerance_of_its_share() -> None:
    layout = corpus.Layout("fixed", 20_000)
    counts = [len(d.texts) for d in corpus.documents(SMALL, 0, 20_000)]
    rows = corpus.group_rows(layout, counts)
    total = sum(rows.values())
    rng = np.random.default_rng(0)

    for f in (0.3, 0.1, 0.01):
        granted = corpus.grant(rows, f, rng)
        assert granted is not None
        held = sum(rows[g] for g in granted)
        assert abs(held - f * total) <= corpus.SHARE_TOLERANCE * f * total
        assert granted == sorted(set(granted))
    assert corpus.grant({0: 100}, 0.5, rng) is None


def test_draws_a_share_keep_the_standard_error_under_its_bound() -> None:
    assert corpus.draws_for(0.27) == 12
    assert corpus.draws_for(0.43) == 29
    assert corpus.draws_for(0.1) == corpus.MIN_DRAWS


def test_slices_are_drawn_from_each_size_and_age_and_read_at_every_share() -> None:
    slices = [
        corpus.Slice("a", 0, 5_000, 4_000),
        corpus.Slice("b", 0, 6_000, 100),
        corpus.Slice("c", 1, 7_000, 0),
        corpus.Slice("d", 1, 50_000, 10),
        corpus.Slice("e", 2, 900, 900),
    ]

    draws = corpus.sample_slices(slices, 1, np.random.default_rng(0))

    picked = {d.slice.namespace for d in draws}
    cells = {(s.decade, s.age) for s in slices if s.namespace in picked}
    assert cells == {(3, "new"), (3, "merged"), (4, "merged"), (2, "new")}
    assert len(picked) == 4
    for name in picked:
        assert [d.share for d in draws if d.slice.namespace == name] == list(corpus.SHARES)
    assert len(corpus.sample_slices(slices, 5, np.random.default_rng(0))) == 5 * len(corpus.SHARES)


def test_recall_interval_brackets_the_mean() -> None:
    mean, lo, hi = corpus.recall_interval([0.8, 0.9, 1.0, 1.0, 0.7] * 20)

    assert lo < mean < hi
    assert mean == pytest.approx(0.88)
    assert corpus.recall_interval([1.0, 1.0]) == (1.0, 1.0, 1.0)
    with pytest.raises(ValueError):
        corpus.recall_interval([])
