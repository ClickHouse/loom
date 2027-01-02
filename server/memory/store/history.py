"""Version history of loom.memory, read from the append-only mirror
loom.memory_versions: one key's history, rollback diffs and historical rows.
The in-place redaction of a version lives in `redaction`.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any, Final, NamedTuple

from server.core import label_scope, naming, pg, request_work
from server.core.ch import decision_reads, own_write_reads, sequential_reads
from server.core.ch_params import chunks
from server.core.hashing import hash_text
from server.core.key_range import after_key_params, after_key_sql, upto_key_params, upto_key_sql
from server.core.naming import named
from server.core.repo_base import _CHClient, _default_client, query_all_sliced
from server.identity.domain.read_scope import ReadFilters, scope_and
from server.memory.domain.delete_marks import (
    AMEND_TRACE,
    CASCADE_TRACE,
    DELETE_VERSION_TRACE,
    MOVE_MARK,
    SET_ASIDE_TRACE,
    WITHDRAW_VERSION_TRACE,
)
from server.memory.domain.expire_reasons import ANONYMIZED_REASON, SWEEP_REASON_PREFIX
from server.memory.domain.protection import protected_sql
from server.memory.domain.rollback import Key, Page
from server.memory.store import pg_memory
from server.memory.store.rows import (
    MEMORY_PERSISTED_COLS,
    Identity,
    IdentityKey,
    MemoryRow,
    _hydrate,
    identity_key,
)
from server.memory.store.sql import _SEQUENTIAL, read_your_writes_enabled


@dataclass(frozen=True, slots=True)
class HistoryVersion:
    """One version of a key as `list_history` reads it; `value` is the stored
    text ('' when the value read found none) and `value_json` the version's JSON
    column as ClickHouse holds it, which with the text gives the value a ClickHouse
    head serves (`clickhouse_row_value`)."""

    memory_id: str
    version: int
    value: Any
    confidence: Any
    source_trace: Any
    pinned: Any
    created_at: Any
    updated_at: Any
    expires_at: Any
    tombstoned_at: Any
    redacted_at: Any
    redaction_reason: Any
    actor: str
    source_class: str
    agent: str
    user_id: str
    session_id: str
    status: str
    conflict_with: tuple[str, ...]
    tags: tuple[str, ...]
    sensitivity: str
    verified_at: Any
    verified_by: str
    verified_sha256: str
    confirmed_at: Any
    lock_mode: str
    lock_reason: str
    lock_until: Any
    # The world span the version states, the time its text anchors to, and when a
    # judged retirement took effect.
    valid_at: Any = None
    valid_to: Any = None
    temporal_anchor: Any = None
    invalid_at: Any = None
    # The reason `memory.reject` or a rejected proposal stored; '' when none.
    rejection_reason: str = ""
    # The next version of the key the history lists; None for the newest.
    next_version: int | None = None
    value_json: str = ""
    # Where the version is stored (its target, or the target's derived shadow) and its
    # label columns, each None when the read did not select it: what the run's record of
    # the read takes (`request_work.note_served_row`).
    namespace: str = ""
    label_set_id: int | None = None
    reach_removed: tuple[str, ...] | None = None

    @classmethod
    def from_row(cls, r: Mapping[str, Any]) -> HistoryVersion:
        return cls(
            memory_id=str(r.get("memory_id") or ""),
            version=int(r.get("version") or 0),
            value=r.get("value", ""),
            confidence=r.get("confidence"),
            source_trace=r.get("source_trace"),
            pinned=r.get("pinned"),
            created_at=r.get("created_at"),
            updated_at=r.get("updated_at"),
            expires_at=r.get("expires_at"),
            tombstoned_at=r.get("tombstoned_at"),
            redacted_at=r.get("redacted_at"),
            redaction_reason=r.get("redaction_reason"),
            actor=str(r.get("actor") or ""),
            # Required: a statement that left the column out would read as trusted.
            source_class=str(r["source_class"]),
            agent=str(r.get("agent") or ""),
            user_id=str(r.get("user_id") or "-"),
            session_id=str(r.get("session_id") or "-"),
            status=str(r.get("status") or "active"),
            conflict_with=tuple(str(c) for c in r.get("conflict_with") or ()),
            tags=tuple(r.get("tags") or ()),
            sensitivity=str(r.get("sensitivity") or ""),
            verified_at=r.get("verified_at"),
            verified_by=str(r.get("verified_by") or ""),
            verified_sha256=str(r.get("verified_sha256") or ""),
            confirmed_at=r.get("confirmed_at"),
            lock_mode=str(r.get("lock_mode") or ""),
            lock_reason=str(r.get("lock_reason") or ""),
            lock_until=r.get("lock_until"),
            valid_at=r.get("valid_at"),
            valid_to=r.get("valid_to"),
            temporal_anchor=r.get("temporal_anchor"),
            invalid_at=r.get("invalid_at"),
            rejection_reason=str(r.get("rejection_reason") or ""),
            # leadInFrame answers 0 past the last row
            next_version=int(r.get("_next") or 0) or None,
            value_json=str(r.get("value_json") or ""),
            namespace=str(r.get("namespace") or ""),
            label_set_id=int(r["label_set_id"] or 0) if "label_set_id" in r else None,
            reach_removed=(
                tuple(str(e) for e in r["reach_removed"] or ()) if "reach_removed" in r else None
            ),
        )


@dataclass(frozen=True, slots=True)
class HistoryTarget:
    """The identity of one version of a memory: the key a redaction of it acts on."""

    namespace: str
    agent: str
    user_id: str
    session_id: str
    memory_key: str
    version: int
    org: str
    memory_id: str
    content_sha256: str  # the hash of the version's text, which its search rows carry too
    tags: tuple[str, ...] = ()
    redacted_at: str | None = None
    expires_at: str | None = None
    source_trace: str = ""  # names the review candidate an accepted draft came from
    # None when the store does not hold it: a journal revision whose payload was cleared
    # names neither its type nor its tags.
    memory_type: str | None = ""
    # The version's label columns, which decide who may read it (`label_scope.admits`).
    input_namespaces: tuple[str, ...] = ()
    label_set_id: int = 0
    reach_removed: tuple[str, ...] = ()

    @classmethod
    def from_row(cls, r: Mapping[str, Any]) -> HistoryTarget:
        return cls(
            org=str(r.get("org") or ""),
            memory_id=str(r.get("memory_id") or ""),
            namespace=str(r.get("namespace") or ""),
            agent=str(r.get("agent") or ""),
            user_id=str(r.get("user_id") or ""),
            session_id=str(r.get("session_id") or ""),
            memory_key=str(r.get("memory_key") or ""),
            version=int(r.get("version") or 0),
            content_sha256=str(r.get("content_sha256") or ""),
            tags=tuple(r.get("tags") or ()),
            redacted_at=str(r["redacted_at"]) if r.get("redacted_at") else None,
            expires_at=str(r["expires_at"]) if r.get("expires_at") is not None else None,
            source_trace=str(r.get("source_trace") or ""),
            memory_type=r.get("memory_type", ""),
            input_namespaces=tuple(r.get("input_namespaces") or ()),
            label_set_id=int(r.get("label_set_id") or 0),
            reach_removed=tuple(r.get("reach_removed") or ()),
        )


# Every persisted column but the version stamp, `entities` and the idempotency key, which
# only the keyed version holds; `content_sha256` stands in for the value, which the version
# list does not read.
_SAME_STATE_COLS = tuple(
    c
    for c in MEMORY_PERSISTED_COLS
    if c not in ("version", "entities", "value", "value_json", "client_op_id")
)
_STATE_HASH = f"cityHash64(tuple({', '.join(_SAME_STATE_COLS)}))"


# The columns of a version `HistoryVersion` reads, its value aside: its label columns too,
# since the key's versions in the target's derived shadow are listed beside its own.
_HISTORY_COLS = """memory_id, version, confidence, source_trace, pinned,
               created_at, updated_at, expires_at, tombstoned_at, redacted_at, redaction_reason,
               actor, source_class, agent, user_id, session_id, status, conflict_with, tags,
               sensitivity, verified_at, verified_by, verified_sha256, confirmed_at,
               lock_mode, lock_reason, lock_until,
               valid_at, valid_to, temporal_anchor, invalid_at, rejection_reason,
               namespace, label_set_id, reach_removed"""


async def list_history(
    identity: Identity,
    memory_key: str,
    *,
    scope: ReadFilters,
    limit: int = 100,
    after_ns: int | None = None,
    through_ns: int | None = None,
    below: int | None = None,
    without: Sequence[tuple[str, int]] = (),
    ch: _CHClient | None = None,
) -> list[HistoryVersion]:
    """Version history of one memory_key, newest-first, including
    tombstoned + redacted rows; entity-only re-emits are left out, and so is each
    version the label scope of the namespace's target leaves out.

    `identity` naming a derived shadow reads that shadow's versions alone, each judged by
    its target's label scope (`label_scope.shadows_alone`), as a caller's scope of the
    shadow's own name judges them; a read with no caller reads none of them.

    `without` names (memory_id, version) pairs read as if they were never stored: no
    version is compared with one, and none is another's `next_version`.

    `after_ns` and `through_ns` keep the versions above the one and at or below the
    other, and `below` those under a version a page before ended at. The three apply
    after the re-emits are left out and each version is given the next one listed
    (`next_version`), so the first version of a period is still compared with the
    version before it, and its period ends at the next listed version whatever the
    page holds.

    Reads loom.memory_versions — the append-only mirror a materialized view
    fills on every INSERT into loom.memory — UNIONed with the
    live table's still-unmerged rows, deduplicated on (memory_id, version).
    loom.memory alone is ReplacingMergeTree(version): a background merge
    keeps only the head, so it cannot serve as the history."""
    ch = ch or _default_client()
    # Agent "*" reads the key's history under every writer, of a named user and
    # session, as get_by_key's wildcard does ('-' and '*' name none): a key another
    # client wrote has a history too; each row names its writer.
    # Each version is judged by its own label columns: both tables hold one row a version
    # (`LIMIT 1 BY` drops the repeat), so a version the request may not read is absent.
    # The versions the condition leaves out are read too, so the read holds the request's
    # store figures back by its scope.
    params: dict[str, Any] = {}
    target = await label_scope.scope(identity.org, [naming.target_of(identity.namespace)])
    # A shadow's versions are the shadow's rows alone of the target's scope, as the loader
    # reads a caller's scope of the shadow's name. Built here, a read with no caller, whose
    # scope of that name is its plain filter, reads no version of the shadow.
    label = label_scope.shadows_alone(target) if naming.is_shadow(identity.namespace) else target
    await request_work.withhold_store_parts_under(identity.org, label)
    in_label = label_scope.namespaces_sql(label, params, table="loom.memory_versions")
    if identity.agent == "*":
        ident_where = f"""org = {{org:String}} AND {in_label}
          AND memory_key = {{k:String}}"""
        for column, param, value in (
            ("user_id", "u", identity.user_id),
            ("session_id", "s", identity.session_id),
        ):
            if named(value, wildcard=True):
                ident_where += f" AND {column} = {{{param}:String}}"
    else:
        ident_where = f"""org = {{org:String}} AND {in_label}
          AND agent = {{a:String}} AND user_id = {{u:String}}
          AND session_id = {{s:String}}
          AND memory_key = {{k:String}}"""
    # The version list is read without the value column (the union scans the
    # identity's whole history), then the values
    # of the listed versions alone — 13.6 MB → under 1 MB for eight versions.
    cols = _HISTORY_COLS
    params |= {
        "org": identity.org,
        "a": identity.agent,
        "u": identity.user_id,
        "s": identity.session_id,
        "k": memory_key,
        "limit": limit,
    }
    # A wildcard-agent history spans writers, never users outside the read scope.
    ident_where += scope_and(scope, params)
    if without:
        ident_where += " AND (memory_id, version) NOT IN {without:Array(Tuple(UUID, UInt64))}"
        params["without"] = [(m, int(v)) for m, v in without]
    page = ""
    for name, test, bound in (
        ("after_ns", "version > {after_ns:UInt64}", after_ns),
        ("through_ns", "version <= {through_ns:UInt64}", through_ns),
        ("below", "version < {below:UInt64}", below),
    ):
        if bound is not None:
            page += f" AND {test}"
            params[name] = int(bound)
    # A version that reads like the one before it, `entities` aside, is the entity
    # tagger's re-emit: a caller's write stamps `updated_at`, a re-emit carries it
    # forward. Compare adjacent versions of the key. A consolidation can put a
    # different memory id between two identical states of the original id.
    rows = await ch.query_all(
        f"""
        SELECT {cols}, _next
        FROM (
        SELECT {cols},
               leadInFrame(version) OVER (
                   PARTITION BY agent, user_id, session_id ORDER BY version
                   ROWS BETWEEN UNBOUNDED PRECEDING AND UNBOUNDED FOLLOWING) AS _next
        FROM (
            SELECT *,
                   lagInFrame(_state) OVER w AS _prev_state,
                   row_number() OVER w AS _n
            FROM (
                SELECT * FROM (
                    SELECT {cols}, content_sha256, {_STATE_HASH} AS _state
                    FROM loom.memory_versions WHERE {ident_where}
                    UNION ALL
                    SELECT {cols}, content_sha256, {_STATE_HASH} AS _state
                    FROM loom.memory WHERE {ident_where}
                )
                LIMIT 1 BY memory_id, version
            )
            WINDOW w AS (PARTITION BY agent, user_id, session_id ORDER BY version
                         ROWS BETWEEN 1 PRECEDING AND CURRENT ROW)
        )
        WHERE NOT (_n > 1 AND content_sha256 != '' AND _state = _prev_state)
        )
        WHERE true{page}
        ORDER BY version DESC
        LIMIT {{limit:UInt32}}
        """,
        params=params,
    )
    if not rows:
        return []
    values = await ch.query_all(
        f"""
        SELECT memory_id, version, value, value_json
        FROM (
            SELECT memory_id, version, value, toString(value_json) AS value_json
            FROM loom.memory_versions
            WHERE {ident_where} AND version IN {{vs:Array(UInt64)}}
            UNION ALL
            SELECT memory_id, version, value, toString(value_json) AS value_json
            FROM loom.memory
            WHERE {ident_where} AND version IN {{vs:Array(UInt64)}}
        )
        LIMIT 1 BY memory_id, version
        """,
        params={**params, "vs": [int(r["version"]) for r in rows]},
    )
    # Keyed on (memory_id, version): a namespace-wide read spans
    # several writers' rows of the key.
    by_row = {(str(v["memory_id"]), int(v["version"])): v for v in values}
    out = []
    for r in rows:
        v = by_row.get((str(r["memory_id"]), int(r["version"]))) or {}
        out.append(
            HistoryVersion.from_row(
                {**r, "value": v.get("value", ""), "value_json": v.get("value_json", "")}
            )
        )
    return out


async def versions_by_hashes(
    identity: Identity, memory_key: str, hashes: Sequence[str], *, ch: _CHClient | None = None
) -> dict[str, HistoryVersion]:
    """content hash -> the newest version of the key holding it, with its value: the texts
    a decision's review records name by hash. `identity` names the key's target, whose
    label condition admits the rows of its shadow's sets the request reads: a shadow named
    as the target holds none of its sets and would read every row of it. A hash no version
    holds any longer (deleted by a purge, an erasure or a mutation), or only versions the
    namespace's label scope leaves out, is absent. The condition is applied after the merge,
    so the read holds the request's store figures back by its scope
    (`request_work.withhold_store_parts_under`)."""
    wanted = sorted({h for h in hashes if h})
    if not wanted:
        return {}
    params: dict[str, Any] = {
        "org": identity.org,
        "a": identity.agent,
        "u": identity.user_id,
        "s": identity.session_id,
        "k": memory_key,
        "hashes": wanted,
    }
    label = await label_scope.scope(identity.org, [identity.namespace])
    await request_work.withhold_store_parts_under(identity.org, label)
    in_label = label_scope.namespaces_sql(label, params, table="loom.memory_versions")
    rows = await (ch or _default_client()).query_all(
        f"""
        SELECT {_HISTORY_COLS}, value, toString(value_json) AS value_json, content_sha256
        FROM loom.memory_versions FINAL
        WHERE org = {{org:String}} AND {in_label} AND agent = {{a:String}}
          AND user_id = {{u:String}} AND session_id = {{s:String}} AND memory_key = {{k:String}}
          AND content_sha256 IN {{hashes:Array(String)}}
        ORDER BY version DESC
        LIMIT 1 BY content_sha256
        """,
        params=params,
    )
    return {hash_text(r["content_sha256"]): HistoryVersion.from_row(r) for r in rows}


async def key_versions(
    org: str, namespace: str, memory_key: str, *, limit: int, ch: _CHClient | None = None
) -> list[dict[str, Any]]:
    """The newest `limit` versions of `memory_key` under every identity, newest first: each
    one's version, status and creation time (`memory.backlinks`). Each version is judged by
    its own label columns, as `list_history` judges them, so one the namespace's label scope
    leaves out is absent, and the read holds the request's store figures back by its scope
    (`request_work.withhold_store_parts_under`)."""
    params: dict[str, Any] = {"org": org, "k": memory_key, "lim": limit}
    label = await label_scope.scope(org, [namespace])
    await request_work.withhold_store_parts_under(org, label)
    in_label = label_scope.namespaces_sql(label, params, table="loom.memory_versions")
    return await (ch or _default_client()).query_all(
        "SELECT version, status, toString(created_at) AS created_at FROM loom.memory_versions "
        f"WHERE org = {{org:String}} AND {in_label} AND memory_key = {{k:String}} "
        "ORDER BY version DESC LIMIT {lim:UInt32}",
        params,
    )


async def find_history_target(
    org: str,
    memory_id: str,
    version: int,
    *,
    ch: _CHClient | None = None,
) -> HistoryTarget | None:
    """The row of `(memory_id, version)`, or None when there is none (a version that does
    not exist scrubs nothing): the key a redaction of it acts on, and its label columns,
    read with no label condition. A namespace restored from another, or into itself under
    another agent, keeps the id under other keys and fresh versions, so the version names
    one row. Under the Postgres authority it is read from the journal, so a version not yet
    delivered to ClickHouse is redacted too, then from ClickHouse, which holds every
    version past the journal's horizon, without a sequential read."""
    ch = ch or _default_client()
    if pg.enabled():
        row = await pg_memory.history_target(org, memory_id, version)
        if row is not None:
            return HistoryTarget.from_row(row)
        return await _delivered_target(org, memory_id, version, ch)
    with sequential_reads():
        return await _delivered_target(org, memory_id, version, ch)


async def copy_traces(
    key: IdentityKey, memory_id: str, first: int, last: int, *, ch: _CHClient | None = None
) -> set[str]:
    """The source traces of the versions of `memory_id` on `key` from `first` to `last`: a
    redaction's later copies (`redaction_lineage.later_copies`), a contiguous run of the
    key's versions, in one read per store whatever their number. Read as
    `find_history_target` reads a version: under the Postgres authority from the journal and
    from ClickHouse."""
    ch = ch or _default_client()
    if pg.enabled():
        journal = await pg_memory.copy_traces(key, memory_id, first, last)
        return journal | await _delivered_traces(key, memory_id, first, last, ch)
    with sequential_reads():
        return await _delivered_traces(key, memory_id, first, last, ch)


async def _delivered_traces(
    key: IdentityKey, memory_id: str, first: int, last: int, ch: _CHClient
) -> set[str]:
    """`copy_traces` over ClickHouse's rows."""
    org, namespace, agent, user_id, session_id, memory_key = key
    at = (
        "org = {org:String} AND namespace = {ns:String} AND agent = {agent:String}"
        " AND user_id = {u:String} AND session_id = {sid:String}"
        " AND memory_key = {key:String} AND memory_id = {mid:UUID}"
        " AND version BETWEEN {first:UInt64} AND {last:UInt64}"
    )
    rows = await ch.query_all(
        f"""
        SELECT DISTINCT source_trace FROM (
            SELECT source_trace FROM loom.memory_versions WHERE {at}
            UNION ALL
            SELECT source_trace FROM loom.memory WHERE {at}
        )
        """,
        params={
            "org": org,
            "ns": namespace,
            "agent": agent,
            "u": user_id,
            "sid": session_id,
            "key": memory_key,
            "mid": memory_id,
            "first": first,
            "last": last,
        },
    )
    return {str(r["source_trace"] or "") for r in rows}


# The largest version a store holds: the Postgres journal keeps it in a bigint, and a
# version is a nanosecond stamp, far below it.
VERSION_MAX: Final = 2**63 - 1  # not a setting: the stores' integer width


async def find_history_targets(
    org: str, spans: Sequence[tuple[str, int, int]], *, ch: _CHClient | None = None
) -> list[HistoryTarget]:
    """The stored versions each span `(memory_id, first, last)` names in `org`: every
    version of the memory (a UUID as the server spells it) from `first` to `last`, each
    once, cut to the versions a store can hold (above 0, at most `VERSION_MAX`). Under the
    Postgres authority the journal is read first and ClickHouse for the spans it holds no
    version of; under ClickHouse alone with a sequential read. A decision read: a restore
    takes a matched version's label, and a version missed would be written under its
    caller's labels instead."""
    ch = ch or _default_client()
    cut = {(str(m), max(int(lo), 1), min(int(hi), VERSION_MAX)) for m, lo, hi in spans}
    wanted = sorted(s for s in cut if s[1] <= s[2])
    if not wanted:
        return []
    if pg.enabled():
        found = [HistoryTarget.from_row(r) for r in await pg_memory.history_targets(org, wanted)]
        held: dict[str, list[int]] = {}
        for t in found:
            held.setdefault(t.memory_id, []).append(t.version)
        if left := [
            (m, lo, hi) for m, lo, hi in wanted if not any(lo <= v <= hi for v in held.get(m, ()))
        ]:
            with decision_reads():
                found += await _delivered_targets(org, left, ch)
        return found
    with sequential_reads(), decision_reads():
        return await _delivered_targets(org, wanted, ch)


# The columns `find_history_target` reads of a version.
_TARGET_COLS = (
    "org, memory_id, namespace, agent, user_id, session_id, memory_key, version, "
    "toStringCutToZero(content_sha256) AS content_sha256, tags, redacted_at, expires_at, "
    "source_trace, memory_type, input_namespaces, label_set_id, reach_removed"
)


def _target_sql(at: str, limit: str) -> str:
    """The read of the versions where `at` holds, from both tables, a redacted copy of a
    version first, cut by `limit`."""
    return f"""
        SELECT org, toString(memory_id) AS memory_id, namespace, agent, user_id, session_id,
               memory_key, version, content_sha256, tags, redacted_at, expires_at,
               source_trace, memory_type, input_namespaces, label_set_id, reach_removed
        FROM (
            SELECT {_TARGET_COLS} FROM loom.memory_versions WHERE {at}
            UNION ALL
            SELECT {_TARGET_COLS} FROM loom.memory WHERE {at}
        )
        ORDER BY isNotNull(redacted_at) DESC
        {limit}
        """


async def _delivered_targets(
    org: str, spans: Sequence[tuple[str, int, int]], ch: _CHClient
) -> list[HistoryTarget]:
    """`find_history_targets` over ClickHouse's rows, a redacted copy of a version first,
    as `_delivered_target` reads one: the ids narrow the read by the tables' index, and
    each span bounds its id's versions."""
    at = (
        "org = {org:String} AND memory_id IN {ids:Array(UUID)} AND arrayExists("
        "s -> s.1 = memory_id AND version BETWEEN s.2 AND s.3, "
        "{spans:Array(Tuple(UUID, UInt64, UInt64))})"
    )
    sql = _target_sql(at, "LIMIT 1 BY memory_id, version")
    rows: list[dict[str, Any]] = []
    for part in chunks(spans):
        ids = sorted({m for m, _, _ in part})
        rows += await ch.query_all(sql, {"org": org, "ids": ids, "spans": part})
    return [HistoryTarget.from_row(r) for r in rows]


async def _delivered_target(
    org: str, memory_id: str, version: int, ch: _CHClient
) -> HistoryTarget | None:
    """`find_history_target` over ClickHouse's rows."""
    at = "org = {org:String} AND memory_id = {mid:UUID} AND version = {v:UInt64}"
    r = await ch.query_one(
        _target_sql(at, "LIMIT 1"), params={"org": org, "mid": memory_id, "v": version}
    )
    return None if r is None else HistoryTarget.from_row(r)


# The end of a row's retention window of `{days:UInt32}` days, and the epoch second
# `{now_s:UInt32}` it is tested at. Both are bound: every statement of a request tests
# the same instant, the one its handler refused an earlier `as_of` against.
_WINDOW_END = "created_at + INTERVAL {days:UInt32} DAY"
_WINDOW_NOW = "toDateTime({now_s:UInt32}, 'UTC')"
RETAINED_SQL = f" AND {_WINDOW_END} > {_WINDOW_NOW}"


@dataclass(frozen=True, slots=True)
class LabelTerms:
    """A request's label condition (`label_scope.namespaces_sql`) over the two sides of a
    rollback's change row, with the namespace column `stored_ns`: `head` over the key's
    head now (alias `now`), `version` over its version as of the instant (alias `at`),
    each value bound in `params`. A key is the caller's when what the caller reads at it
    changes: every row it has is admitted, or the one admitted is live and the other is
    not admitted, so the key comes into or goes out of its reads. With `unread`, the
    terms read the keys whose head the caller does not read (`others`)."""

    head: str
    version: str
    params: Mapping[str, Any]
    unread: bool = False

    def others(self) -> LabelTerms:
        """The terms of the keys whose head the caller does not read."""
        return replace(self, unread=True)


# The label columns of each side of a change row the terms test: the head's as stored,
# the version's of its newest version at or before the instant (`label_scope.newest_label`),
# each with its writer, which an own-row term tests (`label_scope.NEWEST_WRITER`).
_HEAD_LABEL = ", namespace AS stored_ns, reach_removed, label_set_id, actor"
_VERSION_LABEL = (
    f", any(namespace) AS stored_ns, {label_scope.newest_label()}, {label_scope.NEWEST_WRITER}"
)
# Whether the caller reads each side of a change row (a side with no row reads as
# version 0), and the keys that are the caller's (`LabelTerms`): every row admitted, or
# one of the two admitted, the version then live or the head (a delete over a version the
# caller does not read is a key gone already, as it is with no version then).
_SEEN = (
    ", toUInt8(version_now != 0 AND {head}) AS seen_now,"
    " toUInt8(version_at != 0 AND {version}) AS seen_at"
)
_SEEN_KEY = (
    "((seen_now OR version_now = 0) AND (seen_at OR version_at = 0)"
    " OR version_now != 0 AND version_at != 0 AND (seen_now AND NOT seen_at"
    " OR seen_at AND NOT tombstoned_then AND NOT seen_now))"
)
# The keys whose head the caller does not read (`LabelTerms.others`), which the rollback
# writes apart: a key that comes into its reads is one of these too. A key whose head it
# reads is the call's, whether or not it reads the version then.
_UNSEEN_HEAD = "(version_now != 0 AND NOT seen_now)"
# A key that comes into the caller's reads: it reads the version then and not the head
# (`one_row`). It comes after the keys the caller reads whole and takes no place in the
# bound, since whether the pass writes it depends on the head the caller does not read, and
# every one is counted on each row (`seen_reinstate`). A key that goes out of its reads, the
# head read and the version then not, is one a key created since is to the caller, and
# sorts and takes its place in the bound as one does.
_ONE_ROW = ", toUInt8(version_now != 0 AND seen_at AND NOT seen_now) AS one_row"
_SEEN_REINSTATE = ", sum(one_row) OVER () AS seen_reinstate"
# The label columns of the version then, for the read of the labels of the keys that come
# into the caller's reads (`rollback_incoming_labels`).
_INPUTS_THEN = ", argMax(input_namespaces, version) AS inputs_then"
_LABEL_THEN = ", at.label_set_id AS label_then, at.reach_removed AS removed_then, inputs_then"
# A key no plan writes: no head, or a delete over no version then or over one no plan puts
# back (`_WITHHELD`). For the caller, a delete over a version it does not read too.
_SETTLED = "toUInt8(version_now = 0 OR (version_at = 0 OR withheld_then) AND tombstoned_now)"
_SETTLED_SEEN = "toUInt8(version_now = 0 OR tombstoned_now AND (NOT seen_at OR withheld_then))"


def _unprefixed(expr: str, prefix: str) -> str:
    """`expr` without the leading `prefix` (a bound parameter's name)."""
    return (
        f"if(startsWith({expr}, {{{prefix}:String}}),"
        f" substring({expr}, length({{{prefix}:String}}) + 1), {expr})"
    )


# memory.set_aside's prefix goes on a reinstated decision whose set-aside state differs
# from the head it is written over (`namespace_rollback._reinstate_row`), so it is left out
# of both sides: the state itself is in the tags.
_HEAD_TRACE = _unprefixed("source_trace", "rb_aside")
# A version's `source_trace` as a reinstatement writes it (`delete_marks.carried_trace`),
# set-aside prefix aside: a tombstone keeps its own; another version drops a removal's or
# the cascade's trace, memory.amend's and memory.set_aside's prefixes and a move marker.
_TRACE_BODY = _unprefixed(_unprefixed("source_trace", "rb_amend"), "rb_aside")
_CARRIED_TRACE = (
    f"multiIf(tombstoned_at IS NOT NULL, {_HEAD_TRACE},"
    " arrayExists(p -> startsWith(source_trace, p), {rb_dropped:Array(String)}), '',"
    f" splitByString({{rb_moved:String}}, {_TRACE_BODY})[1])"
)
_TRACE_MARKS: Final = {
    "rb_aside": SET_ASIDE_TRACE,
    "rb_amend": AMEND_TRACE,
    "rb_dropped": [DELETE_VERSION_TRACE, WITHDRAW_VERSION_TRACE, CASCADE_TRACE],
    "rb_moved": MOVE_MARK,
    "rb_swept": SWEEP_REASON_PREFIX,
    "rb_anonymized": ANONYMIZED_REASON,
}
# Each column of a version as a reinstatement writes it, where that is not the column as
# stored (`rows.build_memory_version_row`): a sweep's marker stays only on its tombstone,
# a hold's and an attestation's marks go with them, a proposal is reviewed, and the
# capture schedule ends on a deleted, pinned or attested row.
_WRITTEN: Final = {
    "expire_reason": (
        "if(tombstoned_at IS NULL AND startsWith(expire_reason, {rb_swept:String}),"
        " '', expire_reason)"
    ),
    "source_trace": _CARRIED_TRACE,
    "requires_review": "toUInt8(requires_review OR status = 'proposed')",
    "pinned_by": "if(pinned, pinned_by, '')",
    "verified_via": "if(verified_by != '', verified_via, '')",
    "capture_demote_days": (
        "if(tombstoned_at IS NOT NULL OR pinned OR verified_by != '', NULL, capture_demote_days)"
    ),
}
# The columns a head is compared on with its version as of the instant: those
# `_SAME_STATE_COLS` compares but `updated_at`, which the reinstatement stamps.
_REINSTATED_COLS = tuple(c for c in _SAME_STATE_COLS if c != "updated_at")
# A head's state as stored, and a version's as a reinstatement of it writes it, so a head a
# rollback wrote holds its version's state.
_HEAD_STATE = "cityHash64(tuple({}))".format(
    ", ".join(_HEAD_TRACE if c == "source_trace" else c for c in _REINSTATED_COLS)
)
_REINSTATED_STATE = "cityHash64(tuple({}))".format(
    ", ".join(_WRITTEN.get(c, c) for c in _REINSTATED_COLS)
)


# A version an `anonymize` expiry wrote, or one that carries its marker since: a read of
# the past withholds every version of the key at or below the newest of them, under either
# of the key's names for a reader of both (`past_time._BOUNDS_SQL`), so under the name that
# stores it that one is the key's version as of any earlier instant.
# Every version stored at the key under the name counts, whoever reads it, as the newest at
# or before the instant is the version then whoever reads it: a plan takes one history for
# each stored key, where a read leaves out another person's kept version. What such a
# version decides under the key's other name: `_WITHHELD`.
_ANONYMIZED: Final = "startsWith(redaction_reason, {rb_anonymized:String})"
# Whether a group of the `at` leg is of a key with a version then. A key has none with no
# version at or before the instant, a key created since, whatever an expiry wrote of it;
# nor with a delete then under a version above the instant that carries the marker, a
# version of a life begun since, whose head is removed as a key created since is. A
# delete then with no such version above it is the version then.
_HAD_A_VERSION: Final = (
    "min(version) <= {v:UInt64} AND (max(version) <= {v:UInt64}"
    " OR NOT argMaxIf(tombstoned_at IS NOT NULL, version, version <= {v:UInt64}))"
)
# A key is held under two names, the namespace and its derived shadow (`naming.key_names`),
# and an expiry writes its version under the name of the row it anonymizes alone, while a
# read of the past withholds every version of the key at or below that one under either
# name from a reader of both: it folds the marker over the names whose head its request
# reads (`past_time._key_wide`). `marked_other` is the newest version an expiry wrote
# under the key's other name, 0 for none, whoever's kept version it is, whatever its label
# and whoever reads that name's head: a version put back is read by everyone its name
# admits, so the plan counts every such version where a read counts those its reader
# reads. It is read as the guard reads it, by the key's columns and with no retention
# window. The version an expiry wrote is the oldest live version that carries the marker
# and the expiry's stamp (`_WROTE`): a copy of it, a pin or a version put back, keeps the
# stamp and counts as the version it copies, so it covers nothing above that version, and
# a version a rollback puts back under one name changes nothing of what the other name's
# plan puts back. A delete that carries the marker is such a copy and is not counted. The
# read of the past counts both by their own versions.
# A key whose version then no rollback puts back under the name planned: a live version
# without the marker at or below `marked_other`. The key is planned as one with no
# version then, a key created since: its head is removed, a value written since the
# instant with it, and a head that is a delete is gone already. A head above the version
# then that holds that version's state, a copy of it written since, is removed as any
# other is; the version then itself, a head unchanged since the instant, is no change and
# stays. A version then that carries the marker holds no text and is put back as any
# other, and so is a delete; a key with no head is not brought back, and a head only a
# person may change stays counted as one.
_WITHHELD: Final = (
    "version_now != 0 AND version_at != 0 AND NOT tombstoned_then AND NOT marked_then"
    " AND version_at <= marked_other AND NOT protected_now"
)
# The stamp of the expiry that wrote a version that carries the marker, which every copy
# of that version keeps: when it anonymized the row, to the second.
_STAMP: Final = "ifNull(toUnixTimestamp(redacted_at), 0)"


# The key columns a page of a rollback's pass is bounded on, in the tables' sort order.
_PAGE_KEY: Final = ("agent", "user_id", "session_id", "memory_key")
_PAGE_TYPES: Final = ("String",) * len(_PAGE_KEY)


async def rollback_change_rows(
    org: str,
    namespace: str,
    version_at: int,
    *,
    memory_keys: list[str] | None = None,
    limit: int = 5000,
    retention_days: int | None = None,
    now_s: int = 0,
    keep_protected: bool = False,
    terms: LabelTerms | None = None,
    page: Page | None = None,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """Keys whose head now differs from their version as of `version_at`.

    FULL OUTER JOIN of the live heads (loom.memory FINAL) with each key's
    version then (loom.memory_versions): its highest version ≤ version_at, or,
    where an `anonymize` expiry wrote a version of the key above that one, the
    newest version that carries the expiry's marker (`_ANONYMIZED`), the marker
    a read as of `version_at` answers for the key. A key with no version ≤
    version_at has none, whatever an expiry wrote since, and neither has a key
    that was a delete then under a version that carries the marker, a version
    of a life begun since (`_HAD_A_VERSION`). A side with no row reads as
    version 0 (join_use_nulls=0). Returns up to `limit + 1` rows so
    the caller can tell truncation from an exact fit. A key whose head already
    holds what its version then held is left out: both are deletes, or the head
    holds every column of that version as a reinstatement writes it
    (`_REINSTATED_STATE`), so a rollback sent again goes on past the keys an
    earlier one returned; a head that holds the state of a version no plan
    puts back (`_WITHHELD`) is not left out. The rows no plan writes, a key
    with no head or one born after `version_at` and deleted since (`settled`),
    come after the others, so no page is full of them. `retention_days` is
    the retention window in force on the namespace's memory, tested at the
    epoch second `now_s`: a version past it is not read, whether or not a
    merge has removed its row. A head first written longer ago than the window is
    excluded when the history holds no version of its key at or before
    `version_at`, or when the head's own version is at or before it: the
    window removed the versions that would say whether the head changed.
    With `keep_protected`, a head only a person may change is marked
    (`protected_now`), comes after every other key, so that no page is full of
    keys the caller leaves, and is counted on each row over all of them
    (`protected`). With `terms`, only the keys the caller sees change are read
    (`LabelTerms`), each with whether it reads the head (`seen_now`) and the
    version then (`seen_at`), so the bound and the count of protected keys are of
    those keys alone, and a head it does not read is never marked protected; a key
    that comes into its reads, its version then read and its head not (`one_row`),
    comes after the others and is counted on each row (`seen_reinstate`; their labels:
    `rollback_incoming_labels`); one that goes out of them, its head read and its version
    then not, sorts as a key created since does; one whose head it reads is a delete over
    a version it does not read is settled. With `terms.unread`, the keys whose head the
    caller does not read.

    `page`: the keys of that range alone, in the table's key order, protected and
    settled keys among the rest, so a pass that reads range after range goes past
    the keys it leaves and reads each key's rows once.

    A key whose version then no plan puts back (`_WITHHELD`) is marked
    (`withheld_then`) and planned as a key created since is, its head removed,
    a copy of that version written since too, or gone already where that head
    is a delete (`settled`). With `terms`, the caller's read marks such a key
    where it reads the head: one whose version then alone it reads counts as
    coming into its reads, as any does, and is the pass's, whose read marks it."""
    ch = ch or _default_client()
    select, params, order = _change_statement(
        org,
        namespace,
        version_at,
        memory_keys=memory_keys,
        retention_days=retention_days,
        now_s=now_s,
        keep_protected=keep_protected,
        terms=terms,
        page=page,
    )
    return await ch.query_all(
        f"""
        {select}
        ORDER BY {order}
        LIMIT {{lim:UInt32}}
        SETTINGS join_use_nulls = 0
        """,
        params=params | {"lim": limit + 1},
    )


async def rollback_incoming_labels(
    org: str,
    namespace: str,
    version_at: int,
    *,
    memory_keys: list[str],
    terms: LabelTerms,
    retention_days: int | None = None,
    now_s: int = 0,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """The labels of the versions as of `version_at` of the keys of `memory_keys` that come
    into the reads of the caller of `terms` (`one_row` of `rollback_change_rows`, read with
    the same arguments), past any bound: `memory_key`, `label_set_id`, `reach_removed` and
    `input_namespaces`, one row for each key and label. Each is the label of a row `terms`
    admits, so the caller reads it. At most one row for each identity under the names."""
    ch = ch or _default_client()
    select, params, _ = _change_statement(
        org,
        namespace,
        version_at,
        memory_keys=memory_keys,
        retention_days=retention_days,
        now_s=now_s,
        terms=terms,
        labels=True,
    )
    return await ch.query_all(
        f"""
        SELECT DISTINCT memory_key, label_then AS label_set_id, removed_then AS reach_removed,
               inputs_then AS input_namespaces
        FROM ({select})
        WHERE one_row
        ORDER BY memory_key, label_set_id
        SETTINGS join_use_nulls = 0
        """,
        params=params,
    )


def _change_statement(
    org: str,
    namespace: str,
    version_at: int,
    *,
    memory_keys: list[str] | None,
    retention_days: int | None,
    now_s: int,
    keep_protected: bool = False,
    terms: LabelTerms | None = None,
    page: Page | None = None,
    labels: bool = False,
) -> tuple[str, dict[str, Any], str]:
    """The change read of `rollback_change_rows` before its order and bound, its
    parameters, and its order. With `labels`, the caller's read (`terms`, not
    `terms.unread`) selects the label columns of each version then (`_LABEL_THEN`) in place
    of the count of the keys that come into its reads. The `at` leg groups, for each key
    with a version then (`_HAD_A_VERSION`), its versions at or before `version_at` and the
    ones that carry an `anonymize` expiry's marker (`_ANONYMIZED`): the newest of the group
    is the key's version then, and every column of the leg, its state and its label among
    them, is that version's, the row a reinstatement writes. The `other` leg reads, for
    each key of the same filter and page, the newest version an expiry wrote under the
    key's other name (`marked_other`: of the live versions that carry the marker, the
    oldest of each stamp, and of those the newest), which decides the keys no plan puts
    back (`_WITHHELD`): marked, and planned as keys with no version then."""
    key_filter = " AND memory_key IN {keys:Array(String)}" if memory_keys else ""
    params: dict[str, Any] = {
        "org": org,
        "ns": namespace,
        "v": version_at,
        "rb_other": naming.other_key_name(namespace),
        **_TRACE_MARKS,
    }
    if memory_keys:
        params["keys"] = list(memory_keys)
    if page is not None and page.after is not None:
        # Column by column, which the primary key's index reads as a range.
        key_filter += f" AND {after_key_sql(_PAGE_KEY, _PAGE_TYPES)}"
        params |= after_key_params(page.after)
    if page is not None and page.upto is not None:
        key_filter += f" AND {upto_key_sql(_PAGE_KEY, _PAGE_TYPES)}"
        params |= upto_key_params(page.upto)
    head_label = version_label = seen = reach = shown = ""
    withheld = _WITHHELD
    settled, order = (
        _SETTLED,
        "greatest(protected_now, settled), memory_key, agent, user_id, session_id",
    )
    if terms is not None:
        head_label, version_label = _HEAD_LABEL, _VERSION_LABEL
        seen = _SEEN.format(head=terms.head, version=terms.version)
        reach = f" AND {_UNSEEN_HEAD if terms.unread else _SEEN_KEY}"
        if not terms.unread:
            shown, settled, seen = " AND seen_now", _SETTLED_SEEN, seen + _ONE_ROW
            # The call writes the keys whose head the caller reads: a key it reads the
            # version then of alone is the pass's, whose read marks it.
            withheld += " AND seen_now"
            if labels:
                version_label += _INPUTS_THEN
                seen += _LABEL_THEN
            else:
                seen += _SEEN_REINSTATE
            order = (
                "greatest(protected_now, settled), one_row, memory_key, agent, user_id, session_id"
            )
        params |= terms.params
    if page is not None:
        order = ", ".join(_PAGE_KEY)
    kept = retained = ""
    if retention_days:
        # The history may hold a later life of the head's key and not the head's own
        # version. A key with no head reads as `version_now` 0 and stays in the plan.
        kept = f""" AND NOT ({_WINDOW_END} <= {_WINDOW_NOW}
              AND (version_at = 0 OR version_now BETWEEN 1 AND {{v:UInt64}}))"""
        retained = RETAINED_SQL
        params |= {"days": int(retention_days), "now_s": int(now_s)}
    protected_head, protected = "0", "0"
    if keep_protected:
        protected_head, protected = protected_sql(), "sum(protected_now) OVER ()"
    select = f"""
        SELECT agent, user_id, session_id, memory_key,
               version_now, tombstoned_now, version_at, tombstoned_then,
               toUInt8(protected_head{shown}) AS protected_now, {protected} AS protected,
               toUInt8({withheld}) AS withheld_then,
               {settled} AS settled{seen}
        FROM (
            SELECT agent, user_id, session_id, memory_key,
                   version AS version_now,
                   toUInt8(tombstoned_at IS NOT NULL) AS tombstoned_now,
                   toUInt8({protected_head}) AS protected_head,
                   {_HEAD_STATE} AS state_now,
                   created_at{head_label}
            FROM loom.memory FINAL
            WHERE org = {{org:String}} AND namespace = {{ns:String}}{key_filter}
        ) AS now
        FULL OUTER JOIN (
            SELECT agent, user_id, session_id, memory_key,
                   max(version) AS version_at,
                   argMax(toUInt8(tombstoned_at IS NOT NULL), version) AS tombstoned_then,
                   argMax(toUInt8({_ANONYMIZED}), version) AS marked_then,
                   argMax(state, version) AS state_then{version_label}
            FROM (
                -- Each version's state, before the label columns are named for the group.
                SELECT *, {_REINSTATED_STATE} AS state
                FROM loom.memory_versions
                WHERE org = {{org:String}} AND namespace = {{ns:String}}
                  AND (version <= {{v:UInt64}} OR {_ANONYMIZED}){key_filter}{retained}
            )
            GROUP BY agent, user_id, session_id, memory_key
            HAVING {_HAD_A_VERSION}
        ) AS at USING (agent, user_id, session_id, memory_key)
        LEFT JOIN (
            SELECT agent, user_id, session_id, memory_key, max(wrote) AS marked_other
            FROM (
                -- The version each expiry wrote: the oldest that carries its stamp.
                SELECT agent, user_id, session_id, memory_key, min(version) AS wrote
                FROM loom.memory_versions
                WHERE org = {{org:String}} AND namespace = {{rb_other:String}}
                  AND {_ANONYMIZED} AND tombstoned_at IS NULL{key_filter}
                GROUP BY agent, user_id, session_id, memory_key, {_STAMP}
            )
            GROUP BY agent, user_id, session_id, memory_key
        ) AS other USING (agent, user_id, session_id, memory_key)
        WHERE version_now != version_at{kept}
          AND NOT (version_now != 0 AND version_at != 0
                   AND (state_now = state_then AND NOT withheld_then
                        OR tombstoned_now AND tombstoned_then)){reach}
    """
    return select, params, order


class Anonymized(NamedTuple):
    """Of one key under one name, the live versions that carry an `anonymize` expiry's
    marker: the newest, and the version each expiry wrote, by its stamp (`redacted_at` as
    epoch seconds): the oldest that carries the stamp, which a copy of that version, a
    pin or a version put back, keeps."""

    newest: int
    wrote: dict[int, int]


async def anonymized_through(
    org: str, namespace: str, keys: Sequence[Key], *, ch: _CHClient | None = None
) -> dict[tuple[str, str, str, str, str], Anonymized]:
    """The live versions that carry an `anonymize` expiry's marker (`_ANONYMIZED`) of each
    of `keys`, (agent, user_id, session_id, memory_key), under each of the two names a key
    of `namespace` is held under (`naming.key_names`), by the name then the key; a key
    with no such version under a name is absent there. Every live version stored at the
    key counts, whatever its label, as for a plan (`_WITHHELD`). Read a slice of keys at a
    time, with sequential consistency where the deployment reads its own writes, for a
    version below a head another read just saw."""
    ch = ch or _default_client()
    settings = _SEQUENTIAL if read_your_writes_enabled() else ""
    rows = await query_all_sliced(
        ch,
        f"""
        SELECT namespace, agent, user_id, session_id, memory_key, {_STAMP} AS stamp,
               min(version) AS wrote, max(version) AS newest
        FROM loom.memory_versions
        WHERE org = {{org:String}} AND namespace IN {{names:Array(String)}}
          AND (agent, user_id, session_id, memory_key)
              IN {{ids:Array(Tuple(String, String, String, String))}}
          AND {_ANONYMIZED} AND tombstoned_at IS NULL
        GROUP BY namespace, agent, user_id, session_id, memory_key, stamp
        {settings}
        """,
        {
            "org": org,
            "names": naming.key_names(namespace),
            "ids": [tuple(k) for k in keys],
            "rb_anonymized": ANONYMIZED_REASON,
        },
        "ids",
    )
    found: dict[tuple[str, str, str, str, str], Anonymized] = {}
    for r in rows:
        at = (
            str(r["namespace"]),
            str(r["agent"]),
            str(r["user_id"]),
            str(r["session_id"]),
            str(r["memory_key"]),
        )
        held = found.get(at, Anonymized(0, {}))
        found[at] = Anonymized(
            max(held.newest, int(r["newest"])), held.wrote | {int(r["stamp"]): int(r["wrote"])}
        )
    return found


async def fetch_version_rows(
    org: str,
    namespace: str,
    pairs: list[tuple[str, int]],
    *,
    sequential: bool = False,
    ch: _CHClient | None = None,
) -> list[MemoryRow]:
    """The exact historical rows for (memory_key, version) pairs, hydrated
    so build_memory_version_row can re-emit them as new heads. `sequential` reads with
    sequential consistency, for a row another read just saw committed."""
    if not pairs:
        return []
    ch = ch or _default_client()
    settings = _SEQUENTIAL if sequential and read_your_writes_enabled() else ""
    # Bound a slice at a time: one parameter holds as many pairs as a form field does.
    # `value_json` as JSON text, the form the insert of a re-emitted row parses: the
    # client decodes the bare JSON column into a dict.
    rows = await query_all_sliced(
        ch,
        f"""
        SELECT * REPLACE (toString(value_json) AS value_json) FROM loom.memory_versions FINAL
        WHERE org = {{org:String}} AND namespace = {{ns:String}}
          AND (memory_key, version) IN {{pairs:Array(Tuple(String, UInt64))}}
        {settings}
        """,
        {"org": org, "ns": namespace, "pairs": [(k, int(v)) for k, v in pairs]},
        "pairs",
    )
    return [_hydrate(r) for r in rows]


async def status_before(
    row: MemoryRow, *, skipping: tuple[str, ...], ch: _CHClient | None = None
) -> str:
    """The status of `row`'s key before `row.version`, skipping versions whose status is in
    `skipping`: an Undo of a retirement passes over `superseded` and a by-id tombstone's
    `tombstoned`, a restore of a by-id tombstone over `tombstoned` alone; empty when none.
    The key is matched with the memory id: a namespace restored into itself under another
    agent holds the id under another key. Under Postgres it is read from the journal, since
    ClickHouse's history may still lack a revision whose publication is owed, and from
    ClickHouse's history without a sequential read when the journal's answer may have older
    revisions dropped above it (`pg_memory.status_before`): the newer of the two answers."""
    key = identity_key(row)
    ch = ch or _default_client()
    if not pg.enabled():
        found = await _status_before(key, row, skipping, _SEQUENTIAL, ch)
        return found[1] if found else ""
    journal = await pg_memory.status_before(
        key, str(row.memory_id), int(row.version), skipping=skipping
    )
    if journal is not None and journal[2]:
        return journal[1]
    delivered = await _status_before(key, row, skipping, "", ch)
    newest = max((f[:2] for f in (journal, delivered) if f), default=None)
    return newest[1] if newest else ""


async def _status_before(
    key: IdentityKey, row: MemoryRow, skipping: tuple[str, ...], settings: str, ch: _CHClient
) -> tuple[int, str] | None:
    """`status_before` over ClickHouse's history: the version and status found."""
    org, namespace, agent, user_id, session_id, memory_key = key
    found = await ch.query_one(
        f"""
        SELECT version, status AS was FROM loom.memory_versions
        WHERE org = {{org:String}} AND namespace = {{ns:String}} AND agent = {{a:String}}
          AND user_id = {{u:String}} AND session_id = {{s:String}}
          AND memory_key = {{k:String}} AND memory_id = {{id:UUID}}
          AND version < {{version:UInt64}} AND status NOT IN {{skipping:Array(String)}}
        ORDER BY version DESC LIMIT 1
        {settings}
        """,
        params={
            "org": org,
            "ns": namespace,
            "a": agent,
            "u": user_id,
            "s": session_id,
            "k": memory_key,
            "id": str(row.memory_id),
            "version": int(row.version),
            "skipping": list(skipping),
        },
    )
    return (int(found["version"]), str(found["was"])) if found else None


async def status_at_version(row: MemoryRow, version: int, *, ch: _CHClient | None = None) -> str:
    """The status `row`'s key held at `version` of its memory, a version the request's label
    scope reads (that of the name's target, `label_scope.where_stored`), matched on the
    row's own key and id: a person's kept version keeps the shared row's id at the same
    key under the other name of the namespace. Empty for a version the history does not
    hold or the scope leaves out. Under Postgres the journal answers first
    (`pg_memory.status_at_version`), since ClickHouse's history may still lack a revision
    whose publication is owed, and ClickHouse's history for a version below the journal's
    floor."""
    key = identity_key(row)
    org, namespace, agent, user_id, session_id, memory_key = key
    if pg.enabled():
        journal = await pg_memory.status_at_version(key, str(row.memory_id), int(version))
        if journal is not None:
            return journal
    params: dict[str, Any] = {
        "org": org,
        "ns": namespace,
        "a": agent,
        "u": user_id,
        "s": session_id,
        "k": memory_key,
        "id": str(row.memory_id),
        "version": int(version),
    }
    in_label = await label_scope.where_stored(
        params, org=org, stored=[namespace], table="loom.memory_versions"
    )
    found = await (ch or _default_client()).query_one(
        f"""
        SELECT status FROM loom.memory_versions
        WHERE org = {{org:String}} AND {in_label}
          AND (namespace, agent, user_id, session_id, memory_key)
              = ({{ns:String}}, {{a:String}}, {{u:String}}, {{s:String}}, {{k:String}})
          AND memory_id = {{id:UUID}} AND version = {{version:UInt64}}
        LIMIT 1
        """,
        params=params,
    )
    return str(found["status"]) if found else ""


async def revision_by_client_op(
    head: MemoryRow, key: str, *, since: int, ch: _CHClient | None = None
) -> tuple[int, str, str] | None:
    """The first revision of `head`'s memory from version `since` on that a keyed write
    recorded under idempotency key `key` (`client_op_id` "<key>.<body hash>",
    `idempotency.client_op_id`): its version, content hash and the body hash it recorded;
    None when there is none. A decision statement read with sequential consistency:
    missing the revision would apply the write twice."""
    org, namespace, agent, user_id, session_id, memory_key = identity_key(head)
    prefix = f"{key}."
    ch = ch or _default_client()
    with own_write_reads(), decision_reads():
        found = await ch.query_one(
            """
            SELECT version, content_sha256, client_op_id FROM loom.memory_versions
            WHERE org = {org:String} AND namespace = {ns:String} AND agent = {a:String}
              AND user_id = {u:String} AND session_id = {s:String}
              AND memory_key = {k:String} AND memory_id = {id:UUID}
              AND version >= {since:UInt64} AND startsWith(client_op_id, {prefix:String})
            ORDER BY version LIMIT 1
            """,
            params={
                "org": org,
                "ns": namespace,
                "a": agent,
                "u": user_id,
                "s": session_id,
                "k": memory_key,
                "id": str(head.memory_id),
                "since": since,
                "prefix": prefix,
            },
        )
    if not found:
        return None
    recorded_hash = str(found["client_op_id"])[len(prefix) :]
    return int(found["version"]), hash_text(found["content_sha256"]), recorded_hash


async def earliest_version_in_namespace(
    org: str,
    namespace: str,
    *,
    retention_days: int | None = None,
    now_s: int = 0,
    ch: _CHClient | None = None,
) -> int:
    """Oldest version stamp the history holds of the rows stored under the name `namespace`;
    0 when none. A rollback earlier than this would tombstone every key, so the handler
    refuses it, and passes the retention window in force (`retention_days`, tested at the
    epoch second `now_s`): a version past it is not read, as the plan reads none, so the
    answer is the same before and after a merge removes the row. One name's history, read by
    that name alone with no label condition: the rollback asks it of a name its caller reads
    whole, and reads a name whose rows its caller may not read by the versions it reads
    (`earliest_readable_version`). A read of the past dates its history from the versions
    the caller reads (`past_time.oldest_version`)."""
    ch = ch or _default_client()
    params: dict[str, Any] = {"org": org, "ns": namespace}
    where = ""
    if retention_days:
        where = RETAINED_SQL
        params |= {"days": int(retention_days), "now_s": int(now_s)}
    sql = f"""
        SELECT min(version) AS v FROM loom.memory_versions
        WHERE org = {{org:String}} AND namespace = {{ns:String}}{where}
        """
    row = await ch.query_one(sql, params=params)
    return int((row or {}).get("v") or 0)


async def earliest_readable_version(
    org: str,
    namespace: str,
    *,
    retention_days: int | None = None,
    now_s: int = 0,
    ch: _CHClient | None = None,
) -> int:
    """`earliest_version_in_namespace` of `namespace`, a namespace or its derived shadow,
    over the versions the request's label scope of the namespace admits, each judged by its
    own label, a version of a set read on the reader's own rows alone by its writer
    (`label_scope.OWN_ACTOR_COLUMNS`), and one of the namespace by the removals it carries;
    0 when it admits none. What a rollback reports of a name's history: a version kept for
    another person, labelled with a set the caller does not read, or carrying a removal it
    does not hold, decides nothing it answers."""
    ch = ch or _default_client()
    params: dict[str, Any] = {"org": org}
    where = ""
    if retention_days:
        where = RETAINED_SQL
        params |= {"days": int(retention_days), "now_s": int(now_s)}
    sql = f"""
        SELECT min(version) AS v FROM loom.memory_versions
        WHERE org = {{org:String}} AND /*label*/{where}
        """
    scope = label_scope.without_requested(
        await label_scope.scope(org, [naming.target_of(namespace)])
    )
    # A shadow's rows alone of the target's scope, as `list_history` reads them: with no
    # caller, none.
    readable = (
        label_scope.shadows_alone(scope)
        if naming.is_shadow(namespace)
        else label_scope.without_shadows(scope)
    )
    sql = label_scope.fill(sql, readable, params, table="loom.memory_versions")
    row = await ch.query_one(sql, params=params)
    return int((row or {}).get("v") or 0)
