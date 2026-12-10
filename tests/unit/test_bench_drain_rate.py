"""The delivery drain-rate harness (`bench/scale_drain.py`): fake stores, a fake pass and
a fake clock."""

from __future__ import annotations

import argparse
from types import SimpleNamespace
from typing import Any

import pytest

from bench import scale_drain as drain
from bench import scale_load
from server.memory.app import pg_delivery as app
from server.memory.store import pg_memory, pg_publish
from server.memory.workers.pg_delivery import DeliveryResult
from server.settings import settings
from server.workers import pass_context


def test_the_gate_plan_spreads_40_revisions_a_namespace_over_500_orgs() -> None:
    plan = drain.drain_plan(20_000, 500, "r1")
    per_namespace: dict[tuple[str, str], int] = {}
    for scope in plan:
        per_namespace[scope] = per_namespace.get(scope, 0) + 1
    assert len(per_namespace) == 500 and set(per_namespace.values()) == {40}
    assert len({org for org, _ in plan}) == 500
    assert all(org.startswith("scale-drain-r1-") for org, _ in plan)
    # The oldest 500 leases, one claim batch, span every namespace.
    assert len(set(plan[:500])) == 500
    assert drain.commit_size(500) % 500 == 0


def test_one_namespace_gives_one_group_a_pass() -> None:
    plan = drain.drain_plan(2_000, 1, "r1")
    assert set(plan[:500]) == {("scale-drain-r1-0", "ns0")}


def test_more_namespaces_than_orgs_share_the_500_orgs() -> None:
    plan = drain.drain_plan(1_000, 1_000, "r1")
    assert len({org for org, _ in plan}) == 500 and len(set(plan)) == 1_000


class Clock:
    def __init__(self) -> None:
        self.t = 0.0
        self.sleeps: list[float] = []

    def now(self) -> float:
        return self.t

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.t += seconds


def _passes(clock: Clock, results: list[dict[str, Any]], owed: list[int]) -> tuple[Any, Any]:
    """A fake run_pass that takes each result's seconds and marks itself idle as the
    worker does, and a backlog that reads `owed` in turn."""
    left = list(owed)

    async def run_pass() -> DeliveryResult:
        r = dict(results.pop(0))
        clock.t += r.pop("seconds", 1.0)
        result = DeliveryResult(**r)
        if not result.claimed and not result.published_audits:
            pass_context.mark_idle()
        return result

    async def backlog() -> int:
        return left.pop(0)

    return run_pass, backlog


async def _loop(clock: Clock, results: list[dict[str, Any]], owed: list[int], **kw: Any) -> Any:
    run_pass, backlog = _passes(clock, results, owed)
    probes = drain.Probes()
    with probes.installed():
        return await drain.drain_loop(
            run_pass,
            backlog,
            probes,
            max_seconds=kw.get("max_seconds", 3600),
            now=clock.now,
            sleep=clock.sleep,
        )


async def test_the_rates_count_the_wait_between_passes_and_not_after_the_last() -> None:
    clock = Clock()
    full = {"claimed": 500, "published": 500, "seconds": 1.5}
    passes, wall, ended = await _loop(clock, [full, full], [500, 0])
    assert ended == "drained" and wall == 5.0 and clock.sleeps == [2.0]
    for p in passes:
        p["groups_started"] = 500
    figures = drain.run_figures(passes, wall)
    assert figures["drain_rate"] == 200.0
    assert figures["pass_rate"] == pytest.approx(1000 / 3.0)
    assert figures["seconds_per_group"] == pytest.approx(3.0 / 1000)
    assert figures["seconds_per_claim"] == pytest.approx(3.0 / 1000)


@pytest.mark.parametrize(
    ("interval", "result", "wait"),
    [
        (2, {"claimed": 0, "published": 0}, 10.0),  # idle
        (2, {"claimed": 0, "published": 0, "published_audits": 3}, 2.0),  # outbox only
        (2, {"claimed": 5, "published": 5}, 2.0),
        (0, {"claimed": 5, "published": 5}, 0.0),
        (0, {"claimed": 0, "published": 0}, 10.0),  # idle at interval 0 too
    ],
)
async def test_the_wait_is_the_supervisors(
    monkeypatch: pytest.MonkeyPatch, interval: int, result: dict[str, Any], wait: float
) -> None:
    monkeypatch.setattr(settings, "pg_delivery_interval_seconds", interval)
    clock = Clock()
    last = {"claimed": 1, "published": 1}
    _, _, ended = await _loop(clock, [result, last], [1, 0])
    assert ended == "drained" and clock.sleeps == [wait]


async def test_a_pass_claiming_nothing_while_leases_run_waits_and_the_loop_ends_at_zero() -> None:
    clock = Clock()
    nothing = {"claimed": 0, "published": 0}
    results = [{"claimed": 3, "published": 1}, nothing, nothing, {"claimed": 2, "published": 2}]
    passes, _, ended = await _loop(clock, results, [2, 2, 2, 0])
    assert ended == "drained" and len(passes) == 4
    assert clock.sleeps == [2.0, 10.0, 10.0]
    # published < claimed with failed 0 and check_time never raising is not a cut
    assert not passes[0]["cut"]


async def test_max_seconds_ends_the_loop_with_the_backlog_left() -> None:
    clock = Clock()
    full = {"claimed": 500, "published": 500, "seconds": 30.0}
    passes, _, ended = await _loop(clock, [full] * 3, [10, 10, 10], max_seconds=63)
    assert ended == "max_seconds" and len(passes) == 2
    out = _out(ended=ended, verification={"missing": {"memory": 10}, "postgres": {"owed": 10}})
    assert drain.exit_reason(out).startswith("the drain ended: max_seconds")


async def test_a_failed_publish_voids_the_run() -> None:
    _, _, ended = await _loop(Clock(), [{"claimed": 5, "published": 4, "failed": 1}], [1])
    assert ended == "voided: 1 failed publishes"


async def _release(claims: list[Any]) -> None:
    pass


async def test_clickhouse_stopping_a_namespace_voids_the_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The one-by-one path stops with no log line: the probe reads the _Stopped itself.
    async def publish(group: list[Any], run: Any) -> None:
        raise app._Stopped from ConnectionError("refused")

    monkeypatch.setattr(app, "_publish_namespace", publish)
    monkeypatch.setattr(pg_memory, "release", _release)
    claims = [SimpleNamespace(org="o", namespace="n", seq=1)]

    async def run_pass() -> DeliveryResult:
        landed, failed = await app.publish_claims(claims, refused=[])  # type: ignore[arg-type]
        return DeliveryResult(claimed=1, published=landed, failed=failed)

    async def owed() -> int:
        return 1

    clock = Clock()
    probes = drain.Probes()
    with probes.installed():
        passes, _, ended = await drain.drain_loop(
            run_pass, owed, probes, max_seconds=60, now=clock.now, sleep=clock.sleep
        )
    assert len(passes) == 1 and not passes[0]["cut"]
    assert ended == "voided: a pass stopped (ConnectionError('refused'))"


async def test_the_audit_outbox_stopping_a_pass_voids_it(monkeypatch: pytest.MonkeyPatch) -> None:
    async def claim_outbox(limit: int, **_: object) -> tuple[list[dict[str, Any]], int, float]:
        return [{"org": "o", "seq": 1}], 0, 0.0

    async def publish_audits(rows: list[dict[str, Any]], start_by: float) -> Exception:
        return pg_publish.ClaimExpired("start_by passed")

    monkeypatch.setattr(pg_memory, "claim_outbox", claim_outbox)
    monkeypatch.setattr(app, "_publish_audits", publish_audits)
    probes = drain.Probes()
    with probes.installed():
        assert await app.publish_audit_outbox(10) == 0
    assert probes.voided == "the audit outbox stopped a pass (ClaimExpired('start_by passed'))"
    assert app._stops_pass.__name__ == "_stops_pass"  # restored


async def test_the_time_running_out_inside_a_namespace_is_a_cut_not_a_stop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def publish(group: list[Any], run: Any) -> None:
        run.stop_at = 0.0
        run.check_time()

    monkeypatch.setattr(app, "_publish_namespace", publish)
    monkeypatch.setattr(pg_memory, "release", _release)
    claims = [SimpleNamespace(org="o", namespace="n", seq=1)]
    probes = drain.Probes()
    with probes.installed():
        await app.publish_claims(claims, refused=[])  # type: ignore[arg-type]
    assert probes.cut and probes.voided == ""
    assert app._Pass.check_time.__name__ == "check_time"  # restored


async def test_the_drain_owes_the_audit_outbox_too(monkeypatch: pytest.MonkeyPatch) -> None:
    # A cut pass's re-claimed deliveries defer their audit rows: the drain waits for them.
    async def backlog(cap: int) -> Any:
        return SimpleNamespace(pending=0)

    async def outbox_backlog(cap: int) -> Any:
        return SimpleNamespace(pending=1)

    monkeypatch.setattr(pg_memory, "backlog", backlog)
    monkeypatch.setattr(pg_memory, "outbox_backlog", outbox_backlog)
    assert await drain.owed() == 1


async def test_a_failed_pass_voids_the_run_and_keeps_the_passes_before_it() -> None:
    clock = Clock()
    run_pass, backlog = _passes(clock, [{"claimed": 5, "published": 5}], [3])

    async def failing() -> DeliveryResult:
        if not clock.sleeps:
            return await run_pass()
        raise TimeoutError("claim_due")

    probes = drain.Probes()
    with probes.installed():
        passes, _, ended = await drain.drain_loop(
            failing, backlog, probes, max_seconds=60, now=clock.now, sleep=clock.sleep
        )
    assert len(passes) == 1 and ended == "voided: a pass failed (TimeoutError: claim_due)"


async def test_the_probes_count_groups_formed_and_started_and_read_the_cut(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The pass's time runs out during the second group: check_time stops the third.
    released: list[Any] = []

    async def publish(group: list[Any], run: Any) -> None:
        run.landed += len(group)
        if run.landed == 2:
            run.stop_at = 0.0

    async def release(claims: list[Any]) -> None:
        released.extend(claims)

    monkeypatch.setattr(app, "_publish_namespace", publish)
    monkeypatch.setattr(pg_memory, "release", release)
    claims = [SimpleNamespace(org="o", namespace=f"n{i}", seq=i) for i in range(3)]
    probes = drain.Probes()
    with probes.installed():
        landed, failed = await app.publish_claims(claims, refused=[])  # type: ignore[arg-type]
    assert (landed, failed) == (2, 0)
    assert (probes.formed, probes.started, probes.cut, probes.voided) == (3, 2, True, "")
    assert released == claims
    assert app.publish_claims.__name__ == "publish_claims"  # restored


def test_the_fences_are_the_lock_tables_statements_per_group() -> None:
    tally = drain.statement_tally(
        [
            ("Select", drain.FENCE_TABLE, 400, 4000.0),
            ("Insert", drain.FENCE_TABLE, 200, 2000.0),
            ("Insert", "loom.memory", 100, 500.0),
        ]
    )
    assert tally["fence_statements"] == 600 and tally["fence_seconds"] == 6.0
    figures = {"seconds_per_group": 0.12}
    fences = drain.fence_figures(tally, figures, 100)
    assert fences["fence_statements_per_group"] == 6.0
    assert fences["fence_seconds_per_group"] == pytest.approx(0.06)
    assert fences["fence_share"] == pytest.approx(0.5)


def _pass(**kw: Any) -> dict[str, Any]:
    base = {
        "claimed": 500,
        "published": 300,
        "groups_formed": 500,
        "groups_started": 300,
        "seconds": 30.0,
        "slept": 2.0,
    }
    return {**base, **kw}


def test_the_projection_of_a_cut_pass_runs_from_the_cost_of_a_group() -> None:
    p = drain.projection([_pass()], fence_s=15.0, lease_s=30)
    assert p["seconds_per_group"] == pytest.approx(0.05)
    assert p["rate"] == pytest.approx(500 / 27)  # 18.5, not 500 / 17 = 29.4
    assert not p["upper_bound"]


def test_a_projected_pass_still_cut_is_an_upper_bound() -> None:
    p = drain.projection([_pass()], fence_s=0.0, lease_s=30)
    assert p["seconds_per_group"] == pytest.approx(0.1)
    assert p["rate"] == pytest.approx(301 / 32.1)
    assert p["upper_bound"]


def test_the_projection_of_an_uncut_pass_and_of_one_namespace() -> None:
    uncut = _pass(published=500, groups_started=500, seconds=20.0)
    assert drain.projection([uncut], fence_s=10.0, lease_s=30)["rate"] == pytest.approx(500 / 12)
    one = _pass(published=500, groups_formed=1, groups_started=1, seconds=3.0)
    p = drain.projection([one], fence_s=1.0, lease_s=30)
    assert p["rate"] == pytest.approx(500 / (2.0 + 2))


def test_the_decision_names_the_fences_before_concurrency() -> None:
    assert drain.decision(50, 150, 60, 0.2).startswith("drop the KeeperMap fences")
    assert drain.decision(50, 80, 60, 0.2).startswith("concurrent passes")
    assert drain.decision(50, 80, 130, 0.2).startswith("set the delivery interval")
    assert drain.decision(50, 80, 60, 0.95).endswith("worker shards")
    assert drain.decision(120, 300, 200, 0.2) == "no change"


@pytest.mark.parametrize(
    ("rate", "verdict"),
    [(115.9, "fail"), (116.0, "below peak"), (346.9, "below peak"), (347.0, "keeps up at peak")],
)
def test_the_verdict_boundaries(rate: float, verdict: str) -> None:
    out = drain.verdict(rate)
    assert out["verdict"] == verdict
    assert (out["write_rate"], out["peak_rate"]) == (116.0, 347.0)
    if verdict == "below peak":
        assert out["peak_hour_backlog"] == round((347 - rate) * 3600)


def _measured(published: int, wall: float, **kw: Any) -> dict[str, Any]:
    p = _pass(published=published, groups_started=published, seconds=wall / 2)
    return {
        "passes": [p],
        "wall_s": wall,
        "load_max": 1.0,
        "cpu_seconds": wall / 10,
        "pg_statements": {"source": "xact_commit", "count": 10},
        "loop_lag_p99_ms": 1.0,
        **kw,
    }


def _out(**kw: Any) -> dict[str, Any]:
    base = {
        "ended": "drained",
        "verification": {"missing": {"memory": 0}, "postgres": {"owed": 0, "parked": 0}},
        "gate_shape": True,
        "verdict": None,
        "drain_rate": 0.0,
    }
    return {**base, **kw}


def test_the_verdict_is_the_measured_rate_never_the_projection() -> None:
    tally = {"fence_statements": 0, "fence_seconds": 2.0, "by_table": {}}
    out = drain.summarize(_measured(500, 4.3137), tally, 100, 5.0, lease_s=30, gate_shape=True)
    assert out["drain_rate"] < 116 and out["n1_projection"]["rate"] > 116
    assert out["verdict"]["verdict"] == "fail"
    assert out["n1_projection"]["derived"]
    assert out["decision"].startswith("drop the KeeperMap fences")
    assert drain.exit_reason(_out(**out)).startswith("drain rate 115.9")
    passing = drain.summarize(_measured(500, 4.0), tally, 100, 5.0, lease_s=30, gate_shape=True)
    assert passing["verdict"]["verdict"] == "below peak"
    assert drain.exit_reason(_out(**passing)) == ""


def test_a_saturated_run_gives_no_verdict() -> None:
    tally = {"fence_statements": 0, "fence_seconds": 0.0, "by_table": {}}
    loaded = _measured(500, 2.0, load_max=10_000.0)
    out = drain.summarize(loaded, tally, 100, 5.0, lease_s=30, gate_shape=True)
    assert out["saturated"] and out["verdict"] is None
    assert drain.exit_reason(_out(**out)) == "the run is saturated: no verdict"
    slow = drain.summarize(_measured(500, 2.0), tally, 100, 101.0, lease_s=30, gate_shape=True)
    assert slow["saturated"] == ["ClickHouse insert p90 101 ms past 100"]


def test_another_shape_records_its_figures_without_a_verdict() -> None:
    tally = {"fence_statements": 0, "fence_seconds": 0.0, "by_table": {}}
    out = drain.summarize(_measured(500, 10.0), tally, 100, 5.0, lease_s=30, gate_shape=False)
    assert out["verdict"] is None and out["drain_rate"] == 50.0
    assert drain.exit_reason(_out(**out, **{"gate_shape": False})) == ""


def test_a_publish_left_undone_exits_non_zero() -> None:
    parked = _out(verification={"missing": {"memory": 0}, "postgres": {"parked": 2}})
    assert drain.exit_reason(parked) == "2 parked left in Postgres"
    missing = _out(verification={"missing": {"memory_embeddings": 1}, "postgres": {}})
    assert drain.exit_reason(missing) == "1 revisions missing from loom.memory_embeddings"


class FakePg:
    """Canned answers by statement."""

    def __init__(self, **answers: Any) -> None:
        self.answers = {
            "memory_current": 0,
            "memory_deliveries": 0,
            "audit_outbox": 0,
            "loom.authority": "postgres",
            "synchronous_standby_names": "FIRST 1 (loom_standby)",
            "synchronous_commit": "on",
            "pg_stat_replication": ["sync"],
            "pg_stat_activity": 0,
            "server_version": "16.4",
            **answers,
        }

    def _answer(self, sql: str) -> Any:
        return next(v for k, v in self.answers.items() if k in sql)

    async def fetchval(self, sql: str, *args: Any) -> Any:
        return self._answer(sql)

    async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        return [{"sync_state": s} for s in self._answer(sql)]


async def test_a_postgres_of_the_gates_profile_is_recorded() -> None:
    profile = await drain.postgres_profile(FakePg())
    assert profile == {
        "server_version": "16.4",
        "synchronous_standby_names": "FIRST 1 (loom_standby)",
        "synchronous_commit": "on",
        "standby_sync_state": ["sync"],
    }


@pytest.mark.parametrize(
    ("answers", "refusal"),
    [
        ({"memory_current": 3}, "memory heads of other orgs"),
        ({"memory_deliveries": 4}, "owes 4 memory deliveries"),
        ({"audit_outbox": 1}, "1 outbox audit rows"),
        ({"loom.authority": "clickhouse"}, "not postgres"),
        ({"synchronous_standby_names": ""}, "no synchronous standby"),
        ({"pg_stat_replication": ["async"]}, "no synchronous standby"),
        ({"pg_stat_replication": []}, "no synchronous standby"),
        ({"synchronous_commit": "local"}, "would not wait on the standby"),
        ({"pg_stat_activity": 2}, "2 other client sessions"),
    ],
)
async def test_a_postgres_the_figures_would_not_be_of_is_refused(
    answers: dict[str, Any], refusal: str
) -> None:
    with pytest.raises(SystemExit, match=refusal):
        await drain.postgres_profile(FakePg(**answers))


async def test_the_standbys_walsender_is_not_a_client_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The count reads client backends only: a walsender is no client.
    sql: list[str] = []
    pg = FakePg()
    fetchval = pg.fetchval

    async def seen(statement: str, *args: Any) -> Any:
        sql.append(statement)
        return await fetchval(statement, *args)

    monkeypatch.setattr(pg, "fetchval", seen)
    await drain.postgres_profile(pg)
    (activity,) = [s for s in sql if "pg_stat_activity" in s]
    assert "backend_type = 'client backend'" in activity


class FakeCh:
    def __init__(self, other: int, mine: int = 0) -> None:
        self.other, self.mine = other, mine

    def query(self, sql: str, parameters: Any = None) -> Any:
        n = self.mine if "startsWith(org, {p" in sql else self.other
        return SimpleNamespace(result_rows=[[n]])


def test_a_clickhouse_with_another_orgs_rows_or_this_runs_is_refused() -> None:
    with pytest.raises(SystemExit, match="memory rows of other orgs"):
        drain.check_clickhouse(FakeCh(other=1), "scale-drain-r1-")
    with pytest.raises(SystemExit, match="already have rows"):
        drain.check_clickhouse(FakeCh(other=0, mine=1), "scale-drain-r1-")
    drain.check_clickhouse(FakeCh(other=0), "scale-drain-r1-")


def test_an_env_naming_other_stores_than_the_workers_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "ch_host", "ch-a")
    monkeypatch.setattr(settings, "ch_port", 8123)
    monkeypatch.setattr(settings, "ch_database", "loom")
    monkeypatch.setattr(settings, "pg_dsn", "postgresql://pg-a/loom")
    same = {"LOOM_CH_HOST": "ch-a", "LOOM_PG_DSN": "postgresql://pg-a/loom"}
    drain.check_same_stores(same)
    with pytest.raises(SystemExit, match="LOOM_ENV_FILE"):
        drain.check_same_stores({**same, "LOOM_CH_HOST": "ch-b"})
    with pytest.raises(SystemExit, match="another Postgres"):
        drain.check_same_stores({**same, "LOOM_PG_DSN": "postgresql://pg-b/loom"})
    monkeypatch.setattr(settings, "ch_database", "other")
    with pytest.raises(SystemExit, match="reads only the loom database"):
        drain.check_same_stores(same)


def test_another_authority_or_a_providers_embedder_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import server.embedding

    monkeypatch.setattr(settings, "storage_authority", "clickhouse")
    with pytest.raises(SystemExit, match="not postgres"):
        drain.check_process()
    monkeypatch.setattr(settings, "storage_authority", "postgres")
    paid = SimpleNamespace(model_name="text-embedding-3-large")
    monkeypatch.setattr(server.embedding, "get_embedder", lambda: paid)
    with pytest.raises(SystemExit, match="not the fake one"):
        drain.check_process()
    monkeypatch.setattr(
        server.embedding, "get_embedder", lambda: SimpleNamespace(model_name="fake-ngram-3072")
    )
    drain.check_process()


def _args(*argv: str) -> argparse.Namespace:
    p = argparse.ArgumentParser()
    drain.add_parser(p.add_subparsers(dest="cmd"), scale_load._number)
    return p.parse_args(["drain", "--out", "x.json", *argv])


def test_the_gate_shape_is_the_default() -> None:
    args = _args()
    assert (args.backlog, args.namespaces, args.updates) == (20_000, 500, False)
    assert (args.batch_rows, args.interval, args.max_seconds) == (None, None, 3600)
    assert drain.delivery_settings()["defaults"]


def test_batch_rows_and_interval_change_the_run_and_its_spec(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.workers import registry

    monkeypatch.setattr(settings, "pg_delivery_batch_rows", settings.pg_delivery_batch_rows)
    monkeypatch.setattr(
        settings, "pg_delivery_interval_seconds", settings.pg_delivery_interval_seconds
    )
    drain.apply_overrides(_args("--batch-rows", "250", "--interval", "0"))
    spec = next(s for s in registry.enabled_workers() if s.name == "pg_delivery")
    assert spec.interval_seconds == 0
    recorded = drain.delivery_settings()
    assert recorded["pg_delivery_batch_rows"] == 250
    assert recorded["pg_delivery_interval_seconds"] == 0
    assert not recorded["defaults"]
