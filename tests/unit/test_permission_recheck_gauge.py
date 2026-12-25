"""`loom.knowledge.permission_recheck_unavailable_ratio`: the share of the last 15 minutes'
permission rechecks that got no answer, by source kind, read on the lease holder from the
verify legs' `live.leg` rows that rechecks file under a mirror. A kind under the floor
exports no point, so the gauge carries a share and never a volume."""

from __future__ import annotations

import time
from types import SimpleNamespace
from typing import Any

import pytest

from server.observability import metrics_gauges, otel_probes


def test_each_kind_is_one_point_labelled_by_its_kind_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    asked: list[tuple[str, dict[str, Any]]] = []

    def query(sql: str, parameters: dict[str, Any]) -> Any:
        asked.append((sql, parameters))
        return SimpleNamespace(result_rows=[("gdrive", 0.25), ("notion", 0.0)])

    monkeypatch.setattr(otel_probes, "_probe_client", lambda: SimpleNamespace(query=query))
    assert otel_probes._probe_permission_recheck() == {
        "permission_recheck_unavailable": [(0.25, {"kind": "gdrive"}), (0.0, {"kind": "notion"})]
    }
    [(sql, parameters)] = asked
    assert parameters == {"min_legs": otel_probes.RECHECK_SHARE_MIN_LEGS} == {"min_legs": 20}


def test_the_statement_reads_only_the_rechecks_legs_that_could_answer() -> None:
    """Fails when the statement reads rows outside a mirror (a collection's own legs), any
    event but a live leg, Loom's own legs, the outcomes that say the kind cannot be
    rechecked for the caller, or drops the floor."""
    sql = otel_probes._PERMISSION_RECHECK_SQL
    for term in (
        "match(namespace, '^acl-[0-9a-f]{24}$')",
        "event_type = 'live.leg'",
        "JSONExtractString(subject, 'engine') = 'native'",
        "JSONExtractString(subject, 'state') != 'not_found'",
        "JSONExtractString(subject, 'reason') = 'identity'",
        "HAVING count() >= {min_legs:UInt32}",
        "INTERVAL 15 MINUTE",
    ):
        assert term in sql, term


def test_the_probe_reads_on_the_lease_holder_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when every process reads the audit log, or one off the lease exports a point."""
    probe = otel_probes._state_gauge_probes()["permission_recheck_probe"]
    assert probe.__wrapped__ is otel_probes._probe_permission_recheck
    monkeypatch.setattr(otel_probes, "_census_reads_here", lambda: False)
    assert probe() is None


def test_the_gauge_is_a_ratio_cached_five_minutes(monkeypatch: pytest.MonkeyPatch) -> None:
    made: list[dict[str, Any]] = []
    meter = SimpleNamespace(create_observable_gauge=lambda **kw: made.append(kw))
    calls: list[int] = []

    def probe() -> dict[str, Any]:
        calls.append(1)
        return {"permission_recheck_unavailable": [(0.3, {"kind": "gdrive"})]}

    metrics_gauges._register_permission_recheck_gauge(meter, probe)
    [gauge] = made
    assert gauge["name"] == "loom.knowledge.permission_recheck_unavailable_ratio"
    assert gauge["unit"] == "1"
    [callback] = gauge["callbacks"]
    # The first read starts the refresh off the export thread and answers no point.
    observed: list[Any] = []
    for _ in range(200):
        if observed := callback(None):
            break
        time.sleep(0.01)
    callback(None)
    assert [(o.value, dict(o.attributes)) for o in observed] == [(0.3, {"kind": "gdrive"})]
    assert len(calls) == 1
    made.clear()
    metrics_gauges._register_permission_recheck_gauge(meter, None)
    assert made == []
