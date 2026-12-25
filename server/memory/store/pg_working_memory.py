"""Working-memory blocks under the Postgres authority: one row of `loom.working_memory` per
live block, written in one transaction and read by key (schemas/pg_migrations/
083_working_memory.sql). A delete removes the row. ClickHouse holds none of these writes.

A block has one row across its namespace and the namespace's derived shadow, where a block
whose label names a namespace is stored (docs/architecture/labels.md, "Working memory").
A write takes the refusal locks of both names and of the block's user
(`refusals.lock_postgres`, so an erasure running a page refuses it at once), then holds the
block's row under its namespace locked from its read to its commit: concurrent writes to
one block, under either name, each build on the last. A missing block is first inserted
there as a placeholder (`_PLACEHOLDER_VERSION`), so two first writes find one row to lock,
and a write queued behind a delete inserts it again. The placeholder never commits: the
write replaces it, deletes it, or rolls back with it.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence
from typing import Any, Final, NamedTuple

from server.core import label_scope, naming, pg
from server.core.datetimes import as_aware_utc, to_naive_utc_second
from server.core.errors import ValidationError
from server.core.set_ids import pg_int64, u64
from server.identity.domain.read_scope import ReadFilters, pg_scope_and
from server.memory.store import label_sets_pg, refusals

IDENTITY = ("org", "namespace", "agent", "user_id", "session_id", "run_id")
KEY = (*IDENTITY, "block_key")
LABEL_COLUMNS = ("input_namespaces", "label_set_id", "reach_removed", "derived_from_run")
COLUMNS = (*KEY, "content", "char_limit", "created_at", "updated_at", "version", *LABEL_COLUMNS)

# The version of the placeholder a write inserts for a missing block, which no committed row
# holds: a copied block is stored at version 1 at least.
_PLACEHOLDER_VERSION: Final = 0

# What a read takes for `label_scope.admits` and the run's record: a block's namespace and
# its label columns.
_LABEL: Final = "namespace, label_set_id, reach_removed"

# The block's identity under the names `$2` holds: its namespace, its shadow, or both.
_IDENTITY_WHERE = " AND ".join(
    "namespace = ANY($2::text[])" if c == "namespace" else f"{c} = ${i}"
    for i, c in enumerate(IDENTITY, start=1)
)
_NAMES_WHERE = f"{_IDENTITY_WHERE} AND block_key = $7"
# A missing block inserted as a placeholder, or the stored one locked, in one statement:
# `WHERE false` updates nothing but locks the conflicting row, and a row deleted while the
# statement waited for it sends the statement back to the insert. The placeholder's
# char_limit of 1 only passes the table's CHECK.
_LOCK = (
    f"INSERT INTO loom.working_memory ({', '.join(KEY)}, content, char_limit, created_at, "
    f"updated_at, version) VALUES ($1, $2, $3, $4, $5, $6, $7, '', 1, now(), now(), "
    f"{_PLACEHOLDER_VERSION}) "
    f"ON CONFLICT ({', '.join(KEY)}) DO UPDATE SET version = EXCLUDED.version WHERE false"
)
_HEADS = (
    "SELECT namespace, content, char_limit, version, created_at, "
    f"{', '.join(LABEL_COLUMNS)} FROM loom.working_memory WHERE {_NAMES_WHERE} FOR UPDATE"
)
_CHANGED = ("content", "char_limit", "created_at", "updated_at", "version", *LABEL_COLUMNS)
# The block's row under one name, its first-write time kept ($10 null for a new block).
_PUT = (
    f"INSERT INTO loom.working_memory ({', '.join(KEY)}, {', '.join(_CHANGED)}) VALUES ($1, "
    "$2, $3, $4, $5, $6, $7, $8, $9, coalesce($10, now()), now(), $11, $12, $13, $14, $15) "
    f"ON CONFLICT ({', '.join(KEY)}) DO UPDATE SET "
    + ", ".join(f"{c} = EXCLUDED.{c}" for c in _CHANGED)
)
_DELETE = f"DELETE FROM loom.working_memory WHERE {_NAMES_WHERE}"


class Decided(NamedTuple):
    """A write's decision over the block's rows: `row`, stored under the name its
    `namespace` holds (None: the block deleted under both names), after its label set
    when `new_set` (a set the label state may lack, stored in the row's transaction so
    the two commit together, with the item set it carries and that set's size, `items`),
    and `out`, what `write` returns."""

    row: dict[str, Any] | None
    out: Any = None
    new_set: bool = False
    items: tuple[int, int] = (0, 0)


# A write's decision from the block's committed rows under its namespace and its shadow
# (none for a missing block). Raising writes nothing.
Decide = Callable[[list[dict[str, Any]]], Decided]


def unstorable_key(identity: Mapping[str, Any], block_key: str) -> bool:
    """Whether Postgres cannot store or index the block's key: a NUL or a lone surrogate in
    one of its columns, or a key over `pg.KEY_MAX_BYTES` under its namespace's shadow, the
    longer of the block's two names. No row holds such a key."""
    key = _key(identity, block_key)
    key[1] = naming.shadow_of(naming.target_of(key[1]))
    return pg.unstorable_key(key)


def _key(identity: Mapping[str, Any], block_key: str) -> list[str]:
    return [str(identity[c]) for c in IDENTITY] + [block_key]


def _identity_args(identity: Mapping[str, Any], names: Sequence[str]) -> list[Any]:
    """`_IDENTITY_WHERE`'s values: the block's identity with `names` for its namespace."""
    return [list(names) if c == "namespace" else str(identity[c]) for c in IDENTITY]


def _pair(identity: Mapping[str, Any]) -> list[str]:
    """The block's namespace and the namespace's derived shadow."""
    namespace = str(identity["namespace"])
    return [namespace, naming.shadow_of(namespace)]


def _read(row: Mapping[str, Any]) -> dict[str, Any]:
    """A read row with its label set id unsigned, as ClickHouse and the label state hold
    it (`set_ids.u64`)."""
    out = dict(row)
    if "label_set_id" in out:
        out["label_set_id"] = u64(int(out["label_set_id"] or 0))
    return out


async def write(
    identity: Mapping[str, Any], block_key: str, decide: Decide, *, actor: str = ""
) -> Any:
    """Write the block in one transaction from its committed rows under both names:
    `decide(rows)`, then its row stored under its name and the block deleted under the
    other, or with no row the block deleted under both. Returns the decision's `out`. A
    write whose commit's answer was lost raises `pg.PostgresUnavailableError` with
    `outcome_unknown`; every other failure wrote nothing. The content is checked for what
    Postgres cannot store before the row."""
    key = _key(identity, block_key)
    names = _pair(identity)
    async with pg.transaction() as conn:
        await refusals.lock_postgres(conn, [{**identity, "namespace": n} for n in names])
        await conn.execute(_LOCK, *key)
        stored = await conn.fetch(_HEADS, *_identity_args(identity, names), block_key)
        rows = [_read(r) for r in stored if r["version"] != _PLACEHOLDER_VERSION]
        decided = decide(rows)
        row = decided.row
        if row is None:
            await conn.execute(_DELETE, *_identity_args(identity, names), block_key)
            return decided.out
        if pg.unstorable(row["content"]):
            raise ValidationError(
                "content holds a NUL character or a lone surrogate, which Postgres cannot store"
            )
        home = str(row["namespace"])
        if decided.new_set:
            await label_sets_pg.insert_set(
                str(identity["org"]),
                home,
                int(row["label_set_id"]),
                row["input_namespaces"],
                actor=actor,
                item_set_id=decided.items[0],
                item_count=decided.items[1],
                conn=conn,
            )
        await conn.execute(_PUT, *_put_args(identity, block_key, row))
        # The placeholder or a row under the other name: the block keeps one row.
        others = [n for n in names if n != home]
        if home != names[0] or any(r["namespace"] in others for r in rows):
            await conn.execute(_DELETE, *_identity_args(identity, others), block_key)
    return decided.out


def _put_args(identity: Mapping[str, Any], block_key: str, row: Mapping[str, Any]) -> list[Any]:
    key = _key(identity, block_key)
    key[1] = str(row["namespace"])
    created = row.get("created_at")
    return [
        *key,
        row["content"],
        int(row["char_limit"]),
        None if created is None else as_aware_utc(created),
        int(row["version"]),
        list(row["input_namespaces"]),
        pg_int64(int(row["label_set_id"])),
        list(row["reach_removed"]),
        str(row["derived_from_run"]),
    ]


async def heads(identity: Mapping[str, Any], block_key: str) -> list[dict[str, Any]]:
    """The block's rows under its namespace and the namespace's derived shadow, with their
    label columns, for the request's label scope to split (`labels.pair_of`); none for a
    missing block or a key no row can hold."""
    if unstorable_key(identity, block_key):
        return []
    rows = await pg.fetch(
        f"SELECT block_key, content, char_limit, version, created_at, updated_at, {_LABEL} "
        f"FROM loom.working_memory WHERE {_NAMES_WHERE}",
        *_identity_args(identity, _pair(identity)),
        block_key,
    )
    return [_block(r) for r in rows]


def _newest(rows: Sequence[dict[str, Any]], scope: label_scope.LabelScope) -> list[dict[str, Any]]:
    """The rows `scope` admits, one per block: the newest version of each, in the order
    `rows` came. Both names hold a row of one block only past a write of a build that knows
    no shadow."""
    admitted = [r for r in rows if label_scope.admits(r, scope)]
    newest: dict[tuple[Any, ...], dict[str, Any]] = {}
    for row in admitted:
        held = newest.setdefault(_block_id(row), row)
        if int(row["version"]) > int(held["version"]):
            newest[_block_id(row)] = row
    return [r for r in admitted if newest[_block_id(r)] is r]


def _block_id(row: Mapping[str, Any]) -> tuple[Any, ...]:
    """A read row's block, whichever name holds it."""
    return tuple(row.get(c) for c in (*IDENTITY[2:], "block_key"))


async def _admitted(org: str, namespace: str, rows: Sequence[Any]) -> list[dict[str, Any]]:
    """The blocks of `rows`, read in `namespace` and its shadow, that the request's label
    scope admits, the newest per block. A block it leaves out reads as missing, and takes
    a place of the read's limit."""
    scope = await label_scope.scope(org, [namespace])
    return _newest([_block(r) for r in rows], scope)


def _block(row: Mapping[str, Any]) -> dict[str, Any]:
    """A read row as the ClickHouse read returns it: times as naive UTC to the second, and
    the label set id unsigned."""
    out = _read(row)
    for c in ("created_at", "updated_at"):
        if out.get(c) is not None:
            out[c] = to_naive_utc_second(out[c])
    return out


async def blocks(
    identity: Mapping[str, Any], block_keys: Sequence[str], limit: int
) -> list[dict[str, Any]]:
    """The identity's blocks under its namespace and the namespace's shadow, in `block_key`
    order, only `block_keys` when given, those the request's label scope admits."""
    if unstorable_key(identity, ""):
        return []
    args = _identity_args(identity, _pair(identity))
    where = _IDENTITY_WHERE
    if block_keys:
        args.append([k for k in block_keys if not pg.unstorable(k)])
        where += f" AND block_key = ANY(${len(args)}::text[])"
    args.append(limit)
    rows = await pg.fetch(
        f"SELECT block_key, content, char_limit, version, updated_at, {_LABEL} "
        f"FROM loom.working_memory WHERE {where} ORDER BY block_key LIMIT ${len(args)}",
        *args,
    )
    return await _admitted(str(identity["org"]), str(identity["namespace"]), rows)


async def _newest_blocks(
    where: str, args: list[Any], scope: ReadFilters, limit: int, *, org: str, namespace: str
) -> list[dict[str, Any]]:
    """Blocks matching `where` (`$2` binds the namespace and its shadow), newest first,
    inside the read scope `scope`, those the request's label scope of `namespace` admits."""
    where += pg_scope_and(scope, args)
    if pg.unstorable(args):
        return []  # no row holds what Postgres cannot store
    args.append(limit)
    rows = await pg.fetch(
        "SELECT agent, user_id, session_id, run_id, block_key, content, version, updated_at, "
        f"{_LABEL} FROM loom.working_memory WHERE {where} "
        f"ORDER BY updated_at DESC, block_key LIMIT ${len(args)}",
        *args,
    )
    return await _admitted(org, namespace, rows)


async def run_blocks(
    org: str, namespace: str, run_id: str, *, scope: ReadFilters, limit: int
) -> list[dict[str, Any]]:
    """The run's blocks (`working_memory_by_run`), newest first."""
    where = "org = $1 AND namespace = ANY($2::text[]) AND run_id = $3 AND run_id <> '-'"
    args: list[Any] = [org, _pair({"namespace": namespace}), run_id]
    return await _newest_blocks(where, args, scope, limit, org=org, namespace=namespace)


async def session_blocks(
    org: str,
    namespace: str,
    session_id: str,
    *,
    agent: str,
    user_id: str,
    scope: ReadFilters,
    limit: int,
) -> list[dict[str, Any]]:
    """The session's blocks written without a run (`working_memory_by_session`), newest
    first, of the user and the agent when named ('' names neither)."""
    where = "org = $1 AND namespace = ANY($2::text[]) AND session_id = $3 AND run_id = '-'"
    args: list[Any] = [org, _pair({"namespace": namespace}), session_id]
    if user_id:
        args.append(user_id)
        where += f" AND user_id = ${len(args)}"
    if agent:
        args.append(agent)
        where += f" AND agent = ${len(args)}"
    return await _newest_blocks(where, args, scope, limit, org=org, namespace=namespace)


async def copy(conn: Any, rows: Sequence[Mapping[str, Any]]) -> int:
    """Insert copied rows, each kept as it is if its block is already stored; the rows
    inserted. Every key and text is storable, the times naive UTC, and each row carries
    its label columns (a set id unsigned). A row's arrays travel as JSON text, since
    `unnest` takes no array of arrays of differing lengths."""
    if not rows:
        return 0
    columns = [[r[c] for r in rows] for c in KEY + ("content",)]
    status = await conn.execute(
        f"INSERT INTO loom.working_memory ({', '.join(COLUMNS)}) "
        "SELECT r.org, r.namespace, r.agent, r.user_id, r.session_id, r.run_id, r.block_key, "
        "r.content, r.char_limit, r.created_at, r.updated_at, r.version, "
        "ARRAY(SELECT jsonb_array_elements_text(r.inputs::jsonb)), r.set_id, "
        "ARRAY(SELECT jsonb_array_elements_text(r.removed::jsonb)), r.run "
        "FROM unnest($1::text[], $2::text[], $3::text[], $4::text[], $5::text[], $6::text[], "
        "$7::text[], $8::text[], $9::int[], $10::timestamptz[], $11::timestamptz[], "
        "$12::bigint[], $13::text[], $14::bigint[], $15::text[], $16::text[]) AS r(org, "
        "namespace, agent, user_id, session_id, run_id, block_key, content, char_limit, "
        "created_at, updated_at, version, inputs, set_id, removed, run) ON CONFLICT DO NOTHING",
        *columns,
        [int(r["char_limit"]) for r in rows],
        [as_aware_utc(r["created_at"]) for r in rows],
        [as_aware_utc(r["updated_at"]) for r in rows],
        [int(r["version"]) for r in rows],
        [json.dumps(list(r.get("input_namespaces") or ())) for r in rows],
        [pg_int64(int(r.get("label_set_id") or 0)) for r in rows],
        [json.dumps(list(r.get("reach_removed") or ())) for r in rows],
        [str(r.get("derived_from_run") or "") for r in rows],
    )
    return int(status.split()[-1])
