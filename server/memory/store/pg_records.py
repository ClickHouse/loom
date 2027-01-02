"""The active keyed records under the Postgres authority (`loom.records`, with their field
rows in `loom.record_fields`), and the `record.publish` jobs that carry a records commit's
rows to the ClickHouse projection. The tables, the payload's layout and why a conflict row
is split by side are in docs/architecture/storage-layout.md, "Other heads".

Every writer of a key takes the key's record lock (`pg.RECORD_LOCK_KEY`) for its
transaction: a purge of a key's heads and an erasure's page take it too, so a write commits
before them, and its job is deleted, scrubbed or fenced with the rest, or after them, and
finds no head of the removed records to fold.

A record write holds its job from the commit that inserts it (`jobs.enqueue_held`), sends
it before it answers and then deletes it, or leaves it done when an insert may have been
sent twice (`jobs.end_held`, called by `server.memory.app.record_publish.send_held`); a send
that fails leaves the job to the publish loop. The first boot's copy of the heads and their
reconcile after a restore are in `records_copy`.
"""

from __future__ import annotations

import json
import math
from collections.abc import (
    AsyncIterator,
    Awaitable,
    Callable,
    Collection,
    Iterable,
    Mapping,
    Sequence,
)
from datetime import datetime
from typing import Any, Literal, NamedTuple, overload
from uuid import UUID

from server.core import governance_journal, jobs, label_scope, naming, pg
from server.core.datetimes import as_aware_utc, naive_utc_now_seconds, to_naive_utc
from server.core.naming import SHADOW_SUFFIX
from server.memory.domain.decision_schema import REF_FIELDS
from server.memory.domain.record_kinds import KINDS, NON_DECISION_KINDS, current_record_sql
from server.memory.domain.temporal_sql import LIVE_STATUSES
from server.memory.store.reads import high_identity_keys
from server.memory.store.rows import as_uuid, next_version
from server.settings import settings

KIND = "record.publish"
RECORDS = "loom.memory_records"
FIELDS = "loom.memory_record_fields"
CONFLICTS = "loom.memory_record_conflicts"

# A float that is not finite, which jsonb refuses as a number, and a time, which jsonb has
# no type for: each as text in an object under its tag, so any column decodes alone.
_FLOAT = "$loom_float"
_TIME = "$loom_time"
# A conflict row's half that holds the prior record's value, kept under the prior record's
# entry, with the columns that pair it with the rest of its row.
_PRIOR_HALF = ("prior_value", "prior_memory_id")
_PAIRED_BY = ("incoming_record_id", "field_name")
# A record row's and a conflict row's class ride beside the rows of their entry, one a row
# in its order (`record_classes`, `conflict_classes`), not in the rows: a publisher joins
# many jobs' rows in one insert, which refuses rows of different columns, and a build that
# predates the column decodes rows without it. A row with no class beside it decodes with
# the one it holds (an older build's restamp row), else ''.
_CLASS = "source_class"
_ENTRY_CLASSES = {"records": "record_classes", "conflicts": "conflict_classes"}
# The label columns of a record's rows ride beside them too, one object for the entry
# (`label`), and a decode gives every record row the four (`label_scope.HEAD_COLUMNS`) and
# every field row the two (`DEPENDENT_COLUMNS`): those the row holds itself (a restamp's
# row, copied whole from ClickHouse), else the entry's, else the defaults. A build that
# predates the entry publishes the rows without them.
_LABEL = "label"
_ROW_LABELS = {"records": label_scope.HEAD_COLUMNS, "fields": label_scope.DEPENDENT_COLUMNS}


class Head(NamedTuple):
    """A head as a redaction or the decision purge reads it, with the removal entries of
    its writer's memory row at the key, by which a read judges it (`scoped_heads`)."""

    schema_name: str
    memory_key: str
    record_id: str
    memory_id: str | None
    version: int
    record_json: str
    reach_removed: tuple[str, ...] = ()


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
    labels: Mapping[str, Mapping[str, Any] | None] | None = None,
) -> dict[str, Any]:
    """A `record.publish` job's payload: the `memory_records` rows a commit wrote (a
    superseded or retired version and the new record), the new record's field rows and
    its conflict rows, each value encoded for jsonb (text Postgres cannot store with
    `pg.keep_text`, a float that is not finite and a time under their tags), and the label
    columns of each record of `labels` (by record id) its rows and field rows carry, kept
    only where it is not the defaults. A field or conflict row naming a record that
    `records` does not hold, or a label that is not the defaults naming one, is a
    ValueError."""
    entries: dict[str, dict[str, Any]] = {}
    memories: dict[str, dict[str, dict[str, Any]]] = {}
    for row in records:
        rid = str(row["record_id"])
        if rid not in entries:
            entries[rid] = {}
            by_user = memories.setdefault(str(row["namespace"]), {})
            by_user.setdefault(str(row["user_id"]), {})[rid] = entries[rid]
        _put_classed(entries[rid], "records", row)
    for row in fields:
        _entry(entries, row["record_id"], "field").setdefault("fields", []).append(_encoded(row))
    for row in conflicts:
        rest = {col: val for col, val in row.items() if col not in _PRIOR_HALF}
        prior = {col: row[col] for col in (*_PAIRED_BY, *_PRIOR_HALF)}
        incoming = _entry(entries, row["incoming_record_id"], "conflict")
        held = _entry(entries, row["prior_record_id"], "conflict")
        _put_classed(incoming, "conflicts", rest)
        held.setdefault("priors", []).append(_encoded(prior))
    for rid, label in (labels or {}).items():
        if stored := _label_value(label):
            _entry(entries, rid, "label")[_LABEL] = stored
    return {"memories": memories}


def _label_value(label: Mapping[str, Any] | None) -> dict[str, Any]:
    """`label`'s columns (`label_scope.HEAD_COLUMNS`) as a payload entry and a head
    (`published_label`) store them, encoded for jsonb; {} for the defaults."""
    if not label or not label_scope.is_labelled(label):
        return {}
    return _encoded(label_scope.carried(label))


def labels_beside(
    rows: Sequence[Mapping[str, Any]],
) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
    """`rows` (`memory_records` rows, one a record) without their label columns, and the
    label each holds by record id, for `encode_payload`: the label rides beside the rows,
    so a build that does not read it sends them with the defaults, as its own."""
    bare = [{c: v for c, v in r.items() if c not in label_scope.HEAD_COLUMNS} for r in rows]
    return bare, {str(r["record_id"]): label_scope.carried(r) for r in rows}


def _put_classed(entry: dict[str, Any], key: str, row: Mapping[str, Any]) -> None:
    """`row` under the entry's `key` without its class, which goes in its place beside."""
    entry.setdefault(key, []).append(_encoded({c: v for c, v in row.items() if c != _CLASS}))
    entry.setdefault(_ENTRY_CLASSES[key], []).append(str(row.get(_CLASS) or ""))


def _classed(entry: Mapping[str, Any], key: str) -> list[dict[str, Any]]:
    """The rows under the entry's `key`, decoded, each with its class: the one beside it,
    else the one a row of an older build's restamp holds (its rows are `SELECT *`), else
    ''."""
    classes = entry.get(_ENTRY_CLASSES[key], ())
    rows = [_decoded(r) for r in entry.get(key, ())]
    for i, row in enumerate(rows):
        row[_CLASS] = classes[i] if i < len(classes) else str(row.get(_CLASS) or "")
    return rows


def _labelled(
    entry: Mapping[str, Any], key: str, rows: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """`rows`, decoded from the entry's `key`, each with its label columns (`_ROW_LABELS`):
    those it holds, else the entry's, else the defaults."""
    label = _decoded(entry.get(_LABEL) or {})
    columns = _ROW_LABELS[key]
    return [r | label_scope.carried(label | r, columns) for r in rows]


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
                records += _labelled(entry, "records", _classed(entry, "records"))
                fields += _labelled(entry, "fields", [_decoded(r) for r in entry.get("fields", ())])
                halves += _classed(entry, "conflicts")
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
    """The record locks of the namespace's (schema, key) pairs, to the end of `conn`'s
    transaction, in the order `pg.LOCK_RECORD_KEYS` takes them whatever the order given."""
    pairs = list(keys)
    names = [namespace] * len(pairs)
    await conn.execute(
        pg.LOCK_RECORD_KEYS, org, names, [s for s, _ in pairs], [k for _, k in pairs]
    )


def _storable(*values: Any) -> bool:
    return not pg.unstorable(list(values))


def _storable_only(values: Iterable[str]) -> list[str]:
    """The values Postgres can store: one it cannot is in no row, so it is left out
    rather than costing the others their read."""
    return [v for v in values if not pg.unstorable(v)]


def _schema_arm(column: str, schemas: Sequence[str] | None, args: list[Any]) -> str:
    """The condition keeping `schemas`, bound as the next of `args`; '' for every schema
    (None)."""
    if schemas is None:
        return ""
    args.append(list(schemas))
    return f" AND {column} = ANY(${len(args)}::text[])"


async def writer_heads(
    org: str,
    namespace: str,
    keys: Sequence[str],
    schemas: Sequence[str] | None,
    writer: tuple[str, str, str],
) -> list[Head]:
    """The heads of `keys` under `schemas` (None: any schema) that `writer` (agent,
    user_id, session_id) wrote, each with the removal entries of its writer's memory row
    at the key (`_WRITER_LABEL`). A value Postgres cannot store finds none, as no row
    holds it."""
    keys = _storable_only(keys)
    if schemas is not None:
        schemas = _storable_only(schemas)
    if not keys or schemas == [] or not _storable(org, namespace, list(writer)):
        return []
    args: list[Any] = [org, namespace, keys, *writer]
    rows = await pg.fetch(
        "SELECT r.schema_name, r.memory_key, r.record_id::text AS record_id, "
        "r.memory_id::text AS memory_id, r.version, r.record_json, w.reach_removed "
        f"FROM loom.records r {_WRITER_LABEL} "
        "WHERE r.org = $1 AND r.namespace = $2 AND r.memory_key = ANY($3::text[]) "
        "AND r.identity_agent = $4 AND r.user_id = $5 AND r.session_id = $6"
        + _schema_arm("r.schema_name", schemas, args),
        *args,
    )
    return [Head(**{**r, "reach_removed": tuple(map(str, r["reach_removed"] or ()))}) for r in rows]


async def pending_records(
    org: str,
    namespace: str,
    keys: Sequence[str],
    schemas: Sequence[str] | None,
    writer: tuple[str, str, str],
) -> list[dict[str, Any]]:
    """The `memory_records` rows of `keys` under `schemas` (None: any schema) that `writer`
    wrote and that the namespace's ready and running `record.publish` jobs still owe
    ClickHouse, decoded: a record whose send failed is in no ClickHouse table yet. Read
    through the namespace's jobs (`jobs_by_namespace`); a finished job's rows have landed or
    were cancelled."""
    keys = _storable_only(keys)
    if schemas is not None:
        schemas = _storable_only(schemas)
    if not keys or schemas == [] or not _storable(org, namespace, list(writer)):
        return []
    args = _pending_args(org, namespace, keys, writer)
    rows = await pg.fetch(
        f"SELECT r.value AS row {_PENDING_OF_WRITER}"
        + _schema_arm("r.value->>'schema_name'", schemas, args),
        *args,
    )
    return [_decoded(r["row"]) for r in rows]


# The `memory_records` rows of a namespace's ready and running `record.publish` jobs that
# one writer wrote at keys, on alias `r` ($1 org, $2 namespace, $3 the kind, $4 the keys,
# $5 user, $6 agent, $7 session, `_pending_args`): what those jobs still owe ClickHouse.
_PENDING_OF_WRITER = (
    "FROM loom.jobs j, "
    "jsonb_each(j.payload #> ARRAY['memories', $2::text, $5::text]) AS e, "
    "jsonb_array_elements(e.value->'records') AS r "
    "WHERE j.org = $1 AND j.namespace = $2 AND j.kind = $3 "
    "AND j.state IN ('ready', 'running') "
    "AND r.value->>'memory_key' = ANY($4::text[]) "
    "AND r.value->>'identity_agent' = $6 AND r.value->>'session_id' = $7"
)


def _pending_args(
    org: str, namespace: str, keys: Sequence[str], writer: Sequence[str]
) -> list[Any]:
    agent, user_id, session_id = writer
    return [org, namespace, KIND, list(keys), user_id, agent, session_id]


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


async def record_ids_of(
    org: str,
    namespace: str,
    keys: Sequence[str],
    *,
    writer: tuple[str, str, str],
    schemas: Sequence[str] | None,
) -> dict[str, set[str]]:
    """The record ids of `writer`'s heads of `keys` under `schemas` (None: any schema) and
    of its rows of `keys` the namespace's pending `record.publish` jobs carry, by key."""
    out: dict[str, set[str]] = {}
    for head in await writer_heads(org, namespace, keys, schemas, writer):
        out.setdefault(head.memory_key, set()).add(head.record_id)
    for row in await pending_records(org, namespace, keys, schemas, writer):
        out.setdefault(str(row["memory_key"]), set()).add(str(row["record_id"]))
    return out


async def purge_writer_heads(
    org: str,
    namespace: str,
    keys: Sequence[str],
    record_ids: Iterable[str],
    *,
    writer: tuple[str, str, str],
    schemas: Sequence[str] | None,
) -> dict[str, set[str]]:
    """The decision purge's Postgres step for `writer`'s rows of `keys`, inside its fence:
    under each key's record lock, every head of the keys `writer` wrote under `schemas`
    deleted (their field rows with them), and `record_ids` and the deleted heads' ids
    scrubbed from every job that carries them, in one transaction; then the wait for those
    jobs' runs. With `schemas` None the transaction reads the schemas the writer's heads
    of the keys hold first; a head committed under another one since is the residue
    check's. Answers the deleted heads' record ids by key."""
    keys = _storable_only(keys)
    if not keys or not _storable(org, namespace, list(writer)):
        return {}
    # Its own session, with no statement timeout: a group locks and scrubs up to
    # `GROUP_KEYS` keys' rows, where a redaction's `purge_records` has one key's.
    async with pg.dedicated(session_class="long") as conn, conn.transaction():
        if schemas is None:
            held = await conn.fetch(
                "SELECT DISTINCT schema_name, memory_key FROM loom.records "
                "WHERE org = $1 AND namespace = $2 AND memory_key = ANY($3::text[]) "
                "AND identity_agent = $4 AND user_id = $5 AND session_id = $6",
                org,
                namespace,
                keys,
                *writer,
            )
            pairs = [(str(r["schema_name"]), str(r["memory_key"])) for r in held]
        else:
            pairs = [(s, k) for s in _storable_only(schemas) for k in keys]
        await lock_keys(conn, org, namespace, pairs)
        gone = await conn.fetch(
            "DELETE FROM loom.records WHERE org = $1 AND namespace = $2 "
            "AND (schema_name, memory_key) IN (SELECT * FROM unnest($3::text[], $4::text[])) "
            "AND identity_agent = $5 AND user_id = $6 AND session_id = $7 "
            "RETURNING memory_key, record_id::text AS rid",
            org,
            namespace,
            [s for s, _ in pairs],
            [k for _, k in pairs],
            *writer,
        )
        ids = {UUID(r) for r in record_ids} | {UUID(g["rid"]) for g in gone}
        leases = await jobs.scrub_memories(conn, org, [(namespace, i) for i in sorted(ids)])
    await pg.wait_out(leases)
    out: dict[str, set[str]] = {}
    for g in gone:
        out.setdefault(g["memory_key"], set()).add(g["rid"])
    return out


async def writer_head_keys(
    org: str,
    namespace: str,
    keys: Sequence[str],
    *,
    writer: tuple[str, str, str],
    schemas: Sequence[str] | None,
) -> set[str]:
    """Of `keys`, those with a head `writer` wrote under `schemas` (None: any schema): the
    purge's residue in Postgres."""
    return {h.memory_key for h in await writer_heads(org, namespace, keys, schemas, writer)}


# ---------------------------------------------------------------- heads and their rows

# The schemas whose key holds one head a writer: a requirement, hypothesis or experiment
# record is its writer's own (`records._own`). Every other schema's key holds one head,
# whoever wrote it (`records_one_a_key`, schemas/pg_migrations/130_record_writer_heads.sql).
PER_WRITER = frozenset(KINDS[kind].schema for kind in NON_DECISION_KINDS)

# A head's columns, as a write binds them and a read selects them; `source_class` is ''
# on a head a build before schemas/pg_migrations/164_record_source_class.sql wrote.
_HEAD = (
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
    "source_class",
)
_IDS = frozenset({"record_id", "schema_id", "memory_id", "evidence_id"})
_HEAD_TIMES = ("valid_at", "valid_to", "created_at", "updated_at")
# A head's field row columns.
_FIELD = (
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
_SELECT_HEAD = ", ".join(f"{c}::text AS {c}" if c in _IDS else c for c in _HEAD)
_SELECT_FIELD = ", ".join(f"{c}::text AS {c}" if c in _IDS else c for c in _FIELD[2:])
# The label columns a head's version was published with (`_label_value`), which its close
# publishes (`_close_label`); NULL on a head a build before
# schemas/pg_migrations/188_record_published_label.sql wrote, until the record relabel
# stores those the projection shows at its version (`records_copy.store_published`). No
# read judges a head by it.
_PUBLISHED = "published_label"
_INSERT_HEAD = (
    f"INSERT INTO loom.records ({', '.join(_HEAD)}, {_PUBLISHED}) "
    f"VALUES ({', '.join(f'${i}' for i in range(1, len(_HEAD) + 2))})"
)
_INSERT_FIELDS = (
    f"INSERT INTO loom.record_fields ({', '.join(_FIELD)}) "
    f"VALUES ({', '.join(f'${i}' for i in range(1, len(_FIELD) + 1))})"
)
_KEY_HEADS = "org = $1 AND namespace = $2 AND schema_name = $3 AND memory_key = $4"
# One writer's head of a key, for a schema of `PER_WRITER`.
_OF_WRITER = " AND identity_agent = $5 AND user_id = $6 AND session_id = $7"
_FIELDS_OF = (
    f"SELECT {_SELECT_FIELD} FROM loom.record_fields "
    "WHERE org = $1 AND namespace = $2 AND record_id = $3::uuid ORDER BY field_name"
)
_DELETE_HEAD = "DELETE FROM loom.records WHERE org = $1 AND namespace = $2 AND record_id = $3::uuid"
# Whether the writer of head `r` has a live row of the kind at its key: what keeps its
# record.
_HEAD_WRITER_LIVE = (
    "EXISTS (SELECT 1 FROM loom.memory_current m WHERE m.org = r.org "
    "AND m.namespace = r.namespace AND m.memory_key = r.memory_key "
    "AND m.agent = r.identity_agent AND m.user_id = r.user_id AND m.session_id = r.session_id "
    "AND m.row->>'memory_type' = {kind} AND m.row->>'tombstoned_at' IS NULL{also})"
)
# The label fields of the memory head of head `r`'s writer at its key, as a record write
# reads the head it replaces and a retirement the heads it deletes: its record is read by
# that row (`_served`), and the closed version of a head a build before `_PUBLISHED`
# wrote carries that row's label.
_WRITER_LABEL = (
    "LEFT JOIN LATERAL (SELECT m.row->'input_namespaces' AS input_namespaces, "
    "m.row->'reach_removed' AS reach_removed, "
    "(m.row->>'label_set_id')::numeric AS label_set_id, "
    "m.row->>'derived_from_run' AS derived_from_run FROM loom.memory_current m "
    "WHERE m.org = r.org AND m.namespace = r.namespace AND m.memory_key = r.memory_key "
    "AND m.agent = r.identity_agent AND m.user_id = r.user_id "
    "AND m.session_id = r.session_id) w ON true"
)
# The same for a write's writer ($4, $5, $6) at the key $3 and kind $7, before it has a
# head (`live`), with the label of its memory head at the key, which the record it writes
# carries: `r` is a row of the bound values.
_WRITER_ROW = (
    f"SELECT {_HEAD_WRITER_LIVE.format(kind='$7', also='')} AS live, w.* FROM (SELECT "
    "$1::text AS org, $2::text AS namespace, $3::text AS memory_key, "
    "$4::text AS identity_agent, $5::text AS user_id, $6::text AS session_id) r "
    f"{_WRITER_LABEL}"
)
# Whether the memory head of head `r`'s writer at its key is one the condition `{admits}`
# leaves out.
_WRITER_HIDDEN = (
    "EXISTS (SELECT 1 FROM loom.memory_current m WHERE m.org = r.org "
    "AND m.namespace = r.namespace AND m.agent = r.identity_agent AND m.user_id = r.user_id "
    "AND m.session_id = r.session_id AND m.memory_key = r.memory_key AND NOT {admits})"
)
# Whether the memory head of head `r`'s writer at its key, deleted or not, is `high`,
# under the head's namespace or its derived shadow, the names a key is held under: the
# reads that take `record_writers.writer_high` leave such a head out.
_WRITER_HIGH = (
    "EXISTS (SELECT 1 FROM loom.memory_current m WHERE m.org = r.org "
    f"AND m.namespace IN (r.namespace, r.namespace || '{SHADOW_SUFFIX}') "
    "AND m.agent = r.identity_agent AND m.user_id = r.user_id "
    "AND m.session_id = r.session_id AND m.memory_key = r.memory_key "
    "AND m.row->>'sensitivity' = 'high')"
)


async def _hidden(org: str, namespace: str | None, args: list[Any]) -> str:
    """The term that holds for a head (`r`) of `namespace`, or of any namespace of the org
    for None, that the request may not read, its values appended to `args`. Its record is a
    typed copy of its writer's memory row at the key, so it is hidden when that row's head
    carries a removal the request's label scope leaves out (`label_scope.pg_namespaces`),
    whatever label it was published with. '' when the scope leaves out no row of the
    namespace, or of the org."""
    scope = label_scope.without_requested(
        await label_scope.scope(org, None if namespace is None else [namespace])
    )
    if not scope.narrows:
        return ""
    admits = label_scope.pg_namespaces(
        scope, label_scope.binder(args), alias="m", table="loom.memory"
    )
    return _WRITER_HIDDEN.format(admits=admits)


async def _served(org: str, namespace: str | None, args: list[Any]) -> str:
    """The term that keeps a read of `namespace`'s heads (`r`), or of the org's for None, to
    those the request may read (`_hidden`), its values appended to `args`; '' when it reads
    them all."""
    hidden = await _hidden(org, namespace, args)
    return f" AND NOT {hidden}" if hidden else ""


def head_key(row: Mapping[str, Any]) -> tuple[str, ...]:
    """What one head stands for, of `row` (a `memory_records` row or a head): its schema
    and key, and its writer (agent, user_id, session_id) for a schema of `PER_WRITER`."""
    key = (str(row["schema_name"]), str(row["memory_key"]))
    if key[0] not in PER_WRITER:
        return key
    return (*key, str(row["identity_agent"]), str(row["user_id"]), str(row["session_id"]))


def _of_writer(schema_name: str, writer: Sequence[str]) -> tuple[str, list[str]]:
    """The clause that keeps a read of a key's heads ($1 to $4) to `writer`'s, with its
    arguments, for a schema of `PER_WRITER`; none for another schema."""
    return (_OF_WRITER, list(writer)) if schema_name in PER_WRITER else ("", [])


class Prior(NamedTuple):
    """The head a record write replaces, as it reads it under the key's lock: its row as
    `memory_records` holds an active record, its field rows, the label columns of its
    writer's memory head at the key (`label_scope.HEAD_COLUMNS`), which the head is read
    by (`_WRITER_LABEL`), and those its closed version carries (`published`,
    `_close_label`); None where the read takes none. `high`: that memory head is `high`
    (`_WRITER_HIGH`) or a version of it ClickHouse holds is (`_high_versions`), so the
    reads that take `record_writers.writer_high` leave the head's record out: a write by
    another writer reads the head as none, and its own writer's write answers the fold
    of a first write."""

    record: dict[str, Any]
    fields: list[dict[str, Any]]
    label: dict[str, Any] | None = None
    published: dict[str, Any] | None = None
    high: bool = False


class Written(NamedTuple):
    """What a record write builds: the new record's `memory_records` row, its
    `memory_record_fields` rows and the conflict rows its fold found, whatever else the
    writer made, returned to it as it is, and the label columns the record and its field
    rows carry (None: the defaults): its writer's memory row's at the key, which a keyed
    write reads before it builds (`_WRITER_ROW`), with what the writer adds."""

    record: dict[str, Any]
    fields: list[dict[str, Any]]
    conflicts: list[dict[str, Any]]
    made: Any = None
    label: Mapping[str, Any] | None = None


def _record(row: Mapping[str, Any]) -> dict[str, Any]:
    """A head read back as `memory_records` holds an active record."""
    out = {c: row[c] for c in _HEAD}
    for c in _HEAD_TIMES:
        out[c] = to_naive_utc(out[c])
    out["version"] = int(out["version"])
    return out | {"status": "active", "tombstoned_at": None}


def _writer_label(row: Mapping[str, Any]) -> dict[str, Any]:
    """The label columns a row read with `_WRITER_LABEL` carries, the defaults for a
    writer with no memory head at the key."""
    return {
        "input_namespaces": tuple(row["input_namespaces"] or ()),
        "label_set_id": int(row["label_set_id"] or 0),
        "reach_removed": tuple(row["reach_removed"] or ()),
        "derived_from_run": str(row["derived_from_run"] or ""),
    }


def _close_label(row: Mapping[str, Any]) -> dict[str, Any]:
    """The label columns the closed version of head `row`, read with `_PUBLISHED` and
    `_WRITER_LABEL`, is published with: those its version was published with, so the close
    reaches the readers that version reached and no others. Its writer's memory row may
    have lost a removal since (a declassification, or a rewrite whose label kept none of
    the replaced row's). A head a build before `_PUBLISHED` wrote takes that row's."""
    stored = row[_PUBLISHED]
    return _writer_label(row) if stored is None else label_scope.carried(_decoded(stored))


def _field(row: Mapping[str, Any]) -> dict[str, Any]:
    """A head's field row read back, `value_string` as the text it holds."""
    return {**dict(row), "value_string": json.loads(row["value_string"])}


def _head_values(record: Mapping[str, Any], label: Mapping[str, Any] | None) -> tuple[Any, ...]:
    """What `_INSERT_HEAD` binds for a `memory_records` row published with the label
    columns of `label` (None: the defaults): its times to the second, as ClickHouse's
    DateTime keeps them, and the label as the head stores it (`_label_value`)."""
    out: list[Any] = []
    for c in _HEAD:
        val = record[c]
        if c in _HEAD_TIMES:
            val = None if val is None else as_aware_utc(to_naive_utc(val).replace(microsecond=0))
        elif c in _IDS:
            val = None if val is None else UUID(str(val))
        out.append(val)
    return (*out, _label_value(label))


def _field_values(row: Mapping[str, Any]) -> tuple[Any, ...]:
    """What `_INSERT_FIELDS` binds for a `memory_record_fields` row: its text as JSON."""
    out = {
        **{c: row[c] for c in ("org", "namespace", "field_name", "field_type", "value_state")},
        "record_id": UUID(str(row["record_id"])),
        "value_string": json.dumps(row.get("value_string") or ""),
        "value_number": float(row.get("value_number") or 0.0),
        "value_bool": bool(row.get("value_bool")),
        "evidence_id": None if row.get("evidence_id") is None else UUID(str(row["evidence_id"])),
    }
    return tuple(out[c] for c in _FIELD)


async def _put_head(
    conn: Any,
    row: Mapping[str, Any],
    fields: Sequence[Mapping[str, Any]],
    label: Mapping[str, Any] | None,
) -> None:
    """`row` as its key's head, published with `label`, and its field rows."""
    await conn.execute(_INSERT_HEAD, *_head_values(row, label))
    if fields:
        await conn.executemany(_INSERT_FIELDS, [_field_values(f) for f in fields])


def close(
    record: Mapping[str, Any],
    *,
    status: str,
    close_at: datetime,
    version: int,
    now: datetime,
    tombstoned_at: datetime | None = None,
) -> dict[str, Any]:
    """`record`'s closed version as a supersede or a retirement copies it in ClickHouse
    (`records._COPY_ACTIVE_RECORDS`): its open validity closed at `close_at`, above both its
    own version and `version`, updated no earlier than `now`."""
    return {
        **record,
        "status": status,
        "valid_to": close_at if record["valid_to"] is None else record["valid_to"],
        "version": max(int(record["version"]) + 1, version),
        "updated_at": max(record["updated_at"], now),
        "tombstoned_at": tombstoned_at,
    }


def closed_now(record: Mapping[str, Any], status: str = "tombstoned") -> dict[str, Any]:
    """`record` closed now as `records.tombstone_kind_records` closes one: retired
    (`tombstoned`), or `superseded` by a decision that replaces it."""
    now = naive_utc_now_seconds()
    return close(
        record,
        status=status,
        close_at=now,
        version=next_version(),
        now=now,
        tombstoned_at=now if status == "tombstoned" else None,
    )


# ---------------------------------------------------------------- a rewrite in place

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


def _held_half(half: str, side: str) -> str:
    """SQL: the conflict half `half` of a job's entry is one of an owner or decision maker
    ref ($5) whose `side` value holds one of the person keys $6, as
    `record_rewrites.conflict_holds` selects a row. A record write stores the value as the
    JSON of the record's ref, its JSON text. Each parse runs once the one before it is
    known to succeed, so a value of any other form, or a ref `jsonb` cannot hold (a name
    with a NUL), holds none and raises nothing: the census still counts the row the
    ClickHouse delete removed if a resend brings it back, and the next run deletes it."""
    text = f"({half}->>'{side}_value')"
    ref = f"({text}::jsonb #>> '{{}}')"
    keys = f"({ref}::jsonb -> 'keys')"
    return (
        f"coalesce({half}->>'field_name' = ANY($5::text[]) AND CASE"
        f" WHEN pg_input_is_valid({text}, 'jsonb') THEN CASE"
        f" WHEN pg_input_is_valid({ref}, 'jsonb')"
        f" THEN jsonb_typeof({keys}) = 'array' AND {keys} ?| $6::text[] END END, false)"
    )


# The open record jobs carrying record $3 of namespace $2, which the entry rewrite before it
# in the transaction locked: out of the record's entry, the conflict halves of an owner or
# decision maker ref whose value, the record's, holds one of the person keys (`_held_half`):
# those it holds as the incoming record (`conflicts`, with their classes beside, one a row
# in its order) and as the prior one (`priors`), so no resend inserts them.
_DROP_HELD_CONFLICTS = f"""
UPDATE loom.jobs j SET payload = jsonb_set(j.payload, e.path, e.entry || jsonb_build_object(
    'conflicts', (SELECT coalesce(jsonb_agg(c.v ORDER BY c.n), '[]'::jsonb)
        FROM jsonb_array_elements(coalesce(e.entry->'conflicts', '[]'::jsonb))
            WITH ORDINALITY AS c(v, n)
        WHERE NOT {_held_half("c.v", "incoming")}),
    'conflict_classes', (SELECT coalesce(jsonb_agg(k.v ORDER BY k.n), '[]'::jsonb)
        FROM jsonb_array_elements(coalesce(e.entry->'conflict_classes', '[]'::jsonb))
            WITH ORDINALITY AS k(v, n)
        WHERE NOT {_held_half("(e.entry->'conflicts'->(k.n::int - 1))", "incoming")}),
    'priors', (SELECT coalesce(jsonb_agg(p.v ORDER BY p.n), '[]'::jsonb)
        FROM jsonb_array_elements(coalesce(e.entry->'priors', '[]'::jsonb))
            WITH ORDINALITY AS p(v, n)
        WHERE NOT {_held_half("p.v", "prior")})))
FROM (
    SELECT m.job_id, ARRAY['memories', m.namespace, m.user_id, m.memory_id::text] AS path,
        o.payload #> ARRAY['memories', m.namespace, m.user_id, m.memory_id::text] AS entry
    FROM loom.job_memories m
    JOIN loom.jobs o ON o.org = m.org AND o.id = m.job_id
    WHERE m.org = $1 AND m.namespace = $2 AND m.memory_id = $3::uuid
      AND o.kind = $4 AND o.state IN ('ready', 'running')
) e
WHERE j.org = $1 AND j.id = e.job_id AND e.entry IS NOT NULL"""


def _active(row: Mapping[str, Any]) -> bool:
    return row["status"] == "active" and row["tombstoned_at"] is None


def _left(
    rows: Mapping[str, Mapping[str, Any]],
    held: Sequence[tuple[str, int]],
    heads: Mapping[tuple[str, ...], str],
    read_versions: Mapping[str, int],
    *,
    whole: bool,
) -> set[str]:
    """The records of `rows` a rewrite leaves: each the authority holds (`held`, the heads'
    and the pending jobs' record ids and versions) at another version than the one read,
    and a row made active while its head (`heads`, the record id of each head by
    `head_key`) is a record the rewrite does not take. With `whole` (the call sets a
    status) leaving one leaves them all."""
    left = {rid for rid, v in held if rid in rows and v != read_versions[rid]}
    for key, head_id in heads.items():
        if head_id not in rows or head_id in left:
            left |= {rid for rid, r in rows.items() if _active(r) and head_key(r) == key}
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
    conflict_keys: Collection[str] | None = None,
) -> HeadRestamp:
    """A record rewrite's Postgres step, before its ClickHouse insert, in one transaction
    under the key's record lock: each head of the key is rewritten from `rows` (the new
    `memory_records` rows, `fields` by record id), kept, deleted or swapped for the row
    made active in its place (its writer's, for a schema of `PER_WRITER`), a row made active
    where the key holds no head becomes its head, and the open `record.publish` jobs
    carrying a record take its new rows (with `scrub`, no conflicts, or with
    `conflict_keys` none of an owner or decision maker ref whose value holds one of these
    person keys, as the erasure form deletes them).

    It leaves a record the authority holds at another version than `read_versions` says,
    and a row made active while its head is a record the call does not rewrite: a newer
    write replaced what the call read. With `whole` (a status change), leaving one row
    leaves them all. Returns the records it left, and the leases under which a run may
    still send the old rows."""
    if not rows or not _storable(org, namespace, schema, memory_key):
        return HeadRestamp(frozenset(), [])
    by_id = {str(r["record_id"]): r for r in rows}
    with governance_journal.not_journalled("store.superseded"):
        async with pg.transaction() as conn:
            await lock_keys(conn, org, namespace, [(schema, memory_key)])
            found = await conn.fetch(
                f"SELECT {_SELECT_HEAD} FROM loom.records WHERE {_KEY_HEADS}",
                org,
                namespace,
                schema,
                memory_key,
            )
            pending = await conn.fetch(
                _PENDING_VERSIONS, org, namespace, [UUID(rid) for rid in sorted(by_id)], KIND
            )
            held = [(str(r["rid"]), int(r["version"])) for r in pending]
            held += [(h["record_id"], int(h["version"])) for h in found]
            heads = {head_key(h): h["record_id"] for h in found}
            left = _left(by_id, held, heads, read_versions, whole=whole)
            kept = {rid: r for rid, r in by_id.items() if rid not in left}
            for head_id in heads.values():
                if head_id in kept:
                    await conn.execute(_DELETE_HEAD, org, namespace, head_id)
            # Each kept row left active is its key's head, on a key that held none too: a
            # key whose head the call does not rewrite has no such row (`_left`). A row
            # holds the label columns of the version it rewrites, which it is published
            # with.
            active = {head_key(r): r for r in kept.values() if _active(r)}
            for row in active.values():
                await _put_head(conn, row, fields.get(str(row["record_id"]), ()), row)
            leases: list[float] = []
            whole_drop = scrub and conflict_keys is None
            for rid, row in sorted(kept.items()):
                entry = encode_payload([row], fields.get(rid, ()))["memories"]
                leases += await jobs.rewrite_memory(
                    conn,
                    org,
                    KIND,
                    namespace,
                    UUID(rid),
                    entry[namespace][str(row["user_id"])][rid],
                    drop=("conflicts", "conflict_classes", "priors") if whole_drop else (),
                )
                if scrub and conflict_keys is not None:
                    await conn.execute(
                        _DROP_HELD_CONFLICTS,
                        org,
                        namespace,
                        UUID(rid),
                        KIND,
                        list(REF_FIELDS),
                        sorted(set(conflict_keys)),
                    )
    return HeadRestamp(frozenset(left), leases)


async def copy_heads(
    org: str,
    schema: str,
    memory_key: str,
    *,
    from_namespace: str,
    to_namespace: str,
    to_key: str,
    writer: tuple[str, str, str],
    rows: Sequence[Mapping[str, Any]],
    fields: Mapping[str, Sequence[Mapping[str, Any]]],
    read_versions: Mapping[str, int],
) -> jobs.Job | None:
    """The Postgres step of a key's records copied into another namespace at `to_key`
    (`records.copy_records`), in one transaction under the record lock of the key in the
    source and of `to_key` in the target: the source's head, when the copy holds its
    record, becomes the target's head in place of the one the target holds, when that one
    is a record the copy writes again or there is none (`rows` are the copies, `fields`
    their field rows by record id), and a held `record.publish` job of the target carries
    every copy to ClickHouse.
    None, with nothing written, while the source's head stands at another version than
    `read_versions` names, or a job still owes ClickHouse a row of the source's key: the
    rows read are not the key's whole state, and the caller reads again."""
    if not rows or not _storable(org, from_namespace, to_namespace, schema, memory_key, to_key):
        return None
    mine, by = _of_writer(schema, writer)
    by_id = {str(r["record_id"]): r for r in rows}
    owed_args = _pending_args(org, from_namespace, [memory_key], writer)
    owed_sql = f"SELECT count(*) {_PENDING_OF_WRITER}" + _schema_arm(
        "r.value->>'schema_name'", [schema], owed_args
    )
    with governance_journal.not_journalled("record.write"):
        async with pg.transaction() as conn:
            await pg.bound_lock_waits(conn)
            await conn.execute(
                pg.LOCK_RECORD_KEYS,
                org,
                [from_namespace, to_namespace],
                [schema, schema],
                [memory_key, to_key],
            )
            owed = await conn.fetchval(owed_sql, *owed_args)
            head = await conn.fetchrow(
                f"SELECT {_SELECT_HEAD} FROM loom.records r WHERE {_KEY_HEADS}{mine}",
                org,
                from_namespace,
                schema,
                memory_key,
                *by,
            )
            if owed or (
                head is not None and read_versions.get(head["record_id"]) != int(head["version"])
            ):
                return None
            there = await conn.fetchval(
                f"SELECT record_id::text FROM loom.records r WHERE {_KEY_HEADS}{mine}",
                org,
                to_namespace,
                schema,
                to_key,
                *by,
            )
            copied = by_id.get(head["record_id"]) if head is not None else None
            if copied is not None and (there is None or there in by_id):
                if there is not None:
                    await conn.execute(_DELETE_HEAD, org, to_namespace, there)
                await _put_head(conn, copied, fields.get(head["record_id"], ()), copied)
            bare, labels = labels_beside(rows)
            payload = encode_payload(
                bare, [f for rid in sorted(by_id) for f in fields.get(rid, ())], labels=labels
            )
            return await _held(conn, org, to_namespace, payload)


# ---------------------------------------------------------------- the record write


class _Unasked(NamedTuple):
    """The writer of a head a write read under the key's lock and had not asked ClickHouse
    of (`_high_versions`): the transaction ended with nothing written."""

    writer: tuple[str, str, str]


async def write(
    build: Callable[[Prior | None, int, dict[str, Any]], Written],
    *,
    org: str,
    namespace: str,
    schema_name: str,
    memory_key: str,
    writer: tuple[str, str, str],
    close_at: datetime,
    now: datetime,
    retire_unless_live: bool = False,
) -> tuple[jobs.Job, Written, bool]:
    """Commit a keyed record write in one transaction under the key's record lock
    (`_write_under_lock`): draw the version, read the head it replaces (`writer`'s own
    for a schema of `PER_WRITER`) with its field rows, its writer's label, whether its
    writer's row is `high` and the label it was published with, and the label of
    `writer`'s own memory row at the key (`_WRITER_ROW`), call
    `build(prior, version, label)`, and replace the head, which stores the label `build`
    gave the record. The rows owed to ClickHouse go in a `record.publish` job the writer
    holds and sends: the head's superseded version with the label it was published with
    (`_close_label`), and the new record and its field rows with the label `build` gave
    them. With `retire_unless_live`, a writer with no live row of the kind at the key gets
    no head and the job carries the record retired too. Returns the job, what `build` made
    and whether the record was retired; a lock wait past `pg_commit_lock_timeout_ms`
    answers a retryable 503. Whether a version ClickHouse holds of the head's writer's
    row is `high` is asked before the transaction (`_high_versions`), so no ClickHouse
    statement runs under the key's lock. A head whose writer was not asked of, stored
    between that read and the lock, ends the transaction with nothing written: the write
    asks of that writer (`_versions_of`) and runs the transaction once more, where a head
    of yet another writer is taken as `high`."""
    versions = await _high_versions(org, namespace, schema_name, memory_key, writer)
    done = await _write_under_lock(
        build,
        versions,
        again=False,
        org=org,
        namespace=namespace,
        schema_name=schema_name,
        memory_key=memory_key,
        writer=writer,
        close_at=close_at,
        now=now,
        retire_unless_live=retire_unless_live,
    )
    if not isinstance(done, _Unasked):
        return done
    versions |= await _versions_of(org, namespace, memory_key, [done.writer])
    return await _write_under_lock(
        build,
        versions,
        again=True,
        org=org,
        namespace=namespace,
        schema_name=schema_name,
        memory_key=memory_key,
        writer=writer,
        close_at=close_at,
        now=now,
        retire_unless_live=retire_unless_live,
    )


@overload
async def _write_under_lock(
    build: Callable[[Prior | None, int, dict[str, Any]], Written],
    versions: Mapping[tuple[str, str, str], bool],
    *,
    again: Literal[False],
    org: str,
    namespace: str,
    schema_name: str,
    memory_key: str,
    writer: tuple[str, str, str],
    close_at: datetime,
    now: datetime,
    retire_unless_live: bool,
) -> tuple[jobs.Job, Written, bool] | _Unasked: ...


@overload
async def _write_under_lock(
    build: Callable[[Prior | None, int, dict[str, Any]], Written],
    versions: Mapping[tuple[str, str, str], bool],
    *,
    again: Literal[True],
    org: str,
    namespace: str,
    schema_name: str,
    memory_key: str,
    writer: tuple[str, str, str],
    close_at: datetime,
    now: datetime,
    retire_unless_live: bool,
) -> tuple[jobs.Job, Written, bool]: ...


async def _write_under_lock(
    build: Callable[[Prior | None, int, dict[str, Any]], Written],
    versions: Mapping[tuple[str, str, str], bool],
    *,
    again: bool,
    org: str,
    namespace: str,
    schema_name: str,
    memory_key: str,
    writer: tuple[str, str, str],
    close_at: datetime,
    now: datetime,
    retire_unless_live: bool,
) -> tuple[jobs.Job, Written, bool] | _Unasked:
    """The transaction of `write`. `versions` says, by writer, whether a version
    ClickHouse holds of that writer's memory row at the key is `high`. A head of a writer
    it does not name ends the transaction with nothing written and answers that writer;
    `again`, the transaction after that one, takes such a head as `high`."""
    mine, by = _of_writer(schema_name, writer)
    with governance_journal.not_journalled("record.write"):
        async with pg.transaction() as conn:
            await pg.bound_lock_waits(conn)
            await lock_keys(conn, org, namespace, [(schema_name, memory_key)])
            version = next_version()
            head = await conn.fetchrow(
                f"SELECT {_SELECT_HEAD}, {_PUBLISHED}, {_WRITER_HIGH} AS writer_high, w.* "
                f"FROM loom.records r {_WRITER_LABEL} WHERE {_KEY_HEADS}{mine}",
                org,
                namespace,
                schema_name,
                memory_key,
                *by,
            )
            prior = None
            if head is not None:
                held = _record(head)
                theirs = (held["identity_agent"], held["user_id"], held["session_id"])
                if theirs not in versions and not again:
                    return _Unasked(theirs)
                fields = await conn.fetch(_FIELDS_OF, org, namespace, head["record_id"])
                prior = Prior(
                    held,
                    [_field(f) for f in fields],
                    _writer_label(head),
                    _close_label(head),
                    bool(head["writer_high"]) or versions.get(theirs, True),
                )
            own = await conn.fetchrow(_WRITER_ROW, org, namespace, memory_key, *writer, schema_name)
            written = build(prior, version, _writer_label(own))
            records = []
            labels = {str(written.record["record_id"]): written.label}
            if prior is not None:
                labels[str(prior.record["record_id"])] = prior.published
                await conn.execute(_DELETE_HEAD, org, namespace, head["record_id"])
                records.append(
                    close(
                        prior.record,
                        status="superseded",
                        close_at=close_at,
                        version=version,
                        now=now,
                    )
                )
            records.append(written.record)
            live = not retire_unless_live or own["live"]
            if live:
                await _put_head(conn, written.record, written.fields, written.label)
            else:
                records.append(closed_now(written.record))
            payload = encode_payload(records, written.fields, written.conflicts, labels)
            return await _held(conn, org, namespace, payload), written, not live


async def write_anonymous(written: Written) -> jobs.Job:
    """A record written with no key: no head, lock or fold, only the held `record.publish`
    job of its rows, which nothing supersedes."""
    labels = {str(written.record["record_id"]): written.label}
    payload = encode_payload([written.record], written.fields, labels=labels)
    async with pg.transaction() as conn:
        return await _held(conn, written.record["org"], written.record["namespace"], payload)


async def _held(conn: Any, org: str, namespace: str, payload: dict[str, Any]) -> jobs.Job:
    lease_s = float(settings.pg_publish_lease_seconds)
    return await jobs.enqueue_held(
        org, KIND, payload, namespace=namespace, lease_s=lease_s, conn=conn
    )


# ---------------------------------------------------------------- reads by key


def _times(row: Mapping[str, Any]) -> dict[str, Any]:
    """A Postgres row with its times as ClickHouse answers them: naive UTC."""
    return {k: to_naive_utc(v) if isinstance(v, datetime) else v for k, v in row.items()}


async def head(
    org: str,
    namespace: str,
    schema_name: str,
    memory_key: str,
    *,
    writer: tuple[str, str, str] | None = None,
) -> dict[str, Any] | None:
    """The key's newest head, only `writer`'s (agent, user_id, session_id) when it is
    given: its record id, memory id, JSON and write time, or None."""
    if not _storable(org, namespace, schema_name, memory_key, *(writer or ())):
        return None
    mine = _OF_WRITER if writer is not None else ""
    row = await pg.fetchrow(
        "SELECT record_id::text AS rid, memory_id::text AS mid, record_json, created_at "
        f"FROM loom.records WHERE {_KEY_HEADS}{mine} ORDER BY version DESC LIMIT 1",
        org,
        namespace,
        schema_name,
        memory_key,
        *(writer or ()),
    )
    return None if row is None else _times(row)


async def scoped_heads(
    org: str,
    refs: Collection[tuple[str, str, str]],
    label: label_scope.LabelScope,
    *,
    include_ended: bool = False,
) -> list[dict[str, Any]]:
    """The head of each (namespace, schema_name, memory_key) of `refs` that `label` admits,
    judged as a record write judges the head it folds onto: by its writer's memory row at
    the key (`_WRITER_LABEL`), whatever label it was published with, and served now by its
    end (`record_kinds.current_record_sql`) unless `include_ended`. Each comes with its
    record id, writer, JSON, the class it stores (`source_class`, '' for a head an older
    build wrote) and that row's removal entries (`reach_removed`). A key with none, or one
    Postgres cannot store, is absent."""
    wanted = sorted({k for k in refs if not pg.unstorable(list(k))})
    if not wanted or not _storable(org):
        return []
    held = "" if include_ended else f" AND {current_record_sql('r')}"
    rows = await pg.fetch(
        "SELECT DISTINCT ON (r.namespace, r.schema_name, r.memory_key) r.namespace, "
        "r.schema_name, r.memory_key, r.record_id::text AS rid, r.identity_agent, r.user_id, "
        f"r.session_id, r.record_json, r.source_class, w.* FROM loom.records r {_WRITER_LABEL} "
        "WHERE r.org = $1 AND (r.namespace, r.schema_name, r.memory_key) "
        f"IN (SELECT * FROM unnest($2::text[], $3::text[], $4::text[])){held} "
        "ORDER BY r.namespace, r.schema_name, r.memory_key, r.version DESC",
        org,
        *([k[i] for k in wanted] for i in range(3)),
    )
    heads = ({**dict(r), **_writer_label(r)} for r in rows)
    return [h for h in heads if label_scope.admits(h, label)]


async def writer_records(
    org: str, namespace: str, schema_name: str, writers: Sequence[tuple[str, str, str, str]]
) -> list[dict[str, Any]]:
    """The heads of `schema_name` of `writers`, as (memory_key, agent, user_id,
    session_id), of those the request may read (`_served`); a writer with none, or one
    Postgres cannot store, is absent."""
    wanted = sorted({w for w in writers if not pg.unstorable(list(w))})
    if not wanted or not _storable(org, namespace, schema_name):
        return []
    args: list[Any] = [org, namespace, schema_name, *([w[i] for w in wanted] for i in range(4))]
    served = await _served(org, namespace, args)
    rows = await pg.fetch(
        "SELECT r.memory_key, r.identity_agent, r.user_id, r.session_id, "
        "r.record_id::text AS rid, r.record_json, r.created_at, r.source_class "
        "FROM loom.records r WHERE r.org = $1 AND r.namespace = $2 AND r.schema_name = $3 "
        "AND (r.memory_key, r.identity_agent, r.user_id, r.session_id) IN "
        f"(SELECT * FROM unnest($4::text[], $5::text[], $6::text[], $7::text[])){served}",
        *args,
    )
    return [_times(r) for r in rows]


async def _high_versions(
    org: str, namespace: str, schema_name: str, memory_key: str, writer: tuple[str, str, str]
) -> dict[tuple[str, str, str], bool]:
    """Whether a version ClickHouse holds of the memory row at `memory_key` is `high`, by
    writer, for each writer whose head a write by `writer` may replace there
    (`head_writers`): the writer of the key's head, or for a schema of `PER_WRITER`
    `writer` where it holds a head. The write's own head statement reads
    `loom.memory_current` (`_WRITER_HIGH`), which holds a memory row's newest version
    alone, and a record holds the fields of the row it is written for, so a head is
    judged by every version ClickHouse holds too (`_versions_of`). A key with no such
    head asks ClickHouse nothing: a head stored since is asked of once the write reads
    it (`_Unasked`)."""
    heads = await head_writers(org, namespace, schema_name, [memory_key])
    writers = [(agent, user, session) for _, agent, user, session in heads]
    if schema_name in PER_WRITER:
        writers = [w for w in writers if w == writer]
    return await _versions_of(org, namespace, memory_key, writers)


async def _versions_of(
    org: str, namespace: str, memory_key: str, writers: Sequence[tuple[str, str, str]]
) -> dict[tuple[str, str, str], bool]:
    """Whether a version ClickHouse holds of the memory row of each of `writers` at
    `memory_key` is `high` (`reads.high_identity_keys`), by writer."""
    keys = [(org, namespace, w[0], w[1], w[2], memory_key) for w in writers]
    high = await high_identity_keys(org, namespace, keys)
    return {w: k in high for w, k in zip(writers, keys, strict=True)}


async def head_writers(
    org: str, namespace: str, schema_name: str, keys: Sequence[str]
) -> list[tuple[str, str, str, str]]:
    """(memory_key, agent, user_id, session_id) of each head of `keys`."""
    keys = _storable_only(keys)
    if not keys or not _storable(org, namespace, schema_name):
        return []
    rows = await pg.fetch(
        "SELECT memory_key, identity_agent, user_id, session_id FROM loom.records "
        "WHERE org = $1 AND namespace = $2 AND schema_name = $3 AND memory_key = ANY($4::text[])",
        org,
        namespace,
        schema_name,
        keys,
    )
    return [(r["memory_key"], r["identity_agent"], r["user_id"], r["session_id"]) for r in rows]


async def live_writer_head(
    org: str, namespace: str, schema_name: str, memory_key: str
) -> dict[str, Any] | None:
    """The key's head while its writer has a live row of the schema's kind there: its
    writer, JSON, write time and the class it stores (`source_class`, '' for a head that
    stores none), or None."""
    if not _storable(org, namespace, schema_name, memory_key):
        return None
    live = _HEAD_WRITER_LIVE.format(kind="$3", also="")
    row = await pg.fetchrow(
        "SELECT r.identity_agent, r.user_id, r.session_id, r.record_json, r.created_at, "
        "r.source_class, r.record_id::text AS rid, r.version "
        "FROM loom.records r WHERE r.org = $1 AND r.namespace = $2 AND r.schema_name = $3 "
        f"AND r.memory_key = $4 AND {live} ORDER BY r.version DESC LIMIT 1",
        org,
        namespace,
        schema_name,
        memory_key,
    )
    return None if row is None else _times(row)


async def any_head(org: str, namespace: str, schema_name: str) -> bool:
    """Whether the namespace holds a head of the schema: one read on the primary key's
    (org, namespace, schema_name) prefix that stops at the first row."""
    if not _storable(org, namespace, schema_name):
        return False
    return bool(
        await pg.fetchval(
            "SELECT 1 FROM loom.records WHERE org = $1 AND namespace = $2 AND schema_name = $3 "
            "LIMIT 1",
            org,
            namespace,
            schema_name,
        )
    )


async def kind_heads(
    org: str, namespace: str, schema_name: str, keys: Sequence[str], *, tag: str
) -> list[dict[str, Any]]:
    """The heads of `keys` the request may read (`_served`), each with its version,
    whether its writer's live row of the schema's kind carries `tag` (`proposed`), and the
    label columns of that writer's memory row at the key (`_WRITER_LABEL`), which `_served`
    judges the head by and the run's record takes of a head a reader is served."""
    keys = _storable_only(keys)
    if not keys or not _storable(org, namespace, schema_name):
        return []
    tagged = _HEAD_WRITER_LIVE.format(kind="$3", also=" AND m.row->'tags' ? $5")
    args: list[Any] = [org, namespace, schema_name, keys, tag]
    served = await _served(org, namespace, args)
    rows = await pg.fetch(
        "SELECT r.memory_key, r.record_id::text AS rid, r.record_json, r.valid_at, "
        "r.created_at, r.identity_agent, r.user_id, r.session_id, r.source_class, r.version, "
        f"{tagged} AS proposed, w.* FROM loom.records r {_WRITER_LABEL} "
        "WHERE r.org = $1 AND r.namespace = $2 AND r.schema_name = $3 "
        f"AND r.memory_key = ANY($4::text[]){served}",
        *args,
    )
    return [{**_times(r), **_writer_label(r)} for r in rows]


async def head_labels(
    org: str, namespace: str, schema_name: str, keys: Sequence[str]
) -> list[dict[str, Any]]:
    """The key and record id (`rid`) of each head of `keys` under `schema_name`, a schema
    whose key holds one head whoever wrote it (not of `PER_WRITER`), with the label columns
    of its writer's memory row at the key, which a read judges the head by
    (`_WRITER_LABEL`): read whatever the request may read, one row a key, and no
    content."""
    keys = _storable_only(keys)
    if not keys or not _storable(org, namespace, schema_name):
        return []
    rows = await pg.fetch(
        f"SELECT r.memory_key, r.record_id::text AS rid, w.* FROM loom.records r {_WRITER_LABEL} "
        "WHERE r.org = $1 AND r.namespace = $2 AND r.schema_name = $3 "
        "AND r.memory_key = ANY($4::text[])",
        org,
        namespace,
        schema_name,
        keys,
    )
    return [{"memory_key": r["memory_key"], "rid": r["rid"], **_writer_label(r)} for r in rows]


async def heads_by_ids(
    org: str, namespace: str, record_ids: Sequence[str]
) -> tuple[list[dict[str, Any]], dict[str, dict[str, str]]]:
    """The heads of `record_ids` the request may read (`_served`), in no order, as
    memory.record.query hydrates them, and their field states by record id. An id no head
    holds, one whose writer's row the request's label scope leaves out or is `high`
    (`_WRITER_HIGH`), or one past its end (`record_kinds.current_record_sql`), is not
    answered: the scan judged the record by the label its published version carries, which
    a version published before its writer's row took a removal lacks, by the versions of
    that row ClickHouse holds, and tested its end before this read, on ClickHouse's
    clock."""
    ids = _uuids(record_ids)
    if not ids or not _storable(org, namespace):
        return [], {}
    args: list[Any] = [org, namespace, ids]
    served = await _served(org, namespace, args)
    rows = await pg.fetch(
        "SELECT r.record_id::text AS rid, r.schema_name, r.memory_key, "
        "r.memory_id::text AS mid, r.record_json, r.valid_at, r.valid_to, "
        "r.version::text AS version, r.source_class FROM loom.records r "
        "WHERE r.org = $1 AND r.namespace = $2 AND r.record_id = ANY($3::uuid[]) "
        f"AND {current_record_sql('r')}{served} AND NOT {_WRITER_HIGH}",
        *args,
    )
    states: dict[str, dict[str, str]] = {}
    if rows:
        found = await pg.fetch(
            "SELECT record_id::text AS rid, field_name, value_state FROM loom.record_fields "
            "WHERE org = $1 AND namespace = $2 AND record_id = ANY($3::uuid[])",
            org,
            namespace,
            [UUID(r["rid"]) for r in rows],
        )
        for f in found:
            states.setdefault(f["rid"], {})[f["field_name"]] = f["value_state"]
    return [_times(r) for r in rows], states


async def hidden_heads(org: str, namespace: str, record_ids: Sequence[str]) -> set[str]:
    """The ids of `record_ids`, as the caller spelled them, whose head the request may not
    read (`_hidden`), which memory.record.history serves no version of: the label a
    version was published with is that of its writer's row at the time, and a version
    published before its writer's row took a removal lacks it. An id is matched as a UUID,
    so an uppercase or unhyphenated spelling of a hidden one is in the answer too."""
    ids = _uuids(record_ids)
    if not ids or not _storable(org, namespace):
        return set()
    args: list[Any] = [org, namespace, ids]
    hidden = await _hidden(org, namespace, args)
    if not hidden:
        return set()
    rows = await pg.fetch(
        "SELECT r.record_id::text AS rid FROM loom.records r WHERE r.org = $1 "
        f"AND r.namespace = $2 AND r.record_id = ANY($3::uuid[]) AND {hidden}",
        *args,
    )
    found = {UUID(str(r["rid"])) for r in rows}
    return {v for v in record_ids if as_uuid(v) in found}


async def high_writers(
    org: str, namespace: str, keys: Iterable[str]
) -> set[tuple[str, str, str, str]]:
    """The writers (agent, user_id, session_id and memory key each) whose memory head at
    one of `keys`, deleted or not, is `high` under `namespace` or its derived shadow, the
    names a key is held under. A read whose statement serves records from ClickHouse
    drops those writers' records after it (`record_query.served_by_authority`): the
    authority's head may be ahead of the versions ClickHouse holds, which the statement
    tests. One statement by the heads' key index, whatever the request's label scope
    reads."""
    wanted = sorted({k for k in _storable_only(keys) if k})
    if not wanted or not _storable(org, namespace):
        return set()
    rows = await pg.fetch(
        "SELECT m.agent, m.user_id, m.session_id, m.memory_key FROM loom.memory_current m "
        "WHERE m.org = $1 AND m.namespace = ANY($2::text[]) "
        "AND m.memory_key = ANY($3::text[]) AND m.row->>'sensitivity' = 'high'",
        org,
        naming.key_names(namespace),
        wanted,
    )
    return {(r["agent"], r["user_id"], r["session_id"], r["memory_key"]) for r in rows}


async def heads_of_pairs(
    org: str, namespace: str, schema_name: str, pairs: Iterable[tuple[str, str]]
) -> list[dict[str, Any]]:
    """The heads of the (memory_key, record_id) pairs whose key holds that record as a
    head, of those the request may read (`_served`): one read on the primary key."""
    wanted = {(k, r) for k, r in pairs if not pg.unstorable(k)}
    if not wanted or not _storable(org, namespace, schema_name):
        return []
    args: list[Any] = [org, namespace, schema_name, sorted({k for k, _ in wanted})]
    served = await _served(org, namespace, args)
    rows = await pg.fetch(
        "SELECT r.record_id::text AS rid, r.memory_key, r.record_json, r.valid_at, "
        "r.created_at, r.identity_agent, r.user_id, r.session_id, r.source_class "
        "FROM loom.records r "
        "WHERE r.org = $1 AND r.namespace = $2 AND r.schema_name = $3 "
        f"AND r.memory_key = ANY($4::text[]){served}",
        *args,
    )
    return [_times(r) for r in rows if (r["memory_key"], r["rid"]) in wanted]


async def current_records(
    org: str, namespace: str, schema_name: str, record_ids: Sequence[str]
) -> list[dict[str, Any]]:
    """Of `record_ids`, those a head holds: each id, its key and when it was made (its
    stated time, else its write time)."""
    ids = _uuids(record_ids)
    if not ids or not _storable(org, namespace, schema_name):
        return []
    rows = await pg.fetch(
        "SELECT record_id::text AS rec, memory_key, coalesce(valid_at, created_at) AS made "
        "FROM loom.records WHERE org = $1 AND namespace = $2 AND schema_name = $3 "
        "AND record_id = ANY($4::uuid[])",
        org,
        namespace,
        schema_name,
        ids,
    )
    return [_times(r) for r in rows]


async def namespaces_holding(
    org: str, schema_name: str, memory_key: str, *, limit: int
) -> list[str]:
    """The namespaces of `org` holding a head of the schema at `memory_key` that the
    request's org-wide label scope admits, at most `limit`, in name order (the
    `records_decision_keys` index, for a decision): a mirror's, a code store's and a derived
    shadow's heads left out, and a head whose writer's memory head at the key carries a
    removal the request does not hold (`_served`), as the ClickHouse lookup's label
    condition leaves them out."""
    if not _storable(org, schema_name, memory_key):
        return []
    args: list[Any] = [org, schema_name, memory_key, int(limit)]
    served = await _served(org, None, args)
    rows = await pg.fetch(
        "SELECT DISTINCT r.namespace FROM loom.records r "
        "WHERE r.org = $1 AND r.schema_name = $2 AND r.memory_key = $3 "
        f"AND r.{naming.NOT_RESERVED_PG}{served} ORDER BY r.namespace LIMIT $4",
        *args,
    )
    return [str(r["namespace"]) for r in rows]


def _uuids(values: Iterable[str]) -> list[UUID]:
    return sorted({u for u in map(as_uuid, values) if u is not None})


# ---------------------------------------------------------------- retirement


def _delete_orphan_heads_sql(standing: bool) -> str:
    """The delete of each head of the keys $4 whose writer has no live row of kind $5 there
    (with `standing`, no row that still stands: $6 its statuses), returning the head with
    the label it was published with and its writer's (`_close_label`)."""
    also = " AND coalesce(m.row->>'status', 'active') = ANY($6::text[])" if standing else ""
    live = _HEAD_WRITER_LIVE.format(kind="$5", also=also)
    returned = ", ".join(
        f"r.{c}::text AS {c}" if c in _IDS else f"r.{c}" for c in (*_HEAD, _PUBLISHED)
    )
    return (
        "WITH gone AS (DELETE FROM loom.records r WHERE r.org = $1 AND r.namespace = $2 "
        f"AND r.schema_name = $3 AND r.memory_key = ANY($4::text[]) AND NOT {live} "
        f"RETURNING {returned}) SELECT r.*, w.* FROM gone r {_WRITER_LABEL}"
    )


async def retire(
    org: str,
    namespace: str,
    *,
    kind: str,
    schema_name: str,
    keys: Sequence[str],
    status: str = "tombstoned",
    then: Callable[[Any], Awaitable[Any]] | None = None,
) -> jobs.Job | None:
    """Retire the records of rows of `kind` at `keys` in one transaction: under the keys'
    record locks, delete each head whose writer has no live row of the kind at its key
    (with `status` `superseded`, no row that still stands), put the closed versions in a
    held `record.publish` job, each with the label its head was published with
    (`_close_label`), and run `then(conn)`.
    The test runs inside the delete, so a writer whose row and record commit first keeps
    its record. Returns the job to send, or None when no head went."""
    keys = sorted(set(_storable_only(keys)))  # Postgres holds no other key
    standing = status == "superseded"
    # A decision.record's supersede, or the publication of a deleted row.
    journal = (
        governance_journal.not_journalled("record.supersede")
        if standing
        else governance_journal.not_journalled("record.retire")
    )
    with journal:
        async with pg.transaction() as conn:
            job = None
            if keys and _storable(org, namespace):
                await lock_keys(conn, org, namespace, [(schema_name, k) for k in keys])
                gone = await conn.fetch(
                    _delete_orphan_heads_sql(standing),
                    org,
                    namespace,
                    schema_name,
                    keys,
                    kind,
                    *([list(LIVE_STATUSES)] if standing else []),
                )
                if gone:
                    closes = [closed_now(_record(g), status) for g in gone]
                    labels = {g["record_id"]: _close_label(g) for g in gone}
                    job = await _held(conn, org, namespace, encode_payload(closes, labels=labels))
            if then is not None:
                await then(conn)
    return job
