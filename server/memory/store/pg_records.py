"""The active keyed records under the Postgres authority (`loom.records`, with their field
rows in `loom.record_fields`), and the `record.publish` jobs that carry a records commit's
rows to the ClickHouse projection. The tables, the payload's layout and why a conflict row
is split by side are in docs/architecture/storage-layout.md, "Other heads".

A purge of a key's heads takes the key's record lock (`RECORD_LOCK_KEY`), as a writer of
the key does, so a write commits before the purge, and is deleted and scrubbed with the
rest, or after it, and finds no head of the removed records to fold.
"""

from __future__ import annotations

import json
import math
from collections.abc import AsyncIterator, Iterable, Mapping, Sequence
from datetime import datetime
from typing import Any, NamedTuple
from uuid import UUID

from server.core import governance_journal, jobs, pg
from server.core.datetimes import as_aware_utc, to_naive_utc
from server.memory.domain.decision_schema import SCHEMA_NAME
from server.memory.domain.lineage import EXTRACTOR_AGENT

KIND = "record.publish"
RECORDS = "loom.memory_records"
FIELDS = "loom.memory_record_fields"
CONFLICTS = "loom.memory_record_conflicts"
# The writer of the decision records the extractor mines (agent, user_id, session_id).
_EXTRACTOR = (EXTRACTOR_AGENT, "-", "-")

# The advisory lock of one record key (`$1` the org, `$2` the namespace, `s` the schema,
# `k` the key): every writer of the key holds it for its transaction.
RECORD_LOCK_KEY = (
    "hashtextextended('records/' || $1::text || '/' || $2::text || '/' || s || '/' || k, 0)"
)

# The record locks of the (schema, key) pairs `$3`, `$4`, each once, in ascending order of
# the lock key, so two holders of several never wait in a cycle: the sorted subquery feeds
# the locks one row at a time.
_LOCK_KEYS = (
    "SELECT count(pg_advisory_xact_lock(k)) FROM ("
    f"SELECT DISTINCT {RECORD_LOCK_KEY} AS k "
    "FROM unnest($3::text[], $4::text[]) AS t(s, k) ORDER BY 1) AS keys"
)

# A float that is not finite, which jsonb refuses as a number, and a time, which jsonb has
# no type for: each as text in an object under its tag, so any column decodes alone.
_FLOAT = "$loom_float"
_TIME = "$loom_time"
# A conflict row's half that holds the prior record's value, kept under the prior record's
# entry, with the columns that pair it with the rest of its row.
_PRIOR_HALF = ("prior_value", "prior_memory_id")
_PAIRED_BY = ("incoming_record_id", "field_name")


class Head(NamedTuple):
    """A head as a redaction or the decision purge reads it."""

    schema_name: str
    memory_key: str
    record_id: str
    memory_id: str | None
    version: int
    record_json: str


def _encoded(row: Mapping[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for col, val in row.items():
        if isinstance(val, datetime):
            out[col] = {_TIME: to_naive_utc(val).isoformat()}
        elif isinstance(val, float) and not math.isfinite(val):
            out[col] = {_FLOAT: str(val)}  # 'nan', 'inf' or '-inf'
        elif isinstance(val, UUID):
            out[col] = str(val)
        else:
            out[col] = pg.keep_text(val)
    return out


def _decoded(stored: Mapping[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for col, val in stored.items():
        if isinstance(val, dict) and set(val) == {_FLOAT}:
            out[col] = float(val[_FLOAT])
        elif isinstance(val, dict) and set(val) == {_TIME}:
            out[col] = datetime.fromisoformat(val[_TIME])
        else:
            out[col] = pg.restore_text(val)
    return out


def encode_payload(
    records: Iterable[Mapping[str, Any]],
    fields: Iterable[Mapping[str, Any]] = (),
    conflicts: Iterable[Mapping[str, Any]] = (),
) -> dict[str, Any]:
    """A `record.publish` job's payload: the `memory_records` rows a commit wrote (a
    superseded or retired version and the new record), the new record's field rows and
    its conflict rows, each value encoded for jsonb (text Postgres cannot store with
    `pg.keep_text`, a float that is not finite and a time under their tags). A field or
    conflict row naming a record that `records` does not hold is a ValueError."""
    entries: dict[str, dict[str, Any]] = {}
    memories: dict[str, dict[str, dict[str, Any]]] = {}
    for row in records:
        rid = str(row["record_id"])
        if rid not in entries:
            entries[rid] = {}
            by_user = memories.setdefault(str(row["namespace"]), {})
            by_user.setdefault(str(row["user_id"]), {})[rid] = entries[rid]
        entries[rid].setdefault("records", []).append(_encoded(row))
    for row in fields:
        _entry(entries, row["record_id"], "field").setdefault("fields", []).append(_encoded(row))
    for row in conflicts:
        rest = {col: val for col, val in row.items() if col not in _PRIOR_HALF}
        prior = {col: row[col] for col in (*_PAIRED_BY, *_PRIOR_HALF)}
        incoming = _entry(entries, row["incoming_record_id"], "conflict")
        held = _entry(entries, row["prior_record_id"], "conflict")
        incoming.setdefault("conflicts", []).append(_encoded(rest))
        held.setdefault("priors", []).append(_encoded(prior))
    return {"memories": memories}


def _entry(entries: dict[str, dict[str, Any]], record_id: Any, kind: str) -> dict[str, Any]:
    entry = entries.get(str(record_id))
    if entry is None:
        raise ValueError(f"a {kind} row names record {record_id}, whose row the payload lacks")
    return entry


def decode_payload(
    payload: Mapping[str, Any],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """`encode_payload`'s rows back, as they insert: the records, the fields, and each
    conflict row whose two halves the payload still holds."""
    records: list[dict[str, Any]] = []
    fields: list[dict[str, Any]] = []
    halves: list[dict[str, Any]] = []
    priors: dict[tuple[str, str], dict[str, Any]] = {}
    for by_user in payload.get("memories", {}).values():
        for by_id in by_user.values():
            for entry in by_id.values():
                records += [_decoded(r) for r in entry.get("records", ())]
                fields += [_decoded(r) for r in entry.get("fields", ())]
                halves += [_decoded(r) for r in entry.get("conflicts", ())]
                for prior in map(_decoded, entry.get("priors", ())):
                    priors[(str(prior["incoming_record_id"]), str(prior["field_name"]))] = prior
    conflicts = []
    for half in halves:
        held = priors.get((str(half["incoming_record_id"]), str(half["field_name"])))
        if held is not None:
            conflicts.append(half | {col: held[col] for col in _PRIOR_HALF})
    return records, fields, conflicts


async def publish_rows(
    batch: Sequence[jobs.Job], page: int
) -> AsyncIterator[tuple[str, list[dict[str, Any]]]]:
    """The rows the jobs carry, `page` at a time: the records, then their fields, then
    their conflicts, the order in which a record write inserts them. A resend collapses:
    each projection keeps one row a version."""
    records: list[dict[str, Any]] = []
    fields: list[dict[str, Any]] = []
    conflicts: list[dict[str, Any]] = []
    for job in batch:
        r, f, c = decode_payload(job.payload)
        records += r
        fields += f
        conflicts += c
    for table, rows in ((RECORDS, records), (FIELDS, fields), (CONFLICTS, conflicts)):
        for start in range(0, len(rows), page):
            yield table, rows[start : start + page]


async def lock_keys(conn: Any, org: str, namespace: str, keys: Iterable[tuple[str, str]]) -> None:
    """The record locks of the (schema, key) pairs, to the end of `conn`'s transaction, in
    the order `_LOCK_KEYS` takes them whatever the order given."""
    pairs = list(keys)
    await conn.execute(_LOCK_KEYS, org, namespace, [s for s, _ in pairs], [k for _, k in pairs])


def _storable(*values: Any) -> bool:
    return not pg.unstorable(list(values))


def _storable_only(values: Iterable[str]) -> list[str]:
    """The values Postgres can store: one it cannot is in no row, so it is left out
    rather than costing the others their read."""
    return [v for v in values if not pg.unstorable(v)]


async def writer_heads(
    org: str,
    namespace: str,
    keys: Sequence[str],
    schemas: Sequence[str],
    writer: tuple[str, str, str],
) -> list[Head]:
    """The heads of `keys` under `schemas` that `writer` (agent, user_id, session_id)
    wrote. A value Postgres cannot store finds none, as no row holds it."""
    keys, schemas = _storable_only(keys), _storable_only(schemas)
    if not keys or not schemas or not _storable(org, namespace, list(writer)):
        return []
    rows = await pg.fetch(
        "SELECT schema_name, memory_key, record_id::text AS record_id, "
        "memory_id::text AS memory_id, version, record_json FROM loom.records "
        "WHERE org = $1 AND namespace = $2 "
        "AND schema_name = ANY($3::text[]) AND memory_key = ANY($4::text[]) "
        "AND identity_agent = $5 AND user_id = $6 AND session_id = $7",
        org,
        namespace,
        schemas,
        keys,
        *writer,
    )
    return [Head(**r) for r in rows]


async def pending_records(
    org: str,
    namespace: str,
    keys: Sequence[str],
    schemas: Sequence[str],
    writer: tuple[str, str, str],
) -> list[dict[str, Any]]:
    """The `memory_records` rows of `keys` under `schemas` that `writer` wrote and that the
    namespace's ready and running `record.publish` jobs still owe ClickHouse, decoded: a
    record whose send failed is in no ClickHouse table yet. Read through the namespace's
    jobs (`jobs_by_namespace`); a finished job's rows have landed or were cancelled."""
    keys, schemas = _storable_only(keys), _storable_only(schemas)
    if not keys or not schemas or not _storable(org, namespace, list(writer)):
        return []
    agent, user_id, session_id = writer
    rows = await pg.fetch(
        "SELECT r.value AS row FROM loom.jobs j, "
        "jsonb_each(j.payload #> ARRAY['memories', $2::text, $6::text]) AS e, "
        "jsonb_array_elements(e.value->'records') AS r "
        "WHERE j.org = $1 AND j.namespace = $2 AND j.kind = $3 "
        "AND j.state IN ('ready', 'running') "
        "AND r.value->>'schema_name' = ANY($4::text[]) "
        "AND r.value->>'memory_key' = ANY($5::text[]) "
        "AND r.value->>'identity_agent' = $7 AND r.value->>'session_id' = $8",
        org,
        namespace,
        KIND,
        schemas,
        keys,
        user_id,
        agent,
        session_id,
    )
    return [_decoded(r["row"]) for r in rows]


async def purge_records(
    org: str, namespace: str, memory_key: str, record_ids: Sequence[str], schemas: Sequence[str]
) -> None:
    """A redaction's Postgres step, before its ClickHouse purges: under the key's record
    locks, the heads of `record_ids` deleted (their field rows with them) and their rows
    scrubbed from every job that carries them, in one transaction; then the wait for the
    runs of those jobs that may still send them (`pg.wait_out`)."""
    ids = sorted({UUID(r) for r in record_ids})
    schemas = _storable_only(schemas)
    if not ids or not schemas or not _storable(org, namespace, memory_key):
        return
    # A pooled transaction: one key's few records stay well inside its statement timeout.
    async with pg.transaction() as conn:
        await lock_keys(conn, org, namespace, [(s, memory_key) for s in schemas])
        await conn.execute(
            "DELETE FROM loom.records WHERE org = $1 AND namespace = $2 "
            "AND schema_name = ANY($3::text[]) AND memory_key = $4 AND record_id = ANY($5::uuid[])",
            org,
            namespace,
            schemas,
            memory_key,
            ids,
        )
        leases = await jobs.scrub_memories(conn, org, [(namespace, i) for i in ids])
    await pg.wait_out(leases)


_HEAD_COLUMNS = (
    "org",
    "namespace",
    "schema_name",
    "memory_key",
    "record_id",
    "schema_id",
    "memory_id",
    "identity_agent",
    "user_id",
    "session_id",
    "record_json",
    "valid_at",
    "valid_to",
    "created_at",
    "updated_at",
    "version",
)
_FIELD_COLUMNS = (
    "org",
    "namespace",
    "record_id",
    "field_name",
    "field_type",
    "value_string",
    "value_number",
    "value_bool",
    "value_state",
    "evidence_id",
)
_KEY_HEAD = "org = $1 AND namespace = $2 AND schema_name = $3 AND memory_key = $4"


def _pg_value(column: str, value: Any) -> Any:
    """A ClickHouse row's value as the head tables store it: a time as UTC, an id as a
    UUID, a field's text as its JSON string."""
    if isinstance(value, datetime):
        return as_aware_utc(value)
    if column in ("record_id", "schema_id", "memory_id", "evidence_id") and value is not None:
        return UUID(str(value))
    if column == "value_string":
        return json.dumps(value or "")
    return value


async def _put_head(conn: Any, row: Mapping[str, Any], fields: Sequence[Mapping[str, Any]]) -> None:
    head = [_pg_value(c, row[c]) for c in _HEAD_COLUMNS]
    marks = ", ".join(f"${n}" for n in range(1, len(head) + 1))
    await conn.execute(
        f"INSERT INTO loom.records ({', '.join(_HEAD_COLUMNS)}) VALUES ({marks})", *head
    )
    if fields:
        marks = ", ".join(f"${n}" for n in range(1, len(_FIELD_COLUMNS) + 1))
        await conn.executemany(
            f"INSERT INTO loom.record_fields ({', '.join(_FIELD_COLUMNS)}) VALUES ({marks})",
            [[_pg_value(c, f[c]) for c in _FIELD_COLUMNS] for f in fields],
        )


# The version each record of `$3` stands at in the namespace's open `record.publish` jobs
# (`$4` the kind): the highest row its entries carry, found through `job_memories`.
_PENDING_VERSIONS = """
SELECT m.memory_id::text AS rid, max((r.value->>'version')::bigint) AS version
FROM loom.job_memories m
JOIN loom.jobs j ON j.org = m.org AND j.id = m.job_id
CROSS JOIN LATERAL jsonb_array_elements(
    j.payload #> ARRAY['memories', m.namespace, m.user_id, m.memory_id::text, 'records']) AS r
WHERE m.org = $1 AND m.namespace = $2 AND m.memory_id = ANY($3::uuid[])
  AND j.kind = $4 AND j.state IN ('ready', 'running')
GROUP BY m.memory_id"""


def _active(row: Mapping[str, Any]) -> bool:
    return row["status"] == "active" and row["tombstoned_at"] is None


def _left(
    rows: Mapping[str, Mapping[str, Any]],
    held: Sequence[tuple[str, int]],
    head_id: str | None,
    read_versions: Mapping[str, int],
    *,
    whole: bool,
) -> set[str]:
    """The records of `rows` a rewrite leaves: each the authority holds (`held`, the head's
    and the pending jobs' record ids and versions) at another version than the one read,
    and a row made active while the head is a record the rewrite does not take. With
    `whole` (the call sets a status) leaving one leaves them all."""
    left = {rid for rid, v in held if rid in rows and v != read_versions[rid]}
    if head_id is not None and (head_id not in rows or head_id in left):
        left |= {rid for rid, r in rows.items() if _active(r)}
    return set(rows) if whole and left else left


class HeadRestamp(NamedTuple):
    """A record rewrite's Postgres step: the records it left, which ClickHouse must not
    take either, and the leases under which a run in flight may still send the old rows."""

    left: frozenset[str]
    leases: list[float]


async def restamp_heads(
    org: str,
    namespace: str,
    schema: str,
    memory_key: str,
    rows: Sequence[Mapping[str, Any]],
    fields: Mapping[str, Sequence[Mapping[str, Any]]],
    read_versions: Mapping[str, int],
    *,
    scrub: bool,
    whole: bool,
) -> HeadRestamp:
    """A record rewrite's Postgres step, before its ClickHouse insert: under the key's
    record lock, in one transaction, the held head rewritten from `rows` (the call's new
    `memory_records` rows, with their `fields` by record id): replaced when its record
    stays active, deleted when it leaves active, and swapped for the row a change makes
    active; none is written when the key holds no head. Each record's entry in the open
    `record.publish` jobs carrying it takes the new rows (with `scrub`, its conflict rows
    gone too).

    ClickHouse, where the caller read the records, lags the authority, so the step leaves
    a record the authority holds at a version other than its `read_versions` one (the
    head, or a pending job's row) and a row made active while the head is another record
    the call does not rewrite: the call was built from a state a newer write replaced. With
    `whole`, a call that sets a status, leaving one row leaves every row, so the head is
    never deleted for a swap whose other half is left. A head replaced this way serves in
    place of the rows it drops (`store.superseded`)."""
    if not rows or not _storable(org, namespace, schema, memory_key):
        return HeadRestamp(frozenset(), [])
    by_id = {str(r["record_id"]): r for r in rows}
    with governance_journal.not_journalled("store.superseded"):
        async with pg.transaction() as conn:
            await lock_keys(conn, org, namespace, [(schema, memory_key)])
            head = await conn.fetchrow(
                f"SELECT record_id::text AS rid, version FROM loom.records WHERE {_KEY_HEAD}",
                org,
                namespace,
                schema,
                memory_key,
            )
            pending = await conn.fetch(
                _PENDING_VERSIONS, org, namespace, [UUID(rid) for rid in sorted(by_id)], KIND
            )
            held = [(str(r["rid"]), int(r["version"])) for r in pending]
            head_id = None if head is None else str(head["rid"])
            if head is not None:
                held.append((str(head_id), int(head["version"])))
            left = _left(by_id, held, head_id, read_versions, whole=whole)
            kept = {rid: r for rid, r in by_id.items() if rid not in left}
            active = next((r for r in kept.values() if _active(r)), None)
            if head_id in kept:
                await conn.execute(
                    f"DELETE FROM loom.records WHERE {_KEY_HEAD}",
                    org,
                    namespace,
                    schema,
                    memory_key,
                )
                if active is not None:
                    await _put_head(conn, active, fields.get(str(active["record_id"]), ()))
            leases: list[float] = []
            for rid, row in sorted(kept.items()):
                entry = encode_payload([row], fields.get(rid, ()))["memories"]
                leases += await jobs.rewrite_memory(
                    conn,
                    org,
                    KIND,
                    namespace,
                    UUID(rid),
                    entry[namespace][str(row["user_id"])][rid],
                    drop=("conflicts", "priors") if scrub else (),
                )
    return HeadRestamp(frozenset(left), leases)


async def decision_record_ids(org: str, namespace: str, keys: Sequence[str]) -> dict[str, set[str]]:
    """The record ids of the extractor's decision heads of `keys` and of its decision
    rows of `keys` the namespace's pending `record.publish` jobs carry, by key."""
    out: dict[str, set[str]] = {}
    for head in await writer_heads(org, namespace, keys, [SCHEMA_NAME], _EXTRACTOR):
        out.setdefault(head.memory_key, set()).add(head.record_id)
    for row in await pending_records(org, namespace, keys, [SCHEMA_NAME], _EXTRACTOR):
        out.setdefault(str(row["memory_key"]), set()).add(str(row["record_id"]))
    return out


async def purge_decision_heads(
    org: str, namespace: str, keys: Sequence[str], record_ids: Iterable[str]
) -> dict[str, set[str]]:
    """The decision purge's Postgres step for the extractor's decisions of `keys`, inside
    its fence: under each key's record lock, every extractor head of the keys deleted
    (their field rows with them), and `record_ids` and the deleted heads' ids scrubbed from
    every job that carries them, in one transaction; then the wait for those jobs' runs.
    Answers the deleted heads' record ids by key."""
    keys = _storable_only(keys)
    if not keys or not _storable(org, namespace):
        return {}
    # Its own session, with no statement timeout: a group locks and scrubs up to
    # `GROUP_KEYS` keys' rows, where a redaction's `purge_records` has one key's.
    async with pg.dedicated(session_class="long") as conn, conn.transaction():
        await lock_keys(conn, org, namespace, [(SCHEMA_NAME, k) for k in keys])
        gone = await conn.fetch(
            "DELETE FROM loom.records WHERE org = $1 AND namespace = $2 AND schema_name = $3 "
            "AND memory_key = ANY($4::text[]) AND identity_agent = $5 AND user_id = $6 "
            "AND session_id = $7 RETURNING memory_key, record_id::text AS rid",
            org,
            namespace,
            SCHEMA_NAME,
            keys,
            *_EXTRACTOR,
        )
        ids = {UUID(r) for r in record_ids} | {UUID(g["rid"]) for g in gone}
        leases = await jobs.scrub_memories(conn, org, [(namespace, i) for i in sorted(ids)])
    await pg.wait_out(leases)
    out: dict[str, set[str]] = {}
    for g in gone:
        out.setdefault(g["memory_key"], set()).add(g["rid"])
    return out


async def decision_heads(org: str, namespace: str, keys: Sequence[str]) -> set[str]:
    """Of `keys`, those with an extractor decision head: the purge's residue in Postgres."""
    return {
        h.memory_key for h in await writer_heads(org, namespace, keys, [SCHEMA_NAME], _EXTRACTOR)
    }
