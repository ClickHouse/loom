"""Working-memory blocks under the Postgres authority: one row of `loom.working_memory` per
live block, written in one transaction and read by key (schemas/pg_migrations/
083_working_memory.sql). A delete removes the row. ClickHouse holds none of these writes.

A block has one row across its namespace and the namespace's derived shadow, where a block
whose label names a namespace is stored (docs/architecture/labels.md, "Working memory"),
but a person's kept block, which stands in the shadow beside the shared one under the
namespace: a write or a delete spares the row its decision names (`Decided.spared`).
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

from server.core import governance_journal, label_scope, naming, pg
from server.core.datetimes import as_aware_utc, to_naive_utc_second
from server.core.errors import ValidationError
from server.core.set_ids import pg_int64, u64
from server.identity.domain.read_scope import ReadFilters, pg_scope_and
from server.memory.store import label_sets_pg, refusals

IDENTITY = ("org", "namespace", "agent", "user_id", "session_id", "run_id")
KEY = (*IDENTITY, "block_key")
# The identity's columns after its org and namespace: whose block it is, under either name.
_OWNER = IDENTITY[2:]
# A block's label columns, which a write stores and the first boot copies from ClickHouse.
LABEL_COLUMNS = tuple(label_scope.HEAD_COLUMNS)
COLUMNS = (*KEY, "content", "char_limit", "created_at", "updated_at", "version", *LABEL_COLUMNS)

# The version of the placeholder a write inserts for a missing block, which no committed row
# holds: a copied block is stored at version 1 at least.
_PLACEHOLDER_VERSION: Final = 0

# What a read takes for the label scope and the run's record: a block's namespace and its
# label columns.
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


class Decided[T](NamedTuple):
    """A write's decision over the block's rows: `row`, stored under the name its
    `namespace` holds (None: the block deleted), after its label set when `new_set` (a set
    the label state may lack, stored in the row's transaction so the two commit together,
    with the item set it carries and that set's size, `items`), and `out`, what else its
    caller takes from it. `spared` names the block's names whose committed row stays as it
    was: a person's kept row beside the shared one, or the shared one beside a kept row;
    the block's row under every other name than `row`'s is deleted. `write` sets
    `set_stored`: whether it stored that set or made it live again."""

    row: dict[str, Any] | None
    out: T
    new_set: bool = False
    items: tuple[int, int] = (0, 0)
    set_stored: bool = False
    spared: tuple[str, ...] = ()


# A write's decision from the block's committed rows under its namespace and its shadow
# (none for a missing block). Raising writes nothing.
type Decide[T] = Callable[[list[dict[str, Any]]], Decided[T]]


def unstorable_key(identity: Mapping[str, Any], block_key: str) -> bool:
    """Whether Postgres cannot store or index the block's key under the namespace
    `identity` names: a NUL or a lone surrogate in one of its columns, or a key over
    `pg.KEY_MAX_BYTES`. No row holds such a key."""
    return pg.unstorable_key(_key(identity, block_key))


def refuse_unstorable_content(content: str) -> None:
    """ValidationError (422) for block content Postgres cannot store. `write` makes the
    check before its row; a write that stores elsewhere before its row makes it there."""
    if pg.unstorable(content):
        raise ValidationError(
            "content holds a NUL character or a lone surrogate, which Postgres cannot store"
        )


def _key(identity: Mapping[str, Any], block_key: str) -> list[str]:
    return [str(identity[c]) for c in IDENTITY] + [block_key]


def _identity_args(identity: Mapping[str, Any], names: Sequence[str]) -> list[Any]:
    """`_IDENTITY_WHERE`'s values: the block's identity with `names` for its namespace."""
    return [list(names) if c == "namespace" else str(identity[c]) for c in IDENTITY]


def _names(identity: Mapping[str, Any]) -> list[str]:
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


async def write[T](
    identity: Mapping[str, Any],
    block_key: str,
    decide: Decide[T],
    *,
    actor: str = "",
    held: bool = True,
) -> Decided[T]:
    """Write the block in one transaction from its committed rows under both names:
    `decide(rows)`, then its row stored under its name and the block deleted under the
    other, or with no row the block deleted under both, but under a name the decision
    spares (`Decided.spared`). Returns the decision. A write whose commit's answer was
    lost raises `pg.PostgresUnavailableError` with `outcome_unknown`; every other failure
    wrote nothing. The content is checked for what Postgres cannot store before the
    row. With `held` (all but a delete, which writes no text) an unfinished erasure that
    may reach the block refuses it (`refusals.hold_stored`)."""
    key = _key(identity, block_key)
    names = _names(identity)
    async with pg.transaction() as conn:
        await refusals.lock_postgres(conn, [{**identity, "namespace": n} for n in names])
        # After the refusal locks, which an erasure page takes alone, so a write this read
        # lets through commits before the page deletes.
        if held:
            await refusals.hold_stored(
                str(identity["org"]),
                str(identity["namespace"]),
                what="A working-memory write",
                conn=conn,
            )
        await conn.execute(_LOCK, *key)
        stored = await conn.fetch(_HEADS, *_identity_args(identity, names), block_key)
        rows = [_read(r) for r in stored if r["version"] != _PLACEHOLDER_VERSION]
        decided = decide(rows)
        row = decided.row
        if row is None:
            # A spared name holds a committed row, so the placeholder is never under it.
            gone = [n for n in names if n not in decided.spared]
            await conn.execute(_DELETE, *_identity_args(identity, gone), block_key)
            return decided
        refuse_unstorable_content(row["content"])
        home = str(row["namespace"])
        if unstorable_key({**identity, "namespace": home}, block_key):
            # The caller checked the key under the namespace: this is the shadow's, longer.
            raise ValidationError(
                "the block's key under its namespace's derived shadow is longer than Postgres "
                "can index"
            )
        if decided.new_set:
            stored_set = await label_sets_pg.insert_set(
                str(identity["org"]),
                home,
                int(row["label_set_id"]),
                row["input_namespaces"],
                actor=actor,
                item_set_id=decided.items[0],
                item_count=decided.items[1],
                conn=conn,
            )
            decided = decided._replace(set_stored=stored_set)
        await conn.execute(_PUT, *_put_args(identity, block_key, row))
        # The placeholder or a row under the other name: the block keeps one row, but where
        # the decision spares one, which holds a committed row and so no placeholder.
        others = [n for n in names if n != home and n not in decided.spared]
        if others and (home != names[0] or any(r["namespace"] in others for r in rows)):
            await _drop_other(conn, identity, others, block_key)
    return decided


async def _drop_other(
    conn: Any, identity: Mapping[str, Any], others: Sequence[str], block_key: str
) -> None:
    """Delete the block's row under the name its write did not store it under: the
    placeholder, or the head the new row serves in place of, a head hidden from the
    writer included."""
    with governance_journal.not_journalled("working_memory.write"):
        await conn.execute(_DELETE, *_identity_args(identity, others), block_key)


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
    label columns and entries, for the request's label scope to split
    (`labels.pair_versions`, whose kept side is served to the person its entries name); none
    for a missing block or a key no row can hold."""
    if unstorable_key(identity, block_key):
        return []
    rows = await pg.fetch(
        "SELECT block_key, content, char_limit, version, created_at, updated_at, "
        f"input_namespaces, {_LABEL} "
        f"FROM loom.working_memory WHERE {_NAMES_WHERE}",
        *_identity_args(identity, _names(identity)),
        block_key,
    )
    return [_block(r) for r in rows]


def _block(row: Mapping[str, Any]) -> dict[str, Any]:
    """A read row as the ClickHouse read returns it: times as naive UTC to the second, and
    the label set id unsigned."""
    out = _read(row)
    for c in ("created_at", "updated_at"):
        if out.get(c) is not None:
            out[c] = to_naive_utc_second(out[c])
    return out


async def _label_scoped(where: str, args: list[Any], *, org: str, namespace: str) -> str:
    """`where` with the request's label scope of `namespace` (`label_scope.where_pg`, over
    the table's own label columns), which names the namespace and the shadow sets it reads:
    a read resolves each block over the rows it admits, so a hidden row takes no place of
    the read's limit."""
    return where + " AND " + await label_scope.where_pg(args, org=org, targets=[namespace], row="")


async def blocks(
    identity: Mapping[str, Any], block_keys: Sequence[str], limit: int
) -> list[dict[str, Any]]:
    """The identity's blocks in `block_key` order, only `block_keys` when given: per block
    the newest row the request's label scope admits under the namespace or its shadow."""
    if unstorable_key(identity, ""):
        return []
    org = str(identity["org"])
    args: list[Any] = [org, *(str(identity[c]) for c in _OWNER)]
    where = "org = $1 AND " + " AND ".join(f"{c} = ${i}" for i, c in enumerate(_OWNER, start=2))
    where = await _label_scoped(where, args, org=org, namespace=str(identity["namespace"]))
    if block_keys:
        args.append([k for k in block_keys if not pg.unstorable(k)])
        where += f" AND block_key = ANY(${len(args)}::text[])"
    args.append(limit)
    rows = await pg.fetch(
        "SELECT DISTINCT ON (block_key) block_key, content, char_limit, version, updated_at, "
        f"{_LABEL} FROM loom.working_memory WHERE {where} "
        f"ORDER BY block_key, version DESC LIMIT ${len(args)}",
        *args,
    )
    return [_block(r) for r in rows]


async def _newest_blocks(
    where: str, args: list[Any], scope: ReadFilters, limit: int, *, org: str, namespace: str
) -> list[dict[str, Any]]:
    """Blocks matching `where`, newest first, inside the read scope `scope`: per block the
    newest row the request's label scope of `namespace` admits under the namespace or its
    shadow."""
    where += pg_scope_and(scope, args)
    if pg.unstorable(args):
        return []  # no row holds what Postgres cannot store
    where = await _label_scoped(where, args, org=org, namespace=namespace)
    args.append(limit)
    block = ", ".join((*_OWNER, "block_key"))
    rows = await pg.fetch(
        f"SELECT * FROM (SELECT DISTINCT ON ({block}) {block}, content, version, updated_at, "
        f"{_LABEL} FROM loom.working_memory WHERE {where} ORDER BY {block}, version DESC) b "
        f"ORDER BY updated_at DESC, block_key LIMIT ${len(args)}",
        *args,
    )
    return [_block(r) for r in rows]


async def run_blocks(
    org: str, namespace: str, run_id: str, *, scope: ReadFilters, limit: int
) -> list[dict[str, Any]]:
    """The run's blocks (`working_memory_by_run`), newest first."""
    where = "org = $1 AND run_id = $2 AND run_id <> '-'"
    return await _newest_blocks(where, [org, run_id], scope, limit, org=org, namespace=namespace)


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
    where = "org = $1 AND session_id = $2 AND run_id = '-'"
    args: list[Any] = [org, session_id]
    if user_id:
        args.append(user_id)
        where += f" AND user_id = ${len(args)}"
    if agent:
        args.append(agent)
        where += f" AND agent = ${len(args)}"
    return await _newest_blocks(where, args, scope, limit, org=org, namespace=namespace)


# The copy's insert. Each block's label lists travel as JSON text: asyncpg makes a list of
# lists a 2-D array, which `unnest` flattens, and the jsonb codec would encode a str twice.
_COPY = (
    f"INSERT INTO loom.working_memory ({', '.join(COLUMNS)}) "
    "SELECT org, namespace, agent, user_id, session_id, run_id, block_key, content, "
    "char_limit, created_at, updated_at, version, "
    "ARRAY(SELECT jsonb_array_elements_text(inputs::jsonb)), label_set_id, "
    "ARRAY(SELECT jsonb_array_elements_text(removed::jsonb)), derived_from_run "
    "FROM unnest($1::text[], $2::text[], $3::text[], $4::text[], $5::text[], $6::text[], "
    "$7::text[], $8::text[], $9::int[], $10::timestamptz[], $11::timestamptz[], "
    "$12::bigint[], $13::text[], $14::bigint[], $15::text[], $16::text[]) "
    "AS c(org, namespace, agent, user_id, session_id, run_id, block_key, content, "
    "char_limit, created_at, updated_at, version, inputs, label_set_id, removed, "
    "derived_from_run) ON CONFLICT DO NOTHING"
)


async def copy(conn: Any, rows: Sequence[Mapping[str, Any]]) -> int:
    """Insert copied rows with their labels, each kept as it is if its block is already
    stored; the rows inserted. Every key, text and label column is storable, and the times
    naive UTC."""
    if not rows:
        return 0
    columns = [[r[c] for r in rows] for c in KEY + ("content",)]
    labels = [label_scope.carried(r) for r in rows]
    status = await conn.execute(
        _COPY,
        *columns,
        [int(r["char_limit"]) for r in rows],
        [as_aware_utc(r["created_at"]) for r in rows],
        [as_aware_utc(r["updated_at"]) for r in rows],
        [int(r["version"]) for r in rows],
        [json.dumps(label["input_namespaces"]) for label in labels],
        [pg_int64(label["label_set_id"]) for label in labels],
        [json.dumps(label["reach_removed"]) for label in labels],
        [label["derived_from_run"] for label in labels],
    )
    return int(status.split()[-1])
