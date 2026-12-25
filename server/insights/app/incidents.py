"""ops.incidents: what is failing now, for any caller to poll.

A client that gets errors, or answers it cannot trust, asks here whether Loom is in an
incident. The answer comes from the server's readiness checks, the outcome of the
provider calls it made (`provider_health`), a `SELECT 1` of its own, the failure streaks
of the workers this deployment runs (`loom.worker_status`), the org's request failures
(`loom_telemetry.sli_minute`) and the org's limits it holds `org_quota.NEAR_RATIO` or more
of, named by share alone since any viewer of the org polls it, and this process's rate
limiter errors per gate (`limiter_errors.status`), named by count and error kind alone.
Beside the incidents it names the org's document sources whose last sync failed, its
Slack sources with a followed channel that waits too long for its notice and the
partitions of its worker sources whose absent documents are held (their sync states),
and to a namespace's admins its sources whose archive import failed, which are the org's
to fix, and in the ClickHouse-only mode the org's request objectives from the same
rollup read; neither makes the answer `degraded`. A source that breaks its contract
(`source_contract`, from the catalogue's newest clocks, probe and contract rows) is an
incident, read beside the failing sources. Nothing names another org: a provider or
worker incident carries an error's kind, never its text, and the request counts and the
sources are those of the org the call acts in, read only by a token over every namespace
of it (the rollup keeps no namespace or user; a source names its namespace). The vector
scopes the threshold watch lists (`knowledge.vector_search_report`) are incidents for a
caller that reads the org whole: at most one per kind and severity, naming the scope that
takes the most scan CPU and how many more share it, so they never crowd out the others.
In each process, each of its reads runs at most once per `_READ_TTL_S` (the ping, the
worker streaks, and per org the request counts, the vector scopes and the limits' usage),
and the failing sources once per `_SOURCES_TTL_S` (per org and collection reach), so
clients polling during an outage do not add load. Each read is cut at a readiness check's bound
(`readiness_check_timeout_s`) on both sides, and one that does not answer within it is
named in the answer's `degraded` as long as that failure is cached; the others still
answer, so the op answers during a ClickHouse outage too. The caller's collection reach,
which the sources need, comes from the grant cache every call uses and is cut at the same
bound.
"""

from __future__ import annotations

import asyncio
import math
from collections.abc import Awaitable, Callable, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any, Literal, NamedTuple

from server.core import limiter_errors, pg
from server.core.ch import statement_timeout
from server.core.datetimes import utc_now
from server.core.errors import LoomServerError, caller_text, error_kind
from server.core.ttl_cache import TtlCache
from server.insights.api.models_ops import (
    IncidentSeverity,
    OpsFailingSource,
    OpsHeldCatalogue,
    OpsHeldPartition,
    OpsIncident,
    OpsIncidentsInput,
    OpsIncidentSources,
    OpsIncidentsOutput,
    OpsNoticeWaiting,
    OpsObjective,
    OrgRead,
)
from server.insights.domain.objectives import LATENCY, SERVER_FAULTS, Calls, Objective
from server.insights.store import ops as ops_store
from server.knowledge.api.models_vector_search import VectorSearchReportEntry
from server.knowledge.app import vector_search_report
from server.observability import degradations, provider_health
from server.settings import settings

# not a setting: the bound the output model documents
MAX_INCIDENTS = 20
# not a setting: the bound the output model documents
MAX_SOURCE_SAMPLE = 5
# A failure streak whose last pass is older is no current incident (the worker stopped,
# or runs less often than this).
# not a setting: what "current" means for a worker, documented with the op
_WORKER_WINDOW_HOURS = 6
# not a setting: polls within it share each ClickHouse read
_READ_TTL_S = 5.0
# Each read parses every one of the org's sync states, their documents' maps included.
# not a setting: a source's sync state changes once a pass (15 minutes by default)
_SOURCES_TTL_S = 60.0
# (read, its key: the org, "org\nreach" for the failing sources and the contract
# incidents, "" for the worker streaks and the ping) -> (answer, failure or "").
_cache: TtlCache[tuple[str, str], tuple[Any, str]] = TtlCache(
    _READ_TTL_S, name="insights.incident_reads", maxsize=1024
)
# The same key -> the lock its polls share while one reads. A lock dropped while held lets
# one more read start beside it.
_locks: TtlCache[tuple[str, str], asyncio.Lock] = TtlCache(
    math.inf, name="insights.incident_locks", maxsize=1024, fresh_s=_SOURCES_TTL_S
)


def _line(text: object) -> str:
    return " ".join(str(text).split())[:200]


async def _cached[T](
    name: str,
    key: str,
    read: Callable[[], Awaitable[T]],
    unread: T,
    *,
    ttl: float = _READ_TTL_S,
) -> tuple[T, bool]:
    """(`read()`'s answer, or the one it gave within `ttl`, or `unread` when it failed;
    whether that read answered). Polls that arrive while it reads wait for that read
    rather than start their own. The server stops the read at the bound the client
    waits, so a poll after a slow read's failure never runs beside it. A failed read is
    cached as long, so a read slower than the bound is not started again sooner, and it
    is named in `degraded` on every answer that serves it."""
    entry = (name, key)
    lock = _locks.get(entry)
    if lock is None:
        lock = asyncio.Lock()
        _locks.put(entry, lock)
    async with lock:
        hit = _cache.get(entry)
        if hit is None:
            try:
                bound = settings.readiness_check_timeout_s
                async with asyncio.timeout(bound):
                    with statement_timeout(bound):
                        answer, failure = await read(), ""
            except Exception as e:  # noqa: BLE001 — a failed read is noted; the others answer
                answer, failure = unread, caller_text(e)
            hit = (answer, failure)
            _cache.put(entry, hit, ttl_s=ttl)
    if hit[1]:
        degradations.partial("ops.incidents", f"{name}_unread", hit[1])
    return hit[0], not hit[1]


async def _readiness() -> list[OpsIncident]:
    """A failing readiness check: required ones stop this server taking traffic. The
    checks cache their own answers, and a check that raises or times out answers as
    failing. `draining` is left out: a process shutting down still answers what it
    started, and every deploy drains one."""
    from server.core import readiness

    state = await readiness.evaluate()
    return [
        OpsIncident(
            kind="readiness",
            subject=name,
            severity="error" if name in state.required else "warn",
            detail=_line(check.reason or "failing"),
        )
        for name, check in state.checks.items()
        if not check.ok and name != "draining"
    ]


def _providers(window_s: float) -> list[OpsIncident]:
    """A provider whose last call this server made failed within the window. `/v1/health`
    shows the same entries without a token, so the detail is what it shows."""
    out: list[OpsIncident] = []
    for name, entry in provider_health.status()["providers"].items():
        age = entry.get("last_error_age_s")
        if not entry.get("failing") or age is None or age > window_s:
            continue
        out.append(
            OpsIncident(
                kind="provider",
                subject=str(name),
                severity="warn",
                detail=_line(entry.get("last_error") or "failing"),
                age_s=age,
            )
        )
    return out


def _admissions(window_s: float) -> list[OpsIncident]:
    """One entry per rate limiter gate with an error in the window: `error` when calls were
    admitted unmetered, `warn` when all were refused. The counts are this process's, over
    every org: they name no org, namespace or caller."""
    return [
        OpsIncident(
            kind="admission",
            subject=g.gate,
            severity="error" if g.admitted else "warn",
            detail=_line(
                f"rate limiter failed: {g.admitted} admitted, {g.refused} refused "
                f"({g.mode}); last {g.last_kind}"
            ),
            age_s=g.age_s,
        )
        for g in limiter_errors.status(window_s)
    ]


def _age_s(value: Any) -> float | None:
    if not isinstance(value, datetime) or value.year < 2000:
        return None
    at = value if value.tzinfo else value.replace(tzinfo=UTC)
    return round(max(0.0, (datetime.now(UTC) - at).total_seconds()), 1)


async def _workers() -> list[OpsIncident]:
    """A worker this deployment runs whose freshest pass left a failure streak at the
    supervisor's alert threshold. A worker held for an LLM under LOOM_LLM_PROVIDER=none is
    left out: it runs no pass that could end its streak, and `workers.status` reads it
    off."""
    from server.observability.instance import instance_label
    from server.workers import status_store
    from server.workers.registry import enabled_worker_names, llm_held_worker_names
    from server.workers.supervisor import ALERT_THRESHOLD

    held = llm_held_worker_names()
    running = [name for name in enabled_worker_names() if name not in held]
    rows = await status_store.failing_streaks(
        running, instance_label(), ALERT_THRESHOLD, _WORKER_WINDOW_HOURS
    )
    out: list[OpsIncident] = []
    for r in rows:
        streak = int(r.get("consecutive_failures") or 0)
        kind = str(r.get("error_class") or "")
        out.append(
            OpsIncident(
                kind="worker",
                subject=str(r.get("worker") or ""),
                severity="warn",
                detail=_line(f"{streak} failed passes in a row" + (f" ({kind})" if kind else "")),
                age_s=_age_s(r.get("last_finished")),
            )
        )
    return out


async def _quota(org: str) -> list[OpsIncident]:
    """The org's units at `org_quota.NEAR_RATIO` or more of a limit that holds here: `warn`
    below the limit, `error` at it. The detail is a share, never a count: the org's count
    is no figure for a viewer of part of it."""
    from server.code.app.index import repo_registry
    from server.core import org_quota

    # A limit of 0 holds nothing, so no unit under one is read.
    held = {unit for unit in org_quota.UNITS if org_quota.limit(org, unit) > 0}
    usages, repos = await asyncio.gather(
        org_quota.counted_usages([] if held.isdisjoint(org_quota.COUNTED_UNITS) else [org]),
        repo_registry.active_counts([org] if org_quota.CODE_REPOS in held else []),
    )
    return [
        OpsIncident(
            kind="quota",
            subject=s.unit,
            severity="error" if s.at_limit else "warn",
            detail=f"{s.percent}% of the org's {s.unit} limit",
        )
        for s in org_quota.standings([org], usages, repos)
        if s.near
    ]


async def _quota_read(org: str) -> list[OpsIncident]:
    """`_quota` of the one org the call names; none for an org-wide token naming none."""
    if not org or org == "*":
        return []
    found, _ = await _cached("quota", org, lambda: _quota(org), list[OpsIncident]())
    return found


async def _vector_methods(org: str) -> list[VectorSearchReportEntry]:
    """The vector scopes of the org the threshold watch lists."""
    return await vector_search_report.rows(org, None)


# The kinds of a listed vector scope's incident (`OpsIncident.kind`).
_VectorKind = Literal["vector_method_threshold", "vector_method_not_helping"]


def _vector_incidents(entries: Sequence[VectorSearchReportEntry]) -> list[OpsIncident]:
    """At most one incident per kind and severity of the listed vector scopes: their
    threshold while past the report share (`error` past the check share), else their
    graph not helping. Each names the scope that takes the most scan CPU, with the
    watch's advice for it (`vector_search_report.advice_text`), then how many more share
    it."""
    groups: dict[tuple[_VectorKind, IncidentSeverity], list[VectorSearchReportEntry]] = {}
    for e in entries:
        kind: _VectorKind = (
            "vector_method_threshold"
            if e.threshold_state != "clear"
            else "vector_method_not_helping"
        )
        severity: IncidentSeverity = "error" if e.threshold_state == "over" else "warn"
        groups.setdefault((kind, severity), []).append(e)
    out: list[OpsIncident] = []
    for (kind, severity), listed in groups.items():
        top = min(listed, key=vector_search_report.rank_key)
        detail = vector_search_report.advice_text(top)
        if (more := len(listed) - 1) > 0:
            detail += f" ({more} more {'scope' if more == 1 else 'scopes'})"
        out.append(
            OpsIncident(
                kind=kind,
                subject=f"{top.namespace}/{top.vector_class}/{top.scope}",
                severity=severity,
                detail=detail,
            )
        )
    return out


async def _reads_org_whole(org: str) -> OrgRead:
    """`org_whole_read`, naming an unread restricted set, repository registry or tenancy
    check in `degraded` (`_org_unread`)."""
    read, unread_kind = await org_whole_read(org)
    return _org_unread(unread_kind) if unread_kind else read


async def org_whole_read(org: str) -> tuple[OrgRead, str]:
    """`read` when the caller may read `org`'s call counts and failing sources. The rollup
    keeps no namespace or user, and the sources span every namespace, so only a caller
    that reads the org whole does (`reads_every_namespace`, the org-wide rollups' rule),
    reading whole namespaces, with no restricted namespace or repository hidden from it
    (`repositories_hidden`); with auth off, the install's caller. The counts include calls
    to collections it cannot read, which they do not name. Fails closed: a member, a
    narrowed or pinned token, a delegated one, whatever its roles, or no token where one
    is required, is `not_permitted`; an unknown restricted set, an unread repository
    registry, a restricted namespace whose grant could not be read, or an org whose
    tenancy a platform administrator's repository read could not check
    (`tenancy.ensure_held`: a cell that cannot tell, or another cell's org), is `unread`.
    With the answer comes the error kind of an unknown restricted set or repository
    registry or a refused tenancy check, for the caller to name in its `degraded`, else
    ''; an unread grant is named there by `restricted_hidden`. `ops.health` counts the org
    under the same rule: a caller that reads part of it could subtract the namespaces it
    reads from the org's counts."""
    from server.auth.context import (
        current_auth,
        reads_every_namespace,
        repositories_hidden,
        restricted_hidden,
    )
    from server.identity.app.request_scope import request_narrowed

    auth = current_auth()
    if auth is None:
        return ("not_permitted" if settings.auth_actually_required() else "read"), ""
    if not reads_every_namespace(auth, org) or request_narrowed():
        return "not_permitted", ""
    try:
        hidden, unverified = await restricted_hidden(org)
        if hidden != ["*"]:
            hidden = [*hidden, *await repositories_hidden(auth, org)]
    except LoomServerError as e:
        return "unread", error_kind(e)
    if "*" in hidden:  # the restricted set or the repository registry is unread
        return "unread", "ClassificationUnavailable"
    if unverified:
        return "unread", ""
    return ("not_permitted" if hidden else "read"), ""


def _org_unread(kind: str) -> OrgRead:
    """No org read is served: the request counts, the failing sources and the contract
    incidents are each named in `degraded`."""
    for read in ("requests", "sources", "source_contract"):
        degradations.partial("ops.incidents", f"{read}_unread", kind)
    return "unread"


# The windows `ops_store.request_objectives` sums, the chart's burn-rate windows.
_WINDOWS = ("5m", "30m", "1h", "6h")


class _OrgCalls(NamedTuple):
    """The org's request incidents, and its objectives in the ClickHouse-only mode."""

    incidents: list[OpsIncident]
    objectives: list[OpsObjective] | None


def _failing(rows: list[dict[str, Any]], minutes: int) -> list[OpsIncident]:
    """An SLO class of the org's calls whose server-side failures reach the share."""
    out: list[OpsIncident] = []
    for r in rows:
        total, failed = int(r["calls"]), int(r["failed"])
        if total < settings.ops_incidents_min_requests:
            continue
        if failed / total < settings.ops_incidents_error_share:
            continue
        out.append(
            OpsIncident(
                kind="requests",
                subject=str(r["slo_class"]),
                severity="error",
                detail=f"{failed} of {total} calls failed on the server in {minutes} min",
            )
        )
    return out


def _judged(objective: Objective, slo_class: str, windows: dict[str, Calls]) -> OpsObjective:
    hour = windows["1h"]
    return OpsObjective(
        objective=objective.name,
        slo_class=slo_class,
        calls=hour.total,
        missed=hour.missed,
        burn=objective.burn(hour),
        state=objective.state(windows["5m"], windows["30m"], hour, windows["6h"]),
    )


def _objectives(rows: list[dict[str, Any]]) -> list[OpsObjective]:
    """The server-fault objective over every class of the org's calls, then the latency
    objective of each class with ok calls in the last 6 hours."""
    out: list[OpsObjective] = []
    faults = {
        w: Calls(
            total=sum(int(r[f"calls_{w}"]) for r in rows),
            missed=sum(int(r[f"failed_{w}"]) for r in rows),
        )
        for w in _WINDOWS
    }
    if faults["6h"].total:
        out.append(_judged(SERVER_FAULTS, "", faults))
    for r in rows:
        slow = {w: Calls(total=int(r[f"ok_{w}"]), missed=int(r[f"slow_{w}"])) for w in _WINDOWS}
        if slow["6h"].total:
            out.append(_judged(LATENCY, str(r["slo_class"]), slow))
    return out


async def _requests(org: str, minutes: int) -> _OrgCalls:
    """The SLO classes of the org's calls whose server-side failures reach the share, and,
    in the ClickHouse-only mode, the org's objectives from the same statement. Under the
    Postgres authority the read stays the failures' alone and the objectives are null: a
    per-org read of the rollup scans every org's rows, and the chart's burn-rate alerts
    hold the objectives there."""
    if pg.enabled():
        rows = await ops_store.request_errors_by_class(org, minutes)
        return _OrgCalls(_failing(rows, minutes), None)
    rows = await ops_store.request_objectives(org, minutes)
    return _OrgCalls(_failing(rows, minutes), _objectives(rows))


class _SourceReads(NamedTuple):
    """The org's failing sources, and the incidents of its sources that break their
    contract."""

    sources: OpsIncidentSources
    contract: list[OpsIncident]


# A contract reason's detail, from the bound it was judged against or the probe's line.
_CONTRACT_DETAIL = {
    "deletion_lag": "no complete listing within twice its {} s deletion bound",
    "card_probe_failing": "{}",
    "requalify_failed": "a qualification run no longer proves {}",
}


async def _contract(org: str, scope: str, params: dict[str, Any]) -> list[OpsIncident]:
    """The org's sources that break their contract, in the namespaces and collections
    `scope` admits."""
    from server.knowledge.app.catalog import contract_incidents

    rows = await contract_incidents(org, scope=scope, scope_params=params, limit=MAX_SOURCE_SAMPLE)
    return [
        OpsIncident(
            kind="source_contract",
            subject=f"{r['namespace']}/{r['source_name']}",
            severity="warn",
            detail=_line(f"{r['reason']}: {_CONTRACT_DETAIL[r['reason']].format(r['detail'])}"),
            age_s=_age_s(r["computed_at"]),
        )
        for r in rows
    ]


async def _sources(org: str, scope: str, params: dict[str, Any]) -> OpsIncidentSources:
    """The org's failing document sources in the namespaces and collections `scope`
    admits, how many and the latest few, its Slack sources whose oldest followed channel
    has waited `knowledge_source_pending_notice_incident_days` or longer for its notice,
    how many and the longest waiting, its entity catalogue partitions the removal guard
    holds, how many and the longest held, and the partitions of its worker sources whose
    absent documents are held, how many and the latest few."""
    from server.knowledge.app.entity_catalog import held_catalogues
    from server.knowledge.app.sources import (
        failing_sources,
        held_partition_sources,
        notice_waiting_sources,
    )

    cutoff = utc_now() - timedelta(days=settings.knowledge_source_pending_notice_incident_days)
    (
        (failing, sample),
        (waiting, waits),
        (catalogues, catalogue_holds),
        (partitions, partition_holds),
    ) = await asyncio.gather(
        failing_sources(org, sample=MAX_SOURCE_SAMPLE, scope=scope, scope_params=params),
        notice_waiting_sources(
            org, sample=MAX_SOURCE_SAMPLE, cutoff=cutoff, scope=scope, scope_params=params
        ),
        held_catalogues(org, sample=MAX_SOURCE_SAMPLE, scope=scope, scope_params=params),
        held_partition_sources(org, sample=MAX_SOURCE_SAMPLE, scope=scope, scope_params=params),
    )
    return OpsIncidentSources(
        failing=failing,
        sample=[OpsFailingSource.model_validate(row) for row in sample],
        notice_waiting=waiting,
        notice_waiting_sample=[OpsNoticeWaiting.model_validate(row) for row in waits],
        catalogues_held=catalogues,
        catalogues_held_sample=[OpsHeldCatalogue.model_validate(row) for row in catalogue_holds],
        partitions_held=partitions,
        partitions_held_sample=[OpsHeldPartition.model_validate(row) for row in partition_holds],
        read="read",
    )


def _sources_unread(kind: str) -> _SourceReads:
    """Neither source read runs: the failing sources and the contract incidents are each
    named in `degraded`."""
    for read in ("sources", "source_contract"):
        degradations.partial("ops.incidents", f"{read}_unread", kind)
    return _SourceReads(OpsIncidentSources(), [])


async def _sources_read(org: str) -> _SourceReads:
    """The org's failing sources and its sources with a channel waiting too long for its
    notice, those the caller may read, and those that break their contract. A collection
    shows only to whom its grants reach, org admins included; a platform admin reads every
    one. The reach is resolved first and keys the cache, so callers that read the same
    collections share a read and none is served a wider one. A reach that could not be
    read is `unread`: `sharing.readable` answers an unread tree or grant as no shared
    collection, which would be a narrower count passed off as the whole. The two reads run
    side by side, each cached and bounded on its own, so a slow contract read leaves only
    `source_contract_unread` and the failing sources still answer."""
    from server.auth import fail_closed, sharing
    from server.auth.context import collection_clause

    fail_closed.reset()
    try:
        async with asyncio.timeout(settings.readiness_check_timeout_s):
            scope, params = await collection_clause(org)
    except Exception as e:  # noqa: BLE001 — an unread reach leaves the sources unread; the rest answers
        return _sources_unread(error_kind(e))
    if fail_closed.unreadable():
        return _sources_unread("CollectionsUnread")
    if scope:
        # A person's own collection holds no source: left out, so callers with the same
        # grants share a read.
        shared = [ns for ns in params["col_readable"] if not sharing.is_personal(ns)]
        params = {**params, "col_readable": shared}
    # The readable collections the statements run with; no clause reads every one.
    reach = ",".join(params["col_readable"]) if scope else "*"
    key = f"{org}\n{reach}"
    (sources, _), (contract, _), imports = await asyncio.gather(
        _cached(
            "sources",
            key,
            lambda: _sources(org, scope, params),
            OpsIncidentSources(),
            ttl=_SOURCES_TTL_S,
        ),
        _cached(
            "source_contract",
            key,
            lambda: _contract(org, scope, params),
            list[OpsIncident](),
            ttl=_SOURCES_TTL_S,
        ),
        _imports_failed(org),
    )
    return _SourceReads(_with_imports(sources, imports), contract)


async def _imports_failed(org: str) -> list[OpsFailingSource]:
    """The org's sources whose archive import failed, in the namespaces the caller
    administers. The org's read is cached per org, a failed one too, with its polls held
    behind it (`_cached`); the admin filter runs for each caller, outside the reach-keyed
    cache: two callers of one reach can administer different namespaces. A read or a
    filter that fails or passes the readiness bound answers none and is named in
    `degraded`; the sync failures still answer."""
    from server.knowledge.app import archive_import

    rows, _ = await _cached(
        "archive_imports",
        org,
        lambda: archive_import.failed_in(org),
        list[dict[str, str]](),
        ttl=archive_import.FAILING_TTL_S,
    )
    if not rows:
        return []
    try:
        async with asyncio.timeout(settings.readiness_check_timeout_s):
            mine = await archive_import.administered(org, rows)
    except Exception as e:  # noqa: BLE001 — an unread grant leaves the sync failures answered
        degradations.partial("ops.incidents", "archive_imports_unread", error_kind(e))
        return []
    return [OpsFailingSource.model_validate(r) for r in mine]


def _with_imports(
    sources: OpsIncidentSources, imports: list[OpsFailingSource]
) -> OpsIncidentSources:
    """The failing sources with the import failures added to the count, and to the
    sample after the sync failures; a source failing both ways is listed once for each.
    Sources that were not read take none."""
    if sources.read != "read" or not imports:
        return sources
    room = max(MAX_SOURCE_SAMPLE - len(sources.sample), 0)
    return sources.model_copy(
        update={
            "failing": sources.failing + len(imports),
            "sample": [*sources.sample, *imports[:room]],
        }
    )


async def _org_reads(
    org: str, minutes: int
) -> tuple[_OrgCalls, OrgRead, _SourceReads, list[VectorSearchReportEntry]]:
    """The org's request incidents and objectives, whether its counts were read, its
    failing sources, its sources with a channel waiting too long for its notice, its held
    source partitions and its contract incidents, and its vector scopes the threshold
    watch lists. No single org to read (an org-wide token that named none) is
    `not_permitted`, as is a token that may not read the whole org."""
    whole: OrgRead = await _reads_org_whole(org) if org and org != "*" else "not_permitted"
    if whole != "read":
        return _OrgCalls([], None), whole, _SourceReads(OpsIncidentSources(read=whole), []), []
    (calls, answered), sources, (vectors, _) = await asyncio.gather(
        _cached("requests", org, lambda: _requests(org, minutes), _OrgCalls([], None)),
        _sources_read(org),
        _cached(
            "vector_methods", org, lambda: _vector_methods(org), list[VectorSearchReportEntry]()
        ),
    )
    return calls, "read" if answered else "unread", sources, vectors


async def handle_ops_incidents(input: OpsIncidentsInput) -> OpsIncidentsOutput:
    """The current incidents, errors first, the org's failing sources, sources with a
    channel waiting too long for its notice and held partitions and, in the
    ClickHouse-only mode, its objectives; none of the last four is an incident: a
    source's refused credential, a channel's notice and a partition's loss are its org's
    to settle, and a burn is the chart's alert."""
    minutes = settings.ops_incidents_window_minutes
    (
        ready,
        (workers, _),
        (calls, requests, sources, vectors),
        quota,
        (pinged, _),
    ) = await asyncio.gather(
        _readiness(),
        _cached("workers", "", _workers, list[OpsIncident]()),
        _org_reads(input.org, minutes),
        _quota_read(input.org),
        _cached("clickhouse", "", ops_store.ping, False),
    )
    # The `clickhouse` readiness check only gates startup, so once it passed the ping is
    # what lists an outage. A gate not yet passed lists it already.
    if not pinged and not any(i.subject == "clickhouse" for i in ready):
        ready.append(
            OpsIncident(
                kind="readiness",
                subject="clickhouse",
                severity="error",
                detail="SELECT 1 failed; its kind is in degraded as clickhouse_unread",
            )
        )
    incidents = [
        *ready,
        *_providers(minutes * 60.0),
        *_admissions(minutes * 60.0),
        *workers,
        *calls.incidents,
        *quota,
        *sources.contract,
        *_vector_incidents(vectors),
    ]
    incidents.sort(key=lambda i: (i.severity != "error", i.kind, i.subject))
    return OpsIncidentsOutput(
        status="degraded" if incidents else "ok",
        incidents=incidents[:MAX_INCIDENTS],
        window_minutes=minutes,
        requests=requests,
        sources=sources.sources,
        objectives=calls.objectives,
    )
