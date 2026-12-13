"""An org's limits on live memories and knowledge sources: the ClickHouse authority checks
each write against the last measure plus this process's tally, which nothing under the
Postgres authority keeps or reads (its commits count, test_org_usage_counts.py)."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import Any

import pytest

from server.core import org_quota, pg
from server.core import runtime_overrides as ro
from server.core.errors import QuotaExceededError
from server.identity.store import org_usage
from server.identity.workers import org_usage_measure
from server.settings import settings
from server.workers import registry
from tests.unit.clock_fake import ManualClock
from tests.unit.schema_ddl import columns

T0 = 1_000_000.0


@pytest.fixture(autouse=True)
def fresh(monkeypatch: pytest.MonkeyPatch) -> ManualClock:
    org_quota.reset()
    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr(settings, "org_default_max_memories", 0)
    monkeypatch.setattr(settings, "org_default_max_documents", 0)
    monkeypatch.setattr(settings, "org_usage_measure_interval_s", 300)
    clock = ManualClock(t=T0)
    monkeypatch.setattr(org_quota.time, "time", clock.time)
    yield clock
    org_quota.reset()


class _Rows:
    """loom.org_usage as `refresh` reads it: rows newer than the cursor."""

    def __init__(self) -> None:
        self.rows: list[dict[str, Any]] = []

    def add(self, org: str, memories: int, documents: int, at: float) -> None:
        version = int(at * 1000) + len(self.rows)
        self.rows.append(
            {
                "org": org,
                "memories": memories,
                "documents": documents,
                "at_ms": int(at * 1000),
                "version": version,
            }
        )

    async def query_all(self, sql: str, params: dict[str, Any] | None = None) -> list[dict]:
        assert "FINAL" in sql
        return [r for r in self.rows if r["version"] > (params or {})["cursor"]]


def test_no_limit_admits_and_counts_nothing() -> None:
    org_quota.take("o", org_quota.MEMORIES, 10_000)
    assert org_quota.headroom("o", org_quota.MEMORIES) is None
    assert org_quota._state()["tally"] == {}
    assert not org_quota.limits_set()


def test_the_default_refuses_the_write_past_it(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "org_default_max_memories", 2)
    org_quota.take("o", org_quota.MEMORIES, 2)
    with pytest.raises(QuotaExceededError) as e:
        org_quota.take("o", org_quota.MEMORIES, 1)
    assert e.value.status_code == 409 and e.value.code == "QUOTA_EXCEEDED"
    extra = e.value.extra
    assert (extra["unit"], extra["limit"], extra["usage"], extra["adding"]) == ("memories", 2, 2, 1)
    assert "holds 2 live memories, and adding 1 would pass its limit of 2" in e.value.message
    # Another org and the other unit are not touched.
    org_quota.take("p", org_quota.MEMORIES, 2)
    org_quota.take("o", org_quota.DOCUMENTS, 50)


def test_a_delete_makes_room_and_an_own_limit_replaces_the_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "org_default_max_documents", 1)
    org_quota.take("o", org_quota.DOCUMENTS, 1)
    org_quota.record("o", org_quota.DOCUMENTS, -1)
    org_quota.take("o", org_quota.DOCUMENTS, 1)
    org_quota.set_limit("o", org_quota.DOCUMENTS, 3)
    org_quota.take("o", org_quota.DOCUMENTS, 2)
    assert org_quota.headroom("o", org_quota.DOCUMENTS) == 0
    org_quota.clear_limit("o", org_quota.DOCUMENTS)
    assert org_quota.limit("o", org_quota.DOCUMENTS) == 1


def test_a_write_that_retires_what_it_adds_is_admitted_at_the_limit() -> None:
    org_quota.set_limit("o", org_quota.MEMORIES, 3)
    org_quota.take("o", org_quota.MEMORIES, 3)
    with org_quota.retiring(3):  # a consolidation of three into one
        org_quota.check("o", org_quota.MEMORIES, 1)
    with org_quota.retiring(1), pytest.raises(QuotaExceededError) as e:
        org_quota.check("o", org_quota.MEMORIES, 2)
    assert e.value.extra["adding"] == 1
    assert org_quota._retiring.get() == 0


def test_an_org_over_its_limit_may_still_merge_and_move() -> None:
    org_quota.set_limit("o", org_quota.MEMORIES, 3)
    org_quota.record("o", org_quota.MEMORIES, 10)  # a limit lowered below what it holds
    with org_quota.retiring(2):
        org_quota.check("o", org_quota.MEMORIES, 1)
    with org_quota.retiring(1):  # a move without a redirect
        org_quota.check("o", org_quota.MEMORIES, 1)
    with pytest.raises(QuotaExceededError):
        org_quota.check("o", org_quota.MEMORIES, 1)


def test_code_repos_limit_falls_back_to_the_self_service_cap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "code_self_service_max_repos", 4)
    assert org_quota.limit("o", org_quota.CODE_REPOS) == 4
    org_quota.set_limit("o", org_quota.CODE_REPOS, 9)
    assert org_quota.limit("o", org_quota.CODE_REPOS) == 9
    assert not org_quota.limits_set()  # code_repos needs no measure


def test_adopt_takes_usable_rows_and_skips_the_rest(caplog: pytest.LogCaptureFixture) -> None:
    snapshot: ro.Snapshot = {
        ro.TENANT_QUOTA: {
            ("o", "memories"): {"limit": 5},
            ("o", "documents"): {"limit": 0},
            ("o", "bytes"): {"limit": 5},
            ("p", "memories"): {"limit": "5"},
            ("q",): {"limit": 5},
        }
    }
    org_quota.adopt(snapshot)
    org_quota.adopt(snapshot)
    assert org_quota.own_limit("o", "memories") == 5
    assert org_quota.own_limit("o", "documents") is None
    assert org_quota.own_limit("p", "memories") is None
    assert len([r for r in caplog.records if "not usable" in r.message]) == 4
    org_quota.adopt({})
    assert org_quota.own_limit("o", "memories") is None


@pytest.mark.asyncio
async def test_a_measure_replaces_the_tally_it_covers(fresh: ManualClock) -> None:
    org_quota.set_limit("o", org_quota.MEMORIES, 10)
    org_quota.take("o", org_quota.MEMORIES, 4)  # at T0
    store = _Rows()
    store.add("o", 7, 0, T0 + 30)  # counted after the four landed, with three older heads
    fresh.advance(40)
    org_quota.take("o", org_quota.MEMORIES, 1)  # after the measure: kept
    assert await org_quota.refresh(ch=store) == 1
    assert org_quota.usage("o", org_quota.MEMORIES) == 8
    # Nothing new: nothing read.
    assert await org_quota.refresh(ch=store) == 0


@pytest.mark.asyncio
async def test_the_pass_row_covers_an_org_with_no_row(fresh: ManualClock) -> None:
    org_quota.set_limit("o", org_quota.MEMORIES, 10)
    store = _Rows()
    store.add(org_quota.PASS_ROW, 0, 0, T0)
    await org_quota.refresh(ch=store)
    fresh.advance(10)
    org_quota.take("o", org_quota.MEMORIES, 2)
    org_quota.record("o", org_quota.MEMORIES, -2)  # added and deleted before the next pass
    store.add(org_quota.PASS_ROW, 0, 0, T0 + 300)  # the org holds none: no row
    fresh.advance(300)
    await org_quota.refresh(ch=store)
    assert org_quota._state()["tally"] == {}
    assert org_quota.usage("o", org_quota.MEMORIES) == 0
    assert org_quota.measure_age_s() == pytest.approx(10)


class _Unreadable:
    async def query_all(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
        raise ConnectionError("no ClickHouse")


@pytest.mark.asyncio
async def test_a_count_that_never_came_ages_from_when_the_limit_was_found(
    fresh: ManualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(org_quota, "_default_client", lambda: _Unreadable())
    monkeypatch.setattr(settings, "org_usage_refresh_s", 0)
    task = org_quota.start_refresh_loop()
    try:
        await asyncio.sleep(0)
        assert org_quota.measure_age_s() == 0.0  # no limit set: nothing counted
        org_quota.set_limit("o", org_quota.MEMORIES, 10)
        for _ in range(3):
            await asyncio.sleep(0)
        fresh.advance(2000)
        assert not org_quota.measured()
        assert org_quota.measure_age_s() == pytest.approx(2000)
    finally:
        task.cancel()


@pytest.mark.asyncio
async def test_a_zero_row_forgets_the_org(fresh: ManualClock) -> None:
    org_quota.set_limit("o", org_quota.MEMORIES, 10)
    store = _Rows()
    store.add("o", 5, 1, T0)
    await org_quota.refresh(ch=store)
    store.add("o", 0, 0, T0 + 300)
    await org_quota.refresh(ch=store)
    assert org_quota._state()["measures"] == {}


def test_old_buckets_fold_into_one(fresh: ManualClock) -> None:
    org_quota.set_limit("o", org_quota.MEMORIES, 10_000)
    for _ in range(200):
        org_quota.record("o", org_quota.MEMORIES, 1)
        fresh.advance(org_quota.BUCKET_S)
    buckets = org_quota._state()["tally"][("o", org_quota.MEMORIES)]
    assert len(buckets) <= 2 * 300 // org_quota.BUCKET_S + 2
    assert org_quota.usage("o", org_quota.MEMORIES) == 200


def test_the_postgres_authority_keeps_no_measure_or_tally(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(settings, "storage_authority", "postgres")
    monkeypatch.setattr(settings, "org_default_max_memories", 1)
    org_quota.set_limit("o", org_quota.DOCUMENTS, 1)
    org_quota.take("o", org_quota.MEMORIES, 5)
    org_quota.take("o", org_quota.DOCUMENTS, 5)
    assert org_quota.headroom("o", org_quota.MEMORIES) is None
    assert org_quota._state()["tally"] == {}
    assert org_quota.measure_age_s() == 0.0
    assert "org_usage_measure" not in registry.enabled_worker_names()


class _Measured:
    """The measure pass's statements over fixed tables."""

    def __init__(
        self, memories: dict[str, int], documents: dict[str, int], last: dict[str, tuple[int, int]]
    ) -> None:
        self.memories, self.documents, self.last = memories, documents, last
        self.inserted: list[dict[str, Any]] = []
        self.sql: list[str] = []

    async def query_all(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
        if "now64" in sql:
            return [{"t": datetime.fromtimestamp(T0, UTC), "ms": int(T0 * 1000)}]
        self.sql.append(sql)
        if "loom.memory FINAL" in sql:
            return [{"org": o, "n": n} for o, n in self.memories.items()]
        if "loom.documents FINAL" in sql:
            return [{"org": o, "n": n} for o, n in self.documents.items()]
        return [{"org": o, "memories": m, "documents": d} for o, (m, d) in self.last.items()]

    async def insert(self, table: str, rows: list[dict[str, Any]], **_: Any) -> None:
        assert table == "loom.org_usage"
        self.inserted.extend(rows)


@pytest.mark.asyncio
async def test_a_pass_writes_every_counted_org_and_the_ones_it_emptied(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ch = _Measured(
        memories={"same": 3, "grew": 5},
        documents={"grew": 1},
        last={"same": (3, 0), "grew": (4, 1), "emptied": (2, 0), "gone": (0, 0)},
    )
    monkeypatch.setattr(org_usage, "_default_client", lambda: ch)
    assert await org_usage_measure.run_pass() == 0  # no limit set: no statement
    assert ch.sql == []
    monkeypatch.setattr(settings, "org_default_max_memories", 100)
    # An unchanged org is written too: a pass that read an older `last` than an
    # overlapping pass wrote still leaves its own count for it.
    assert await org_usage_measure.run_pass() == 3
    assert [(r["org"], r["memories"], r["documents"]) for r in ch.inserted] == [
        ("", 0, 0),
        ("emptied", 0, 0),
        ("grew", 5, 1),
        ("same", 3, 0),
    ]
    assert {r["version"] for r in ch.inserted} == {int(T0 * 1000)}
    # Every row carries every column: FINAL keeps the newest row whole.
    assert all(set(r) == set(columns("org_usage")) for r in ch.inserted)
    assert len(ch.sql) == 3
    assert all("select_sequential_consistency = 1" in s for s in ch.sql)
