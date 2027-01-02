"""Copy-rule rows (`loom.memory_copy_rules`): one live or tombstoned row a rule id, the
read of the source memories a rule's conditions select, and the read of the copies a
rule's runs proposed.

Every read of a rule is `FINAL` on the full sort-key prefix with sequential consistency
and is never cached, so a pause or a delete holds at the next call on every replica.
The one exception is `due`, the read the schedule's worker finds its work with: it
crosses every org and namespace and only names rules, each of which is read again by
its key before it runs.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Sequence
from contextlib import nullcontext
from datetime import datetime
from typing import Any

from server.core import label_scope, naming, org_registry
from server.core.ch import caller_shaped, sequential_reads
from server.core.label_scope import LabelScope
from server.core.principals import HUMAN_PREFIX
from server.core.repo_base import _CHClient, _default_client
from server.identity.domain.read_scope import ReadFilters, scope_where
from server.memory.domain.copy_rules import (
    MAX_PENDING,
    MAX_SERVED_READERS,
    RETRY_AFTER_FAILED,
    CopyRuleConditions,
    holds_people_tag,
    label_key,
    served_since,
    updated_since,
)
from server.memory.domain.decision_filters import not_high_sql
from server.memory.domain.delete_marks import TRACE_BODY_SQL, copy_rule_trace
from server.memory.domain.team_contribution import PROJECT_KEY
from server.memory.store.receipt_reads import READER, SERVED_TO_NARROW
from server.memory.store.rows import MemoryRow, _hydrate
from server.memory.store.sql import _MEMORY_FINAL_PROJECTION, attested_sql

TABLE = "loom.memory_copy_rules"
_COLUMNS = (
    "org, namespace, rule_id, revision, owner, enabled, from_namespace, conditions, "
    "created_at, updated_at, tombstoned_at, version, "
    "schedule_hours, schedule_revision, schedule_consented_at"
)
_AT = "org = {org:String} AND namespace = {ns:String}"


def _served_to(conditions: CopyRuleConditions) -> str:
    """The `served_to` of `conditions` over the columns of `loom.memory`: the memory's
    key and current content hash are among the pairs the source namespace's receipts
    show at least `served_readers` readers were served since `served_since`. The count
    is kept to `MAX_SERVED_READERS` names a pair and includes the memory's writer, so it
    selects a superset of what the condition does. The receipt's hash is a string and
    the memory's a fixed-width column, compared as a string.

    The read covers the namespace's memory receipts in the monthly parts of the window.
    A rule that states `key_prefix` reads only those under it: no other key can be a
    candidate, and `item_key` follows `(org, namespace, kind)` in the receipts' sort
    key, so the read is the key range of the prefix."""
    under = (
        " AND startsWith(item_key, {c_prefix:String})" if conditions.key_prefix is not None else ""
    )
    return f"""(memory_key, toString(content_sha256)) IN (
              SELECT item_key, content_sha256 FROM loom.read_receipts
              WHERE org = {{org:String}} AND namespace = {{ns:String}} AND kind = 'memory'{under}
                AND ts >= {{served_since:DateTime}} AND content_sha256 != ''
              GROUP BY item_key, content_sha256
              HAVING uniqUpTo({MAX_SERVED_READERS})({READER}) >= {{served_readers:UInt8}})"""


def rule_row(
    *,
    org: str,
    namespace: str,
    rule_id: str,
    revision: int,
    owner: str,
    enabled: bool,
    from_namespace: str,
    conditions: str,
    created_at: datetime,
    updated_at: datetime,
    tombstoned_at: datetime | None,
    version: int,
    schedule_hours: int,
    schedule_revision: int,
    schedule_consented_at: datetime | None,
) -> dict[str, Any]:
    """A whole version row: under FINAL the newest row of a rule is served as it is, so
    a row that left a column out would store that column's default. A rule with no
    schedule stores 0 hours, revision 0 and no consent time."""
    return {
        "org": org,
        "namespace": namespace,
        "rule_id": rule_id,
        "revision": revision,
        "owner": owner,
        "enabled": enabled,
        "from_namespace": from_namespace,
        "conditions": conditions,
        "created_at": created_at,
        "updated_at": updated_at,
        "tombstoned_at": tombstoned_at,
        "version": version,
        "schedule_hours": schedule_hours,
        "schedule_revision": schedule_revision,
        "schedule_consented_at": schedule_consented_at,
    }


def tombstoned(row: dict[str, Any], *, at: datetime, version: int) -> dict[str, Any]:
    """`row` as its tombstone: the rule's own columns carried, so a later save over the
    id reads the revision it must pass, and the schedule cleared: a delete ends the
    owner's consent."""
    return rule_row(
        **{
            **row,
            "updated_at": at,
            "tombstoned_at": at,
            "version": version,
            "schedule_hours": 0,
            "schedule_revision": 0,
            "schedule_consented_at": None,
        }
    )


async def find(
    org: str, namespace: str, rule_id: str, *, ch: _CHClient | None = None
) -> dict[str, Any] | None:
    """The stored row of `rule_id`, a tombstoned one included."""
    with sequential_reads():
        return await (ch or _default_client()).query_one(
            f"SELECT {_COLUMNS} FROM {TABLE} FINAL "
            f"WHERE {_AT} AND rule_id = {{rule_id:String}} LIMIT 1",
            params={"org": org, "ns": namespace, "rule_id": rule_id},
        )


async def live_count(org: str, namespace: str, *, ch: _CHClient | None = None) -> int:
    with sequential_reads():
        row = await (ch or _default_client()).query_one(
            f"SELECT count() AS n FROM {TABLE} FINAL WHERE {_AT} AND tombstoned_at IS NULL",
            params={"org": org, "ns": namespace},
        )
    return int(row["n"]) if row else 0


async def list_live(
    org: str, namespace: str, limit: int, *, ch: _CHClient | None = None
) -> list[dict[str, Any]]:
    """The namespace's live rules, by `rule_id`."""
    with sequential_reads():
        return await (ch or _default_client()).query_all(
            f"SELECT {_COLUMNS} FROM {TABLE} FINAL WHERE {_AT} AND tombstoned_at IS NULL "
            "ORDER BY rule_id LIMIT {lim:UInt32}",
            params={"org": org, "ns": namespace, "lim": limit},
        )


async def due(
    now: datetime, limit: int, *, refused: Sequence[str], ch: _CHClient | None = None
) -> list[tuple[str, str, str]]:
    """The `(org, namespace, rule_id)` of the rules due to run unattended at `now`,
    the longest due first, at most `limit`: the ClickHouse form of
    `server.memory.domain.copy_rules.schedule_live`, `counted_run` and `next_due`. A
    live schedule joined to the rule id's stored run is due at the owner's consent when
    no run is stored or the stored one started before the rule was created, one hour
    (`RETRY_AFTER_FAILED`) after a run that failed, and one interval after any other.
    A rule id with no stored run joins a run that started at the epoch, before every
    rule was created.

    The one read of copy rules outside an `(org, namespace)` range: the worker serves
    every namespace. It returns no rule's content, and it is not sequentially
    consistent: a run decides again from the two point reads under the rule's claim.
    The `refused` orgs (`org_registry.work_refused`) have none due, nor does a rule whose
    destination is `*`, where no write lands: a rule that cannot run never moves its due
    time, so it would hold the head of the order."""
    params: dict[str, Any] = {
        "now": now,
        "lim": limit,
        "retry_s": int(RETRY_AFTER_FAILED.total_seconds()),
    }
    left_out = org_registry.ch_refused_sql("org", refused, params)
    rows = await (ch or _default_client()).query_all(
        f"""
        SELECT org, namespace, rule_id
        FROM (
            SELECT rule.org AS org, rule.namespace AS namespace, rule.rule_id AS rule_id,
                   if(run.started_at >= rule.created_at,
                      run.started_at + toIntervalSecond(
                          if(run.outcome = 'failed', {{retry_s:UInt32}},
                             rule.schedule_hours * 3600)),
                      assumeNotNull(rule.schedule_consented_at)) AS due_at
            FROM (
                SELECT org, namespace, rule_id, created_at, schedule_hours,
                       schedule_consented_at
                FROM {TABLE} FINAL
                WHERE schedule_hours > 0 AND schedule_revision = revision
                  AND schedule_consented_at IS NOT NULL
                  AND enabled AND tombstoned_at IS NULL AND namespace != '*'{left_out}
            ) AS rule
            LEFT JOIN (
                SELECT org, namespace, rule_id, started_at, outcome
                FROM loom.memory_copy_rule_runs FINAL
            ) AS run
            ON run.org = rule.org AND run.namespace = rule.namespace
               AND run.rule_id = rule.rule_id
        )
        WHERE due_at <= {{now:DateTime64(3)}}
        ORDER BY due_at, org, namespace, rule_id
        LIMIT {{lim:UInt32}}
        """,
        params=params,
    )
    return [(str(r["org"]), str(r["namespace"]), str(r["rule_id"])) for r in rows]


async def insert(row: dict[str, Any], *, ch: _CHClient | None = None) -> None:
    await (ch or _default_client()).insert(
        TABLE,
        [{column: row[column] for column in _COLUMNS.split(", ")}],
        settings={"async_insert": 0, "wait_for_async_insert": 1},
    )


def conditions_where(
    conditions: CopyRuleConditions, params: dict[str, Any], *, now: datetime
) -> list[str]:
    """The predicates of `conditions` over the columns of `loom.memory`, their values
    added to `params`: the ClickHouse form of `server.memory.domain.copy_rules.matches`.
    `now` is naive UTC, the clock `updated_within_days` is measured from."""
    c = conditions
    where: list[str] = []
    if c.memory_type is not None:
        where.append("memory_type = {c_type:String}")
        params["c_type"] = c.memory_type
    if c.key_prefix is not None:
        where.append("startsWith(memory_key, {c_prefix:String})")
        params["c_prefix"] = c.key_prefix
    if c.tags_all:
        where.append("hasAll(tags, {c_tags_all:Array(String)})")
        params["c_tags_all"] = list(c.tags_all)
    if c.tags_any:
        where.append("hasAny(tags, {c_tags_any:Array(String)})")
        params["c_tags_any"] = list(c.tags_any)
    if holds_people_tag(c):
        where.append(not_high_sql())
    if c.pinned:
        where.append("pinned = 1")
    if c.verified:
        # A person other than the row's writer attested its current content.
        where.append(
            f"{attested_sql()} AND startsWith(verified_by, '{HUMAN_PREFIX}')"
            " AND verified_by != actor"
        )
    since = updated_since(c, now)
    if since is not None:
        where.append("updated_at >= {c_since:DateTime}")
        params["c_since"] = since
    if c.agent is not None:
        where.append("agent = {c_agent:String}")
        params["c_agent"] = c.agent
    return where


async def candidates(
    org: str,
    from_namespace: str,
    conditions: CopyRuleConditions,
    *,
    team: str,
    rule_id: str,
    now: datetime,
    scope: ReadFilters,
    label: LabelScope,
    limit: int,
    ch: _CHClient | None = None,
) -> list[MemoryRow]:
    """The source memories `conditions` select, whole, ordered by key, agent and
    session: the live rows of `from_namespace` that `scope` reads and `label` admits, at
    most `limit`. `label` is the run's label scope of the source's own rows
    (`copy_rules._evaluate`): a row it leaves out is no candidate, so no answer names it,
    and it reads no row of the source's derived shadow, which a rule never copies. A row
    filed under a user is never one either: a copy is filed under no user, so it would
    leave the reach of that user's erasure. `limit` bounds the rows returned: the order is
    not the table's, so the read covers the source's whole `(org, namespace)` range.

    A rule with `served_to` also selects by the source's read receipts (`_served_to`),
    those under its `key_prefix` when it states one, counting the writer among the
    readers: its caller drops the rows whose readers besides the writer are too few.
    Only such a rule's read runs under the caller-shaped ceilings."""
    # `ns` names the source namespace of the receipts `served_to` reads.
    params: dict[str, Any] = {
        "org": org,
        "ns": from_namespace,
        "lim": limit,
        "project_key": PROJECT_KEY,
        "project_prefix": f"lessons/{rule_id}/",
        "project_team": f"project-team:{team}",
    }
    where = [
        "org = {org:String}",
        label_scope.namespaces_sql(label, params, table="loom.memory"),
        "user_id = '-'",
        "tombstoned_at IS NULL",
        *conditions_where(conditions, params, now=now),
        # Mirror team_contribution.routed_to before LIMIT. Another team's lessons take no slots.
        "if(match(memory_key, {project_key:String}), "
        "startsWith(memory_key, {project_prefix:String}) AND "
        "arrayDistinct(arrayFilter(t -> startsWith(t, 'project-team:'), tags)) "
        "= [{project_team:String}], "
        "NOT arrayExists(t -> startsWith(t, 'project-team:'), tags))",
        *scope_where(scope, params),
    ]
    served = conditions.served_to
    if served is not None:
        where.append(_served_to(conditions))
        params["served_since"] = served_since(conditions, now)
        params["served_readers"] = served.readers
    with caller_shaped(SERVED_TO_NARROW) if served is not None else nullcontext():
        rows = await (ch or _default_client()).query_all(
            _MEMORY_FINAL_PROJECTION
            + "\n        WHERE "
            + "\n          AND ".join(where)
            + "\n        ORDER BY memory_key, agent, session_id\n        LIMIT {lim:UInt32}",
            params=params,
        )
    return [_hydrate(r) for r in rows]


async def copies(
    org: str,
    namespace: str,
    rule_id: str,
    from_namespace: str,
    candidate_ids: Sequence[str],
    *,
    listed: int,
    ch: _CHClient | None = None,
) -> dict[str, Any]:
    """What `namespace` holds of the copies the runs of `rule_id` proposed from
    `from_namespace`, in one aggregate over the identity a copy is filed under: the live
    rows whose trace, as its writer stored it (`TRACE_BODY_SQL`), names the rule and whose
    lineage names the source namespace. A labelled copy is stored in the namespace's
    shadow, so both names are read.

    `shared` counts the undecided ones every reader of the namespace reads, whoever asks:
    under its own name, with no label set and no removal entry, the bound a run writes up
    to and the count a run's record keeps, and `shared_ids` their ids, as many as the
    bound: a run proposes only while the rule holds fewer, so a proposal it writes over one
    of them is known as one already counted. `labelled` counts every other undecided one
    under both names by its label (`label_key`), whatever the caller may read: the bound of
    each label, which no count of an answer serves (`LabelBound`). What the caller is
    answered counts only the rows the request's label scope of `namespace` admits:
    `pending`, the undecided ones, and `stopped`, the accepted ones whose source memory is
    not in `candidate_ids`, the ids one evaluation selected, of which `stopped_rows` lists
    the first `listed` by key as `(memory_key, memory_id, source memory id)`, and
    `stopped_labels` holds the name each counted one is stored under and its label columns,
    once each, for the audit row that counts them. Sequentially consistent: a run's bound
    is judged from `shared` and `labelled`. ClickHouse's rows under either authority."""
    params: dict[str, Any] = {
        "org": org,
        "trace": copy_rule_trace(rule_id),
        "source": from_namespace,
        "candidates": list(candidate_ids),
        "listed": listed,
        "bound": MAX_PENDING,
    }
    # `labelled` reads every row of both names, and `shared` those of the namespace's own
    # name; the condition of the rows served is the request's label scope of the
    # namespace, which admits rows of no other name.
    every = label_scope.namespaces_sql(
        label_scope.every_row(namespace, naming.shadow_of(namespace)),
        params,
        prefix="every",
        table="loom.memory",
    )
    own = label_scope.namespaces_sql(
        label_scope.every_row(namespace), params, prefix="own", table="loom.memory"
    )
    served = label_scope.namespaces_sql(
        await label_scope.scope(org, [namespace]), params, table="loom.memory"
    )
    with sequential_reads():
        row = await (ch or _default_client()).query_one(
            f"""
            SELECT countIf(status = 'proposed' AND served) AS pending,
                   countIf(status = 'proposed' AND everyone) AS shared,
                   arraySlice(groupArrayIf(toString(memory_id), status = 'proposed' AND everyone),
                              1, {{bound:UInt32}}) AS shared_ids,
                   groupArrayIf((namespace, label_set_id, input_namespaces, reach_removed),
                                status = 'proposed' AND NOT everyone) AS labelled,
                   countIf(gone AND served) AS stopped,
                   arraySlice(
                       arraySort(
                           groupArrayIf((memory_key, toString(memory_id), source_id),
                                        gone AND served)),
                       1, {{listed:UInt32}}) AS stopped_rows,
                   arraySort(groupUniqArrayIf(
                       (namespace, label_set_id, input_namespaces, reach_removed),
                       gone AND served)) AS stopped_labels
            FROM (
                SELECT memory_key, memory_id, status, namespace, label_set_id,
                       input_namespaces, reach_removed,
                       ifNull(toString(cross_promoted_from_memory_id), '') AS source_id,
                       status NOT IN ('proposed', 'rejected')
                           AND NOT has({{candidates:Array(String)}}, source_id) AS gone,
                       {served} AS served,
                       {own} AND label_set_id = 0 AND empty(reach_removed) AS everyone
                FROM loom.memory FINAL
                WHERE org = {{org:String}} AND {every}
                  AND agent = '-' AND user_id = '-' AND session_id = '-'
                  AND tombstoned_at IS NULL
                  AND startsWith({TRACE_BODY_SQL}, {{trace:String}})
                  AND cross_promoted_from_namespace = {{source:String}}
            )
            """,
            params=params,
        )
    row = row or {}
    return {
        "pending": int(row.get("pending") or 0),
        "shared": int(row.get("shared") or 0),
        "shared_ids": frozenset(str(v) for v in row.get("shared_ids") or []),
        "labelled": Counter(label_key(*label) for label in row.get("labelled") or []),
        "stopped": int(row.get("stopped") or 0),
        "stopped_rows": [tuple(str(v) for v in r) for r in row.get("stopped_rows") or []],
        "stopped_labels": [
            {
                "namespace": str(name),
                "label_set_id": int(label_set_id),
                "input_namespaces": list(inputs),
                "reach_removed": list(removed),
            }
            for name, label_set_id, inputs, removed in row.get("stopped_labels") or []
        ],
    }


async def next_rule_version(org: str, namespace: str, rule_id: str) -> int:
    from server.core.versions import next_version

    return await next_version(
        _default_client(), TABLE, {"org": org, "namespace": namespace, "rule_id": rule_id}
    )
