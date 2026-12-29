"""The growth fits of the content scale ladder (`bench/content_scale.py`). Pure: no I/O.

A figure measured at several sizes is fit as value = a_s · N^b: least squares of log(value)
on log(N) with one level a_s for each vector source and one slope b that every source
shares, so sources whose values sit at different levels cannot tilt the slope. The sources
are the held-out real vectors' nested prefixes, the generator's corpus and a self-hosted
model's vectors.

A point holds one record per query, and its figure is a statistic of the records: their
mean, or for the IVF path the rows it scans before the mean recall reaches a target
(`rows_for_recall`). One source's sizes are nested and share their queries, so its points
are not independent: the slope's 95% interval comes from a bootstrap over the queries, each
resample drawing each source's queries with replacement and computing every point of that
source from the same draw, not from the t-interval.

The generator's points join a fit only when its check passed (`generator_check`): a failed
or unchecked generator is never pooled with another source, and a fit of its points alone
is marked unproven. A figure at one size has its interval from the same bootstrap over the
queries (`interval`). Where the self-hosted model's vectors are measured at the generator's
nested sizes, the two slopes must agree within `SLOPE_TOLERANCE` (`same_slope`).

The planning line is the slope the cost model prices the IVF path's scanned rows at. A fit
whose interval's upper end passes it raises the line to that end, and the model's scan line
and total, which is the cost gate's fail line, are priced again at the raised slope
(`PlanningLine.against`).
"""

from __future__ import annotations

import math
from collections import defaultdict
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Literal

import numpy as np

REAL = "real"
GENERATOR = "generator"
SELF_HOSTED = "self-hosted"

MIN_POINTS = 3
MIN_SPAN = 10.0  # one source's points span at least a decade
RESAMPLES = 2000
ALPHA = 0.05
# The share of resamples a figure may be undefined in (a recall never reached) before the
# interval is withheld.
UNDEFINED_MAX = 0.01
# How far two sources' slopes over the same nested sizes may differ and still be one slope.
SLOPE_TOLERANCE = 0.05
# The figures the generator must predict at the held-out real size, and the filtered ones a
# generator that stands in for real vectors at the largest rung must predict too.
CODE_TOPS = (100, 200, 400, 1000, 2000)
GENERATOR_FIGURES = ("rows for recall 0.95", *(f"codes recall@{n}" for n in CODE_TOPS))
CALIBRATED = "calibrated below the held-out size"
FILTERED_CHECK_SHARES = (0.3, 0.1)
FILTERED_FIGURES = tuple(f"filtered rows for recall 0.95 at f={f:g}" for f in FILTERED_CHECK_SHARES)

Verdict = Literal["pass", "fail"]
Statistic = Callable[[np.ndarray], float]


@dataclass(frozen=True)
class Point:
    """One measured size of one source: `records` holds one row per query, in the order the
    source's other sizes hold the same queries."""

    source: str
    n: float
    records: np.ndarray


@dataclass(frozen=True)
class Check:
    name: str
    verdict: Verdict
    detail: str


def mean(records: np.ndarray) -> float:
    return float(np.mean(records))


def column_mean(j: int) -> Statistic:
    """The mean of column `j` of records with one row a query (the codes' recall at the
    `j`th top N)."""

    def stat(records: np.ndarray) -> float:
        return float(np.mean(records[:, j]))

    return stat


def rows_for_recall(target: float) -> Statistic:
    """The mean rows scanned at the fewest probes whose mean recall over the queries reaches
    `target`, from records shaped (queries, 2, probes): each query's recall and rows scanned
    after each probed list. Infinite when every list probed does not reach it."""

    def stat(records: np.ndarray) -> float:
        recall = records[:, 0, :].mean(axis=0)
        reached = np.flatnonzero(recall >= target - 1e-12)
        if not len(reached):
            return math.inf
        return float(records[:, 1, reached[0]].mean())

    return stat


def draws_mean(stat: Statistic) -> Statistic:
    """The mean of `stat` over reader draws stacked on axis 1 of records shaped (queries,
    draws, ...). A cell's draws share their queries, so a bootstrap that resamples the
    queries resamples every draw with them."""

    def mean_over(records: np.ndarray) -> float:
        return float(np.mean([stat(records[:, k]) for k in range(records.shape[1])]))

    return mean_over


def shared_slope(
    values: Sequence[tuple[str, float, float]],
) -> tuple[float, dict[str, float]] | None:
    """The slope and each source's log level of the least-squares fit of log(value) on
    log(n) with one level a source, from (source, n, value) rows; None when no source has
    two sizes."""
    by: dict[str, list[tuple[float, float]]] = defaultdict(list)
    for source, n, v in values:
        by[source].append((math.log(n), math.log(v)))
    sxx = sxy = 0.0
    centres: dict[str, tuple[float, float]] = {}
    for source, xy in by.items():
        xm = sum(x for x, _ in xy) / len(xy)
        ym = sum(y for _, y in xy) / len(xy)
        centres[source] = (xm, ym)
        sxx += sum((x - xm) ** 2 for x, _ in xy)
        sxy += sum((x - xm) * (y - ym) for x, y in xy)
    if sxx <= 0:
        return None
    b = sxy / sxx
    return b, {s: ym - b * xm for s, (xm, ym) in centres.items()}


@dataclass(frozen=True)
class SlopeFit:
    figure: str
    status: str  # "fit", or "not fit: <why>"
    b: float | None = None
    interval: tuple[float, float] | None = None
    levels: Mapping[str, float] = field(default_factory=dict)  # each source's a_s
    points: tuple[tuple[str, float, float], ...] = ()
    left_out: tuple[str, ...] = ()  # sources kept out of the fit, with why
    proven: bool = True
    resamples: int = 0
    undefined: int = 0


def pool(points: Sequence[Point], generator_passed: bool) -> tuple[list[Point], list[str]]:
    """The points a fit may pool, and why any source was kept out: a generator whose check
    did not pass is never pooled with another source."""
    sources = {p.source for p in points}
    if generator_passed or GENERATOR not in sources or sources == {GENERATOR}:
        return list(points), []
    kept = [p for p in points if p.source != GENERATOR]
    return kept, [f"{GENERATOR}: its check did not pass, so it is not pooled"]


def _figures(
    points: Sequence[Point], statistic: Statistic, draws: Mapping[str, np.ndarray] | None
) -> list[tuple[str, float, float]]:
    out = []
    for p in points:
        records = p.records if draws is None else p.records[draws[p.source]]
        out.append((p.source, p.n, statistic(records)))
    return out


def _usable(values: Sequence[tuple[str, float, float]]) -> bool:
    return all(n > 0 and math.isfinite(v) and v > 0 for _, n, v in values)


def _queries(points: Sequence[Point]) -> dict[str, int]:
    """Each source's query count; ValueError when two sizes of a source hold different
    counts, which cannot be the same queries."""
    counts: dict[str, int] = {}
    for p in points:
        q = len(p.records)
        if counts.setdefault(p.source, q) != q:
            raise ValueError(f"{p.source}'s sizes hold {counts[p.source]} and {q} queries")
    return counts


def _span_ok(points: Sequence[Point]) -> bool:
    by: dict[str, list[float]] = defaultdict(list)
    for p in points:
        by[p.source].append(p.n)
    return any(max(ns) / min(ns) >= MIN_SPAN for ns in by.values())


def fit(
    figure: str,
    points: Sequence[Point],
    *,
    statistic: Statistic = mean,
    generator_passed: bool = False,
    resamples: int = RESAMPLES,
    seed: int = 0,
) -> SlopeFit:
    """The shared-slope fit of `figure` over `points`, with its bootstrap interval over the
    queries (the module docstring)."""
    pooled, left_out = pool(points, generator_passed)
    proven = generator_passed or {p.source for p in pooled} != {GENERATOR}
    values = _figures(pooled, statistic, None)
    base = SlopeFit(figure, "", points=tuple(values), left_out=tuple(left_out), proven=proven)
    if len(values) < MIN_POINTS:
        return replace(base, status=f"not fit: {len(values)} points, {MIN_POINTS} needed")
    if not _usable(values):
        return replace(base, status="not fit: a point's figure is not a positive number")
    if not _span_ok(pooled):
        return replace(base, status="not fit: no source's points span a decade")
    found = shared_slope(values)
    if found is None:
        return replace(base, status="not fit: no source has two sizes")
    b, logs = found
    counts = _queries(pooled)
    rng = np.random.default_rng(seed)
    slopes: list[float] = []
    for _ in range(resamples):
        draws = {s: rng.integers(0, q, q) for s, q in counts.items()}
        drawn = _figures(pooled, statistic, draws)
        refit = shared_slope(drawn) if _usable(drawn) else None
        if refit is not None:
            slopes.append(refit[0])
    undefined = resamples - len(slopes)
    interval = None
    if slopes and undefined <= UNDEFINED_MAX * resamples:
        lo, hi = np.quantile(slopes, [ALPHA / 2, 1 - ALPHA / 2])
        interval = (round(float(lo), 4), round(float(hi), 4))
    return replace(
        base,
        status="fit",
        b=round(b, 4),
        interval=interval,
        levels={s: math.exp(v) for s, v in logs.items()},
        resamples=len(slopes),
        undefined=undefined,
    )


def interval(
    records: np.ndarray, statistic: Statistic, *, resamples: int = RESAMPLES, seed: int = 0
) -> tuple[float, float]:
    """The 95% interval of `statistic` over `records`, one row a query, from a bootstrap
    over the queries; resamples where it is undefined (a recall never reached) are left
    out."""
    rng = np.random.default_rng(seed)
    q = len(records)
    values = [statistic(records[rng.integers(0, q, q)]) for _ in range(resamples)]
    finite = [v for v in values if math.isfinite(v)]
    if not finite:
        raise ValueError("the statistic is undefined in every resample")
    lo, hi = np.quantile(finite, [ALPHA / 2, 1 - ALPHA / 2])
    return float(lo), float(hi)


# --- the planning line --------------------------------------------------------------------
@dataclass(frozen=True)
class PlanningLine:
    """The cost model's planning line: the slope it prices the IVF path's scanned rows at,
    the scan line of its cost column at that slope, the column's total (the cost gate's
    fail line), the largest slice measured and the slice the column prices."""

    slope: float
    scan_cost: float
    total: float
    reference_rows: float
    target_rows: float

    def against(self, interval: tuple[float, float] | None) -> tuple[PlanningLine, bool]:
        """The line after a fit's interval: raised to the interval's upper end when that
        passes it, with the scan line scaled by (target / reference)^(raise) and the total
        by the scan line's change; and whether it rose. A fit with no interval moves
        nothing."""
        if interval is None or interval[1] <= self.slope:
            return self, False
        upper = interval[1]
        scan = self.scan_cost * (self.target_rows / self.reference_rows) ** (upper - self.slope)
        total = self.total - self.scan_cost + scan
        return replace(self, slope=upper, scan_cost=scan, total=total), True


# --- the generator's checks ---------------------------------------------------------------
@dataclass(frozen=True)
class Prediction:
    """The generator's figure at the held-out real size, and the real figure there with its
    interval from a bootstrap over the real queries."""

    figure: str
    predicted: float
    real: float
    interval: tuple[float, float]


def generator_check(
    calibrated_on: Collection[float], held_out: float, predictions: Sequence[Prediction]
) -> list[Check]:
    """Whether a generator counts as evidence: calibrated on real sizes below `held_out`
    only, it predicts every figure of `GENERATOR_FIGURES` at `held_out` within the real
    figure's interval. One check a figure, and one for the calibration sizes."""
    above = sorted(n for n in calibrated_on if n >= held_out)
    calibrated = Check(
        CALIBRATED,
        "fail" if above or not calibrated_on else "pass",
        f"calibrated on {sorted(calibrated_on)}; held out {held_out:g}",
    )
    return [calibrated, *predicted_within(predictions, GENERATOR_FIGURES)]


def predicted_within(predictions: Sequence[Prediction], required: Sequence[str]) -> list[Check]:
    """One check a `required` figure: its prediction inside the real figure's interval."""
    by = {p.figure: p for p in predictions}
    out = []
    for name in required:
        p = by.get(name)
        if p is None:
            out.append(Check(name, "fail", "no prediction"))
            continue
        lo, hi = p.interval
        inside = lo <= p.predicted <= hi
        out.append(
            Check(
                name,
                "pass" if inside else "fail",
                f"predicted {p.predicted:.4g}, real {p.real:.4g} ({lo:.4g} to {hi:.4g})",
            )
        )
    return out


def passed(checks: Sequence[Check]) -> bool:
    return bool(checks) and all(c.verdict == "pass" for c in checks)


def same_slope(a: SlopeFit, b: SlopeFit, tolerance: float = SLOPE_TOLERANCE) -> Check:
    """Whether two sources' slopes over the same nested sizes are one slope: both fit, over
    the same sizes, within `tolerance` of each other."""
    name = f"slopes within {tolerance:g}"
    if a.b is None or b.b is None:
        return Check(name, "fail", "a source is not fit")
    sizes_a = sorted(n for _, n, _ in a.points)
    sizes_b = sorted(n for _, n, _ in b.points)
    if sizes_a != sizes_b:
        return Check(name, "fail", f"sizes differ: {sizes_a} against {sizes_b}")
    gap = abs(a.b - b.b)
    verdict: Verdict = "pass" if gap <= tolerance else "fail"
    return Check(name, verdict, f"{a.b:.3f} against {b.b:.3f}, {gap:.3f} apart")
