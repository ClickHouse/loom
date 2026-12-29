"""bench/content_scale_fit.py: the shared-slope fit and its bootstrap over queries, a
figure's interval at one size, the pooling rule for the generator, the planning line's
raise, the generator's checks, the check that two sources share one slope and the mean
over a cell's draws. Pure: no server."""

from __future__ import annotations

import math

import numpy as np
import pytest

from bench import content_scale_fit as fits

SIZES = (1e3, 1e4, 1e5, 1e6)


def _points(source: str, b: float, level: float, sizes=SIZES, queries=200, seed=0):
    """Points whose query q holds level * c_q * n^b at every size: the same queries at each
    nested size, so every resample of them gives slope b exactly."""
    c = np.exp(np.random.default_rng(seed).normal(0.0, 0.5, queries))
    return [fits.Point(source, n, level * c * n**b) for n in sizes]


def test_shared_slope_is_not_tilted_by_sources_at_different_levels() -> None:
    # The real vectors sit low at small sizes, the generator high at large ones: one line
    # through all of them would steepen the slope; one level a source keeps it.
    points = [
        *_points(fits.REAL, 0.5, 1.0, sizes=(1e3, 1e4, 1e5)),
        *_points(fits.GENERATOR, 0.5, 20.0, sizes=(1e5, 1e6, 1e7), seed=1),
    ]

    found = fits.fit("rows", points, generator_passed=True, resamples=200)

    assert found.status == "fit"
    assert found.b == pytest.approx(0.5, abs=1e-6)
    for p in points:
        at = found.levels[p.source] * p.n**found.b
        assert at == pytest.approx(float(np.mean(p.records)), rel=1e-6)


def test_bootstrap_draws_a_sources_queries_once_for_all_its_sizes() -> None:
    # Each query's figure scales exactly as n^0.7, so a resample that draws one set of
    # queries for every size of the source refits 0.7 every time; a draw per point would
    # mix queries across sizes and spread the slope.
    found = fits.fit("rows", _points(fits.REAL, 0.7, 3.0), resamples=300)

    assert found.interval == (0.7, 0.7)
    assert found.resamples == 300
    assert found.undefined == 0


def test_interval_covers_a_noisy_slope() -> None:
    rng = np.random.default_rng(3)
    base = np.exp(rng.normal(0.0, 0.3, 400))
    points = [
        fits.Point(fits.REAL, n, base * n**0.4 * np.exp(rng.normal(0.0, 0.2, 400))) for n in SIZES
    ]

    found = fits.fit("rows", points, resamples=500)

    assert found.interval is not None
    lo, hi = found.interval
    assert lo < 0.4 < hi
    assert lo <= found.b <= hi


def test_rows_for_recall_reads_the_fewest_probes_reaching_the_target() -> None:
    records = np.asarray(
        [
            [[0.5, 0.9, 1.0], [10.0, 20.0, 30.0]],
            [[0.7, 1.0, 1.0], [15.0, 25.0, 35.0]],
        ]
    )

    assert fits.rows_for_recall(0.95)(records) == pytest.approx(22.5)
    assert fits.rows_for_recall(0.6)(records) == pytest.approx(12.5)
    assert fits.rows_for_recall(1.01)(records) == math.inf
    assert fits.column_mean(1)(np.asarray([[0.1, 0.5], [0.3, 0.7]])) == pytest.approx(0.6)


def _ivf_points(sizes=(1e3, 1e4, 1e5)):
    # Nine queries reach recall 1 at the second probe, one never does: the mean is 0.9
    # there, so a resample that draws the bad query twice never reaches 0.9.
    recall = np.tile([[0.5, 1.0]], (10, 1))
    recall[0] = [0.0, 0.0]
    return [
        fits.Point(fits.REAL, n, np.stack([recall, np.tile([0.1 * n, 0.2 * n], (10, 1))], 1))
        for n in sizes
    ]


def test_interval_is_withheld_when_resamples_leave_the_figure_undefined() -> None:
    found = fits.fit("rows", _ivf_points(), statistic=fits.rows_for_recall(0.9), resamples=400)

    assert found.status == "fit"
    assert found.b == pytest.approx(1.0)
    assert found.undefined > fits.UNDEFINED_MAX * 400
    assert found.interval is None


@pytest.mark.parametrize(
    ("points", "status"),
    [
        (_points(fits.REAL, 0.5, 1.0)[:2], "not fit: 2 points, 3 needed"),
        (
            _points(fits.REAL, 0.5, 1.0, sizes=(1e3, 2e3, 4e3)),
            "not fit: no source's points span a decade",
        ),
    ],
)
def test_fit_refuses_too_few_points_and_too_narrow_a_span(points, status) -> None:
    assert fits.fit("rows", points, resamples=10).status == status


def test_fit_refuses_a_figure_never_reached() -> None:
    found = fits.fit("rows", _ivf_points(), statistic=fits.rows_for_recall(1.0), resamples=10)

    assert found.status == "not fit: a point's figure is not a positive number"
    assert found.b is None


def test_points_of_one_source_must_hold_the_same_queries() -> None:
    points = _points(fits.REAL, 0.5, 1.0)
    points[1] = fits.Point(fits.REAL, points[1].n, points[1].records[:-1])

    with pytest.raises(ValueError, match="queries"):
        fits.fit("rows", points, resamples=10)


def test_a_generator_that_failed_its_check_is_never_pooled() -> None:
    real = _points(fits.REAL, 0.5, 1.0)
    generated = _points(fits.GENERATOR, 0.9, 1.0, seed=2)

    failed = fits.fit("rows", [*real, *generated], generator_passed=False, resamples=50)
    passed = fits.fit("rows", [*real, *generated], generator_passed=True, resamples=50)
    alone = fits.fit("rows", generated, generator_passed=False, resamples=50)

    assert failed.b == pytest.approx(0.5)
    assert {s for s, _, _ in failed.points} == {fits.REAL}
    assert failed.left_out == ("generator: its check did not pass, so it is not pooled",)
    assert failed.proven
    assert passed.left_out == ()
    assert 0.5 < passed.b < 0.9
    assert alone.b == pytest.approx(0.9)
    assert not alone.proven


def test_planning_line_rises_to_the_intervals_upper_end_and_reprices() -> None:
    line = fits.PlanningLine(
        slope=0.5, scan_cost=100.0, total=1000.0, reference_rows=1e6, target_rows=1e8
    )

    raised, rose = line.against((0.4, 0.6))

    assert rose
    assert raised.slope == 0.6
    assert raised.scan_cost == pytest.approx(100.0 * 100.0**0.1)
    assert raised.total == pytest.approx(900.0 + 100.0 * 100.0**0.1)
    assert line.against((0.3, 0.5)) == (line, False)
    assert line.against(None) == (line, False)


def _prediction(name: str, predicted: float) -> fits.Prediction:
    return fits.Prediction(name, predicted, 100.0, (90.0, 110.0))


def test_generator_check_passes_a_generator_calibrated_below_and_predicting_within() -> None:
    checks = fits.generator_check(
        [1e4, 2e4], 4e4, [_prediction(n, 105.0) for n in fits.GENERATOR_FIGURES]
    )

    assert [c.verdict for c in checks] == ["pass"] * (1 + len(fits.GENERATOR_FIGURES))
    assert fits.passed(checks)


def test_generator_check_fails_calibration_at_the_held_out_size_and_bad_predictions() -> None:
    predictions = [_prediction(n, 105.0) for n in fits.GENERATOR_FIGURES[1:]]
    predictions[0] = _prediction(fits.GENERATOR_FIGURES[1], 120.0)

    checks = {c.name: c for c in fits.generator_check([1e4, 4e4], 4e4, predictions)}

    assert checks["calibrated below the held-out size"].verdict == "fail"
    assert checks[fits.GENERATOR_FIGURES[0]].detail == "no prediction"
    assert checks[fits.GENERATOR_FIGURES[1]].verdict == "fail"
    assert checks[fits.GENERATOR_FIGURES[2]].verdict == "pass"
    assert not fits.passed(list(checks.values()))
    assert not fits.passed([])


def test_the_filtered_figures_are_checked_alone_with_no_calibration_check() -> None:
    low, high = fits.FILTERED_FIGURES
    predictions = [_prediction(low, 105.0), _prediction(high, 80.0)]

    checks = fits.predicted_within(predictions, fits.FILTERED_FIGURES)

    assert [(c.name, c.verdict) for c in checks] == [(low, "pass"), (high, "fail")]
    assert checks[1].detail == "predicted 80, real 100 (90 to 110)"


def test_a_figures_interval_brackets_it_and_leaves_undefined_resamples_out() -> None:
    records = np.asarray([0.8, 0.9, 1.0, 1.0, 0.7] * 20)

    lo, hi = fits.interval(records, fits.mean, resamples=500)

    assert lo < fits.mean(records) < hi
    assert fits.interval(np.ones(5), fits.mean, resamples=50) == (1.0, 1.0)
    # A recall never reached in some resamples: those are left out of the interval.
    one = np.zeros((4, 2, 1))
    one[0, 0, 0], one[:, 1, 0] = 1.0, 10.0
    assert fits.interval(one, fits.rows_for_recall(0.5), resamples=200) == (10.0, 10.0)
    with pytest.raises(ValueError, match="undefined in every resample"):
        fits.interval(np.zeros((3, 2, 1)), fits.rows_for_recall(0.5), resamples=20)


def _slope(b: float | None, sizes: tuple[float, ...] = SIZES) -> fits.SlopeFit:
    return fits.SlopeFit("rows", "fit", b=b, points=tuple(("x", n, 1.0) for n in sizes))


def test_same_slope_within_the_tolerance_over_the_same_sizes() -> None:
    assert fits.same_slope(_slope(0.50), _slope(0.54)).verdict == "pass"
    assert fits.same_slope(_slope(0.50), _slope(0.56)).verdict == "fail"
    assert fits.same_slope(_slope(0.50), _slope(0.50, sizes=SIZES[:3])).verdict == "fail"
    assert fits.same_slope(_slope(0.50), _slope(None)).detail == "a source is not fit"


def test_draws_mean_averages_a_figure_over_draws_that_share_their_queries() -> None:
    # Two draws of three queries, each record a query's recall and rows after 2 probes.
    first = np.asarray([[[0.5, 1.0], [10, 20]]] * 3, dtype=np.float32)
    second = np.asarray([[[1.0, 1.0], [30, 60]]] * 3, dtype=np.float32)
    records = np.stack([first, second], axis=1)
    stat = fits.draws_mean(fits.rows_for_recall(0.95))

    assert stat(records) == pytest.approx((20 + 30) / 2)
    # A draw that never reaches the target leaves the cell's figure undefined.
    never = np.asarray([[[0.5, 0.6], [10, 20]]] * 3, dtype=np.float32)
    assert math.isinf(stat(np.stack([first, never], axis=1)))
