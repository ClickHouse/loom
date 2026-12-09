"""The namespace_gc worker retires registered bench
namespaces by idleness through the list-scoped purge saga;
its census SQL names the registry, not a prefix."""

from __future__ import annotations

import functools
import json
from datetime import datetime, timedelta
from typing import Any

import pytest

from server.core import ch_params
from server.identity.store import namespace_census as census
from server.identity.workers import namespace_gc as gc
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl

local = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")


class _CH:
    def __init__(self, rows: list[dict[str, Any]] | None = None) -> None:
        self.rows = rows or []
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def query_all(self, sql: str, params: dict[str, Any] | None = None):
        self.calls.append((sql, params or {}))
        return list(self.rows)


def _cand(org: str, ns: str, rows: int = 3) -> dict[str, Any]:
    return {"org": org, "namespace": ns, "owner_email": "b", "live_rows": rows, "last_write": None}


@pytest.mark.asyncio
async def test_a_pass_binds_the_bench_names_and_skips_memory_without_one() -> None:
    ch = _CH([_cand("clickhouse", "lme-a")])
    await census.bench_gc_candidates(
        idle_hours=24, org="clickhouse", namespaces=("lme-a",), limit=5, ch=ch
    )
    (names_sql, names_params), (sql, params) = ch.calls
    for text in (names_sql, sql):
        assert "retention_days" not in text, "a bench namespace is never on a TTL"
        assert "LIKE" not in text, "the registry, not a prefix, names the candidates"
    assert names_params == {"idle": 24, "org": "clickhouse", "nss": ["lme-a"]}
    assert params == {"idle": 24, "names": [("clickhouse", "lme-a")], "lim": 5}
    # no bench name, no memory read
    ch = _CH()
    assert await census.bench_gc_candidates(idle_hours=24, ch=ch) == []
    assert len(ch.calls) == 1


def _memory(org: str, ns: str, rows: int, *, days: int = 2, tombstoned: bool = False) -> str:
    gone = "now()" if tombstoned else "NULL"
    return (
        "INSERT INTO loom.memory (org, namespace, agent, memory_key, memory_type, value,"
        f" created_at, tombstoned_at) SELECT '{org}', '{ns}', 'a', toString(number), 'fact',"
        f" 'v', now() - INTERVAL {days} DAY, {gone} FROM numbers({rows})"
    )


def _registered(
    org: str, ns: str, kind: str = "bench", hours_ago: int = 48, version: int = 0
) -> str:
    """One registry version; a higher `version` is a later `updated_at`."""
    return (
        "INSERT INTO loom.namespaces (org, namespace, owner_email, kind, created_at,"
        f" updated_at) VALUES ('{org}', '{ns}', 'b', '{kind}', now() - INTERVAL"
        f" {hours_ago} HOUR, now() - INTERVAL {10 - version} MINUTE)"
    )


def _mark(org: str, ns: str, hours_ago: int = 1) -> str:
    return (
        f"INSERT INTO loom.namespace_write_marks VALUES ('{org}', '{ns}', 'memory',"
        f" now64(3) - INTERVAL {hours_ago} HOUR)"
    )


class _Bound(LocalCH):
    """A LocalCH that keeps the bench names each candidate read binds."""

    def __init__(self, *setup: str) -> None:
        super().__init__(*setup)
        self.names: list[list[Any]] = []

    async def query_all(self, sql: str, params: dict[str, Any] | None = None, **_: Any) -> Any:
        if params and "names" in params:
            self.names.append(params["names"])
        return await super().query_all(sql, params)


def _gc_store(*statements: str) -> _Bound:
    return _Bound(ddl("memory"), ddl("namespaces"), ddl("namespace_write_marks"), *statements)


@local
@pytest.mark.asyncio
async def test_candidates_are_idle_bench_names_with_live_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # each name binds alone, so the order and the limit come from merging the slices
    monkeypatch.setattr(census, "chunks", functools.partial(ch_params.chunks, limit=1))
    ch = _gc_store(
        _registered("dev", "lme-idle"),
        _memory("dev", "lme-idle", 3, days=3),
        # written to an hour ago
        _registered("dev", "lme-busy"),
        _memory("dev", "lme-busy", 3),
        _mark("dev", "lme-busy"),
        # no write mark, memory written today
        _registered("dev", "lme-fresh"),
        _memory("dev", "lme-fresh", 3, days=0),
        # a write mark 30 hours old, newer than its 4-day-old memory
        _registered("dev", "lme-marked"),
        _memory("dev", "lme-marked", 2, days=4),
        _mark("dev", "lme-marked", hours_ago=30),
        # a write mark 30 hours old, memory written today: both clocks must be past the window
        _registered("dev", "lme-mixed"),
        _memory("dev", "lme-mixed", 3, days=0),
        _mark("dev", "lme-mixed", hours_ago=30),
        # registered inside the idle window
        _registered("dev", "lme-new", hours_ago=1),
        _memory("dev", "lme-new", 3),
        # nothing live
        _registered("dev", "lme-gone"),
        _memory("dev", "lme-gone", 3, tombstoned=True),
        # not a bench namespace
        _registered("dev", "prod", kind="memory"),
        _memory("dev", "prod", 3),
        # registered bench, then re-registered as memory
        _registered("dev", "lme-kept"),
        _registered("dev", "lme-kept", kind="memory", version=1),
        _memory("dev", "lme-kept", 3),
        # registered as memory, then re-registered as bench
        _registered("dev", "lme-late", kind="memory"),
        _registered("dev", "lme-late", version=1),
        _memory("dev", "lme-late", 1, days=4),
        # the same bench name in another org
        _registered("ops", "lme-idle"),
        _memory("ops", "lme-idle", 2),
    )
    found = await census.bench_gc_candidates(idle_hours=24, ch=ch)
    assert all(len(names) == 1 for names in ch.names)
    # oldest write first
    assert [(c.org, c.namespace, c.live_rows) for c in found] == [
        ("dev", "lme-late", 1),
        ("dev", "lme-idle", 3),
        ("ops", "lme-idle", 2),
        ("dev", "lme-marked", 2),
    ]
    # the write mark, not the 4-day-old memory row, is the last write (each statement
    # rebuilds the store, so the two reads of now64() differ by seconds)
    mark = await ch.query_one(
        "SELECT last_write FROM loom.namespace_write_marks WHERE namespace = 'lme-marked'"
    )
    assert mark is not None
    last_write = datetime.fromisoformat(str(found[-1].last_write))
    assert abs(last_write - datetime.fromisoformat(mark["last_write"])) < timedelta(minutes=1)
    oldest = await census.bench_gc_candidates(idle_hours=24, limit=1, ch=ch)
    assert [(c.org, c.namespace) for c in oldest] == [("dev", "lme-late")]
    in_ops = await census.bench_gc_candidates(idle_hours=24, org="ops", ch=ch)
    assert [(c.org, c.namespace) for c in in_ops] == [("ops", "lme-idle")]
    named = await census.bench_gc_candidates(idle_hours=24, namespaces=("lme-idle",), ch=ch)
    assert [(c.org, c.namespace) for c in named] == [("dev", "lme-idle"), ("ops", "lme-idle")]
    both = await census.bench_gc_candidates(
        idle_hours=24, org="ops", namespaces=("lme-idle",), ch=ch
    )
    assert [(c.org, c.namespace) for c in both] == [("ops", "lme-idle")]


@local
@pytest.mark.asyncio
async def test_a_pass_reads_only_the_rows_of_names_it_can_purge() -> None:
    """Another tenant's 20,000 memory rows and 20,000 write marks stay unread, and so do
    the rows of a bench name written to inside the idle window."""
    ch = _gc_store(
        _registered("big", "prod", kind="memory"),
        _memory("big", "prod", 20_000),
        "INSERT INTO loom.namespace_write_marks SELECT 'big', toString(number), 'memory',"
        " now64(3) FROM numbers(20000)",
        _registered("dev", "lme-busy"),
        _memory("dev", "lme-busy", 20_000),
        _mark("dev", "lme-busy"),
        _registered("dev", "lme-a"),
        _memory("dev", "lme-a", 3),
        "SET max_rows_to_read = 2000",
    )
    found = await census.bench_gc_candidates(idle_hours=24, limit=200, ch=ch)
    assert [(c.namespace, c.live_rows) for c in found] == [("lme-a", 3)]


@local
@pytest.mark.asyncio
async def test_a_pass_over_thousands_of_purged_bench_names_still_answers() -> None:
    """A purge leaves the registry row and the write mark, so the registry keeps every
    bench name ever purged. Six thousand of them bind in slices that each fit one
    parameter, and another tenant's 20,000 memory rows stay unread."""
    ch = _gc_store(
        "INSERT INTO loom.namespaces (org, namespace, owner_email, kind, created_at)"
        " SELECT 'dev', concat('lme-purged-', toString(number)), 'b', 'bench',"
        " now() - INTERVAL 30 DAY FROM numbers(6000)",
        "INSERT INTO loom.namespace_write_marks SELECT org, namespace, 'memory',"
        " now64(3) - INTERVAL 29 DAY FROM loom.namespaces",
        _registered("big", "prod", kind="memory"),
        _memory("big", "prod", 20_000),
        _registered("dev", "lme-a"),
        _memory("dev", "lme-a", 3, days=3),
        "SET max_rows_to_read = 15000",
    )
    found = await census.bench_gc_candidates(idle_hours=24, limit=200, ch=ch)
    assert [(c.namespace, c.live_rows) for c in found] == [("lme-a", 3)]
    assert len(ch.names) > 1
    assert sum(len(names) for names in ch.names) == 6001
    assert all(ch_params.fits(names) for names in ch.names)


@pytest.mark.asyncio
async def test_pass_submits_one_purging_loom_only_list_saga_per_batch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    submitted: list[Any] = []

    class _Out:
        erasure_id = "e1"
        status = "completed"
        residue_count = 0

    async def _fake_request(inp):
        submitted.append(inp)
        return _Out()

    import server.erasure.app.handlers as erasure_mod

    monkeypatch.setattr(erasure_mod, "handle_erasure_request", _fake_request)
    ch = _CH(
        [
            _cand("dev", "lme-a"),
            _cand("dev", "lme-b"),
            _cand("dev", "mb-c"),
            _cand("clickhouse", "td-d"),
        ]
    )
    res = await gc.run_pass(
        gc.GcConfig(idle_hours=24, batch=2, sagas_per_pass=10, external=False), ch=ch
    )
    assert res.candidates == 4 and res.candidate_rows == 12
    # dev: 3 names → 2 sagas (2 + 1); clickhouse: 1 saga
    assert res.sagas == 3 and res.erased == 4 and res.stopped_on == ""
    first = submitted[0]
    assert first.org == "dev" and first.scope_type == "namespace_list"
    assert first.purge is True and first.external is False
    assert json.loads(first.scope_value) == {
        "namespaces": ["lme-a", "lme-b"],
        "purge": True,
        "external": False,
    }
    assert first.requester == gc.REQUESTER
    assert {s.org for s in submitted} == {"dev", "clickhouse"}


@pytest.mark.asyncio
async def test_sagas_per_pass_bounds_the_work(monkeypatch: pytest.MonkeyPatch) -> None:
    submitted: list[Any] = []

    class _Out:
        erasure_id = "e"
        status = "completed"
        residue_count = 0

    async def _fake_request(inp):
        submitted.append(inp)
        return _Out()

    import server.erasure.app.handlers as erasure_mod

    monkeypatch.setattr(erasure_mod, "handle_erasure_request", _fake_request)
    ch = _CH([_cand("dev", f"lme-{i}") for i in range(5)])
    res = await gc.run_pass(gc.GcConfig(batch=2, sagas_per_pass=1), ch=ch)
    assert len(submitted) == 1 and res.sagas == 1 and res.erased == 2
    # the candidate read is bounded to what the pass can erase
    assert ch.calls[-1][1]["lim"] == 2


@pytest.mark.asyncio
async def test_a_saga_that_does_not_complete_stops_the_pass(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _Out:
        erasure_id = "e9"
        status = "failed"
        residue_count = 500

    async def _fake_request(inp):
        return _Out()

    import server.erasure.app.handlers as erasure_mod

    monkeypatch.setattr(erasure_mod, "handle_erasure_request", _fake_request)
    ch = _CH([_cand("dev", "lme-a"), _cand("dev", "lme-b")])
    res = await gc.run_pass(gc.GcConfig(batch=1, sagas_per_pass=5), ch=ch)
    assert res.sagas == 1 and res.erased == 0 and res.stopped_on == "e9:failed"


@pytest.mark.asyncio
async def test_dry_run_submits_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    import server.erasure.app.handlers as erasure_mod

    async def _boom(inp):
        raise AssertionError("dry run must not submit")

    monkeypatch.setattr(erasure_mod, "handle_erasure_request", _boom)
    ch = _CH([_cand("dev", "lme-a")])
    res = await gc.run_pass(gc.GcConfig(dry_run=True), ch=ch)
    assert res.candidates == 1 and res.sagas == 0 and res.names == ["lme-a"]


def test_config_reads_the_settings() -> None:
    from server.settings import settings

    cfg = gc.GcConfig.from_settings()
    assert cfg.idle_hours == settings.namespace_gc_idle_hours == 24
    assert cfg.batch == settings.namespace_gc_batch == 200
    assert cfg.external is False
    assert cfg.purge is True


def test_worker_is_registered_under_its_setting(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.settings import settings
    from server.workers import registry

    monkeypatch.setattr(settings, "namespace_gc_worker_enabled", True)
    names = [s.name for s in registry.enabled_workers()]
    assert "namespace_gc" in names
    spec = next(s for s in registry.enabled_workers() if s.name == "namespace_gc")
    assert spec.interval_seconds == settings.namespace_gc_interval_seconds
    monkeypatch.setattr(settings, "namespace_gc_worker_enabled", False)
    assert "namespace_gc" not in [s.name for s in registry.enabled_workers()]


def test_gc_cli_default_prefixes_are_the_bench_prefix_setting() -> None:
    from server.cli import hygiene
    from server.identity.app.namespace_autoregister import bench_prefixes

    assert hygiene._gc_default_prefixes() == bench_prefixes()
    assert "lme-" in bench_prefixes() and "td-" in bench_prefixes()
