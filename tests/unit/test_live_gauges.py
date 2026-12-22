"""The gauge of live operations failing their golden-parameter probe: one unlabelled value
from the check pass, reported until its reading goes stale and only by the process that
holds the workers' lease."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from server.observability import metrics_gauges
from server.workers import leader
from tests.unit.clock_fake import ManualClock


def test_the_failing_operations_report_one_value_until_stale(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(leader, "current", lambda: None)  # no lease: workers run anyway
    clock = ManualClock(t=100.0)
    monkeypatch.setattr(metrics_gauges.time, "monotonic", clock.monotonic)
    metrics_gauges.set_live_probe_failing_operations(3, fresh_for=600.0)
    [reading] = metrics_gauges._live_probe_failing_reading(None)
    assert (reading.value, reading.attributes) == (3, None)
    clock.advance(599.0)
    assert metrics_gauges._live_probe_failing_reading(None)[0].value == 3
    clock.advance(1.0)
    assert metrics_gauges._live_probe_failing_reading(None) == []


def test_a_process_that_lost_the_lease_reports_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(leader, "current", lambda: SimpleNamespace(held=False))
    metrics_gauges.set_live_probe_failing_operations(2, fresh_for=600.0)
    assert metrics_gauges._live_probe_failing_reading(None) == []


def test_the_gauge_is_registered_unlabelled_by_operation() -> None:
    created: list[dict[str, Any]] = []

    class Meter:
        def create_observable_gauge(self, **kw: Any) -> None:
            created.append(kw)

    metrics_gauges._register_worker_gauges(Meter())
    [gauge] = [g for g in created if g["name"] == "loom.live.probe_failing_operations"]
    assert gauge["unit"] == "{operation}"
    assert gauge["callbacks"] == [metrics_gauges._live_probe_failing_reading]
