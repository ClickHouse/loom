"""The citation prior's reorder: only free hits move, within their runs between pinned
hits and the edges of the parts the served order keeps whole, by a weight of their place that keeps the list's order when
nothing is cited, and a credit decides a tie."""

from __future__ import annotations

from dataclasses import dataclass

from server.knowledge.domain.citation_prior import Key, reorder

K = 60.0  # fusion's k by default (`search_fusion_rrf_k`)


@dataclass(frozen=True)
class Hit:
    uri: str
    level: float | None
    pinned: bool = False
    literal: bool = False
    machine: bool = False


def _key(hit: Hit) -> Key:
    return ("document", "kb", hit.uri)


def _ranked(hits: list[Hit], credits: dict[str, int], prior: float = 0.5) -> list[tuple[str, bool]]:
    counts = {_key(Hit(uri, 0.0)): n for uri, n in credits.items()}
    ranked = reorder(
        hits,
        counts,
        prior,
        key=_key,
        level=lambda h: h.level,
        pinned=lambda h: h.pinned,
        part=lambda h: (h.literal, h.machine),
        k=K,
    )
    return [(h.uri, credited) for h, credited in ranked]


def test_a_prior_of_zero_keeps_the_very_hits_and_marks_none() -> None:
    hits = [Hit("a", 0.9), Hit("b", 0.5)]
    ranked = reorder(
        hits,
        {_key(hits[1]): 4},
        0.0,
        key=_key,
        level=lambda h: h.level,
        pinned=lambda h: h.pinned,
        part=lambda h: (h.literal, h.machine),
        k=K,
    )
    assert [h for h, _ in ranked] == hits and all(
        h is o for (h, _), o in zip(ranked, hits, strict=True)
    )
    assert not any(credited for _, credited in ranked)


def test_no_credit_keeps_the_order_and_marks_none() -> None:
    hits = [Hit("a", 0.9), Hit("b", 0.95), Hit("c", 0.1)]  # b above a: not by level
    assert _ranked(hits, {}) == [("a", False), ("b", False), ("c", False)]
    assert _ranked(hits, {"z": 3}) == [("a", False), ("b", False), ("c", False)]
    pinned = [Hit("a", 0.2), Hit("g", 0.0, pinned=True), Hit("b", 0.1)]
    assert _ranked(pinned, {"g": 3}) == [("a", False), ("g", False), ("b", False)]


def test_a_tie_goes_to_the_credited_hit() -> None:
    """Hits of one level share a place, so any raise passes the uncredited one."""
    tied = [Hit("a", 0.6), Hit("b", 0.6)]
    assert _ranked(tied, {"b": 3}, prior=0.001) == [("b", True), ("a", False)]


def test_a_hit_with_no_level_ties_none() -> None:
    """A reranker that gives no score ordered these: b keeps the second place's weight."""
    unscored = [Hit("a", None), Hit("b", None)]
    assert _ranked(unscored, {"b": 3}, prior=0.01) == [("a", False), ("b", True)]


def test_a_credited_hit_passes_only_the_places_its_raised_weight_beats() -> None:
    """At prior 0.02 the third place weighs 1.02 / 63: above 1 / 62, below 1 / 61."""
    hits = [Hit("a", 0.9), Hit("b", 0.7), Hit("c", 0.5)]
    assert _ranked(hits, {"c": 2}, prior=0.02) == [("a", False), ("c", True), ("b", False)]
    assert _ranked(hits, {"c": 2}, prior=0.5) == [("c", True), ("a", False), ("b", False)]


def test_the_raise_is_relative_to_the_most_credited_hit() -> None:
    """One credit raises b by 0.02 when it is the most, enough to pass a; by 0.005 beside
    a hit with 4, which is not."""
    hits = [Hit("a", 0.9), Hit("b", 0.8), Hit("c", 0.7), Hit("d", 0.6), Hit("e", 0.5)]
    assert _ranked(hits, {"b": 1}, prior=0.02)[:2] == [("b", True), ("a", False)]
    assert _ranked(hits, {"b": 1, "e": 4}, prior=0.02) == [
        ("a", False),
        ("b", True),
        ("c", False),
        ("e", True),
        ("d", False),
    ]


def test_the_weight_follows_the_served_order_not_the_level() -> None:
    """A level does not weigh a hit, so a scale that is not monotone in the served order
    (a reranked head's fused scores) or that falls below 0 (a cross-encoder's logits)
    moves a credited hit no further than its place allows."""
    fused = [Hit("a", 0.030), Hit("b", 0.016), Hit("c", 0.033), Hit("d", 0.025)]
    assert _ranked(fused, {"d": 1}, prior=0.01) == [
        ("a", False),
        ("b", False),
        ("c", False),
        ("d", True),
    ]
    logits = [Hit("a", -0.3), Hit("b", -2.0), Hit("c", -5.0), Hit("d", -6.0)]
    assert _ranked(logits, {"d": 1}, prior=0.01)[3] == ("d", True)
    assert _ranked(logits, {"d": 1}, prior=1.0)[0] == ("d", True)


def test_pinned_hits_keep_their_slots_and_no_hit_crosses_them() -> None:
    """Free hits reorder only between pinned hits, so the order the steps that placed them
    set holds: b and d rise past a and c, and the most credited e passes nothing."""
    hits = [
        Hit("a", 0.9),
        Hit("b", 0.7),
        Hit("g", 0.0, pinned=True),
        Hit("c", 0.5),
        Hit("d", 0.4),
        Hit("lowered", 0.8, pinned=True),
        Hit("e", 0.3),
    ]
    assert _ranked(hits, {"b": 2, "d": 2, "e": 9, "g": 5, "lowered": 5}, prior=1.0) == [
        ("b", True),
        ("a", False),
        ("g", False),
        ("d", True),
        ("c", False),
        ("lowered", False),
        ("e", True),
    ]
    # Places restart at 1 past a pinned hit: at prior 0.0163 a second place (1.0163 / 62)
    # stays below the first (1 / 61), where a third would pass a second (1.0163 / 63).
    restart = [Hit("a", 0.9), Hit("g", 0.0, pinned=True), Hit("b", 0.5), Hit("c", 0.4)]
    assert _ranked(restart, {"c": 1}, prior=0.0163)[2:] == [("b", False), ("c", True)]


def test_a_literal_run_boundary_is_never_crossed() -> None:
    """The literal matches lead whatever they scored; each run's places start at 1."""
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
    assert _ranked(hits, {"n2": 9}, prior=0.01) == [
        ("l1", False),
        ("l2", False),
        ("n1", False),
        ("n2", True),
    ]
    assert _ranked(hits, {"l2": 9, "n2": 9}, prior=1.0)[:2] == [("l2", True), ("l1", False)]
    # A level the last literal hit shares with the first of the next run ties nothing.
    across = [Hit("l1", 0.9, literal=True), Hit("l2", 0.5, literal=True), Hit("n1", 0.5)]
    across += [Hit("n2", 0.4)]
    assert _ranked(across, {"n2": 1}, prior=0.01)[2:] == [("n1", False), ("n2", True)]


def test_a_demoted_passage_stays_below_the_rest() -> None:
    """Fails when the run joins the passages a search demoted to the others above them:
    the agent's m1 (2 / 63) would pass both people's passages (1 / 61, 1 / 62)."""
    hits = [Hit("h1", 0.9), Hit("h2", 0.8), Hit("m1", 0.95, machine=True)]
    assert _ranked(hits, {"m1": 2}, prior=1.0) == [("h1", False), ("h2", False), ("m1", True)]
    # Within the demoted block the prior moves them as any run.
    hits += [Hit("m2", 0.7, machine=True)]
    assert _ranked(hits, {"m2": 2}, prior=1.0)[2:] == [("m2", True), ("m1", False)]
