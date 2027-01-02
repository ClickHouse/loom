"""Reads of loom.memory heads: point lookups by key and by id, bulk reads by
key, the namespace list and count, the change watermark and the
entity-overlap neighbours. Outputs are `MemoryRow`s or plain row dicts.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Awaitable, Callable, Collection, Iterable, Mapping, Sequence
from datetime import datetime
from itertools import groupby
from operator import itemgetter
from types import MappingProxyType
from typing import Any, Final, NamedTuple
from uuid import UUID

from clickhouse_connect.driver.external import ExternalData

from server.core import audit_label, ch_params, label_scope, pg, request_work, usage_counters
from server.core.ch import decision_reads, query_step_tag, sequential_reads_active
from server.core.ch_params import chunks
from server.core.datetimes import as_aware_utc, naive_utc_now
from server.core.final_reads import keys_holding
from server.core.hashing import hash_text, served_content_sha256
from server.core.ifc import UNTRUSTED_CLASSES
from server.core.label_scope import LabelScope
from server.core.naming import (
    ANONYMOUS_IDS,
    SHADOW_SUFFIX,
    is_shadow,
    key_names,
    named,
    shadow_of,
    target_of,
)
from server.core.per_item_scope import OwnKept
from server.core.repo_base import _CHClient, _default_client, _Reads, query_all_sliced
from server.core.retention_stamps import STAMP_COLUMNS
from server.core.tag_sql import TagFilter, tag_where
from server.identity.domain.read_scope import (
    WHOLE_NAMESPACE,
    ReadFilters,
    scope_and,
    scope_where,
)
from server.memory.domain import fact_scope, memory_stage, record_kinds
from server.memory.domain.capture_review import SIBLING_SUFFIX
from server.memory.domain.decision_filters import DecisionFilter, filter_sql, people_tag_where
from server.memory.domain.delete_marks import (
    DELETE_VERSION_TRACE,
    TRACE_BODY_SQL,
    WITHDRAW_VERSION_TRACE,
)
from server.memory.domain.excerpt import build_excerpt
from server.memory.domain.expire_reasons import (
    ANONYMIZED_REASON,
    MOVED_TO_TEAM,
    SWEEP_REASON_PREFIX,
)
from server.memory.domain.fact_scope import ServeLine
from server.memory.domain.identity_columns import IdentityColumn
from server.memory.domain.labels import SUPERSEDED_TRACE
from server.memory.domain.link_rows import TIE_TO_TOMBSTONE
from server.memory.domain.lock import locked_predicate
from server.memory.domain.memory_types import NON_SEARCHABLE_TYPES
from server.memory.domain.provenance import SOURCE_CLASSES
from server.memory.domain.search_sql import user_session_bounds
from server.memory.domain.search_types import KeyRowsPastCeiling
from server.memory.domain.session_memory import Head
from server.memory.domain.temporal_sql import (
    LIVE_STATUSES,
    SERVED_STATUSES,
    served_status_sql,
    served_statuses,
)
from server.memory.domain.transcript_rows import TRANSCRIPT_ROW_SQL
from server.memory.domain.upstream import claim_text
from server.memory.store import pg_memory
from server.memory.store.instructions import REF_STATE_KEYS_SQL
from server.memory.store.relocate import fetch_located
from server.memory.store.rows import (
    LIVE_HEADS_IDS_MAX,
    EndHead,
    Identity,
    IdentityKey,
    IdHead,
    KeyInNamespace,
    MemoryRow,
    _hydrate,
    as_uuid,
    identity_key,
    parse_memory_value,
)
from server.memory.store.sql import (
    _IDENTITY_KEY_TUPLE,
    _MEMORY_FINAL_PROJECTION,
    _SEQUENTIAL,
    INDEX_SET_CAP,
    PROCEDURE_GUIDANCE_FIELDS,
    SERVED_VALUE,
    _is_full_row,
    attested_sql,
    own_kept_read,
    own_kept_sql,
    read_your_writes_enabled,
    user_sql,
)
from server.observability import degradations

# A row a read serves: undeleted, and `active` or `conflicted`.
SERVED_ROWS = f"tombstoned_at IS NULL AND {served_status_sql()}"

# A row inside its time, as memory.search's fact leg reads it (`search.sql._live_window_where`):
# not past its expiry (a TTL the sweep has not applied yet), even with `on_expire = 'demote'`,
# nor its stated validity. `_KIND_HEADS_SQL` differs: it serves a kind's demoted head past expiry.
CURRENT_ROWS = (
    "(expires_at IS NULL OR expires_at > now()) AND (valid_to IS NULL OR valid_to > now())"
)

# The order a read under the wildcard agent picks a key's row by (`get_by_key`,
# `get_many_by_keys`; Postgres: `pg_memory.WILDCARD_KEY_ORDER`): a served row before
# any other, then the newest.
WILDCARD_KEY_ORDER = f"({SERVED_ROWS}) DESC, version DESC, created_at DESC"
# Before `WILDCARD_KEY_ORDER` in a read that takes the caller's kept rows beside the user
# it names (`user_sql`): that user's own row of a key answers first.
_USER_FIRST = "user_id = {uid:String} DESC, "

# The key columns a bulk read locates its heads by before fetching the rows
# without FINAL.
_LOCATE_COLUMNS = "memory_id, version, agent, user_id, session_id, memory_key"


# The strong bulk read's fetch — the whole row by its exact (memory_id,
# version), without FINAL, for a caller that writes from it. The namespace names alone
# (`/*key*/`): the versions passed the whole condition when they were located, and a
# fetch without FINAL holds no resolved version to test.
_BULK_FETCH_WHOLE_SQL = (
    _MEMORY_FINAL_PROJECTION.replace("FROM loom.memory FINAL", "FROM loom.memory")
    + """
        WHERE org = {org:String}
          AND /*key*/
          AND (memory_id, version) IN {pairs:Array(Tuple(UUID, UInt64))}
        LIMIT 1 BY memory_id, version"""
)


def _reads_a_miss_again() -> bool:
    """A miss is read again with sequential consistency, unless the read already had it:
    inside a `sequential_reads()` scope every statement carries the setting, so the second
    read would be the same statement."""
    return read_your_writes_enabled() and not sequential_reads_active()


async def _point_lookup(
    ch: _CHClient, sql: str, params: dict[str, Any], *, fresh: bool, strong: bool = False
) -> dict[str, Any] | None:
    """One point lookup; on a miss, one more with sequential consistency when
    `fresh` says the row may have been written moments ago and the first read did
    not already have it (`_reads_a_miss_again`).

    `strong` reads with sequential consistency FIRST. A miss is not the only
    way a lagging replica lies: a row that was just re-versioned can come
    back as its previous version — a hit, so the fresh-on-miss retry never
    fires. A read-modify-write that trusts that hit re-applies work already
    folded into the newer version, and the content-hash precondition that
    should catch it is checked with the same lagging read and passes. Pay
    the metadata round-trip where the answer feeds a write."""
    if strong and read_your_writes_enabled():
        return await ch.query_one(sql.rstrip() + "\n        " + _SEQUENTIAL + "\n", params=params)
    row = await ch.query_one(sql, params=params)
    if row is None and fresh and _reads_a_miss_again():
        row = await ch.query_one(sql.rstrip() + "\n        " + _SEQUENTIAL + "\n", params=params)
    return row


async def get_by_key(
    identity: Identity,
    memory_key: str,
    *,
    scope: ReadFilters,
    ch: _CHClient | None = None,
    include_tombstoned: bool = False,
    fresh: bool = False,
    strong: bool = False,
    include_expired: bool = True,
    own_kept: OwnKept | None = None,
    own_kept_only: bool = False,
) -> MemoryRow | None:
    """Return the active memory at this identity + key, or None.

    Under the wildcard agent several agents may hold the key: a live served row
    (`active`, `conflicted`) answers before a retired, proposed, duplicate or deleted
    one, the newest first within each, so an op that names a key and no agent acts on
    the row a read serves, not on a namesake a resolve retired after it. The key is read
    over the namespace and the shadow rows the request may read, picked in the same order.

    `include_expired=False` hides a row whose `expires_at` has passed, the
    way search does; the default keeps expired rows visible because most
    callers are write paths that must carry the row's columns
    forward (set, touch, lock, delete) or decide about its expiry
    (update_by_id's EXPIRED).

    FINAL because loom.memory is ReplacingMergeTree(version).

    `include_tombstoned=True` keeps tombstoned rows so callers
    (memory.restore) can rebuild a full version row via
    build_memory_version_row.

    `scope`: the request's read scope (`identity.domain.read_scope`); a
    write path that reads the row it replaces passes `WHOLE_NAMESPACE`.

    `own_kept`: the caller's own kept rows of the namespace's derived shadow, read under
    any user beside the identity's (`user_sql`), for an automatic read of the key, or an
    earlier store read of it (`per_item_scope._reads_back_own_saves`). With
    `own_kept_only` the read takes those rows alone (`own_kept_sql`), under the agent and
    session it reads: the caller's own kept row of the key, whatever row the identity's
    user holds; None where the request reads no kept row (`own_kept_read`).

    A head the request's label scope leaves out reads as None, and the read holds the
    request's store figures back by its scope (`request_work.withhold_store_parts_under`).
    A write that goes above the key's head, or refuses or scrubs by it, calls
    `get_by_key_for_write`.
    The head served is noted for the request's audit rows that name it
    (`audit_label.note`).
    """
    row = await _get_by_key(
        identity,
        memory_key,
        for_write=False,
        scope=scope,
        ch=ch,
        include_tombstoned=include_tombstoned,
        fresh=fresh,
        strong=strong,
        include_expired=include_expired,
        own_kept=own_kept,
        own_kept_only=own_kept_only,
    )
    if row is not None:
        audit_label.note(row)
    return row


async def get_by_key_for_write(
    identity: Identity,
    memory_key: str,
    *,
    scope: ReadFilters = WHOLE_NAMESPACE,
    ch: _CHClient | None = None,
    include_tombstoned: bool = False,
    fresh: bool = False,
    strong: bool = False,
) -> MemoryRow | None:
    """The head `get_by_key` reads inside `scope`, none left out by the request's label
    scope: a write that goes above the key's head (`memory.set`), or whose refusals guard
    live data (a redaction's live version and lock, the key a summary may take), must see
    the head whatever its caller may read, so it keeps the head's memory_id and label
    columns and answers to its lock and pin. What it reads, and what the write does next,
    follow a head its caller may not be served, so in an org that may hold one the request
    holds its store figures back (`request_work.withhold_store_parts_in`). A read that
    serves the row calls `get_by_key`."""
    return await _get_by_key(
        identity,
        memory_key,
        for_write=True,
        scope=scope,
        ch=ch,
        include_tombstoned=include_tombstoned,
        fresh=fresh,
        strong=strong,
    )


async def get_shared_by_key(
    org: str,
    namespace: str,
    memory_key: str,
    principals: Collection[str],
    *,
    agent: str = "*",
    ch: _CHClient | None = None,
) -> MemoryRow | None:
    """A live row of `memory_key` whose reader list names one of `principals`, under
    another user than the caller's own lookup. None when `principals` is empty."""
    if not principals:
        return None
    ch = ch or _default_client()
    params: dict[str, Any] = {
        "org": org,
        "ns": namespace,
        "key": memory_key,
        "reader_ids": list(principals),
    }
    agent_sql = ""
    if agent not in ("", "*", "-"):
        agent_sql = " AND agent = {agent:String}"
        params["agent"] = agent
    row = await ch.query_one(
        f"""{_MEMORY_FINAL_PROJECTION}
        WHERE org = {{org:String}} AND namespace = {{ns:String}}
          AND memory_key = {{key:String}} AND tombstoned_at IS NULL
          AND hasAny(readers, {{reader_ids:Array(String)}})
          {agent_sql}
        LIMIT 1
        """,
        params=params,
    )
    return _hydrate(row) if row else None


async def _get_by_key(
    identity: Identity,
    memory_key: str,
    *,
    for_write: bool,
    scope: ReadFilters,
    ch: _CHClient | None,
    include_tombstoned: bool,
    fresh: bool,
    strong: bool,
    include_expired: bool = True,
    own_kept: OwnKept | None = None,
    own_kept_only: bool = False,
) -> MemoryRow | None:
    """`get_by_key`'s read; `for_write` leaves out no row (`get_by_key_for_write`)."""
    ch = ch or _default_client()
    if for_write:
        label = label_scope.every_row(identity.namespace)
        await request_work.withhold_store_parts_in(identity.org)
    else:
        label = await label_scope.scope(identity.org, [identity.namespace])
        await request_work.withhold_store_parts_under(identity.org, label)
    if pg.enabled():
        head = await pg_memory.head_by_key(
            (
                identity.org,
                identity.namespace,
                identity.agent,
                identity.user_id,
                identity.session_id,
                memory_key,
            ),
            scope=scope,
            for_write=for_write,
            include_tombstoned=include_tombstoned,
            include_expired=include_expired,
            own_kept=own_kept,
            own_kept_only=own_kept_only,
        )
        if head is None:
            return None
        return _hydrate(head)
    tomb_clause = "" if include_tombstoned else " AND tombstoned_at IS NULL"
    if not include_expired:
        tomb_clause += " AND (expires_at IS NULL OR expires_at > now())"
    params: dict[str, Any] = {
        "org": identity.org,
        "agent": identity.agent,
        "uid": identity.user_id,
        "sid": identity.session_id,
        "key": memory_key,
    }
    # A user the read names takes the caller's kept rows beside it (`user_sql`), after the
    # merge, its own row first; '-' and '*' under the wildcard agent read every user's
    # already, and a read of no label set of the shadow reads no kept row
    # (`own_kept_read`). `own_kept_only` reads the kept rows alone, under any user.
    users = first = ""
    own_kept = own_kept_read(own_kept, label, identity.namespace)
    if own_kept_only:
        if own_kept is None:
            return None
        users = " AND " + own_kept_sql(identity.namespace, own_kept, params)
    elif own_kept is not None and (identity.agent != "*" or named(identity.user_id, wildcard=True)):
        users = " AND " + user_sql(identity.user_id, identity.namespace, own_kept, params)
        first = _USER_FIRST
    # With the kept rows, the user axis is read in WHERE, after the merge.
    user_in_where = bool(users)
    # Wildcard agent ⇒ the key under any agent: a served row first, then the most
    # recently written (`WILDCARD_KEY_ORDER`). A named user or session still filters,
    # as `get_many_by_keys` reads them; '-' and '*' open the axis.
    if identity.agent == "*":
        identity_clause = "".join(
            f" AND {column} = {{{param}:String}}"
            for column, param, value in (
                ("user_id", "uid", identity.user_id),
                ("session_id", "sid", identity.session_id),
            )
            if named(value, wildcard=True) and not (user_in_where and column == "user_id")
        )
        order_clause = f"ORDER BY {first}{WILDCARD_KEY_ORDER}"
    else:
        user = "" if user_in_where else " AND user_id = {uid:String}"
        identity_clause = f"AND agent = {{agent:String}}{user} AND session_id = {{sid:String}}"
        # A key may hold a head under the namespace and one under a shadow it reads: one
        # is picked as the wildcard read picks it, and as the Postgres authority does.
        shadowed = label_scope.reads_shadows(label, [identity.namespace], table="loom.memory")
        order_clause = f"ORDER BY {first}{WILDCARD_KEY_ORDER}" if shadowed else ""
    identity_clause += scope_and(scope, params)
    # The sort key goes in PREWHERE, applied per
    # part before the FINAL merge, so only the granules that hold the key
    # read their remaining ~60 columns. Sort-key columns are identical across
    # a row's versions, so the filter cannot drop a newer version or
    # resurrect an older one: the namespace names alone go there. The label
    # condition, `tombstoned_at` and `expires_at` are not key columns and
    # stay in WHERE, after the merge, so a hidden head hides its key. The
    # granules read then hold a row the condition leaves out, which is why the
    # read held the store figures back by its scope above.
    # A point read's cost is the value column of the granule that holds the
    # row, whatever the statement shape (the same row read with or without
    # FINAL, located first or not, costs one granule); the table's granule is
    # small. One statement.
    row = await _point_lookup(
        ch,
        f"""{_MEMORY_FINAL_PROJECTION}
        PREWHERE org = {{org:String}}
          AND {label_scope.key_sql(label, params, table="loom.memory")}
          AND memory_key = {{key:String}}
          {identity_clause}
        WHERE {label_scope.namespaces_sql(label, params, table="loom.memory")}{users}{tomb_clause}
        {order_clause}
        LIMIT 1
        """,
        params,
        fresh=fresh,
        strong=strong,
    )
    if row is None:
        return None
    return _hydrate(row)


async def live_heads_of_key(
    identity: Identity,
    memory_key: str,
    *,
    scope: ReadFilters,
    strong: bool,
    include_tombstoned: bool = False,
    own_actor: str = "",
    ch: _CHClient | None = None,
) -> list[MemoryRow]:
    """The key's live head under its target and under the target's derived shadow, each
    the one `get_by_key` would read under that name (an expired one included), whatever
    the request's label scope admits: the pair a keyed write supersedes across both names
    (`server.memory.domain.labels.pair_of` splits it). The caller serves, compares and
    counts only the head the scope admits. Under the wildcard agent a name holds a head
    per identity, and the one taken there is a live head before a deleted one, then one the
    scope admits (with `own_actor`, a write's writer, its own shadow heads too) before any
    other, then as `get_by_key` orders them, so a head the caller cannot read never hides
    one it can. `strong`: read with sequential consistency, as a write's read of the head it
    replaces is. `include_tombstoned`: a name's deleted head too, which a write goes above.
    Under the Postgres authority, from the authority, which orders a name's heads by the
    scope, then as `get_by_key` does: there a deleted head can come before a live proposal.
    What it reads, and what the write does next (it supersedes a version under the other
    name, and is refused over a protected one), follow a head its caller may not be served,
    so in an org that may hold one the request holds its store figures back
    (`request_work.withhold_store_parts_in`)."""
    await request_work.withhold_store_parts_in(identity.org)
    target = target_of(identity.namespace)
    if pg.enabled():
        heads = await pg_memory.live_heads_of_key(
            (
                identity.org,
                target,
                identity.agent,
                identity.user_id,
                identity.session_id,
                memory_key,
            ),
            scope=scope,
            include_tombstoned=include_tombstoned,
            own_actor=own_actor,
        )
        return [_hydrate(h) for h in heads]
    ch = ch or _default_client()
    params: dict[str, Any] = {
        "org": identity.org,
        "names": key_names(target),
        "key": memory_key,
    }
    axes = [
        ("agent", "agent", identity.agent),
        ("user_id", "uid", identity.user_id),
        ("session_id", "sid", identity.session_id),
    ]
    if identity.agent == "*":
        # A named user or session still filters; '-' and '*' open the axis.
        axes = [axis for axis in axes[1:] if named(axis[2], wildcard=True)]
        label = await label_scope.scope(identity.org, [target])
        admitted = label_scope.namespaces_sql(
            label, params, own_actor=own_actor, table="loom.memory"
        )
        order = f"(tombstoned_at IS NULL) DESC, {admitted} DESC, {WILDCARD_KEY_ORDER}"
    else:
        order = "version DESC"
    identity_clause = "".join(f" AND {column} = {{{param}:String}}" for column, param, _ in axes)
    params.update({param: value for _, param, value in axes})
    identity_clause += scope_and(scope, params)
    live = "" if include_tombstoned else "WHERE tombstoned_at IS NULL"
    # The newest head under each name, as `get_by_key` picks one under one name.
    sql = f"""{_MEMORY_FINAL_PROJECTION}
        PREWHERE org = {{org:String}}
          AND namespace IN {{names:Array(String)}}
          AND memory_key = {{key:String}}
          {identity_clause}
        {live}
        ORDER BY namespace, {order}
        LIMIT 1 BY namespace
        """
    if strong and read_your_writes_enabled():
        sql = sql.rstrip() + "\n        " + _SEQUENTIAL + "\n"
    return [_hydrate(r) for r in await ch.query_all(sql, params=params)]


# How a read by id that serves no deleted row picks among the rows a namespace and its
# derived shadow hold for an id, one a key (`_row_by_id`), as an order: undeleted, then
# newer, then the namespace's own, whose name sorts first.
_PICKED_FIRST = "deleted, max(version) DESC, namespace"

# What the two reads of each id's newest version share after their columns: the ids' rows
# under the namespace names, one group a key, the groups the label condition keeps in
# that order, cut to the first an id.
_NEWEST_BY_IDS_TAIL = (
    """
        FROM loom.memory
        PREWHERE org = {org:String} AND /*key*/
        WHERE memory_id IN {ids:Array(UUID)}/*scope*/
        GROUP BY namespace, agent, user_id, session_id, memory_key, memory_id
        HAVING /*label*/
        ORDER BY """
    + _PICKED_FIRST
    + """
        LIMIT 1 BY memory_id
        SETTINGS select_sequential_consistency = 1
        """
)

# Each id's newest version under each key that holds it, without FINAL: memory_id is
# found by its bloom-filter skip index, which FINAL re-expands to every granule of the
# key range. Judged per key, as `_live_heads_sql` judges: a namespace restored into
# itself under another agent holds an id under two keys, and one deleted leaves the other
# live. The namespace names (`/*key*/`) prune before the versions are resolved; the label
# condition (`/*label*/`) is tested after, on the newest version's label columns while it
# reads them. Of the entries the condition keeps for an id, the first in that order
# answers (`_PICKED_FIRST`).
_STATUSES_SQL = (
    """
        SELECT toString(memory_id) AS id,
               argMax(status, version) AS status,
               argMax(superseded_by, version) AS superseded_by,
               -- argMax skips NULLs: take it over the flag, or a restored row reads deleted.
               argMax(tombstoned_at IS NOT NULL, version) AS deleted,
               argMax(ifNull(expires_at <= now(), 0), version)
                   AS expired/*newest_label*//*newest_writer*/"""
    + _NEWEST_BY_IDS_TAIL
)


def _newest_by_ids_sql(
    sql: str, label: LabelScope, scope: ReadFilters, params: dict[str, Any]
) -> str:
    """`sql`, a read of each id's newest version, with its namespace names, read scope,
    label condition and the label columns and writer it tests bound in `params`
    (`label_scope.fill`), and no requested version: a read by id other than
    `memory.get_by_id` answers one as missing."""
    unrequested = label_scope.without_requested(label)
    sql = label_scope.fill(sql, unrequested, params, table="loom.memory")
    return sql.replace("/*scope*/", scope_and(scope, params))


async def statuses_by_ids(
    org: str, namespace: str, ids: list[str], *, scope: ReadFilters, ch: _CHClient | None = None
) -> list[dict[str, Any]]:
    """[{memory_id, status, superseded_by, expired}] for the ids among `ids` the namespace
    holds inside `scope`, one entry an id, read strongly; a tombstoned row's status is
    `deleted`, a row past its expiry the sweep has not reached is `expired`, and an id
    whose newest version under every key the request's label scope leaves out is absent.
    An id held under more than one key, of the namespace, of its derived shadow or of
    both, answers with the row a read by id that serves no deleted row picks among them:
    an undeleted one, then the newer, at one version the namespace's own. An id whose row
    a write of the same key replaced under another id (a write over a deleted key, a
    restore over a key, two first writes of a key racing each mint one) answers with its
    own last version, where a read by id answers found=false, until a merge replaces that
    version: the statement reads the rows of the ids alone, and a merge replaces a key's
    older row only inside one partition, a month of `created_at` where the table keeps its
    partition key (a database created under the Postgres authority has none)."""
    ch = ch or _default_client()
    params: dict[str, Any] = {"org": org, "ids": ids}
    label = await label_scope.scope(org, [namespace])
    await request_work.withhold_store_parts_under(org, label)
    sql = _newest_by_ids_sql(_STATUSES_SQL, label, scope, params)
    return [
        {
            "memory_id": str(r["id"]),
            "status": "deleted" if r["deleted"] else str(r["status"]),
            "superseded_by": str(r["superseded_by"] or ""),
            "expired": bool(r["expired"] and not r["deleted"]),
        }
        for r in await query_all_sliced(ch, sql, params, "ids")
    ]


# `_STATUSES_SQL`'s read for the newest version alone: the same groups in the same
# order (`_PICKED_FIRST`), cut to the same one entry an id. `expired` is a row past
# its expiry, which a read by id serves to nobody.
_LIVE_VERSIONS_SQL = (
    """
        SELECT toString(memory_id) AS id,
               max(version) AS newest,
               argMax(tombstoned_at IS NOT NULL, version) AS deleted,
               argMax(ifNull(expires_at <= now(), 0), version)
                   AS expired/*newest_label*//*newest_writer*/"""
    + _NEWEST_BY_IDS_TAIL
)


async def versions_by_ids(
    org: str, namespace: str, ids: list[str], *, scope: ReadFilters, ch: _CHClient | None = None
) -> dict[str, int]:
    """The newest version of each id among `ids` whose row the namespace holds live inside
    `scope`, read strongly: a tombstoned id, one outside the scope or the request's label
    scope and a row past its expiry are absent, as a read by id finds none of them. Each
    mode reads the store `get_by_id` reads, so a version compares with one read by id. An
    id held under more than one key, of the namespace, of its derived shadow or of both,
    answers with the row that read picks: the newest undeleted one, at one version the
    namespace's own. An id whose row a write of the same key replaced under another id is
    absent under the Postgres authority, which reads a key's head alone, and under the
    ClickHouse authority answers with its own last version until a merge replaces it
    (`statuses_by_ids`)."""
    label = await label_scope.scope(org, [namespace])
    await request_work.withhold_store_parts_under(org, label)
    if pg.enabled():
        return await pg_memory.live_versions_by_ids(org, namespace, ids, scope=scope)
    ch = ch or _default_client()
    params: dict[str, Any] = {"org": org, "ids": ids}
    sql = _newest_by_ids_sql(_LIVE_VERSIONS_SQL, label, scope, params)
    # One row an id, the entry the statement picks (`_PICKED_FIRST`): a deleted one
    # where the id has no undeleted entry, an expired one where a read by id picks an
    # expired row. Either leaves the id out, with no other entry to answer for it.
    return {
        str(r["id"]): int(r["newest"])
        for r in await query_all_sliced(ch, sql, params, "ids")
        if not (r["deleted"] or r["expired"])
    }


# The rows a memory was derived from: the `derived_from` links under its key that name
# it. A tombstoned link counts too: a source an erasure removed is a source not known.
# Read-your-writes, as the history below: the row may have been written a moment ago.
_DERIVED_LINKS_SQL = """
        SELECT toString(evidence_id) AS source_id
        FROM loom.memory_belief_sources
        WHERE org = {org:String} AND namespace = {ns:String} AND memory_key = {key:String}
        GROUP BY evidence_id
        HAVING argMax(memory_id, created_at) = {mid:UUID}
           AND argMax(support_type, created_at) = 'derived_from'
        ORDER BY evidence_id
        LIMIT {limit:UInt32}
        SETTINGS select_sequential_consistency = 1
        """

# Every class each id's versions held, from the history: a merged-away source is
# tombstoned, and a row rewritten as `derived` held another class before. `AS id`, not
# `AS memory_id`: a same-name alias shadows the column the filter reads.
_VERSION_CLASSES_SQL = """
        SELECT toString(memory_id) AS id,
               argMax(memory_key, version) AS key,
               source_class
        FROM loom.memory_versions
        PREWHERE org = {org:String} AND namespace = {ns:String}
        WHERE memory_id IN {ids:Array(UUID)}
        GROUP BY memory_id, source_class
        ORDER BY id, source_class
        LIMIT {cap:UInt32}
        SETTINGS select_sequential_consistency = 1
        """
# The classes one id's versions can hold: more than the six there are.
_CLASSES_PER_ID = 8  # not a setting: the bound of the statement above


async def derived_sources(
    org: str,
    namespace: str,
    memory_id: str,
    memory_key: str,
    *,
    limit: int,
    ch: _CHClient | None = None,
) -> list[dict[str, str]]:
    """What a `derived` row was derived from, as [{memory_id, memory_key, source_class}]:
    one entry per class each of its `derived_from` rows ever held, and per class its own
    versions held (under its own id). A linked row the history does not hold comes with
    an empty class; the derived row itself comes with the classes the history shows,
    none while its first version is not there yet. At most `limit` linked rows are
    read."""
    ch = ch or _default_client()
    scope: dict[str, Any] = {"org": org, "ns": namespace}
    links = await ch.query_all(
        _DERIVED_LINKS_SQL, params=scope | {"key": memory_key, "mid": memory_id, "limit": limit}
    )
    ids = [memory_id, *(str(r["source_id"]) for r in links)]
    rows = await ch.query_all(
        _VERSION_CLASSES_SQL, params=scope | {"ids": ids, "cap": len(ids) * _CLASSES_PER_ID}
    )
    out = [
        {
            "memory_id": str(r["id"]),
            "memory_key": str(r["key"]),
            "source_class": str(r["source_class"] or ""),
        }
        for r in rows
    ]
    held = {r["memory_id"] for r in out}
    out += [
        {"memory_id": mid, "memory_key": "", "source_class": ""}
        for mid in ids
        if mid != memory_id and mid not in held
    ]
    return out


def _live_heads_sql(label: LabelScope, params: dict[str, Any], own_actor: str = "") -> str:
    """One row for each key whose newest row carries one of the ids, in `label`'s names
    (`key_sql`), or in every namespace of the org for an org-wide `label`, each with the
    newest version's label columns while `label`'s condition reads them: an org-wide
    scope reads them while it leaves out rows of some namespace, and each head is then
    judged by its own namespace's scope (`_readable`). With `own_actor`, a write's writer,
    the names are every target's shadow too, and each head carries its label columns and
    its writer, which the own-writer clause tests (`label_scope.admits`); a scope with
    sets read on the reader's own rows (`LabelScope.own_only`) has each head carry its
    writer too, which that term tests, and one with requested rows (`LabelScope.requested`)
    its content hash, which with its id and label set names the version a request admits.

    Judged per key: a namespace restored into itself under another agent holds an id
    under two keys, one deleted leaves the other live, and a restore over a key replaces
    its id without a delete. An alias named as its column would shadow the column the
    expression reads, and argMax skips a null argument, so the nullable time is read
    through a tuple; the label columns, the writer and the content hash keep their names,
    since no other expression reads them. The answer is bounded by the ids asked and the
    keys that hold them."""
    names = (
        ""
        if label.targets is None
        else " AND " + label_scope.key_sql(label, params, own_actor=own_actor, table="loom.memory")
    )
    columns = ""
    if label.reads_labels or own_actor:
        # A capped shadow's head is judged by its entries too (`label_scope.admits`).
        entries = "argMax(input_namespaces, version) AS input_namespaces"
        columns = f", {label_scope.newest_label()}, {entries}"
    if own_actor or label.own_only:
        columns += f", {label_scope.NEWEST_WRITER}"
    if label.requested:
        columns += ", argMax(content_sha256, version) AS content_sha256"
    return f"""
        SELECT namespace,
               toString(argMax(memory_id, version)) AS id,
               argMax(tuple(tombstoned_at), version).1 AS deleted_at,
               toString(argMax(status, version)) AS head_status,
               argMax(redacted_at IS NOT NULL, version) AS redacted{columns}
        FROM loom.memory
        WHERE org = {{org:String}}
          AND (namespace, agent, user_id, session_id, memory_key) IN (
              SELECT namespace, agent, user_id, session_id, memory_key FROM loom.memory
              WHERE org = {{org:String}} AND memory_id IN {{ids:Array(UUID)}}{names})
        GROUP BY namespace, agent, user_id, session_id, memory_key
        HAVING argMax(memory_id, version) IN {{ids:Array(UUID)}}
        ORDER BY namespace, id
        """


async def live_heads(
    org: str,
    ids: Sequence[str],
    namespaces: Sequence[str] | None = None,
    *,
    strong: bool,
    ch: _CHClient | None = None,
    own_actor: str = "",
    label: LabelScope | None = None,
) -> list[IdHead]:
    """The head of each key of `org` whose newest row carries one of `ids`, deleted,
    rejected and redacted heads included: a namespace that holds an id under two keys
    answers two. An id that is no UUID holds no head. `strong`: read with sequential
    consistency. More than `LIVE_HEADS_IDS_MAX` ids is a ValueError.

    A head the request's label scope leaves out is absent, unless `own_actor`, a write's
    writer, wrote it in a derived shadow (`label_scope.OWN_ACTOR_COLUMNS`):
    - `namespaces` given: the heads in these and their readable shadows, the same names
      under either authority, judged by the request's scope of them, or by `label`, a
      scope of them no wider than the request's, when given; an empty list reads none. On
      ClickHouse the namespaces go a form field a statement, and each head is judged
      after its version is resolved (`label_scope.admits`); Postgres binds the scope in
      its statement (`label_scope.pg_namespaces`), and its heads carry no label column.
    - None: the heads of every namespace of `org` under the request's org-wide scope.
      While that scope leaves rows out, the heads carry their label columns and each is
      judged by its own namespace's scope (`_readable`). An org-wide read serves no shadow
      row, so an id held in a shadow is read again under its target's names
      (`_org_wide`).

    What the statements read follows rows the caller may not be served. An org-wide read
    takes every namespace's heads of the ids, a shadow's and those of a namespace the
    caller cannot reach too, and builds the label scope of each namespace found holding
    one, so its caller runs it apart from the request and passes the request's org-wide
    scope, built before, as `label` (`id_namespace.apart_read`). A read of `namespaces`
    holds the request's store figures back by its scope
    (`request_work.withhold_store_parts_under`)."""
    if len(ids) > LIVE_HEADS_IDS_MAX:
        raise ValueError(f"live_heads reads at most {LIVE_HEADS_IDS_MAX} ids a call")
    wanted: set[str] = set()
    for memory_id in ids:
        try:
            wanted.add(str(UUID(memory_id)))
        except ValueError:
            continue
    if not wanted or (namespaces is not None and not namespaces):
        return []
    if label is None:
        label = await label_scope.scope(org, namespaces)
    if label.targets is not None:
        await request_work.withhold_store_parts_under(org, label)
    if pg.enabled():
        heads = await pg_memory.live_heads(org, sorted(wanted), label, own_actor=own_actor)
        if label.targets is not None:
            return heads
        return await _org_wide(org, heads, label, strong=strong, ch=ch, own_actor=own_actor)
    ch = ch or _default_client()
    sequential = strong and read_your_writes_enabled()
    params: dict[str, Any] = {"org": org, "ids": sorted(wanted)}
    sql = _live_heads_sql(label, params, own_actor) + (_SEQUENTIAL if sequential else "")
    if label.targets is None:
        rows = await ch.query_all(sql, params=params)
    else:
        rows = await query_all_sliced(ch, sql, params, label_scope.names_param())
    heads = [
        IdHead(
            namespace=str(r["namespace"]),
            memory_id=str(r["id"]),
            tombstoned_at=r["deleted_at"],
            status=str(r["head_status"]),
            redacted=bool(r["redacted"]),
            reach_removed=tuple(r.get("reach_removed") or ()),
            label_set_id=int(r.get("label_set_id") or 0),
            actor=str(r.get("actor") or ""),
            input_namespaces=tuple(r.get("input_namespaces") or ()),
            content_sha256=hash_text(r.get("content_sha256")),
        )
        for r in rows
    ]
    if label.targets is None:
        return await _org_wide(org, heads, label, strong=strong, ch=ch, own_actor=own_actor)
    return [
        h for h in heads if label_scope.admits(h, label, own_actor=own_actor, table="loom.memory")
    ]


async def _org_wide(
    org: str,
    heads: list[IdHead],
    label: LabelScope,
    *,
    strong: bool,
    ch: _CHClient | None,
    own_actor: str,
) -> list[IdHead]:
    """The heads of an org-wide read of ids the request may read (`_readable`), and the
    shadow heads among them read again under their targets' names: an org-wide read
    serves no shadow row, but an id held in a shadow is its target's, so it is judged as
    a read naming the target judges it, by the target's label scope. No second statement
    runs when no head is a shadow's."""
    kept = await _readable(org, heads, label)
    shadowed = [h for h in heads if is_shadow(h.namespace)]
    if not shadowed:
        return kept
    again = await live_heads(
        org,
        sorted({h.memory_id for h in shadowed}),
        sorted({target_of(h.namespace) for h in shadowed}),
        strong=strong,
        ch=ch,
        own_actor=own_actor,
    )
    return [*kept, *(h for h in again if is_shadow(h.namespace))]


async def _readable(org: str, heads: list[IdHead], label: LabelScope) -> list[IdHead]:
    """The heads the request may read under the org-wide `label` they were read under.
    An org-wide read serves no shadow row, so a shadow's head is left out whatever its
    label set. While `label` leaves rows out, each other head is judged by its namespace's
    label scope (`label_scope.admits`), as a read by id of that namespace judges its row;
    otherwise the heads carry no label column and that one scope keeps them all."""
    heads = [h for h in heads if not is_shadow(h.namespace)]
    if not label.reads_labels:
        return heads
    scopes = {ns: await label_scope.scope(org, [ns]) for ns in {h.namespace for h in heads}}
    return [h for h in heads if label_scope.admits(h, scopes[h.namespace])]


async def namespaces_of_id(
    org: str,
    memory_id: str,
    *,
    strong: bool,
    ch: _CHClient | None = None,
    own_actor: str = "",
    label: LabelScope | None = None,
    removed: set[str] | None = None,
) -> list[str]:
    """The namespaces of `org` whose head of `memory_id` is live (a namespace restored
    from another's snapshot keeps its memory ids), as stored: a head in a derived shadow
    names the shadow, which a read by id counts as its target's and authorizes and
    fetches through its label scope (`id_namespace.namespace_for_id`). A miss is read
    again with sequential consistency, as a point read's is: the id may have been handed
    out moments ago.
    `strong`: read with sequential consistency at once, for a write that acts on the
    answer. `own_actor`: a write's writer, whose own derived shadow heads count too.
    `label`: the request's org-wide scope, as an org-wide `live_heads` takes it.
    `removed`, when given, takes those of them outside a derived shadow whose live head
    carries a removal entry, which its label entry names (`audit_label.label_of`), of the
    heads read with their label columns: under an org-wide `label` that leaves rows out
    (`LabelScope.reads_labels`), and on ClickHouse for an `own_actor` too; under any other
    read it takes none."""
    if pg.enabled():
        heads = await live_heads(org, [memory_id], strong=strong, own_actor=own_actor, label=label)
    else:
        heads = await live_heads(
            org, [memory_id], strong=strong, ch=ch, own_actor=own_actor, label=label
        )
        if not _live_namespaces(heads) and not strong and _reads_a_miss_again():
            heads = await live_heads(
                org, [memory_id], strong=True, ch=ch, own_actor=own_actor, label=label
            )
    if removed is not None:
        removed.update(
            h.namespace
            for h in heads
            if h.tombstoned_at is None and h.reach_removed and not is_shadow(h.namespace)
        )
    return _live_namespaces(heads)


def _live_namespaces(heads: Sequence[IdHead]) -> list[str]:
    """The namespaces whose head is live, a derived shadow's named as stored."""
    return sorted({h.namespace for h in heads if h.tombstoned_at is None})


async def get_by_id(
    memory_id: str,
    *,
    scope: ReadFilters,
    org: str,
    namespace: str,
    ch: _CHClient | None = None,
    include_usage_totals: bool = False,
    fresh: bool = False,
    strong: bool = False,
    include_tombstoned: bool = False,
    own_actor: str = "",
    at_key: KeyInNamespace | None = None,
) -> MemoryRow | None:
    """Lookup by surrogate ID within `org`. Used by ops that address memories by their
    UUID rather than the (identity, key) tuple — `memory.update_by_id`,
    conflict-resolution flows, audit-log replays.

    `namespace`: the row of that namespace. A namespace restored from another's snapshot
    keeps its memory ids, so every lookup names the namespace; an op addressed by the id
    alone finds it first (`id_namespace.namespace_for_id`). A write that has already
    chosen a key passes its stored namespace and its writer and key as `at_key`.
    The target's label scope still applies. A newer copy under the target or its
    derived name cannot take the selected row's place.

    With no `at_key` the answer is the newest row of the id under the namespace and its
    derived shadow that the label scope admits; at one version of the two, the namespace's
    own, as `served_heads_by_ids` answers that tie.

    `fresh`: the row may have been written moments ago — on a miss, read once more
    with sequential consistency (see `_point_lookup`).

    `scope`: a row outside the read scope is not found (None), never refused.
    `include_tombstoned`: a deleted row is returned too, as get_by_key's.
    `own_actor`: a write's writer, whose own rows in the namespace's derived shadow are
    found too (`label_scope.OWN_ACTOR_COLUMNS`); a read never passes it.

    The row found is noted for the request's audit rows that name it (`audit_label.note`),
    a writer's own shadow row too, as the row builders note it when it is written. The
    read holds the request's store figures back by its scope
    (`request_work.withhold_store_parts_under`).
    """
    ch = ch or _default_client()
    row = await _row_by_id(
        memory_id,
        scope=scope,
        org=org,
        namespace=namespace,
        ch=ch,
        fresh=fresh,
        strong=strong,
        include_tombstoned=include_tombstoned,
        own_actor=own_actor,
        at_key=at_key,
    )
    if row is None:
        return None
    audit_label.note(row)
    return await _overlay_usage_totals(row, ch) if include_usage_totals else row


async def _row_by_id(
    memory_id: str,
    *,
    scope: ReadFilters,
    org: str,
    namespace: str,
    ch: _CHClient,
    fresh: bool,
    strong: bool,
    include_tombstoned: bool,
    own_actor: str,
    at_key: KeyInNamespace | None,
) -> MemoryRow | None:
    """`get_by_id`'s read, under either authority, without the usage totals."""
    target = target_of(namespace) if at_key is not None else namespace
    label = await label_scope.scope(org, [target])
    await request_work.withhold_store_parts_under(org, label)
    if pg.enabled():
        head = await pg_memory.head_by_id(
            memory_id,
            scope=scope,
            org=org,
            namespace=namespace,
            include_tombstoned=include_tombstoned,
            own_actor=own_actor,
            at_key=at_key,
        )
        return None if head is None else _hydrate(head)
    try:
        mid = str(UUID(memory_id))
    except ValueError:
        return None  # a text that is no id names no row, as under the other authority
    params: dict[str, Any] = {"mid": mid, "org": org}
    names = label_scope.key_sql(label, params, own_actor=own_actor, table="loom.memory")
    keys = f"org = {{org:String}} AND {names}" + scope_and(scope, params)
    if at_key is None:
        # A restore can change created_at or move the ID. Merge every key it has
        # held, then check the ID, label and tombstone on the merged rows.
        held = keys_holding(
            "loom.memory",
            "namespace, agent, user_id, session_id, memory_key",
            keys + " AND memory_id = {mid:UUID}",
        )
    else:
        params["agent"], params["uid"], params["sid"], params["key"] = at_key
        # The same ID and key can occur in both the target and its shadow.
        # Keep only the selected name among those the scope already admits.
        bound = label_scope.names_param()
        params[bound] = [name for name in params[bound] if name == namespace]
        held = (
            "agent = {agent:String} AND user_id = {uid:String} "
            "AND session_id = {sid:String} AND memory_key = {key:String}"
        )
    where = [
        label_scope.namespaces_sql(label, params, own_actor=own_actor, table="loom.memory"),
        "memory_id = {mid:UUID}",
    ]
    if not include_tombstoned:
        where.append("tombstoned_at IS NULL")
    # At one version of a namespace's row and its shadow's, the namespace's own: its name
    # sorts first, the shadow's extending it, as `served_heads_by_ids` gives that tie.
    row = await _point_lookup(
        ch,
        f"""{_MEMORY_FINAL_PROJECTION}
        PREWHERE {keys}
          AND {held}
        WHERE {" AND ".join(where)}
        ORDER BY version DESC, namespace
        LIMIT 1
        """,
        params,
        fresh=fresh,
        strong=strong,
    )
    return None if row is None else _hydrate(row)


# The identity keys any version of each id was written under, in the namespaces the
# `/*names*/` term names, read without FINAL for the reason `get_by_id` gives.
_LOCATE_IDS_SQL = """
        SELECT DISTINCT namespace, agent, user_id, session_id, memory_key
        FROM loom.memory
        WHERE memory_id IN {ids:Array(UUID)}
          AND org = {org:String} AND /*names*/
        """

# `_LOCATE_IDS_SQL` over the ids of the external table `ids`: one statement for any number
# of ids, where a parameter carries a slice of them per statement, each reading the
# granules the `memory_id` skip index passes, which past a few hundred ids is nearly all.
_LOCATE_ID_TABLE_SQL = """
        SELECT DISTINCT namespace, agent, user_id, session_id, memory_key
        FROM loom.memory
        WHERE memory_id IN (SELECT memory_id FROM ids)
          AND org = {org:String} AND /*names*/
        """


async def heads_by_ids(
    org: str,
    namespace: str,
    memory_ids: Sequence[str],
    *,
    ch: _CHClient | None = None,
    strong: bool = False,
    shared: bool = False,
    live_first: bool = False,
) -> dict[str, MemoryRow]:
    """`heads_by_ids_for_write` under the request's label scope of the namespace: the heads
    of the namespace and of each derived shadow the scope reads (the names
    `label_scope.key_sql` renders), less those the scope leaves out (`label_scope.admits`).
    Each id answers with its newest head the scope admits under either name; a head of the
    shadow keeps the shadow as its namespace. A shadow the scope reads none of is not
    named, so an id held only there reads as absent. With `shared`, a person's kept version
    (`label_scope.holds_kept`), which keeps the id beside the shared version and is its
    person's own, is left out: the id answers with its newest shared head the scope
    admits. With `live_first`, an id held under two keys answers with its newest head that
    is neither rejected nor redacted while the scope admits one, as `id_liveness` finds an
    id live through any such head. Each head served is noted for the request's audit rows
    that name it (`audit_label.note`). The read holds the request's store figures back by
    its scope (`_heads_by_ids_in`)."""
    label = await label_scope.scope(org, [namespace])
    return await _heads_by_ids_in(
        org,
        namespace,
        memory_ids,
        label,
        ch=ch,
        strong=strong,
        shared=shared,
        live_first=live_first,
    )


async def own_heads_by_ids(
    org: str,
    namespace: str,
    memory_ids: Sequence[str],
    *,
    ch: _CHClient | None = None,
    strong: bool = False,
) -> dict[str, MemoryRow]:
    """`heads_by_ids` of the namespace's own rows (`label_scope.without_shadows`), for a
    read that acts on them alone: no shadow row is read, noted or served."""
    label = label_scope.without_shadows(await label_scope.scope(org, [namespace]))
    return await _heads_by_ids_in(org, namespace, memory_ids, label, ch=ch, strong=strong)


# The head of each key of the namespace whose newest row carries one of the ids of the
# external table `ids`, with what a suggestion's end is judged by and none of its text:
# the keys found as `_LOCATE_ID_TABLE_SQL` finds them and resolved to their newest version
# by argMax in the same statement, one statement for any number of ids. A label column
# keeps its name (`label_scope.newest_label`), and so does the writer
# (`label_scope.NEWEST_WRITER`), since no other expression reads them; the nullable time
# is read through a tuple, as argMax skips a null argument.
_END_HEADS_SQL = f"""
        SELECT namespace, user_id, session_id,
               toString(argMax(memory_id, version)) AS id,
               max(version) AS head_version,
               argMax(tuple(tombstoned_at), version).1 AS deleted_at,
               toString(argMax(status, version)) AS head_status,
               argMax(content_sha256, version) AS sha,
               argMax(superseded_by, version) AS superseded,
               {label_scope.NEWEST_WRITER},
               {label_scope.newest_label()},
               argMax(input_namespaces, version) AS input_namespaces
        FROM loom.memory
        WHERE org = {{org:String}} AND /*names*/
          AND (namespace, agent, user_id, session_id, memory_key) IN (
              SELECT namespace, agent, user_id, session_id, memory_key FROM loom.memory
              WHERE memory_id IN (SELECT memory_id FROM ids)
                AND org = {{org:String}} AND /*names*/)
        GROUP BY namespace, agent, user_id, session_id, memory_key
        HAVING argMax(memory_id, version) IN (SELECT memory_id FROM ids)
        """


async def own_end_heads(
    org: str,
    namespace: str,
    memory_ids: Sequence[str],
    *,
    ch: _CHClient | None = None,
    strong: bool = False,
) -> dict[str, EndHead]:
    """`own_heads_by_ids` as a suggestion's ends are judged by, with none of their text:
    the newest live head of each of `memory_ids` among the namespace's own rows that the
    request's label scope admits, keyed by each spelling given. Nothing is noted for the
    request's audit rows: the caller reads in full (`own_heads_by_ids`) the heads it
    serves. On ClickHouse one statement reads them all (`_END_HEADS_SQL`); under Postgres
    the one indexed read of `own_heads_by_ids`, whose rows hold their text in the same
    stored value. The read holds the request's store figures back by its scope."""
    label = label_scope.without_requested(
        label_scope.without_shadows(await label_scope.scope(org, [namespace]))
    )
    await request_work.withhold_store_parts_under(org, label)
    canonical = _canonical_ids(memory_ids)
    ids = sorted(set(canonical.values()))
    if not ids:
        return {}
    if pg.enabled():
        heads = [
            _end_head(_hydrate(row))
            for row in await pg_memory.scoped_heads_by_ids(org, namespace, label, ids)
        ]
    else:
        params: dict[str, Any] = {"org": org}
        names = label_scope.key_sql(label, params, table="loom.memory")
        sequential = strong and read_your_writes_enabled()
        rows = await (ch or _default_client()).query_all(
            _END_HEADS_SQL.replace("/*names*/", names) + (_SEQUENTIAL if sequential else ""),
            params,
            external_data=ExternalData(
                file_name="ids",
                data="\n".join(ids).encode(),
                fmt="TSV",
                structure=["memory_id UUID"],
            ),
        )
        heads = [
            EndHead(
                namespace=str(r["namespace"]),
                memory_id=str(r["id"]),
                version=int(r["head_version"]),
                status=str(r["head_status"]),
                actor=str(r["actor"] or ""),
                content_sha256=hash_text(r["sha"]),
                superseded_by=str(r["superseded"] or ""),
                user_id=str(r["user_id"]),
                session_id=str(r["session_id"]),
                reach_removed=tuple(r.get("reach_removed") or ()),
                label_set_id=int(r.get("label_set_id") or 0),
                input_namespaces=tuple(r.get("input_namespaces") or ()),
            )
            for r in rows
            if r["deleted_at"] is None
        ]
    newest: dict[str, EndHead] = {}
    for head in heads:
        if not label_scope.admits(head, label, table="loom.memory"):
            continue
        held = newest.get(head.memory_id)
        # As `_newest_by_id` picks: the newest, at one version the name that sorts first.
        if held is None or (-head.version, head.namespace) < (-held.version, held.namespace):
            newest[head.memory_id] = head
    return {given: newest[mid] for given, mid in canonical.items() if mid in newest}


def _end_head(row: MemoryRow) -> EndHead:
    return EndHead(
        namespace=row.namespace,
        memory_id=str(row.memory_id),
        version=int(row.version),
        status=str(row.status),
        actor=str(row.actor or ""),
        content_sha256=str(row.content_sha256 or ""),
        superseded_by=str(row.superseded_by or ""),
        user_id=row.user_id,
        session_id=row.session_id,
        reach_removed=tuple(row.reach_removed or ()),
        label_set_id=int(row.label_set_id or 0),
        input_namespaces=tuple(row.input_namespaces or ()),
    )


async def settling_heads_by_ids(
    org: str,
    namespace: str,
    memory_ids: Sequence[str],
    *,
    ch: _CHClient | None = None,
    strong: bool = False,
) -> dict[str, list[MemoryRow]]:
    """The shared head of each of `memory_ids` under each name of the namespace's key (the
    namespace and its derived shadow, `naming.key_names`), newest first and at one version
    the namespace's own first, by id, with no label check: whoever may read it. What a
    change request is settled by. A labelled write stores the shared version under either
    name, and one whose retirement of the other version failed leaves one under each. A
    kept version (`label_scope.holds_kept`) is left out: it keeps the memory's id beside
    the shared version in the shadow, and is its person's own. No head is left out by the
    request's label scope; the caller judges each, and notes each it serves
    (`audit_label.note`). What it reads follows heads the caller may not be served, so in
    an org that may hold one the request holds its store figures back
    (`request_work.withhold_store_parts_in`)."""
    await request_work.withhold_store_parts_in(org)
    canonical = _canonical_ids(memory_ids)
    rows = await _rows_by_ids(
        org,
        namespace,
        canonical,
        label_scope.every_row(*key_names(namespace)),
        ch=ch,
        strong=strong,
    )
    by_name: dict[tuple[str, str], MemoryRow] = {}
    for row in rows:
        at = (str(row.memory_id), row.namespace)
        if label_scope.holds_kept(row.input_namespaces):
            continue
        if at not in by_name or row.version > by_name[at].version:
            by_name[at] = row
    heads: dict[str, list[MemoryRow]] = {}
    for row in sorted(by_name.values(), key=lambda r: (-r.version, r.namespace)):
        heads.setdefault(str(row.memory_id), []).append(row)
    return {given: heads[mid] for given, mid in canonical.items() if mid in heads}


async def _heads_by_ids_in(
    org: str,
    namespace: str,
    memory_ids: Sequence[str],
    label: LabelScope,
    *,
    ch: _CHClient | None,
    strong: bool,
    shared: bool = False,
    live_first: bool = False,
) -> dict[str, MemoryRow]:
    """The newest head of each of `memory_ids` that `label` admits under the names it
    reads, with `shared` of the shared ones alone and, with `live_first`, of those neither
    rejected nor redacted while it admits one, keyed by each spelling given, each noted
    (`audit_label.note`). The keys' versions `label` leaves out are read too, so the read
    holds the request's store figures back by `label`
    (`request_work.withhold_store_parts_under`)."""
    label = label_scope.without_requested(label)
    await request_work.withhold_store_parts_under(org, label)
    canonical = _canonical_ids(memory_ids)
    rows = await _rows_by_ids(org, namespace, canonical, label, ch=ch, strong=strong)
    admitted = [
        row
        for row in rows
        if label_scope.admits(row, label, table="loom.memory")
        and not (shared and label_scope.holds_kept(row.input_namespaces))
    ]
    heads = _newest_by_id(admitted)
    if live_first:
        heads |= _newest_by_id(
            row for row in admitted if row.status != "rejected" and row.redacted_at is None
        )
    served = {given: heads[mid] for given, mid in canonical.items() if mid in heads}
    for head in served.values():
        audit_label.note(head)
    return served


async def _rows_by_ids(
    org: str,
    namespace: str,
    canonical: Mapping[str, str],
    label: LabelScope,
    *,
    ch: _CHClient | None,
    strong: bool,
) -> list[MemoryRow]:
    """The heads of every key any version of the ids of `canonical` (each spelling given ->
    its id, `_canonical_ids`) was written under in the namespaces of `label`'s key
    (`label_scope.key_sql`, `pg_key` on Postgres), unjudged. On ClickHouse the find of
    those keys also takes `label`'s whole condition, before version resolution: it keeps
    every key with a version the condition admits, so a key whose versions it admits none
    of costs the find alone, as an absent id does, and the head read judges what stays."""
    ids = sorted(set(canonical.values()))
    if not ids:
        return []
    if pg.enabled():
        return [
            _hydrate(row) for row in await pg_memory.scoped_heads_by_ids(org, namespace, label, ids)
        ]
    params: dict[str, Any] = {}
    names = label_scope.key_sql(label, params, table="loom.memory")
    names += " AND " + label_scope.namespaces_sql(label, params, table="loom.memory")
    return await _clickhouse_rows_by_ids(org, ids, names, params, ch=ch, strong=strong)


async def served_heads_by_ids(
    org: str,
    namespace: str,
    memory_ids: Sequence[str],
    label: LabelScope,
    *,
    strong: bool,
    ch: _CHClient | None = None,
) -> tuple[dict[str, MemoryRow], set[str]]:
    """The live head of each of `memory_ids` (dashed UUIDs, at most `LIVE_HEADS_IDS_MAX`)
    under `namespace` or its derived shadow that `label`, a scope of `namespace` no wider
    than the request's, admits, keyed by the id: the newest of an id held under both names,
    each under the name it is stored in, where a write settles it. `strong` reads with
    sequential consistency, for a write that acts on the heads.

    The heads are found in one statement under `label` (`live_heads`), and only those it
    admits are read whole, under their names (`heads_by_ids_for_write`'s read), so a head
    the caller may not read costs no statement of its own. The first statement reads the
    heads `label` leaves out too, so it holds the request's store figures back by its
    scope (`live_heads`). Each head served is noted for the request's audit
    rows that name it (`audit_label.note`). An id held under two keys of one name answers
    with that name's newest head of it, as a write by id lands on it: a newer one `label`
    leaves out leaves the id out. The second result names served IDs held by more than one
    live key in either scoped read. A restore during the full read can change the winning
    writer even for a client that sent no comparison revision."""
    heads = await live_heads(org, memory_ids, [namespace], strong=strong, ch=ch, label=label)
    counts: Counter[str] = Counter()
    by_name: dict[str, set[str]] = {}
    for head in heads:
        if head.tombstoned_at is None:
            counts[head.memory_id] += 1
            by_name.setdefault(head.namespace, set()).add(head.memory_id)
    served: dict[str, MemoryRow] = {}
    for name, ids in sorted(by_name.items()):
        rows = await _heads_by_ids(org, name, sorted(ids), ch=ch, strong=strong)
        for mid, row in rows.items():
            # Judged again: the head may have moved since it was found.
            if label_scope.admits(row, label, table="loom.memory") and (
                mid not in served or row.version > served[mid].version
            ):
                served[mid] = row
    repeated = {mid for mid in served if counts[mid] > 1}
    if served and not repeated:
        # A second holder can arrive after the first count but before the full read.
        latest = await live_heads(org, memory_ids, [namespace], strong=strong, ch=ch, label=label)
        live = [head for head in latest if head.tombstoned_at is None]
        keys = {(head.namespace, head.memory_id) for head in live}
        served = {mid: row for mid, row in served.items() if (row.namespace, mid) in keys}
        counts = Counter(head.memory_id for head in live)
        repeated = {mid for mid in served if counts[mid] > 1}
    for row in served.values():
        audit_label.note(row)
    return served, repeated


async def heads_by_ids_for_write(
    org: str,
    namespace: str,
    memory_ids: Sequence[str],
    *,
    ch: _CHClient | None = None,
    strong: bool = False,
    shared: bool = False,
) -> dict[str, MemoryRow]:
    """`get_by_id` over the whole namespace for many ids: each live id's head, keyed by each
    spelling of the id given. An id that is not a UUID, deleted, or no longer the head of
    its key is absent. `strong` reads with sequential consistency, as
    `get_by_id(strong=True)` does. With `shared`, a person's kept version
    (`label_scope.holds_kept`) is left out before the newest head of an id is picked: a
    write that acts on the version every reader is served, such as a review's status or
    attestation, never lands on one.

    No head is left out by the request's label scope, and no derived shadow is read: a
    write path rewrites every head it names in the namespace, each carrying its label
    columns into the version written. A read that serves rows calls `heads_by_ids`. A
    person erasure's added rows read through it too (`id_namespace.heads_with_admission`),
    which judges each head's admission itself. On ClickHouse, a statement per slice of ids
    locates their keys and one per slice of keys reads those keys' heads under FINAL. What
    it reads, and what the write does next, follow heads its caller may not be served, so
    in an org that may hold one the request holds its store figures back
    (`request_work.withhold_store_parts_in`)."""
    await request_work.withhold_store_parts_in(org)
    return await _heads_by_ids(org, namespace, memory_ids, ch=ch, strong=strong, shared=shared)


async def _heads_by_ids(
    org: str,
    namespace: str,
    memory_ids: Sequence[str],
    *,
    ch: _CHClient | None,
    strong: bool,
    shared: bool = False,
) -> dict[str, MemoryRow]:
    """`heads_by_ids_for_write`'s read, which holds no figure back."""
    canonical = _canonical_ids(memory_ids)
    ids = sorted(set(canonical.values()))
    if not ids:
        return {}
    if pg.enabled():
        heads = {
            mid: _hydrate(row)
            for mid, row in (
                await pg_memory.heads_by_ids(org, namespace, ids, shared=shared)
            ).items()
        }
    else:
        names, params = "namespace = {ns:String}", {"ns": namespace}
        rows = await _clickhouse_rows_by_ids(org, ids, names, params, ch=ch, strong=strong)
        heads = _newest_by_id(
            r for r in rows if not (shared and label_scope.holds_kept(r.input_namespaces))
        )
    return {given: heads[mid] for given, mid in canonical.items() if mid in heads}


async def heads_of_ids_for_write(
    org: str,
    namespace: str,
    memory_ids: Sequence[str],
    *,
    ch: _CHClient | None = None,
    strong: bool = False,
    include_tombstoned: bool = False,
) -> dict[str, list[MemoryRow]]:
    """Every head that holds each id in the namespace, one per identity and key, keyed by
    each spelling of the id given: `heads_by_ids_for_write` keeps the newest of them. A
    restore keeps a row's id when it writes the row at another agent or files it under its
    person, so an id can head a key at more than one identity. Read as
    `heads_by_ids_for_write` reads, its store figures held back alike, except that on
    ClickHouse one statement locates the keys of every id, sent as an external table, for
    a restore that reads the heads of all its ids at once."""
    await request_work.withhold_store_parts_in(org)
    canonical = _canonical_ids(memory_ids)
    ids = sorted(set(canonical.values()))
    if not ids:
        return {}
    if pg.enabled():
        found = await pg_memory.heads_of_ids(
            org, namespace, ids, include_tombstoned=include_tombstoned
        )
        rows = [_hydrate(row) for row in found]
    else:
        names, params = "namespace = {ns:String}", {"ns": namespace}
        wanted = set(ids)
        rows = [
            row
            for row in await _clickhouse_rows_by_ids(
                org,
                ids,
                names,
                params,
                ch=ch,
                strong=strong,
                include_tombstoned=include_tombstoned,
                id_table=True,
            )
            if str(row.memory_id) in wanted
        ]
    held: dict[str, list[MemoryRow]] = {}
    for row in sorted(rows, key=lambda r: identity_key(r)):
        held.setdefault(str(row.memory_id), []).append(row)
    return {given: held[mid] for given, mid in canonical.items() if mid in held}


def _canonical_ids(memory_ids: Sequence[str]) -> dict[str, str]:
    """Each spelling of `memory_ids` that is a UUID -> the id."""
    canonical: dict[str, str] = {}
    for mid in map(str, memory_ids):
        try:
            canonical[mid] = str(UUID(mid))
        except ValueError:
            continue
    return canonical


def _newest_by_id(rows: Iterable[MemoryRow]) -> dict[str, MemoryRow]:
    """Each id's newest of `rows`: an id found under two keys (a restore, or a person's kept
    version beside the shared one, which keeps the memory's id), or under a namespace and
    its derived shadow (a labelled write whose retirement of the other version failed),
    answers with its newest head, at one version the namespace's own, whose name sorts
    first, as the read by one id answers that tie (`_row_by_id`). A key whose head is
    another id's row is that id's head; the callers keep only the ids asked."""
    heads: dict[str, MemoryRow] = {}
    for row in rows:
        mid = str(row.memory_id)
        held = heads.get(mid)
        if held is None or (-row.version, row.namespace) < (-held.version, held.namespace):
            heads[mid] = row
    return heads


async def _clickhouse_rows_by_ids(
    org: str,
    ids: list[str],
    names: str,
    params: dict[str, Any],
    *,
    ch: _CHClient | None,
    strong: bool,
    include_tombstoned: bool = False,
    id_table: bool = False,
) -> list[MemoryRow]:
    """The head of each identity key any version of `ids` was written under in the
    namespaces `names` holds (a term over `namespace`, its values bound in `params`), a
    deleted one too with `include_tombstoned`. With `id_table`, the keys are located in one
    statement, the ids sent as an external table (`_LOCATE_ID_TABLE_SQL`)."""
    ch = ch or _default_client()
    sequential = strong and read_your_writes_enabled()
    suffix = _SEQUENTIAL if sequential else ""
    if id_table:
        located = await ch.query_all(
            _LOCATE_ID_TABLE_SQL.replace("/*names*/", names) + suffix,
            {"org": org, **params},
            external_data=ExternalData(
                file_name="ids",
                data="\n".join(ids).encode(),
                fmt="TSV",
                structure=["memory_id UUID"],
            ),
        )
    else:
        located = await query_all_sliced(
            ch,
            _LOCATE_IDS_SQL.replace("/*names*/", names) + suffix,
            {"ids": ids, "org": org, **params},
            "ids",
        )
    keys = sorted(
        {
            (org, r["namespace"], r["agent"], r["user_id"], r["session_id"], r["memory_key"])
            for r in located
        }
    )
    rows = await memory_rows_by_identity_keys(
        keys, ch=ch, sequential=sequential, include_tombstoned=include_tombstoned
    )
    return list(rows.values())


async def memory_rows_by_identity_keys(
    keys: Sequence[IdentityKey],
    *,
    ch: _CHClient | None = None,
    sequential: bool = False,
    include_tombstoned: bool = False,
    max_value_chars: int | None = None,
    judged_under: LabelScope | None = None,
) -> dict[IdentityKey, MemoryRow]:
    """`get_by_key` for N exact identity keys, in statements whose keys each fit one form
    field (`query_all_sliced`): the same projection under FINAL, the full sort key in
    PREWHERE, tombstones filtered after the merge (kept with `include_tombstoned`). Keyed
    by the six-tuple; a key with no such row is absent. `sequential` reads with
    sequential consistency (a write decides on the answer). Under Postgres, the
    authority's heads (`pg_memory.heads_by_keys`).

    The rows are read whatever any label scope admits, and the caller decides what it
    serves. Each key names its own namespace, a derived shadow's too, and a key of a target
    can share a granule with a shadow's rows, so in an org that may hold a labelled row the
    request holds its store figures back (`request_work.withhold_store_parts_in`). A caller
    that judges the rows by the request's scope passes it as `judged_under`, which decides
    as a read under that scope does (`request_work.withhold_store_parts_under`): the same
    check of the org, or, for a scope whose condition reads a label column, a hold whatever
    this replica knows yet of the org's labels. Decided before the read, whatever it
    finds."""
    if not keys:
        return {}
    for org in sorted({str(k[0]) for k in keys}):
        if judged_under is None:
            await request_work.withhold_store_parts_in(org)
        else:
            await request_work.withhold_store_parts_under(org, judged_under)
    if pg.enabled():
        heads = await pg_memory.heads_by_keys(
            keys, include_tombstoned=include_tombstoned, max_value_chars=max_value_chars
        )
        return {k: _hydrate(h) for k, h in heads.items()}
    ch = ch or _default_client()
    # Bound a slice at a time: one parameter holds as many keys as a form field does.
    where = []
    if not include_tombstoned:
        where.append("tombstoned_at IS NULL")
    if max_value_chars is not None:
        # The stored text, named by its table: a bare `value` here reads the served alias.
        where.append(
            "length(memory.value) <= {value_cap:UInt64} AND "
            "length(toString(value_json)) <= {value_cap:UInt64}"
        )
    rows = await query_all_sliced(
        ch,
        f"""{_MEMORY_FINAL_PROJECTION}
        PREWHERE (org, namespace, agent, user_id, session_id, memory_key)
                 IN {{keys:{_IDENTITY_KEY_TUPLE}}}
        {("WHERE " + " AND ".join(where)) if where else ""}
        {_SEQUENTIAL if sequential else ""}
        """,
        {"keys": list(keys), "value_cap": max_value_chars},
        "keys",
    )
    return {identity_key(r): _hydrate(r) for r in rows}


# What a write's label is decided by of a key's head (`label_heads_by_identity_keys`), and
# its writer, by which a label scope judges a writer's own row (`label_scope.admits`).
_IDENTITY_LABEL_HEAD_COLUMNS = (
    "org, namespace, agent, user_id, session_id, memory_key, version, input_namespaces, "
    "label_set_id, reach_removed, actor"
)


async def label_heads_by_identity_keys(
    keys: Sequence[IdentityKey], *, include_tombstoned: bool = False, ch: _CHClient | None = None
) -> dict[IdentityKey, dict[str, Any]]:
    """The live head of each of N exact identity keys, as `memory_rows_by_identity_keys`
    reads it with sequential consistency, with only what a write's label is decided by:
    the identity, `version`, `input_namespaces`, `label_set_id` and `reach_removed`, and
    its writer (`actor`), by which a render on loom.memory judges a writer's own row
    (`label_scope.admits`), no value. With `include_tombstoned` the head is the newest
    row, a deleted one included, and carries `tombstoned_at` too: a datetime under
    ClickHouse and the stored text under Postgres, which also returns an expiry flag for
    the publication check; and `source_trace`, which tells the version a move left
    (`labels.left_by_a_move`).
    A caller tests only whether the deletion time is None. Keyed by the six-tuple; a key
    with no such head is absent. Under Postgres, the authority's heads. The heads pick
    the version a write revises and the label it keeps, so each statement is a decision
    statement. The heads are read whatever the request's label scope admits, so in an org
    that may hold a head its caller is not served the request holds its store figures back
    (`request_work.withhold_store_parts_in`)."""
    if not keys:
        return {}
    for org in sorted({k[0] for k in keys}):
        await request_work.withhold_store_parts_in(org)
    with query_step_tag("label_heads"), decision_reads():
        if pg.enabled():
            return await pg_memory.label_heads_by_identity_keys(
                keys, include_tombstoned=include_tombstoned
            )
        columns = _IDENTITY_LABEL_HEAD_COLUMNS + (
            ", tombstoned_at, source_trace" if include_tombstoned else ""
        )
        rows = await query_all_sliced(
            ch or _default_client(),
            f"""SELECT {columns}
            FROM loom.memory FINAL
            PREWHERE (org, namespace, agent, user_id, session_id, memory_key)
                     IN {{keys:{_IDENTITY_KEY_TUPLE}}}
            {"" if include_tombstoned else "WHERE tombstoned_at IS NULL"}
            {_SEQUENTIAL}
            """,
            {"keys": list(keys)},
            "keys",
        )
    return {identity_key(r): r for r in rows}


async def live_ids_by_identity_keys(
    keys: Sequence[IdentityKey], *, ch: _CHClient | None = None
) -> dict[IdentityKey, str]:
    """The memory id of the live head of each of N exact identity keys, read as
    `label_heads_by_identity_keys` reads the head, and nothing else of it. Keyed by the
    six-tuple; a key with no live head is absent. Under Postgres, the authority's heads.
    The heads are read whatever any label scope admits, so where one may be a row its
    caller is not served the request holds its store figures back
    (`request_work.withhold_store_parts_in`)."""
    if not keys:
        return {}
    for org in sorted({str(k[0]) for k in keys}):
        await request_work.withhold_store_parts_in(org)
    if pg.enabled():
        return await pg_memory.live_ids_by_keys(keys)
    rows = await query_all_sliced(
        ch or _default_client(),
        f"""SELECT org, namespace, agent, user_id, session_id, memory_key,
               toString(memory_id) AS mid
        FROM loom.memory FINAL
        PREWHERE (org, namespace, agent, user_id, session_id, memory_key)
                 IN {{keys:{_IDENTITY_KEY_TUPLE}}}
        WHERE tombstoned_at IS NULL
        {_SEQUENTIAL}
        """,
        {"keys": list(keys)},
        "keys",
    )
    return {identity_key(r): str(r["mid"]) for r in rows}


_GUIDANCE_COLUMNS = (
    "memory_id",
    "memory_type",
    "version",
    "source_class",
    "status",
    "requires_review",
    "content_sha256",
    "verified_by",
    "verified_at",
    "verified_sha256",
    "confirmed_at",
    "sensitivity",
    "tombstoned_at",
    "redacted_at",
    "expires_at",
    "valid_to",
    "tags",
    "files",
    "source_resource_id",
    "source_trace",
    # The recorded writer, which a taken-up search hit names as its `author`.
    "actor",
    # A pin decides an undecided row (`memory_stage.row_stage`).
    "pinned",
    # A lock in force keeps a match when the code changes between pages.
    "lock_mode",
    "lock_until",
    # Who made the pin and the attestation (`protection.is_protected`).
    "pinned_by",
    "verified_via",
    # What the caller's label condition tests on a parked page's row (`label_scope.admits`).
    "label_set_id",
    "reach_removed",
    "input_namespaces",
)


async def evidence_turn_rows(
    ch: _CHClient, org: str, namespaces: list[str], ids: list[str], scope: ReadFilters
) -> list[dict[str, Any]]:
    """The live `loom.memory_evidence` rows of `ids` in `namespaces` and the caller's read
    `scope`, each with the session (`ev_session`) and the metadata `msg_id` (`turn_id`) of
    the turn it copies. Versioned, not FINAL: the latest row per id."""
    params: dict[str, Any] = {"o": org, "ns": namespaces, "ids": ids}
    return await ch.query_all(
        "SELECT toString(evidence_id) AS eid, argMax(role, created_at) AS role, "
        "argMax(observed_at, created_at) AS observed_at, "
        "argMax(content, created_at) AS content, "
        # Not aliased `session_id`: a narrowed scope filters that column in WHERE.
        "argMax(session_id, created_at) AS ev_session, "
        "JSONExtractString(argMax(metadata, created_at), 'msg_id') AS turn_id, "
        f"argMax(tombstoned_at IS NULL, {TIE_TO_TOMBSTONE}) AS live "
        "FROM loom.memory_evidence "
        "WHERE org = {o:String} AND namespace IN {ns:Array(String)} "
        "AND evidence_id IN {ids:Array(UUID)}"
        + scope_and(scope, params)
        + " GROUP BY evidence_id HAVING live",
        params,
    )


async def _head_columns(
    keys: Sequence[IdentityKey],
    columns: str,
    where: str = "",
    params: Mapping[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """`columns` of each key's head in ClickHouse, the identity tuple first; with `where`,
    a condition bound in `params`, only a head it keeps, tested after the merge."""
    return await query_all_sliced(
        _default_client(),
        f"""
        SELECT org, namespace, agent, user_id, session_id, memory_key,
               {columns}
        FROM loom.memory FINAL
        PREWHERE (org, namespace, agent, user_id, session_id, memory_key)
                 IN {{keys:{_IDENTITY_KEY_TUPLE}}}
        {f"WHERE {where}" if where else ""}
        {_SEQUENTIAL if read_your_writes_enabled() else ""}
        """,
        {**(params or {}), "keys": sorted(set(keys))},
        "keys",
    )


async def _served_heads(
    keys: Sequence[IdentityKey], columns: tuple[str, ...], *, requested: bool = False
) -> dict[IdentityKey, dict[str, Any]]:
    """`columns` of each head of `keys` the request may read, by identity key: those the
    request's label condition keeps over the targets of the keys' stored namespaces
    (`label_scope.where_stored`), on `loom.memory`'s rules (the sets read on the request's
    own rows alone included). With `requested` False, no version an open publication
    request lets in, which no read beside the rows an answer serves reads; True for a
    reader whose rows were read with them, so a requested version it served keeps its
    head. One statement for each org the keys name, and none for no key. Each key's
    versions are read by the sort key and judged after the merge, so the read holds the
    request's store figures back by its scope (`request_work.withhold_store_parts_under`)."""
    out: dict[IdentityKey, dict[str, Any]] = {}
    for org, of_org in groupby(sorted(set(keys)), key=itemgetter(0)):
        part = list(of_org)
        # The scope `where_stored` renders: that of the stored names' targets.
        label = await label_scope.scope(org, {target_of(k[1]) for k in part})
        if not requested:
            label = label_scope.without_requested(label)
        await request_work.withhold_store_parts_under(org, label)
        if pg.enabled():
            out |= await pg_memory.guidance_heads_in(org, part, columns, requested=requested)
            continue
        params: dict[str, Any] = {}
        where = label_scope.namespaces_sql(label, params, table="loom.memory")
        rows = await _head_columns(part, ", ".join(columns), where, params)
        out |= {identity_key(r): r for r in rows}
    return out


class LiveHead(NamedTuple):
    """A live head's id and its label entries (`input_namespaces`)."""

    memory_id: str
    entries: tuple[str, ...]


async def served_live_heads(keys: Sequence[IdentityKey]) -> dict[IdentityKey, LiveHead]:
    """The id and label entries of the live head of each of `keys` the request may read
    (`_served_heads`, with no version an open publication request lets in), by identity
    key: for a read beside its rows that takes something of a row stored under another
    name only while the request is served that row, as a kept version's trust read takes
    its shared row's lineage, and that tells a listed row's kind of version by its own
    head. A key whose head is deleted, or one the request may not read, is absent, as one
    with no head is."""
    heads = await _served_heads(keys, ("memory_id", "tombstoned_at", "input_namespaces"))
    return {
        k: LiveHead(str(h["memory_id"]), tuple(map(str, h.get("input_namespaces") or ())))
        for k, h in heads.items()
        if h.get("tombstoned_at") is None
    }


async def guidance_heads(
    keys: Sequence[IdentityKey], *, requested: bool = False
) -> dict[IdentityKey, dict[str, Any]]:
    """Current guidance metadata of the heads of `keys` the request may read
    (`_served_heads`): a reader that found its rows under the request's label condition
    reads their heads under it too, so a version written since under a set the request
    does not read lends no field, and its key answers as one with no head, in the same
    statement. The heads Postgres serves also carry the procedure lifecycle fields; from
    ClickHouse a reader that decides a procedure's guidance reads them apart
    (`procedure_fields`). A reader that tests each head's label columns itself reads
    `judged_heads`. `requested` as in `_served_heads`: True for a reader whose rows let in
    the versions an open publication request names (`for_file.current_file_rows`)."""
    return await _served_heads(keys, _GUIDANCE_COLUMNS, requested=requested)


# What a row's kind state is read from (`models_kinds.kind_state`), its id to tell the row
# from another at the key, and the label columns a served head is noted by.
_KIND_STATE_COLUMNS = (
    "memory_id",
    "memory_type",
    "tags",
    "label_set_id",
    "input_namespaces",
    "reach_removed",
)


async def kind_state_heads(keys: Sequence[IdentityKey]) -> dict[IdentityKey, dict[str, Any]]:
    """The id, type and tags of each head of `keys` the request may read, whatever its
    status (`_served_heads`, with no version an open publication request lets in), by
    identity key: a read beside rows already listed, such as a worklist's, takes each row's
    own head under the name it is stored in, so a person's kept version in the derived
    shadow and the shared row beside it, with one identity and id, are read apart. Each
    head served is noted for the request's audit rows that name it (`audit_label.note`)."""
    heads = await _served_heads(keys, _KIND_STATE_COLUMNS)
    for (org, namespace, agent, user_id, session_id, memory_key), head in heads.items():
        audit_label.note(
            {
                **head,
                "org": org,
                "namespace": namespace,
                "agent": agent,
                "user_id": user_id,
                "session_id": session_id,
                "memory_key": memory_key,
            }
        )
    return heads


async def judged_heads(keys: Sequence[IdentityKey]) -> dict[IdentityKey, dict[str, Any]]:
    """`guidance_heads` of every head of `keys`, whatever the request may read: for a
    reader that tests each head's label columns itself (`label_scope.admits`) and serves
    none the test leaves out, as a parked search page's label test does
    (`guidance._label_denied`). The heads are read whatever the request may read, so in an
    org that may hold one its caller is not served the request holds its store figures
    back (`request_work.withhold_store_parts_in`)."""
    if not keys:
        return {}
    for org in sorted({k[0] for k in keys}):
        await request_work.withhold_store_parts_in(org)
    if pg.enabled():
        return await pg_memory.guidance_heads(keys, _GUIDANCE_COLUMNS)
    rows = await _head_columns(keys, ", ".join(_GUIDANCE_COLUMNS))
    return {identity_key(r): r for r in rows}


async def procedure_fields(versions: Mapping[IdentityKey, int]) -> dict[IdentityKey, str]:
    """Each key's `procedure_fields` (`sql.PROCEDURE_GUIDANCE_FIELDS`, '' for a head that is
    no procedure) from ClickHouse, read only for the keys a caller found procedural: the
    expression reads `value_json`, and reading that JSON column reads every dynamic path
    stored in each granule it touches, whatever the row holds. A key whose head is no longer
    the version `versions` names is left out: its fields are another revision's. Postgres
    serves them with the head (`pg_memory.guidance_heads`). Each key's versions are read
    whatever the request may read, a newer one it is not served too, so in an org that may
    hold one the request holds its store figures back
    (`request_work.withhold_store_parts_in`)."""
    if not versions:
        return {}
    for org in sorted({k[0] for k in versions}):
        await request_work.withhold_store_parts_in(org)
    rows = await _head_columns(list(versions), f"version, {PROCEDURE_GUIDANCE_FIELDS}")
    fields: dict[IdentityKey, str] = {}
    for r in rows:
        key = identity_key(r)
        if int(r["version"]) == versions.get(key):
            fields[key] = r["procedure_fields"]
    return fields


# What a row is dated by: when it happened, as its writer stated it, else its write time.
_DATE_COLUMNS = ("valid_at", "created_at")


async def row_dates(
    keys: Sequence[IdentityKey],
) -> dict[IdentityKey, tuple[datetime | None, datetime | None]]:
    """Each head's (valid_at, created_at) by identity key, of the heads `guidance_heads`
    reads; a key with no head the request may read is absent."""
    heads = await _served_heads(keys, _DATE_COLUMNS)
    return {k: (h.get("valid_at"), h.get("created_at")) for k, h in heads.items()}


async def clickhouse_head_versions(
    keys: Sequence[IdentityKey], *, ch: _CHClient | None = None
) -> dict[IdentityKey, int]:
    """ClickHouse's head version per identity key, a tombstone included, read with
    sequential consistency: what the projections derived from `loom.memory` judge from,
    whichever store is the authority. A key with no row is absent. The heads are read
    whatever any label scope admits, so where one may be a row its caller is not served the
    request holds its store figures back (`request_work.withhold_store_parts_in`)."""
    if not keys:
        return {}
    for org in sorted({str(k[0]) for k in keys}):
        await request_work.withhold_store_parts_in(org)
    rows = await query_all_sliced(
        ch or _default_client(),
        f"""
        SELECT org, namespace, agent, user_id, session_id, memory_key, version
        FROM loom.memory FINAL
        PREWHERE (org, namespace, agent, user_id, session_id, memory_key)
                 IN {{keys:{_IDENTITY_KEY_TUPLE}}}
        {_SEQUENTIAL}
        """,
        {"keys": list(keys)},
        "keys",
    )
    return {identity_key(r): int(r["version"]) for r in rows}


async def served_key_rows(
    org: str,
    namespace: str,
    memory_key: str,
    *,
    besides: tuple[str, str, str],
    scope: ReadFilters,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """The distinct values of `memory_key` in the namespace that search serves, under every
    user, agent and session `scope` may read other than `besides` (agent, user_id,
    session_id); a key's memory.set chunks are shared by all of them, and a caller bounded
    to one user learns nothing of another's rows from them. A row counts when it is live,
    not expired, inside its validity, of a served status and embedded (a searchable type,
    not `sensitivity: high`). `memory_type` and `value` (the stored JSON), once per distinct
    pair. Sequentially consistent, since a delete decides on the answer. Under Postgres,
    from the authority's heads, `besides` included: its head is the delete's tombstone
    unless a write landed above it, which ClickHouse may not hold yet. The rows are read
    whatever the request's label scope admits, so in an org that may hold one its caller is
    not served the request holds its store figures back
    (`request_work.withhold_store_parts_in`)."""
    await request_work.withhold_store_parts_in(org)
    if pg.enabled():
        now = naive_utc_now()
        served = set(served_statuses())
        heads = await pg_memory.live_key_heads(org, namespace, [memory_key], scope=scope)
        pairs = {
            (str(h["memory_type"]), str(h["value"]))
            for h in heads
            if (h.get("expires_at") is None or h["expires_at"] > now)
            and (h.get("valid_to") is None or h["valid_to"] > now)
            and h.get("status") in served
            and h.get("sensitivity") != "high"
            and h["memory_type"] not in NON_SEARCHABLE_TYPES
        }
        return [{"memory_type": t, "value": v} for t, v in sorted(pairs)]
    ch = ch or _default_client()
    agent, user_id, session_id = besides
    params: dict[str, Any] = {
        "org": org,
        "ns": namespace,
        "key": memory_key,
        "agent": agent,
        "uid": user_id,
        "sid": session_id,
        "unsearchable": sorted(NON_SEARCHABLE_TYPES),
    }
    in_scope = scope_and(scope, params)
    return await ch.query_all(
        f"""
        SELECT DISTINCT memory_type, value
        FROM loom.memory FINAL
        PREWHERE org = {{org:String}} AND namespace = {{ns:String}}
             AND memory_key = {{key:String}}
        WHERE tombstoned_at IS NULL
          AND {CURRENT_ROWS}
          AND {served_status_sql()}
          AND sensitivity != 'high'
          AND memory_type NOT IN {{unsearchable:Array(String)}}
          AND (agent, user_id, session_id)
              != ({{agent:String}}, {{uid:String}}, {{sid:String}}){in_scope}
        {_SEQUENTIAL}
        """,
        params=params,
    )


# (namespace, agent, user_id, session_id, memory_key) of a memory row, by the namespace the
# row is stored in (for a labelled row, its target's shadow).
HoldKey = tuple[str, str, str, str, str]


class Hold(NamedTuple):
    """What keeps a memory's rank from moving with its use or its age, and the memory a
    row's newest version is: a fold counts for the row only when it was written for that
    memory (`reinforcement.apply_folded_reinforcement`)."""

    pinned: bool
    held: bool  # under a lock in force, or attested at its current text
    memory_id: str = ""


def hold_key(row: Mapping[str, Any]) -> HoldKey:
    namespace, agent, user_id, session_id, memory_key = (
        str(row.get(c) or "") for c in ("namespace", "agent", "user_id", "session_id", "memory_key")
    )
    return namespace, agent, user_id, session_id, memory_key


async def fetch_holds(
    org: str,
    label: LabelScope,
    idents: Iterable[HoldKey],
    *,
    ch: _Reads,
) -> dict[HoldKey, Hold]:
    """The hold and the memory id of the newest version of each row of `idents`, each in
    the namespace it is stored in among `label`'s names on `loom.memory` (a shadow whose
    sets are read on the reader's own rows alone included, as the fact leg reads it), read
    by the table's sort key without FINAL. A row of the target and one of its shadow under
    the same identity are two rows: a version the reader's labels hide answers for its own
    row alone. Each row's newest version is read by the names alone, so the read holds the
    request's store figures back by `label` (`request_work.withhold_store_parts_under`)."""
    await request_work.withhold_store_parts_under(org, label)
    params: dict[str, Any] = {"org": org, "idents": sorted(set(idents))}
    rows = await query_all_sliced(
        ch,
        f"""
        SELECT namespace, agent, user_id, session_id, memory_key,
               argMax((pinned, {locked_predicate()} OR {attested_sql()}), version) AS hold,
               toString(argMax(memory_id, version)) AS mid
        FROM loom.memory
        WHERE org = {{org:String}} AND {label_scope.key_sql(label, params, table="loom.memory")}
          AND (namespace, agent, user_id, session_id, memory_key)
              IN {{idents:Array(Tuple(String, String, String, String, String))}}
        GROUP BY namespace, agent, user_id, session_id, memory_key
        """,
        params,
        "idents",
    )
    return {hold_key(r): Hold(bool(r["hold"][0]), bool(r["hold"][1]), str(r["mid"])) for r in rows}


async def key_heads_across_sessions(
    org: str,
    namespace: str,
    agent: str,
    user_id: str,
    memory_keys: Sequence[str],
    *,
    scope: ReadFilters,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """The newest version of each of `memory_keys` across the sessions of the identity
    `(org, namespace, agent, user_id)` that `scope` may read, tombstones and every status
    included: `memory_key`, `deleted`, `head_status`, `head_sha256`, `head_sensitivity`,
    `head_valid_to`, and `head_version`, `head_actor` (its writer), `head_input_namespaces`,
    `head_label_set_id` and `head_reach_removed`, which a caller judges under the request's
    label scope.
    Sequentially consistent, since a write decides on the answer; under Postgres, the
    authority's heads. The heads are read whatever the request's label scope admits, so in
    an org that may hold one its caller is not served the request holds its store figures
    back (`request_work.withhold_store_parts_in`)."""
    if not memory_keys:
        return []
    await request_work.withhold_store_parts_in(org)
    if pg.enabled():
        return await pg_memory.key_heads_across_sessions(
            org, namespace, agent, user_id, memory_keys, scope=scope
        )
    ch = ch or _default_client()
    params: dict[str, Any] = {
        "org": org,
        "ns": namespace,
        "agent": agent,
        "uid": user_id,
        "keys": sorted(set(memory_keys)),
    }
    in_scope = scope_and(scope, params)
    return await ch.query_all(
        f"""
        SELECT memory_key,
               argMax(tombstoned_at IS NOT NULL, version) AS deleted,
               argMax(status, version) AS head_status,
               argMax(content_sha256, version) AS head_sha256,
               argMax(sensitivity, version) AS head_sensitivity,
               argMax(tuple(valid_to), version).1 AS head_valid_to,
               max(version) AS head_version,
               argMax(actor, version) AS head_actor,
               argMax(input_namespaces, version) AS head_input_namespaces,
               argMax(label_set_id, version) AS head_label_set_id,
               argMax(reach_removed, version) AS head_reach_removed
        FROM loom.memory
        WHERE org = {{org:String}}
          AND namespace = {{ns:String}}
          AND agent = {{agent:String}}
          AND user_id = {{uid:String}}
          AND memory_key IN {{keys:Array(String)}}{in_scope}
        GROUP BY memory_key
        {_SEQUENTIAL}
        """,
        params=params,
    )


# A live, accepted fact at a key, whoever holds it: the rows a proposal's fact guard refuses
# beside (`key_holds_established_fact`), as `fact_ids_by_keys` and the reflection pass's pick
# read them too.
ESTABLISHED_FACT_SQL: Final = (
    "tombstoned_at IS NULL AND status IN ('active', 'conflicted', 'duplicate')"
)


async def key_holds_established_fact(
    org: str, namespace: str, memory_key: str, *, ch: _CHClient | None = None
) -> bool:
    """Whether any identity of the namespace holds `memory_key` as a live, accepted fact
    (active, conflicted or duplicate) in a row the request reads under either name — the
    guard a proposal write takes. A row the request's label scope leaves out refuses
    nothing: the refusal would say it exists. One statement that stops at the first such
    row, read with sequential consistency: it gates a write; under Postgres, from the
    authority's heads. The condition is tested after the merge, so the read holds the
    request's store figures back by its scope (`request_work.withhold_store_parts_under`)."""
    label = await label_scope.scope(org, [namespace])
    await request_work.withhold_store_parts_under(org, label)
    if pg.enabled():
        return await pg_memory.holds_readable_fact(org, namespace, memory_key)
    params: dict[str, Any] = {"org": org, "key": memory_key}
    names = label_scope.namespaces_sql(
        label_scope.without_requested(label), params, table="loom.memory"
    )
    row = await (ch or _default_client()).query_one(
        f"""
        SELECT 1 FROM loom.memory FINAL
        WHERE org = {{org:String}} AND {names} AND memory_key = {{key:String}}
          AND {ESTABLISHED_FACT_SQL}
        LIMIT 1
        {_SEQUENTIAL if read_your_writes_enabled() else ""}
        """,
        params=params,
    )
    return row is not None


async def keys_holding_facts(
    org: str, namespace: str, keys: Sequence[str], *, ch: _CHClient | None = None
) -> set[str]:
    """The keys of `keys` that any identity of the namespace holds as a live, accepted
    fact (active, conflicted or duplicate), as `fact_ids_by_keys` reads them."""
    return set(await fact_ids_by_keys(org, namespace, keys, ch=ch))


# The sibling keys of one base key `fact_ids_by_keys` returns at most: a keep replaces
# its writer's siblings, so a base key holds few live ones.
_SIBLINGS_READ = 32
# `fact_ids_by_keys`' leg for the sibling keys of the base keys it is given.
_SIBLING_LEG = (
    " OR (match(memory_key, {sibling:String})"
    " AND replaceRegexpOne(memory_key, {sibling:String}, '') IN {bases:Array(String)})"
)


async def fact_ids_by_keys(
    org: str,
    namespace: str,
    keys: Sequence[str],
    *,
    bases: Sequence[str] = (),
    ch: _CHClient | None = None,
) -> dict[str, list[str]]:
    """Each key of `keys`, and each sibling key of a base key of `bases` (the base, `_r`
    and 6 hex digits, `capture_review.is_sibling`), that any identity of the namespace
    holds as a live, accepted fact (active, conflicted or duplicate), with the ids of the
    rows that hold it. Read with sequential consistency: it gates a write; under
    Postgres, from the authority's heads. No key and no base issues no statement. The
    rows are read whatever the request's label scope admits, so in an org that may hold one
    its caller is not served the request holds its store figures back
    (`request_work.withhold_store_parts_in`)."""
    wanted, families = sorted(set(keys)), sorted(set(bases))
    if not wanted and not families:
        return {}
    await request_work.withhold_store_parts_in(org)
    if pg.enabled():
        heads = [
            *await pg_memory.live_key_heads(org, namespace, wanted, scope=WHOLE_NAMESPACE),
            *await pg_memory.live_sibling_heads(org, namespace, families, SIBLING_SUFFIX),
        ]
        held: dict[str, list[str]] = {}
        for h in heads:
            if h.get("status") in LIVE_STATUSES:
                ids = held.setdefault(str(h["memory_key"]), [])
                if str(h["memory_id"]) not in ids:
                    ids.append(str(h["memory_id"]))
        return held
    rows = await (ch or _default_client()).query_all(
        f"""
        SELECT memory_key, groupArray(toString(memory_id)) AS ids
        FROM loom.memory FINAL
        WHERE org = {{org:String}} AND namespace = {{ns:String}}
          AND (memory_key IN {{keys:Array(String)}}{_SIBLING_LEG if families else ""})
          AND {ESTABLISHED_FACT_SQL}
        GROUP BY memory_key
        LIMIT {{n:UInt32}}
        {_SEQUENTIAL if read_your_writes_enabled() else ""}
        """,
        params={
            "org": org,
            "ns": namespace,
            "keys": wanted,
            "n": len(wanted) + _SIBLINGS_READ * len(families),
            **({"sibling": SIBLING_SUFFIX, "bases": families} if families else {}),
        },
    )
    return {str(r["memory_key"]): [str(i) for i in r["ids"]] for r in rows}


# Live rows a key at most: one per identity that holds it.
KIND_HEADS_PER_KEY = 100  # not a setting: the scale bound of one key's identities
# The decoded value's characters a kind head carries, and the stored characters read for
# them: a JSON-encoded value spends escapes on its text.
KIND_HEAD_TEXT_CHARS = 400
# The live, served rows at the keys: a served row has neither expired (a demoted one still
# serves) nor passed its validity (Postgres: `pg_memory._CURRENT`).
_KIND_HEADS_SQL = """
SELECT agent, user_id, session_id, memory_key, toString(memory_id) AS memory_id,
       memory_type, tags, actor, created_at, version, toString(sensitivity) AS sensitivity,
       substringUTF8(value, 1, {chars:UInt32}) AS head_value, reach_removed, source_class,
       namespace, input_namespaces, label_set_id
FROM loom.memory FINAL
WHERE org = {org:String} AND /*label*/
  AND memory_key IN {keys:Array(String)}
  AND tombstoned_at IS NULL
  AND status IN {statuses:Array(String)}
  AND (expires_at IS NULL OR expires_at > now() OR on_expire = 'demote')
  AND (valid_to IS NULL OR valid_to > now())/*scope*/
ORDER BY memory_key, /*first*/agent, user_id, session_id
LIMIT {per:UInt32} BY memory_key
LIMIT {lim:UInt32}"""
# The identity whose row leads its key, before the cut.
_FIRST_SQL = "(agent, user_id, session_id) != {first:Tuple(String, String, String)}, "


def _kind_head(r: dict[str, Any]) -> record_kinds.KindHead:
    """A row read at a namespace's keys, under the namespace it is stored in, a derived
    shadow's with its label set: a read that serves it notes both for its run's record."""
    return record_kinds.KindHead(
        namespace=str(r["namespace"]),
        agent=str(r["agent"]),
        user_id=str(r["user_id"]),
        session_id=str(r["session_id"]),
        memory_key=str(r["memory_key"]),
        memory_id=str(r["memory_id"]),
        memory_type=str(r["memory_type"]),
        tags=tuple(r["tags"]),
        actor=str(r["actor"] or ""),
        created_at=as_aware_utc(r["created_at"]),
        version=int(r["version"]),
        sensitivity=str(r["sensitivity"] or ""),
        # A value cut mid-escape is no JSON: claim_text keeps its raw text.
        text=claim_text(str(r["head_value"]))[:KIND_HEAD_TEXT_CHARS],
        reach_removed=tuple(r.get("reach_removed") or ()),
        source_class=str(r["source_class"]),
        label_set_id=int(r.get("label_set_id") or 0),
    )


async def kind_heads(
    org: str,
    namespace: str,
    keys: Sequence[str],
    *,
    scope: ReadFilters,
    first: tuple[str, str, str] | None = None,
    ch: _CHClient | None = None,
) -> list[record_kinds.KindHead]:
    """The live, served rows at `keys` inside `scope`, of every identity, with their type,
    tags, writer, creation time, removal entries, class and the first 400 characters of
    their value, each under the namespace it is stored in, a derived shadow's row with its
    label set, which a read that serves it notes for its run's record. At most
    `KIND_HEADS_PER_KEY` rows a key, by (agent, user_id, session_id); the row of the
    identity `first` names leads its key, so the cut never drops it. A row the namespace's
    label scope leaves out is not read; a write that derives what it sets from the rows it
    reads calls `kind_heads_for_write`. Under the Postgres authority, the heads it holds in
    the same names under the same condition, filtered, ordered and cut the same way
    (`pg_memory.readable_key_heads`). A caller that writes after reading wraps it in
    `sequential_reads()`. Each row served is noted for the request's audit rows that name
    it (`audit_label.note`). The read holds the request's store figures back by its scope
    (`request_work.withhold_store_parts_under`)."""
    label = await label_scope.scope(org, [namespace])
    await request_work.withhold_store_parts_under(org, label)
    return await _kind_heads(
        org,
        keys,
        label=label_scope.without_requested(label),
        scope=scope,
        first=first,
        ch=ch,
        served=True,
    )


async def kind_heads_for_write(
    org: str,
    namespace: str,
    keys: Sequence[str],
    *,
    first: tuple[str, str, str] | None = None,
    ch: _CHClient | None = None,
) -> list[record_kinds.KindHead]:
    """The rows `kind_heads` reads over the whole namespace, none left out by the
    request's label scope: a hypothesis's status is the namespace's, so its recompute
    (`kind_status`) reads every row it sets and every experiment that may assess it,
    whoever asked, and counts an experiment for a row by the removal entries both carry
    (`record_kinds.assesses`). A read that serves rows calls `kind_heads`. What it reads
    follows rows its caller may not be served, so in an org that may hold one the request
    holds its store figures back (`request_work.withhold_store_parts_in`)."""
    await request_work.withhold_store_parts_in(org)
    return await _kind_heads(
        org,
        keys,
        label=label_scope.every_row(namespace),
        scope=WHOLE_NAMESPACE,
        first=first,
        ch=ch,
        served=False,
    )


async def _kind_heads(
    org: str,
    keys: Sequence[str],
    *,
    label: LabelScope,
    scope: ReadFilters,
    first: tuple[str, str, str] | None,
    ch: _CHClient | None,
    served: bool,
) -> list[record_kinds.KindHead]:
    """`kind_heads`' read under `label`, in the names it reads: its namespace and the shadow
    whose sets it reads. `served` notes each row (`audit_label.note`), for a read whose rows
    the request is served."""
    wanted = sorted({k for k in keys if k})
    if not wanted:
        return []
    chars = KIND_HEAD_TEXT_CHARS * 3
    if pg.enabled():
        heads = await pg_memory.readable_key_heads(
            org, wanted, label=label, scope=scope, first=first, per=KIND_HEADS_PER_KEY
        )
        rows = [{**r, "head_value": str(r["value"])[:chars]} for r in heads]
    else:
        params: dict[str, Any] = {
            "org": org,
            "keys": wanted,
            "statuses": sorted(SERVED_STATUSES),
            "chars": chars,
            "per": KIND_HEADS_PER_KEY,
            "lim": KIND_HEADS_PER_KEY * len(wanted),
            **({"first": first} if first else {}),
        }
        sql = (
            label_scope.fill(_KIND_HEADS_SQL, label, params, table="loom.memory")
            .replace("/*scope*/", scope_and(scope, params))
            .replace("/*first*/", _FIRST_SQL if first else "")
        )
        rows = await query_all_sliced(ch or _default_client(), sql, params, "keys")
    if served:
        for r in rows:
            audit_label.note({**r, "org": org})
    return [_kind_head(r) for r in rows]


# not settings: a user's experiment keys read in one namespace, and the namespaces read
EXPERIMENT_KEYS_PER_NAMESPACE = 10_000
EXPERIMENT_NAMESPACES = 10_000
# The keys of a user's experiment rows, by namespace, for the erasure step that sets again
# the status of the hypotheses they assessed. No FINAL: any version the user wrote names a
# key, a deleted one included, since its edges may still have assessed. The memory
# tombstone's predicate (`user_id` as stored), so it finds the rows that step deleted.
_EXPERIMENT_KEYS_OF_USER_SQL = f"""
        SELECT namespace, groupUniqArray({EXPERIMENT_KEYS_PER_NAMESPACE})(memory_key) AS keys
        FROM loom.memory
        WHERE org = {{org:String}} AND user_id = {{uid:String}} AND memory_type = 'experiment'
        GROUP BY namespace
        LIMIT {EXPERIMENT_NAMESPACES}
        """


async def experiment_keys_of_user(
    org: str, user_id: str, *, ch: _CHClient | None = None
) -> list[tuple[str, list[str]]]:
    """Each namespace of `org` where `user_id` wrote an experiment row, with the keys of
    those rows (at most EXPERIMENT_KEYS_PER_NAMESPACE)."""
    rows = await (ch or _default_client()).query_all(
        _EXPERIMENT_KEYS_OF_USER_SQL, {"org": org, "uid": user_id}
    )
    return [(str(r["namespace"]), sorted(map(str, r["keys"]))) for r in rows]


async def rows_at_keys(
    org: str,
    namespace: str,
    memory_keys: Sequence[str],
    *,
    label: LabelScope,
    served: LabelScope | None = None,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """What the namespace holds at each of `memory_keys`, in at most one row a key per
    name `label` reads and one more: the namespace's own rows (no agent, user or
    session) first, live ones before deleted ones, then rows of other identities, live
    ones before deleted ones. Tombstones and every status are included, with no value:
    the identity, `memory_id`, `status`, `duplicate_of`, `tombstoned_at`, the stored
    `content_sha256` and the copy lineage. ClickHouse's rows under either authority:
    under the Postgres authority the caller reads inside the barrier
    (`pg_validation.published_reads`), which reads sequentially when a write is recent.
    The own row under each name and one row of another identity tell whether the key is
    free, whatever number of agents, users and sessions hold it, so the answer never
    exceeds that many rows a key. Only rows `label` admits: a write that asks whether a
    key is free passes the plain scope of the names it decides on, which leaves no row
    out, and a read that serves a key passes the request's. A write that decides on every
    row and answers its caller passes the caller's scope as `served` too: each row then
    says in `served` whether that scope admits it, beside the name it is stored under and
    its label columns, for the audit row of a call that a row it was not served decided,
    and of the live rows of other identities one that scope admits comes first, so a
    caller that judges the key less the rows it is not served still finds a live one it
    reads. The read holds the request's store figures back by `label`
    (`request_work.withhold_store_parts_under`): a plain one where the org may hold a
    labelled row. No key, no statement and no hold."""
    keys = sorted({k for k in memory_keys if k})
    if not keys:
        return []
    await request_work.withhold_store_parts_under(org, label)
    sequential = read_your_writes_enabled() and not pg.enabled()
    params: dict[str, Any] = {"org": org, "keys": keys}
    label = label_scope.without_requested(label)
    per_key = len(label_scope.read_names(label, table="loom.memory")) + 1
    admitted = served_first = ""
    if served is not None:
        term = label_scope.namespaces_sql(served, params, prefix="sv", table="loom.memory")
        admitted = f", namespace, label_set_id, input_namespaces, reach_removed, {term} AS served"
        served_first = ", served DESC"
    sql = f"""
        SELECT memory_id, agent, user_id, session_id, memory_key, status, duplicate_of,
               tombstoned_at, content_sha256, cross_promoted_from_memory_id,
               cross_promoted_from_namespace{admitted}
        FROM loom.memory FINAL
        WHERE org = {{org:String}} AND /*label*/
          AND memory_key IN {{keys:Array(String)}}
        ORDER BY memory_key, (agent, user_id, session_id) = ('-', '-', '-') DESC,
                 tombstoned_at IS NULL DESC{served_first}
        LIMIT {per_key} BY memory_key
        {_SEQUENTIAL if sequential else ""}
        """
    sql = label_scope.fill(sql, label, params, table="loom.memory")
    rows = await (ch or _default_client()).query_all(sql, params=params)
    for r in rows:
        r["content_sha256"] = hash_text(r.get("content_sha256"))
        if served is not None:
            r["served"] = bool(r["served"])
    return rows


# The heads read for one slice of keys: every session can write one at a shared key. More
# than these raise, since a head left out would read as a deleted memory.
_HEADS_MAX = 20_000  # not a setting: a scale bound
# Each writer's newest row at some keys, whatever its status, in one namespace or more.
_HEADS_AT_KEYS_SQL = f"""
        SELECT namespace, memory_key,
               argMax(toString(memory_id), version) AS mid,
               max(version) AS head_version,
               argMax(toString(status), version) AS head_status,
               argMax(content_sha256, version) AS head_sha,
               -- argMax skips NULLs: take it over the flag, or a restored row reads deleted.
               argMax(tombstoned_at IS NOT NULL OR ifNull(expires_at <= now(), 0), version)
                   AS gone,
               argMax(pinned, version) AS head_pinned,
               argMax({attested_sql()}, version) AS head_verified/*newest_label*//*newest_writer*/
        FROM loom.memory
        WHERE org = {{org:String}} AND /*key*/ AND memory_key IN {{keys:Array(String)}}
        GROUP BY namespace, memory_key, agent, user_id, session_id
        HAVING /*label*/
        LIMIT {{lim:UInt32}}
        """


async def heads_at_keys(
    org: str, namespaces: Sequence[str], keys: Sequence[str], *, ch: _CHClient | None = None
) -> dict[tuple[str, str], list[Head]]:
    """{(namespace, key): every writer's head} of `keys` in `namespaces`. ClickHouse's rows
    under either authority: under the Postgres authority the caller reads inside
    `pg_validation.published_reads`. Raises past `_HEADS_MAX`. The heads are judged after
    every version at the keys is read, so the read holds the request's store figures back
    by its scope (`request_work.withhold_store_parts_under`)."""
    params: dict[str, Any] = {"org": org, "keys": sorted(set(keys))}
    label = await label_scope.scope(org, namespaces)
    await request_work.withhold_store_parts_under(org, label)
    sql = label_scope.fill(
        _HEADS_AT_KEYS_SQL, label_scope.without_requested(label), params, table="loom.memory"
    )
    heads: dict[tuple[str, str], list[Head]] = {}
    rows = await query_all_sliced(ch or _default_client(), sql, params, "keys", ceiling=_HEADS_MAX)
    for r in rows:
        heads.setdefault((str(r["namespace"]), str(r["memory_key"])), []).append(
            Head(
                memory_id=str(r["mid"]),
                version=int(r["head_version"]),
                status=str(r["head_status"]),
                content_sha256=hash_text(r["head_sha"]),
                gone=bool(r["gone"]),
                pinned=bool(r["head_pinned"]),
                verified=bool(r["head_verified"]),
            )
        )
    return heads


async def served_heads_holding(
    org: str,
    namespace: str,
    said: Sequence[tuple[str, str]],
    *,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """The live, served row of each `(memory_key, content_sha256)` pair of `said` that some
    identity of the namespace holds, and of each key of `said` a row that stores no hash
    (`content_sha256` '' or the column's '0', read as ''), one row each (the namespace's
    own row first): its key, stored hash, `agent`, `memory_id` and `version`, with no
    value, inside the namespace's label scope. ClickHouse's rows under either authority.
    The read holds the request's store figures back by its scope
    (`request_work.withhold_store_parts_under`)."""
    pairs = sorted(set(said))
    if not pairs:
        return []
    keys = sorted({key for key, _ in pairs})
    params: dict[str, Any] = {
        "org": org,
        "keys": keys,
        "pairs": pairs,
        "n": len(pairs) + len(keys),
    }
    label = await label_scope.scope(org, [namespace])
    await request_work.withhold_store_parts_under(org, label)
    in_label = label_scope.namespaces_sql(
        label_scope.without_requested(label), params, table="loom.memory"
    )
    rows = await (ch or _default_client()).query_all(
        f"""
        SELECT memory_key, if(content_sha256 IN ('', '0'), '', toString(content_sha256)) AS sha,
               agent, memory_id, version
        FROM loom.memory FINAL
        WHERE org = {{org:String}} AND {in_label}
          AND memory_key IN {{keys:Array(String)}}
          AND ((memory_key, content_sha256) IN {{pairs:Array(Tuple(String, String))}}
               OR content_sha256 IN ('', '0'))
          AND {served_status_sql()} AND tombstoned_at IS NULL
        ORDER BY memory_key, sha, (agent, user_id, session_id) = ('-', '-', '-') DESC
        LIMIT 1 BY memory_key, sha
        LIMIT {{n:UInt32}}
        """,
        params=params,
    )
    for r in rows:
        r["content_sha256"] = hash_text(r.pop("sha"))
    return rows


async def pending_heads_by_keys(
    org: str,
    namespace: str,
    memory_keys: Sequence[str],
    *,
    cap: int,
    status: str = "proposed",
    unambiguous_only: bool = False,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """Every live row in `status` (pending proposals by default; `rejected` for a reopen)
    under `memory_keys`, of every identity of the namespace: the key columns, the stored
    `content_sha256`, the writer's `actor` and the row's `source_class`, with no value. At
    most `cap + 1` rows, so the caller can tell that the keys hold more than `cap`.
    Sequentially consistent, since a decision is written from the answer; under Postgres,
    the authority's heads, which are whole rows. Publication excludes ambiguous
    keys before applying the cap so their identities cannot displace other keys. The rows
    are read whatever the request's label scope admits, so in an org that may hold one its
    caller is not served the request holds its store figures back
    (`request_work.withhold_store_parts_in`)."""
    keys = sorted({k for k in memory_keys if k})
    if not keys:
        return []
    await request_work.withhold_store_parts_in(org)
    if pg.enabled():
        rows = await pg_memory.live_key_heads(
            org, namespace, keys, scope=WHOLE_NAMESPACE, status=status
        )
        if unambiguous_only:
            counts = Counter(r["memory_key"] for r in rows)
            rows = [r for r in rows if counts[r["memory_key"]] == 1][: cap + 1]
    else:
        ch = ch or _default_client()
        unique = "QUALIFY count() OVER (PARTITION BY memory_key) = 1" if unambiguous_only else ""
        rows = await ch.query_all(
            f"""
            SELECT {_LOCATE_COLUMNS}, content_sha256, actor, source_class
            FROM loom.memory FINAL
            WHERE org = {{org:String}}
              AND namespace = {{ns:String}}
              AND memory_key IN {{keys:Array(String)}}
              AND tombstoned_at IS NULL
              AND status = {{status:String}}
            {unique}
            LIMIT {{cap:UInt32}}
            {_SEQUENTIAL if read_your_writes_enabled() else ""}
            """,
            params={"org": org, "ns": namespace, "keys": keys, "status": status, "cap": cap + 1},
        )
    for r in rows:
        r["content_sha256"] = hash_text(r.get("content_sha256"))
    return rows


async def whole_rows(
    org: str,
    namespace: str,
    heads: Sequence[dict[str, Any]],
    *,
    ch: _CHClient | None = None,
) -> dict[str, MemoryRow]:
    """The whole row of each located head, by memory id, for a caller that writes a
    version from it: read by its exact (memory_id, version) without FINAL, sequentially
    consistent. A head that is whole already (the Postgres authority's) is not read
    again. The pairs are read by the scope's names alone, so the read holds the request's
    store figures back by its scope (`request_work.withhold_store_parts_under`)."""
    if not heads:
        return {}
    if all(_is_full_row(h) for h in heads):
        return {str(h["memory_id"]): _hydrate(h) for h in heads}
    ch = ch or _default_client()
    params: dict[str, Any] = {
        "org": org,
        "pairs": [(str(h["memory_id"]), int(h["version"])) for h in heads],
    }
    label = await label_scope.scope(org, [namespace])
    await request_work.withhold_store_parts_under(org, label)
    label = label_scope.without_requested(label)
    fetched = await ch.query_all(
        label_scope.fill(_BULK_FETCH_WHOLE_SQL, label, params, table="loom.memory")
        + f"\n        {_SEQUENTIAL}",
        params=params,
    )
    return {str(r["memory_id"]): _hydrate(r) for r in fetched}


async def actors_by_key(
    org: str,
    keys: Sequence[tuple[str, str]],
    *,
    scope: ReadFilters,
    ch: _CHClient | None = None,
) -> dict[tuple[str, str], list[dict[str, str]]]:
    """The live rows under each (namespace, memory_key), read inside `scope`, as
    `{agent, user_id, session_id, actor}`: one entry per row, so a caller labels a recalled
    item with the writer of the row it came from, not every writer of the key. Rows with
    no recorded actor are left out, and so are the rows the label scope leaves out, after
    the merge, and the read holds the request's store figures back by its scope
    (`request_work.withhold_store_parts_under`)."""
    if not keys:
        return {}
    ch = ch or _default_client()
    params: dict[str, Any] = {"org": org, "keys": sorted({(str(n), str(k)) for n, k in keys})}
    label = await label_scope.scope(org, sorted({target_of(str(n)) for n, _ in keys}))
    await request_work.withhold_store_parts_under(org, label)
    in_label = label_scope.namespaces_sql(
        label_scope.without_requested(label), params, table="loom.memory"
    )
    where = [
        "org = {org:String}",
        in_label,
        "(namespace, memory_key) IN {keys:Array(Tuple(String, String))}",
        "tombstoned_at IS NULL",
        "actor != ''",
        *scope_where(scope, params),
    ]
    rows = await ch.query_all(
        f"""
        SELECT namespace, memory_key, agent, user_id, session_id, actor
        FROM loom.memory FINAL
        WHERE {" AND ".join(where)}
        """,
        params=params,
    )
    out: dict[tuple[str, str], list[dict[str, str]]] = {}
    for r in rows:
        row = {c: str(r[c]) for c in ("agent", "user_id", "session_id", "actor")}
        out.setdefault((str(r["namespace"]), str(r["memory_key"])), []).append(row)
    return out


async def session_writers(
    keys: Sequence[tuple[str, str, str, str, str]], *, ch: _CHClient | None = None
) -> dict[tuple[str, str, str, str, str], str]:
    """The principal writer (`actor`) of each session's newest live memory version, by
    (org, namespace, agent, user_id, session_id): whom a job's model call over the
    session is for. FINAL, so a deleted memory or a replaced version names no one, and
    by `version`, which every write stamps (an update keeps `created_at`). A pipeline's
    own actor names no principal and is passed over; a session whose memories record
    none is absent. Every row of each session is read whatever any label scope admits, so
    where one may be a row its caller is not served the request holds its store figures
    back (`request_work.withhold_store_parts_in`)."""
    from server.memory.domain.provenance import CLI_ACTOR_PREFIX, PIPELINE_ACTORS

    if not keys:
        return {}
    for org in sorted({str(k[0]) for k in keys}):
        await request_work.withhold_store_parts_in(org)
    ch = ch or _default_client()
    out: dict[tuple[str, str, str, str, str], str] = {}
    for part in chunks(sorted({tuple(str(x) for x in k) for k in keys})):
        out.update(await _session_writers(ch, part, PIPELINE_ACTORS, CLI_ACTOR_PREFIX))
    return out


async def _session_writers(
    ch: _CHClient, keys: list[tuple[str, ...]], pipeline: frozenset[str], cli: str
) -> dict[tuple[str, str, str, str, str], str]:
    rows = await ch.query_all(
        """
        SELECT org, namespace, agent, user_id, session_id,
               argMaxIf(actor, version,
                        actor != '' AND NOT has({pipeline:Array(String)}, actor)
                        AND NOT startsWith(actor, {cli:String})) AS writer
        FROM loom.memory FINAL
        WHERE (org, namespace, agent, user_id, session_id)
              IN {keys:Array(Tuple(String, String, String, String, String))}
          AND tombstoned_at IS NULL
        GROUP BY org, namespace, agent, user_id, session_id
        """,
        params={"keys": keys, "pipeline": sorted(pipeline), "cli": cli},
    )
    out: dict[tuple[str, str, str, str, str], str] = {}
    for r in rows:
        if writer := str(r.get("writer") or ""):
            out[(r["org"], r["namespace"], r["agent"], r["user_id"], r["session_id"])] = writer
    return out


async def get_many_by_keys(
    identity: Identity,
    memory_keys: list[str],
    *,
    scope: ReadFilters,
    ch: _CHClient | None = None,
    strong: bool = False,
    exclude_high_sensitivity: bool = False,
    max_value_chars: int | None = None,
    own_kept: OwnKept | None = None,
) -> list[MemoryRow]:
    """Bulk read under one identity tuple: locates N keys in one statement, then fetches the
    located rows by `(memory_id, version)`. Under Postgres the authority's heads
    (`pg_memory.heads_for_identity`), so a write ClickHouse has not published reads as
    memory.get reads it.

    Used by memory.bulk_get, by procedure.match and procedure.list for their
    candidate bodies, by a search's `bodies="unit"` read, by the extraction
    prompt's and by memory.proposals'. Tombstoned rows are filtered out. Empty
    `memory_keys` → empty result, no CH call. `exclude_high_sensitivity`
    (the procedure, search-body and extraction-prompt reads) leaves 'high'
    rows out of the locate, so under an open axis the newest other row of
    the key answers instead. `max_value_chars` bounds the aggregate stored body
    length before hydration; exceeding it raises TimeoutError for optional reads.

    A key written again while the read runs is returned at the version the read last
    located (`fetch_located`), and a deleted one is left out; a key written again
    before every fetch raises BackendUnavailableError. `own_kept`: the caller's own kept
    rows beside the identity's user (`user_sql`), as `get_by_key` reads them. The read
    holds the request's store figures back by its scope
    (`request_work.withhold_store_parts_under`).
    """
    if not memory_keys:
        return []
    label = await label_scope.scope(identity.org, [identity.namespace])
    await request_work.withhold_store_parts_under(identity.org, label)
    if pg.enabled():
        heads = await pg_memory.heads_for_identity(
            (
                identity.org,
                identity.namespace,
                identity.agent,
                identity.user_id,
                identity.session_id,
            ),
            memory_keys,
            scope=scope,
            exclude_high_sensitivity=exclude_high_sensitivity,
            # A strong read feeds a write (memory.touch may extend the window) and sees it.
            retained_only=not strong,
            own_kept=own_kept,
        )
        return _hydrate_bulk(list(heads.values()), max_value_chars)
    ch = ch or _default_client()
    # Locate the heads (key columns only) under
    # FINAL, then fetch the rows by their exact (memory_id, version) without
    # FINAL — 19 MB → about 1 MB for twenty keys on a namespace of 5 KB values.
    body, params = _keys_locate(
        identity,
        memory_keys,
        label=label,
        scope=scope,
        strong=strong,
        exclude_high_sensitivity=exclude_high_sensitivity,
        columns=f"{_LOCATE_COLUMNS}, created_at",
        own_kept=own_kept,
    )
    rows = await _located(ch, body, params, memory_keys, strong=strong)
    if not rows:
        return []
    # `strong`: the heads feed a write — memory.touch writes
    # a version row from each — so the fetch takes whole rows (every column
    # the builder carries forward), never bulk_get's subset: a missing column
    # is zeroed or refused. Same pairs, no FINAL.
    whole = _BULK_FETCH_WHOLE_SQL + (
        f"\n        {_SEQUENTIAL}" if read_your_writes_enabled() else ""
    )
    fetch_sql = whole if strong else _BULK_FETCH_SQL

    async def fetch(heads: list[dict[str, Any]]) -> list[dict[str, Any]]:
        pairs = [(str(r["memory_id"]), int(r["version"])) for r in heads]
        fetch_params: dict[str, Any] = {"org": identity.org, "pairs": pairs}
        return await ch.query_all(
            label_scope.fill(fetch_sql, label, fetch_params, table="loom.memory"),
            params=fetch_params,
        )

    async def relocate(keys: list[str]) -> list[dict[str, Any]]:
        # The locate itself, for the keys the fetch left out, sequentially consistent as
        # for any miss of this read: a replica that trails names no head for a live key.
        sql = _sequential(body) if read_your_writes_enabled() else body
        return await ch.query_all(sql, params=params | {"keys": keys})

    # A key written again between the two statements is fetched at its newer head.
    fetched = await fetch_located(rows, fetch=fetch, relocate=relocate)
    order = {r["memory_key"]: i for i, r in enumerate(rows)}
    fetched.sort(key=lambda r: order.get(r["memory_key"], len(order)))
    return _hydrate_bulk(fetched, max_value_chars)


async def head_versions_by_keys(
    identity: Identity,
    memory_keys: list[str],
    *,
    scope: ReadFilters,
    exclude_high_sensitivity: bool = False,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]] | None:
    """The head `get_many_by_keys` answers for each of `memory_keys` under ClickHouse, by
    its key columns alone: `memory_key`, `version`, `redacted` (whether a redaction
    rewrote it at that version) and `status`. A version row changes in place only by a
    redaction, so a head at a version read before, and not redacted, holds the value it
    held then. None under the Postgres authority, whose heads a ClickHouse copy can
    trail: the caller reads them whole with `get_many_by_keys`."""
    if pg.enabled():
        return None
    if not memory_keys:
        return []
    ch = ch or _default_client()
    label = await label_scope.scope(identity.org, [identity.namespace])
    await request_work.withhold_store_parts_under(identity.org, label)
    body, params = _keys_locate(
        identity,
        memory_keys,
        label=label,
        scope=scope,
        strong=False,
        exclude_high_sensitivity=exclude_high_sensitivity,
        columns="memory_key, version, redacted_at IS NOT NULL AS redacted, status",
    )
    return await _located(ch, body, params, memory_keys, strong=False)


# What a write's label reads of a memory it cites: the head's namespace and label columns.
_LABEL_HEAD_COLUMNS = (
    "memory_key",
    "namespace",
    "label_set_id",
    "input_namespaces",
    "reach_removed",
)


async def label_heads_by_keys(
    identity: Identity,
    memory_keys: list[str],
    *,
    scope: ReadFilters,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """The head `get_many_by_keys` answers for each of `memory_keys`, by its namespace and
    label columns alone (`_LABEL_HEAD_COLUMNS`), located with sequential consistency as for
    a read that feeds a write: a write's label reads the memories it cites, so each
    statement is a decision statement. Under the Postgres authority from the authority's
    heads."""
    if not memory_keys:
        return []
    with query_step_tag("label_heads"), decision_reads():
        if pg.enabled():
            rows = await get_many_by_keys(identity, memory_keys, scope=scope, strong=True)
            return [{c: getattr(r, c) for c in _LABEL_HEAD_COLUMNS} for r in rows]
        label = await label_scope.scope(identity.org, [identity.namespace])
        await request_work.withhold_store_parts_under(identity.org, label)
        body, params = _keys_locate(
            identity,
            memory_keys,
            label=label,
            scope=scope,
            strong=True,
            exclude_high_sensitivity=False,
            columns=", ".join(_LABEL_HEAD_COLUMNS),
        )
        return await _located(ch or _default_client(), body, params, memory_keys, strong=True)


# The key, version and label columns of each head of the cited keys in a derived shadow,
# under every identity the request reads and under any label.
_CITED_ROWS_SQL = """
        SELECT DISTINCT namespace, memory_key, version, label_set_id, input_namespaces,
               reach_removed
        FROM loom.memory FINAL
        WHERE org = {org:String}
          AND namespace = {shadow:String}
          AND memory_key IN {keys:Array(String)}
          AND tombstoned_at IS NULL
          AND label_set_id != 0
          /*scope*/
        LIMIT {lim:UInt32}
    """
# The cited heads' rows one write's label reads in one shadow. More raise: a row left out
# could be a head whose label the write must carry.
_CITED_ROWS_MAX = 20_000  # not a setting: a scale bound


async def label_rows_by_keys(
    org: str,
    shadow: str,
    memory_keys: list[str],
    *,
    scope: ReadFilters,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """The distinct key, version and label columns (`namespace`, `memory_key`, `version`,
    `label_set_id`, `input_namespaces`, `reach_removed`) of the heads of `memory_keys` in
    the derived shadow `shadow`, under any identity `scope` reads and under any label: the
    cited heads whose sets a write's label checks, and whose removals decide whether it
    reads them (`namespace_labels.citing`), and by key and version whether a head was
    stored since. Located with sequential consistency in a decision statement, as
    `label_heads_by_keys` locates the heads; under the Postgres authority from the
    authority's heads. Raises `RuntimeError` past `_CITED_ROWS_MAX` rows, which the write
    refuses as unread."""
    if not memory_keys:
        return []
    with query_step_tag("cited_label_rows"), decision_reads():
        if pg.enabled():
            return await pg_memory.cited_label_rows(
                org, shadow, memory_keys, scope=scope, cap=_CITED_ROWS_MAX
            )
        params: dict[str, Any] = {
            "org": org,
            "shadow": shadow,
            "keys": memory_keys,
            "lim": _CITED_ROWS_MAX + 1,
        }
        sql = _CITED_ROWS_SQL.replace("/*scope*/", scope_and(scope, params))
        if read_your_writes_enabled():
            sql = _sequential(sql)
        rows = await (ch or _default_client()).query_all(sql, params=params)
    if len(rows) > _CITED_ROWS_MAX:
        raise RuntimeError(f"the cited keys hold more than {_CITED_ROWS_MAX} heads in a shadow")
    return [
        {
            "namespace": str(r["namespace"]),
            "memory_key": str(r["memory_key"]),
            "version": int(r["version"]),
            "label_set_id": int(r["label_set_id"]),
            "input_namespaces": [str(e) for e in r["input_namespaces"] or ()],
            "reach_removed": [str(e) for e in r["reach_removed"] or ()],
        }
        for r in rows
    ]


def _keys_locate(
    identity: Identity,
    memory_keys: list[str],
    *,
    label: LabelScope,
    scope: ReadFilters,
    strong: bool,
    exclude_high_sensitivity: bool,
    columns: str,
    own_kept: OwnKept | None = None,
) -> tuple[str, dict[str, Any]]:
    """The statement that locates the head `get_many_by_keys` answers for each of
    `memory_keys` under `label` (a head it leaves out answers no key), selecting
    `columns`, and its parameters; with `own_kept`, a named user's read takes the
    caller's own kept rows beside it (`user_sql`). Every read that must pick the row that
    read serves builds from it, so the two cannot pick apart."""
    # agent="*" is the documented wildcard — fan out across agents (mirrors
    # search_sql.py); procedure.match relies on it. The "-" sentinel stays a
    # literal match (it's a real stored agent value, not a wildcard).
    params: dict[str, Any] = {"org": identity.org, "keys": memory_keys}
    own_kept = own_kept_read(own_kept, label, identity.namespace)
    agent_clause = ""
    wildcard_agent = identity.agent == "*"
    if not wildcard_agent:
        agent_clause = "AND agent = {agent:String}"
        params["agent"] = identity.agent
    # user_id="*" opens the user axis the same way: memory.demonstrate
    # resolves examples written by every user. Under the wildcard agent the
    # unset ("-") user and session
    # axes open too, as `get_by_key` reads them — agent="*" is the
    # namespace-wide lookup, so a row written under a real user_id or
    # session_id is found by bulk_get as it is by memory.get. A pinned
    # (non-sentinel) user_id or session_id still filters.
    user_clause = ""
    if identity.user_id != "*" and not (wildcard_agent and identity.user_id == "-"):
        user_clause = "AND " + user_sql(identity.user_id, identity.namespace, own_kept, params)
    # session_id="*" is the same wildcard on the session axis:
    # the extraction pipeline resolves the rows its vector hits name across
    # every earlier session of the identity, not only the one being written.
    session_clause = ""
    if identity.session_id != "*" and not (wildcard_agent and identity.session_id == "-"):
        session_clause = "AND session_id = {sid:String}"
        params["sid"] = identity.session_id
    # With any axis open, several identities may hold the same key, and a key may hold a
    # head under the namespace and one under a shadow the request reads: one row per key
    # answers, picked as `get_by_key` picks it (`WILDCARD_KEY_ORDER`), so memory.bulk_get
    # answers each key as memory.get does.
    first = _USER_FIRST if own_kept is not None and user_clause else ""
    pick_clause = (
        f"ORDER BY memory_key ASC, {first}{WILDCARD_KEY_ORDER} LIMIT 1 BY memory_key"
        if not (agent_clause and user_clause and session_clause)
        or label_scope.reads_shadows(label, [identity.namespace], table="loom.memory")
        else ""
    )
    session_clause += scope_and(scope, params)
    if exclude_high_sensitivity:
        session_clause += " AND sensitivity != 'high'"
    if not strong:
        # This read leaves out a 'high' row past its retention window, before one row
        # per key is picked, so it hides no other identity's live row of the key. A
        # strong read feeds a write (memory.touch may extend that window) and still sees
        # it.
        session_clause += (
            " AND NOT (sensitivity = 'high' AND expires_at IS NOT NULL AND expires_at <= now())"
        )
    body = f"""
        SELECT {columns}
        FROM loom.memory FINAL
        WHERE org = {{org:String}}
          AND {label_scope.namespaces_sql(label, params, table="loom.memory")}
          AND memory_key IN {{keys:Array(String)}}
          AND tombstoned_at IS NULL
          {agent_clause}
          {user_clause}
          {session_clause}
        {pick_clause}
    """
    return body, params


async def _located(
    ch: _CHClient,
    body: str,
    params: dict[str, Any],
    memory_keys: list[str],
    *,
    strong: bool,
) -> list[dict[str, Any]]:
    """The rows the locate `body` answers. `strong`: the heads feed a write, so locate
    them with sequential consistency first, as `_point_lookup` does for one key."""
    sequential_sql = _sequential(body)
    locate_sql = sequential_sql if strong and read_your_writes_enabled() else body
    rows = await ch.query_all(locate_sql, params=params)
    # A bulk read that follows bulk writes (the OKF exporter, set_from_messages
    # → bulk_get) can miss SOME keys on a lagging replica. Same rule as
    # _point_lookup: when fewer distinct keys came back than were asked for,
    # read once more with sequential consistency. Keys the caller never wrote
    # cost that one extra read; correctness of the ones it did wins.
    wanted = {k for k in memory_keys if k}
    # A strong read located them sequentially already: its miss is final.
    if len({r["memory_key"] for r in rows}) < len(wanted) and not strong and _reads_a_miss_again():
        again = await ch.query_all(sequential_sql, params=params)
        # A consistent read can only add rows; never let it shrink the answer.
        if len(again) >= len(rows):
            rows = again
    return rows


def _sequential(locate: str) -> str:
    """The locate `locate` read with sequential consistency."""
    return f"{locate}\n            {_SEQUENTIAL}"


def _hydrate_bulk(rows: list[dict[str, Any]], max_value_chars: int | None) -> list[MemoryRow]:
    """An optional read's body budget is checked before JSON decoding and hashing."""
    if max_value_chars is not None:
        remaining = max_value_chars
        for row in rows:
            raw = row.get("value")
            if not isinstance(raw, (str, bytes)):
                # The budget applies to stored bytes, never to a serialization we just made.
                raise TimeoutError
            remaining -= len(raw)
            if remaining < 0:
                raise TimeoutError
    return [_hydrate(r) for r in rows]


# The bulk read's second statement — the located
# (memory_id, version) pairs, read without FINAL. (memory_key, version) is
# not unique in a namespace: the same key lives under several identities, and
# one write can stamp one version on rows of several identities
# (apply_entities_batch). memory_id names one identity's key, so a pair names
# one write and `LIMIT 1 BY` only guards an insert that was retried. The namespace
# names alone (`/*key*/`), as `_BULK_FETCH_WHOLE_SQL` takes them.
_BULK_FETCH_SQL = """
        SELECT
            memory_id,
            org, namespace, agent, user_id, session_id,
            memory_key, memory_type, value, confidence, version, pinned, pinned_by,
            created_at, updated_at, expires_at, on_expire, expire_reason,
            valid_at, valid_to, temporal_anchor, temporal_confidence,
            status, requires_review, run_id, source_trace, source_resource_id, char_limit,
            tags, entities, files,
            content_sha256, duplicate_of, superseded_by, recall_count, last_recalled_at,
            verified_by, verified_at, verified_sha256, verified_via, confirmed_at, sensitivity,
            actor, source_class, lock_mode, lock_reason, lock_until, locked_by, locked_at,
            label_set_id, input_namespaces, reach_removed
        FROM loom.memory
        WHERE org = {org:String}
          AND /*key*/
          AND (memory_id, version) IN {pairs:Array(Tuple(UUID, UInt64))}
        LIMIT 1 BY memory_id, version
    """


class EvidenceMarks(NamedTuple):
    """What the rows behind a namespace's raw chunks and digests say of them."""

    high: set[str]  # the keys with any version labelled 'high'
    own: set[str]  # the keys every version of which holds one of Loom's own classes


async def evidence_marks(
    org: str, namespace: str, keys: Sequence[str], *, ch: _CHClient | None = None
) -> EvidenceMarks:
    """Of `keys`, live or deleted, under any memory id (a key deleted and written again
    gets a new one): those with any version labelled 'high', and those every version of
    which holds one of Loom's own classes (a class of `SOURCE_CLASSES` outside
    `UNTRUSTED_CLASSES`; an empty one is none). The raw chunks and digests behind a key
    may hold the text of any of its versions. memory_key follows the identity columns in
    loom.memory_versions' sort key, so this reads the namespace's memory_key, sensitivity
    and source_class columns. A guard: every version of the namespace's names counts, one
    the request may not read too, so the read holds the request's store figures back by
    its scope (`request_work.withhold_store_parts_under`)."""
    if not keys:
        return EvidenceMarks(set(), set())
    ch = ch or _default_client()
    params: dict[str, Any] = {
        "org": org,
        "keys": sorted(set(keys)),
        "own": sorted(SOURCE_CLASSES - UNTRUSTED_CLASSES),
    }
    label = await label_scope.scope(org, [namespace])
    await request_work.withhold_store_parts_under(org, label)
    sql = label_scope.fill(
        """
        SELECT memory_key,
               max(sensitivity = 'high') AS high,
               min(source_class IN {own:Array(String)}) AS own
        FROM loom.memory_versions
        WHERE org = {org:String}
          AND /*key*/
          AND memory_key IN {keys:Array(String)}
        GROUP BY memory_key
        """,
        label,
        params,
        table="loom.memory_versions",
    )
    rows = await ch.query_all(sql, params=params)
    return EvidenceMarks(
        {str(r["memory_key"]) for r in rows if int(r["high"])},
        {str(r["memory_key"]) for r in rows if int(r["own"])},
    )


# The rows of some keys under the plain filter of a namespace and its derived shadow, one per
# key, set of the label columns `label_scope.admits` tests, state and whether the request's
# writer wrote it, live or deleted: a key answers at most two rows per set of label columns
# and state, however many users, sessions and writers hold it. `admits` tests the writer of
# a shadow row alone (its name ends with `{suffix}`, `naming.SHADOW_SUFFIX`), against the
# scope's (`{own_actor}`, `LabelScope.own_actor`), so a row of the namespace and every
# other writer's row answer '' and fold into one row. The writer is `row_actor`, which
# `_judged` names `actor`: an alias named `actor` would hide the column from the label
# condition. Each carries its newest version (`newest`: an aggregate aliased to its own
# column is refused) and, when deleted, its newest deletion (`deleted_at`, NULL for the
# live rows). The keys are read from the table `_listed_rows` sends at `/*listed*/`.
_KEY_LABELS_SQL = """
        SELECT memory_key, namespace, label_set_id, reach_removed, input_namespaces,
               if(endsWith(namespace, {suffix:String}) AND actor = {own_actor:String}, actor, '')
                   AS row_actor,
               max(version) AS newest, max(tombstoned_at) AS deleted_at
        FROM loom.memory FINAL
        WHERE org = {org:String}
          AND /*label*/
          AND memory_key IN /*listed*/ /*scope*/
        GROUP BY memory_key, namespace, label_set_id, reach_removed, input_namespaces,
                 row_actor, isNull(tombstoned_at)
        LIMIT {lim:UInt32}
        """
# The same per writer of a key, for the `(agent, user_id, memory_key)` bound: at most two
# rows per writer, key, label set and state, however many sessions hold it, no user
# answered as '-' (`uid`).
_WRITER_LABELS_SQL = """
        SELECT agent, if(user_id = '', '-', user_id) AS uid, memory_key, namespace,
               label_set_id, reach_removed, input_namespaces,
               if(endsWith(namespace, {suffix:String}) AND actor = {own_actor:String}, actor, '')
                   AS row_actor,
               max(version) AS newest, max(tombstoned_at) AS deleted_at
        FROM loom.memory FINAL
        WHERE org = {org:String}
          AND /*label*/
          AND (agent, user_id, memory_key) IN {writers:Array(Tuple(String, String, String))}
          /*scope*/
        GROUP BY agent, uid, memory_key, namespace, label_set_id, reach_removed,
                 input_namespaces, row_actor, isNull(tombstoned_at)
        LIMIT {lim:UInt32}
        """
# The same per memory, for the `(namespace, memory_id, memory_key)` bound a search's trace
# row names a hit's row by: at most two rows per memory, label set and state. The keys alone
# are bound too, which the read takes as a PREWHERE: the tuple bound alone reads every
# column of every row of the namespace and its shadow (`memory_key` is no prefix of the
# sort key, and `FINAL` widens what `memory_id_skip` leaves out back to its key ranges).
_ID_LABELS_SQL = """
        SELECT namespace, toString(memory_id) AS mid, memory_key, label_set_id, reach_removed,
               input_namespaces,
               if(endsWith(namespace, {suffix:String}) AND actor = {own_actor:String}, actor, '')
                   AS row_actor,
               max(version) AS newest, max(tombstoned_at) AS deleted_at
        FROM loom.memory FINAL
        WHERE org = {org:String}
          AND /*label*/
          AND memory_key IN arrayMap(t -> t.3, {ids:Array(Tuple(String, UUID, String))})
          AND (namespace, memory_id, memory_key) IN {ids:Array(Tuple(String, UUID, String))}
          /*scope*/
        GROUP BY namespace, mid, memory_key, label_set_id, reach_removed, input_namespaces,
                 row_actor, isNull(tombstoned_at)
        LIMIT {lim:UInt32}
        """
# The rows read for one slice of writer keys or memories, at most two per label set and
# state of each; the keys `_KEY_LABELS_SQL` takes whole answer at most `_KEY_ROWS_EACH` rows
# for each key, and never fewer than this in all. More than these raise, since a row left
# out could hide a key the caller reads, or show one it does not.
_KEY_LABELS_MAX = 20_000  # not a setting: a scale bound
_KEY_ROWS_EACH = 10  # not a setting: a scale bound
# The external table `_KEY_LABELS_SQL` reads its keys from (`_listed_rows`).
_KEYS_TABLE: Final = "judged_keys"


class WriterKey(NamedTuple):
    """A memory key at its writer, whatever the session: what a chunk names of the row it
    was cut from."""

    agent: str
    user_id: str
    memory_key: str


class HiddenKeys(NamedTuple):
    """Of some keys, those a live row holds (`live`), those the request reads none of the
    rows it judges them by (`hidden`, `_judged`), and of each other key a row holds, the
    rows it reads of those, with their namespace and label columns (`read`). `whole` names
    each (namespace, key) a row is stored at, live or deleted, with whether the request
    reads every row of the key there: what a key judged by its name alone is served by
    (`key_holders.trace_hits_read`)."""

    hidden: set[str]
    live: set[str]
    read: Mapping[str, list[dict[str, Any]]] = MappingProxyType({})
    whole: Mapping[tuple[str, str], bool] = MappingProxyType({})


class _Judged(NamedTuple):
    """Whether a live row holds a key, or a writer's key, the rows it is judged by
    (`label_scope.judged_rows`), whether the request's label scope admits each, and for
    each namespace a row of it is stored in, whether the scope admits every row there,
    live or deleted (`whole`)."""

    live: bool
    rows: list[dict[str, Any]]
    admitted: list[bool]
    whole: Mapping[str, bool]


async def hidden_keys(
    org: str, namespace: str, keys: Collection[str], *, ch: _CHClient | None = None
) -> HiddenKeys:
    """Of `keys`, those a live row of the namespace or of its derived shadow holds, whatever
    its status (`live`), and those the request's label scope admits none of the rows there
    it judges them by (`hidden`): a key's live rows, else its newest deleted one, so a
    deleted row stays hidden from a caller who could not read it. A key no row holds is not
    hidden: a typed link can name a session's digest, or a key never written. Of each other
    key, the rows the scope admits (`read`), which a run's record takes for a link that
    names the key, and of each name it is stored under, whether the scope admits every
    row there (`whole`). Reads as `_judged`."""
    if not keys:
        return HiddenKeys(set(), set())
    params: dict[str, Any] = {"org": org, "keys": sorted(set(keys))}
    judged = await _judged(
        org,
        namespace,
        _KEY_LABELS_SQL,
        params,
        "keys",
        _key,
        ch=ch,
        step="hidden_keys",
        scope=WHOLE_NAMESPACE,
        listed=True,
    )
    read = {
        k: [r for r, admitted in zip(j.rows, j.admitted, strict=True) if admitted]
        for k, j in judged.items()
        if any(j.admitted)
    }
    whole = {(ns, k): every for k, j in judged.items() for ns, every in j.whole.items()}
    return HiddenKeys(
        judged.keys() - read.keys(), {k for k, j in judged.items() if j.live}, read, whole
    )


async def rows_read(
    org: str,
    namespace: str,
    rows: Collection[tuple[str, str, str]],
    *,
    ch: _CHClient | None = None,
) -> set[tuple[str, str, str]]:
    """Of `rows`, each a memory named by the namespace it is stored in (the namespace or
    its derived shadow), its id and its key, those whose row the request's label scope
    reads, live or deleted, and every other row of that id at the key there, if any. A
    row no memory holds there now is not read, nor is one named by no id or by an id that
    is no UUID. Reads as `_judged`."""
    asked: dict[tuple[str, str, str], tuple[str, str, str]] = {}
    for ns, memory_id, key in rows:
        if (uuid := as_uuid(memory_id)) is not None:
            asked[(ns, str(uuid), key)] = (ns, memory_id, key)
    if not asked:
        return set()
    params: dict[str, Any] = {"org": org, "ids": sorted(asked)}
    judged = await _judged(
        org,
        namespace,
        _ID_LABELS_SQL,
        params,
        "ids",
        _id_row,
        ch=ch,
        step="rows_read",
        scope=WHOLE_NAMESPACE,
    )
    # Every row of the memory at the key there, live or deleted: one under any identity
    # but the row's own is not the hit's, and is read only when that is read too.
    return {asked[r] for r, j in judged.items() if r in asked and all(j.whole.values())}


async def keys_held_in_scope(
    org: str,
    namespace: str,
    keys: Collection[str],
    *,
    scope: ReadFilters,
    ch: _CHClient | None = None,
) -> set[str]:
    """Of `keys`, those a live row inside the read `scope` holds, whatever its status, in
    the namespace or its derived shadow, that the request's label scope admits: a key
    `hidden_keys` reads as live, under the read scope. The label judge reads every writer's
    rows, so a read that serves links to a request bound below the namespace keeps the ends
    this holds. Reads as `_judged`: ClickHouse's copy under the Postgres authority too, so a
    row it has not received yet holds no key."""
    if not keys:
        return set()
    params: dict[str, Any] = {"org": org, "keys": sorted(set(keys))}
    judged = await _judged(
        org,
        namespace,
        _KEY_LABELS_SQL,
        params,
        "keys",
        _key,
        ch=ch,
        step="keys_held_in_scope",
        scope=scope,
        listed=True,
    )
    return {k for k, j in judged.items() if j.live and any(j.admitted)}


async def withheld_writer_keys(
    org: str, namespace: str, writer_keys: Collection[WriterKey], *, ch: _CHClient | None = None
) -> set[WriterKey]:
    """Of `writer_keys`, those the request's label scope leaves out a row of, of the rows in
    the namespace or its derived shadow it judges them by: a writer's live rows of the key,
    else its newest deleted one. '' and '-' are both no user, answered as '-'. A writer's
    rows of a key in several sessions are judged together: a chunk names its writer and key,
    and not always the session of the row it was cut from. A writer key no row holds is not
    withheld. Reads as `_judged`."""
    if not writer_keys:
        return set()
    bound = {
        (agent, spelled, key)
        for agent, user, key in writer_keys
        for spelled in ((user,) if named(user) else ANONYMOUS_IDS)
    }
    params: dict[str, Any] = {"org": org, "writers": sorted(bound)}
    judged = await _judged(
        org,
        namespace,
        _WRITER_LABELS_SQL,
        params,
        "writers",
        _writer_key,
        ch=ch,
        step="withheld_writer_keys",
        scope=WHOLE_NAMESPACE,
    )
    return {w for w, j in judged.items() if not all(j.admitted)}


class ReadChunk(NamedTuple):
    """A chunk stored at the (session, index) its id names, live or deleted, with the
    memory key at its writer it was cut from (`parent`, whose key is '' for a chunk cut
    from no memory row), the namespace it is stored in, and whether the request's label
    scope reads it (`read`)."""

    session_id: str
    chunk_index: int
    parent: WriterKey
    namespace: str
    read: bool


async def read_chunks(
    org: str,
    namespace: str,
    chunks: Collection[tuple[str, int]],
    *,
    ch: _CHClient | None = None,
) -> list[ReadChunk]:
    """Of `chunks`, (session id, chunk index) pairs as chunk ids name them
    (`search_types.split_chunk_key`), each chunk of the namespace or of its derived
    shadow, live or deleted, once for each namespace, writer and memory key it was cut
    from, and whether the request's label scope reads it under the condition a search's
    chunk leg renders for the chunk table (its own-row term finds a chunk's writer on the
    memory row it was cut from): such chunks the scope reads and those it does not answer
    as two. A pair no chunk holds is absent. Bound a slice at a time, as a decision read:
    a slice past `_KEY_LABELS_MAX` rows raises. The request's read scope is not tested,
    as in `_judged`."""
    if not chunks:
        return []
    params: dict[str, Any] = {
        "org": org,
        "chunks": sorted(set(chunks)),
        "names": key_names(namespace),
    }
    in_label = await label_scope.where(
        params, org=org, targets=[namespace], table="loom.memory_chunks"
    )
    # One row per pair, namespace, writer, memory key it was cut from and whether the scope
    # reads it, no user answered as '-'.
    sql = f"""
        SELECT namespace, session_id, chunk_index, agent, if(user_id = '', '-', user_id) AS uid,
               parent_memory_key, ({in_label}) AS readable
        FROM loom.memory_chunks FINAL
        WHERE org = {{org:String}}
          AND namespace IN {{names:Array(String)}}
          AND (session_id, chunk_index) IN {{chunks:Array(Tuple(String, UInt32))}}
        GROUP BY namespace, session_id, chunk_index, agent, uid, parent_memory_key, readable
        LIMIT {{lim:UInt32}}
        """
    with query_step_tag("read_chunks"), decision_reads():
        rows = await query_all_sliced(
            ch or _default_client(), sql, params, "chunks", ceiling=_KEY_LABELS_MAX
        )
    return [
        ReadChunk(
            str(r["session_id"]),
            int(r["chunk_index"]),
            WriterKey(str(r["agent"]), str(r["uid"]), str(r["parent_memory_key"] or "")),
            str(r["namespace"]),
            bool(r["readable"]),
        )
        for r in rows
    ]


async def read_entity_summaries(
    org: str, namespace: str, entities: Collection[str], *, ch: _CHClient | None = None
) -> dict[tuple[str, str], bool]:
    """Of `entities`, each (namespace, entity) the namespace or its derived shadow holds a
    summary of, live or deleted, under any agent, user or embedding model, and whether the
    request's label scope reads every such summary there, under the condition a search's
    entity summary leg renders (`fetch_entity_summaries`: a summary carries the removals of
    the rows it was built from). An entity no summary is held of is absent. Bound a slice
    at a time, as a decision read: a slice past `_KEY_LABELS_MAX` rows raises. The
    request's read scope is not tested, as in `_judged`."""
    if not entities:
        return {}
    params: dict[str, Any] = {
        "org": org,
        "entities": sorted(set(entities)),
        "names": key_names(namespace),
    }
    in_label = await label_scope.where(params, org=org, targets=[namespace])
    sql = f"""
        SELECT namespace, entity, ({in_label}) AS readable
        FROM loom.entity_summaries FINAL
        WHERE org = {{org:String}}
          AND namespace IN {{names:Array(String)}}
          AND entity IN {{entities:Array(String)}}
        GROUP BY namespace, entity, readable
        LIMIT {{lim:UInt32}}
        """
    with query_step_tag("read_entity_summaries"), decision_reads():
        rows = await query_all_sliced(
            ch or _default_client(), sql, params, "entities", ceiling=_KEY_LABELS_MAX
        )
    out: dict[tuple[str, str], bool] = {}
    for r in rows:
        held = (str(r["namespace"]), str(r["entity"]))
        out[held] = out.get(held, True) and bool(r["readable"])
    return out


# The table whose shadow rows each kind of trace hit judged by its name is judged by: a
# key's memory rows (a digest's, a computed hit's and a chunk's parent's too), a chunk's own
# rows, an entity's summaries (`key_holders.trace_hits_read`).
SHADOW_ROW_TABLES: Final = MappingProxyType(
    {"key": "loom.memory", "chunk": "loom.memory_chunks", "entity_summary": "loom.entity_summaries"}
)
# Each table's read of `shadow_holds_other_sets`: one row of the shadow outside the sets.
_OTHER_SETS_SQL: Final = {
    "loom.memory": (
        "SELECT 1 FROM loom.memory WHERE org = {org:String} AND namespace = {shadow:String}"
        " AND /*outside*/ LIMIT 1"
    ),
    "loom.memory_chunks": (
        "SELECT 1 FROM loom.memory_chunks WHERE org = {org:String}"
        " AND namespace = {shadow:String} AND /*outside*/ LIMIT 1"
    ),
    "loom.entity_summaries": (
        "SELECT 1 FROM loom.entity_summaries WHERE org = {org:String}"
        " AND namespace = {shadow:String} AND /*outside*/ LIMIT 1"
    ),
}


async def shadow_holds_other_sets(
    org: str,
    shadow: str,
    sets: Collection[int],
    tables: Collection[str],
    *,
    ch: _CHClient | None = None,
) -> bool:
    """Whether `shadow` holds, in any of `tables` (values of `SHADOW_ROW_TABLES`), a row of
    a label set other than `sets`: a row of a set that is no longer stored, such as one a
    user's erasure took while the rows that carry it stay, or of a set stored after `sets`
    were read. Every stored version is read, with no merge, so a version a merge has not
    yet replaced counts too. One statement, each table read in the shadow's range of its
    sort key and stopped at its first such row. It reads label set ids alone and returns
    no row. Raises ValueError, sending nothing, for no table or a table it does not read.
    A decision read."""
    if not tables or not set(tables) <= _OTHER_SETS_SQL.keys():
        raise ValueError(f"no shadow row table among {sorted(tables)!r}")
    outside, bound = ch_params.none_of("label_set_id", sorted(sets), "sets", of="UInt64")
    parts = [
        f"({sql.replace('/*outside*/', outside)})"
        for table, sql in _OTHER_SETS_SQL.items()
        if table in tables
    ]
    statement = f"SELECT 1 FROM ({' UNION ALL '.join(parts)}) LIMIT 1"
    with query_step_tag("shadow_holds_other_sets"), decision_reads():
        rows = await (ch or _default_client()).query_all(
            statement, {"org": org, "shadow": shadow, **bound}
        )
    return bool(rows)


# `memory_shadows_holding_other_sets`: the shadows with a memory row outside their own sets.
_OTHER_SETS_BY_SHADOW_SQL: Final = """
SELECT DISTINCT namespace
FROM loom.memory
WHERE org = {org:String} AND namespace IN {shadows:Array(String)} AND /*outside*/
LIMIT {most:UInt64}
"""


async def memory_shadows_holding_other_sets(
    org: str, sets_by_shadow: Mapping[str, Collection[int]], *, ch: _CHClient | None = None
) -> set[str]:
    """Those of the shadows of `sets_by_shadow` holding a memory row of a label set other
    than the shadow's own: `shadow_holds_other_sets` over loom.memory for many shadows in
    one statement, each (shadow, set) pair of their own sets bound, which stops once every
    shadow is found. Every stored version is read, with no merge. It reads label set ids
    alone. No shadow, no statement. A decision read."""
    if not sets_by_shadow:
        return set()
    shadows = sorted(sets_by_shadow)
    pairs = [(shadow, known) for shadow in shadows for known in sorted(set(sets_by_shadow[shadow]))]
    outside, bound = ch_params.none_of(
        "(namespace, label_set_id)", pairs, "sets", of="Tuple(String, UInt64)"
    )
    with query_step_tag("memory_shadows_holding_other_sets"), decision_reads():
        rows = await (ch or _default_client()).query_all(
            _OTHER_SETS_BY_SHADOW_SQL.replace("/*outside*/", outside),
            {"org": org, "shadows": shadows, "most": len(shadows), **bound},
        )
    return {str(r["namespace"]) for r in rows}


def _key(row: dict[str, Any]) -> str:
    return str(row["memory_key"])


def _writer_key(row: dict[str, Any]) -> WriterKey:
    return WriterKey(str(row["agent"]), str(row["uid"]), str(row["memory_key"]))


def _id_row(row: dict[str, Any]) -> tuple[str, str, str]:
    return str(row["namespace"]), str(row["mid"]), str(row["memory_key"])


async def _listed_rows(
    ch: _CHClient, sql: str, params: dict[str, Any], name: str
) -> list[dict[str, Any]]:
    """`sql` with the keys of `params[name]` sent as the external table `_KEYS_TABLE` of
    one `memory_key` column in the request's body, read at `/*listed*/`, rather than bound a
    form field at a time: one statement however many keys. It answers at most
    `_KEY_ROWS_EACH` rows a key, and never fewer than `_KEY_LABELS_MAX` in all; a read
    answering more raises `KeyRowsPastCeiling`."""
    keys: list[str] = params.pop(name)
    ceiling = max(_KEY_LABELS_MAX, _KEY_ROWS_EACH * len(keys))
    data = ExternalData(**ch_params.column_file(_KEYS_TABLE, "memory_key", keys))
    sql = sql.replace("/*listed*/", f"(SELECT memory_key FROM {_KEYS_TABLE})")
    rows = await ch.query_all(sql, params | {"lim": ceiling + 1}, external_data=data)
    if len(rows) > ceiling:
        raise KeyRowsPastCeiling(f"{len(keys)} keys answered more than {ceiling} label rows")
    return rows


async def _judged[K](
    org: str,
    namespace: str,
    sql: str,
    params: dict[str, Any],
    sliced: str,
    group: Callable[[dict[str, Any]], K],
    *,
    ch: _CHClient | None,
    step: str,
    scope: ReadFilters,
    listed: bool = False,
) -> dict[K, _Judged]:
    """Each key, writer's key or memory of the label sets `sql` answers (`_KEY_LABELS_SQL`,
    `_WRITER_LABELS_SQL`, `_ID_LABELS_SQL`), as `group` names it, with `params[sliced]`
    bound a slice at a time, or, `listed`, sent whole as an external table
    (`_listed_rows`), judged by its live rows, else by its newest deleted one
    (`label_scope.judged_rows`): a tombstone carries the label of the row it replaced. It
    reads every row of the namespace and its derived shadow under the plain filter, a
    deleted one included, serves none, and reads ClickHouse's copy under the Postgres
    authority, as memory.keys does. It reads only the rows inside the read `scope` its
    caller names: `hidden_keys`, `withheld_writer_keys` and `rows_read` name the whole
    namespace, since every op that reads through them (memory.export_evidence,
    memory.backlinks, memory.search_trace_log, memory.outcome_run and run.get) refuses a
    request bound below it, as the transports do first, but run.complete, which takes only
    how many keys the searches under the caller's own run were served, and names none;
    memory.provenance keeps for one only the link ends a live row inside its read scope
    holds (`keys_held_in_scope`). Each row is judged under the rows the request serves
    (`per_item_scope.rows_served`), by its writer too, so `own` admits the caller's own
    rows. Raises past `_KEY_LABELS_MAX` rows in a slice, or past the ceiling of keys sent
    whole (`_listed_rows`). What it reads follows rows its caller may not be served, so in
    an org that may hold one the request holds its store figures back
    (`request_work.withhold_store_parts_in`)."""
    await request_work.withhold_store_parts_in(org)
    label = await label_scope.scope(org, [namespace])
    # `admits` compares a shadow row's writer with the scope's alone.
    params.update(suffix=SHADOW_SUFFIX, own_actor=label.own_actor)
    every = label_scope.every_row(namespace, shadow_of(namespace))
    sql = label_scope.fill(sql, every, params, table="loom.memory")
    sql = sql.replace("/*scope*/", scope_and(scope, params))
    with query_step_tag(step), decision_reads():
        client = ch or _default_client()
        if listed:
            rows = await _listed_rows(client, sql, params, sliced)
        else:
            rows = await query_all_sliced(client, sql, params, sliced, ceiling=_KEY_LABELS_MAX)
    held: dict[K, list[dict[str, Any]]] = {}
    # The shadow's rows last, as `naming.key_names` orders a key's names: of two deleted at
    # one version, the shadow's is judged.
    for r in sorted(rows, key=lambda r: is_shadow(str(r["namespace"]))):
        r["actor"] = r.pop("row_actor")
        held.setdefault(group(r), []).append(r)
    out: dict[K, _Judged] = {}
    for k, of in held.items():
        judged = label_scope.judged_rows(of, deleted_column="deleted_at", version_column="newest")
        whole: dict[str, bool] = {}
        for r in of:
            ns = str(r["namespace"])
            admitted = label_scope.admits(r, label, table="loom.memory")
            whole[ns] = whole.get(ns, True) and admitted
        out[k] = _Judged(
            judged[0]["deleted_at"] is None,
            judged,
            [label_scope.admits(r, label, table="loom.memory") for r in judged],
            whole,
        )
    return out


async def high_memory_ids(
    org: str,
    namespace: str,
    memory_key: str,
    memory_ids: Sequence[str],
    *,
    ch: _CHClient | None = None,
) -> set[str]:
    """The ids among `memory_ids` of rows of `memory_key` with any version labelled 'high'.
    The id filter is on the UUID column itself, so the memory_id_skip index applies; the
    output is aliased `mid`, since `AS memory_id` would compare the String alias against
    the UUIDs and match nothing. A guard: every version of the namespace's names counts,
    one the request may not read too, so the read holds the request's store figures back
    by its scope (`request_work.withhold_store_parts_under`)."""
    if not memory_ids:
        return set()
    ch = ch or _default_client()
    params: dict[str, Any] = {"org": org, "key": memory_key, "ids": sorted(set(memory_ids))}
    label = await label_scope.scope(org, [namespace])
    await request_work.withhold_store_parts_under(org, label)
    sql = label_scope.fill(
        """
        SELECT DISTINCT toString(memory_id) AS mid
        FROM loom.memory_versions
        WHERE org = {org:String}
          AND /*key*/
          AND memory_key = {key:String}
          AND memory_id IN {ids:Array(UUID)}
          AND sensitivity = 'high'
        """,
        label,
        params,
        table="loom.memory_versions",
    )
    rows = await ch.query_all(sql, params=params)
    return {str(r["mid"]) for r in rows}


async def find_related_by_entities(
    identity: Identity,
    memory_key: str,
    *,
    scope: ReadFilters,
    top_k: int = 10,
    min_overlap: int = 1,
    groups: Callable[[list[str]], Awaitable[list[list[str]]]] | None = None,
    ch: _CHClient | None = None,
) -> tuple[list[str], list[dict[str, Any]], dict[str, Any]]:
    """Return (source_entities, related_rows, source) for `memory.related`.

    Two-step query: first fetch the source row's entities, then scan the namespace for
    the rows that intersect them, ranked by overlap count desc. The scan leaves out what
    memory.search leaves out by default on status and time (`SERVED_ROWS`,
    `CURRENT_ROWS`): a superseded, rejected, proposed or duplicate row, and one past its
    `expires_at` or `valid_to`. `groups` maps the source entities to the stored names a
    row may share, one group per entity (its cluster in the namespace's identity): a row
    shares a group once, whichever of its names it holds. Without it each source entity
    is its own group.

    Returns:
      - source_entities: the entity list on the source row (may be []
        if the extractor hasn't processed it or is disabled).
      - related_rows: list of {memory_id, memory_key, memory_type, version, agent,
        user_id, session_id, namespace, label_set_id, reach_removed, source_class,
        content_excerpt, overlap_count, shared_entities} for matches. Self is excluded.
      - source: the source row's entities, sensitivity, class, namespace and label
        columns as stored; {} when it is missing, past its `expires_at` or `high`.

    If source_entities is empty, related_rows is also empty (no query).
    Both statements stay inside `scope`. The scan and the excerpt fetch are not one
    snapshot: a match whose scanned version is gone before the fetch is left out. A row
    the request may not read (`label_scope`) is neither the source nor a match. The source
    and each match carry the namespace they are stored under, a derived shadow's included,
    and their label columns, which the run's record takes (`note_served_row`). Of a key
    the target and its shadow both hold, the source is the row a keyed read that hides
    expired rows answers (`get_by_key` with `include_expired=False`, `WILDCARD_KEY_ORDER`),
    under the same label condition: that of `loom.memory`, which reads the sets the caller
    reads on its own rows alone and the versions a publication request lets in. The scan
    and the excerpt fetch read that condition with no requested version, so a row the
    caller reads on its own rows alone is a match and one it reads only through a
    publication request is none; the two change together, since a match the scan let in
    that the fetch does not name (`key_sql`) gets no excerpt and drops. A matched
    decision's head is read for its trust fields under the request's condition
    (`guidance_heads`).
    """
    ch = ch or _default_client()
    label = await label_scope.scope(identity.org, [identity.namespace])
    source_params: dict[str, Any] = {
        "org": identity.org,
        "agent": identity.agent,
        "uid": identity.user_id,
        "sid": identity.session_id,
        "key": memory_key,
    }
    source_scope = scope_and(scope, source_params)
    source = await ch.query_one(
        f"""
        SELECT entities, sensitivity, source_class, namespace, label_set_id, reach_removed
        FROM loom.memory FINAL
        WHERE org = {{org:String}}
          AND {label_scope.namespaces_sql(label, source_params, table="loom.memory")}
          AND agent = {{agent:String}}
          AND user_id = {{uid:String}}
          AND session_id = {{sid:String}}
          AND memory_key = {{key:String}}
          AND tombstoned_at IS NULL
          AND (expires_at IS NULL OR expires_at > now())
          {source_scope}
        -- a key the target and its shadow both hold: the row a keyed read answers
        ORDER BY {WILDCARD_KEY_ORDER}
        LIMIT 1
        """,
        params=source_params,
    )
    # A row labelled high after the extractor ran keeps entities mined from its value.
    if source is None or source.get("sensitivity") == "high":
        return ([], [], {})
    source_entities: list[str] = list(source.get("entities") or [])
    if not source_entities:
        return ([], [], source)
    shared = await groups(source_entities) if groups else [[e] for e in source_entities]
    if not shared:
        return (source_entities, [], source)

    # Rank on the columns that rank. The namespace scan reads `entities` (and
    # the key columns) for every candidate (about 1.4 MB), and the excerpts of
    # the top_k winners alone are read afterwards by their exact (memory_id,
    # version), from the stored 2 KB preview, never the
    # value column of every candidate (66 MB for four hits).
    related_params: dict[str, Any] = {
        "org": identity.org,
        "ents": list(dict.fromkeys(n for g in shared for n in g)),
        "groups": shared,
        "key": memory_key,
        "min_overlap": int(min_overlap),
        "top_k": int(top_k),
    }
    related_scope = scope_and(scope, related_params)
    matches = label_scope.without_requested(label)
    rows = await ch.query_all(
        f"""
        SELECT
            memory_id,
            memory_key,
            memory_type,
            version,
            agent,
            user_id,
            session_id,
            namespace,
            label_set_id,
            reach_removed,
            source_class,
            arrayIntersect(entities, {{ents:Array(String)}}) AS shared_entities,
            arrayCount(g -> hasAny(entities, g), {{groups:Array(Array(String))}}) AS overlap_count
        FROM loom.memory FINAL
        WHERE org = {{org:String}}
          AND {label_scope.namespaces_sql(matches, related_params, table="loom.memory")}
          AND {SERVED_ROWS}
          AND {CURRENT_ROWS}
          -- A 'high' row is readable by key only, not as a neighbour's excerpt.
          AND sensitivity != 'high'
          AND memory_key != {{key:String}}
          AND hasAny(entities, {{ents:Array(String)}})
          AND arrayCount(g -> hasAny(entities, g), {{groups:Array(Array(String))}})
              >= {{min_overlap:UInt32}}
          {related_scope}
        ORDER BY overlap_count DESC, created_at DESC
        LIMIT {{top_k:UInt32}}
        """,
        params=related_params,
    )
    if not rows:
        return (source_entities, rows, source)
    # The scanned versions passed the whole condition; their excerpts need the names alone.
    excerpt_params: dict[str, Any] = {
        "org": identity.org,
        "pairs": [(str(r["memory_id"]), int(r["version"])) for r in rows],
    }
    excerpts = await ch.query_all(
        f"""
        SELECT memory_id, version, value_preview
        FROM loom.memory
        WHERE org = {{org:String}}
          AND {label_scope.key_sql(matches, excerpt_params, table="loom.memory")}
          AND (memory_id, version) IN {{pairs:Array(Tuple(UUID, UInt64))}}
        LIMIT 1 BY memory_id, version
        """,
        params=excerpt_params,
    )
    # Cut as a search excerpt is (`build_excerpt`), after the preview's escapes are read back.
    by_pair = {
        (str(e["memory_id"]), int(e["version"])): build_excerpt(str(e["value_preview"] or ""))
        for e in excerpts
    }
    # A hit whose version the fetch did not return was merged away under a newer version
    # of its key, or erased, after the scan: it is left out, and the rest keep their order.
    hits: list[dict[str, Any]] = []
    for r in rows:
        pair = (str(r["memory_id"]), int(r["version"]))
        if pair in by_pair:
            hits.append({**r, "content_excerpt": by_pair[pair]})
    return (source_entities, hits, source)


# OFFSET pages need a total order: created_at is whole-second (a bulk write
# lands many rows in one second) and memory_key repeats across identities under
# a `*` axis. (memory_key, agent, user_id, session_id) is unique under FINAL with
# org + namespace fixed, so it breaks every tie.
_LIST_TIE = "memory_key, agent, user_id, session_id"
_LIST_ORDER = {
    "memory_key_asc": f"ORDER BY {_LIST_TIE}",
    "created_at_desc": f"ORDER BY created_at DESC, {_LIST_TIE}",
    "created_at_asc": f"ORDER BY created_at ASC, {_LIST_TIE}",  # anchor_first tier
}


def _list_order(order_by: str) -> str:
    """The ORDER BY of a list's `order_by`; an unknown one is refused."""
    order_clause = _LIST_ORDER.get(order_by)
    if order_clause is None:
        raise ValueError(
            f"unknown order_by: {order_by!r}; use 'created_at_desc', 'created_at_asc' "
            "or 'memory_key_asc'",
        )
    return order_clause


# The keyword filter of a list: the value or the key holds the text, any case. A scan of
# the namespace's values (no text index on `value`), so it is offered on the namespace-scoped
# list only, where the primary key bounds the read to one namespace.
# The value of a 'high' row is not searched: it is readable by key only.
CONTAINS_PREDICATE = (
    "(positionCaseInsensitiveUTF8(memory_key, {contains:String}) > 0"
    " OR (sensitivity != 'high' AND positionCaseInsensitiveUTF8(value, {contains:String}) > 0))"
)


def memory_id_where(
    where: list[str],
    params: dict[str, Any],
    *,
    ref_states: Sequence[str] | None = None,
    id_prefix: str = "",
    applies: str = "",
    ended_lineages: Sequence[str] = (),
    merged: Sequence[tuple[str, str, datetime]] = (),
    private_tag: str | None = None,
    kept_sets: Sequence[int] = (),
) -> None:
    """memory.list's id filters: only memories whose newest instruction-file ref is in one of
    `ref_states` (None = no such filter), read in ClickHouse (`REF_STATE_KEYS_SQL`, over the
    statement's `org` and the names of its `ns`, `naming.key_names`) and matched by each
    row's name and id: a ref's own, or the other name of its namespace when the version
    under the ref's name is the one a move left (`SUPERSEDED_TRACE`), whose memory lives
    on, with its id, in the row under the other name. The others: only ids whose text
    starts with `id_prefix` ('' = no filter), only memories kept for the scope `applies`
    names ('' = any, `fact_scope.applies_sql`); `ended` takes the lineages that ended and the merged
    branches as (repo tag, branch tag, merged at); the private notes `private_tag` asks
    for (`record_kinds.private_where`), less the ones the team was given; and only the rows
    of the statement's `ns`'s derived shadow under a label set `kept_sets` names, the
    person's kept rows `kept_only` asks for (none = no such filter)."""
    if ref_states is not None:
        where.append(f"(namespace, memory_id) IN ({REF_STATE_KEYS_SQL})")
        params["ref_names"] = key_names(params["ns"])
        params["ref_moved"] = SUPERSEDED_TRACE
        params["ref_states"] = list(ref_states)
    if id_prefix:
        where.append("startsWith(toString(memory_id), {id_prefix:String})")
        params["id_prefix"] = id_prefix
    if applies:
        where.append(fact_scope.applies_sql(applies))
    if applies == "ended":
        params["fs_ended_lineages"] = list(ended_lineages)
        params["fs_merged"] = list(merged)
    where.extend(record_kinds.private_where(private_tag, params))
    if private_tag:
        where.append(f"expire_reason != '{MOVED_TO_TEAM}'")
    if kept_sets:
        where.append("namespace = {kept_shadow:String}")
        where.append("label_set_id IN {kept_sets:Array(UInt64)}")
        params["kept_shadow"] = shadow_of(params["ns"])
        params["kept_sets"] = list(kept_sets)


def _identity_where(
    identity: Identity,
    where: list[str],
    params: dict[str, Any],
    own_kept: OwnKept | None = None,
    label: LabelScope | None = None,
    *,
    share: bool = False,
) -> OwnKept | None:
    """The identity axes `list_by_namespace` and `count_by_namespace` share: `*` on an axis
    drops it from WHERE; a user they name takes the caller's own kept rows beside it with
    `own_kept` (`user_sql`) where the read reads them under `label` (`own_kept_read`), and
    is read alone without them (`_one_version_per_key`'s picks). The kept rows read, which
    then answer one row per key (`_rows_sql`); None when none are."""
    if identity.agent != "*":
        where.append("agent = {agent:String}")
        params["agent"] = identity.agent
    if identity.user_id == "*" or label is None:
        own_kept = None
    else:
        own_kept = own_kept_read(own_kept, label, identity.namespace)
    if identity.user_id != "*":
        term = user_sql(identity.user_id, identity.namespace, own_kept, params)
        if share:
            from server.memory.domain.memory_readers import caller_principals, reach_sql

            term = reach_sql(term, params, caller_principals(identity.user_id))
        where.append(term)
    elif share:
        from server.memory.domain.memory_readers import caller_principals, reach_sql

        where.append(reach_sql(None, params, caller_principals(identity.user_id)))
    if identity.session_id != "*":
        where.append("session_id = {sid:String}")
        params["sid"] = identity.session_id
    return own_kept


def _one_version_per_key(
    label: LabelScope, identity: Identity, scope: ReadFilters, params: dict[str, Any]
) -> list[str]:
    """The condition `list_by_namespace` and `count_by_namespace` share that keeps one live
    version of a key under an identity where the request may read two: a person's kept
    version under the target's shadow and the shared one. A key with a live version of a
    kept set the request reads (`label_scope.kept_read`; of any set, in a shadow whose sets
    were read short) keeps the version `get_by_key` serves (`WILDCARD_KEY_ORDER`), picked
    among its live versions before any filter, and the other is left out. Every other row
    passes, a deleted one too. No condition for a request that reads no kept set. The
    versions are picked among those the list's condition admits, the caller's own rows of
    a set read on those rows alone included (`table`)."""
    kept = label_scope.kept_read(label, identity.namespace)
    if kept is not None and not kept:
        return []
    keyed = [
        "org = {org:String}",
        label_scope.namespaces_sql(label, params, table="loom.memory"),
        "status != 'rejected'",
        "tombstoned_at IS NULL",
        f"(memory_key, agent, user_id, session_id) IN ({_kept_keys(identity, kept, params)})",
    ]
    _identity_where(identity, keyed, params)
    keyed.extend(scope_where(scope, params))
    # Each name holds one row of a key under an identity, so past the version served a
    # key has at most one live version: the one left out.
    return [
        "(tombstoned_at IS NOT NULL"
        " OR (namespace, memory_key, agent, user_id, session_id, version) NOT IN ("
        " SELECT namespace, memory_key, agent, user_id, session_id, version"
        f" FROM loom.memory FINAL WHERE {' AND '.join(keyed)}"
        f" ORDER BY {WILDCARD_KEY_ORDER}"
        " LIMIT 1, 1 BY memory_key, agent, user_id, session_id))"
    ]


def _kept_keys(identity: Identity, kept: frozenset[int] | None, params: dict[str, Any]) -> str:
    """The identity and key of each live version under the target's shadow whose label set
    `kept` holds (any set when None: the shadow's sets were read short), for
    `_one_version_per_key`: it picks the keys that keep one version and serves no row, so a
    row it reads past the request's condition only leaves out a version that condition
    admits."""
    held = ["org = {org:String}", "namespace = {kv_shadow:String}", "tombstoned_at IS NULL"]
    params["kv_shadow"] = shadow_of(identity.namespace)
    if kept is not None:
        held.append("label_set_id IN {kv_sets:Array(UInt64)}")
        params["kv_sets"] = sorted(kept)
    _identity_where(identity, held, params)
    return (
        "SELECT memory_key, agent, user_id, session_id FROM loom.memory FINAL"
        f" WHERE {' AND '.join(held)}"
    )


# A deleted row, or one past an expiry that deletes it, which the sweep has not reached yet:
# `expiry.awaits_delete` over the row.
_DELETED_SQL = (
    "(tombstoned_at IS NOT NULL"
    " OR (ifNull(expires_at <= now(), 0) AND on_expire IN ('', 'tombstone')))"
)


def _content_where(
    where: list[str],
    params: dict[str, Any],
    label: LabelScope,
    *,
    memory_type: str | None,
    pinned_only: bool,
    conflicted_only: bool,
    undecided_only: bool,
    deleted_only: bool,
    key_prefix: str | None,
    source_trace: str | None,
    tag_filter: TagFilter | None,
    contains: str | None,
    decision_filter: DecisionFilter | None,
) -> None:
    """The content filters `list_by_namespace` and `count_by_namespace` share, added to
    `where` and `params`, so a page and its count match the same rows. `pinned_only` reads
    the statement's `org` parameter and the names of `label`, and its statement ends with
    `INDEX_SET_CAP`. A decision filter's people and origin read the people tags and the
    edges of the names of `label` (`decision_filters.filter_sql`). A person filter, and a
    tag filter that names a people tag, keep no `high` row: a list serves it without its
    people tags (`decision_filters.people_tag_where`)."""
    if memory_type is not None:
        where.append("memory_type = {mt:String}")
        params["mt"] = memory_type
    if pinned_only:
        where.append("pinned = 1")
        # The keys with a pinned version, found without FINAL (whose exact mode widens the
        # pinned index to every key range a kept granule overlaps), so by the names alone:
        # a key whose newest version is pinned has one, and FINAL over these keys keeps the
        # same rows.
        names = label_scope.key_sql(label, params, table="loom.memory")
        where.append(
            "(agent, user_id, session_id, memory_key) IN ("
            " SELECT agent, user_id, session_id, memory_key FROM loom.memory"
            f" WHERE org = {{org:String}} AND {names} AND pinned = 1)"
        )
    if conflicted_only:
        where.append("status = 'conflicted'")
    if undecided_only:
        where.append(memory_stage.UNDECIDED_SQL)
    if deleted_only:
        where.append(_DELETED_SQL)
    if key_prefix is not None:
        where.append("startsWith(memory_key, {prefix:String})")
        params["prefix"] = key_prefix
    if source_trace is not None:
        where.append(f"{TRACE_BODY_SQL} = {{st:String}}")
        params["st"] = source_trace
    if tag_filter is not None:
        where.append(tag_where(tag_filter, params))
        where.extend(people_tag_where(tag_filter))
    if contains:
        where.append(CONTAINS_PREDICATE)
        params["contains"] = contains
    if decision_filter is not None:
        where.extend(filter_sql(decision_filter, label, params))


async def list_by_namespace(
    identity: Identity,
    *,
    scope: ReadFilters,
    memory_type: str | None = None,
    pinned_only: bool = False,
    conflicted_only: bool = False,
    undecided_only: bool = False,
    deleted_only: bool = False,
    key_prefix: str | None = None,
    source_trace: str | None = None,
    tag_filter: TagFilter | None = None,
    contains: str | None = None,
    decision_filter: DecisionFilter | None = None,
    ref_states: Sequence[str] | None = None,
    id_prefix: str = "",
    applies: str = "",
    ended_lineages: Sequence[str] = (),
    merged: Sequence[tuple[str, str, datetime]] = (),
    private_tag: str | None = None,
    kept_sets: Sequence[int] = (),
    order_by: str = "created_at_desc",
    limit: int = 200,
    offset: int = 0,
    include_tombstoned: bool = False,
    ch: _CHClient | None = None,
    preview: bool = False,
    exclude_high_sensitivity: bool = False,
    include_duplicates: bool = True,
    include_superseded: bool = True,
    include_proposed: bool = True,
    include_lapsed: bool = True,
    exclude_transcripts: bool = False,
    exclude_memory_types: Sequence[str] = (),
    standing_only: bool = False,
    line: ServeLine | None = None,
    repo_tags: Collection[str] | None = None,
    own_kept: OwnKept | None = None,
    session_ids: Sequence[str] = (),
) -> list[MemoryRow]:
    """List active memories under (org, namespace, agent, user, session); with
    `own_kept`, a user it names takes the caller's own kept rows beside it (`user_sql`).
    `session_ids` keeps the rows of those sessions alone, as a search bounds a session set.

    A key read in two live versions under one identity, a person's kept one and the shared
    one, lists the one memory.get serves (`_one_version_per_key`); `kept_sets` lists each.

    Filters:
      - memory_type: exact match (e.g. "preference", "procedural")
      - pinned_only: only rows where pinned=1
      - conflicted_only: only rows whose status is 'conflicted'
      - undecided_only: only rows that read undecided (`memory_stage.UNDECIDED_SQL`)
      - deleted_only: only deleted rows and rows past an expiry that deletes them; asked
                     with `include_tombstoned`
      - key_prefix:  startsWith(memory_key, prefix) — for hierarchical key spaces
      - tag_filter:  its tags matched as its `match` says: any one or every one, in
                     any case or exactly as memory.search matches, and none of its
                     excluded tags; one that names a people tag keeps no 'high' row
      - contains:    case-insensitive substring of the value or the key — the
                     keyword filter a browse page's search box applies; a
                     'high' row matches by its key only
      - decision_filter: a decision read's people, origin and said-time filter
                     (`filter_sql`; a person filter keeps no 'high' row); None = no such filter
      - ref_states, id_prefix, applies, ended_lineages, merged, private_tag, kept_sets:
                     memory.list's id filters (`memory_id_where`)
      - include_lapsed: False leaves out a row past its `expires_at` or its
                     `valid_to`, and the shell an `anonymize` expiry left, none of
                     which search serves
      - exclude_transcripts: no trajectory transcript rows (`TRANSCRIPT_ROW_SQL`)
      - exclude_memory_types: none of these types
      - standing_only: no undecided, refuted or set-aside row (`memory_stage.UNDECIDED_SQL`,
                     `record_kinds.NOT_CURRENT_SQL`), as session start lists
      - line: only rows an automatic surface serves on that line of work
                     (`fact_scope.in_line_sql`); None = every row
      - repo_tags: no row tagged only with other repositories than these `repo:` tags
                     (`fact_scope.SAME_REPOSITORY_SQL`); none = every row

    Ordering:
      - "created_at_desc" (default) — recent-first feed shape
      - "memory_key_asc"             — stable alphabetical listing shape

    Bounded by `limit` (default 200) — not unbounded. Every order ends in
    (memory_key, agent, user_id, session_id), so OFFSET pages neither skip
    nor repeat a row. The scan holds the request's store figures back under its label
    scope (`request_work.scope_and_withhold`).
    """
    ch = ch or _default_client()
    # Wildcard `"*"` on any identity-tuple axis drops that axis from WHERE
    # (the dashboard's "everything in this namespace" view); exact-match
    # is the default so agent reads stay isolated to their own slice.
    params: dict[str, Any] = {
        "org": identity.org,
        "ns": identity.namespace,
        "limit": int(limit),
        "offset": int(offset),
    }
    label = await request_work.scope_and_withhold(identity.org, [identity.namespace])
    where = [
        "org = {org:String}",
        label_scope.namespaces_sql(label, params, table="loom.memory"),
        "status != 'rejected'",
    ]
    if not include_tombstoned:
        where.append("tombstoned_at IS NULL")
    if exclude_high_sensitivity:
        # Recency reads (startup pack) are casual retrieval; a 'high' row is
        # reachable by key only.
        where.append("sensitivity != 'high'")
    if not include_duplicates:
        # A duplicate's canonical is in the same scan.
        where.append("status != 'duplicate'")
    if not include_superseded:
        # A retired row is served only when asked.
        where.append("status != 'superseded'")
    if not include_proposed:
        # A fact on trial is served only when asked.
        where.append("status != 'proposed'")
    if not include_lapsed:
        where.append(CURRENT_ROWS)
        where.append("NOT startsWith(redaction_reason, {anonymized:String})")
        params["anonymized"] = ANONYMIZED_REASON
    if standing_only:
        where.append("NOT " + memory_stage.UNDECIDED_SQL)
        where.append("NOT " + record_kinds.NOT_CURRENT_SQL)
    if line is not None:
        where.append(fact_scope.in_line_sql())
        params.update(fact_scope.in_line_params(line))
    if repo_tags:
        where.append(fact_scope.SAME_REPOSITORY_SQL)
        params["repo_tags"] = list(repo_tags)
    own_kept = _identity_where(identity, where, params, own_kept, label, share=True)
    where.extend(user_session_bounds(None, None, list(session_ids), params, alias=""))
    where.extend(scope_where(scope, params))
    where.extend([] if kept_sets else _one_version_per_key(label, identity, scope, params))
    _content_where(
        where,
        params,
        label,
        memory_type=memory_type,
        pinned_only=pinned_only,
        conflicted_only=conflicted_only,
        undecided_only=undecided_only,
        deleted_only=deleted_only,
        key_prefix=key_prefix,
        source_trace=source_trace,
        tag_filter=tag_filter,
        contains=contains,
        decision_filter=decision_filter,
    )
    memory_id_where(
        where,
        params,
        ref_states=ref_states,
        id_prefix=id_prefix,
        applies=applies,
        ended_lineages=ended_lineages,
        merged=merged,
        private_tag=private_tag,
        kept_sets=kept_sets,
    )
    if exclude_transcripts:
        where.append("NOT " + TRANSCRIPT_ROW_SQL)
    if exclude_memory_types:
        where.append("memory_type NOT IN {xmt:Array(String)}")
        params["xmt"] = list(exclude_memory_types)

    tail = INDEX_SET_CAP if pinned_only else ""
    order_clause = _list_order(order_by)

    # A list reads the stored 2 KB preview and the value's length, never the value column
    # (54 MB per page of 100 on a namespace of large values); a caller that needs the whole
    # value asks for it.
    if preview:
        # Locate, then read — see _locate_then_preview.
        return await _locate_then_preview(
            ch,
            label,
            where=where,
            order_clause=order_clause,
            params=params,
            tail=tail,
            own_kept=own_kept,
        )
    columns = f"""
            memory_id,
            org, namespace, agent, user_id, session_id,
            memory_key, memory_type, value, 0 AS value_truncated, confidence, version, pinned,
            pinned_by, char_limit,
            {_LIST_CARD_COLUMNS}"""
    rows = await ch.query_all(
        f"""
        {_rows_sql(columns, where, own_kept)}
        {order_clause}
        LIMIT {{limit:UInt32}} OFFSET {{offset:UInt32}}
        {tail}
        """,
        params=params,
    )
    return [_hydrate(r) for r in rows]


# The columns a list entry is built from beside its value and the row's identity: the
# writer, and the label columns, which say whose per-item row it is
# (`label_scope.foreign_per_item`) and what label it carries (`labels.view_of`).
_LIST_CARD_COLUMNS = """
            created_at, updated_at, expires_at, on_expire, valid_at, tombstoned_at, redacted_at,
            status, requires_review, run_id, source_trace, tags, entities, files,
            evidence_count, recall_count, last_recalled_at, sensitivity,
            content_sha256, verified_by, verified_at, verified_sha256, verified_via, confirmed_at,
            actor, source_class, label_set_id, input_namespaces, reach_removed"""
# A read that takes the caller's kept rows beside the user it names (`user_sql`) answers
# one row of each key under an agent and session: the key may hold both that user's row
# and a kept row, and the user's answers, as memory.get picks it (`one_per_key`); its count
# counts the keys.
KEYS_COUNTED = "uniqExact(agent, session_id, memory_key)"


def one_per_key(body: str) -> str:
    """`body`, a SELECT of `loom.memory` rows that holds the key's columns and binds
    `{uid:String}` (`user_sql`), as a subquery that answers one row of each key under an
    agent and session, that user's first: the statement's own order and limit follow."""
    order = f"ORDER BY {_USER_FIRST}{WILDCARD_KEY_ORDER}"
    return f"SELECT * FROM ({body} {order} LIMIT 1 BY agent, session_id, memory_key)"


def _rows_sql(columns: str, where: Sequence[str], own_kept: OwnKept | None) -> str:
    """`SELECT {columns} FROM loom.memory FINAL` under `where`, one row per key with
    `own_kept` (`one_per_key`)."""
    body = f"SELECT {columns} FROM loom.memory FINAL WHERE {' AND '.join(where)}"
    return body if own_kept is None else one_per_key(body)


async def _locate_then_preview(
    ch: _CHClient,
    label: LabelScope,
    *,
    where: list[str],
    order_clause: str,
    params: dict[str, Any],
    tail: str,
    own_kept: OwnKept | None,
) -> list[MemoryRow]:
    """The preview page in two statements. The page's ORDER BY is not the
    sort key, so under FINAL one statement sees every version of every key
    before it keeps a page — and `value_preview` would be most of what it
    reads (3.8 MB of 4.7 MB, 2,962 rows for 101). The key and card columns
    locate the page (0.7 MB); the previews come by (memory_id, version)
    pairs without FINAL, from the page's own granules.

    The two statements are not one snapshot. Every located row is returned, so a
    caller that pages by the rows read stays on the located page; a row whose version
    the fetch did not return (merged away under a newer version of its key, or erased,
    after the locate) carries no value and `value_unread`."""
    columns = f"""
            memory_id,
            org, namespace, agent, user_id, session_id,
            memory_key, memory_type, value_len > 2048 AS value_truncated,
            confidence, version, pinned, pinned_by, char_limit,
            {_LIST_CARD_COLUMNS}"""
    located = await ch.query_all(
        f"""
        {_rows_sql(columns, where, own_kept)}
        {order_clause}
        LIMIT {{limit:UInt32}} OFFSET {{offset:UInt32}}
        {tail}
        """,
        params=params,
    )
    if not located:
        return []
    pairs = [(str(r["memory_id"]), int(r["version"])) for r in located]
    # The located versions passed the whole condition; their previews need the names alone.
    fetch_params: dict[str, Any] = {"org": params["org"], "pairs": pairs}
    previews = await ch.query_all(
        f"""
        SELECT memory_id, version, value_preview
        FROM loom.memory
        WHERE org = {{org:String}}
          AND {label_scope.key_sql(label, fetch_params, table="loom.memory")}
          AND (memory_id, version) IN {{pairs:Array(Tuple(UUID, UInt64))}}
        LIMIT 1 BY memory_id, version
        """,
        params=fetch_params,
    )
    by_pair = {(str(p["memory_id"]), int(p["version"])): p["value_preview"] for p in previews}
    out: list[MemoryRow] = []
    for r in located:
        pair = (str(r["memory_id"]), int(r["version"]))
        out.append(_hydrate({**r, "value": by_pair.get(pair), "value_unread": pair not in by_pair}))
    return out


async def versions_above(
    org: str,
    namespace: str,
    rows: list[dict[str, Any]],
    *,
    ch: _CHClient | None = None,
) -> dict[tuple[str, str, str, str], list[tuple[int, bool, int, str, bool]]]:
    """Every committed version of each row's key (agent, user_id, session_id, memory_key)
    above the lowest version among `rows`, newest first, with whether it is a delete's
    tombstone (a blacklist sweep's is not one), for memory.delete_version's tombstone the
    version it removed (0 otherwise), the content_sha256 of a live version ('' for any
    tombstone), and whether that tombstone of memory.delete_version is a withdrawal's.
    From loom.memory_versions, which keeps every version (a merge of loom.memory keeps
    only the newest). Read with sequential consistency, since the answer feeds the
    write."""
    if not rows:
        return {}
    ch = ch or _default_client()
    keys = sorted({(r["agent"], r["user_id"], r["session_id"], r["memory_key"]) for r in rows})
    params: dict[str, Any] = {
        "org": org,
        "ns": namespace,
        "keys": keys,
        "v": min(int(r["version"]) for r in rows),
        "sweep": SWEEP_REASON_PREFIX,
        "dv": DELETE_VERSION_TRACE,
        "wv": WITHDRAW_VERSION_TRACE,
    }
    found = await ch.query_all(
        f"""
        SELECT agent, user_id, session_id, memory_key,
               arrayReverseSort(
                   groupArray((version, deleted, target, live_sha, withdrawn))
               ) AS versions
        FROM (
            SELECT agent, user_id, session_id, memory_key, version,
                   tombstoned_at IS NOT NULL
                       AND NOT startsWith(expire_reason, {{sweep:String}}) AS deleted,
                   tombstoned_at IS NOT NULL
                       AND startsWith(source_trace, {{wv:String}}) AS withdrawn,
                   multiIf(
                       withdrawn,
                       toUInt64OrZero(substring(source_trace, length({{wv:String}}) + 1)),
                       tombstoned_at IS NOT NULL AND startsWith(source_trace, {{dv:String}}),
                       toUInt64OrZero(substring(source_trace, length({{dv:String}}) + 1)),
                       0
                   ) AS target,
                   if(tombstoned_at IS NULL, toString(content_sha256), '') AS live_sha
            FROM loom.memory_versions
            WHERE org = {{org:String}} AND namespace = {{ns:String}}
              AND (agent, user_id, session_id, memory_key)
                  IN {{keys:Array(Tuple(String, String, String, String))}}
              AND version > {{v:UInt64}}
        )
        GROUP BY agent, user_id, session_id, memory_key
        {_SEQUENTIAL if read_your_writes_enabled() else ""}
        """,
        params=params,
    )
    return {
        (f["agent"], f["user_id"], f["session_id"], f["memory_key"]): [
            (int(v), bool(d), int(t), hash_text(sha), bool(w)) for v, d, t, sha, w in f["versions"]
        ]
        for f in found
    }


# The columns a copy of a row may change that a write of a new value replaces from its own
# input or its insert, whatever the row it read held: the tags and confidence a label or
# demotion changes, the entities the entity worker adds (a write of new text takes its
# own, or none), the value (a copy keeps its hash) and the retention `ch.insert` stamps.
# A status, a redaction and the other verdicts a revision resets stay compared: the
# write's own checks read them.
COPY_FREE_COLUMNS = (
    "version",
    "updated_at",
    "tags",
    "confidence",
    "entities",
    "value",
    "value_json",
    *STAMP_COLUMNS,
)


async def copy_hashes(
    org: str,
    namespace: str,
    versions: Sequence[tuple[str, str, str, str, int]],
    *,
    ch: _CHClient | None = None,
) -> dict[tuple[str, str, str, str, int], int]:
    """A hash of every column but COPY_FREE_COLUMNS of each version named by (agent,
    user_id, session_id, memory_key, version), from loom.memory_versions: two versions with
    one hash differ only in what a write of a new value replaces. Read with sequential
    consistency, since the answer feeds the write."""
    if not versions:
        return {}
    ch = ch or _default_client()
    found = await ch.query_all(
        f"""
        SELECT agent, user_id, session_id, memory_key, version,
               cityHash64(tuple(* EXCEPT ({", ".join(COPY_FREE_COLUMNS)}))) AS kept
        FROM loom.memory_versions
        WHERE org = {{org:String}} AND namespace = {{ns:String}}
          AND (agent, user_id, session_id, memory_key, version)
              IN {{versions:Array(Tuple(String, String, String, String, UInt64))}}
        {_SEQUENTIAL if read_your_writes_enabled() else ""}
        """,
        params={"org": org, "ns": namespace, "versions": list(versions)},
    )
    return {
        (f["agent"], f["user_id"], f["session_id"], f["memory_key"], int(f["version"])): int(
            f["kept"]
        )
        for f in found
    }


async def live_keys(
    org: str,
    namespace: str,
    *,
    scope: ReadFilters,
    limit: int,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """The identity and key of every row memory.list serves with every identity at "*" and
    superseded and duplicate rows included, as one statement reads them, under the same
    label scope: no deleted row, no rejected row and no proposed row, which is on trial.
    A key live under both names of one identity (a person's kept version beside the shared
    one) is named once, as the list serves one of them. At most `limit` + 1, so a caller
    can tell it was cut."""
    ch = ch or _default_client()
    params: dict[str, Any] = {"org": org, "limit": int(limit) + 1}
    where = [
        "org = {org:String}",
        await label_scope.where(params, org=org, targets=[namespace], table="loom.memory"),
        # list_by_namespace's predicates: an exporter reads a key outside its listing as
        # a row its pages skipped.
        "status != 'rejected'",
        "tombstoned_at IS NULL",
        "status != 'proposed'",
        *scope_where(scope, params),
    ]
    return await ch.query_all(
        f"""
        SELECT agent, user_id, session_id, memory_key
        FROM loom.memory FINAL
        WHERE {" AND ".join(where)}
        ORDER BY agent, user_id, session_id, memory_key
        LIMIT 1 BY agent, user_id, session_id, memory_key
        LIMIT {{limit:UInt32}}
        """,
        params=params,
    )


async def namespace_version(
    org: str,
    namespace: str,
    *,
    scope: ReadFilters,
    label: LabelScope | None,
    ch: _CHClient | None = None,
) -> int:
    """The namespace's newest memory version among its rows the request reads: those
    `label`, the request's label scope of the namespace, admits, inside its read scope
    `scope`; of every row with `label=None` and `WHOLE_NAMESPACE`, for a key of what every
    row holds. `label` has no default, so a caller that leaves it out fails instead of
    reading over the rows its removals hide. The change watermark for pollers: every write
    path inserts a row with a higher `version`, so `max(version)` moves on any set, update,
    delete, pin or restore of a row the request may read, and a write to a row its removals
    hide (`label_scope.removals_and`) or its read scope leaves out (`scope_where`, another
    user's or session's) moves it for no reader the row is hidden from. No FINAL: the
    maximum over every version row IS the newest, and each version is judged by its own
    columns, so a version the request may not read never raises the answer. A label scope
    that leaves out no row of the namespace adds no label column. 0 when the request reads
    no row."""
    ch = ch or _default_client()
    params: dict[str, Any] = {"org": org, "ns": namespace}
    where = ["org = {org:String}", "namespace = {ns:String}", *scope_where(scope, params)]
    hidden = label_scope.removals_and(label, namespace, params) if label is not None else ""
    rows = await ch.query_all(
        f"SELECT max(version) AS v FROM loom.memory WHERE {' AND '.join(where)}{hidden}",
        params=params,
    )
    return int((rows[0] if rows else {}).get("v") or 0)


async def readable_shadow_version(
    org: str,
    label: LabelScope,
    *,
    scope: ReadFilters,
    kept_sets: Sequence[int] = (),
    ch: _CHClient | None = None,
) -> int:
    """The newest memory version among the rows of a namespace's derived shadow that a
    request under `label`, that namespace's label scope, may read inside its read scope
    `scope`; of the label sets `kept_sets` alone when given, a person's kept rows. It is the
    part of a list's change watermark that a write stored in the shadow alone moves, for the
    readers of that write and for no one else. No FINAL, as `namespace_version`: the
    statement serves no row, and each version is judged by its own columns, so a version
    the request may not read never raises the answer. One statement on the sort key's
    prefix, the shadow's rows, so it reads the versions of every set there and holds the
    request's store figures back (`request_work.withhold_store_parts_under`). 0 when the
    request reads no row of the shadow."""
    ch = ch or _default_client()
    await request_work.withhold_store_parts_under(org, label)
    params: dict[str, Any] = {"org": org}
    where = [
        "org = {org:String}",
        label_scope.namespaces_sql(label, params, table="loom.memory", shadows_only=True),
        *scope_where(scope, params),
    ]
    if kept_sets:
        params["kept_sets"] = list(kept_sets)
        where.append("label_set_id IN {kept_sets:Array(UInt64)}")
    with query_step_tag("readable_shadow_version"):
        row = await ch.query_one(
            f"SELECT max(version) AS v FROM loom.memory WHERE {' AND '.join(where)}",
            params=params,
        )
    return int((row or {}).get("v") or 0)


async def count_by_namespace(
    identity: Identity,
    *,
    scope: ReadFilters,
    memory_type: str | None = None,
    pinned_only: bool = False,
    conflicted_only: bool = False,
    undecided_only: bool = False,
    deleted_only: bool = False,
    key_prefix: str | None = None,
    source_trace: str | None = None,
    tag_filter: TagFilter | None = None,
    contains: str | None = None,
    decision_filter: DecisionFilter | None = None,
    ref_states: Sequence[str] | None = None,
    id_prefix: str = "",
    applies: str = "",
    ended_lineages: Sequence[str] = (),
    merged: Sequence[tuple[str, str, datetime]] = (),
    private_tag: str | None = None,
    kept_sets: Sequence[int] = (),
    include_tombstoned: bool = False,
    created_since: datetime | None = None,
    ch: _CHClient | None = None,
    include_duplicates: bool = True,
    include_superseded: bool = True,
    include_proposed: bool = True,
    own_kept: OwnKept | None = None,
) -> int:
    """Total rows matching the same scope as `list_by_namespace` — the true
    count behind a (possibly truncated) list page, so the UI can show
    "N of TOTAL" rather than "N of <page cap>". WHERE mirrors
    `list_by_namespace` exactly; keep the two in sync, the store figures it holds back
    under a scope that can leave a row out among them
    (`request_work.withhold_store_parts_under`).
    """
    ch = ch or _default_client()
    params: dict[str, Any] = {
        "org": identity.org,
        "ns": identity.namespace,
    }
    label = await request_work.scope_and_withhold(identity.org, [identity.namespace])
    where = [
        "org = {org:String}",
        label_scope.namespaces_sql(label, params, table="loom.memory"),
        "status != 'rejected'",
    ]
    if not include_tombstoned:
        where.append("tombstoned_at IS NULL")
    if not include_duplicates:
        where.append("status != 'duplicate'")  # as list_by_namespace
    if not include_superseded:
        where.append("status != 'superseded'")  # as list_by_namespace
    if not include_proposed:
        where.append("status != 'proposed'")  # as list_by_namespace
    own_kept = _identity_where(identity, where, params, own_kept, label, share=True)
    where.extend(scope_where(scope, params))
    where.extend([] if kept_sets else _one_version_per_key(label, identity, scope, params))
    _content_where(
        where,
        params,
        label,
        memory_type=memory_type,
        pinned_only=pinned_only,
        conflicted_only=conflicted_only,
        undecided_only=undecided_only,
        deleted_only=deleted_only,
        key_prefix=key_prefix,
        source_trace=source_trace,
        tag_filter=tag_filter,
        contains=contains,
        decision_filter=decision_filter,
    )
    memory_id_where(
        where,
        params,
        ref_states=ref_states,
        id_prefix=id_prefix,
        applies=applies,
        ended_lineages=ended_lineages,
        merged=merged,
        private_tag=private_tag,
        kept_sets=kept_sets,
    )
    if created_since is not None:
        where.append("created_at >= {since:DateTime}")
        params["since"] = created_since
    tail = INDEX_SET_CAP if pinned_only else ""
    n = "count()" if own_kept is None else KEYS_COUNTED
    row = await ch.query_one(
        f"SELECT {n} AS n FROM loom.memory FINAL WHERE {' AND '.join(where)} {tail}",
        params=params,
    )
    return int(row["n"]) if row else 0


async def _overlay_usage_totals(row: MemoryRow, ch: _CHClient) -> MemoryRow:
    """The row with its usage counters raised to its usage totals (`usage_counters`). A
    failed read keeps the row's own counters and is noted (`memory: usage_totals_unread`)."""
    [raised] = await overlay_usage_totals_many([row], ch=ch)
    return raised


async def overlay_usage_totals_many(
    rows: list[MemoryRow], *, ch: _CHClient | None = None
) -> list[MemoryRow]:
    """`_overlay_usage_totals` for rows of one org, in one statement: each row's own
    credits, those of its id under the name it is stored in."""
    if not rows:
        return rows
    totals = await usage_totals_of_rows(
        rows[0].org, [(r.namespace, str(r.memory_id)) for r in rows], ch=ch
    )
    return [
        r.model_copy(
            update=usage_counters.raised(dict(r), totals.get((r.namespace, str(r.memory_id))))
        )
        for r in rows
    ]


async def usage_totals_of_rows(
    org: str, rows: Sequence[tuple[str, str]], *, ch: _CHClient | None = None
) -> dict[tuple[str, str], dict[str, Any]]:
    """The summed usage totals of `rows`, each given as (stored namespace, memory id), by
    that pair, as `usage_counters.raised` takes them: the credits recorded under the pair.
    Empty when the read fails (noted as `memory: usage_totals_unread`)."""
    if not rows:
        return {}
    try:
        totals = await (ch or _default_client()).query_all(
            usage_counters.TOTALS_BY_NAME,
            params={
                "org": org,
                "nss": sorted({ns for ns, _mid in rows}),
                "ids": sorted({mid for _ns, mid in rows}),
            },
        )
    except Exception as e:  # noqa: BLE001 — usage totals are optional; keep the rows
        degradations.partial("memory", "usage_totals_unread", e)
        return {}
    return usage_counters.owned_totals(totals, {(ns, mid): (ns, mid) for ns, mid in rows})


# The memory rows the inventory counts: not tombstoned and in a served status
# (`served_status_sql`, as the search legs read it: not a duplicate, superseded,
# proposed or rejected row). Expiry and validity follow `memory.list` and `memory.get`:
# a row past `expires_at` or `valid_to` is served until the sweep, so it counts.
async def live_tally(
    org: str,
    namespace: str,
    *,
    scope: ReadFilters,
    stored_only: bool = False,
    ch: _CHClient | None = None,
) -> tuple[int, datetime | None]:
    """The namespace's memory rows inside `scope` (`SERVED_ROWS`), and the newest write
    among them; `stored_only`, its own rows without the shadow rows the request reads. A
    count reads every row at the names it binds, so a scope that can leave one out holds
    the request's store figures back (`request_work.withhold_store_parts_under`), as
    `live_row_count`, `live_row_counts_by_writer`, `set_row_counts` and `identity_tally`
    do."""
    ch = ch or _default_client()
    params: dict[str, Any] = {"org": org}
    label = await label_scope.scope(org, [namespace])
    if stored_only:
        label = label_scope.without_shadows(label)
    label = label_scope.without_requested(label)
    await request_work.withhold_store_parts_under(org, label)
    names = label_scope.namespaces_sql(label, params, table="loom.memory")
    row = await ch.query_one(
        "SELECT count() AS n, if(n = 0, NULL, max(updated_at)) AS latest FROM loom.memory FINAL "
        f"WHERE org = {{org:String}} AND {names} AND {SERVED_ROWS}" + scope_and(scope, params),
        params,
    )
    return (int(row["n"]), row["latest"]) if row else (0, None)


async def _live_rows_where(org: str, namespace: str, params: dict[str, Any]) -> str:
    """The condition of the rows `live_row_count` counts, under the request's label scope,
    its values bound into `params`."""
    params["org"] = org
    label = label_scope.without_requested(await label_scope.scope(org, [namespace]))
    await request_work.withhold_store_parts_under(org, label)
    names = label_scope.namespaces_sql(label, params, table="loom.memory")
    return f"org = {{org:String}} AND {names} AND tombstoned_at IS NULL"


async def shadow_set_rows(
    org: str,
    shadow: str,
    *,
    scope: ReadFilters,
    label: LabelScope,
    limit: int,
    ch: _CHClient | None = None,
) -> dict[int, int]:
    """The served memory rows inside `scope` and the current documents, which carry no
    read scope, of the derived shadow `shadow`, by label set id, for the `limit` lowest ids
    that hold one, less the rows the removal entries of `label` leave out
    (`label_scope.removals_and`): one read of the shadow, whose caller sums the sets
    `label` admits."""
    ch = ch or _default_client()
    params: dict[str, Any] = {"org": org, "shadow": shadow, "cap": limit}
    removals = label_scope.removals_and(label, target_of(shadow), params)
    rows = await ch.query_all(
        "SELECT label_set_id, count() AS n FROM ("
        "SELECT label_set_id FROM loom.memory FINAL WHERE org = {org:String} "
        f"AND namespace = {{shadow:String}} AND {SERVED_ROWS}{removals}{scope_and(scope, params)} "
        "UNION ALL SELECT label_set_id FROM loom.documents FINAL WHERE org = {org:String} "
        f"AND namespace = {{shadow:String}} AND superseded_at IS NULL{removals}"
        ") GROUP BY label_set_id ORDER BY label_set_id LIMIT {cap:UInt64}",
        params,
    )
    return {int(r["label_set_id"]): int(r["n"]) for r in rows}


async def live_row_count(org: str, namespace: str, *, ch: _CHClient | None = None) -> int:
    """How many memory rows of the namespace are not tombstoned, served or not (unlike
    `live_tally`), with no read scope."""
    ch = ch or _default_client()
    params: dict[str, Any] = {}
    where = await _live_rows_where(org, namespace, params)
    row = await ch.query_one(f"SELECT count() AS n FROM loom.memory FINAL WHERE {where}", params)
    return int((row or {}).get("n") or 0)


async def kept_row_count(org: str, shadow: str, *, ch: _CHClient | None = None) -> int:
    """How many live rows of the derived shadow `shadow` carry a person's kept entry
    (`label_scope.is_kept_entry`), with no read scope: the rows a namespace snapshot tells
    its admin stay behind, without naming one."""
    row = await (ch or _default_client()).query_one(
        "SELECT count() AS n FROM loom.memory FINAL WHERE org = {org:String} "
        "AND namespace = {shadow:String} AND tombstoned_at IS NULL AND arrayExists("
        "e -> startsWith(e, {person:String}) AND endsWith(e, {kept:String}), input_namespaces)",
        {
            "org": org,
            "shadow": shadow,
            "person": label_scope.PERSON_ENTRY_PREFIX,
            "kept": label_scope.KEPT_SUFFIX,
        },
    )
    return int((row or {}).get("n") or 0)


async def set_row_counts(
    org: str,
    sets: Mapping[str, Collection[int]],
    *,
    label: LabelScope,
    cap: int,
    ch: _CHClient | None = None,
) -> dict[str, int]:
    """How many served memory rows (`SERVED_ROWS`) each derived shadow of `sets` holds under
    one of its label sets there, less the rows the removal entries of `label` leave out
    (`label_scope.shadow_removals_and`), at most `cap` in all; a shadow with none is left
    out. One statement reads every shadow on the sort key's prefix and stops at its cap,
    cut in more only where the (shadow, set) pairs pass what one parameter carries. Under
    the Postgres memory authority, its heads (`pg_memory.set_head_counts`)."""
    pairs = sorted((shadow, i) for shadow, ids in sets.items() for i in ids)
    if not pairs or cap <= 0:
        return {}
    await request_work.withhold_store_parts_under(org, label)
    if pg.enabled():
        return await pg_memory.set_head_counts(org, pairs, label, cap=cap)
    ch = ch or _default_client()
    counted: dict[str, int] = {}
    for part in chunks(pairs):
        shadows = sorted({s for s, _ in part})
        params: dict[str, Any] = {"org": org, "shadows": shadows, "sets": part, "cap": cap}
        removals = label_scope.shadow_removals_and(label, shadows, params)
        with query_step_tag("set_row_counts"):
            rows = await ch.query_all(
                "SELECT namespace, count() AS n FROM (SELECT namespace FROM loom.memory FINAL "
                "WHERE org = {org:String} AND namespace IN {shadows:Array(String)} "
                "AND (namespace, label_set_id) IN {sets:Array(Tuple(String, UInt64))} "
                f"AND {SERVED_ROWS}{removals} LIMIT {{cap:UInt32}}) GROUP BY namespace",
                params,
            )
        for r in rows:
            shadow, n = str(r["namespace"]), int(r["n"])
            counted[shadow] = counted.get(shadow, 0) + n
            cap -= n
        if cap <= 0:
            break
    return counted


async def live_row_counts_by_writer(
    org: str, namespace: str, *, not_by: Sequence[str], ch: _CHClient | None = None
) -> tuple[int, int]:
    """`live_row_count`, and how many of those rows no actor in `not_by` wrote, in one
    statement."""
    ch = ch or _default_client()
    params: dict[str, Any] = {"not_by": list(not_by)}
    where = await _live_rows_where(org, namespace, params)
    row = await ch.query_one(
        "SELECT count() AS n, countIf(actor NOT IN {not_by:Array(String)}) AS others "
        f"FROM loom.memory FINAL WHERE {where}",
        params,
    )
    return (int(row["n"]), int(row["others"])) if row else (0, 0)


# Identity column → the rows that name one. `user_id` '-' is the unset identity, never
# a user; `actor` '' is a row written before it was stamped.
_NAMED: dict[IdentityColumn, str] = {
    "agent": "agent != ''",
    "actor": "actor != ''",
    "user_id": "user_id NOT IN ('', '-')",
}


async def identity_tally(
    org: str,
    namespace: str,
    column: IdentityColumn,
    *,
    scope: ReadFilters,
    limit: int,
    ch: _CHClient | None = None,
) -> tuple[int, list[tuple[str, int]]]:
    """Distinct values of `column` (agent, actor or user_id) on the rows `live_tally`
    counts, and the `limit` that carry the most rows."""
    ch = ch or _default_client()
    # The total rides on the listed rows, so at least one is read.
    params: dict[str, Any] = {"org": org, "lim": max(1, limit)}
    label = label_scope.without_requested(await label_scope.scope(org, [namespace]))
    await request_work.withhold_store_parts_under(org, label)
    names = label_scope.namespaces_sql(label, params, table="loom.memory")
    rows = await ch.query_all(
        f"SELECT {column} AS name, count() AS n, count() OVER () AS total "
        "FROM loom.memory FINAL "
        f"WHERE org = {{org:String}} AND {names} AND {SERVED_ROWS} "
        f"AND {_NAMED[column]}{scope_and(scope, params)} "
        f"GROUP BY {column} ORDER BY n DESC, name LIMIT {{lim:UInt32}}",
        params,
    )
    total = int(rows[0]["total"]) if rows else 0
    return total, [(str(r["name"]), int(r["n"])) for r in rows][:limit]


# A memory row within its namespace: (agent, user_id, session_id, memory_key).
RowKey = tuple[str, str, str, str]
# Copies can share the same key and version.
RevisionKey = tuple[RowKey, str, str, int, bool]


_REVISION_LABELS = ("input_namespaces", "label_set_id", "reach_removed")


def _revision_expiry(include_expired: bool) -> str:
    return "" if include_expired else " AND (expires_at IS NULL OR expires_at > now())"


def _revision_order(label: LabelScope) -> str:
    """After an interrupted write both names of a key can hold a live row.
    Select one as a read by key would, before limiting the whole batch."""
    if len(label_scope.read_names(label, table="loom.memory")) < 2:
        return ""
    return f"ORDER BY {WILDCARD_KEY_ORDER} LIMIT 1 BY agent, user_id, session_id, memory_key"


def _one_revision_per_id(sql: str, *, by_copy: bool) -> str:
    """Choose a served key per id before restored copies can fill the batch: the newest
    of the id's keys, at one version the row of the namespace's own name before its
    derived shadow's, whose name sorts first, as the read by id answers that tie
    (`_row_by_id`). The two names' rows of one key are one row by then, the one a read
    by key serves (`_revision_order`), whose order names no namespace."""
    if by_copy:
        # The inner statement selected the served copy of each key. Its id can differ.
        sql = f"SELECT * FROM ({sql}) WHERE toUUID(id) IN {{ids:Array(UUID)}}"
    return f"{sql} ORDER BY version DESC, namespace LIMIT 1 BY id"


async def revision_scope(org: str, namespace: str) -> LabelScope:
    """The label scope `live_revisions` reads `namespace`'s heads under, rendered on
    loom.memory, which a caller that judges the heads it serves no row for applies too: the
    request's, with no version an open publication request lets in
    (`label_scope.without_requested`), since a report cites the namespace's rows."""
    return label_scope.without_requested(await label_scope.scope(org, [namespace]))


async def live_revisions(
    org: str,
    namespace: str,
    *,
    scope: ReadFilters,
    memory_ids: Sequence[str],
    identities: Sequence[RowKey],
    hash_max_bytes: int,
    ch: _CHClient | None = None,
    noted: bool = False,
    include_expired: bool = True,
) -> list[dict[str, Any]]:
    """The live heads of the rows named by `memory_ids` or by full identity
    (agent, user_id, session_id, memory_key), with the identifiers a citation needs
    (memory_id, version, status, content hash) and no content, inside the caller's read
    `scope` and the namespace's label scope. The hash is the one memory.get serves
    (`_served_hashes`), for a row whose value is at most `hash_max_bytes`. A
    high-sensitivity row gets none: a short secret's hash can be guessed, and these
    reports are unaudited reads, so it is left out as
    memory.list leaves it out. `hash_withheld` says which rule left a hash out: 'high',
    'size', or '' for a row that is hashed. A citation must match
    the live head a read by key selects within both scopes, including a row in a
    readable shadow. Its id, version and redaction state must still agree.
    An id-only request cites the newest visible key for each id, and `ambiguous_id` says
    whether the id is visible at several keys. Review excludes
    expired rows before choosing the head. Findings can cite them.
    With `noted`, note the served head's label for an audit that names this key. The rows
    are read under `revision_scope` on loom.memory, whose condition applies to the rows
    the names prune to, so that scope decides the request's store figures before the read
    (`request_work.withhold_store_parts_under`)."""
    if not memory_ids and not identities:
        return []
    ch = ch or _default_client()
    label = await revision_scope(org, namespace)
    await request_work.withhold_store_parts_under(org, label)
    ids_only = bool(memory_ids) and not identities
    # The ID limit must follow the same per-key choice on both stores. Otherwise
    # a copy that lost its key can crowd out the only served key for that ID.
    pick_keys = ids_only or not pg.enabled()
    names = len(label_scope.read_names(label, table="loom.memory"))
    copies = 1 if pick_keys else names
    params: dict[str, Any] = {"org": org, "cap": (len(memory_ids) + len(identities)) * copies}
    labels = ", " + ", ".join(_REVISION_LABELS) if noted and not pg.enabled() else ""
    in_label = label_scope.namespaces_sql(label, params, table="loom.memory")
    # A branch is sent only for a list that names a row. Beside an `IN` over an empty
    # list, a server that does not fold it away cannot prune the other branch by the
    # sorting key or the memory_id index, and reads the whole namespace.
    named: list[str] = []
    visible = f"org = {{org:String}} AND {in_label} AND tombstoned_at IS NULL"
    visible += _revision_expiry(include_expired) + scope_and(scope, params)
    # Count the keys that hold the id before choosing a row per key: a newer copy may
    # lose its key but still be selected by a write addressed only by ID. A person's
    # kept version holds the shared row's key and id under the shadow: one key.
    copies_of_id = (
        ", uniqExact(agent, user_id, session_id, memory_key) OVER (PARTITION BY memory_id) > 1"
        " AS ambiguous_id"
        if ids_only
        else ""
    )
    by_copy = bool(memory_ids) and names > 1 and pick_keys
    if memory_ids:
        params["ids"] = list(memory_ids)
        by_id = "memory_id IN {ids:Array(UUID)}"
        if by_copy:
            # Locate the keys before selecting the winner. A requested id
            # alone could otherwise force a losing copy to win.
            by_id = (
                "(agent, user_id, session_id, memory_key) IN ("
                "SELECT agent, user_id, session_id, memory_key FROM loom.memory FINAL "
                f"WHERE {visible} AND {by_id})"
            )
        named.append(by_id)
    if identities:
        params["identities"] = list(identities)
        named.append(
            "(agent, user_id, session_id, memory_key)"
            " IN {identities:Array(Tuple(String, String, String, String))}"
        )
    # The id is selected under another name: an alias named memory_id would shadow the
    # column in WHERE.
    sql = f"""
        SELECT namespace, memory_key, toString(memory_id) AS id, version, sensitivity, value_len,
               redacted_at IS NOT NULL AS redacted,
               agent, user_id, session_id, memory_type, source_class, updated_at,
               status{labels}{copies_of_id}
        FROM loom.memory FINAL
        WHERE {visible} AND ({" OR ".join(named)})
        {_revision_order(label) if pick_keys else ""}
        """
    if ids_only:
        sql = _one_revision_per_id(sql, by_copy=by_copy)
    rows = await ch.query_all(sql + " LIMIT {cap:UInt32}", params=params)
    if by_copy:
        ids, keys = set(memory_ids), set(identities)
        rows = [r for r in rows if r["id"] in ids or _row_key(r) in keys]
    heads = None
    if pg.enabled() and rows:
        heads = await pg_memory.served_key_heads(
            org,
            list(dict.fromkeys(_row_key(r) for r in rows)),
            label=label,
            scope=scope,
            include_expired=include_expired,
        )
        rows = [r for r in rows if _served(r, heads.get(_row_key(r)))]
    # 0 cites no hash; otherwise every row but a high one or one over the bound.
    for r in rows:
        r["hash_withheld"] = _hash_withheld(r, hash_max_bytes)
    hashable = [r for r in rows if not r["hash_withheld"]]
    hashes = await _served_hashes(org, label, hashable, hash_max_bytes, ch, heads, include_expired)
    _cite_rows(rows, hashes, heads, org=org, namespace=namespace, noted=noted, ids_only=ids_only)
    return rows


def _cite_rows(
    rows: list[dict[str, Any]],
    hashes: dict[RevisionKey, str],
    heads: dict[KeyInNamespace, dict[str, Any]] | None,
    *,
    org: str,
    namespace: str,
    noted: bool,
    ids_only: bool,
) -> None:
    """Turn `live_revisions`' rows into citations in place: set the served hash, rename `id`
    to `memory_id`, set `stored_namespace` on an id-only row from another namespace, with
    `noted` note the served head's label for the audit, and drop the columns a citation
    does not carry."""
    for r in rows:
        r["content_sha256"] = hashes.get(_revision_key(r), "")
        r["memory_id"] = r.pop("id")
        if noted:
            if heads is not None:
                audit_label.note(heads[_row_key(r)])
            else:
                audit_label.note({**r, "org": org})
                for column in _REVISION_LABELS:
                    del r[column]
        if ids_only and r["namespace"] != namespace:
            r["stored_namespace"] = r["namespace"]
        del r["namespace"], r["sensitivity"], r["value_len"], r["redacted"]


def _hash_withheld(r: dict[str, Any], hash_max_bytes: int) -> str:
    """Why `live_revisions` reads no hash for the row: 'high' for a high-sensitivity
    row, 'size' for a value over the bound (every value when the bound is 0), else ''."""
    if r["sensitivity"] == "high":
        return "high"
    return "size" if hash_max_bytes <= 0 or int(r["value_len"]) > hash_max_bytes else ""


def _row_key(r: dict[str, Any]) -> RowKey:
    return (r["agent"], r["user_id"], r["session_id"], r["memory_key"])


def _revision_key(r: dict[str, Any]) -> RevisionKey:
    return (_row_key(r), r["namespace"], str(r["id"]), int(r["version"]), bool(r["redacted"]))


def _served(r: dict[str, Any], head: dict[str, Any] | None) -> bool:
    """The two names of a key can hold different rows at the same version: each of two
    writes over one row takes the version two above it (`rows.version_over`) while that
    row's version is ahead of the writer's clock."""
    return (
        head is not None
        and head.get("tombstoned_at") is None
        and head["namespace"] == r["namespace"]
        and str(head["memory_id"]) == str(r["id"])
        and int(head["version"]) == int(r["version"])
        and (head.get("redacted_at") is not None) == bool(r["redacted"])
    )


async def _served_hashes(
    org: str,
    label: LabelScope,
    revisions: list[dict[str, Any]],
    max_bytes: int,
    ch: _CHClient,
    heads: dict[KeyInNamespace, dict[str, Any]] | None,
    include_expired: bool,
) -> dict[RevisionKey, str]:
    """The hash memory.get serves for each exact copy of a revision: the hash
    of the value it serves, not the stored column, which can differ for an object (the
    JSON column drops a null field). The value is read by each row's whole sorting key
    (the primary index prunes to their granules), hashed here and never returned. Under
    Postgres (`heads`) the value is the authority's head's, which `live_revisions` kept
    only at the version ClickHouse selected. On ClickHouse, a row revised between the two
    reads gets none rather than another revision's."""
    if not revisions:
        return {}
    if heads is not None:
        # memory.get serves the authority's head, whose value keeps a null field; every
        # revision here is its head's version (`_served`).
        return {
            _revision_key(r): served_content_sha256(
                parse_memory_value(heads[_row_key(r)].get("value"))
            )
            for r in revisions
        }
    keys = [_row_key(r) for r in revisions]
    params: dict[str, Any] = {"org": org, "keys": keys, "cap": len(keys), "max": max_bytes}
    in_label = label_scope.namespaces_sql(label, params, table="loom.memory")
    rows = await ch.query_all(
        f"""
        SELECT namespace, agent, user_id, session_id, memory_key, version, id, redacted, value
        FROM (
            SELECT namespace, agent, user_id, session_id, memory_key, version,
                   toString(memory_id) AS id, redacted_at IS NOT NULL AS redacted,
                   sensitivity, value_len, {SERVED_VALUE} AS value
            FROM loom.memory FINAL
            WHERE org = {{org:String}} AND {in_label} AND tombstoned_at IS NULL
              {_revision_expiry(include_expired)}
              AND (agent, user_id, session_id, memory_key)
                  IN {{keys:Array(Tuple(String, String, String, String))}}
            {_revision_order(label)}
        )
        WHERE sensitivity != 'high' AND value_len <= {{max:UInt32}}
        LIMIT {{cap:UInt32}}
        """,
        params=params,
    )
    # Decoded as memory.get decodes it: a string value is stored raw, not as JSON.
    return {_revision_key(r): served_content_sha256(parse_memory_value(r["value"])) for r in rows}
