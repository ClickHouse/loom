"""Under the Postgres authority, the first boot's copy of the record heads from their
ClickHouse projection, the reconcile of the two after a restore and the one-time relabel
of the heads (`server/memory/app/records_boot.py` runs all three): the projection's pages
and reads, and the Postgres statements. The heads and their write path are
`pg_records`'s."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any, Final
from uuid import UUID

from server.core import jobs, pg
from server.core.datetimes import as_aware_utc
from server.core.repo_base import _CHClient, _default_client
from server.memory.store import pg_records
from server.memory.store.pg_records import (
    _FIELD,
    _INSERT_HEAD,
    _PUBLISHED,
    _SELECT_FIELD,
    _SELECT_HEAD,
    _WRITER_LABEL,
    _close_label,
    _field,
    _field_values,
    _head_values,
    _label_value,
    _record,
    _writer_label,
)
from server.memory.store.rows import next_version

# ------------------------------------------------- the projection's pages and reads

# The columns a copied head holds, as loom.memory_records holds them, and its label
# columns, which a version closed from the row carries. record_id,
# schema_id and memory_id stay UUID columns: an alias toString(record_id) AS record_id
# would shadow the column in the WHERE.
_COPIED_RECORD = (
    "record_id, org, namespace, schema_id, schema_name, memory_key, memory_id, "
    "identity_agent, user_id, session_id, record_json, status, valid_at, valid_to, version, "
    "created_at, updated_at, tombstoned_at, source_class, input_namespaces, label_set_id, "
    "reach_removed, derived_from_run"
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
    memory_key), each head's newest version first (`pg_records.head_key`: a writer's, for a
    schema of `pg_records.PER_WRITER`), and the page's last key, None once the table has
    ended."""
    rows, last = await _copy_page(
        "loom.memory_records",
        _RECORD_KEY,
        after,
        limit,
        keyed=_KEYED_ACTIVE,
        rows_sql=f"SELECT {_COPIED_RECORD} FROM loom.memory_records FINAL",
        ch=ch or _default_client(),
    )
    rows.sort(key=lambda r: (r["org"], r["namespace"], *pg_records.head_key(r), -int(r["version"])))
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


async def projection_keys_since(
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


# The rows of one namespace's (schema_name, memory_key) pairs (`_keys_params`).
_OF_KEYS = (
    "WHERE org = {org:String} AND namespace = {ns:String} "
    "AND (schema_name, memory_key) IN {keys:Array(Tuple(String, String))}"
)


def _keys_params(org: str, namespace: str, keys: Sequence[tuple[str, str]]) -> dict[str, Any]:
    return {"org": org, "ns": namespace, "keys": [tuple(k) for k in keys]}


async def active_of_keys(
    org: str, namespace: str, keys: Sequence[tuple[str, str]], *, ch: _CHClient | None = None
) -> list[dict[str, Any]]:
    """The active records the projection holds at the (schema_name, memory_key) pairs."""
    return await (ch or _default_client()).query_all(
        f"SELECT {_COPIED_RECORD} FROM loom.memory_records FINAL {_OF_KEYS} AND {_KEYED_ACTIVE}",
        params=_keys_params(org, namespace, keys),
    )


async def projection_of_keys(
    org: str, namespace: str, keys: Sequence[tuple[str, str]], *, ch: _CHClient | None = None
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """The active records the projection holds at the (schema_name, memory_key) pairs
    (`active_of_keys`), and the newest version it holds of each record of the keys, by
    record id."""
    ch = ch or _default_client()
    active = await active_of_keys(org, namespace, keys, ch=ch)
    newest = await ch.query_all(
        "SELECT toString(record_id) AS rid, max(version) AS newest FROM loom.memory_records "
        f"{_OF_KEYS} GROUP BY record_id",
        params=_keys_params(org, namespace, keys),
    )
    return active, {str(r["rid"]): int(r["newest"]) for r in newest}


# ------------------------------------------------- the Postgres side

# The text of a `memory_records` row a head holds as it is: its key and identity, and its
# JSON, which a record write builds as ASCII.
_HEAD_TEXT = (
    "org",
    "namespace",
    "schema_name",
    "memory_key",
    "identity_agent",
    "user_id",
    "session_id",
    "record_json",
)
# A field row's text a head holds as it is; `value_string` is held as JSON text.
_FIELD_TEXT = ("field_name", "field_type", "value_state")

_COPY_FIELDS = (
    f"INSERT INTO loom.record_fields ({', '.join(_FIELD)}) "
    f"SELECT {', '.join(f'f.{c}' for c in _FIELD)} FROM unnest($1::text[], $2::text[], "
    "$3::uuid[], $4::text[], $5::text[], $6::text[], $7::float8[], $8::bool[], $9::text[], "
    f"$10::uuid[]) AS f({', '.join(_FIELD)}) "
    "JOIN loom.records r ON r.org = f.org AND r.namespace = f.namespace "
    "AND r.record_id = f.record_id ON CONFLICT DO NOTHING"
)


def storable_head(record: Mapping[str, Any]) -> bool:
    """Whether Postgres can hold `record`, a `memory_records` row, as a head."""
    return not pg.unstorable([record[c] for c in _HEAD_TEXT])


def storable_field(row: Mapping[str, Any]) -> bool:
    """Whether Postgres can hold `row`, a `memory_record_fields` row, as a head's field
    row: its value is held as JSON text."""
    return not pg.unstorable([row[c] for c in ("org", "namespace", *_FIELD_TEXT)])


async def copy_heads(
    conn: Any, heads: Sequence[Mapping[str, Any]], closed: Sequence[Mapping[str, Any]]
) -> int:
    """One page of the boot's copy of the active keyed records: each of `heads` inserted
    with the label its ClickHouse row carries, which it was published with, a head
    Postgres already holds left as it is, and the `closed` versions of the other active
    records of their heads, each with its own label, in ready `record.publish` jobs, one
    for each (org, namespace), since a job is an org's. The heads written."""
    if heads:
        await conn.executemany(
            _INSERT_HEAD + " ON CONFLICT DO NOTHING", [_head_values(h, h) for h in heads]
        )
    groups: dict[tuple[str, str], list[Mapping[str, Any]]] = {}
    for row in closed:
        groups.setdefault((row["org"], row["namespace"]), []).append(row)
    for (org, namespace), rows in sorted(groups.items()):
        bare, labels = pg_records.labels_beside(rows)
        payload = pg_records.encode_payload(bare, labels=labels)
        await jobs.enqueue(org, pg_records.KIND, payload, namespace=namespace, conn=conn)
    return len(heads)


async def copy_fields(conn: Any, rows: Sequence[Mapping[str, Any]]) -> int:
    """One page of the boot's copy of the field rows: those of a record a head holds, each
    inserted once. The rows written."""
    if not rows:
        return 0
    values = [_field_values(r) for r in rows]
    status = await conn.execute(_COPY_FIELDS, *(list(col) for col in zip(*values, strict=True)))
    return int(status.rsplit(" ", 1)[-1])


async def head_keys_since(after: datetime) -> list[tuple[str, str, str, str]]:
    """(org, namespace, schema_name, memory_key) of each key a head of was written at or
    after `after`: a scan of the table, which `loom reconcile` runs once."""
    rows = await pg.fetch(
        "SELECT DISTINCT org, namespace, schema_name, memory_key FROM loom.records "
        "WHERE updated_at >= $1",
        as_aware_utc(after),
    )
    return [(r["org"], r["namespace"], r["schema_name"], r["memory_key"]) for r in rows]


# The cursor before every head of `heads_page`: no record id is the nil UUID.
HEADS_START: Final = ("", "", str(UUID(int=0)))
# Heads per page of the one-time relabel (`records_boot.relabel_page`), whose statements
# the `record_relabel` worker's room for a page counts (`_PAGE_ROOM_S`).
RELABEL_PAGE = 1000  # not a setting: a one-time walk's page


async def heads_page(
    after: Sequence[str], limit: int = RELABEL_PAGE, *, org: str | None = None
) -> list[dict[str, Any]]:
    """The next `limit` heads past `after` (org, namespace, record id) in that order, which
    the unique key `records_id` reads in, of `org` alone when it is given (a range of the
    key that ends at the org's last head): each with its org, namespace, record id, schema
    name and key, and whether it stores no published label (`published_unstored`), as a
    build before that column left it."""
    of_org = "" if org is None else "AND org = $5 "
    rows = await pg.fetch(
        "SELECT org, namespace, record_id::text AS record_id, schema_name, memory_key, "
        f"{_PUBLISHED} IS NULL AS published_unstored "
        f"FROM loom.records WHERE (org, namespace, record_id) > ($1, $2, $3::uuid) {of_org}"
        "ORDER BY org, namespace, record_id LIMIT $4",
        *after,
        int(limit),
        *(() if org is None else (org,)),
    )
    return [dict(r) for r in rows]


async def orgs_with_heads(orgs: Sequence[str]) -> set[str]:
    """Of `orgs`, those that hold a head: one descent of `records_id` each."""
    rows = await pg.fetch(
        "SELECT o AS org FROM unnest($1::text[]) AS o "
        "WHERE EXISTS (SELECT 1 FROM loom.records r WHERE r.org = o)",
        list(orgs),
    )
    return {r["org"] for r in rows}


async def clock() -> datetime:
    """Postgres's clock, which stamps a job's `created_at`."""
    value: datetime = await pg.fetchval("SELECT clock_timestamp()")
    return value


async def heads_of_keys(
    org: str, namespace: str, keys: Sequence[tuple[str, str]], *, conn: Any = None
) -> dict[tuple[str, ...], pg_records.Prior]:
    """The heads of the (schema_name, memory_key) pairs, with their field rows, their
    writers' labels (`pg_records._WRITER_LABEL`) and the labels their closes carry
    (`pg_records._close_label`), by `pg_records.head_key`; read in `conn` when given."""
    fetch = pg.fetch if conn is None else conn.fetch
    rows = await fetch(
        f"SELECT {_SELECT_HEAD}, {_PUBLISHED}, w.* FROM loom.records r {_WRITER_LABEL} "
        "WHERE org = $1 AND namespace = $2 "
        "AND (schema_name, memory_key) IN (SELECT * FROM unnest($3::text[], $4::text[]))",
        org,
        namespace,
        [s for s, _ in keys],
        [k for _, k in keys],
    )
    fields: dict[str, list[dict[str, Any]]] = {}
    if rows:
        found = await fetch(
            f"SELECT record_id::text AS rid, {_SELECT_FIELD} FROM loom.record_fields "
            "WHERE org = $1 AND namespace = $2 AND record_id = ANY($3::uuid[]) "
            "ORDER BY field_name",
            org,
            namespace,
            [UUID(r["record_id"]) for r in rows],
        )
        for f in found:
            fields.setdefault(f["rid"], []).append(_field({k: f[k] for k in _FIELD[2:]}))
    return {
        pg_records.head_key(r): pg_records.Prior(
            _record(r), fields.get(r["record_id"], []), _writer_label(r), _close_label(r)
        )
        for r in rows
    }


# The relabel's store of the label a head's version was published with, on each head of
# one namespace ($1, $2) still at the version read and storing none.
_STORE_PUBLISHED = (
    f"UPDATE loom.records r SET {_PUBLISHED} = s.label "
    "FROM unnest($3::uuid[], $4::bigint[], $5::jsonb[]) AS s(record_id, version, label) "
    "WHERE r.org = $1 AND r.namespace = $2 AND r.record_id = s.record_id "
    f"AND r.version = s.version AND r.{_PUBLISHED} IS NULL"
)


async def store_published(
    org: str, namespace: str, heads: Sequence[tuple[pg_records.Prior, Mapping[str, Any]]]
) -> int:
    """The relabel's store of the label of one namespace's heads that store none, each
    with the projection's active row of it at its version: in one transaction under the
    keys' record locks, one statement stores on each head that row's label columns, which
    its version was published with, while the head is still that version and stores none,
    as the first boot's copy stores those of the row it copies. Nothing is sent: the
    projection carries that label already. Returns the heads stored on."""
    if not heads:
        return 0
    async with pg.transaction() as conn:
        await pg_records.lock_keys(conn, org, namespace, [_key_of(p.record) for p, _ in heads])
        status = await conn.execute(
            _STORE_PUBLISHED,
            org,
            namespace,
            [UUID(p.record["record_id"]) for p, _ in heads],
            [p.record["version"] for p, _ in heads],
            [_label_value(row) for _, row in heads],
        )
    return int(status.rsplit(" ", 1)[-1])


async def republish(
    org: str,
    namespace: str,
    heads: Sequence[tuple[pg_records.Prior, int]],
    closed: Sequence[tuple[Mapping[str, Any], str | None]],
    relabelled: Sequence[pg_records.Prior] = (),
) -> tuple[int, int]:
    """The reconcile's repair of one namespace, in one transaction under the keys' record
    locks, its rows in a ready `record.publish` job. Each of `heads` (with the newest
    version the projection holds of it) is raised above that version and sent again with
    its field rows and its writer's label as the key's head holds them now, unless a write
    replaced it since. Each of `relabelled` is sent again at its version with its field
    rows and its writer's label as the key's head holds them now, unless a write replaced
    it since: both record tables keep the last row inserted of a version under FINAL. A
    head sent again stores that label as the one it was published with
    (`pg_records._close_label`). Each `closed` version is sent with its own label unless
    its key's head changed since the repair read it (it comes with that head's record id,
    None for none). Returns the heads sent and the records closed."""
    reread = [
        *(_key_of(r) for r, _ in closed),
        *(_key_of(p.record) for p in relabelled),
        *(_key_of(p.record) for p, _ in heads),
    ]
    records: list[dict[str, Any]] = []
    fields: list[dict[str, Any]] = []
    labels: dict[str, Mapping[str, Any] | None] = {}
    async with pg.transaction() as conn:
        await pg_records.lock_keys(conn, org, namespace, reread)
        now = await heads_of_keys(org, namespace, reread, conn=conn)
        ids = {key: head.record["record_id"] for key, head in now.items()}
        bare, own = pg_records.labels_beside(
            [r for r, seen in closed if ids.get(pg_records.head_key(r)) == seen]
        )
        records += bare
        labels.update(own)
        shut = len(records)
        for prior in relabelled:
            held = now.get(pg_records.head_key(prior.record))
            read = (prior.record["record_id"], prior.record["version"])
            if held is not None and (held.record["record_id"], held.record["version"]) == read:
                await _send(conn, held, held.record["version"], records, fields, labels)
        for prior, above in heads:
            held = now.get(pg_records.head_key(prior.record))
            if held is None or held.record["record_id"] != prior.record["record_id"]:
                continue  # replaced since the read: its writer's job carries it
            version = max(next_version(), above + 1)
            await _send(conn, held, version, records, fields, labels)
        if records:
            payload = pg_records.encode_payload(records, fields, labels=labels)
            await jobs.enqueue(org, pg_records.KIND, payload, namespace=namespace, conn=conn)
    return len(records) - shut, shut


async def _send(
    conn: Any,
    head: pg_records.Prior,
    version: int,
    records: list[dict[str, Any]],
    fields: list[dict[str, Any]],
    labels: dict[str, Mapping[str, Any] | None],
) -> None:
    """`head` at `version`, with its field rows and its writer's label, added to the
    rows of a `record.publish` job, and the head stored at that version with that label
    as the one it was published with, in `conn`."""
    await conn.execute(
        f"UPDATE loom.records SET version = $4, {_PUBLISHED} = $5 "
        "WHERE org = $1 AND namespace = $2 AND record_id = $3::uuid",
        head.record["org"],
        head.record["namespace"],
        head.record["record_id"],
        version,
        _label_value(head.label),
    )
    record = {**head.record, "version": version}
    records.append(record)
    labels[str(record["record_id"])] = head.label
    fields.extend(
        {
            **f,
            "org": record["org"],
            "namespace": record["namespace"],
            "schema_name": record["schema_name"],
            "record_id": record["record_id"],
            "version": version,
            "created_at": record["created_at"],
            "tombstoned_at": None,
        }
        for f in head.fields
    )


def _key_of(record: Mapping[str, Any]) -> tuple[str, str]:
    return str(record["schema_name"]), str(record["memory_key"])
