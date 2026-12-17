"""Active typed records of loom.memory_records: reads, and the supersede and kind record
tombstone copies; and the reads of a decision key's record history, of its rows inside a
read scope and of the namespaces holding it.

Under the Postgres authority a keyed record's active version is its head
(`pg_records`): each read by key branches there at its entry, and only the scans and the
history stay ClickHouse reads. The first boot's copy reads its pages here
(`copy_heads_page`, `copy_fields_page`)."""

from __future__ import annotations

import uuid
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime
from typing import Any, NamedTuple

from server.core import pg
from server.core.ch_params import chunks
from server.core.datetimes import naive_utc_now_seconds
from server.core.repo_base import _CHClient, _default_client, query_all_sliced
from server.identity.domain.read_scope import ReadFilters, scope_and
from server.memory.domain.decision_schema import PROPOSED_TAG, SCHEMA_NAME
from server.memory.domain.expire_reasons import ANONYMIZED_REASON, ANONYMIZED_SHA
from server.memory.domain.pr_block_select import KeyRowFacts
from server.memory.domain.temporal_sql import served_status_sql
from server.memory.store import pg_records
from server.memory.store.sql import _SEQUENTIAL

# The active records of a schema.
_ACTIVE = """org = {org:String}
  AND namespace = {ns:String}
  AND schema_name = {schema:String}
  AND status = 'active'
  AND tombstoned_at IS NULL"""

# The FROM and WHERE both writer sets below share: each key's live rows of the kind whose
# records are read, whose type is the schema's name.
_LIVE_KIND_ROWS = """
    FROM loom.memory FINAL
    WHERE org = {org:String}
      AND namespace = {ns:String}
      AND memory_key IN {keys:Array(String)}
      AND memory_type = {schema:String}
      AND tombstoned_at IS NULL"""

# Each key's identities with a live row of the kind under it.
_LIVE_WRITERS = f"""
    SELECT memory_key, agent, user_id, session_id{_LIVE_KIND_ROWS}
  """

# Each key's identities whose live decision row is tagged decision:proposed.
_PROPOSED_WRITERS = f"""
    SELECT memory_key, agent, user_id, session_id{_LIVE_KIND_ROWS}
      AND has(tags, {{proposed:String}})
  """

# Computed columns take new names: `AS status` would shadow the column in the WHERE.
_COPY_ACTIVE_RECORDS = f"""
INSERT INTO loom.memory_records
    (record_id, org, namespace, schema_id, schema_name, memory_key,
     memory_id, identity_agent, user_id, session_id, record_json,
     status, valid_at, valid_to, version, created_at, updated_at,
     tombstoned_at)
SELECT
    record_id, org, namespace, schema_id, schema_name, memory_key,
    memory_id, identity_agent, user_id, session_id, record_json,
    {{status:String}} AS new_status, valid_at,
    if(valid_to IS NULL, {{close:DateTime}}, valid_to) AS new_valid_to,
    greatest(version + 1, {{ver:UInt64}}) AS new_version, created_at,
    greatest(updated_at, {{now:DateTime}}) AS new_updated_at,
    {{tombstoned_at:Nullable(DateTime)}} AS new_tombstoned_at
FROM loom.memory_records FINAL
WHERE {_ACTIVE}"""

_CLOSE_ACTIVE_RECORD = f"""{_COPY_ACTIVE_RECORDS}
  AND memory_key = {{key:String}}"""

# Retires each key's record unless its writer still has a live row of the kind under the key.
_TOMBSTONE_KIND_RECORDS = f"""{_COPY_ACTIVE_RECORDS}
  AND memory_key IN {{keys:Array(String)}}
  AND (memory_key, identity_agent, user_id, session_id) NOT IN ({_LIVE_WRITERS})
{_SEQUENTIAL}"""

# The newest active record whose writer has a live decision row under the key.
_LIVE_WRITER_RECORD = f"""
SELECT identity_agent, user_id, session_id, record_json, created_at
FROM loom.memory_records FINAL
WHERE {_ACTIVE}
  AND memory_key IN {{keys:Array(String)}}
  AND (memory_key, identity_agent, user_id, session_id) IN ({_LIVE_WRITERS})
ORDER BY version DESC
LIMIT 1
{_SEQUENTIAL}"""

# The key's newest active record.
_ACTIVE_RECORD_ROW = f"""
SELECT toString(record_id) AS rid, toString(memory_id) AS mid, record_json
FROM loom.memory_records FINAL
WHERE {_ACTIVE}
  AND memory_key = {{key:String}}
ORDER BY version DESC
LIMIT 1"""

# The active decision records of several keys, each with its version's id and whether
# its writer's live row records it as proposed: the stage is on the row, not the record.
# `AS rid`, never `AS record_id`: the alias would shadow the column.
_ACTIVE_DECISION_RECORDS = f"""
SELECT memory_key, toString(record_id) AS rid, record_json, valid_at, created_at,
  identity_agent, user_id, session_id,
  (memory_key, identity_agent, user_id, session_id) IN ({_PROPOSED_WRITERS}) AS proposed
FROM loom.memory_records FINAL
WHERE {_ACTIVE}
  AND memory_key IN {{keys:Array(String)}}"""


# Decision record versions by (memory_key, record_id), active or superseded: a version a
# later write superseded is still the one an earlier answer wrote. A tombstoned version is
# gone. A key read on the sort key (org, namespace, schema_name, memory_key, record_id).
# `AS rid`, never `AS record_id`: the alias would shadow the column.
_DECISION_RECORD_VERSIONS = """
SELECT toString(record_id) AS rid, memory_key, record_json, valid_at, created_at,
  identity_agent, user_id, session_id
FROM loom.memory_records FINAL
WHERE org = {org:String}
  AND namespace = {ns:String}
  AND schema_name = {schema:String}
  AND memory_key IN {keys:Array(String)}
  AND record_id IN {ids:Array(UUID)}
  AND status IN ('active', 'superseded')
  AND tombstoned_at IS NULL
LIMIT 1000"""

# Under Postgres, the versions the pairs name that no head holds, from the history: each
# record id's newest version (the row FINAL would keep), while it is active or superseded
# and not tombstoned. No FINAL: the sort key (org, namespace, schema_name, memory_key,
# record_id, version) bounds the read to the pairs. The newest version's columns travel in
# one tuple, so a NULL among them is kept.
_DECISION_HISTORY_VERSIONS = """
SELECT rid, memory_key, v.1 AS record_json, v.2 AS valid_at, v.3 AS created_at,
  v.4 AS identity_agent, v.5 AS user_id, v.6 AS session_id
FROM (
  SELECT toString(record_id) AS rid, memory_key,
    argMax((record_json, valid_at, created_at, identity_agent, user_id, session_id, status,
            tombstoned_at), version) AS v
  FROM loom.memory_record_versions
  WHERE org = {org:String}
    AND namespace = {ns:String}
    AND schema_name = {schema:String}
    AND memory_key IN {keys:Array(String)}
    AND record_id IN {ids:Array(UUID)}
  GROUP BY record_id, memory_key
)
WHERE v.7 IN ('active', 'superseded') AND v.8 IS NULL
LIMIT 1000"""


# Decision record versions read of one run at most, its newest: far above the 50 decisions
# a run serves at most and their revisions. Each run has its own share, so a busy run never
# cuts another run's records out of the read.
RUN_RECORDS_MAX = 1_000  # not a setting: the scale bound of one run's read

# The decision records the named runs wrote: their run-id field rows, read on the sort-key
# prefix (org, namespace, schema_name, field_name) plus the bloom index on value_string. A
# field row is written with its record and a revision mints a new record id, so the value
# is the record's run id. No FINAL: a field row read twice names the same pair, and the
# caller deduplicates the ids. `lim` holds every run's share, so only the share cuts.
_RUN_FIELD_ROWS = f"""
SELECT toString(record_id) AS rec, value_string AS rid
FROM loom.memory_record_fields
WHERE org = {{org:String}}
  AND namespace = {{ns:String}}
  AND schema_name = {{schema:String}}
  AND field_name = 'run_id'
  AND value_string IN {{rids:Array(String)}}
ORDER BY created_at DESC
LIMIT {RUN_RECORDS_MAX} BY rid
LIMIT {{lim:UInt32}}"""

# Those records' keys, when each was made (`DecisionRecord.made_at`: the stated time, else
# the write time) and whether it is current. The PREWHERE names sort-key columns only, so
# FINAL still merges every version of a record and the state is its newest; it reads the
# record_id column of the namespace's decision records, the other columns only in granules
# holding a match, and never record_json. One row a record id, so `lim`, the number of ids
# bound, never cuts.
_RECORD_STATES = """
SELECT toString(record_id) AS rec, memory_key, ifNull(valid_at, created_at) AS made,
  status = 'active' AND tombstoned_at IS NULL AS current
FROM loom.memory_records FINAL
PREWHERE org = {org:String}
  AND namespace = {ns:String}
  AND schema_name = {schema:String}
  AND record_id IN {ids:Array(UUID)}
LIMIT {lim:UInt32}"""

# Under Postgres, the keys of records no head holds and when each was made: every version of
# a record holds its key, and `made` is the newest version's. No FINAL.
_DEPARTED_STATES = """
SELECT toString(record_id) AS rec, any(memory_key) AS memory_key,
  argMax(ifNull(valid_at, created_at), version) AS made, false AS current
FROM loom.memory_records
PREWHERE org = {org:String}
  AND namespace = {ns:String}
  AND schema_name = {schema:String}
  AND record_id IN {ids:Array(UUID)}
GROUP BY record_id
LIMIT {lim:UInt32}"""


# Every record version of the keys: the ordinal a link names (one record id per
# decision.record or decision.outcome write), and the newest version's JSON (the current
# record's while it is active; the last one a superseded or withdrawn key held) with the
# identity that wrote it. No FINAL: a version read twice is the same (record_id, version).
_DECISION_RECORD_HISTORY = """
SELECT memory_key, uniqExact(record_id) AS ordinal, max(version) AS newest_version,
  argMax(record_json, version) AS newest_json, argMax(created_at, version) AS newest_at,
  argMax(user_id, version) AS newest_user_id, argMax(session_id, version) AS newest_session_id
FROM loom.memory_record_versions
WHERE org = {org:String}
  AND namespace = {ns:String}
  AND schema_name = {schema:String}
  AND memory_key IN {keys:Array(String)}
GROUP BY memory_key"""

# The tail both reads of the decision rows of keys inside a read scope share, after the
# columns each selects: the rows, deleted ones included, and whether each is live now as
# the upstream rule reads one (`server.memory.domain.upstream.alive`: standing, its stated
# end not passed, its expiry not passed unless the expiry demotes it, and not the shell an
# `anonymize` expiry leaves, which keeps its status and clears its expiry).
_SCOPED_DECISION_ROWS = f"""
  tombstoned_at IS NULL AND {served_status_sql()}
    AND (valid_to IS NULL OR valid_to > now())
    AND (expires_at IS NULL OR expires_at > now() OR on_expire = 'demote')
    AND NOT (toStringCutToZero(content_sha256) = {{anon_sha:String}}
             AND startsWith(redaction_reason, {{anon_reason:String}})) AS live
FROM loom.memory FINAL
WHERE org = {{org:String}}
  AND namespace = {{ns:String}}
  AND memory_key IN {{keys:Array(String)}}
  AND memory_type = {{schema:String}}/*scope*/"""

# Who may know of each key, and who wrote each row's newest version.
_DECISION_ROWS_IN_SCOPE = f"""
SELECT memory_key, user_id, session_id, actor, version,{_SCOPED_DECISION_ROWS}"""

# A slice's rows at most: a PR block reads its runs' keys (50 a run) and those its sent
# block names, with a row for each identity that wrote one. A slice that reaches it is
# refused whole (`RowsCutError`), so which rows the bound would keep does not matter.
KEY_ROW_FACTS_LIMIT = 2_000  # not a setting: the scale bound of one slice's read

# What keeps each row from a public text (its identity, scope tags and sensitivity), and
# the files it names.
_KEY_ROW_FACTS = f"""
SELECT memory_key, agent, user_id, session_id, tags, sensitivity, files,{_SCOPED_DECISION_ROWS}
LIMIT {KEY_ROW_FACTS_LIMIT}"""

# The namespaces holding an active record at one key: the candidates of a bare key's
# namespace hint. The org prefix of the sort key, then the `record_memory_bloom` index on
# the key.
_NAMESPACES_HOLDING = """
SELECT DISTINCT namespace
FROM loom.memory_records FINAL
WHERE org = {org:String}
  AND schema_name = {schema:String}
  AND memory_key = {key:String}
  AND status = 'active'
  AND tombstoned_at IS NULL
ORDER BY namespace
LIMIT {lim:UInt32}"""


class ActiveRecord(NamedTuple):
    """The key's newest active record, as the record write's fold reads it."""

    record_id: str
    memory_id: str | None
    record_json: str


class DecisionRecord(NamedTuple):
    """An active decision record of one key, the id of its version; `proposed` when its
    writer's live row is tagged decision:proposed."""

    memory_key: str
    record_json: str
    created_at: datetime
    proposed: bool
    record_id: str
    identity: tuple[str, str, str]  # the writer's (agent, user_id, session_id)
    # When the decision took effect, as its writer stated it (a mined meeting decision:
    # when its outcome was said); None when no time was stated.
    valid_at: datetime | None = None

    @property
    def made_at(self) -> datetime:
        """When the decision was made: its stated time, else when it was recorded."""
        return self.valid_at or self.created_at


class WriterRecord(NamedTuple):
    """An active decision record with the identity that wrote it."""

    agent: str
    user_id: str
    session_id: str
    record_json: str
    created_at: datetime


class RecordHistory(NamedTuple):
    """Every record version at one decision key."""

    ordinal: int  # distinct record ids written at the key
    newest_json: str  # the newest version's JSON, whatever its status
    newest_at: datetime  # that version's created_at
    newest_user_id: str  # the user_id and session_id that wrote that version
    newest_session_id: str
    newest_version: int  # that version's `version`


class ScopedRow(NamedTuple):
    """A decision row inside a read scope."""

    user_id: str
    session_id: str
    actor: str  # the writer of the row's newest version
    version: int  # that version
    live: bool  # alive now, as the upstream rule reads a row (`upstream.alive`)


async def supersede_active_record(
    org: str,
    namespace: str,
    schema_name: str,
    memory_key: str,
    *,
    close_at: datetime,
    version: int,
    now: datetime,
    ch: _CHClient | None = None,
) -> None:
    """Close the key's active record ahead of a new one written at `version`."""
    ch = ch or _default_client()
    await ch.execute(
        _CLOSE_ACTIVE_RECORD,
        params={
            "org": org,
            "ns": namespace,
            "schema": schema_name,
            "key": memory_key,
            "status": "superseded",
            "close": close_at,
            "ver": version,
            "now": now,
            "tombstoned_at": None,
        },
    )


async def tombstone_kind_records(
    org: str,
    namespace: str,
    keys: list[str],
    *,
    schema: str,
    version: int,
    ch: _CHClient | None = None,
) -> None:
    """Tombstone each key's active record of `schema`, a kind's (`record_kinds.KINDS`),
    unless its writer still has a live row of that kind there, in one statement. Stamps
    `tombstoned_at` and the closed `valid_to` with the current time. Every record under the
    schema's name is the kind's, whoever registered the schema and whoever deleted the row.
    ClickHouse-only: under Postgres the retirement deletes the heads
    (`pg_records.retire`)."""
    ch = ch or _default_client()
    now = naive_utc_now_seconds()
    params: dict[str, Any] = {
        "org": org,
        "ns": namespace,
        "schema": schema,
        "keys": keys,
        "status": "tombstoned",
        "close": now,
        "ver": version,
        "now": now,
        "tombstoned_at": now,
    }
    await ch.execute(_TOMBSTONE_KIND_RECORDS, params=params)


async def active_record(
    org: str,
    namespace: str,
    schema_name: str,
    memory_key: str,
    *,
    ch: _CHClient | None = None,
) -> ActiveRecord | None:
    """The key's newest active record, or None; under Postgres its head."""
    if pg.enabled():
        head = await pg_records.head(org, namespace, schema_name, memory_key)
        return None if head is None else ActiveRecord(head["rid"], head["mid"], head["record_json"])
    ch = ch or _default_client()
    row = await ch.query_one(
        _ACTIVE_RECORD_ROW,
        params={"org": org, "ns": namespace, "schema": schema_name, "key": memory_key},
    )
    if row is None:
        return None
    return ActiveRecord(row["rid"], row["mid"], row["record_json"])


async def active_decision_records(
    org: str,
    namespace: str,
    keys: list[str],
    *,
    ch: _CHClient | None = None,
) -> list[DecisionRecord]:
    """The active decision records under `keys`, the keys bound a slice at a time; under
    Postgres the keys' heads."""
    if pg.enabled():
        rows = await pg_records.kind_heads(org, namespace, SCHEMA_NAME, keys, tag=PROPOSED_TAG)
    else:
        params = {
            "org": org,
            "ns": namespace,
            "schema": SCHEMA_NAME,
            "keys": keys,
            "proposed": PROPOSED_TAG,
        }
        rows = await query_all_sliced(
            ch or _default_client(), _ACTIVE_DECISION_RECORDS, params, "keys"
        )
    return [
        DecisionRecord(
            r["memory_key"],
            r["record_json"],
            r["created_at"],
            bool(r["proposed"]),
            r["rid"],
            (str(r["identity_agent"]), str(r["user_id"]), str(r["session_id"])),
            r["valid_at"],
        )
        for r in rows
    ]


async def decision_record_versions(
    org: str,
    namespace: str,
    refs: Sequence[tuple[str, str]],
    *,
    ch: _CHClient | None = None,
    heads: bool = True,
) -> list[DecisionRecord]:
    """The decision record versions `refs` name, as `(memory_key, record_id)` pairs, active
    or superseded and never tombstoned, each under the id as its pair spells it. A pair
    whose id is no record of its key answers nothing. `proposed` is False: a version read
    by id is not staged.

    Under Postgres an active version is its key's head, and the rest are read from the
    record history; `heads` False (a retry) reads the history alone, since a head has no
    replica lag."""
    # (key, the id as ClickHouse spells it) -> the id as given.
    pairs = {(k, rid): r for k, r in refs if k and (rid := _canonical_uuid(r))}
    if not pairs:
        return []
    ch = ch or _default_client()
    if pg.enabled():
        rows = await pg_records.heads_of_pairs(org, namespace, SCHEMA_NAME, pairs) if heads else []
        held = {(r["memory_key"], r["rid"]) for r in rows}
        rest = [p for p in pairs if p not in held]
        if rest:
            rows += await ch.query_all(
                _DECISION_HISTORY_VERSIONS, params=_pairs_params(org, namespace, rest)
            )
    else:
        rows = await ch.query_all(
            _DECISION_RECORD_VERSIONS, params=_pairs_params(org, namespace, list(pairs))
        )
    return [
        DecisionRecord(
            r["memory_key"],
            r["record_json"],
            r["created_at"],
            False,
            given,
            (str(r["identity_agent"]), str(r["user_id"]), str(r["session_id"])),
            r["valid_at"],
        )
        for r in rows
        if (given := pairs.get((r["memory_key"], r["rid"]))) is not None
    ]


def _pairs_params(org: str, namespace: str, pairs: Sequence[tuple[str, str]]) -> dict[str, Any]:
    return {
        "org": org,
        "ns": namespace,
        "schema": SCHEMA_NAME,
        "keys": sorted({k for k, _ in pairs}),
        "ids": sorted({r for _, r in pairs}),
    }


def _canonical_uuid(value: str) -> str:
    """`value` spelled as ClickHouse's toString spells a UUID, or '' when it is none."""
    try:
        return str(uuid.UUID(value))
    except (ValueError, TypeError, AttributeError):
        return ""


async def decision_keys_for_runs(
    org: str,
    namespace: str,
    run_ids: Sequence[str],
    *,
    per_run: int,
    ch: _CHClient | None = None,
) -> list[tuple[str, str]]:
    """`(run_id, memory_key)` of the active decision records each of `run_ids` recorded in
    the namespace, newest made first, at most `per_run` a run. The run ids are bound a
    slice at a time; their field rows name the records, whose keys and states are read
    without their JSON."""
    found = await run_decision_records(org, namespace, run_ids, per_run=per_run, ch=ch)
    return [(run, key) for run, key, _ in found]


async def run_decision_records(
    org: str,
    namespace: str,
    run_ids: Sequence[str],
    *,
    per_run: int,
    ch: _CHClient | None = None,
) -> list[tuple[str, str, frozenset[str]]]:
    """`decision_keys_for_runs`, each key with the ids of the run's current records there: a
    reader of the key's record keeps it for the run only when it is one of them."""
    fields, states = await _run_records(org, namespace, run_ids, ch or _default_client())
    return _keys_by_run(fields, states, current=True, per_run=per_run)


async def run_decision_keys(
    org: str,
    namespace: str,
    run_ids: Sequence[str],
    *,
    per_run: int,
    ch: _CHClient | None = None,
) -> tuple[list[tuple[str, str]], list[tuple[str, str]]]:
    """From one read, `decision_keys_for_runs`'s current keys, then the `(run_id,
    memory_key)` of the decisions each of `run_ids` recorded in the namespace that no
    active record of that run holds any more (retired, superseded, or revised under
    another run); each newest made first, at most `per_run` a run."""
    fields, states = await _run_records(
        org, namespace, run_ids, ch or _default_client(), departed=True
    )
    return (
        [(run, key) for run, key, _ in _keys_by_run(fields, states, current=True, per_run=per_run)],
        [
            (run, key)
            for run, key, _ in _keys_by_run(fields, states, current=False, per_run=per_run)
        ],
    )


async def _run_records(
    org: str, namespace: str, run_ids: Sequence[str], ch: _CHClient, *, departed: bool = False
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """The run-id field rows of `run_ids`' decision records, then those records' states.
    Under Postgres a record is current when a head holds it, and `departed` reads the keys
    and made times of the others from ClickHouse."""
    params: dict[str, Any] = {"org": org, "ns": namespace, "schema": SCHEMA_NAME}
    rids = list(run_ids)
    fields = await query_all_sliced(
        ch, _RUN_FIELD_ROWS, params | {"rids": rids, "lim": RUN_RECORDS_MAX * len(rids)}, "rids"
    )
    ids = list(dict.fromkeys(str(r["rec"]) for r in fields))
    if not pg.enabled():
        states = await query_all_sliced(
            ch, _RECORD_STATES, params | {"ids": ids, "lim": len(ids)}, "ids"
        )
        return fields, states
    states = [
        {**r, "current": True}
        for r in await pg_records.current_records(org, namespace, SCHEMA_NAME, ids)
    ]
    held = {str(r["rec"]) for r in states}
    gone = [i for i in ids if i not in held]
    if departed and gone:
        states += await query_all_sliced(
            ch, _DEPARTED_STATES, params | {"ids": gone, "lim": len(gone)}, "ids"
        )
    return fields, states


def _keys_by_run(
    fields: Iterable[Mapping[str, Any]],
    states: Iterable[Mapping[str, Any]],
    *,
    current: bool,
    per_run: int,
) -> list[tuple[str, str, frozenset[str]]]:
    """`(run_id, memory_key, record ids)` grouped by run and key: with `current`, the groups
    holding a current record, made at its newest current record, with the ids of their
    current records; else the groups holding none, made at their newest record, with all
    their ids. Newest first, at most `per_run` a run."""
    run_of = {str(f["rec"]): str(f["rid"]) for f in fields}
    # (run, key) -> (holds a current record, made): a current record outranks any other.
    groups: dict[tuple[str, str], tuple[bool, datetime]] = {}
    ids: dict[tuple[str, str], set[str]] = {}
    for s in states:
        if (run := run_of.get(str(s["rec"]))) is None:
            continue
        group, seen = (run, str(s["memory_key"])), (bool(s["current"]), s["made"])
        groups[group] = max(groups.get(group, seen), seen)
        if bool(s["current"]) == current:
            ids.setdefault(group, set()).add(str(s["rec"]))
    picked = sorted(
        ((made, group) for group, (live, made) in groups.items() if live == current),
        key=lambda item: item[0],
        reverse=True,
    )
    taken: Counter[str] = Counter()
    out: list[tuple[str, str, frozenset[str]]] = []
    for _, (run, key) in picked:
        if taken[run] < per_run:
            taken[run] += 1
            out.append((run, key, frozenset(ids.get((run, key), ()))))
    return out


async def live_writer_record(
    org: str,
    namespace: str,
    memory_key: str,
    *,
    ch: _CHClient | None = None,
) -> WriterRecord | None:
    """The newest active decision record under `memory_key` whose writer still has a live
    decision row there, read with that writer, or None; under Postgres the key's head
    while its writer's row is live."""
    if pg.enabled():
        row = await pg_records.live_writer_head(org, namespace, SCHEMA_NAME, memory_key)
    else:
        params = {"org": org, "ns": namespace, "schema": SCHEMA_NAME, "keys": [memory_key]}
        row = await (ch or _default_client()).query_one(_LIVE_WRITER_RECORD, params=params)
    if row is None:
        return None
    return WriterRecord(
        row["identity_agent"],
        row["user_id"],
        row["session_id"],
        row["record_json"],
        row["created_at"],
    )


async def decision_record_history(
    org: str, namespace: str, keys: list[str], *, ch: _CHClient | None = None
) -> dict[str, RecordHistory]:
    """key -> its record history, the keys bound a slice at a time; a key with no record
    version is absent. A decision a person deleted keeps its last record here, with the
    identity that wrote it."""
    params = {"org": org, "ns": namespace, "schema": SCHEMA_NAME, "keys": keys}
    rows = await query_all_sliced(ch or _default_client(), _DECISION_RECORD_HISTORY, params, "keys")
    return {
        str(r["memory_key"]): RecordHistory(
            int(r["ordinal"]),
            str(r["newest_json"]),
            r["newest_at"],
            str(r["newest_user_id"]),
            str(r["newest_session_id"]),
            int(r["newest_version"]),
        )
        for r in rows
    }


async def decision_rows_in_scope(
    org: str,
    namespace: str,
    keys: list[str],
    *,
    scope: ReadFilters,
    ch: _CHClient | None = None,
) -> dict[str, list[ScopedRow]]:
    """key -> each decision row at it inside `scope`, deleted ones included, the keys
    bound a slice at a time. A withdrawn or superseded decision stays known to whoever
    could read its row; an erased one is gone. A key with no row in scope is absent."""
    sql, params = _in_scope(_DECISION_ROWS_IN_SCOPE, org, namespace, keys, scope)
    out: dict[str, list[ScopedRow]] = {}
    for r in await query_all_sliced(ch or _default_client(), sql, params, "keys"):
        out.setdefault(str(r["memory_key"]), []).append(
            ScopedRow(
                str(r["user_id"]),
                str(r["session_id"]),
                str(r["actor"] or ""),
                int(r["version"]),
                bool(r["live"]),
            )
        )
    return out


class RowsCutError(Exception):
    """A read reached its row bound, so its rows may miss some."""


async def key_row_facts(
    org: str,
    namespace: str,
    keys: Sequence[str],
    *,
    scope: ReadFilters,
    ch: _CHClient | None = None,
) -> list[KeyRowFacts]:
    """Every decision row the namespace holds at `keys` inside the caller's read scope, of
    every status, with its writer identity: what decides whether a decision is current and
    whether a public text may show it (`pr_block_select.served_privacy`). `scope` is
    required, as for every store reader of memory rows. ClickHouse's projection under
    either authority. Raises `RowsCutError` when a slice of the keys reaches
    `KEY_ROW_FACTS_LIMIT` rows: a missing writer row would withhold a public decision, and a
    key with no row read would drop."""
    sql, params = _in_scope(_KEY_ROW_FACTS, org, namespace, keys, scope)
    client = ch or _default_client()
    rows: list[dict[str, Any]] = []
    for part in chunks(params["keys"]):
        got = await client.query_all(sql, params | {"keys": part})
        if len(got) >= KEY_ROW_FACTS_LIMIT:
            raise RowsCutError(f"{len(part)} keys hold {KEY_ROW_FACTS_LIMIT} rows or more")
        rows += got
    return [
        KeyRowFacts(
            str(r["memory_key"]),
            str(r["agent"]),
            str(r["user_id"]),
            str(r["session_id"]),
            tuple(map(str, r["tags"])),
            str(r["sensitivity"]),
            tuple(map(str, r["files"])),
            bool(r["live"]),
        )
        for r in rows
    ]


def _in_scope(
    sql: str, org: str, namespace: str, keys: Sequence[str], scope: ReadFilters
) -> tuple[str, dict[str, Any]]:
    """A read of the decision rows at `keys` inside `scope`, and its parameters."""
    params: dict[str, Any] = {
        "org": org,
        "ns": namespace,
        "schema": SCHEMA_NAME,
        "keys": list(keys),
        "anon_sha": ANONYMIZED_SHA,
        "anon_reason": ANONYMIZED_REASON,
    }
    return sql.replace("/*scope*/", scope_and(scope, params)), params


async def namespaces_holding(
    org: str, key: str, *, limit: int, ch: _CHClient | None = None
) -> list[str]:
    """The namespaces of `org` with an active decision record at `key`, at most `limit`,
    in name order; under Postgres those holding its head."""
    if pg.enabled():
        return await pg_records.namespaces_holding(org, SCHEMA_NAME, key, limit=limit)
    rows = await (ch or _default_client()).query_all(
        _NAMESPACES_HOLDING,
        params={"org": org, "schema": SCHEMA_NAME, "key": key, "lim": limit},
    )
    return [str(r["namespace"]) for r in rows]


# ------------------------------------------------- the first boot's copy (Postgres only)

# The columns a copied head holds, as loom.memory_records holds them. record_id, schema_id
# and memory_id stay UUID columns: an alias toString(record_id) AS record_id would shadow
# the column in the WHERE.
_COPIED_RECORD = (
    "record_id, org, namespace, schema_id, schema_name, memory_key, memory_id, "
    "identity_agent, user_id, session_id, record_json, status, valid_at, valid_to, version, "
    "created_at, updated_at, tombstoned_at"
)
_COPIED_FIELD = (
    "org, namespace, record_id, field_name, field_type, value_string, value_number, "
    "value_bool, value_state, evidence_id"
)
# An active keyed record's row: the newest row of an active record is active, so a read of
# such rows alone misses no head, and skips the superseded rows merges have folded.
_KEYED_ACTIVE = "status = 'active' AND tombstoned_at IS NULL AND memory_key <> ''"
_RECORD_KEY = ("org", "namespace", "schema_name", "memory_key")
_FIELD_KEY = ("org", "namespace", "schema_name", "field_name", "record_id")
# Rows per page of a copy: a page is two ClickHouse reads and one Postgres transaction.
COPY_PAGE = 5000  # not a setting: a one-time copy's page


def _bound(columns: Sequence[str], prefix: str, last: str) -> str:
    """The rows past (`>`), or up to (`<`, the last column `<=`), the key `prefix`_<column>
    in sort-key order, spelled column by column: ClickHouse's key analysis skips a tuple
    comparison."""
    op = ">" if prefix == "a" else "<"
    column, *rest = columns
    param = f"{{{prefix}_{column}:{'UUID' if column == 'record_id' else 'String'}}}"
    if not rest:
        return f"{column} {last} {param}"
    inner = _bound(rest, prefix, last)
    return f"({column} {op} {param} OR ({column} = {param} AND {inner}))"


def _key_params(columns: Sequence[str], prefix: str, key: Sequence[Any]) -> dict[str, Any]:
    return {f"{prefix}_{c}": str(v) for c, v in zip(columns, key, strict=True)}


async def _copy_page(
    table: str,
    key: Sequence[str],
    after: Sequence[Any] | None,
    limit: int,
    *,
    keyed: str,
    rows_sql: str,
    ch: _CHClient,
) -> tuple[list[dict[str, Any]], tuple[Any, ...] | None]:
    """One page of a copy's walk of `table` in its sort-key order past `after`: first the
    next `limit` keys matching `keyed`, with no FINAL so that the LIMIT stops the read, the
    last one closing the page; then `rows_sql` over the range from `after` to that key
    matching `keyed`, FINAL, which takes the whole of the last key too. The page's last
    key, None once the table has ended. Each page reads its range once, so the walk reads
    the table about twice, whatever history it holds."""
    past = f"{_bound(key, 'a', '>')} AND " if after is not None else ""
    start = _key_params(key, "a", after) if after is not None else {}
    keys = await ch.query_all(
        f"SELECT {', '.join(key)} FROM {table} WHERE {past}{keyed} "
        f"ORDER BY {', '.join(key)} LIMIT {{lim:UInt32}} SETTINGS max_threads = 1",
        params={**start, "lim": int(limit)},
    )
    if not keys:
        return [], None
    last = tuple(keys[-1][c] for c in key)
    # The leading column's range first, which the key analysis reads at once.
    orgs = "org >= {a_org:String} AND " if after is not None else ""
    rows = await ch.query_all(
        f"{rows_sql} WHERE {orgs}org <= {{z_org:String}} AND {past}{_bound(key, 'z', '<=')} "
        f"AND {keyed} ORDER BY {', '.join(key)}",
        params={**start, **_key_params(key, "z", last)},
    )
    return rows, last


async def copy_heads_page(
    after: Sequence[Any] | None, limit: int = COPY_PAGE, *, ch: _CHClient | None = None
) -> tuple[list[dict[str, Any]], tuple[Any, ...] | None]:
    """The active keyed records of the next keys past `after` (org, namespace, schema_name,
    memory_key), each key's newest version first, and the page's last key, None once the
    table has ended."""
    rows, last = await _copy_page(
        "loom.memory_records",
        _RECORD_KEY,
        after,
        limit,
        keyed=_KEYED_ACTIVE,
        rows_sql=f"SELECT {_COPIED_RECORD} FROM loom.memory_records FINAL",
        ch=ch or _default_client(),
    )
    rows.sort(key=lambda r: (*(r[c] for c in _RECORD_KEY), -int(r["version"])))
    return rows, last


async def copy_fields_page(
    after: Sequence[Any] | None, limit: int = COPY_PAGE, *, ch: _CHClient | None = None
) -> tuple[list[dict[str, Any]], tuple[Any, ...] | None]:
    """The live field rows past `after` (org, namespace, schema_name, field_name,
    record_id) in that order, `limit` of them, and the page's last key, None once the table
    has ended. Read in the table's own key order, which has no memory_key: a read of a
    page's records by id would read most of each field's range."""
    rows, last = await _copy_page(
        "loom.memory_record_fields",
        _FIELD_KEY,
        after,
        limit,
        keyed="tombstoned_at IS NULL",
        rows_sql=f"SELECT {_COPIED_FIELD} FROM loom.memory_record_fields FINAL",
        ch=ch or _default_client(),
    )
    return rows, None if last is None else (*last[:-1], str(last[-1]))


# ------------------------------------------- the reconcile after a restore (Postgres only)


async def keys_written_since(
    after: datetime, *, ch: _CHClient | None = None
) -> list[tuple[str, str, str, str]]:
    """(org, namespace, schema_name, memory_key) of every keyed record a row was written
    for at or after `after`: a scan of the table, which `loom reconcile` runs once."""
    rows = await (ch or _default_client()).query_all(
        "SELECT DISTINCT org, namespace, schema_name, memory_key FROM loom.memory_records "
        "WHERE updated_at >= {after:DateTime} AND memory_key <> ''",
        params={"after": after},
    )
    return [(r["org"], r["namespace"], r["schema_name"], r["memory_key"]) for r in rows]


async def projection_of_keys(
    org: str, namespace: str, keys: Sequence[tuple[str, str]], *, ch: _CHClient | None = None
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """The active records the projection holds at the (schema_name, memory_key) pairs, and
    the newest version it holds of each record of the keys, by record id."""
    ch = ch or _default_client()
    params = {"org": org, "ns": namespace, "keys": [tuple(k) for k in keys]}
    scope = (
        "WHERE org = {org:String} AND namespace = {ns:String} "
        "AND (schema_name, memory_key) IN {keys:Array(Tuple(String, String))}"
    )
    active = await ch.query_all(
        f"SELECT {_COPIED_RECORD} FROM loom.memory_records FINAL {scope} AND {_KEYED_ACTIVE}",
        params=params,
    )
    newest = await ch.query_all(
        "SELECT toString(record_id) AS rid, max(version) AS newest FROM loom.memory_records "
        f"{scope} GROUP BY record_id",
        params=params,
    )
    return active, {str(r["rid"]): int(r["newest"]) for r in newest}
