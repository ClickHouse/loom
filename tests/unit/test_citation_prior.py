"""The citation prior's reorder: only free hits move, within the slots free hits held and
within their literal runs, by a base that keeps the list's order when nothing is cited,
and a credit decides a tie."""

from __future__ import annotations

from dataclasses import dataclass

from server.knowledge.domain.citation_prior import Key, reorder


@dataclass(frozen=True)
class Hit:
    uri: str
    score: float
    rerank_score: float | None = None
    pinned: bool = False
    literal: bool = False


def _key(hit: Hit) -> Key:
    return ("document", "kb", hit.uri)


def _ranked(hits: list[Hit], credits: dict[str, int], prior: float = 0.5) -> list[tuple[str, bool]]:
    counts = {_key(Hit(uri, 0.0)): n for uri, n in credits.items()}
    ranked = reorder(
        hits,
        counts,
        prior,
        key=_key,
        score=lambda h: h.score if h.rerank_score is None else h.rerank_score,
        pinned=lambda h: h.pinned,
        literal=lambda h: h.literal,
    )
    return [(h.uri, credited) for h, credited in ranked]


def test_a_prior_of_zero_keeps_the_very_hits_and_marks_none() -> None:
    hits = [Hit("a", 0.9), Hit("b", 0.5)]
    ranked = reorder(
        hits,
        {_key(hits[1]): 4},
        0.0,
        key=_key,
        score=lambda h: h.score,
        pinned=lambda h: h.pinned,
        literal=lambda h: h.literal,
    )
    assert [h for h, _ in ranked] == hits and all(
        h is o for (h, _), o in zip(ranked, hits, strict=True)
    )
    assert not any(credited for _, credited in ranked)


def test_no_credit_keeps_the_order_and_marks_none() -> None:
    hits = [Hit("a", 0.9), Hit("b", 0.95), Hit("c", 0.1)]  # b above a: not by score
    assert _ranked(hits, {}) == [("a", False), ("b", False), ("c", False)]
    assert _ranked(hits, {"z": 3}) == [("a", False), ("b", False), ("c", False)]
    pinned = [Hit("a", 0.2), Hit("g", 0.0, pinned=True), Hit("b", 0.1)]
    assert _ranked(pinned, {"g": 3}) == [("a", False), ("g", False), ("b", False)]


def test_a_tie_goes_to_the_credited_hit() -> None:
    assert _ranked([Hit("a", 0.6), Hit("b", 0.6)], {"b": 3}) == [("b", True), ("a", False)]


def test_a_credited_hit_passes_only_what_its_raised_base_beats() -> None:
    """0.5 raised by half at most is 0.75: below 0.9, above 0.7."""
    hits = [Hit("a", 0.9), Hit("b", 0.7), Hit("c", 0.5)]
    assert _ranked(hits, {"c": 2}) == [("a", False), ("c", True), ("b", False)]


def test_the_raise_is_relative_to_the_most_credited_hit() -> None:
    """At most credits 4, a hit with 1 is raised by an eighth at prior 0.5."""
    hits = [Hit("a", 0.6), Hit("b", 0.55), Hit("c", 0.38)]
    assert _ranked(hits, {"b": 1, "c": 4}) == [("b", True), ("a", False), ("c", True)]


def test_pinned_hits_keep_their_slots_and_carry_no_reason() -> None:
    hits = [
        Hit("a", 0.9),
        Hit("g", 0.0, pinned=True),
        Hit("b", 0.5),
        Hit("lowered", 0.8, pinned=True),
    ]
    assert _ranked(hits, {"b": 2, "g": 5, "lowered": 5}, prior=1.0) == [
        ("b", True),
        ("g", False),
        ("a", False),
        ("lowered", False),
    ]


def test_a_literal_run_boundary_is_never_crossed() -> None:
    """The literal matches lead whatever they scored; each run's base is its own."""
    hits = [
        Hit("l1", 0.2, literal=True),
        Hit("l2", 0.1, literal=True),
        Hit("n1", 0.9),
        Hit("n2", 0.8),
    ]
    assert _ranked(hits, {"n2": 9}, prior=1.0) == [
        ("l1", False),
        ("l2", False),
        ("n2", True),
        ("n1", False),
    ]
    assert _ranked(hits, {"n2": 9}, prior=0.1) == [
        ("l1", False),
        ("l2", False),
        ("n1", False),
        ("n2", True),
    ]
    assert _ranked(hits, {"l2": 9, "n2": 9}, prior=1.0)[:2] == [("l2", True), ("l1", False)]


def test_a_reranked_list_moves_by_the_rerank_score() -> None:
    """The fused scores say b first; the reranker ordered a first, and its score decides."""
    hits = [Hit("a", 0.01, rerank_score=0.9), Hit("b", 0.03, rerank_score=0.5)]
    assert _ranked(hits, {"b": 1}) == [("a", False), ("b", True)]
    assert _ranked(hits, {"b": 1}, prior=1.0) == [("b", True), ("a", False)]


def test_a_negative_score_floors_at_zero_and_the_tie_goes_to_credits() -> None:
    hits = [Hit("a", 0.4), Hit("b", -0.2), Hit("c", -0.5)]
    assert _ranked(hits, {"c": 1}) == [("a", False), ("c", True), ("b", False)]


def test_a_later_higher_score_is_bounded_by_the_score_above_it() -> None:
    """A hit served below one that scored less keeps the base of the one above, so an
    uncredited hit never passes the hit above it."""
    hits = [Hit("a", 0.5), Hit("b", 0.4), Hit("c", 0.9)]
    assert _ranked(hits, {"b": 1}, prior=0.1) == [("a", False), ("b", True), ("c", False)]
