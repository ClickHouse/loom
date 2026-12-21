"""The usage prior of the `catalog` section: each card's share of the caller's own reads,
and how far a share moves a card among those the query does not name exactly."""

from __future__ import annotations

import random
from dataclasses import dataclass

import pytest

from server.knowledge.domain.catalog_usage import (
    PRIOR_CEILING,
    PRIOR_TOP,
    ReadKey,
    apply_prior,
    prior_window,
    usage_shares,
)
from server.settings import Settings

NS = "support"


@dataclass(frozen=True)
class _Card:
    name: str
    score: float
    exact: bool = False
    namespace: str = NS

    @property
    def place(self) -> tuple[str, ...]:
        return self.namespace, self.name

    @property
    def read_key(self) -> ReadKey:
        return self.namespace, f"source:{self.name}"


def _names(cards: list[_Card]) -> list[str]:
    return [c.name for c in cards]


def _ranked(n: int, *, top: float = 0.03, step: float = 0.0005) -> list[_Card]:
    """`n` cards `c00`… best first, each `step` below the one before."""
    return [_Card(f"c{i:02d}", top - i * step) for i in range(n)]


def test_each_cards_reads_are_a_share_of_the_most_read_cards() -> None:
    a, b = (NS, "source:a"), (NS, "source:b")
    assert usage_shares({}) == {}
    assert usage_shares({a: 4, b: 1}) == {a: 1.0, b: 0.25}
    assert usage_shares({a: 0}) == {}


def test_weight_0_and_no_reads_keep_the_order() -> None:
    cards = _ranked(5)
    everything = {c.read_key: 1.0 for c in cards}
    assert apply_prior(cards, everything, weight=0.0) == cards
    assert apply_prior(cards, {}, weight=PRIOR_CEILING) == cards


def test_no_card_gains_more_than_the_ceiling_of_the_best_score() -> None:
    """A card one hundredth past the ceiling's reach of the card above it stays below it
    with every read, and one just inside it rises, whatever weight is asked."""
    best = 0.03
    reach = PRIOR_CEILING * best
    for weight in (PRIOR_CEILING, 1.0):
        beyond = [_Card("top", best), _Card("read", best - reach * 1.01)]
        within = [_Card("top", best), _Card("read", best - reach * 0.99)]
        shares = {(NS, "source:read"): 1.0}
        assert _names(apply_prior(beyond, shares, weight=weight)) == ["top", "read"]
        assert _names(apply_prior(within, shares, weight=weight)) == ["read", "top"]


def test_a_card_past_the_window_is_never_lifted_and_keeps_its_place() -> None:
    cards = _ranked(PRIOR_TOP + 5, step=0.00001)
    last_in, first_out = cards[PRIOR_TOP - 1], cards[PRIOR_TOP]
    shares = {last_in.read_key: 1.0, first_out.read_key: 1.0}
    lifted = apply_prior(cards, shares, weight=PRIOR_CEILING)
    assert lifted[0] == last_in
    assert lifted[PRIOR_TOP:] == cards[PRIOR_TOP:]
    assert prior_window(cards) == cards[:PRIOR_TOP]


def test_an_exact_name_stays_first_when_another_card_has_every_read() -> None:
    named = _Card("named", 0.0, exact=True)
    cards = [named, *_ranked(4)]
    assert apply_prior(cards, {cards[-1].read_key: 1.0}, weight=PRIOR_CEILING)[0] == named
    assert apply_prior(cards, {c.read_key: 1.0 for c in cards}, weight=1.0)[0] == named
    # The exact names do not count against the window.
    assert prior_window([named, *_ranked(PRIOR_TOP)])[-1].name == f"c{PRIOR_TOP - 1:02d}"


def test_equal_scores_order_by_namespace_and_key() -> None:
    cards = [_Card("b", 0.02), _Card("a", 0.02, namespace="z"), _Card("a", 0.02)]
    shares = {(NS, "source:b"): 0.5, ("z", "source:a"): 0.5, (NS, "source:a"): 0.5}
    order = apply_prior(cards, shares, weight=PRIOR_CEILING)
    assert [(c.namespace, c.name) for c in order] == [(NS, "a"), (NS, "b"), ("z", "a")]


def test_the_order_is_a_function_of_the_inputs() -> None:
    pick = random.Random(11)
    cards = sorted(
        (_Card(f"c{i:02d}", round(pick.uniform(0.01, 0.03), 4)) for i in range(30)),
        key=lambda c: (-c.score, c.place),
    )
    shares = usage_shares({c.read_key: pick.randint(0, 9) for c in cards})
    first = apply_prior(cards, shares, weight=0.04)
    for _ in range(20):
        shuffled = dict(pick.sample(list(shares.items()), len(shares)))
        assert apply_prior(cards, shuffled, weight=0.04) == first


def test_the_ceiling_is_the_settings_bound() -> None:
    """Fails when the setting's wire bound and the ceiling the prior applies differ."""
    from annotated_types import Ge, Le

    field = Settings.model_fields["search_catalog_usage_prior_weight"]
    assert field.default == 0.0
    assert [m.le for m in field.metadata if isinstance(m, Le)] == [PRIOR_CEILING]
    assert [m.ge for m in field.metadata if isinstance(m, Ge)] == [0.0]


@pytest.mark.parametrize("weight", [0.01, 0.03, PRIOR_CEILING])
def test_a_card_read_most_rises_over_the_cards_its_lift_reaches(weight: float) -> None:
    cards = _ranked(PRIOR_TOP, step=0.0001)
    read = cards[10]
    lifted = apply_prior(cards, {read.read_key: 1.0}, weight=weight)
    passed = sum(1 for c in cards[:10] if c.score < read.score + weight * cards[0].score)
    assert lifted.index(read) == 10 - passed
