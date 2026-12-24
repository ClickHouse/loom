"""Extractor audits (docs/architecture/links.md#extractor-audits): the Wilson score
interval of one extractor version's labelled samples, the verdict it gives against the
precision floor, the authority the version's links serve at, and how many more correct
labels would make them serve strong. The serving state is a function of the labels, the
floor and the extractor's origin alone, never stored, so a changed floor, an erased label
or a new version takes effect at the next read. Pure."""

from __future__ import annotations

import functools
import math
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from typing import Final, Literal

Origin = Literal["default", "deployment"]
ServedAs = Literal["strong", "lead"]

Z_95: Final = 1.96  # not a setting: the 95% interval the audit reports
# not a setting: the most correct labels `labels_to_promote` looks for; past it the floor
# cannot be reached (a floor of 1.0)
LABELS_TO_PROMOTE_MAX: Final = 1_000_000


def wilson(correct: int, n: int, z: float = Z_95) -> tuple[float, float] | None:
    """The Wilson score interval of `correct` of `n`; None at n == 0, which every caller
    reads as undecided (a fresh extractor has no label)."""
    if n == 0:
        return None
    p = correct / n
    z2 = z * z
    centre = p + z2 / (2 * n)
    margin = z * math.sqrt(p * (1 - p) / n + z2 / (4 * n * n))
    scale = 1 + z2 / n
    # Clamped: at no correct label rounding can leave the lower bound a hair under 0.
    return max(0.0, (centre - margin) / scale), min(1.0, (centre + margin) / scale)


class Verdict(StrEnum):
    PASSING = "passing"
    UNDECIDED = "undecided"
    BELOW_FLOOR = "below_floor"


def verdict(correct: int, incorrect: int, *, floor: float, min_labels: int) -> Verdict:
    """`passing` once the version has `min_labels` labels and the interval's lower bound
    reaches `floor`; `below_floor` once it has them and both the lower bound and the
    observed precision are under it; `undecided` otherwise."""
    n = correct + incorrect
    bounds = wilson(correct, n)
    if bounds is None or n < min_labels:
        return Verdict.UNDECIDED
    if bounds[0] >= floor:
        return Verdict.PASSING
    return Verdict.BELOW_FLOOR if correct / n < floor else Verdict.UNDECIDED


def _weak(origin: Origin, v: Verdict) -> bool:
    """Whether a version of `origin` whose labels give `v` serves leads: a deployment
    extractor until it passes, a default one while it is below the floor."""
    return v is not Verdict.PASSING if origin == "deployment" else v is Verdict.BELOW_FLOOR


def _labels_until(correct: int, incorrect: int, reached: Callable[[int, int], bool]) -> int | None:
    """The least k >= 0 such that `reached(correct + k, n + k)`, k more correct labels;
    None when it holds already, or at no k up to LABELS_TO_PROMOTE_MAX. Once it holds it
    holds for every larger k, so a binary search finds k."""
    n = correct + incorrect
    hi = LABELS_TO_PROMOTE_MAX
    if reached(correct, n) or not reached(correct + hi, n + hi):
        return None
    lo = 0
    while lo < hi:
        mid = (lo + hi) // 2
        if reached(correct + mid, n + mid):
            hi = mid
        else:
            lo = mid + 1
    return lo


# Kept by its arguments: a serving index computes it for every extractor version of an
# org, and most versions share their counts (a fresh one has none).
@functools.lru_cache(maxsize=4_096)
def labels_to_promote(
    origin: Origin, correct: int, incorrect: int, *, floor: float, min_labels: int
) -> int | None:
    """The least k >= 0 such that k more correct labels make the version serve strong
    links (`serving_of`): those that pass a deployment extractor, those that lift a
    default one's share of correct labels to the floor. None when it serves strong links
    already, or when no k up to LABELS_TO_PROMOTE_MAX does. Each correct label raises both
    the lower bound and the share, so once a k promotes it every larger one does."""

    def strong(c: int, n: int) -> bool:
        return not _weak(origin, verdict(c, n - c, floor=floor, min_labels=min_labels))

    return _labels_until(correct, incorrect, strong)


@dataclass(frozen=True, slots=True)
class Serving:
    """One extractor version's audit and the authority its links serve at."""

    origin: Origin
    verdict: Verdict
    serving: ServedAs
    correct: int
    incorrect: int
    lower: float | None  # None with no label yet
    upper: float | None
    # More correct labels after which its links serve strong (`labels_to_promote`).
    labels_to_promote: int | None

    @property
    def labels(self) -> int:
        return self.correct + self.incorrect


def serving_of(
    origin: Origin, correct: int, incorrect: int, *, floor: float, min_labels: int
) -> Serving:
    """The version's audit: a deployment extractor serves strong links only once it
    passes, a default extractor serves them until its labels show it below the floor."""
    v = verdict(correct, incorrect, floor=floor, min_labels=min_labels)
    bounds = wilson(correct, correct + incorrect)
    return Serving(
        origin=origin,
        verdict=v,
        serving="lead" if _weak(origin, v) else "strong",
        correct=correct,
        incorrect=incorrect,
        lower=bounds[0] if bounds else None,
        upper=bounds[1] if bounds else None,
        labels_to_promote=labels_to_promote(
            origin, correct, incorrect, floor=floor, min_labels=min_labels
        ),
    )
