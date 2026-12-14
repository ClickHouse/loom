"""Each org's cost under the Postgres authority: the hourly rollup's allocation of
ClickHouse's own record of its work, the daily byte gauges, the marks that say what was
rolled up, the lanes' `pub.rows` and the org quota key a job's statements carry
(docs/operations/billing.md, "Cost per org")."""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from server.core import ch as ch_module
from server.insights.domain import usage_cost as uc
from server.insights.store import usage
from server.insights.workers import usage_cost_rollup as rollup
from server.llm import customer
from server.observability import usage_meter
from tests.unit.clickhouse_local import CLICKHOUSE, ddl, run

LANE = uc.LANE
WORKER = uc.WORKER


def _row(org: str = "", kind: str = "", table: str = "", **n: int) -> uc.LogRow:
    return uc.LogRow(
        org=org,
        kind=kind,
        table=table,
        cpu_us=n.get("cpu", 0),
        read_bytes=n.get("read", 0),
        reads=n.get("reads", 0),
        inserts=n.get("inserts", 0),
        written_rows=n.get("written", 0),
    )


# -- allocation -------------------------------------------------------------


def test_a_statement_counts_under_its_quota_keys_org() -> None:
    meters = uc.allocate(
        [
            _row("a", cpu=1000, read=3 << 20, reads=2),
            _row("a", WORKER, "loom.code_chunks", cpu=500, inserts=1, written=10),
            _row("b", cpu=200, reads=1),
        ],
        {},
        {},
    )
    assert meters["a"] == {
        uc.CPU: 1500,
        uc.READ_MIB: 3,
        uc.READS: 2,
        uc.INSERTS: 1,
        uc.WORKER_CPU: 500,
    }
    assert meters["b"] == {uc.CPU: 200, uc.READS: 1}
    # the hour's mark, even with nothing unattributed
    assert meters[uc.UNATTRIBUTED] == {uc.CPU: 0}


def test_statements_with_no_org_are_unattributed() -> None:
    meters = uc.allocate([_row("", cpu=70, reads=1), _row("*", cpu=30)], {}, {})
    assert meters == {uc.UNATTRIBUTED: {uc.CPU: 100, uc.READS: 1}}


def test_the_lanes_work_goes_by_each_orgs_published_revisions() -> None:
    lane = _row("", LANE, "loom.memory", cpu=900, read=0, reads=3, inserts=3, written=300)
    meters = uc.allocate([lane], {}, {"a": 2, "b": 1, "-": 50})
    assert meters["a"] == {uc.CPU: 600, uc.READS: 2, uc.INSERTS: 2}
    assert meters["b"] == {uc.CPU: 300, uc.READS: 1, uc.INSERTS: 1}
    assert meters[uc.UNATTRIBUTED] == {uc.CPU: 0}


def test_the_lanes_work_with_no_revision_published_is_unattributed() -> None:
    meters = uc.allocate([_row("", LANE, cpu=400, inserts=2)], {}, {})
    assert meters == {uc.UNATTRIBUTED: {uc.CPU: 400, uc.INSERTS: 2}}


def test_each_tables_merges_go_by_the_rows_each_org_wrote_into_it() -> None:
    rows = [
        _row("a", table="loom.code_chunks", inserts=1, written=30),
        _row("b", table="loom.code_chunks", inserts=1, written=10),
        _row("", LANE, "loom.memory", inserts=1, written=100),
    ]
    merges = {"loom.code_chunks": 400.0, "loom.memory": 1000.0, "loom.idle": 50.0}
    meters = uc.allocate(rows, merges, {"b": 1})
    assert meters["a"][uc.CPU] == 300
    # its code_chunks share plus every lane-written memory row's merge
    assert meters["b"][uc.CPU] == 100 + 1000
    # a table no org wrote to in the hour
    assert meters[uc.UNATTRIBUTED][uc.CPU] == 50


def test_every_cpu_microsecond_lands_on_one_org() -> None:
    rows = [
        _row("a", cpu=111, table="loom.t", written=1),
        _row("", cpu=222),
        _row("", LANE, "loom.t", cpu=333, written=2),
    ]
    meters = uc.allocate(rows, {"loom.t": 444.0}, {"a": 1, "b": 2})
    assert sum(m.get(uc.CPU, 0) for m in meters.values()) == 111 + 222 + 333 + 444


# -- hours, months and keys -------------------------------------------------


def test_an_hour_is_due_seventy_minutes_after_it_starts() -> None:
    since = datetime(2026, 3, 1, 9, 30, tzinfo=UTC)
    now = datetime(2026, 3, 1, 12, 9, tzinfo=UTC)
    assert uc.due_hours(since, now) == [
        datetime(2026, 3, 1, 9, tzinfo=UTC),
        datetime(2026, 3, 1, 10, tzinfo=UTC),
    ]
    assert uc.due_hours(since, now + timedelta(minutes=1))[-1].hour == 11


def test_a_month_names_its_first_day_and_the_next_months() -> None:
    assert uc.month_bounds("2026-12") == (date(2026, 12, 1), date(2027, 1, 1))
    assert uc.month_bounds("2026-02") == (date(2026, 2, 1), date(2026, 3, 1))
    for bad in ("2026-13", "2026-1", "26-01", "2026/01", "", "abcd-ef"):
        with pytest.raises(ValueError):
            uc.month_bounds(bad)


def test_missing_hours_are_the_due_hours_with_no_rollup() -> None:
    first, after = date(2026, 3, 1), date(2026, 4, 1)
    now = datetime(2026, 3, 1, 4, 5, tzinfo=UTC)
    rolled = {uc.hour_key(datetime(2026, 3, 1, h, tzinfo=UTC)) for h in (0, 2)}
    assert uc.missing_hours(first, after, now, rolled) == ["2026-03-01T01:00:00Z"]
    # 03:00 is due at 04:10
    assert uc.missing_hours(first, after, now + timedelta(minutes=5), rolled) == [
        "2026-03-01T01:00:00Z",
        "2026-03-01T03:00:00Z",
    ]
    # a past month ends at its last hour
    later = datetime(2026, 5, 1, tzinfo=UTC)
    assert len(uc.missing_hours(first, after, later, set())) == 31 * 24
    assert uc.missing_hours(date(2026, 6, 1), date(2026, 7, 1), later, set()) == []


def test_a_rerun_of_an_hour_writes_under_the_same_key() -> None:
    hour = datetime(2026, 3, 1, 5, tzinfo=UTC)
    assert uc.hour_key(hour) == uc.hour_key(hour.replace(minute=0))
    assert uc.hour_key(hour) != uc.hour_key(hour + timedelta(hours=1))
    assert uc.held_key(date(2026, 3, 1)) != uc.held_key(date(2026, 3, 2))


# -- shares -----------------------------------------------------------------

LAW = uc.Law(read_statement_us=1000.0, read_mib_us=100.0, insert_us=2000.0)


def test_compute_weighs_the_cpu_and_the_law_for_what_no_log_records() -> None:
    meters = {uc.CPU: 5000, uc.READS: 2, uc.READ_MIB: 10, uc.INSERTS: 1}
    assert uc.compute_weight(meters, LAW) == 5000 + 2000 + 1000 + 2000


def test_the_shares_of_every_line_add_up_and_split_the_unattributed_part() -> None:
    a = {uc.CPU: 3000, uc.HELD_CH: 30, uc.HELD_PG: 10, "requests.read": 3, uc.WORKER_CPU: 1}
    b = {uc.CPU: 1000, uc.HELD_CH: 10, uc.HELD_PG: 30, "requests.write": 1, uc.HELD_BUCKET: 5}
    none = {uc.CPU: 4000, uc.HELD_CH: 60}
    whole = {m: a.get(m, 0) + b.get(m, 0) + none.get(m, 0) for m in {*a, *b, *none}}
    sa, sb = uc.shares(a, whole, none, LAW), uc.shares(b, whole, none, LAW)
    assert sa["clickhouse_compute"] == pytest.approx(0.75)
    assert sa["clickhouse_storage"] == pytest.approx(0.75)
    assert sa["postgres"] == pytest.approx(0.25)
    assert sa["loom_web"] == sa["network"] == pytest.approx(0.75)
    assert sa["loom_workers"] == pytest.approx(1.0) and sb["loom_workers"] == 0.0
    assert sa["bucket"] == 0.0 and sb["bucket"] == pytest.approx(1.0)
    for line in uc.LINES:
        assert sa[line] + sb[line] == pytest.approx(1.0)
    assert uc.unattributed_fraction(whole, none, LAW) == pytest.approx(0.5)


def test_a_line_no_org_has_a_weight_in_is_shared_by_none() -> None:
    assert uc.shares({}, {uc.CPU: 10}, {uc.CPU: 10}, LAW)["clickhouse_compute"] == 0.0
    assert uc.unattributed_fraction({}, {}, LAW) == 0.0


# -- the month read on real SQL ---------------------------------------------


def _meter(org: str, day: str, meter: str, process: str, version: int, value: int) -> str:
    return (
        "INSERT INTO loom.usage_meter (org, day, meter, process, version, value) VALUES "
        f"('{org}', '{day}', '{meter}', '{process}', {version}, {value})"
    )


P1, P2 = str(uuid.uuid4()), str(uuid.uuid4())
H0 = str(uc.hour_key(datetime(2026, 3, 1, 0, tzinfo=UTC)))
H1 = str(uc.hour_key(datetime(2026, 3, 1, 1, tzinfo=UTC)))


@pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")
def test_the_month_read_sums_each_processs_latest_total_and_the_cells_whole() -> None:
    setup = [
        ddl("usage_meter"),
        _meter("a", "2026-03-01", "requests.read", P1, 1, 3),
        _meter("a", "2026-03-01", "requests.read", P1, 2, 5),
        _meter("a", "2026-03-02", "requests.read", P2, 1, 4),
        _meter("b", "2026-03-01", uc.CPU, H0, 1, 30),
        _meter("-", "2026-03-01", uc.CPU, H0, 1, 7),
        _meter("-", "2026-03-01", uc.CPU, H1, 1, 0),
        # outside the month
        _meter("a", "2026-04-01", "requests.read", P1, 1, 100),
    ]
    params = {
        "first": date(2026, 3, 1),
        "after": date(2026, 4, 1),
        "orgs": [],
        "none": uc.UNATTRIBUTED,
        "mark": uc.CPU,
    }
    rows = run(setup, usage._MONTH_SQL, params)
    got = {(r["org"], r["meter"]): int(r["value"]) for r in rows}
    assert got == {
        ("a", "requests.read"): 9,
        ("b", uc.CPU): 30,
        ("-", uc.CPU): 7,
        ("", "requests.read"): 9,
        ("", uc.CPU): 37,
    }
    marks = next(r for r in rows if (r["org"], r["meter"]) == ("-", uc.CPU))
    assert sorted(marks["rolled"]) == sorted([H0, H1])
    # named orgs: the whole and the unattributed part still come back
    named = run(setup, usage._MONTH_SQL, {**params, "orgs": ["b"]})
    assert {(r["org"], r["meter"]) for r in named} == {
        ("b", uc.CPU),
        ("-", uc.CPU),
        ("", "requests.read"),
        ("", uc.CPU),
    }


# -- the worker -------------------------------------------------------------


class _Store:
    """The rollup's store, in memory: what each read answers and every write."""

    def __init__(self, marked: set[tuple[str, uuid.UUID]] | None = None) -> None:
        self.marked = marked or set()
        self.writes: list[tuple[date, uuid.UUID, dict[str, dict[str, int]]]] = []
        self.reads: list[datetime] = []
        self.pg_fails = False

    async def marks(self, ch: Any, since: date) -> set[tuple[str, uuid.UUID]]:
        return set(self.marked)

    async def read_log(self, ch: Any, lo: datetime, hi: datetime, *, lane: str) -> list[uc.LogRow]:
        assert hi - lo == timedelta(hours=1) and lane == "pg_lanes"
        self.reads.append(lo)
        return [_row("a", cpu=10), _row("", LANE, "loom.memory", cpu=20, written=2)]

    async def read_merges(self, ch: Any, lo: datetime, hi: datetime) -> dict[str, float]:
        return {"loom.memory": 40.0}

    async def day_meter(self, ch: Any, day: date, meter: str) -> dict[str, int]:
        assert meter == usage_meter.PUB_ROWS
        return {"b": 1}

    async def write(
        self, ch: Any, day: date, process: uuid.UUID, meters: dict[str, dict[str, int]]
    ) -> None:
        self.writes.append((day, process, meters))

    async def held_pg_bytes(self, timeout_s: float) -> dict[str, int]:
        if self.pg_fails:
            raise TimeoutError("statement timeout")
        return {"a": 100, "b": 0}

    async def held_ch_bytes(self, ch: Any) -> dict[str, int]:
        return {"a": 50, "b": 20}

    async def held_bucket_bytes(self, ch: Any) -> dict[str, int]:
        return {"b": 7}


NOW = datetime(2026, 3, 9, 3, 15, tzinfo=UTC)


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> _Store:
    fake = _Store()
    for name in (
        "marks",
        "read_log",
        "read_merges",
        "day_meter",
        "write",
        "held_pg_bytes",
        "held_ch_bytes",
        "held_bucket_bytes",
    ):
        monkeypatch.setattr(usage, name, getattr(fake, name))
    monkeypatch.setattr(rollup, "get_client", lambda: object())
    monkeypatch.setattr(rollup, "_now", lambda: NOW)
    monkeypatch.setattr(rollup, "_held_tried", None)
    return fake


async def test_the_first_pass_of_a_day_writes_its_byte_gauges_once(store: _Store) -> None:
    assert await rollup.run_pass() == 1
    [(day, process, meters)] = store.writes
    assert day == NOW.date() and process == uc.held_key(NOW.date())
    assert meters == {
        "a": {uc.HELD_PG: 100, uc.HELD_CH: 50},
        "b": {uc.HELD_CH: 20, uc.HELD_BUCKET: 7},
        uc.UNATTRIBUTED: {uc.HELD_CH: 0},
    }
    assert not store.reads
    # the next pass rolls up hours, whatever the gauges' mark says
    await rollup.run_pass()
    assert store.reads


async def test_a_failed_postgres_scan_is_not_retried_the_same_day(store: _Store) -> None:
    store.pg_fails = True
    with pytest.raises(TimeoutError):
        await rollup.run_pass()
    assert not store.writes
    await rollup.run_pass()
    assert store.reads and all(p != uc.held_key(NOW.date()) for _, p, _ in store.writes)


async def test_a_pass_rolls_up_the_oldest_due_hours_not_marked(store: _Store) -> None:
    store.marked = {(uc.HELD_CH, uc.held_key(NOW.date()))}
    due = uc.due_hours(NOW - rollup.LOOKBACK, NOW)
    store.marked |= {(uc.CPU, uc.hour_key(h)) for h in due[:-30]}
    assert await rollup.run_pass() == rollup.HOURS_PER_PASS
    assert store.reads == due[-30:][: rollup.HOURS_PER_PASS]
    day, process, meters = store.writes[0]
    hour = due[-30]
    assert (day, process) == (hour.date(), uc.hour_key(hour))
    # the lanes' 20 µs and the memory table's 40 µs of merges go to `b`, which published
    assert meters == {"a": {uc.CPU: 10}, "b": {uc.CPU: 60}, uc.UNATTRIBUTED: {uc.CPU: 0}}


async def test_a_pass_with_every_hour_marked_reads_nothing(store: _Store) -> None:
    store.marked = {(uc.HELD_CH, uc.held_key(NOW.date()))}
    store.marked |= {(uc.CPU, uc.hour_key(h)) for h in uc.due_hours(NOW - rollup.LOOKBACK, NOW)}
    assert await rollup.run_pass() == 0
    assert not store.reads and not store.writes


def test_the_rollup_runs_under_the_postgres_authority_alone() -> None:
    from server.workers import registry

    row = next(r for r in registry._WORKERS if r.name == "usage_cost_rollup")
    assert row.runs_under == "postgres"
    assert row.max_pass_attr == "MAX_PASS_S" and rollup.HELD_SCAN_S < rollup.MAX_PASS_S


# -- the lanes' published revisions -----------------------------------------


async def test_a_lanes_publish_meters_each_orgs_revisions(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.memory.app import pg_delivery

    async def _publish(claims: list[Any], *, stub: bool = False) -> int:
        return len(claims)

    added: list[tuple[str, str, int]] = []
    monkeypatch.setattr(pg_delivery, "_publish", _publish)
    monkeypatch.setattr(usage_meter, "add", lambda org, meter, n: added.append((org, meter, n)))
    claims = [SimpleNamespace(org=o, namespace="n", seq=i) for i, o in enumerate("aab")]
    await pg_delivery._publish_marked(claims, pg_delivery._Pass(worker=True))
    assert sorted(added) == [("a", usage_meter.PUB_ROWS, 2), ("b", usage_meter.PUB_ROWS, 1)]
    # an admission's or a reconcile's help runs under the request's own quota key
    added.clear()
    await pg_delivery._publish_marked(claims, pg_delivery._Pass(worker=False))
    assert added == []


# -- a job's statements carry its org's quota key ---------------------------


def test_a_jobs_work_for_an_org_carries_the_orgs_quota_key() -> None:
    assert ch_module.query_settings().get("quota_key") is None
    with customer.for_org("acme"):
        assert ch_module.query_settings()["quota_key"] == "acme:"
    assert ch_module.quota_key_var.get() == ""


def test_a_requests_own_quota_key_is_kept() -> None:
    ch_module.set_quota_key("acme:alice")
    with customer.for_org("globex"):
        assert ch_module.query_settings()["quota_key"] == "acme:alice"
    assert ch_module.quota_key_var.get() == "acme:alice"


def test_a_call_for_no_org_sets_no_quota_key() -> None:
    for org in customer.NOT_AN_ORG:
        with customer.for_org(org):
            assert ch_module.query_settings().get("quota_key") is None
