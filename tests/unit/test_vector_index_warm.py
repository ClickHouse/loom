"""Whether a vector index's graphs are loaded on every ClickHouse replica
(`server/core/vectors/index/warm.py`): the replicas' starts and their cache, the read
sent to every replica, the warm entries a build row keeps, and the counts the gauges
report.

A defect these fail on: a graph called warm on a replica that restarted since, missed
it in its cache since, or never answered; a missing replica or an unread replica list
read as warm; a replica list read on every search, by each of the searches that miss it
at once, or served past five seconds from the start of its read and the wait of the read
behind it, a failed read sent again by every search meanwhile, a search that waits for
the read behind a list it holds, or one org's refusal of the read kept as every org's
answer; a cluster the server does not know failing the read instead of reading the one
server, or not logged once; a warm-up that drops another replica's entry, loses a
restart's load time or stamps its time before the read loaded the graphs; a cache-miss
read that leaves out an ops read ClickHouse cancelled at its time limit, or counts the
worker's own reads; a read of the logs with no time limit of its own; and a read time
limit the search hold does not cover.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

import pytest

from server.core import scan_slots
from server.core.errors import RateLimitedError
from server.core.vectors.index import budget, warm
from server.core.vectors.index import domain as vi
from server.settings import Settings, settings
from tests.unit import clickhouse_local
from tests.unit.clock_fake import ManualClock

ONE = (warm.ReplicaStart("ch-1", 100.0),)
TWO = (warm.ReplicaStart("ch-1", 100.0), warm.ReplicaStart("ch-2", 300.0))


class _CH:
    """Answers each read with `rows`, or raises the errors queued in `errors` first;
    records each statement with its parameters. A read waits for `opened` when set."""

    def __init__(self, rows: list[dict[str, Any]] | None = None) -> None:
        self.rows = rows or []
        self.errors: list[Exception] = []
        self.calls: list[tuple[str, dict[str, Any], dict[str, Any]]] = []
        self.opened: asyncio.Event | None = None

    async def query_all(
        self, sql: str, params: dict[str, Any] | None = None, **kw: Any
    ) -> list[dict[str, Any]]:
        self.calls.append((sql, dict(params or {}), dict(kw.get("settings") or {})))
        if self.opened is not None:
            await self.opened.wait()
        if self.errors:
            raise self.errors.pop(0)
        return list(self.rows)


@pytest.fixture(autouse=True)
def _clean(monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setattr(settings, "ch_cluster", "default")
    warm.reset()
    yield
    warm.reset()


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> ManualClock:
    clock = ManualClock(t=1000.0)
    monkeypatch.setattr(time, "monotonic", clock.monotonic)
    return clock


def _detail(**entries: dict[str, Any]) -> dict[str, Any]:
    return {vi.WARM: entries}


async def _landed() -> None:
    """Wait for the replica read running behind the list held, if one is."""
    if (read := warm._reads.running("")) is not None:
        await read


def test_a_read_of_every_replica_runs_on_the_cluster_or_on_the_one_server(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source, params = warm.every_replica("SELECT 1")
    assert source == "clusterAllReplicas({cluster:String}, view(SELECT 1))"
    assert params == {"cluster": "default"}
    monkeypatch.setattr(settings, "ch_cluster", "")
    assert warm.every_replica("SELECT 1") == ("(SELECT 1)", {})


async def test_a_cluster_the_server_does_not_know_reads_the_one_server(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """ClickHouse answers 701 for a cluster missing from its configuration: the read
    runs again as a subquery, and the process logs once that the gate covers only the
    server each statement reaches. Any other error is the caller's."""
    ch = _CH([{"replica": "ch-1", "started": 100}])
    unknown = "Code: 701. DB::Exception: Requested cluster 'x' not found"
    ch.errors = [RuntimeError(unknown)]

    with caplog.at_level(logging.WARNING):
        rows = await warm.on_every_replica(ch, warm.REPLICAS_SQL, warm._STARTS, {})  # type: ignore[arg-type]
        ch.errors = [RuntimeError(unknown)]
        await warm.on_every_replica(ch, warm.REPLICAS_SQL, warm._STARTS, {})  # type: ignore[arg-type]

    assert rows == [{"replica": "ch-1", "started": 100}]
    assert "clusterAllReplicas" in ch.calls[0][0] and ch.calls[0][1] == {"cluster": "default"}
    assert ch.calls[1][0] == warm.REPLICAS_SQL.replace("{replicas}", f"({warm._STARTS})")
    assert ch.calls[1][1] == {}
    assert caplog.text.count("needs LOOM_CH_CLUSTER set to its cluster") == 1

    ch.errors = [RuntimeError("Code: 279. ALL_CONNECTION_TRIES_FAILED")]
    with pytest.raises(RuntimeError):
        await warm.on_every_replica(ch, warm.REPLICAS_SQL, warm._STARTS, {})  # type: ignore[arg-type]


async def test_the_replicas_are_read_at_most_every_five_seconds(clock: ManualClock) -> None:
    """Every replica answers with its start; the list is sorted and serves five seconds,
    then one read runs behind it and the new list serves once it lands, so a restart is
    seen within the five seconds and the read's wait."""
    ch = _CH([{"replica": "ch-2", "started": 300}, {"replica": "ch-1", "started": 100.0}])

    assert await warm.replicas(ch=ch) == TWO  # type: ignore[arg-type]
    assert ch.calls[0][2] == {"max_execution_time": 1}
    clock.advance(warm.REPLICA_CACHE_SECONDS - 0.1)
    assert await warm.replicas(ch=ch) == TWO  # type: ignore[arg-type]
    assert len(ch.calls) == 1
    clock.advance(0.1)
    ch.rows = [{"replica": "ch-1", "started": 900}]
    assert await warm.replicas(ch=ch) == TWO  # type: ignore[arg-type]
    await _landed()
    assert await warm.replicas(ch=ch) == (warm.ReplicaStart("ch-1", 900.0),)  # type: ignore[arg-type]
    assert len(ch.calls) == 2
    assert warm.REPLICA_STALE_SECONDS == warm.REPLICA_CACHE_SECONDS + 2


async def test_a_slow_replica_read_runs_behind_the_list_held(clock: ManualClock) -> None:
    """A replica that hangs on connect holds the read to its wait: the list held serves
    meanwhile, so no search waits for that read. A list older than five seconds and the
    read's wait no longer serves, and its caller waits for the read under way."""
    ch = _CH([{"replica": "ch-1", "started": 100.0}])
    assert await warm.replicas(ch=ch) == ONE  # type: ignore[arg-type]
    ch.opened = asyncio.Event()
    clock.advance(warm.REPLICA_CACHE_SECONDS)

    assert [await warm.replicas(ch=ch) for _ in range(5)] == [ONE] * 5  # type: ignore[arg-type]
    await asyncio.sleep(0)
    assert len(ch.calls) == 2

    clock.advance(warm.REPLICA_STALE_SECONDS - warm.REPLICA_CACHE_SECONDS)
    waiting = asyncio.ensure_future(warm.replicas(ch=ch))  # type: ignore[arg-type]
    await asyncio.sleep(0)
    assert not waiting.done()
    ch.rows = [{"replica": "ch-1", "started": 900.0}]
    ch.opened.set()
    assert await waiting == (warm.ReplicaStart("ch-1", 900.0),)
    assert len(ch.calls) == 2


async def test_a_failed_replica_read_is_held_five_seconds_and_logged_once(
    clock: ManualClock, caplog: pytest.LogCaptureFixture
) -> None:
    """A replica that does not answer fails the read (`skip_unavailable_shards = 0`):
    every graph is cold, and the failure serves as long as a list does, so a replica that
    is down costs one read and one warning every five seconds, not one each search. An
    empty answer is no list either."""
    assert "skip_unavailable_shards = 0" in warm.REPLICAS_SQL
    ch = _CH([{"replica": "ch-1", "started": 900}])
    ch.errors = [RuntimeError("Code: 279. ALL_CONNECTION_TRIES_FAILED")]

    with caplog.at_level(logging.WARNING):
        assert await warm.replicas(ch=ch) is None  # type: ignore[arg-type]
        clock.advance(warm.REPLICA_CACHE_SECONDS - 0.1)
        assert await warm.replicas(ch=ch) is None  # type: ignore[arg-type]
    assert len(ch.calls) == 1 and caplog.text.count("vector index replicas unread") == 1

    clock.advance(0.1)
    assert await warm.replicas(ch=ch) is None  # type: ignore[arg-type]
    await _landed()
    assert await warm.replicas(ch=ch) == (warm.ReplicaStart("ch-1", 900.0),)  # type: ignore[arg-type]
    warm.reset()
    ch.rows = []
    assert await warm.replicas(ch=ch) is None  # type: ignore[arg-type]
    assert await warm.replicas(ch=ch) is None  # type: ignore[arg-type]
    assert len(ch.calls) == 3


class _SlotsTaken(_CH):
    """Refuses a read counted on a search's scan slots, as an org that holds every one of
    them does (429)."""

    async def query_all(
        self, sql: str, params: dict[str, Any] | None = None, **kw: Any
    ) -> list[dict[str, Any]]:
        if (account := scan_slots.current_account()) is not None:
            raise RateLimitedError(f"org {account.org} holds all its search slots")
        return await super().query_all(sql, params, **kw)


async def test_the_replica_list_is_read_on_no_searchs_scan_slots() -> None:
    """The list is every org's answer: its read counts on no search's scan slots
    (`shared_context`), so an org whose slots are all taken keeps no unread list for
    another org's searches."""
    ch = _SlotsTaken([{"replica": "ch-1", "started": 100.0}])

    async def search(org: str) -> tuple[warm.ReplicaStart, ...] | None:
        scan_slots.ACCOUNT.set(scan_slots._Account(org, admitted=False, permits=1))
        return await warm.replicas(ch=ch)  # type: ignore[arg-type]

    assert await asyncio.create_task(search("acme")) == ONE
    assert await asyncio.create_task(search("globex")) == ONE
    assert len(ch.calls) == 1


async def test_the_searches_that_miss_the_replica_list_at_once_share_one_read() -> None:
    ch = _CH([{"replica": "ch-1", "started": 100.0}])
    ch.opened = asyncio.Event()

    waiting = [asyncio.ensure_future(warm.replicas(ch=ch)) for _ in range(5)]  # type: ignore[arg-type]
    await asyncio.sleep(0)
    ch.opened.set()

    assert await asyncio.gather(*waiting) == [ONE] * 5
    assert len(ch.calls) == 1


@pytest.mark.parametrize(
    ("detail", "reps", "is_warm"),
    [
        (_detail(**{"ch-1": {"at": 200.0, "cold": False}}), ONE, True),
        # warmed before the replica's start: it restarted since
        (_detail(**{"ch-1": {"at": 100.0, "cold": False}}), ONE, False),
        # warmed, then a search on it missed the cache
        (_detail(**{"ch-1": {"at": 200.0, "cold": True}}), ONE, False),
        # warm on one replica of two
        (_detail(**{"ch-1": {"at": 200.0, "cold": False}}), TWO, False),
        (
            _detail(**{"ch-1": {"at": 200.0, "cold": False}, "ch-2": {"at": 301.0}}),
            TWO,
            True,
        ),
        # no entry, no replicas read, no replicas at all
        ({}, ONE, False),
        (_detail(**{"ch-1": {"at": 200.0, "cold": False}}), None, False),
        (_detail(**{"ch-1": {"at": 200.0, "cold": False}}), (), False),
    ],
)
def test_a_graph_is_warm_only_on_every_replica_since_its_start(
    detail: dict[str, Any], reps: tuple[warm.ReplicaStart, ...] | None, is_warm: bool
) -> None:
    assert warm.is_warm(detail, reps) is is_warm


def test_a_warm_up_records_each_replica_that_answered() -> None:
    """A replica warm since its start keeps its entry; one that restarted gets a new
    entry with the time it took from its start; one marked cold by a miss gets a new
    entry with the load time it had; one that did not answer keeps its entry, cold if a
    miss marked it; one no longer among the replicas leaves."""
    detail = _detail(
        **{
            "ch-1": {"at": 200.0, "cold": False},
            "ch-2": {"at": 250.0, "cold": False, "ms": 4000},
            "ch-3": {"at": 260.0, "cold": False},
            "gone": {"at": 270.0, "cold": False},
        }
    )
    reps = (
        warm.ReplicaStart("ch-1", 100.0),
        warm.ReplicaStart("ch-2", 100.0),
        warm.ReplicaStart("ch-3", 100.0),
        warm.ReplicaStart("ch-4", 400.0),
    )
    reps_after_restart = (*reps[:2], warm.ReplicaStart("ch-3", 300.0), reps[3])

    out = warm.warmed(
        detail,
        {"ch-1": 500.0, "ch-2": 500.0, "ch-3": 312.5, "ch-4": 410.0},
        reps_after_restart,
        evicted={"ch-2"},
    )

    assert out == {
        "ch-1": {"at": 200.0, "cold": False},
        "ch-2": {"at": 500.0, "cold": False, "ms": 4000},
        "ch-3": {"at": 312.5, "cold": False, "ms": 12_500},
        "ch-4": {"at": 410.0, "cold": False},
    }
    # Nobody answered: a miss marks the replica cold, and an unread replica list
    # keeps every entry.
    left = warm.warmed(detail, {}, None, evicted={"ch-1"})
    assert left["ch-1"] == {"at": 200.0, "cold": True} and set(left) == {
        "ch-1",
        "ch-2",
        "ch-3",
        "gone",
    }
    assert warm.cold_replicas(_detail(**out), reps_after_restart) == []
    assert warm.cold_replicas(_detail(**left), reps) == ["ch-1", "ch-4"]


@pytest.mark.skipif(clickhouse_local.CLICKHOUSE is None, reason="needs the clickhouse binary")
def test_a_replica_answers_with_its_time_once_the_read_returned() -> None:
    """The warm-up's time is taken after its candidate read loaded the graphs, so a
    restart's load time counts the load: a slow read answers later than its statement
    began."""
    slow = "SELECT number FROM numbers(2) WHERE sleepEachRow(0.5) = 0"
    each = warm.WARM_SQL.replace("{replicas}", f"({warm.each_warmed(slow)})")
    began = "toUnixTimestamp64Milli(now64(3)) / 1000"

    (row,) = clickhouse_local.run([], f"SELECT at - {began} AS lag FROM ({each})")

    assert row["lag"] >= 0.9


# `system.query_log`'s columns the cache-miss read reads, in a table of the test's own.
_QUERY_LOG = (
    "CREATE TABLE loom.query_log (event_date Date, event_time DateTime, "
    "type Enum8('QueryStart' = 1, 'QueryFinish' = 2, 'ExceptionBeforeStart' = 3, "
    "'ExceptionWhileProcessing' = 4), query_kind String, log_comment String, "
    "tables Array(String), ProfileEvents Map(String, UInt64)) ENGINE = Memory"
)
_LOGGED = (
    "INSERT INTO loom.query_log SELECT today(), now(), {kind:String}, 'Select', {tag:String}, "
    "['loom.chunk_vectors'], map('VectorSimilarityIndexCacheMisses', {misses:UInt64})"
)


@pytest.mark.skipif(clickhouse_local.CLICKHOUSE is None, reason="needs the clickhouse binary")
@pytest.mark.parametrize(
    ("kind", "tag", "misses", "cold"),
    [
        ("QueryFinish", "knowledge.search", 2, True),
        # cancelled at `vector_index_read_timeout_ms` while it loaded an evicted graph
        ("ExceptionWhileProcessing", "knowledge.search", 2, True),
        ("QueryFinish", "knowledge.search", 0, False),
        # the build's own warm-up, which loads the graph on purpose
        ("QueryFinish", "worker.knowledge_vector_index", 2, False),
        ("ExceptionBeforeStart", "knowledge.search", 2, False),
    ],
)
def test_an_ops_read_that_missed_the_cache_marks_its_replica_cold(
    kind: str, tag: str, misses: int, cold: bool
) -> None:
    """An ops read that missed the vector index cache names its replica, whether it
    finished or ClickHouse cancelled it at its time limit; the worker's reads and a read
    that never ran do not."""
    sql = warm._MISSES.replace("system.query_log", "loom.query_log")
    tables = ["loom.chunk_vectors", "loom.chunk_vectors_2"]
    params = {"s": 160, "tables": tables, "kind": kind, "tag": tag, "misses": misses}

    rows = clickhouse_local.run([_QUERY_LOG, _LOGGED], sql, params)

    assert bool(rows) is cold


async def test_the_misses_are_read_for_the_physical_tables_and_a_failure_marks_none() -> None:
    """One read for every graph table of the index: a miss on any of them is the
    replica's."""
    ch = _CH([{"replica": "ch-2"}])
    tables = ["loom.chunk_vectors", "loom.chunk_vectors_2"]

    assert await warm.evicted_replicas(tables, seconds=160, ch=ch) == {"ch-2"}  # type: ignore[arg-type]
    sql, params, sent = ch.calls[0]
    assert params == {"s": 160, "tables": tables, "cluster": "default"}
    assert "hasAny(tables, {tables:Array(String)})" in sql
    assert "NOT startsWith(log_comment, 'worker.')" in sql
    assert "skip_unavailable_shards = 1" in sql and sent == {"max_execution_time": 5}

    ch.errors = [RuntimeError("Code: 60. UNKNOWN_TABLE")]
    assert await warm.evicted_replicas(tables, seconds=160, ch=ch) == frozenset()  # type: ignore[arg-type]


async def test_the_searches_of_each_namespace_are_read_once_for_the_cold_orgs() -> None:
    ch = _CH([{"org": "acme", "namespace": "docs", "n": 7}])

    assert await warm.read_shares([], ch=ch) == {}  # type: ignore[arg-type]
    assert ch.calls == []
    assert await warm.read_shares({"acme"}, ch=ch) == {("acme", "docs"): 7}  # type: ignore[arg-type]
    assert ch.calls[0][1] == {"orgs": ["acme"], "ops": list(warm.SEARCH_OPS)}
    assert ch.calls[0][2] == {"max_execution_time": 5}
    ch.errors = [RuntimeError("Code: 241. MEMORY_LIMIT_EXCEEDED")]
    assert await warm.read_shares({"acme"}, ch=ch) == {}  # type: ignore[arg-type]


def test_the_cold_counts_are_reported_while_the_pass_is_fresh(clock: ManualClock) -> None:
    warm.record_cold("chunk_vectors", {"ch-1": 2})
    warm.note_read_timeout("chunk_vectors")
    assert warm.cold_scopes() == {"chunk_vectors": {"ch-1": 2}}
    assert warm.read_timeouts() == {"chunk_vectors": 1}
    clock.advance(budget.LEVELS_FRESH_SECONDS)
    assert warm.cold_scopes() == {}
    assert warm.read_timeouts() == {"chunk_vectors": 1}


def test_the_search_hold_covers_the_longest_read_the_setting_allows() -> None:
    """A drop waits `SEARCH_HOLD_SECONDS` after the row a search read: at least the state
    cache and the longest graph read `vector_index_read_timeout_ms` may set, with the
    margin this process adds to it. A read through the clusters or the coded copy runs
    within that longest read."""
    field = Settings.model_fields["vector_index_read_timeout_ms"]
    most = max(m.le for m in field.metadata if getattr(m, "le", None) is not None)
    assert most / 1000 == vi.SEARCH_READ_MAX_SECONDS >= vi.SEARCH_READ_SECONDS
    longest = vi.STATE_CACHE_SECONDS + most / 1000 + vi.SEARCH_READ_MARGIN_SECONDS
    assert vi.SEARCH_HOLD_SECONDS >= longest
