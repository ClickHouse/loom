"""A noisy neighbour cannot mask an outage in a quieter namespace."""

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from server.observability import metrics_gauges, otel_probes
from tests.unit.clickhouse_local import CLICKHOUSE, ddl, run
from tests.unit.test_code_state_gauges import _Meter


@pytest.mark.skipif(CLICKHOUSE is None, reason="needs clickhouse-local")
def test_only_busy_namespaces_above_the_floor_count(tmp_path: Path) -> None:
    # Equal names in different orgs, two affected scopes and a much busier healthy one.
    setup = [ddl("agent_events")]
    for org, namespace, calls, errors, slow in (
        ("a", "shop", 20, 3, 0),
        ("b", "shop", 10000, 0, 0),
        ("a", "both", 25, 5, 3),
        ("a", "boundary", 20, 2, 0),
        ("a", "on-time", 20, 0, 2),
        ("a", "quiet", 19, 19, 0),
        ("a", "few-ok", 20, 1, 19),
        ("a", "-", 30, 30, 0),
        ("a", "crs-" + "0" * 24, 30, 30, 0),
        ("a", "shop~derived", 30, 30, 0),
    ):
        setup.append(f"""
            INSERT INTO loom.agent_events
                (org, namespace, kind, slo_class, status_class, latency_ms, budget_ms, ts)
            SELECT '{org}', '{namespace}', 'request', 'read',
                   if(number < {errors}, 'server', 'ok'),
                   if(number < {errors + slow}, 11, 10), 10, now() - INTERVAL 1 MINUTE
            FROM numbers({calls})
        """)
    setup.append("""
        INSERT INTO loom.agent_events
            (org, namespace, kind, slo_class, status_class, ts, traffic_class)
        SELECT 'a', 'excluded', kind, slo, status, now() - toIntervalMinute(age), traffic
        FROM values('kind String, slo String, status String, age UInt32, traffic String',
            ('request', 'read', 'server', 16, ''),
            ('request', 'read', 'client', 1, ''),
            ('request', 'read', 'server', 1, 'bench'),
            ('request', 'read', 'server', 1, 'background'),
            ('request', '', 'server', 1, ''),
            ('worker', 'read', 'server', 1, '')) AS events
        CROSS JOIN numbers(30) AS repeats
    """)
    for statements, errors, slow in ((setup[:1], 0, 0), (setup[1:], 2, 1)):
        (row,) = run(statements, otel_probes._NAMESPACE_HEALTH_SQL, path=tmp_path)
        assert int(row["failing"]) == errors
        assert int(row["slow"]) == slow
        assert int(row["checked_at"]) > 0

    dashboard = Path(__file__).resolve().parents[2] / "deploy/dashboards/namespace_health.json"
    tiles = {tile["id"]: tile["sql"] for tile in json.loads(dashboard.read_text())["tiles"]}
    params = {"checked_at": int(row["checked_at"]), "org": "a", "namespace": "shop"}
    affected = run([], tiles["affected"], params, path=tmp_path)
    assert [(r["org"], r["namespace"]) for r in affected] == [("a", "both"), ("a", "shop")]
    (op,) = run([], tiles["operations"], params, path=tmp_path)
    assert int(op["requests"]) == 20
    assert op["p95_p99_ms"] == [10, 10]
    (failure,) = run([], tiles["failures"], params, path=tmp_path)
    assert int(failure["faults"]) == 3
    (failed,) = run([], tiles["operations"], {**params, "namespace": "quiet"}, path=tmp_path)
    assert failed["p95_p99_ms"] == []


def test_namespace_counts_only_export_totals_and_a_successful_reading_time(monkeypatch) -> None:
    class Client:
        failed = False

        def query(self, sql, **kwargs):
            if sql == otel_probes._NAMESPACE_HEALTH_SQL:
                if self.failed:
                    raise TimeoutError
                return SimpleNamespace(result_rows=[(3, 0, 123456)])
            if sql == otel_probes._STORAGE_PARTS_SQL:
                return SimpleNamespace(result_rows=[("memory", 1, 1, 0, 1, 1, 1)])
            if sql in (otel_probes._COST_MISSED_SQL, otel_probes._SPEND_MISSED_SQL):
                return SimpleNamespace(result_rows=[(0,)])
            return SimpleNamespace(result_rows=[])

    client = Client()
    monkeypatch.setattr(otel_probes, "_probe_client", lambda: client)
    series = otel_probes._probe_storage()
    meter = _Meter()
    monkeypatch.setattr(metrics_gauges._TTLCache, "get", lambda self: series)
    metrics_gauges._register_storage_gauges(meter, lambda: series)
    counts = meter.gauges["loom.sli.degraded_namespaces"]
    checked = meter.gauges["loom.sli.namespace_check_time"]
    assert [(p.value, p.attributes) for p in counts(None)] == [
        (3, {"reason": "server"}),
        (0, {"reason": "latency"}),
    ]
    assert [(p.value, p.attributes) for p in checked(None)] == [(123456, {})]
    client.failed = True
    series = otel_probes._probe_storage()
    assert counts(None) == checked(None) == []
    assert series["storage_patch_parts"] == [(0, {"loom.table": "memory"})]
