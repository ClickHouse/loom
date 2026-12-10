"""The state probe reads cheaply on the fast clock and lets the
whole-table readings ride along from a slow one."""

from __future__ import annotations

import inspect
from pathlib import Path
from typing import Any

import pytest

from server.observability import metrics_gauges, otel_probes

ROOT = Path(__file__).resolve().parents[2]
OTEL = ROOT / "server" / "observability" / "otel_probes.py"


class _Rows:
    def __init__(self, rows: list[tuple[Any, ...]]) -> None:
        self.result_rows = rows


class _Client:
    def __init__(self, rows: list[tuple[Any, ...]]) -> None:
        self.rows = rows
        self.queries: list[str] = []

    def query(self, sql: str) -> _Rows:
        self.queries.append(sql)
        return _Rows(self.rows)


def test_fast_probe_merges_the_cached_invariants(monkeypatch: pytest.MonkeyPatch) -> None:
    fast = _Client([(643122, 5, 0, 1_700_000_000, 139644, 1764375, 0.0)])
    monkeypatch.setattr(otel_probes, "_probe_client", lambda: fast)
    monkeypatch.setattr(
        otel_probes,
        "_probe_invariants_cached",
        lambda: {
            "embed_pending": 3,
            "divergent_entities": 0,
            "orphan_vectors": 1,
            "mutations_pending": 2,
        },
    )
    out = otel_probes._probe_state()
    # The mutation level rides the census clock too.
    assert out["mutations_pending"] == 2
    assert out["vectors_total"] == 643122 and out["usearch_adds_total"] == 1764375
    # The vector table's patch-part count rides the fast probe.
    assert out["memory_embeddings_patch_parts"] == 5
    # The audit verifier's oldest open window rides the one statement.
    assert out["audit_verify_open_since"] == 1_700_000_000
    assert "event_type = 'audit.verify_progress'" in fast.queries[0]
    assert "startsWith(name, 'patch')" in fast.queries[0]
    assert out["embed_pending"] == 3 and out["orphan_vectors"] == 1
    sql = fast.queries[0]
    # The fast statement carries none of the whole-table readings…
    for whole_table in (
        "AS embed_pending",
        "AS divergent_entities",
        "AS orphan_vectors",
        "AS mutations_pending",  # two seconds a read on Cloud
    ):
        assert whole_table not in sql
    # …and classifies vector reads by the columns they touched, not by text.
    assert "has(columns, concat({loom_db:String}, '.memory_embeddings.embedding'))" in sql
    assert "position(query" not in sql


def test_invariants_refresh_once_per_ttl(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.settings import settings

    calls: list[int] = []

    def _probe() -> dict[str, Any]:
        calls.append(1)
        return {"embed_pending": len(calls), "divergent_entities": 0, "orphan_vectors": 0}

    monkeypatch.setattr(otel_probes, "_probe_invariants", _probe)
    monkeypatch.setattr(settings, "otel_invariants_probe_s", 900)
    monkeypatch.setattr(otel_probes, "_INVARIANTS_CACHE", {"at": 0.0, "value": None})
    monkeypatch.setattr(otel_probes, "_ROTATION", otel_probes._Rotation(full={}))
    # The census is read where the supervisor lease is held.
    from server.workers import leader

    monkeypatch.setattr(leader, "_CURRENT", _lease(True))
    clock = {"t": 1000.0}
    monkeypatch.setattr(otel_probes.time, "monotonic", lambda: clock["t"])

    assert otel_probes._probe_invariants_cached()["embed_pending"] == 1
    clock["t"] += 100
    assert otel_probes._probe_invariants_cached()["embed_pending"] == 1  # within the TTL: cached
    clock["t"] += 900
    assert otel_probes._probe_invariants_cached()["embed_pending"] == 2  # TTL lapsed: refreshed
    assert len(calls) == 2


def test_a_first_rotation_runs_a_pass_at_every_refresh(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.settings import settings
    from server.workers import leader

    passes: list[int] = []

    def _probe() -> dict[str, Any]:
        passes.append(1)
        if len(passes) == 3:  # the third pass reaches the last org
            otel_probes._ROTATION.full = {"orphan_vectors": 0}
        return {"mutations_pending": len(passes)}

    monkeypatch.setattr(otel_probes, "_probe_invariants", _probe)
    monkeypatch.setattr(settings, "otel_invariants_probe_s", 900)
    monkeypatch.setattr(otel_probes, "_INVARIANTS_CACHE", {"at": 0.0, "value": None})
    monkeypatch.setattr(otel_probes, "_ROTATION", otel_probes._Rotation())
    monkeypatch.setattr(leader, "_CURRENT", _lease(True))
    clock = {"t": 1000.0}
    monkeypatch.setattr(otel_probes.time, "monotonic", lambda: clock["t"])

    # No census count is exported until the first rotation is whole, so its passes run
    # back to back, one per refresh; then one per TTL.
    for _ in range(4):
        otel_probes._probe_invariants_cached()
        clock["t"] += 30
    assert len(passes) == 3
    clock["t"] += 900
    otel_probes._probe_invariants_cached()
    assert len(passes) == 4


def test_invariants_statement_is_the_whole_table_half() -> None:
    src = otel_probes._invariants_sql(bounded=False)
    for key in (
        "AS mutations_pending",
        "AS embed_pending",
        "AS divergent_entities",
        "AS orphan_vectors",
        "AS orphan_entity_vectors",
        "AS orphan_graph_namespaces",
        "AS live_ns_unregistered",
        "AS live_rows_unregistered",
        "AS dim0_with_vector",
        "AS tombstone_status_drift",
        "AS active_past_valid_to",
        "AS high_with_embedding",
    ):
        assert key in src
    assert "_probe_client()" in inspect.getsource(otel_probes._probe_invariants)
    # One FINAL pass per table, each read once (no layer re-reads).
    for table in ("memory", "memory_embeddings", "entity_vectors"):
        assert src.count(f"FROM loom.{table} FINAL") == 1, table
    assert "split_intersecting_parts_ranges_into_layers_final = 0" in src
    assert "split_intersecting_parts_ranges_into_layers_final = 0" in otel_probes._CODE_COUNTS_SQL


def test_census_clocks_default_to_an_hour() -> None:
    from server.settings.catalog import ObservabilitySettings

    fields = ObservabilitySettings.model_fields
    assert fields["otel_invariants_probe_s"].default == 3600
    assert fields["otel_code_counts_cache_s"].default == 3600
    assert fields["otel_retention_census_s"].default == 3600
    # Under FINAL the length() -> size-subcolumn rewrite does not happen: the
    # censuses name the subcolumn, or they read every vector and every value.
    assert "embedding.size0" in otel_probes._invariants_sql(bounded=False)
    assert "length(embedding) >" not in otel_probes._invariants_sql(bounded=False)
    assert "value.size < 25" in otel_probes._RETENTION_SQL
    assert "split_intersecting_parts_ranges_into_layers_final = 0" in otel_probes._RETENTION_SQL
    assert fields["otel_census_scope"].default == "leader"
    # The invariant SQL still sits after the fast statement's last level so the
    # integrity tests' source slices keep covering both joins.
    text = OTEL.read_text()
    assert text.index("AS mutations_pending") < text.index("AS divergent_entities")


# A whole-table census is read by the process that holds the
# supervisor lease; every other process exports no point for those series.
def _lease(held: bool) -> Any:
    from server.workers import leader

    lease = leader.SupervisorLease("on" if held else "off")
    lease.step()  # an `on` lease is decided by its first step
    return lease


def test_census_probes_skip_where_the_lease_is_not_held(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.settings import settings
    from server.workers import leader

    monkeypatch.setattr(settings, "otel_census_scope", "leader")
    calls: list[str] = []
    monkeypatch.setattr(
        otel_probes, "_probe_invariants", lambda: calls.append("inv") or {"orphan_vectors": 0}
    )
    monkeypatch.setattr(otel_probes, "_INVARIANTS_CACHE", {"at": 0.0, "value": None})
    monkeypatch.setattr(otel_probes, "_ROTATION", otel_probes._Rotation())

    def _code() -> dict[str, Any]:
        calls.append("code")
        return {"symbols": []}

    wrapped = otel_probes._census_only(_code)
    # A pure web replica / an isolated bench server: no lease object at all.
    monkeypatch.setattr(leader, "_CURRENT", None)
    assert otel_probes._probe_invariants_cached() == {}
    assert wrapped() is None
    # A sibling web worker: the lease exists but another process holds it.
    monkeypatch.setattr(leader, "_CURRENT", _lease(False))
    assert otel_probes._probe_invariants_cached() == {}
    assert wrapped() is None
    assert calls == []
    # The lease holder reads the census.
    monkeypatch.setattr(leader, "_CURRENT", _lease(True))
    assert otel_probes._probe_invariants_cached() == {"orphan_vectors": 0}
    assert wrapped() == {"symbols": []}
    assert calls == ["inv", "code"]
    # Losing the lease drops the cached reading and the rotation in progress, so a later
    # lease starts a fresh rotation instead of exporting the old one.
    otel_probes._ROTATION.start = "m"
    otel_probes._ROTATION.so_far = {"orphan_vectors": 1}
    monkeypatch.setattr(leader, "_CURRENT", _lease(False))
    assert otel_probes._probe_invariants_cached() == {}
    assert otel_probes._INVARIANTS_CACHE["value"] is None
    assert otel_probes._ROTATION == otel_probes._Rotation()


def test_census_scope_process_keeps_every_process_reading(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.settings import settings
    from server.workers import leader

    monkeypatch.setattr(settings, "otel_census_scope", "process")
    monkeypatch.setattr(leader, "_CURRENT", None)
    assert otel_probes._census_reads_here() is True
    assert otel_probes._census_only(lambda: {"k": 1})() == {"k": 1}


def test_state_gauge_probes_wrap_the_censuses_and_not_the_fast_probe() -> None:
    probes = otel_probes._state_gauge_probes()
    assert probes["ch_probe"] is otel_probes._probe_state  # per-replica counters: every process
    for name in (
        "code_probe",
        "retention_probe",
        "agent_labels_probe",
        "storage_probe",
        "agent_trusts_probe",
    ):
        assert getattr(probes[name], "__wrapped__", None) is not None, name


def _census_cache(monkeypatch: pytest.MonkeyPatch, probe: Any) -> Any:
    from server.settings import settings
    from server.workers import leader

    monkeypatch.setattr(settings, "otel_census_scope", "leader")
    monkeypatch.setattr(leader, "_CURRENT", _lease(True))
    return metrics_gauges._TTLCache(300.0, otel_probes._census_only(probe))


def _observed(cache: Any, key: str) -> list[float]:
    return [o.value for o in metrics_gauges._cached_series(cache, key)(None)]


def test_a_refresh_off_the_lease_clears_the_holders_reading(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.workers import leader

    reading = {"agent_trust_used_ratio": [(0.9, {"loom.org": "acme", "loom.trust": "fleet"})]}
    cache = _census_cache(monkeypatch, lambda: reading)
    cache._refresh()
    assert _observed(cache, "agent_trust_used_ratio") == [0.9]
    # The lease moves to another process while a refresh is on its way: its None
    # answer clears the reading, which a later read on the lease must not serve.
    monkeypatch.setattr(leader, "_CURRENT", _lease(False))
    cache._refresh()
    assert cache._value is None


def test_a_handoff_stops_the_old_holders_series_at_once(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.workers import leader

    cache = _census_cache(monkeypatch, lambda: {"agent_trust_used_ratio": [(0.9, {})]})
    cache._refresh()
    assert _observed(cache, "agent_trust_used_ratio") == [0.9]
    monkeypatch.setattr(leader, "_CURRENT", _lease(False))
    # Within the TTL and before any refresh: nothing from the old reading.
    assert cache.get() is None
    assert _observed(cache, "agent_trust_used_ratio") == []
    assert not cache._refreshing


def test_a_refresh_skipped_off_the_lease_leaves_the_next_census_due(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.workers import leader

    calls: list[float] = []
    now = [1000.0]
    monkeypatch.setattr(metrics_gauges.time, "monotonic", lambda: now[0])

    def probe() -> Any:
        calls.append(now[0])
        return {"agent_trust_agents": [(3.0, {})]}

    cache = _census_cache(monkeypatch, probe)
    cache._refresh()  # the holder's census at t=1000
    # A refresh started on the lease runs after it is lost; no read sees that state.
    monkeypatch.setattr(leader, "_CURRENT", _lease(False))
    now[0] = 1301.0
    cache._refresh()
    # The lease comes back: the census is taken at once, not at t=1601.
    monkeypatch.setattr(leader, "_CURRENT", _lease(True))
    now[0] = 1320.0
    cache.get()
    _drain(cache)
    assert calls == [1000.0, 1320.0]
    assert _observed(cache, "agent_trust_agents") == [3.0]


def test_a_failed_census_waits_out_the_ttl(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[float] = []
    now = [1000.0]
    monkeypatch.setattr(metrics_gauges.time, "monotonic", lambda: now[0])

    def probe() -> Any:
        calls.append(now[0])
        raise RuntimeError("ClickHouse away")

    cache = _census_cache(monkeypatch, probe)
    cache._refresh()
    now[0] = 1010.0
    cache.get()
    assert not cache._refreshing and calls == [1000.0]


def test_a_process_back_on_the_lease_takes_its_census_at_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.workers import leader

    calls: list[float] = []
    now = [1000.0]
    monkeypatch.setattr(metrics_gauges.time, "monotonic", lambda: now[0])

    def probe() -> Any:
        calls.append(now[0])
        return {"agent_trust_agents": [(3.0, {})]}

    cache = _census_cache(monkeypatch, probe)
    cache._refresh()  # the holder's census at t=1000
    monkeypatch.setattr(leader, "_CURRENT", _lease(False))
    now[0] = 1010.0
    assert cache.get() is None  # off the lease: nothing
    # Back on the lease within the 300 s TTL: the census is taken now, not at t=1300.
    monkeypatch.setattr(leader, "_CURRENT", _lease(True))
    now[0] = 1020.0
    cache.get()
    _drain(cache)
    assert calls == [1000.0, 1020.0]
    assert _observed(cache, "agent_trust_agents") == [3.0]
    # A census taken keeps its TTL.
    now[0] = 1060.0
    cache.get()
    assert not cache._refreshing and calls == [1000.0, 1020.0]


def _drain(cache: Any) -> None:
    import time

    deadline = time.time() + 5.0
    while time.time() < deadline:
        with cache._lock:
            if not cache._refreshing:
                return
        time.sleep(0.005)
    raise AssertionError("background refresh never completed")


def test_a_failed_census_keeps_its_last_reading(monkeypatch: pytest.MonkeyPatch) -> None:
    answers: list[Any] = [{"agent_trust_agents": [(3.0, {})]}]

    def probe() -> Any:
        if not answers:
            raise RuntimeError("ClickHouse away")
        return answers.pop()

    cache = _census_cache(monkeypatch, probe)
    cache._refresh()
    cache._refresh()  # the probe fails: the holder's last reading stands
    assert _observed(cache, "agent_trust_agents") == [3.0]


def test_the_audit_verify_lag_reads_the_durable_progress(monkeypatch: pytest.MonkeyPatch) -> None:
    import time

    from server.observability import metrics_gauges
    from server.settings import settings

    class _Cache:
        def __init__(self, data: object) -> None:
            self.data = data

        def get(self) -> object:
            return self.data

    monkeypatch.setattr(settings, "audit_verifier_enabled", True)
    since = time.time() - 5000
    (lag,) = metrics_gauges._audit_verify_lag_reading(_Cache({"audit_verify_open_since": since}))(
        None
    )
    assert 5000 <= lag.value < 5100
    # No progress row: the seconds since this process started.
    (lag,) = metrics_gauges._audit_verify_lag_reading(_Cache({"audit_verify_open_since": 0}))(None)
    assert abs(lag.value - (time.time() - metrics_gauges._PROCESS_STARTED)) < 5
    assert metrics_gauges._audit_verify_lag_reading(_Cache(None))(None) == []
    monkeypatch.setattr(settings, "audit_verifier_enabled", False)
    assert (
        metrics_gauges._audit_verify_lag_reading(_Cache({"audit_verify_open_since": since}))(None)
        == []
    )


class _SliceClient:
    """Answers the slice-end statement from a registry of org names and every census
    statement with one org's worth of readings, recording the bounds of each pass.
    `backlog` maps an org to its embed backlog; the census reports the slice's orgs."""

    def __init__(self, registry: list[str], backlog: dict[str, int] | None = None) -> None:
        self.registry = sorted(registry)
        self.backlog = backlog if backlog is not None else {"a": 1}
        self.passes: list[tuple[str, str | None]] = []

    def query(self, sql: str, parameters: dict[str, Any]) -> _Rows:
        if sql is otel_probes._SLICE_END_SQL:
            after = [o for o in self.registry if o >= parameters["start"]]
            orgs = parameters["orgs"]
            return _Rows([(after[orgs],)] if orgs < len(after) else [])
        self.passes.append((parameters["start"], parameters.get("end")))
        assert ("org < {end:String}" in sql) == ("end" in parameters)
        start, end = parameters["start"], parameters.get("end")
        pending = {o: n for o, n in self.backlog.items() if o >= start and (end is None or o < end)}
        # mutations_pending and graph_facts_unlinked carry the pass number.
        n = len(self.passes)
        return _Rows([(n, pending, 0, 2, 0, 0, 0, 0, 0, 0, 0, 0, n)])


def test_a_census_pass_reads_one_slice_and_exports_full_rotations(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.settings import settings

    client = _SliceClient(["a", "b", "c", "d", "e"], {"a": 1, "c": 1, "e": 1})
    monkeypatch.setattr(otel_probes, "_probe_client", lambda: client)
    monkeypatch.setattr(otel_probes, "_ROTATION", otel_probes._Rotation())
    monkeypatch.setattr(settings, "otel_invariants_orgs_per_pass", 2)

    # Each pass reads two registered orgs from its start, up to the next registered one;
    # the levels read on every pass, the per-org counts only once a rotation is whole.
    assert otel_probes._probe_invariants() == {"mutations_pending": 1, "graph_facts_unlinked": 1}
    out = otel_probes._probe_invariants()
    assert out == {"mutations_pending": 2, "graph_facts_unlinked": 2}
    out = otel_probes._probe_invariants()
    assert client.passes == [("", "c"), ("c", "e"), ("e", None)]
    assert out["embed_pending"] == 3 and out["orphan_vectors"] == 6
    assert out["mutations_pending"] == 3 and out["divergent_entities"] == 0
    # The next rotation starts over and exports the last whole one until it ends.
    out = otel_probes._probe_invariants()
    assert client.passes[-1] == ("", "c")
    assert out["orphan_vectors"] == 6 and out["mutations_pending"] == 4


def test_the_embed_backlog_follows_each_pass(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.settings import settings

    client = _SliceClient(["a", "b", "c", "d"], {"a": 5, "b": 1, "c": 2})
    monkeypatch.setattr(otel_probes, "_probe_client", lambda: client)
    monkeypatch.setattr(otel_probes, "_ROTATION", otel_probes._Rotation())
    monkeypatch.setattr(settings, "otel_invariants_orgs_per_pass", 2)
    otel_probes._probe_invariants()
    assert otel_probes._probe_invariants()["embed_pending"] == 8
    # Org a drains and d's backlog grows: each pass replaces the counts of its own orgs,
    # so the total moves with the pass that read them, not a rotation later.
    client.backlog = {"b": 1, "c": 2, "d": 4}
    assert otel_probes._probe_invariants()["embed_pending"] == 3
    assert otel_probes._probe_invariants()["embed_pending"] == 7
    assert otel_probes._ROTATION.pending == {"b": 1, "c": 2, "d": 4}


def test_a_census_pass_with_no_slice_reads_every_org(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.settings import settings

    client = _SliceClient(["a", "b", "c"])
    monkeypatch.setattr(otel_probes, "_probe_client", lambda: client)
    monkeypatch.setattr(otel_probes, "_ROTATION", otel_probes._Rotation())
    # 0 orgs per pass, or fewer registered orgs than a slice holds: one pass is a rotation.
    monkeypatch.setattr(settings, "otel_invariants_orgs_per_pass", 0)
    assert otel_probes._probe_invariants()["embed_pending"] == 1
    monkeypatch.setattr(settings, "otel_invariants_orgs_per_pass", 5)
    assert otel_probes._probe_invariants()["embed_pending"] == 1
    assert client.passes == [("", None), ("", None)]


def test_every_census_table_read_is_bounded_by_the_slice() -> None:
    bounded = otel_probes._invariants_sql(bounded=True)
    for table in (
        "memory FINAL",
        "memory_embeddings FINAL",
        "entity_vectors FINAL",
        "entity_edges",
        "namespaces",
        "chunks",
    ):
        read = bounded.split(f"FROM loom.{table}", 1)[1].lstrip()
        assert read.startswith("WHERE org >= {start:String} AND org < {end:String}"), table
    assert "org < {end:String}" not in otel_probes._invariants_sql(bounded=False)
