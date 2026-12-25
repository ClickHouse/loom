"""The usage prior of the `catalog` section of `search.query` (docs/features/unified-search.md,
Catalogue cards): a card the caller itself read from its start lately ranks higher among
the first cards a search shows it.

Each card's reads count against those of the card read most (`usage_shares`). A share
lifts a card's score by at most `PRIOR_CEILING` of the best card's score, and only the
first `PRIOR_TOP` cards the query does not name exactly move (`apply_prior`): a card it
names exactly stays ahead of every other, and the cards past them keep their places.

Pure: the caller reads the counts, of cards it already ranked and showed the caller.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Final, Protocol

USAGE_WINDOW_DAYS: Final = 30  # not a setting: how recent a read must be to count
PRIOR_TOP: Final = 20  # not a setting: the cards after the exact names the prior can move
# not a setting: the most a card's share of the best score can lift it, the bound of
# `search_catalog_usage_prior_weight`
PRIOR_CEILING: Final = 0.06

# A card as its reads are counted: its namespace and its receipt key.
ReadKey = tuple[str, str]


class Ranked(Protocol):
    """A card as the prior reorders it."""

    @property
    def exact(self) -> bool:
        """The query names the card exactly."""
        ...

    @property
    def score(self) -> float:
        """Its score in the section's ranking."""
        ...

    @property
    def place(self) -> tuple[str, ...]:
        """Its order among cards of equal score."""
        ...

    @property
    def read_key(self) -> ReadKey:
        """The card a read of it counts under."""
        ...


def usage_shares(reads: Mapping[ReadKey, int]) -> dict[ReadKey, float]:
    """Each card's reads over those of the card read most, in (0, 1]; {} when none was
    read."""
    most = max(reads.values(), default=0)
    return {card: n / most for card, n in reads.items() if n > 0} if most > 0 else {}


def _parts[R: Ranked](cards: Sequence[R]) -> tuple[list[R], list[R], list[R]]:
    """`cards` as the prior splits them: the exact names, its window (the first PRIOR_TOP
    of the others) and the cards past the window."""
    head = [c for c in cards if c.exact]
    rest = [c for c in cards if not c.exact]
    return head, rest[:PRIOR_TOP], rest[PRIOR_TOP:]


def prior_window[R: Ranked](cards: Sequence[R]) -> list[R]:
    """The cards the prior can move: the first PRIOR_TOP the query does not name exactly."""
    return _parts(cards)[1]


def apply_prior[R: Ranked](
    cards: Sequence[R], shares: Mapping[ReadKey, float], *, weight: float
) -> list[R]:
    """`cards`, exact names first then best first, after each card of the `prior_window`
    gains min(weight, PRIOR_CEILING) times the best score of `cards` times its share. The
    exact names keep the head, the cards past the window keep their places, and cards of
    equal score keep their `place` order."""
    lift = min(weight, PRIOR_CEILING) * max((c.score for c in cards), default=0.0)
    if lift <= 0 or not shares:
        return list(cards)
    head, window, past = _parts(cards)
    window.sort(key=lambda c: (-(c.score + lift * shares.get(c.read_key, 0.0)), c.place))
    return [*head, *window, *past]


__all__ = [
    "PRIOR_CEILING",
    "PRIOR_TOP",
    "USAGE_WINDOW_DAYS",
    "Ranked",
    "ReadKey",
    "apply_prior",
    "prior_window",
    "usage_shares",
]
