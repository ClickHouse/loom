"""The retirement of an org's content key wrap: the statements of the `content_key_retire`
worker (storage-authority.md, "Content keys").

A key an erasure deleted stays in its partition's dead row, wrapped under its org's wrap of
the generation `g` it was under, until that wrap is deleted. A retirement claims an org
whose deletes marked it owed (`content_keys.mark_deleted`), re-wraps the org's live keys
under a new generation `g + 1` a page a transaction, then deletes wrap `g`; the rewrite of
the wraps table (`key_tables`) then drops it from the file, and the dead keys under it
cannot be unwrapped.

1. The claim, under a 50 ms lock timeout: the org's retirement row is updated (a delete's
   uncommitted mark is waited for), then the org's content key lock is taken alone, which
   waits out every transaction inserting the org's keys, and `g + 1` is made. From its
   commit every new key is wrapped under `g + 1`. It commits after the local flush, so an
   insert queued behind its lock waits for no standby: every commit that uses `g + 1`
   follows it in the WAL and waits for the standbys. An org with at least one key a heap
   page of its partition records where the partition is stored, read before the locks, and
   its block count, read under the lock (`end_block`).
2. The heap walk, for such an org: pages of `HEAP_PAGE_BLOCKS` blocks in heap order up to
   `end_block`. A page's rows of the org under `g` that no other transaction holds are
   re-wrapped in one statement; at fillfactor 50 the new versions stay on their page. A row
   a delete in flight holds is then waited for alone, one row a transaction, so the wait
   holds no other row lock, and re-wrapped if the delete rolled back. The cursor moves past
   the page once none of it is left under `g`. Every key under `g` sat below `end_block`
   in the file the claim read, so once the walk passed it in that file, none is left.
3. The key pass, for an org below one key a heap page, or one whose partition was rewritten
   since its claim (`VACUUM FULL`, `CLUSTER`, a logical restore), which can move a row
   behind the walk's cursor: pages of `KEY_PAGE_ROWS` keys in key order, each re-wrapped
   and its held rows waited for as a heap page's.
4. The table pass, after the walk or the key pass: every other table of keys Postgres
   wraps under the org's wrap key (`content_keys.RETIRED_KEY_TABLES`), one after another,
   in pages of `KEY_PAGE_ROWS` of the org's rows in primary key order. A page's rows under
   `g` that no other transaction holds are re-wrapped in one statement; its held rows are
   then waited for together, in one statement of a transaction of its own, which keeps the
   row locks it has taken while it waits for the rest. The cursor, the table and the last
   row of the page it moved past, is a range start on the primary key, so a page reads no
   row an earlier page passed; none under `g` joins the rows behind it after the claim.
At the end wrap `g` is deleted, and the wraps table owes a rewrite.

Every statement on a table of keys runs under `EXPLAIN (ANALYZE, WAL, BUFFERS)`, which
returns the WAL it wrote and the blocks it read from outside shared buffers (`Cost`), so the
worker paces itself by what its own statements cost; a read whose rows the worker needs
hands them back with `set_config(..., true)`.
"""

from __future__ import annotations

import contextlib
import json
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any
from uuid import UUID

from server.core import content_keys, election_fence, org_registry, pg
from server.core.content_keys import RetiredKeyTable, lock_key
from server.core.seal import WRAP_MODE
from server.erasure.store import key_tables

# not a setting: the heap blocks one heap walk page re-wraps
HEAP_PAGE_BLOCKS = 32
# not a setting: the keys one key pass page reads
KEY_PAGE_ROWS = 1000
# not a setting: how long a claim waits for a mark or an insert holding the org, and so the
# longest an insert queues behind a claim that waits
CLAIM_LOCK_TIMEOUT = "50ms"
# not a setting: how long a heap or key page waits for a delete in flight holding one row
ROW_LOCK_TIMEOUT = "1s"
# Postgres's default page size, in which the read pace counts the blocks a statement read: a
# server built with another size paces reads by that ratio, which the read pace setting
# absorbs. The heap walk's block count, which must be exact, reads the server's own
# (_BLOCKS).
_BLOCK_BYTES = 8192

_EXPLAIN = "EXPLAIN (ANALYZE, TIMING OFF, WAL, BUFFERS, FORMAT JSON) "


class LockWaited(Exception):
    """A lock wait past its timeout: a later turn or pass tries the step again."""


@contextlib.asynccontextmanager
async def _waiting(lock_timeout: str) -> AsyncIterator[Any]:
    """A fenced transaction whose lock waits give up after `lock_timeout` and raise
    `LockWaited`, inside the block: `pg.transaction` answers the driver's lock timeout as an
    outage, which the worker must not take it for."""
    import asyncpg

    async with election_fence.transaction() as conn:
        await conn.execute(f"SET LOCAL lock_timeout = '{lock_timeout}'")
        try:
            yield conn
        except asyncpg.exceptions.LockNotAvailableError as e:
            raise LockWaited(f"a lock wait past {lock_timeout}") from e


@dataclass
class Cost:
    """What the worker's statements on the tables of keys cost: bytes of WAL written, and
    bytes read from outside shared buffers."""

    wal: int = 0
    read: int = 0

    def add(self, other: Cost) -> None:
        self.wal += other.wal
        self.read += other.read


@dataclass(frozen=True)
class Retirement:
    """An org's retirement in progress, as its row holds it."""

    org: str
    retiring: int
    cursor_block: int
    end_block: int | None
    cursor: tuple[str, UUID] | None
    # where the partition the claim read `end_block` in is stored (`_file`), for a
    # heap-order org
    file: str | None
    # The table pass's cursor: the table it is in, and the primary key past `org` of the
    # last row it moved past there (None from the table's first row).
    table: str | None = None
    after: list[Any] | None = None


async def measured(conn: Any, sql: str, *args: Any) -> Cost:
    """Run `sql` on `conn` under EXPLAIN ANALYZE: what it cost. Its rows are discarded."""
    plan = await conn.fetchval(_EXPLAIN + sql, *args)
    top = (json.loads(plan) if isinstance(plan, str) else plan)[0]["Plan"]
    return Cost(int(top.get("WAL Bytes", 0)), int(top.get("Shared Read Blocks", 0)) * _BLOCK_BYTES)


def partition(org_sql: str) -> str:
    """The name of the key partition that holds org `org_sql`'s keys, in SQL."""
    return (
        "(SELECT 'loom.content_keys_' || r FROM generate_series(0, 63) AS r "
        f"WHERE satisfies_hash_partition('loom.content_keys'::regclass, 64, r, {org_sql}))"
    )


def _file(rel: str) -> str:
    """Where the relation `rel` is stored, in SQL: the cluster's system identifier and the
    relation's file number. A rewrite in the cluster hands the relation a new number. A
    logical restore into another cluster can repeat the number but not the identifier; one
    into the same cluster, or into a point-in-time clone of it taken after the read, keeps
    the identifier and gets a higher number from the OID counter."""
    return (
        "(SELECT system_identifier FROM pg_control_system())::text || '/' || "
        f"pg_relation_filenode({rel})"
    )


_PARTITION = f"SELECT {partition('$1::text')}"
_BLOCKS = "SELECT pg_relation_size($1::regclass) / current_setting('block_size')::bigint"
_FILE = f"SELECT {_file('$1::regclass')}"
# Whether org $1's partition is still stored where $2 names: no rewrite since.
_SAME_FILE = f"SELECT {_file(partition('$1::text') + '::regclass')} = $2"

# The orgs due a retirement, oldest owed first: owed, none in progress, and not claimed
# within the interval ($1 seconds), so the erasures of an interval share one.
_DUE = f"""
SELECT r.org FROM loom.content_key_retirements r
WHERE r.owed_since IS NOT NULL AND r.retiring IS NULL
  AND (r.claimed_at IS NULL OR r.claimed_at <= now() - make_interval(secs => $1))
  AND {org_registry.pg_refused_sql("r.org", 2)}
ORDER BY r.owed_since, r.org
"""

# The retirement in progress whose last page is oldest.
_NEXT = f"""
SELECT r.org, r.retiring, r.cursor_block, r.end_block, r.cursor_namespace, r.cursor_key_id,
       r.walk_file, r.cursor_table, r.cursor_row
FROM loom.content_key_retirements r
WHERE r.retiring IS NOT NULL AND {org_registry.pg_refused_sql("r.org", 1)}
ORDER BY r.stepped_at, r.org LIMIT 1
"""

# The claim's first step: the org's row, owed and with no retirement in progress, takes the
# org's newest generation to retire. A row with no wrap, which no write leaves, stays owed,
# so the overdue gauge goes on counting it.
_CLAIM = """
UPDATE loom.content_key_retirements r
SET owed_since = NULL, claimed_at = now(), stepped_at = now(),
    retiring = (SELECT max(w.generation) FROM loom.content_key_wraps w WHERE w.org = r.org),
    cursor_block = 0, end_block = NULL, walk_file = NULL, cursor_namespace = NULL,
    cursor_key_id = NULL, cursor_table = NULL, cursor_row = NULL
WHERE org = $1 AND owed_since IS NOT NULL AND retiring IS NULL
  AND EXISTS (SELECT 1 FROM loom.content_key_wraps w WHERE w.org = r.org)
RETURNING retiring
"""
_LOCK_ALONE = f"SELECT pg_advisory_xact_lock({lock_key('$1::text')})"
_NEW_WRAP = (
    "INSERT INTO loom.content_key_wraps (org, generation, key) "
    "VALUES ($1, $2, gen_random_bytes(32))"
)
_END_BLOCK = "UPDATE loom.content_key_retirements SET end_block = $2, walk_file = $3 WHERE org = $1"

# A key row `k` of the org re-wrapped from the retired generation's key to the next's, both
# read from `w` (`_wraps`).
_REWRAP = (
    f"key = encrypt(decrypt(k.key, w.old_key, '{WRAP_MODE}'), w.new_key, '{WRAP_MODE}'), "
    "wrap = w.generation"
)


def _wraps(org: str, gen: str) -> str:
    """The body of a re-wrap's `w` CTE: org `org`'s wraps of generation `gen` and the next,
    as one row, or none when either is gone, so nothing is re-wrapped. The CTE is
    MATERIALIZED, so Postgres reads the two wraps once a statement, where a join of the
    page's rows to the wraps could probe them once a row."""
    return (
        "SELECT o.key AS old_key, n.key AS new_key, n.generation "
        "FROM loom.content_key_wraps o, loom.content_key_wraps n "
        f"WHERE o.org = {org} AND o.generation = {gen} AND n.org = {org} "
        f"AND n.generation = {gen} + 1"
    )


# The rows of org $1 under generation $4 in the blocks from $2 to $3.
_IN_BLOCKS = "ctid >= $2::tid AND ctid < $3::tid AND org = $1 AND wrap = $4"


def _heap_page(part: str) -> str:
    """Re-wrap the rows of org $1 under generation $4 in the blocks from $2 to $3 that no
    other transaction holds."""
    return (
        f"WITH w AS MATERIALIZED ({_wraps('$1', '$4')}), "
        f"page AS (SELECT ctid FROM {part} WHERE {_IN_BLOCKS} FOR UPDATE SKIP LOCKED) "
        f"UPDATE {part} k SET {_REWRAP} FROM page, w "
        "WHERE k.ctid = page.ctid AND k.ctid >= $2::tid AND k.ctid < $3::tid"
    )


_CURSOR_BLOCK = (
    "UPDATE loom.content_key_retirements SET cursor_block = $3, stepped_at = now() "
    "WHERE org = $1 AND retiring = $2"
)


def _after(cursor: tuple[str, UUID] | None, first: int) -> str:
    """The key pass's condition past `cursor`, whose namespace and key id are `$first` and
    the one after it; '' from the org's first key."""
    return f" AND (namespace, key_id) > (${first}, ${first + 1})" if cursor else ""


def _key_page_end(part: str, cursor: tuple[str, UUID] | None) -> str:
    """The last key of the page of org $1 after `cursor`, handed back as `loom.retire_ns`
    and `loom.retire_id`; left unset when no key is left."""
    return (
        "SELECT set_config('loom.retire_ns', l.namespace, true), "
        "set_config('loom.retire_id', l.key_id::text, true) FROM ("
        "SELECT namespace, key_id FROM ("
        f"SELECT namespace, key_id FROM {part} WHERE org = $1{_after(cursor, 2)} "
        f"ORDER BY namespace, key_id LIMIT {KEY_PAGE_ROWS}) p "
        "ORDER BY namespace DESC, key_id DESC LIMIT 1) l"
    )


def _in_page(cursor: tuple[str, UUID] | None) -> str:
    """The rows of org $1 under generation $2 in the page up to ($3, $4), past `cursor`."""
    return f"org = $1 AND wrap = $2 AND (namespace, key_id) <= ($3, $4){_after(cursor, 5)}"


def _key_page(part: str, cursor: tuple[str, UUID] | None) -> str:
    """Re-wrap the page's rows that no other transaction holds."""
    return (
        f"WITH w AS MATERIALIZED ({_wraps('$1', '$2')}), "
        f"page AS (SELECT namespace, key_id FROM {part} WHERE {_in_page(cursor)} "
        "FOR UPDATE SKIP LOCKED) "
        f"UPDATE {part} k SET {_REWRAP} FROM page, w "
        "WHERE k.org = $1 AND k.namespace = page.namespace AND k.key_id = page.key_id"
    )


def _held(part: str, page: str) -> str:
    """The rows of the page `page` selects still under the generation, which another
    transaction holds, handed back as a JSON list in `loom.retire_held`."""
    return (
        "SELECT set_config('loom.retire_held', "
        "coalesce(json_agg(json_build_array(namespace, key_id))::text, '[]'), true) "
        f"FROM {part} WHERE {page}"
    )


_SETTINGS = (
    "SELECT current_setting('loom.retire_ns', true) AS ns, "
    "current_setting('loom.retire_id', true) AS id, "
    "current_setting('loom.retire_held', true) AS held"
)
_CLEAR_SETTINGS = (
    "SELECT set_config('loom.retire_ns', '', true), set_config('loom.retire_id', '', true), "
    "set_config('loom.retire_held', '[]', true)"
)

_KEY_CURSOR = (
    "UPDATE loom.content_key_retirements "
    "SET cursor_namespace = $3, cursor_key_id = $4, stepped_at = now() "
    "WHERE org = $1 AND retiring = $2"
)
_STEPPED = (
    "UPDATE loom.content_key_retirements SET stepped_at = now() WHERE org = $1 AND retiring = $2"
)


def _lock_row(part: str) -> str:
    """One row of org $1, waited for: the statement names no wrap."""
    return f"SELECT 1 FROM {part} WHERE org = $1 AND namespace = $2 AND key_id = $3 FOR UPDATE"


def _rewrap_row(part: str) -> str:
    """One row of org $1 re-wrapped from generation $4, which this transaction holds."""
    return (
        f"WITH w AS MATERIALIZED ({_wraps('$1', '$4')}) "
        f"UPDATE {part} k SET {_REWRAP} FROM w "
        "WHERE k.org = $1 AND k.namespace = $2 AND k.key_id = $3 AND k.wrap = $4"
    )


# A row `k` of a table of `content_keys.RETIRED_KEY_TABLES` re-wrapped from the retired
# generation's key to the next's, both read from `w` (`_wraps`).
_TABLE_REWRAP = (
    f"wrapped = encrypt(decrypt(k.wrapped, w.old_key, '{WRAP_MODE}'), w.new_key, "
    f"'{WRAP_MODE}'), generation = w.generation"
)


def _key_of(t: RetiredKeyTable) -> str:
    """`t`'s primary key: `org`, then its ids."""
    return ", ".join(("org", *t.ids))


def _ids_bound(t: RetiredKeyTable, op: str, first: int) -> str:
    """` AND (ids) op (...)` on the org's rows of `t`, the values `$first` on; '' for a
    table keyed by `org` alone. The bound leaves `org` out of the row, so the planner
    estimates it from the ids' statistics, not from `org`'s one value."""
    if not t.ids:
        return ""
    values = ", ".join(f"${first + i}" for i in range(len(t.ids)))
    return f" AND ({', '.join(t.ids)}) {op} ({values})"


def _past(t: RetiredKeyTable, after: list[Any] | None, first: int) -> str:
    """The table pass's condition past the row `after`, whose values are `$first` on; ''
    from the table's first row. A table keyed by `org` alone holds one row an org, and none
    past it."""
    if after is None:
        return ""
    return _ids_bound(t, ">", first) if t.ids else " AND false"


def _table_page_end(t: RetiredKeyTable, after: list[Any] | None) -> str:
    """How many rows of org $1 the next page of `t` past `after` holds, and the primary key
    past `org` of its last row as a JSON list, handed back as `loom.retire_count` and
    `loom.retire_end` (`_PAGE_END`)."""
    key = _key_of(t)
    last_first = ", ".join(f"{c} DESC" for c in ("org", *t.ids))
    return (
        "SELECT set_config('loom.retire_count', count(*)::text, true), "
        "set_config('loom.retire_end', coalesce((array_agg(json_build_array("
        f"{', '.join(t.ids)}) ORDER BY {last_first}))[1]::text, ''), true) "
        f"FROM (SELECT {key} FROM {t.table} WHERE org = $1{_past(t, after, 2)} "
        f"ORDER BY {key} LIMIT {KEY_PAGE_ROWS}) p"
    )


def _in_table_page(t: RetiredKeyTable, after: list[Any] | None) -> str:
    """The rows of org $1 under generation $2 in the page of `t` past `after` up to its last
    row, whose values are $3 on, then those of `after`."""
    n = len(t.ids)
    return f"org = $1 AND generation = $2{_ids_bound(t, '<=', 3)}{_past(t, after, 3 + n)}"


def _table_rewrap(t: RetiredKeyTable, after: list[Any] | None, lock: str) -> str:
    """Re-wrap the rows of the page that `lock` takes: those no other transaction holds, or
    every one, waiting for those held. `k.org = $1` keeps the update to the org's partition
    of a partitioned table."""
    same = " AND ".join(f"k.{c} = page.{c}" for c in ("org", *t.ids))
    return (
        f"WITH w AS MATERIALIZED ({_wraps('$1', '$2')}), "
        f"page AS (SELECT {_key_of(t)} FROM {t.table} "
        f"WHERE {_in_table_page(t, after)} {lock}) "
        f"UPDATE {t.table} k SET {_TABLE_REWRAP} FROM page, w "
        f"WHERE k.org = $1 AND {same} AND k.generation = $2"
    )


def _table_left(t: RetiredKeyTable, after: list[Any] | None) -> str:
    """How many of the page's rows are still under the generation, which another
    transaction holds, handed back as `loom.retire_left` (`_LEFT`)."""
    return (
        "SELECT set_config('loom.retire_left', count(*)::text, true) "
        f"FROM {t.table} WHERE {_in_table_page(t, after)}"
    )


_PAGE_END = (
    "SELECT current_setting('loom.retire_count') AS rows, "
    "current_setting('loom.retire_end') AS last"
)
_LEFT = "SELECT current_setting('loom.retire_left')"
_SKIP_HELD = "FOR UPDATE SKIP LOCKED"
_WAIT_HELD = "FOR UPDATE"
_TABLE_CURSOR = (
    "UPDATE loom.content_key_retirements "
    "SET cursor_table = $3, cursor_row = $4, stepped_at = now() "
    "WHERE org = $1 AND retiring = $2"
)


@dataclass(frozen=True)
class TablePage:
    """What a page of the table pass did."""

    cost: Cost
    # The table it paged; None once the pass has passed every table.
    table: RetiredKeyTable | None = None
    # The primary key past `org` of the row the page started after (None: the table's
    # first) and of its last row.
    after: list[Any] | None = None
    last: list[Any] = field(default_factory=list)
    # How many of its rows another transaction holds under the retired generation
    # (`rewrap_held_rows`); the cursor moves past the page once none is.
    held: int = 0


async def table_page(r: Retirement) -> TablePage:
    """Re-wrap the rows under the retired generation that no other transaction holds in the
    next page of `r`'s table pass: `KEY_PAGE_ROWS` of the org's rows past its cursor in the
    first table of `content_keys.RETIRED_KEY_TABLES` with rows left past it."""
    tables = content_keys.RETIRED_KEY_TABLES
    names = [t.table for t in tables]
    # A cursor in a table the list no longer names starts the pass again: a row re-wrapped
    # is no longer under the generation, so nothing is re-wrapped twice.
    start = names.index(r.table) if r.table in names else 0
    cost = Cost()
    for t in tables[start:]:
        after = r.after if t.table == r.table else None
        async with election_fence.transaction() as conn:
            cost.add(await measured(conn, _table_page_end(t, after), r.org, *(after or [])))
            end = await conn.fetchrow(_PAGE_END)
            if not int(end["rows"]):
                continue  # no row past the cursor: the next table
            last = json.loads(end["last"])
            page = (r.org, r.retiring, *last, *(after or []))
            cost.add(await measured(conn, _table_rewrap(t, after, _SKIP_HELD), *page))
            cost.add(await measured(conn, _table_left(t, after), *page))
            held = int(await conn.fetchval(_LEFT))
            if held:
                await conn.execute(_STEPPED, r.org, r.retiring)
            else:
                await conn.execute(_TABLE_CURSOR, r.org, r.retiring, t.table, last)
        return TablePage(cost, t, after, last, held)
    return TablePage(cost)


async def rewrap_held_rows(r: Retirement, page: TablePage) -> Cost:
    """Wait for the transactions holding rows of `page` under `r`'s retired generation, then
    re-wrap those still there, in a transaction of its own; a wait past `ROW_LOCK_TIMEOUT`
    raises `LockWaited`, and the org's next pass reads the page again."""
    assert page.table is not None
    args = (r.org, r.retiring, *page.last, *(page.after or []))
    async with _waiting(ROW_LOCK_TIMEOUT) as conn:
        return await measured(conn, _table_rewrap(page.table, page.after, _WAIT_HELD), *args)


# The org's retirement row while it retires generation $2, first: before the wrap and the
# wraps' delete count, in the order an org's deletion and a wraps rewrite take them.
_HOLD_ROW = "SELECT 1 FROM loom.content_key_retirements WHERE org = $1 AND retiring = $2 FOR UPDATE"
_DELETE_WRAP = "DELETE FROM loom.content_key_wraps WHERE org = $1 AND generation = $2"
_FINISHED = """
UPDATE loom.content_key_retirements
SET retiring = NULL, wrap_deleted_seq = $3, cursor_block = NULL, end_block = NULL,
    walk_file = NULL, cursor_namespace = NULL, cursor_key_id = NULL, cursor_table = NULL,
    cursor_row = NULL, stepped_at = now()
WHERE org = $1 AND retiring = $2
"""

# How long the cell's oldest retirement work owed has been past due, over the orgs $2 that
# the worker takes ($2 NULL: every org) less those of $3: for a claim not finished since it
# was made; for an org owed and unclaimed since it became due (owed and the interval, $1
# seconds, past its last claim); and for the tables of keys, since their oldest delete a
# rewrite has not covered ($4 true). 0 for none. The first two read the partial indexes of
# the worker's picks, so the reading reads no row of an org that owes nothing.
_OVERDUE = """
SELECT greatest(0, coalesce(max(extract(epoch FROM now() - since)), 0))::float8 FROM (
    SELECT claimed_at AS since FROM loom.content_key_retirements
    WHERE retiring IS NOT NULL
      AND ($2::text[] IS NULL OR org = ANY($2::text[])) AND org <> ALL($3::text[])
    UNION ALL
    SELECT greatest(owed_since, claimed_at + make_interval(secs => $1))
    FROM loom.content_key_retirements
    WHERE owed_since IS NOT NULL AND retiring IS NULL
      AND ($2::text[] IS NULL OR org = ANY($2::text[])) AND org <> ALL($3::text[])
    UNION ALL
    SELECT owed_since FROM loom.content_key_rewrites WHERE $4 AND owed_since IS NOT NULL
) s
"""


async def due(interval_s: int, refused: list[str]) -> list[str]:
    """The orgs owed a retirement, oldest owed first, less the `refused` ones."""
    return [r["org"] for r in await pg.fetch(_DUE, interval_s, refused)]


async def next_in_progress(refused: list[str]) -> Retirement | None:
    """The retirement in progress whose last page is oldest, less the `refused` orgs'."""
    r = await pg.fetchrow(_NEXT, refused)
    if r is None:
        return None
    cursor = None
    if r["cursor_key_id"] is not None:
        cursor = (r["cursor_namespace"], r["cursor_key_id"])
    return Retirement(
        r["org"],
        r["retiring"],
        r["cursor_block"] or 0,
        r["end_block"],
        cursor,
        r["walk_file"],
        r["cursor_table"],
        r["cursor_row"],
    )


async def heap_order(org: str) -> tuple[bool, Cost]:
    """Whether `org` holds at least one key a heap page of its partition, read with an
    index-only count capped at the partition's block count: its retirement walks the heap
    first."""
    async with pg.transaction() as conn:
        part = await conn.fetchval(_PARTITION, org)
        blocks = int(await conn.fetchval(_BLOCKS, part))
        if not blocks:
            return False, Cost()
        cost = await measured(
            conn,
            "SELECT set_config('loom.retire_count', count(*)::text, true) "
            f"FROM (SELECT 1 FROM {part} WHERE org = $1 LIMIT $2) s",
            org,
            blocks,
        )
        n = int(await conn.fetchval("SELECT current_setting('loom.retire_count')"))
    return n >= blocks, cost


async def claim(org: str, heap: bool) -> bool:
    """Claim `org`'s retirement: its row, then its content key lock alone, then the new
    generation, and for a heap-order org where the partition is stored, read before the
    locks, and its block count. False when the row is gone (the org's deletion), not due, or
    has no wrap; a lock wait past `CLAIM_LOCK_TIMEOUT` raises `LockWaited`, and a later pass
    claims again."""
    async with _waiting(CLAIM_LOCK_TIMEOUT) as conn:
        # The lock goes at the local flush. A failover can lose the claim only with every
        # commit after it in the WAL, and each that used `g + 1` waited for the standbys.
        await conn.execute(org_registry.LOCAL_COMMIT)
        if heap:
            # The file is read before the size, so a rewrite between the two reads shows as
            # a file the walk does not end in.
            part = await conn.fetchval(_PARTITION, org)
            file = await conn.fetchval(_FILE, part)
        retiring = await conn.fetchval(_CLAIM, org)
        if retiring is None:
            return False
        await conn.execute(_LOCK_ALONE, org)
        await conn.execute(_NEW_WRAP, org, retiring + 1)
        if heap:
            # Read under the lock: every key under `retiring` sits below this block.
            blocks = await conn.fetchval(_BLOCKS, part)
            await conn.execute(_END_BLOCK, org, blocks, file)
    return True


def _held_rows(settings: Any) -> list[tuple[str, UUID]]:
    return [(ns, UUID(i)) for ns, i in json.loads(settings["held"])]


async def heap_page(r: Retirement) -> tuple[Cost, list[tuple[str, UUID]]]:
    """Re-wrap the rows of the next `HEAP_PAGE_BLOCKS` blocks of `r`'s walk that no other
    transaction holds: what it cost and the blocks' rows still under the generation, each
    held by another transaction ([] once none is: the cursor moved past the blocks)."""
    assert r.end_block is not None
    hi = min(r.cursor_block + HEAP_PAGE_BLOCKS, r.end_block)
    blocks = [r.org, (r.cursor_block, 0), (hi, 0), r.retiring]
    async with election_fence.transaction() as conn:
        part = await conn.fetchval(_PARTITION, r.org)
        cost = await measured(conn, _heap_page(part), *blocks)
        cost.add(await measured(conn, _held(part, _IN_BLOCKS), *blocks))
        held = _held_rows(await conn.fetchrow(_SETTINGS))
        if held:
            await conn.execute(_STEPPED, r.org, r.retiring)
        else:
            await conn.execute(_CURSOR_BLOCK, r.org, r.retiring, hi)
    return cost, held


async def walked_in_place(r: Retirement) -> bool:
    """Whether `r`'s org's partition is still in the file its claim read, in the same
    cluster: no rewrite or restore moved a row behind the heap walk's cursor, so the walk
    left none under the retired generation."""
    return bool(await pg.fetchval(_SAME_FILE, r.org, r.file))


async def key_page(r: Retirement) -> tuple[Cost, list[tuple[str, UUID]] | None]:
    """Re-wrap the rows of the next page of `r`'s key pass that no other transaction holds:
    what it cost and the page's rows still under the generation, each held by another
    transaction ([] once none is: the cursor moved past the page); None once no key is
    left."""
    after = list(r.cursor) if r.cursor else []
    async with election_fence.transaction() as conn:
        part = await conn.fetchval(_PARTITION, r.org)
        await conn.execute(_CLEAR_SETTINGS)
        cost = await measured(conn, _key_page_end(part, r.cursor), r.org, *after)
        last = await conn.fetchrow(_SETTINGS)
        if not last["id"]:  # a namespace may be empty, a key id never is
            return cost, None
        page = [r.org, r.retiring, last["ns"], UUID(last["id"]), *after]
        cost.add(await measured(conn, _key_page(part, r.cursor), *page))
        cost.add(await measured(conn, _held(part, _in_page(r.cursor)), *page))
        held = _held_rows(await conn.fetchrow(_SETTINGS))
        if held:
            await conn.execute(_STEPPED, r.org, r.retiring)
        else:
            await conn.execute(_KEY_CURSOR, r.org, r.retiring, page[2], page[3])
    return cost, held


async def rewrap_held(r: Retirement, key: tuple[str, UUID]) -> Cost:
    """Wait for the transaction holding `key`, one of `r`'s org's rows, then re-wrap it if
    it is still there, in a transaction of its own; a wait past `ROW_LOCK_TIMEOUT` raises
    `LockWaited`, and the org's next pass reads the page again."""
    async with _waiting(ROW_LOCK_TIMEOUT) as conn:
        part = await conn.fetchval(_PARTITION, r.org)
        cost = await measured(conn, _lock_row(part), r.org, *key)
        cost.add(await measured(conn, _rewrap_row(part), r.org, *key, r.retiring))
    return cost


async def finish(r: Retirement) -> bool:
    """End `r`: no key of its org is under the retired generation, in `loom.content_keys` or
    a table of `content_keys.RETIRED_KEY_TABLES`, so its wrap goes, and the wraps table owes
    a rewrite. False, with nothing done, when the org's row no longer retires
    that generation: an org deletion since the turn read `r` deleted the row, and one
    cancelled may have left a new row whose generation of that number holds live keys."""
    async with election_fence.transaction() as conn:
        if await conn.fetchval(_HOLD_ROW, r.org, r.retiring) is None:
            return False
        await conn.execute(_DELETE_WRAP, r.org, r.retiring)
        seq = await key_tables.count_delete(conn, key_tables.WRAPS)
        await conn.execute(_FINISHED, r.org, r.retiring, seq)
    return True


async def overdue_s(interval_s: int, orgs: list[str] | None, left_out: list[str]) -> float:
    """How long the oldest retirement work owed has been past due over `orgs` (None: every
    org) less `left_out`, the tables of keys' rewrites included when `orgs` is None."""
    return float(await pg.fetchval(_OVERDUE, interval_s, orgs, left_out, orgs is None))
