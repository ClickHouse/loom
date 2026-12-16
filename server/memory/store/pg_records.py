"""The active keyed records under the Postgres authority (`loom.records`, with their field
rows in `loom.record_fields`), and the `record.publish` jobs that carry what a records
commit owes the ClickHouse projection (docs/architecture/storage-layout.md, "Other
heads").

A head is the one active record of (org, namespace, schema_name, memory_key); a record with
no key has none and lives in the projection alone. A commit that supersedes or retires a
record deletes its head, its field rows going with it, and puts the closed version in its
job, so history stays in ClickHouse. A job's payload holds the exact rows the commit owes
`loom.memory_records`, `loom.memory_record_fields` and `loom.memory_record_conflicts`, each
record's under `memories[namespace][user_id][record_id]`, so the jobs' memory index reaches
them by record id and by user: an erasure's fence and a redaction's scrub take a record's
rows with its entry (`server/core/jobs.py`). A conflict row holds both records' values of a
field, so it is split by side: the prior record's value sits under the prior record's entry
and the rest under the new record's, and the publish loop sends a row only while the
payload holds both halves. A scrub of either side's record or user then leaves no text of
it in the job.

Every writer of a key takes the key's record lock (`RECORD_LOCK_KEY`) for its transaction:
a redaction and the decision purge take it before they delete heads, so a write of the key
commits before them, and is deleted and scrubbed with the rest, or after them, and finds
no head of the removed records to fold.
"""

from __future__ import annotations

import math
from collections.abc import AsyncIterator, Iterable, Mapping, Sequence
from datetime import datetime
from typing import Any, NamedTuple
from uuid import UUID

from server.core import jobs, pg
from server.core.datetimes import to_naive_utc
from server.memory.domain.decision_schema import SCHEMA_NAME
from server.memory.domain.lineage import EXTRACTOR_AGENT

KIND = "record.publish"
RECORDS = "loom.memory_records"
FIELDS = "loom.memory_record_fields"
CONFLICTS = "loom.memory_record_conflicts"

# The advisory lock of one record key (`$1` the org, `$2` the namespace, `s` the schema,
# `k` the key): every writer of the key holds it for its transaction.
RECORD_LOCK_KEY = (
    "hashtextextended('records/' || $1::text || '/' || $2::text || '/' || s || '/' || k, 0)"
)

# The record locks of the (schema, key) pairs `$3`, `$4`, each once, in ascending key order,
# so two holders of several never wait in a cycle: the sorted subquery feeds the locks one
# row at a time.
_LOCK_KEYS = (
    "SELECT count(pg_advisory_xact_lock(k)) FROM ("
    f"SELECT DISTINCT {RECORD_LOCK_KEY} AS k "
    "FROM unnest($3::text[], $4::text[]) AS t(s, k) ORDER BY 1) AS keys"
)

# The columns that hold a time, as ISO text in a payload.
_TIMES = frozenset(
    {
        "valid_at",
        "valid_to",
        "created_at",
        "updated_at",
        "tombstoned_at",
        "detected_at",
        "resolved_at",
    }
)
# A float that is not finite, which jsonb refuses as a number: its name in an object.
_FLOAT = "$loom_float"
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
            out[col] = to_naive_utc(val).isoformat()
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
        elif col in _TIMES and isinstance(val, str):
            out[col] = datetime.fromisoformat(val)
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
    `pg.keep_text`, a float that is not finite by name, a time as ISO text). Every field
    and conflict row names a record whose row the payload holds."""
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
        entries[str(row["record_id"])].setdefault("fields", []).append(_encoded(row))
    for row in conflicts:
        rest = {col: val for col, val in row.items() if col not in _PRIOR_HALF}
        prior = {col: row[col] for col in (*_PAIRED_BY, *_PRIOR_HALF)}
        entries[str(row["incoming_record_id"])].setdefault("conflicts", []).append(_encoded(rest))
        entries[str(row["prior_record_id"])].setdefault("priors", []).append(_encoded(prior))
    return {"memories": memories}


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
    """The record locks of the (schema, key) pairs, to the end of `conn`'s transaction."""
    pairs = sorted(set(keys))
    await conn.execute(_LOCK_KEYS, org, namespace, [s for s, _ in pairs], [k for _, k in pairs])


def _storable(*values: Any) -> bool:
    return not pg.unstorable(list(values))


async def writer_heads(
    org: str,
    namespace: str,
    keys: Sequence[str],
    schemas: Sequence[str],
    writer: tuple[str, str, str],
) -> list[Head]:
    """The heads of `keys` under `schemas` that `writer` (agent, user_id, session_id)
    wrote. A value Postgres cannot store finds none, as no row holds it."""
    if not keys or not _storable(org, namespace, list(keys), list(schemas), list(writer)):
        return []
    rows = await pg.fetch(
        "SELECT schema_name, memory_key, record_id::text AS rid, memory_id::text AS mid, "
        "version, record_json FROM loom.records WHERE org = $1 AND namespace = $2 "
        "AND schema_name = ANY($3::text[]) AND memory_key = ANY($4::text[]) "
        "AND identity_agent = $5 AND user_id = $6 AND session_id = $7",
        org,
        namespace,
        list(schemas),
        list(keys),
        *writer,
    )
    return [
        Head(
            r["schema_name"],
            r["memory_key"],
            r["rid"],
            r["mid"],
            int(r["version"]),
            r["record_json"],
        )
        for r in rows
    ]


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
    if not keys or not _storable(org, namespace, list(keys), list(schemas), list(writer)):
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
        list(schemas),
        list(keys),
        user_id,
        agent,
        session_id,
    )
    return [_decoded(r["row"]) for r in rows]


async def purge(
    org: str, namespace: str, memory_key: str, record_ids: Sequence[str], schemas: Sequence[str]
) -> None:
    """A redaction's Postgres step, before its ClickHouse purges: under the key's record
    locks, the heads of `record_ids` deleted (their field rows with them) and their rows
    scrubbed from every job that carries them, in one transaction; then the wait for the
    runs of those jobs that may still send them (`pg.wait_out`)."""
    ids = sorted({UUID(r) for r in record_ids})
    if not ids or not _storable(org, namespace, memory_key):
        return
    async with pg.transaction() as conn:
        await lock_keys(conn, org, namespace, [(s, memory_key) for s in schemas])
        await conn.execute(
            "DELETE FROM loom.records WHERE org = $1 AND namespace = $2 "
            "AND schema_name = ANY($3::text[]) AND memory_key = $4 AND record_id = ANY($5::uuid[])",
            org,
            namespace,
            list(schemas),
            memory_key,
            ids,
        )
        leases = await jobs.scrub_memories(conn, org, [(namespace, i) for i in ids])
    await pg.wait_out(leases)


_EXTRACTOR = (EXTRACTOR_AGENT, "-", "-")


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
    if not keys or not _storable(org, namespace, list(keys)):
        return {}
    async with pg.dedicated(session_class="long") as conn, conn.transaction():
        await lock_keys(conn, org, namespace, [(SCHEMA_NAME, k) for k in keys])
        gone = await conn.fetch(
            "DELETE FROM loom.records WHERE org = $1 AND namespace = $2 AND schema_name = $3 "
            "AND memory_key = ANY($4::text[]) AND identity_agent = $5 AND user_id = $6 "
            "AND session_id = $7 RETURNING memory_key, record_id::text AS rid",
            org,
            namespace,
            SCHEMA_NAME,
            list(keys),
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
