"""Whether an index's graphs are loaded on every ClickHouse replica a search may reach.

A search reads a namespace's graph only while every replica of LOOM_CH_CLUSTER has loaded
it since that replica started, and no ops read on that replica has missed the vector
index cache since; until then a document namespace reads its fallback
(`methods.fallback_of`), a namespace of any other class its scan, and the search names it
`cold` (`vector_index_read.plan`). Loom's client cannot choose the replica a statement
runs on, so the gate is every replica or none.

The build pass warms each graph a search may read on every replica: one candidate read
sent to each replica (`clusterAllReplicas`), which loads the namespace's graphs into that
replica's cache. It records each replica that answered in the `build` row's `detail`
under `warm` (`warmed`): when, by that replica's own clock, whether it was marked cold
since, and, after a restart, how long the replica took from its start to the warm-up.

- A replica that restarts has a start (`replicas`, from its uptime) newer than its entry,
  so it reads cold within `REPLICA_STALE_SECONDS` of its return, with no worker step.
- A replica that does not answer `replicas` makes every graph cold until a read after
  it answers: a missing replica is never called warm.
- An ops read that missed the cache on a replica since the last pass (`evicted_replicas`,
  from `system.query_log`), one ClickHouse cancelled at its time limit among them, marks
  that replica cold for every ready graph of the table;
  the same pass warms them again, and a replica that does not answer stays cold. The
  build's own reads carry the worker's query tag and are left out of that count, or a
  warm-up would mark its own graph cold again.

Every time is a replica's own clock, compared only with that replica's, so the clocks
of the replicas and of the Loom processes never meet.

A server that does not know LOOM_CH_CLUSTER answers each read of every replica for
itself alone (`on_every_replica`), which covers a deployment of one server. Behind a
balancer over several replicas each statement may reach another one, so such a
deployment sets LOOM_CH_CLUSTER to its cluster; the process logs once that the gate
covers only the server each statement reaches.
"""

from __future__ import annotations

import functools
import logging
import threading
import time
from collections import Counter
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final, Protocol

from server.core.ch import query_tag, shared_context, statement_timeout, uncounted_in_request
from server.core.ch_errors import error_code
from server.core.ch_names import split_table
from server.core.error_summary import error_summary
from server.core.logging_config import log_value
from server.core.repo_base import _default_client
from server.core.schema.preflight import CLUSTER_DOESNT_EXIST
from server.core.single_flight import SingleFlight
from server.core.ttl_cache import TtlCache
from server.core.vectors.index import budget
from server.core.vectors.index.domain import WARM
from server.settings import settings

log = logging.getLogger(__name__)

# How long a process answers from the replicas' starts it read before it reads them
# again, behind that answer, which serves until the new one lands.
# not a setting: with the read's wait, the restart bound the read gate promises.
REPLICA_CACHE_SECONDS: Final = 5.0
# The time limit of the replica list read in ClickHouse, and how long this process waits
# for it.
# not a setting: a short read of a system table.
_REPLICAS_SECONDS: Final = 1
_REPLICAS_WAIT_SECONDS: Final = _REPLICAS_SECONDS + 1
# The oldest replica list a search reads: the read behind it runs to its wait at most.
REPLICA_STALE_SECONDS: Final = REPLICA_CACHE_SECONDS + _REPLICAS_WAIT_SECONDS
# The time limit of the reads of the cache misses and of the searches each namespace
# served.
# not a setting: short reads of a system table and of the ledger.
_LOG_SECONDS: Final = 5
# The query tag of the replicas read, which a search sends.
REPLICAS_TAG: Final = "vector.replicas"
# The ops whose searches read a graph, by which the build orders its warm-ups.
SEARCH_OPS: Final = ("knowledge.search", "search.query", "memory.search")
# The replica the cold-graph gauge counts every graph of a pass under when the pass could
# not read the replica list: every graph reads as cold then.
UNREAD: Final = "unread"

# `{replicas}` is a statement each replica runs, as one `view` read on every replica
# (`clusterAllReplicas`), or as a subquery on the connected server with no cluster. A
# `hostName()` inside the view names the replica that ran it; outside it, the server
# that sent the read.
REPLICAS_SQL: Final = "SELECT replica, started FROM {replicas} SETTINGS skip_unavailable_shards = 0"
_STARTS: Final = "SELECT hostName() AS replica, toUnixTimestamp(now()) - uptime() AS started"
# A SELECT in `system.query_log` whose statement carries no worker's query tag: an ops
# read. The build's reads load graphs on purpose and stay out, or a warm-up would mark its
# own graph cold again.
_OPS_SELECT: Final = "query_kind = 'Select' AND NOT startsWith(log_comment, 'worker.')"
# An ops read that finished.
OPS_READ: Final = f"type = 'QueryFinish' AND {_OPS_SELECT}"
# A read's misses of the vector index cache, as `system.query_log` counts them.
CACHE_MISSES: Final = "ProfileEvents['VectorSimilarityIndexCacheMisses']"
# The replicas whose ops reads of one of an index's graph tables missed the vector index
# cache in the last `{s}` seconds: reads that finished, and reads that failed while they
# ran, among them a graph read ClickHouse cancelled at its time limit while it loaded the
# graph.
EVICTED_SQL: Final = "SELECT DISTINCT replica FROM {replicas} SETTINGS skip_unavailable_shards = 1"
_MISSES: Final = (
    "SELECT hostName() AS replica FROM system.query_log "
    "WHERE event_date >= toDate(now() - INTERVAL {s:UInt32} SECOND) "
    "AND event_time > now() - INTERVAL {s:UInt32} SECOND "
    f"AND type IN ('QueryFinish', 'ExceptionWhileProcessing') AND {_OPS_SELECT} "
    f"AND hasAny(tables, {{tables:Array(String)}}) AND {CACHE_MISSES} > 0"
)
# The build's warm-up read of an index: `{replicas}` runs a store's candidate read of a
# stored vector on each replica (`warm_up`), which loads the namespace's graphs there,
# and each replica that returned candidates answers once, with its own clock's time.
WARM_SQL: Final = "SELECT replica, max(at) AS at FROM {replicas} GROUP BY replica"
# A read sent to every replica answers without the replicas that are down.
ANY_REPLICA: Final = {"skip_unavailable_shards": 1}
# How many graph searches each of an org's namespaces served in the last hour.
READ_SHARE_SQL: Final = (
    "SELECT org, namespace, count() AS n FROM loom.agent_events "
    "WHERE org IN {orgs:Array(String)} AND ts > now64(3) - INTERVAL 1 HOUR "
    "AND operation IN {ops:Array(String)} GROUP BY org, namespace"
)


class _Reader(Protocol):
    # read-only, so a search's client fits as the build's does
    async def query_all(
        self,
        sql: str,
        params: dict[str, Any] | None = ...,
        *,
        settings: dict[str, Any] | None = ...,
    ) -> list[dict[str, Any]]: ...


@dataclass(frozen=True)
class ReplicaStart:
    """One replica of the cluster and when it started, by its own clock."""

    replica: str
    # Epoch seconds: the replica's clock less its uptime.
    started_at: float


# The replica list as last read, None when that read failed, with the `time.monotonic()`
# its read began; and the read under way that the callers missing it share.
_starts: TtlCache[str, tuple[float, tuple[ReplicaStart, ...] | None]] = TtlCache(
    REPLICA_STALE_SECONDS, name="vector.replicas", maxsize=1
)
_reads: SingleFlight[str, tuple[ReplicaStart, ...] | None] = SingleFlight()


def reset() -> None:
    """Tests only."""
    _starts.clear()
    _alone.cache_clear()
    with _TIMEOUTS_LOCK:
        _TIMEOUTS.clear()
    with _COLD_LOCK:
        _COLD.clear()


def every_replica(inner: str) -> tuple[str, dict[str, Any]]:
    """`inner` as the `{replicas}` source of a read of every replica, with its parameter:
    `clusterAllReplicas` over a view of it, or a subquery with no cluster."""
    if settings.ch_cluster:
        return f"clusterAllReplicas({{cluster:String}}, view({inner}))", {
            "cluster": settings.ch_cluster
        }
    return f"({inner})", {}


@functools.cache
def _alone(cluster: str) -> None:
    """Log, once for each cluster name, that the connected server does not know it."""
    log.warning(
        "ClickHouse cluster %s is unknown to the connected server: vector index warm-ups "
        "and the replica list cover only the server each statement reaches; a ClickHouse "
        "of more than one replica needs LOOM_CH_CLUSTER set to its cluster",
        log_value(cluster),
    )


async def on_every_replica(
    ch: _Reader, outer: str, inner: str, params: Mapping[str, Any], **sent: Any
) -> list[dict[str, Any]]:
    """`outer`, whose `{replicas}` is `inner` run on every replica (`every_replica`). A
    cluster this server does not know reads the connected server alone."""
    source, cluster = every_replica(inner)
    try:
        return await ch.query_all(
            outer.replace("{replicas}", source), {**params, **cluster}, **sent
        )
    except Exception as e:
        if not cluster or error_code(e) != CLUSTER_DOESNT_EXIST:
            raise
    _alone(settings.ch_cluster)
    return await ch.query_all(outer.replace("{replicas}", f"({inner})"), dict(params), **sent)


def each_warmed(read: str) -> str:
    """The statement each replica runs to warm an index (`WARM_SQL`): `read`, a candidate
    read that loads the namespace's graphs, with the replica's name and its clock's time
    once the read returned on each row. `nowInBlock64`, not `now64`: `now64` is the time
    the statement started, before the read loaded any graph."""
    return (
        "SELECT hostName() AS replica, "
        f"toUnixTimestamp64Milli(nowInBlock64(3)) / 1000 AS at FROM ({read})"
    )


async def warm_up(
    ch: _Reader, each: str, params: Mapping[str, Any], *, read_settings: Mapping[str, Any]
) -> dict[str, float]:
    """Run `each` (`each_warmed`) on every replica with `read_settings`: each replica
    that returned candidates, with its clock's time then. A replica that does not answer
    is left out (`ANY_REPLICA`)."""
    sent = {**read_settings, **ANY_REPLICA}
    rows = await on_every_replica(ch, WARM_SQL, each, params, settings=sent)
    return {str(r["replica"]): float(r["at"]) for r in rows}


async def replicas(*, ch: _Reader | None = None) -> tuple[ReplicaStart, ...] | None:
    """Every replica of LOOM_CH_CLUSTER and when it started; None when the read failed
    or a replica did not answer, which every caller reads as cold. Either answer serves
    `REPLICA_CACHE_SECONDS` from the start of its read, then goes on serving while one
    read runs behind it, until that read lands: `REPLICA_STALE_SECONDS` from its own read
    at most. Only a caller with no answer that recent waits, and the callers that miss it
    at once share one read: a replica that is down or slow to answer costs a process one
    read and one warning every `REPLICA_CACHE_SECONDS`, and no search a wait."""
    began, found = _starts.get("", (None, None))
    if began is not None and time.monotonic() - began < REPLICA_CACHE_SECONDS:
        return found
    # Every org's answer: read outside the first caller's scan slots and best-effort claim
    # (`shared_context`), so one org's refusal or cut is never kept for the others.
    read = functools.partial(_read_replicas, ch or _default_client())
    if began is None:
        return await _reads.run("", read, context=shared_context())
    _reads.start("", read, context=shared_context())
    return found


async def _read_replicas(ch: _Reader) -> tuple[ReplicaStart, ...] | None:
    """Read the replica list and keep the answer (`replicas`). The read is of every replica,
    so inside a request it is the request's private work (`ch.uncounted_in_request`)."""
    started = time.monotonic()
    found: tuple[ReplicaStart, ...] | None = None
    try:
        with (
            uncounted_in_request(),
            query_tag(REPLICAS_TAG),
            statement_timeout(_REPLICAS_WAIT_SECONDS),
        ):
            rows = await on_every_replica(
                ch,
                REPLICAS_SQL,
                _STARTS,
                {},
                settings={"max_execution_time": _REPLICAS_SECONDS},
            )
        starts = (ReplicaStart(str(r["replica"]), float(r["started"])) for r in rows)
        found = tuple(sorted(starts, key=lambda r: r.replica)) or None
    except Exception as e:  # noqa: BLE001 — an unread replica list reads every graph as cold
        log.warning("vector index replicas unread; graphs read as cold: %s", error_summary(e))
    _starts.put("", (started, found), started=started)
    return found


def entry(detail: Mapping[str, Any], replica: str) -> Mapping[str, Any] | None:
    """The `warm` entry of `replica` in a `build` row's `detail`: `at`, `cold` and, after
    a restart, `ms`; None when it has none."""
    found = (detail.get(WARM) or {}).get(replica)
    return found if isinstance(found, Mapping) else None


def _warm_since(found: Mapping[str, Any] | None, started_at: float | None) -> bool:
    """Whether a replica's entry says its graphs were loaded after it started (at any
    time, for a start not read) and no miss was seen since."""
    return (
        found is not None
        and not found.get("cold")
        and (started_at is None or float(found.get("at") or 0) > started_at)
    )


def warm_on(detail: Mapping[str, Any], rep: ReplicaStart) -> bool:
    """Whether the replica `rep` holds the graphs of a `build` row with `detail` loaded:
    its entry was warmed after it started and not marked cold since."""
    return _warm_since(entry(detail, rep.replica), rep.started_at)


def is_warm(detail: Mapping[str, Any], reps: Sequence[ReplicaStart] | None) -> bool:
    """Whether every replica of `reps` holds the graphs of a `build` row with `detail`
    loaded (`warm_on`); False when `reps` is None or empty."""
    return bool(reps) and all(warm_on(detail, r) for r in reps or ())


def cold_replicas(detail: Mapping[str, Any], reps: Sequence[ReplicaStart]) -> list[str]:
    """The replicas of `reps` that do not hold the graphs of a `build` row with `detail`
    loaded."""
    return [r.replica for r in reps if not warm_on(detail, r)]


def warmed(
    detail: Mapping[str, Any],
    answered: Mapping[str, float],
    reps: Sequence[ReplicaStart] | None,
    evicted: Collection[str] = (),
) -> dict[str, dict[str, Any]]:
    """The `warm` entries once a warm-up read answered on the replicas of `answered`,
    each at its own clock's time. A replica in `evicted` (its ops reads missed the cache,
    or the warm-up read failed) is cold unless it answered. One that answered keeps an
    entry still warm since its start; else its entry is new: after a restart, with `ms`,
    the time from the start to the warm-up; after a miss, with the `ms` its last restart
    took. A replica that did not answer keeps its entry. With `reps` known, a replica no
    longer among them leaves."""
    starts = {r.replica: r.started_at for r in reps or ()}
    out: dict[str, dict[str, Any]] = {}
    for replica, raw in (detail.get(WARM) or {}).items():
        if isinstance(raw, Mapping) and (reps is None or replica in starts):
            out[replica] = dict(raw)
    for replica in set(evicted) & set(out):
        out[replica]["cold"] = True
    for replica, at in answered.items():
        prev = out.get(replica)
        started = starts.get(replica)
        if _warm_since(prev, started):
            continue
        fresh: dict[str, Any] = {"at": at, "cold": False}
        if prev is not None and started is not None and float(prev.get("at") or 0) <= started:
            # Warm before the replica's restart: this warm-up is its recovery.
            fresh["ms"] = max(0, round((at - started) * 1000))
        elif prev is not None and "ms" in prev:
            fresh["ms"] = prev["ms"]
        out[replica] = fresh
    return out


async def evicted_replicas(
    tables: Sequence[str], *, seconds: int, ch: _Reader | None = None
) -> frozenset[str]:
    """The replicas whose ops reads of one of `tables` (an index's graph tables,
    `loom.`-qualified) missed the vector index cache in the last `seconds`; none when
    the log could not be read, which leaves each replica as its warm-up finds it."""
    named = [".".join(split_table(table)) for table in tables]
    try:
        rows = await on_every_replica(
            ch or _default_client(),
            EVICTED_SQL,
            _MISSES,
            {"s": seconds, "tables": named},
            settings={"max_execution_time": _LOG_SECONDS},
        )
    except Exception as e:  # noqa: BLE001 — an unread log marks nothing cold; a slow read still is
        log.warning("vector index cache misses of %s unread: %s", tables[0], error_summary(e))
        return frozenset()
    return frozenset(str(r["replica"]) for r in rows)


async def read_shares(
    orgs: Collection[str], *, ch: _Reader | None = None
) -> dict[tuple[str, str], int]:
    """The searches each (org, namespace) of `orgs` served in the last hour, by which the
    build warms the most read graphs first; none when they could not be read."""
    if not orgs:
        return {}
    try:
        rows = await (ch or _default_client()).query_all(
            READ_SHARE_SQL,
            {"orgs": sorted(orgs), "ops": list(SEARCH_OPS)},
            settings={"max_execution_time": _LOG_SECONDS},
        )
    except Exception as e:  # noqa: BLE001 — an unread count only leaves the warm-ups in name order
        log.warning("vector index read shares unread: %s", error_summary(e))
        return {}
    return {(str(r["org"]), str(r["namespace"])): int(r["n"]) for r in rows}


# The searches whose read of a graph passed `vector_index_read_timeout_ms`, by index
# table, since this process started; and the ready graphs cold on each replica, by index
# table, as this process's last build pass found them, with when.
_TIMEOUTS: Counter[str] = Counter()
_TIMEOUTS_LOCK = threading.Lock()
_COLD: dict[str, tuple[float, dict[str, int]]] = {}
_COLD_LOCK = threading.Lock()


def note_read_timeout(index: str) -> None:
    with _TIMEOUTS_LOCK:
        _TIMEOUTS[index] += 1


def read_timeouts() -> dict[str, int]:
    with _TIMEOUTS_LOCK:
        return dict(_TIMEOUTS)


def record_cold(index: str, cold: Mapping[str, int]) -> None:
    """The ready graphs of `index` cold on each replica, as a build pass found them."""
    with _COLD_LOCK:
        _COLD[index] = (time.monotonic(), dict(cold))


def cold_scopes() -> dict[str, dict[str, int]]:
    """The cold graphs by index table and replica, of each index whose build pass ran
    here lately (`budget.LEVELS_FRESH_SECONDS`): a process that stopped building reports
    none."""
    now = time.monotonic()
    with _COLD_LOCK:
        return {
            index: dict(by)
            for index, (at, by) in _COLD.items()
            if now - at < budget.LEVELS_FRESH_SECONDS
        }
