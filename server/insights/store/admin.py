"""Repository for /v1/admin/* operator-surface queries.

Functions accept wire-shape parameters directly and return raw CH row
dicts; the handler builds the wire Pydantic shape on top.
"""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from typing import Any, Final, NamedTuple

from clickhouse_connect.driver.external import ExternalData

from server.core import audit_label, pg, pg_mirrors, pg_registry
from server.core.ch import decision_reads, sequential_reads
from server.core.ch_names import SCHEMA, database, logical, telemetry_database
from server.core.ch_params import columns_file, none_of, one_of
from server.core.event_source import ALL_EVENTS, not_egress_sql
from server.core.naming import not_reserved_sql
from server.core.pg_code_repos import REGISTERED_ROW
from server.core.principals import COLLECTION_PREFIX
from server.core.repo_base import _CHClient, _default_client
from server.observability.store.erasure_audit import erasure_rows_shown_by_org
from server.observability.store.event_reads import MASKED_EVENTS, hold_serving_none

# `(org, namespace)` pairs: those a read leaves out (`admin_routes.hidden_namespaces`), or the
# collections it reads.
Pairs = Sequence[tuple[str, str]]


def _orgs_terms(orgs: Sequence[str], hidden: Pairs) -> tuple[list[str], dict[str, Any]]:
    """The terms and parameters that keep a read to the orgs its caller may read (`orgs`),
    without the namespaces of them it may not (`hidden`, as `(org, namespace)`: a name is
    another org's too). Each list is bound in as many parameters as it needs, the pair
    list when it is empty too, so two reads whose lists each fit one parameter send one
    statement text."""
    in_orgs, params = one_of("org", list(orgs), "orgs")
    not_hidden, pairs = none_of("(org, namespace)", hidden, "ns_hidden", of="Tuple(String, String)")
    return [in_orgs, not_hidden], {**params, **pairs}


def _orgs_filter(orgs: Sequence[str] | None, hidden: Pairs = ()) -> tuple[str, dict[str, Any]]:
    """`_orgs_terms` as `AND` terms with their parameters; nothing for None, a read of
    every org, which binds neither list."""
    if orgs is None:
        return "", {}
    terms, params = _orgs_terms(orgs, hidden)
    return "".join(f" AND {term}" for term in terms), params


# ----------------------------------------------------------------------
# Schema.status — diff migrations against system.tables
# ----------------------------------------------------------------------


async def list_loom_tables(*, ch: _CHClient | None = None) -> list[str]:
    """Names of tables in the schema database, and `loom_telemetry.<name>` for
    the telemetry database (excluding CH MV inner_id bookkeeping). Backs
    /v1/admin/schema.status."""
    ch = ch or _default_client()
    rows = await ch.query_all(
        "SELECT database, name FROM system.tables WHERE database IN {dbs:Array(String)}",
        {"dbs": [database(), telemetry_database()]},
    )
    return [
        r["name"] if logical(r["database"]) == SCHEMA else f"{logical(r['database'])}.{r['name']}"
        for r in rows
        if not r["name"].startswith(".inner")
    ]


# ----------------------------------------------------------------------
# Audit + events tail
# ----------------------------------------------------------------------


class RegistryShown(NamedTuple):
    """The repositories of the `orgs` a read shows: those the `admitted` pairs name. The
    read leaves out every other repository the registry holds of those orgs, as it reads
    them itself (`_REGISTERED`), so what it binds grows with what its caller is admitted to,
    not with the orgs' repositories. The operator's configured entries, which no registry
    row lists, its caller leaves out by name, among the hidden pairs."""

    orgs: Sequence[str]
    admitted: Pairs


# The registry's repositories, as `CodeRepo.registered_repository_namespaces` reads them.
_REGISTERED = f"SELECT org, namespace FROM loom.code_repos FINAL WHERE {REGISTERED_ROW}"

# A statement and its parameters.
_Statement = tuple[str, dict[str, Any]]


@contextmanager
def _registry_hidden(shown: RegistryShown | None) -> Iterator[_Statement | None]:
    """The statement of the `(org, namespace)` pairs of the repositories the registry holds
    of `shown`'s orgs that `shown` does not admit, and its parameters, for a block whose
    statements take it: they read the registry as `CodeRepo.registered_repository_namespaces`
    does, under the Postgres authority the head's mirror behind its barrier
    (`pg_mirrors.orgs`), and as decision statements at sequential consistency, so a
    repository another replica just registered is left out. None, and no setting, without
    `shown`."""
    if shown is None:
        yield None
        return
    in_orgs, params = one_of("org", list(shown.orgs), "repo_orgs")
    not_admitted, pairs = none_of(
        "(org, namespace)", list(shown.admitted), "repo_admitted", of="Tuple(String, String)"
    )
    with pg_mirrors.reading(pg_mirrors.orgs(shown.orgs)), sequential_reads(), decision_reads():
        yield f"{_REGISTERED} AND {in_orgs} AND {not_admitted}", {**params, **pairs}


# not a setting: bounds the label lists and namespaces of rows of one document one summary
# judges; the docs state it. The read answers each pair of an org and a label list or
# namespace the window's rows carry in the namespaces the caller reads (`_summary_where`,
# `audit_label.COUNTED_KEY_SQL`), and at most one more than this, which tells that the
# bound was passed. The count takes every list and namespace of those rows, served or not,
# so a read passes it or not whatever the caller is served, and a row of a namespace it
# does not read counts for nothing.
SUMMARY_LABEL_LISTS_MAX: Final = 50_000


def _summary_where(
    since_seconds: int,
    orgs: Sequence[str] | None,
    hidden: Pairs,
    collections: Pairs | None,
    namespace: str | None,
    registry: _Statement | None = None,
) -> _Statement:
    """The summary's rows: the window's, of `orgs` alone (None: every org), without the
    `hidden` namespaces and the reserved ones, of each org's collections only those the
    `collections` pairs name (None: every one), without the repositories `registry` reads
    (`_registry_hidden`), without the erasure rows under `-` that name what that leaves out
    (`erasure_rows_shown_by_org`), and of `namespace` alone when given."""
    extra_where, params = _orgs_filter(orgs, hidden)
    params = {**params, "since": int(since_seconds)}
    if collections is not None:
        readable, bound = one_of(
            "(org, namespace)", list(collections), "col_readable", of="Tuple(String, String)"
        )
        extra_where += f" AND (NOT startsWith(namespace, {{col_prefix:String}}) OR {readable})"
        params.update({**bound, "col_prefix": COLLECTION_PREFIX})
    if registry is not None:
        extra_where += f" AND (org, namespace) NOT IN ({registry[0]})"
        params.update(registry[1])
    if orgs is not None:
        erasures, bound = erasure_rows_shown_by_org(orgs, hidden, collections, registry)
        extra_where += erasures
        params.update(bound)
    if namespace:
        extra_where += " AND namespace = {p_ns:String}"
        params["p_ns"] = namespace
    return (
        "ts >= toDateTime64(now() - INTERVAL {since:UInt32} SECOND, 3, 'UTC')"
        f" AND {not_reserved_sql()}{extra_where}",
        params,
    )


async def audit_label_lists(
    since_seconds: int,
    *,
    orgs: Sequence[str] | None = None,
    hidden: Pairs = (),
    collections: Pairs | None = None,
    repositories: RegistryShown | None = None,
    namespace: str | None = None,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """Each org and key (`audit_label.COUNTED_KEY_SQL`: a label list, or a namespace of rows
    of one document) the summary's rows carry (`_summary_where`), at most
    `SUMMARY_LABEL_LISTS_MAX` and one more: the caller judges them and counts the rows of
    those it is served (`audit_summary`). A decision statement where it reads the registry
    for `repositories` (`_registry_hidden`)."""
    with _registry_hidden(repositories) as registry:
        where, params = _summary_where(
            since_seconds, orgs, hidden, collections, namespace, registry
        )
        return await (ch or _default_client()).query_all(
            f"SELECT DISTINCT org, {audit_label.COUNTED_KEY_SQL} AS labels FROM loom.audit_log"
            f" WHERE {where} LIMIT {{lists:UInt32}}",
            params={
                **params,
                **audit_label.COUNTED_KEY_PARAMS,
                "lists": SUMMARY_LABEL_LISTS_MAX + 1,
            },
        )


async def audit_summary(
    since_seconds: int,
    served: Sequence[tuple[str, str]],
    *,
    orgs: Sequence[str] | None = None,
    hidden: Pairs = (),
    collections: Pairs | None = None,
    repositories: RegistryShown | None = None,
    namespace: str | None = None,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """Each event type's count of the summary's rows (`_summary_where`) whose org and key
    (`audit_label.COUNTED_KEY_SQL`) are among `served`, with its first and last time, the
    largest count first. The pairs travel as an external table, so none is written into the
    query log. A decision statement where it reads the registry, as `audit_label_lists`
    is."""
    with _registry_hidden(repositories) as registry:
        where, params = _summary_where(
            since_seconds, orgs, hidden, collections, namespace, registry
        )
        return await (ch or _default_client()).query_all(
            f"""
            SELECT event_type, count() AS cnt, min(ts) AS first_ts, max(ts) AS last_ts
            FROM loom.audit_log
            WHERE {where}
              AND (org, {audit_label.COUNTED_KEY_SQL}) IN (SELECT org, labels FROM served)
            GROUP BY event_type
            ORDER BY cnt DESC, event_type
            """,
            params={**params, **audit_label.COUNTED_KEY_PARAMS},
            external_data=ExternalData(**columns_file("served", ("org", "labels"), served)),
        )


async def audit_orgs(
    since_seconds: int, *, namespace: str | None = None, ch: _CHClient | None = None
) -> list[str]:
    """The orgs the summary reads over the window (`audit_label_lists`, `audit_summary`),
    those with rows of `namespace` alone when given."""
    named = " AND namespace = {p_ns:String}" if namespace else ""
    ch = ch or _default_client()
    rows = await ch.query_all(
        f"""
        SELECT DISTINCT org FROM loom.audit_log
        WHERE ts >= toDateTime64(now() - INTERVAL {{since:UInt32}} SECOND, 3, 'UTC')
          AND {not_reserved_sql()}{named}
        """,
        params={"since": int(since_seconds), **({"p_ns": namespace} if namespace else {})},
    )
    return [str(r["org"]) for r in rows]


async def setting_changes(
    event_type: str, name: str, limit: int, *, ch: _CHClient | None = None
) -> list[dict[str, Any]]:
    """The deployment-wide `event_type` rows (org and namespace `-`) of setting
    `name` ("" = all), newest first; the sort key's prefix bounds the read."""
    ch = ch or _default_client()
    return await ch.query_all(
        """
        SELECT ts, actor, subject
        FROM loom.audit_log
        WHERE org = '-' AND namespace = '-' AND event_type = {event:String}
          AND ({name:String} = '' OR JSONExtractString(subject, 'name') = {name:String})
        ORDER BY ts DESC
        LIMIT {limit:UInt32}
        """,
        params={"event": event_type, "name": name, "limit": int(limit)},
    )


async def events_tail(
    since_seconds: int,
    limit: int,
    *,
    orgs: Sequence[str] | None = None,
    hidden: Pairs = (),
    filters: dict[str, str | bool] | None = None,
    operator: bool = False,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """Recent rows from loom.agent_events for live debugging, of `orgs` (None: every org)
    without the `hidden` namespaces.

    `filters` keys: namespace, agent, operation (str), success (bool).
    Unknown keys are ignored — caller validates.

    `pack_tokens` and `pack_sections` are the size a `context.pack` row recorded
    (`event_args._pack_size_columns`): the count when the stored text is digits, and the
    sections whose value is digits (a pair the map's bound cut is not). NULL and an empty
    map on any other row.
    """
    if orgs is not None and not orgs:
        return []  # no org to read
    ch = ch or _default_client()
    where = [
        "ts >= toDateTime64(now() - INTERVAL {since:UInt32} SECOND, 3, 'UTC')",
        not_reserved_sql(),
    ]
    params: dict[str, Any] = {"since": int(since_seconds), "lim": int(limit)}
    if orgs is not None:
        terms, bound = _orgs_terms(orgs, hidden)
        where += terms
        params |= bound
    filters = filters or {}
    for key in ("namespace", "agent", "operation"):
        val = filters.get(key)
        if val:
            where.append(f"{key} = {{p_{key}:String}}")
            params[f"p_{key}"] = str(val)
    if "success" in filters:
        where.append("success = {p_success:Bool}")
        params["p_success"] = bool(filters["success"])
    return await ch.query_all(
        f"""
        SELECT ts, org, namespace, agent, operation, latency_ms,
               success, error_code, request_id, trace_id,
               if(match(args['out_pack_tokens'], '^[0-9]+$'),
                  toUInt64OrNull(args['out_pack_tokens']), NULL) AS pack_tokens,
               mapApply((k, v) -> (k, toUInt64OrZero(v)),
                        mapFilter((k, v) -> match(v, '^[0-9]+$'),
                                  extractKeyValuePairs(args['out_pack_sections'], '=', ',')))
                   AS pack_sections
        FROM {ALL_EVENTS if operator else MASKED_EVENTS}
        WHERE {" AND ".join(where)}
        ORDER BY ts DESC
        LIMIT {{lim:UInt32}}
        """,
        params={**params, **hold_serving_none()},
    )


# ----------------------------------------------------------------------
# Budget violations
# ----------------------------------------------------------------------


async def budget_violations(
    since_seconds: int,
    limit: int,
    *,
    orgs: Sequence[str] | None = None,
    hidden: Pairs = (),
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """The violations of `orgs` (None: every org) without the `hidden` namespaces."""
    if orgs is not None and not orgs:
        return []  # no org to read
    ch = ch or _default_client()
    extra_where, params = _orgs_filter(orgs, hidden)
    params.update(since=int(since_seconds), lim=int(limit))
    return await ch.query_all(budget_violations_sql(extra_where), params=params)


def budget_violations_sql(extra_where: str = "") -> str:
    """The `/v1/admin/budget.violations` read: budget violations are
    `budget_violation` events on the loom.events stream, the reading in the
    JSON payload, identity typed. Sorting key
    `(org, namespace, kind, ts)`: an org-scoped read is a key-range scan."""
    return f"""
        SELECT namespace,
               JSONExtractString(payload, 'operation')         AS operation,
               toUInt64(sum(1 + JSONExtractUInt(payload, 'suppressed_since_last')))
                                                                AS violations,
               max(JSONExtractFloat(payload, 'overage_ratio'))  AS max_overage_ratio,
               round(avg(JSONExtractFloat(payload, 'overage_ratio')), 3)
                                                                AS avg_overage_ratio,
               max(toDateTime(ts))                              AS last_violation_at
        FROM loom.events
        WHERE kind = 'budget_violation'
          AND ts >= toDateTime64(now() - INTERVAL {{since:UInt32}} SECOND, 3, 'UTC')
          AND {not_reserved_sql()}
          {extra_where}
        GROUP BY namespace, operation
        ORDER BY violations DESC
        LIMIT {{lim:UInt32}}
        """


# The request's consumer: the column, or when it is empty the request's own
# `args.consumer`.
_CONSUMER_KEY = "if(consumer = '', args['consumer'], consumer)"


async def consumers(
    since_seconds: int,
    limit: int,
    *,
    orgs: Sequence[str] | None = None,
    hidden: Pairs = (),
    operator: bool = False,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """Per-consumer calls, errors, latency and spend over a window.

    Reads the `consumer` column; a row with an empty column falls back to the
    request's own `args.consumer`. Request rows
    only — a worker pass is nobody's consumer. `claimed_calls` /
    `claimed_spend_usd` count the rows whose tag a token claim bound
    (`args['consumer_source'] = 'claimed'`); the rest were the request's own
    word or the subject class. The rows of the `hidden` namespaces count in no number."""
    if orgs is not None and not orgs:
        return []  # no org to read
    ch = ch or _default_client()
    extra_where, params = _orgs_filter(orgs, hidden)
    params.update(since=int(since_seconds), lim=int(limit))
    consumer_key = _CONSUMER_KEY
    return await ch.query_all(
        f"""
        SELECT {consumer_key}                                    AS consumer_key,
               count()                                          AS calls,
               countIf(NOT success)                             AS errors,
               countIf(NOT success AND error_code = 'INTERNAL_ERROR') AS server_errors,
               round(errors / calls, 4)                         AS error_rate,
               quantileExact(0.5)(latency_ms)                   AS p50_ms,
               quantile(0.95)(latency_ms)                       AS p95_ms,
               round(sum(upstream_cost_usd), 6)                 AS spend_usd,
               countIf(operation = 'code.outcome')              AS outcome_calls,
               uniqExact(namespace)                             AS namespaces,
               uniqExact(operation)                             AS ops_distinct,
               countIf(args['consumer_source'] = 'claimed')     AS claimed_calls,
               round(sumIf(upstream_cost_usd, args['consumer_source'] = 'claimed'), 6)
                                                                AS claimed_spend_usd,
               max(ts)                                          AS last_seen
        FROM {ALL_EVENTS if operator else MASKED_EVENTS}
        WHERE kind = 'request'
          {"" if operator else "AND mirror_marked = 0"}
          AND ts >= toDateTime64(now() - INTERVAL {{since:UInt32}} SECOND, 3, 'UTC')
          AND {not_reserved_sql()}
          {extra_where}
        GROUP BY consumer_key
        ORDER BY calls DESC
        LIMIT {{lim:UInt32}}
        """,
        params={**params, **hold_serving_none()},
    )


# The `consumer` values that are the subject-class fallback, not a tag a
# client sent (server/observability/consumer.py::subject_class).
_UNTAGGED_CONSUMERS = ("", "anonymous", "user", "service-account")


async def consumer_tagging(
    since_seconds: int,
    limit: int,
    *,
    orgs: Sequence[str] | None = None,
    hidden: Pairs = (),
    operator: bool = False,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """Per (org, agent) — the identity a token's calls are
    written under — how many request rows carried an explicit `consumer` tag
    and how many fell back to the subject class, so a client that tags only
    some of its calls reads as one row with a ratio, not two consumers."""
    if orgs is not None and not orgs:
        return []  # no org to read
    ch = ch or _default_client()
    extra_where, params = _orgs_filter(orgs, hidden)
    params.update(since=int(since_seconds), lim=int(limit))
    consumer_key = _CONSUMER_KEY
    return await ch.query_all(
        f"""
        SELECT org, agent,
               count()                                                   AS calls,
               countIf({consumer_key} NOT IN {{untagged:Array(String)}}) AS tagged,
               calls - tagged                                          AS untagged,
               round(tagged / calls, 4)                                AS tagged_ratio,
               anyIf({consumer_key},
                     {consumer_key} NOT IN {{untagged:Array(String)}})  AS tag,
               uniqExactIf(operation,
                           {consumer_key} NOT IN {{untagged:Array(String)}}) AS tagged_ops,
               uniqExactIf(operation,
                           {consumer_key} IN {{untagged:Array(String)}})     AS untagged_ops
        FROM {ALL_EVENTS if operator else MASKED_EVENTS}
        WHERE kind = 'request'
          {"" if operator else "AND mirror_marked = 0"}
          AND ts >= toDateTime64(now() - INTERVAL {{since:UInt32}} SECOND, 3, 'UTC')
          AND {not_reserved_sql()}
          {extra_where}
        GROUP BY org, agent
        ORDER BY calls DESC
        LIMIT {{lim:UInt32}}
        """,
        params={**params, "untagged": list(_UNTAGGED_CONSUMERS), **hold_serving_none()},
    )


async def consumer_outcomes(
    since_seconds: int,
    limit: int,
    *,
    orgs: Sequence[str] | None = None,
    hidden: Pairs = (),
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """Outcome feedback per client over a window: the `source` a code.outcome
    row names is the consumer tag by convention (plugin_hook, the shunt, an
    external client's name), so the two sides join by name."""
    if orgs is not None and not orgs:
        return []  # no org to read
    ch = ch or _default_client()
    extra_where, params = _orgs_filter(orgs, hidden)
    params.update(since=int(since_seconds), lim=int(limit))
    return await ch.query_all(
        f"""
        SELECT source                                              AS consumer_key,
               count()                                             AS outcome_rows,
               countIf(action IN ('opened_file', 'used_in_answer')) AS outcome_positive,
               countIf(action IN ('fell_back_grep', 'ignored'))     AS outcome_negative,
               countIf(action IN ('shunt_hit', 'shunt_pass'))       AS shunt_rows,
               sum(tokens_saved)                                    AS tokens_saved
        FROM loom.code_search_outcome
        WHERE ts >= toDateTime(now() - INTERVAL {{since:UInt32}} SECOND, 'UTC')
          AND {not_reserved_sql()}
          {extra_where}
        GROUP BY source
        ORDER BY outcome_rows DESC
        LIMIT {{lim:UInt32}}
        """,
        params=params,
    )


# ----------------------------------------------------------------------
# The orgs a platform-admin read naming no org would read: each is checked for
# the caller first, and the read keeps to the ones that pass
# (`admin_routes.admitted_orgs`).
# ----------------------------------------------------------------------


async def _orgs(sql: str, since_seconds: int, ch: _CHClient | None) -> list[str]:
    ch = ch or _default_client()
    rows = await ch.query_all(sql, params={"since": int(since_seconds)})
    return [str(r["org"]) for r in rows]


async def event_orgs(since_seconds: int, *, ch: _CHClient | None = None) -> list[str]:
    """The orgs `events_tail` reads over the window."""
    return await _orgs(
        f"""
        SELECT DISTINCT org FROM {ALL_EVENTS}
        WHERE ts >= toDateTime64(now() - INTERVAL {{since:UInt32}} SECOND, 3, 'UTC')
          AND {not_reserved_sql()}
        """,
        since_seconds,
        ch,
    )


async def budget_violation_orgs(since_seconds: int, *, ch: _CHClient | None = None) -> list[str]:
    """The orgs `budget_violations` reads over the window."""
    return await _orgs(
        f"""
        SELECT DISTINCT org FROM loom.events
        WHERE kind = 'budget_violation'
          AND ts >= toDateTime64(now() - INTERVAL {{since:UInt32}} SECOND, 3, 'UTC')
          AND {not_reserved_sql()}
        """,
        since_seconds,
        ch,
    )


async def consumer_orgs(since_seconds: int, *, ch: _CHClient | None = None) -> list[str]:
    """The orgs `consumers`, `consumer_tagging` and `consumer_outcomes` read over the
    window."""
    return await _orgs(
        f"""
        SELECT DISTINCT org FROM (
            SELECT org FROM {ALL_EVENTS}
            WHERE kind = 'request'
              AND ts >= toDateTime64(now() - INTERVAL {{since:UInt32}} SECOND, 3, 'UTC')
              AND {not_reserved_sql()}
            UNION ALL
            SELECT org FROM loom.code_search_outcome
            WHERE ts >= toDateTime(now() - INTERVAL {{since:UInt32}} SECOND, 'UTC')
              AND {not_reserved_sql()}
        )
        """,
        since_seconds,
        ch,
    )


async def directory_orgs(*, ch: _CHClient | None = None) -> list[str]:
    """The orgs of the namespace directory, for what is served only where every org
    admits the caller (`admin_routes.every_org_admits`). Every row counts, whatever its
    state: an org too many is asked its decision, and no directory org is missed. Under
    Postgres they are read from the registry head, which holds an org before its mirror."""
    if pg.enabled():
        return await pg_registry.orgs()
    ch = ch or _default_client()
    rows = await ch.query_all("SELECT DISTINCT org FROM loom.namespaces")
    return [str(r["org"]) for r in rows]


# ----------------------------------------------------------------------
# Fleet observability
# ----------------------------------------------------------------------


async def fleet_cost(
    since_seconds: int,
    top_n: int,
    group_by: str,
    *,
    orgs: Sequence[str] | None = None,
    hidden: Pairs = (),
    operator: bool = False,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """Top-N rollup over agent_events of `orgs` (None: every org) without the `hidden`
    namespaces. group_by ∈ {namespace, agent, org}."""
    if orgs is not None and not orgs:
        return []  # no org to read
    ch = ch or _default_client()
    extra_where, params = _orgs_filter(orgs, hidden)
    params.update(since=int(since_seconds), top_n=int(top_n))
    namespaces_select = (
        ", uniqExact(namespace) AS namespaces_distinct" if group_by != "namespace" else ""
    )
    return await ch.query_all(
        f"""
        SELECT
            {group_by}            AS key,
            sum(upstream_cost_usd) AS total_cost_usd,
            count()                AS total_calls,
            uniqExact(operation)   AS ops_distinct
            {namespaces_select}
        FROM {ALL_EVENTS if operator else MASKED_EVENTS}
        WHERE ts >= now() - INTERVAL {{since:UInt32}} SECOND AND {not_reserved_sql()}
          AND {not_egress_sql()}
          {"" if operator else "AND mirror_marked = 0"}
          {extra_where}
        GROUP BY {group_by}
        ORDER BY total_cost_usd DESC
        LIMIT {{top_n:UInt32}}
        """,
        params={**params, **hold_serving_none()},
    )
