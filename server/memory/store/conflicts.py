"""Repository for conflict-related reads/writes on loom.memory and
loom.conflict_allowlist.

Conflict semantics: when memory.set writes a row that's
semantically close to an existing row in the same scope, both get
`status='conflicted'` and link to each other via `conflict_with`.
The namespace's admin resolves in the dashboard's Review queue or with
`conflicts.resolve`, as does an agent of a workload trust on its own
namespace; the three decisions are `revise` (target wins), `contract` (target
loses), `allow` (both legit; remember the pair via loom.conflict_allowlist).

This repo carries the SQL for:
  - listing conflicted rows for the operator surface
  - fetching one target row + its conflict_with set
  - writing conflict-resolution state via memory_repo RMT version rows
  - allowlist CRUD (list / exists / insert / soft-delete)
  - the namespace row and allowlist reads memory.set's conflict check makes

Under the Postgres authority the allowlist is Postgres's, read and written by key
(`server/memory/store/pg_conflict_allowlist.py`): a remove deletes the pair there.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any

from server.core import ch_params, label_scope, pg, pg_registry, request_work
from server.core.ch import decision_reads, sequential_reads
from server.core.datetimes import naive_utc_now
from server.core.label_scope import LabelScope
from server.core.repo_base import _CHClient, _default_client, query_all_sliced
from server.identity.domain.read_scope import ReadFilters, scope_and, scope_where
from server.memory.domain.capture_review import VISIBLE_PROPOSAL_SQL
from server.memory.domain.conflict_page import ROW_ORDER
from server.memory.domain.delete_marks import carried_trace
from server.memory.domain.webhook_events import memory_change
from server.memory.store import pg_conflict_allowlist, pg_memory
from server.memory.store.lifecycle import superseded_behind
from server.memory.store.rows import CAPTURE_ORIGIN_SQL, version_over

if TYPE_CHECKING:
    from server.memory.store.rows import MemoryRow

# A page's order within a version, the rest of `loom.memory`'s sort key after `org`.
_ROW_ORDER_SQL = ", ".join(ROW_ORDER)


async def list_conflicted(
    org: str,
    namespace: str,
    *,
    scope: ReadFilters,
    before_version: int | None = None,
    after: tuple[str, ...] | None = None,
    limit: int = 100,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """Operator-surface listing: every conflicted row in the namespace that its label
    scope admits, newest first and within a version in the order of the rest of the
    table's sort key (`conflict_page.ROW_ORDER`, the namespace last), so the order
    is total. Each row carries the class it stores (`source_class`) and the `namespace` it
    is stored in, a labelled row's derived shadow, where a person's kept version shares the
    shared row's identity and id. The page starts below `before_version`, or, with `after`
    (a position in `ROW_ORDER`), after that row among the rows of `before_version`.

    Every located row is returned, so the caller's cursor is that of the located page.
    `value` is None for a high row, whose value is not fetched, and for a row whose
    located version the fetch did not return (merged away under a newer version of its
    key, or erased, between the two statements); a stored empty value is `''`. The locate
    scans the namespace by its names, so it holds the request's store figures back by its
    scope (`request_work.withhold_store_parts_under`)."""
    ch = ch or _default_client()
    params: dict[str, Any] = {"org": org, "limit": int(limit)}
    label = label_scope.without_requested(await label_scope.scope(org, [namespace]))
    await request_work.withhold_store_parts_under(org, label)
    where = [
        "org = {org:String}",
        label_scope.namespaces_sql(label, params, table="loom.memory"),
        "status = 'conflicted'",
        "tombstoned_at IS NULL",
    ]
    if before_version is not None:
        params["bv"] = before_version
        if after is None:
            where.append("version < {bv:UInt64}")
        else:
            names = [f"after_{column}" for column in ROW_ORDER]
            params.update(zip(names, after, strict=True))
            bound = ", ".join(f"{{{name}:String}}" for name in names)
            where.append(
                "(version < {bv:UInt64} OR (version = {bv:UInt64} AND "
                f"({_ROW_ORDER_SQL}) > ({bound})))"
            )
    where.extend(scope_where(scope, params))
    # Locate, then fetch. `status = 'conflicted'` is not in the sort key, so
    # under FINAL a statement that selects `value` reads every value in the
    # namespace to keep the few conflicted rows (31.4 MB for 8 rows of 1,490).
    # The key columns locate the page under FINAL; the values come by
    # (memory_id, version) pairs without FINAL, the bulk-fetch shape, reading
    # only the page's rows' granules, and are matched by name too.
    located = await ch.query_all(
        f"""
        SELECT namespace, memory_id, memory_key, memory_type, version, agent, user_id,
               session_id, pinned, created_at, valid_at, conflict_with, sensitivity,
               source_class, {CAPTURE_ORIGIN_SQL} AS capture_origin
        FROM loom.memory FINAL
        WHERE {" AND ".join(where)}
        ORDER BY version DESC, {_ROW_ORDER_SQL}
        LIMIT {{limit:UInt32}}
        """,
        params=params,
    )
    if not located:
        return []
    # A peer outside the read scope or the label scope is not named, not even by its id;
    # that one was left out is said, so a reader does not take the list for the row's whole
    # conflict.
    visible = await ids_in_scope(
        ch, org, namespace, [str(p) for r in located for p in r["conflict_with"]], scope
    )
    located = [
        {
            **r,
            "conflict_with": [p for p in r["conflict_with"] if str(p) in visible],
            "conflict_with_hidden": any(str(p) not in visible for p in r["conflict_with"]),
        }
        for r in located
    ]
    # A high row is listed for review, but its value is read by key only.
    versions = [
        (str(r["namespace"]), str(r["memory_id"]), int(r["version"]))
        for r in located
        if r["sensitivity"] != "high"
    ]
    values: list[dict[str, Any]] = []
    if versions:
        # The located versions passed the whole condition; the fetch names each by its id
        # and version, and each value is matched to its row by the name it is stored in
        # too (`by_version`): a person's kept version shares the shared row's id, and a row
        # under the other name, one the caller may not read among them, can hold the same
        # id at the same version, so the fetch keeps one row per name and the match drops
        # any not located. Two rows share a version only where each write took the version
        # two above one row (`rows.version_over`), while that row's version was ahead of
        # the writer's clock. A name in the IN set instead would cost the set test about
        # three times the time over the same rows read.
        fetch: dict[str, Any] = {
            "org": org,
            "pairs": list(dict.fromkeys((mid, version) for _ns, mid, version in versions)),
        }
        values = await ch.query_all(
            f"""
            SELECT namespace, memory_id, version, value
            FROM loom.memory
            WHERE org = {{org:String}}
              AND {label_scope.key_sql(label, fetch, table="loom.memory")}
              AND (memory_id, version) IN {{pairs:Array(Tuple(UUID, UInt64))}}
            LIMIT 1 BY namespace, memory_id, version
            """,
            params=fetch,
        )
    by_version = {
        (str(v["namespace"]), str(v["memory_id"]), int(v["version"])): v["value"] for v in values
    }
    out: list[dict[str, Any]] = []
    for r in located:
        row = dict(r)
        row["value"] = by_version.get((str(r["namespace"]), str(r["memory_id"]), int(r["version"])))
        out.append(row)
    return out


async def ids_in_scope(
    ch: _CHClient, org: str, namespace: str, memory_ids: list[str], scope: ReadFilters
) -> set[str]:
    """The ids among `memory_ids` held under a key inside `scope` whose newest version of
    the id the namespace's label scope admits: every id given, with no statement, while
    neither scope leaves a row of the namespace out. Each key that holds an id is judged
    alone, as `reads.statuses_by_ids` judges it: a namespace restored into itself under
    another agent holds an id under two keys, and a version the label scope leaves out
    under one hides no version it admits under the other. No deleted flag is tested: a
    tombstone the label scope admits keeps its id, under one key or two, where a read by
    id serves only an undeleted version. An id whose row a write of the same key replaced
    under another id is judged by its own last version until a merge replaces that row, as
    `reads.statuses_by_ids` answers with it. A `conflict_with` names no row of a derived
    shadow: a flag reads and writes its rows by their namespace and flags none stored in a
    shadow (`conflicts.mark_peers_conflicted`), so the label scope leaves out such an id
    only by a removal the request does not hold (`LabelScope.narrows`). A row's
    `conflict_with` has no cap, so the ids are bound a slice at a time; no id, no
    statement. An id is no prefix of the sort key, so the read scans the namespace by its
    names and holds the request's store figures back by its scope
    (`request_work.withhold_store_parts_under`), whether or not a statement goes out."""
    ids = set(memory_ids)
    if not ids:
        return set()
    label = await label_scope.scope(org, [namespace])
    await request_work.withhold_store_parts_under(org, label)
    if not (scope.narrowed or label.narrows):
        return ids
    params: dict[str, Any] = {"org": org, "ids": sorted(ids)}
    sql = label_scope.fill(
        f"""
        SELECT toString(memory_id) AS mid/*newest_label*//*newest_writer*/
        FROM loom.memory
        PREWHERE org = {{org:String}} AND /*key*/
        WHERE memory_id IN {{ids:Array(UUID)}}{scope_and(scope, params)}
        GROUP BY namespace, agent, user_id, session_id, memory_key, memory_id
        HAVING /*label*/
        """,
        label_scope.without_requested(label),
        params,
        table="loom.memory",
    )
    return {str(r["mid"]) for r in await query_all_sliced(ch, sql, params, "ids")}


async def count_review(
    org: str,
    namespace: str,
    *,
    scope: ReadFilters,
    visible_to: str | None = None,
    ch: _CHClient | None = None,
) -> tuple[int, int, int]:
    """The Review queue's conflict counts: live conflicted rows, pending proposals and open
    conflicts in the namespace, from one read under FINAL like the listings so a resolved
    pair or a decided proposal is not counted from a stale version — but without the value
    column, which reads 33 MB per tick on a namespace of large values. `visible_to` leaves
    out the captures another actor wrote, as `proposals._pending` does; None counts them.
    The label condition names `loom.memory`, as `proposals._pending` names it, so the
    caller's own proposals of a set read on its own rows count as the listing serves them.

    An open conflict is what a person decides: two conflicted rows that name each other in
    `conflict_with` are one, and a conflicted row that no conflicted row in the scope names
    back is one on its own (its peer settled, retired or outside the scope). Each link
    (row, peer) of a conflicted row is grouped under its unordered pair, and a conflicted
    row with no link keeps a group of its own (`LEFT ARRAY JOIN`): a group of two rows is
    a pair both name, and each conflicted row in no such pair is one conflict more. The
    proposals, which have no links, share one group that counts them. The count scans the
    namespace by its names, so it holds the request's store figures back by its scope
    (`request_work.withhold_store_parts_under`)."""
    ch = ch or _default_client()
    params: dict[str, Any] = {"org": org}
    label = await label_scope.scope(org, [namespace])
    await request_work.withhold_store_parts_under(org, label)
    in_label = label_scope.namespaces_sql(label, params, table="loom.memory")
    proposed = "status = 'proposed'"
    if visible_to is not None:
        proposed += f" AND {VISIBLE_PROPOSAL_SQL}"
        params["viewer"] = visible_to
    rows = await ch.query_all(
        f"""
        SELECT uniqExactArrayIf(sources, is_conflicted) AS conflicted,
               sumIf(n, NOT is_conflicted) AS proposed,
               countIf(is_conflicted AND length(sources) = 2) AS pairs,
               uniqExactArrayIf(sources, is_conflicted AND length(sources) = 2) AS paired
        FROM (
            SELECT is_conflicted, count() AS n,
                   groupUniqArrayIf(memory_id, is_conflicted) AS sources
            FROM (
                SELECT memory_id, status = 'conflicted' AS is_conflicted,
                       if(is_conflicted, conflict_with, []) AS links
                FROM loom.memory FINAL
                WHERE org = {{org:String}} AND {in_label}
                  AND status IN ('conflicted', 'proposed')
                  AND (status = 'conflicted' OR ({proposed}))
                  AND tombstoned_at IS NULL{scope_and(scope, params)}
            )
            LEFT ARRAY JOIN links AS peer
            GROUP BY is_conflicted, if(memory_id < peer, memory_id, peer),
                     if(is_conflicted, if(memory_id < peer, peer, memory_id), peer)
        )
        """,
        params=params,
    )
    row = rows[0] if rows else {}
    conflicted, paired = int(row.get("conflicted") or 0), int(row.get("paired") or 0)
    return (
        conflicted,
        int(row.get("proposed") or 0),
        int(row.get("pairs") or 0) + conflicted - paired,
    )


async def count_conflict_backlog(
    org: str,
    namespace: str,
    *,
    scope: ReadFilters,
    label: LabelScope | None = None,
    ch: _CHClient | None = None,
) -> dict[str, dict[str, int]]:
    """Count conflicted rows by resolver mark and conservative source evidence.

    Counts are rows, not independent pairs: links can be reciprocal and a cluster can
    connect more than two rows. The source is a coding plugin's capture, a person's own
    write (`human:` actor, `asserted`), or an agent's or a service's write (a `process:`
    actor: a service account's token or one of Loom's own jobs); any other row stays
    visible as `unknown`.
    Without a current embedding mark, an unresolved memory still needs review. Both sides
    read the conflicted rows' keys alone, so the cost follows the queue, not the namespace.
    Only the rows the namespace's label scope admits count; a mark joins to such a row.
    The scope is `label` when given (`mentor.brief`'s, resolved for the reach its caller's
    profile is counted under), else the request's. The count scans the namespace by its
    names, so it holds the request's store figures back by that scope
    (`request_work.withhold_store_parts_under`).
    """
    ch = ch or _default_client()
    params: dict[str, Any] = {"org": org}
    if label is None:
        label = await label_scope.scope(org, [namespace])
    label = label_scope.without_requested(label)
    await request_work.withhold_store_parts_under(org, label)
    names = label_scope.namespaces_sql(label, params, table="loom.memory")
    key = label_scope.key_sql(label, params, table="loom.memory")
    scope_filters = "".join(f" AND {part}" for part in scope_where(scope, params))
    conflicted = f"""
                FROM loom.memory FINAL
                WHERE org = {{org:String}} AND {names}
                  AND status = 'conflicted' AND tombstoned_at IS NULL
                  {scope_filters}"""
    rows = await ch.query_all(
        f"""
        SELECT judgement, provenance, count() AS n
        FROM (
            SELECT
                multiIf(
                    ifNull(e.matched, 0) = 0, 'pending_judgement',
                    e.conflict_checked_at < toDateTime(2, 'UTC')
                        AND (toUnixTimestamp(e.conflict_checked_at) = 1
                             OR (toUnixTimestamp(e.conflict_checked_at) = 0
                                 AND m.created_at < now() - INTERVAL 60 SECOND)),
                        'pending_judgement',
                    toUnixTimestamp(e.conflict_checked_at) IN (2, 3), 'resolver_judged',
                    e.conflict_checked_at > toDateTime(3, 'UTC'), 'pending_judgement',
                    'cosine_only'
                ) AS judgement,
                multiIf(
                    m.capture_origin IN ('claude-code', 'codex'), 'plugin_captured',
                    m.source_class = 'asserted' AND startsWith(m.actor, 'human:'),
                        'caller_written',
                    startsWith(m.actor, 'process:'), 'agent_written',
                    'unknown'
                ) AS provenance
            FROM (
                SELECT org, namespace, agent, user_id, session_id, memory_key, content_sha256,
                       created_at, source_class, actor, {CAPTURE_ORIGIN_SQL} AS capture_origin
                {conflicted}
            ) AS m
            LEFT JOIN (
                SELECT org, namespace, agent, user_id, session_id, memory_key, content_sha256,
                       argMax(tuple(conflict_checked_at), version).1 AS conflict_checked_at,
                       1 AS matched
                FROM loom.memory_embeddings FINAL
                WHERE org = {{org:String}} AND {key}
                  AND scope = 'private' AND status IN ('active', 'conflicted')
                  AND tombstoned_at IS NULL
                  AND (agent, user_id, session_id, memory_key) IN (
                      SELECT agent, user_id, session_id, memory_key {conflicted}
                  )
                GROUP BY org, namespace, agent, user_id, session_id, memory_key, content_sha256
            ) AS e
            USING (org, namespace, agent, user_id, session_id, memory_key, content_sha256)
        )
        GROUP BY judgement, provenance
        """,
        params=params,
    )
    result = {
        judgement: {
            source: 0
            for source in ("plugin_captured", "caller_written", "agent_written", "unknown")
        }
        for judgement in ("pending_judgement", "resolver_judged", "cosine_only")
    }
    for row in rows:
        judgement = str(row.get("judgement") or "")
        provenance = str(row.get("provenance") or "")
        if judgement in result and provenance in result[judgement]:
            result[judgement][provenance] = int(row.get("n") or 0)
    return result


async def conflicted_keys(
    org: str,
    namespace: str,
    *,
    scope: ReadFilters,
    limit: int = 5000,
    ch: _CHClient | None = None,
) -> list[str]:
    """The conflicted memory keys of the namespace, inside its label scope: one FINAL read
    of the key columns for the cards' conflict chips. The row listing reads the value
    column too (49.5 MB for 2.3 kB of answer on a namespace of large values). The read
    scans the namespace by its names, so it holds the request's store figures back by its
    scope (`request_work.withhold_store_parts_under`)."""
    ch = ch or _default_client()
    params: dict[str, Any] = {"org": org, "limit": int(limit)}
    label = await label_scope.scope(org, [namespace])
    await request_work.withhold_store_parts_under(org, label)
    in_label = label_scope.namespaces_sql(label, params, table="loom.memory")
    rows = await ch.query_all(
        f"""
        SELECT memory_key
        FROM loom.memory FINAL
        WHERE org = {{org:String}} AND {in_label}
          AND status = 'conflicted' AND tombstoned_at IS NULL{scope_and(scope, params)}
        ORDER BY version DESC
        LIMIT {{limit:UInt32}}
        """,
        params=params,
    )
    return [str(r["memory_key"]) for r in rows]


@dataclass(frozen=True, slots=True)
class ConflictTarget:
    """A live row's id, the ids it conflicts with, and its status."""

    memory_id: str
    conflict_with: tuple[str, ...]
    status: str

    @classmethod
    def from_row(cls, r: Mapping[str, Any]) -> ConflictTarget:
        return cls(
            memory_id=str(r.get("memory_id") or ""),
            conflict_with=tuple(str(p) for p in (r.get("conflict_with") or [])),
            status=str(r.get("status") or ""),
        )


async def lookup_target(
    org: str,
    namespace: str,
    memory_id: str,
    *,
    scope: ReadFilters,
    ch: _CHClient | None = None,
) -> ConflictTarget | None:
    """Read the newest visible copy. A restore under another agent keeps the id. At one
    version of the namespace's row and its derived shadow's, the namespace's own, whose
    name sorts first, as the read by id answers that tie (`reads._row_by_id`).

    Used by `conflicts.propose_revision`. A resolve reads the authority's head
    instead (`conflicts_ops._sides`): its answer decides a retirement. An id is no prefix
    of the sort key, so the read scans the namespace by its names and holds the request's
    store figures back by its scope (`request_work.withhold_store_parts_under`).
    """
    ch = ch or _default_client()
    params: dict[str, Any] = {"org": org, "mid": memory_id}
    label = await label_scope.scope(org, [namespace])
    await request_work.withhold_store_parts_under(org, label)
    in_label = label_scope.namespaces_sql(label, params, table="loom.memory")
    r = await ch.query_one(
        f"""
        SELECT memory_id, conflict_with, status
        FROM loom.memory FINAL
        WHERE org = {{org:String}} AND {in_label} AND memory_id = {{mid:UUID}}
          AND tombstoned_at IS NULL AND sensitivity != 'high'
          {scope_and(scope, params)}
        ORDER BY version DESC, namespace
        LIMIT 1
        """,
        params=params,
    )
    return None if r is None else ConflictTarget.from_row(r)


async def revision_rows(
    org: str,
    namespace: str,
    memory_id: str,
    *,
    peer_id: str | None,
    scope: ReadFilters,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """The target first, then its visible peers, newest first. The request's store
    figures are held back by its scope (`request_work.withhold_store_parts_under`) before
    the first read, under either authority, as `lookup_target` holds them for its scan."""
    label = await label_scope.scope(org, [namespace])
    await request_work.withhold_store_parts_under(org, label)
    if pg.enabled():
        heads = await pg_memory.revision_heads(
            org, namespace, memory_id, peer_id=peer_id, scope=scope
        )
        return [dict(h, mid=str(h["memory_id"])) for h in heads]

    ch = ch or _default_client()
    target = await lookup_target(org, namespace, memory_id, scope=scope, ch=ch)
    if target is None:
        return []
    peers = [p for p in target.conflict_with if not peer_id or p == peer_id]
    wanted, ids = ch_params.one_of("memory_id", [memory_id, *peers], "ids", of="UUID")
    params: dict[str, Any] = {"org": org, "target": memory_id, **ids}
    names = label_scope.namespaces_sql(label, params, table="loom.memory")
    in_scope = scope_and(scope, params)
    return await ch.query_all(
        f"""
        SELECT toString(memory_id) AS mid, memory_key, value, source_class,
               pinned, created_at, status, requires_review, conflict_with
        FROM (
            SELECT memory_id, memory_key, value, source_class, pinned, created_at, status,
                   requires_review, conflict_with
            FROM loom.memory FINAL
            WHERE org = {{org:String}}
              AND {names}
              AND {wanted}
              AND tombstoned_at IS NULL
              AND sensitivity != 'high'
              {in_scope}
            -- Restored copies share a creation time. The version orders them, and at one
            -- version the namespace's own row answers before its shadow's.
            ORDER BY version DESC, namespace
            LIMIT 1 BY memory_id
        )
        ORDER BY memory_id = {{target:UUID}} DESC, created_at DESC, memory_id
        """,
        params=params,
    )


async def settle(
    org: str,
    *,
    namespace: str,
    retire: list[str],
    survivors: Mapping[str, tuple[str, list[str]]],
    audit_note: str,
    when: datetime,
    superseded_by: str = "",
    skip: Callable[[MemoryRow], bool] | None = None,
    expected_sha256: dict[str, str] | None = None,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]] | None:
    """A resolve's one write to `namespace`: the `retire` rows leave service, with
    `audit_note` appended to source_trace so the resolution-audit trail is queryable, and
    the surviving rows get the status and links of their remaining comparisons.
    With `superseded_by` (a `revise`, which
    names the row that wins) each retired row is superseded behind that row, as the
    conflict resolver retires one; without it (a `contract`) each is tombstoned. Every
    head is read current and judged before a row is written, and the rows go in one
    insert, committed only over the heads read: a head that moves in between answers
    503. `skip(head)` raises to refuse the write, or leaves a head, which leaves them
    all: the write is whole or not made. Any `expected_sha256` guards apply to both
    activation and retirement. The ids are the rows' own, as stored.

    Returns each retired row's identity tuple, memory_key, memory_id and the version that
    retired it, for the handler's webhook events, a superseded row's with the tags and the
    sensitivity a subscription's tag filter reads; None when nothing was written."""
    import server.memory.store as memory_repo

    activate = list(survivors)
    if set(retire) & set(activate):
        raise ValueError("a row is on both sides of the write")

    def keep(row: MemoryRow) -> dict[str, Any]:
        status, links = survivors[str(row.memory_id)]
        return {"status": status, "conflict_with": links}

    if not retire:
        if not activate:
            return None
        written = await memory_repo.write_versions_by_ids(
            org,
            activate,
            keep,
            ch=ch,
            namespace=namespace,
            skip=skip,
            strong=True,
            exact=True,
            whole=True,
            guard_sha256=expected_sha256,
        )
        return [] if written else None

    def _note(row: memory_repo.MemoryRow) -> dict[str, Any]:
        trace = carried_trace(row.source_trace)  # the delete_version marker is not carried
        return {"source_trace": f"{trace} | {audit_note}" if trace else audit_note}

    if superseded_by:
        retiring, keeping = set(retire), set(activate)
        superseded: list[dict[str, Any]] = []

        def _supersede(row: MemoryRow) -> dict[str, Any]:
            mid = str(row.memory_id)
            if mid in keeping:
                return keep(row)
            if mid not in retiring:
                # Asked for under another spelling of its id: a row to keep must not be
                # retired.
                raise ValueError(f"memory {mid} is on neither side of the write")
            version = version_over(row)
            stated = {"tags": row.tags, "sensitivity": row.sensitivity}
            superseded.append(memory_change(row, version) | stated)
            return {**superseded_behind(superseded_by, when), **_note(row), "version": version}

        # `write_versions_by_ids` mirrors the status onto memory_embeddings, so the losing
        # side leaves search; the guards refuse the write when a reviewed head moved.
        written = await memory_repo.write_versions_by_ids(
            org,
            [*retire, *activate],
            _supersede,
            ch=ch,
            namespace=namespace,
            skip=skip,
            strong=True,
            exact=True,
            whole=True,
            guard_sha256=expected_sha256,
        )
        return superseded if written else None

    def _unchanged(row: memory_repo.MemoryRow) -> bool:
        expected = (expected_sha256 or {}).get(str(row.memory_id))
        return expected is not None and str(row.content_sha256 or "") != expected

    # The tombstone must reach memory_embeddings too, or the losing side of a
    # conflict keeps surfacing in search.
    tombstoned = await memory_repo.tombstone_cascade_by_ids(
        org,
        retire,
        when=when,
        update=_note,
        skip=(
            (lambda row: _unchanged(row) or skip(row))
            if expected_sha256 is not None and skip is not None
            else _unchanged
            if expected_sha256 is not None
            else skip
        ),
        guard_sha256=expected_sha256,
        ch=ch,
        namespace=namespace,
        beside={memory_id: keep for memory_id in activate},
        whole=True,
    )
    return tombstoned or None


async def mark_active_by_ids(
    org: str,
    memory_ids: list[str],
    *,
    namespace: str,
    ch: _CHClient | None = None,
) -> int:
    """Flip status='active' for the listed rows of `namespace`, and how many were written: a
    row deleted since it was listed is left. Empty short-circuits."""
    if not memory_ids:
        return 0
    import server.memory.store as memory_repo

    return await memory_repo.past_deletions(
        lambda: memory_repo.write_versions_by_ids(
            org,
            memory_ids,
            lambda _row: {"status": "active"},
            ch=ch,
            namespace=namespace,
            strong=True,  # a pass after a refused one reads the deletion that refused it
        )
    )


async def allowlist_list(
    org: str,
    namespace: str,
    *,
    limit: int = 100,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """Active (non-tombstoned) allowlist entries for one namespace. `bound` says the
    pair holds a content hash: it exempts only the texts it was allowed for. A
    confirmation that two definitions disagree exempts nothing and is not listed."""
    if pg.enabled():
        return await pg_conflict_allowlist.listed(org, namespace, int(limit))
    ch = ch or _default_client()
    return await ch.query_all(
        """
        SELECT memory_key_a, memory_key_b, allowed_at, allowed_by, reason,
               (content_sha256_a != '' OR content_sha256_b != '') AS bound
        FROM loom.conflict_allowlist FINAL
        WHERE org = {org:String} AND namespace = {ns:String}
          AND tombstoned_at IS NULL
          AND confirmed_sha256_a = '' AND confirmed_sha256_b = ''
        ORDER BY allowed_at DESC
        LIMIT {lim:UInt32}
        """,
        params={"org": org, "ns": namespace, "lim": int(limit)},
    )


async def allowlist_insert(
    rows: list[dict[str, Any]],
    *,
    ch: _CHClient | None = None,
) -> None:
    """Bulk insert allowlist rows. Caller canonicalizes the (key_a,
    key_b) pair to (min, max). Empty short-circuits. Under the Postgres authority, one
    upsert in one transaction."""
    if not rows:
        return
    if pg.enabled():
        await pg_conflict_allowlist.upsert(rows)
        return
    ch = ch or _default_client()
    await ch.insert(
        "loom.conflict_allowlist",
        rows,
        settings={"async_insert": 0, "wait_for_async_insert": 1},
    )


async def allowlist_pairs(
    org: str,
    namespace: str,
    pairs: list[tuple[str, str]],
    *,
    ch: _CHClient | None = None,
) -> dict[tuple[str, str], tuple[str, str]]:
    """The content hashes each live pair of `pairs` holds, by pair: ('', '') for an
    exception by key. Each pair is in canonical (min, max) order. No pair, no
    statement. Confirming a dispute creates no exception."""
    if not pairs:
        return {}
    if pg.enabled():
        rows = await pg_conflict_allowlist.pairs_of(org, namespace, pairs)
    else:
        with sequential_reads(), decision_reads():
            rows = await _allowlist_pairs_ch(org, namespace, pairs, ch)
    return {
        (r["memory_key_a"], r["memory_key_b"]): (r["content_sha256_a"], r["content_sha256_b"])
        for r in rows
    }


async def _allowlist_pairs_ch(
    org: str, namespace: str, pairs: list[tuple[str, str]], ch: _CHClient | None
) -> list[dict[str, Any]]:
    ch = ch or _default_client()
    return await query_all_sliced(
        ch,
        """
        SELECT memory_key_a, memory_key_b, content_sha256_a, content_sha256_b
        FROM loom.conflict_allowlist FINAL
        WHERE org = {org:String} AND namespace = {ns:String}
          AND tombstoned_at IS NULL
          AND confirmed_sha256_a = '' AND confirmed_sha256_b = ''
          AND (memory_key_a, memory_key_b) IN {pairs:Array(Tuple(String, String))}
        LIMIT {n:UInt32}
        """,
        {"org": org, "ns": namespace, "pairs": pairs, "n": len(pairs)},
        "pairs",
    )


async def pair_still_held(
    org: str,
    namespace: str,
    key_a: str,
    sha256_a: str,
    key_b: str,
    sha256_b: str,
    *,
    ch: _CHClient | None = None,
) -> bool:
    """Whether one writer identity's live rows under the two keys hold the two texts
    with these stored content hashes. A row stored without a content hash matches no
    text. Under Postgres the heads answer: loom.memory may trail an edit."""
    if pg.enabled():
        return await pg_memory.pair_still_held(org, namespace, key_a, sha256_a, key_b, sha256_b)
    ch = ch or _default_client()
    row = await ch.query_one(
        """
        SELECT 1 FROM loom.memory FINAL
        WHERE org = {org:String} AND namespace = {ns:String}
          AND memory_key IN ({a:String}, {b:String})
          AND tombstoned_at IS NULL AND status IN ('active', 'conflicted')
        GROUP BY agent, user_id, session_id
        HAVING countIf(memory_key = {a:String} AND content_sha256 = {sha_a:String}) > 0
           AND countIf(memory_key = {b:String} AND content_sha256 = {sha_b:String}) > 0
        LIMIT 1
        """,
        params={
            "org": org,
            "ns": namespace,
            "a": key_a,
            "b": key_b,
            "sha_a": sha256_a,
            "sha_b": sha256_b,
        },
    )
    return row is not None


async def allowlist_exists(
    org: str,
    namespace: str,
    key_a: str,
    key_b: str,
    *,
    ch: _CHClient | None = None,
) -> bool:
    """True iff a live ClickHouse allowlist row exists for (key_a, key_b). Caller passes
    canonical (min, max) order; this function trusts that. The ClickHouse authority's
    alone: under the Postgres authority `allowlist_remove` learns it from its delete."""
    ch = ch or _default_client()
    row = await ch.query_one(
        """
        SELECT 1 FROM loom.conflict_allowlist FINAL
        WHERE org = {org:String} AND namespace = {ns:String}
          AND memory_key_a = {a:String} AND memory_key_b = {b:String}
          AND tombstoned_at IS NULL
        LIMIT 1
        """,
        params={"org": org, "ns": namespace, "a": key_a, "b": key_b},
    )
    return row is not None


async def allowlist_remove(
    org: str,
    namespace: str,
    key_a: str,
    key_b: str,
    *,
    reason: str,
    removed_by: str,
    ch: _CHClient | None = None,
) -> bool:
    """Remove the live pair (key_a, key_b), passed in canonical (min, max) order; whether
    one was there. Under ClickHouse the row is tombstoned with `unallow:<reason>:<by>`
    appended to its reason; under the Postgres authority it is deleted, with no mutation
    and no note: no reader reads a removed pair."""
    if pg.enabled():
        return await pg_conflict_allowlist.remove(org, namespace, key_a, key_b)
    ch = ch or _default_client()
    # Checked first: the mutation does not say whether it matched a row.
    if not await allowlist_exists(org, namespace, key_a, key_b, ch=ch):
        return False
    await ch.execute(
        """
        ALTER TABLE loom.conflict_allowlist
        UPDATE tombstoned_at = {ts:DateTime},
               reason = concat(reason, ' | ', {note:String})
        WHERE org = {org:String} AND namespace = {ns:String}
          AND memory_key_a = {a:String} AND memory_key_b = {b:String}
        SETTINGS mutations_sync=2
        """,
        params={
            "org": org,
            "ns": namespace,
            "a": key_a,
            "b": key_b,
            "ts": naive_utc_now(),
            "note": f"unallow:{reason[:256]}:{removed_by[:128]}",
        },
    )
    return True


def allowlist_unstorable(org: str, namespace: str, key_a: str, key_b: str) -> bool:
    """Whether the allowlist cannot hold the pair: under the Postgres authority a key
    Postgres cannot index (`pg.unstorable_key`); ClickHouse holds any."""
    return pg.enabled() and pg_conflict_allowlist.unstorable_pair(org, namespace, key_a, key_b)


# The registry columns a write's conflict check reads.
_WRITE_COLUMNS = (
    "conflict_threshold",
    "duplicate_threshold",
    "default_conflict_policy",
    "captured_conflict_policy",
    "captured_conflict_confidence",
)


async def namespace_write_row(
    org: str, namespace: str, *, ch: _CHClient | None = None
) -> dict[str, Any]:
    """The namespace row's write-time conflict columns, `_WRITE_COLUMNS` ({} when the
    namespace has no row)."""
    if pg.enabled():
        return await pg_registry.row(org, namespace, _WRITE_COLUMNS) or {}
    ch = ch or _default_client()
    row = await ch.query_one(
        f"SELECT {', '.join(_WRITE_COLUMNS)} FROM loom.namespaces FINAL "
        "WHERE org = {org:String} AND namespace = {ns:String} LIMIT 1",
        params={"org": org, "ns": namespace},
    )
    return dict(row or {})


async def allowed_pair(
    org: str, namespace: str, memory_key: str, peer_key: str, *, ch: _CHClient | None = None
) -> tuple[str, str] | None:
    """Read just this pair while both keys are locked. Return hashes in caller order."""
    from server.memory.store.definition_exceptions import definition_exceptions

    if memory_key == peer_key:
        return None
    with sequential_reads(), decision_reads():
        rows = await definition_exceptions(org, namespace, sorted((memory_key, peer_key)), ch=ch)
    if not rows:
        return None
    row = rows[0]
    # Confirming a disagreement leaves the pair in dispute.
    if row["confirmed_sha256_a"] or row["confirmed_sha256_b"]:
        return None
    left, right = str(row["content_sha256_a"]), str(row["content_sha256_b"])
    return (left, right) if row["memory_key_a"] == memory_key else (right, left)


async def allowlisted_peers(
    org: str, namespace: str, memory_key: str, *, ch: _CHClient | None = None
) -> dict[str, tuple[str, str]]:
    """The keys a live allowlist pair joins to `memory_key`, each with the content
    hashes the pair holds: the one kept for `memory_key`, then the one kept for the
    peer. Both are '' on an exception by key. A confirmation that two definitions
    disagree exempts no write and is not read."""
    rows = await _allowlisted(org, namespace, [memory_key], ch)
    peers: dict[str, tuple[str, str]] = {}
    for r in rows:
        a, b = str(r["content_sha256_a"]), str(r["content_sha256_b"])
        if r["memory_key_a"] == memory_key:
            peers[r["memory_key_b"]] = (a, b)
        else:
            peers[r["memory_key_a"]] = (b, a)
    return peers


async def allowlisted_values(
    org: str, namespace: str, keys: list[str], *, ch: _CHClient | None = None
) -> set[tuple[str, str]]:
    """The sides of live exceptions, including one by key whose hash is empty.
    The other side can be outside the caller's batch."""
    rows = await _allowlisted(org, namespace, keys, ch)
    return {(r["memory_key_a"], r["content_sha256_a"]) for r in rows} | {
        (r["memory_key_b"], r["content_sha256_b"]) for r in rows
    }


async def _allowlisted(
    org: str, namespace: str, keys: list[str], ch: _CHClient | None
) -> list[dict[str, Any]]:
    if not keys:
        return []
    if pg.enabled():
        return await pg_conflict_allowlist.peers(org, namespace, keys)
    with sequential_reads(), decision_reads():
        return await query_all_sliced(
            ch or _default_client(),
            """
            SELECT memory_key_a, memory_key_b, content_sha256_a, content_sha256_b
            FROM loom.conflict_allowlist FINAL
            WHERE org = {org:String} AND namespace = {ns:String}
              AND tombstoned_at IS NULL
              AND confirmed_sha256_a = '' AND confirmed_sha256_b = ''
              AND (memory_key_a IN {keys:Array(String)} OR memory_key_b IN {keys:Array(String)})
            """,
            {"org": org, "ns": namespace, "keys": keys},
            "keys",
        )


def _flag(value: Any) -> int:
    if isinstance(value, str):
        return int(value.lower() in {"1", "true", "t"})
    return int(bool(value))


def _text_value(value: Any) -> str:
    if isinstance(value, str):
        return value
    if value is None:
        return ""
    return json.dumps(value, default=str)


def _predecessor_row(row: Mapping[str, Any]) -> dict[str, Any]:
    """A superseded head as the dict `_peer_of` reads, plus status and superseded_by."""
    out = dict(row)
    out["memory_id"] = str(out.get("memory_id") or "")
    out["superseded_by"] = str(out.get("superseded_by") or "")
    out["status"] = str(out.get("status") or "")
    out["value"] = _text_value(out.get("value"))
    out["pinned"] = _flag(out.get("pinned"))
    out["dist"] = 0.0
    return out


async def _pg_predecessors(
    org: str, namespace: str, successor_ids: list[str]
) -> list[dict[str, Any]]:
    """Superseded heads in Postgres whose `superseded_by` is one of `successor_ids`."""
    found = await pg.fetch(
        """
        SELECT namespace, agent, user_id, session_id, memory_key, memory_id::text AS memory_id, row
        FROM loom.memory_current
        WHERE org = $1 AND namespace = $2
          AND (row->>'tombstoned_at') IS NULL
          AND row->>'status' = 'superseded'
          AND row->>'superseded_by' = ANY($3::text[])
        LIMIT 8
        """,
        org,
        namespace,
        successor_ids,
    )
    rows: list[dict[str, Any]] = []
    for record in found:
        stored = record["row"]
        if isinstance(stored, str):
            stored = json.loads(stored)
        stored = stored or {}
        rows.append(
            _predecessor_row(
                {
                    "memory_id": record["memory_id"],
                    "memory_key": record["memory_key"],
                    "namespace": record["namespace"],
                    "agent": record["agent"],
                    "user_id": record["user_id"],
                    "session_id": record["session_id"],
                    "value": stored.get("value"),
                    "status": stored.get("status"),
                    "superseded_by": stored.get("superseded_by"),
                    "source_class": stored.get("source_class") or "",
                    "pinned": stored.get("pinned"),
                    "valid_at": stored.get("valid_at"),
                    "scope_tags": stored.get("tags") or [],
                }
            )
        )
    return rows


async def superseded_predecessors(
    org: str,
    namespace: str,
    successor_ids: list[str],
    *,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """Rows retired behind `successor_ids` in this namespace, at most 8.

    An undo reads these to restore the previous value of a subject. A read that
    decides that restore, so it is sequential and on the decision path.
    """
    ids = [str(i) for i in successor_ids if i]
    if not ids:
        return []
    if pg.enabled():
        with sequential_reads(), decision_reads():
            return await _pg_predecessors(org, namespace, ids)
    client = ch or _default_client()
    with sequential_reads(), decision_reads():
        found = await client.query_all(
            """
            SELECT memory_id, memory_key, value, namespace, agent, user_id, session_id,
                   status, superseded_by, source_class, pinned, valid_at
            FROM loom.memory FINAL
            WHERE org = {org:String} AND namespace = {ns:String}
              AND status = 'superseded'
              AND superseded_by IN {ids:Array(String)}
            LIMIT 8
            """,
            params={"org": org, "ns": namespace, "ids": ids},
        )
    return [_predecessor_row(row) for row in found]


def _like_needle(text: str) -> str:
    """`text` as a LIKE pattern that matches itself, not `%` or `_` in it."""
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


async def superseded_matching_value(
    org: str,
    namespace: str,
    value: str,
    *,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """The newest superseded rows in this namespace whose text contains `value`, at most 8.

    An undo that names the value and not the subject (`it is osaka again`) reads these
    instead of the history behind whichever neighbors embed nearest. The caller keeps
    the row whose value is actually that one.
    """
    needle = value.strip()
    if not needle:
        return []
    if pg.enabled():
        with sequential_reads(), decision_reads():
            return await _pg_matching_value(org, namespace, needle)
    client = ch or _default_client()
    with sequential_reads(), decision_reads():
        found = await client.query_all(
            """
            SELECT memory_id, memory_key, value, namespace, agent, user_id, session_id,
                   status, superseded_by, source_class, pinned, valid_at
            FROM loom.memory FINAL
            WHERE org = {org:String} AND namespace = {ns:String}
              AND status = 'superseded'
              AND positionCaseInsensitive(value, {needle:String}) > 0
            ORDER BY version DESC
            LIMIT 8
            """,
            params={"org": org, "ns": namespace, "needle": needle},
        )
    return [_predecessor_row(row) for row in found]


async def _pg_matching_value(org: str, namespace: str, needle: str) -> list[dict[str, Any]]:
    found = await pg.fetch(
        """
        SELECT namespace, agent, user_id, session_id, memory_key, memory_id::text AS memory_id, row
        FROM loom.memory_current
        WHERE org = $1 AND namespace = $2
          AND (row->>'tombstoned_at') IS NULL
          AND row->>'status' = 'superseded'
          AND row->>'value' ILIKE $3 ESCAPE '\\'
        ORDER BY version DESC
        LIMIT 8
        """,
        org,
        namespace,
        f"%{_like_needle(needle)}%",
    )
    return [_predecessor_row(_pg_head(record)) for record in found]


def _pg_head(record: Any) -> dict[str, Any]:
    stored = record["row"]
    if isinstance(stored, str):
        stored = json.loads(stored)
    stored = stored or {}
    return {
        "memory_id": record["memory_id"],
        "memory_key": record["memory_key"],
        "namespace": record["namespace"],
        "agent": record["agent"],
        "user_id": record["user_id"],
        "session_id": record["session_id"],
        "value": stored.get("value"),
        "status": stored.get("status"),
        "superseded_by": stored.get("superseded_by"),
        "source_class": stored.get("source_class") or "",
        "pinned": stored.get("pinned"),
        "valid_at": stored.get("valid_at"),
        "scope_tags": stored.get("tags") or [],
    }


async def memory_head(
    org: str, namespace: str, memory_id: str, *, ch: _CHClient | None = None
) -> dict[str, Any] | None:
    """The head of `memory_id` in this namespace, including one already superseded."""
    if not memory_id:
        return None
    if pg.enabled():
        with sequential_reads(), decision_reads():
            found = await pg.fetch(
                """
                SELECT namespace, agent, user_id, session_id, memory_key,
                       memory_id::text AS memory_id, row
                FROM loom.memory_current
                WHERE org = $1 AND namespace = $2 AND memory_id = $3::uuid
                  AND (row->>'tombstoned_at') IS NULL
                LIMIT 1
                """,
                org,
                namespace,
                memory_id,
            )
        return _predecessor_row(_pg_head(found[0])) if found else None
    client = ch or _default_client()
    with sequential_reads(), decision_reads():
        found = await client.query_all(
            """
            SELECT memory_id, memory_key, value, namespace, agent, user_id, session_id,
                   status, superseded_by, source_class, pinned, valid_at, tombstoned_at
            FROM loom.memory FINAL
            WHERE org = {org:String} AND namespace = {ns:String}
              AND memory_id = {mid:String}
            LIMIT 1
            """,
            params={"org": org, "ns": namespace, "mid": memory_id},
        )
    return _predecessor_row(found[0]) if found else None
