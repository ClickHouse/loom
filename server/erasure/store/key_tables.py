"""The rewrite of the two small tables of keys, `loom.content_key_wraps` and
`loom.answer_keys`, after deletes in them (storage-authority.md, "Content keys").

A deleted wrap or answer key stays in its table's dead row until the table is rewritten.
Every retirement, erasure and org deletion that deletes one adds one to its table's
`deletes` in `loom.content_key_rewrites` (`count_delete`), and a finished rewrite records
the count it read before it began (`covered`), so a delete counted up to `covered` is out of
the table's file. The expiry sweep of answer keys counts nothing: the next rewrite leaves
the keys it deleted out too. Each table holds one or two rows an org, so `VACUUM FULL`
copies it in a moment; it runs on a dedicated session under a 50 ms lock timeout, a 150 ms
statement timeout, its lock wait and its copy included, and a local commit, so no reader of
the table queues behind it for longer than that and a local flush: a copy that reads a cold
or bloated file past it gives up, and the next pass finds the pages it read in memory. A
table past about 100,000 rows, fewer on a loaded server, can give up on every pass. A
timeout leaves the deletes owed even when it fired after the commit, which `VACUUM FULL`
makes inside its statement: the table's new file can then be another rewrite's, one that
committed during the lock wait and kept the dead rows for an older snapshot. Before
`VACUUM FULL` the rewrite waits for every snapshot older than its count
(`content_keys.wait_for_older_snapshots`), the horizon `VACUUM FULL` keeps a dead row for.
The transaction that records `covered` commits synchronously, so its standby flush covers
the rewrite's WAL, and a rewrite a crash or a failover lost stays owed.

`pg_catalog.pg_statistic` owes one rewrite of the same kind where a key column of the plain
layout had statistics (migration 154): its rows, live and dead, can hold keys `ANALYZE`
copied. It runs once, with no statement timeout, and holds the catalog for its copy, which
grows with the database's analyzed columns: a plan that needs statistics no session has
cached waits for it. Its wait also covers a logical replication slot's catalog horizon,
which keeps a catalog's dead rows for decoding. A table its role may not vacuum
(`_MAY_VACUUM`), that catalog when the role neither owns the database nor, from Postgres 17,
holds MAINTAIN on it, is `refused`, still owed, before any wait; a rewrite that left the
table's file in place, which VACUUM does when it skips a table, counts so too.
"""

from __future__ import annotations

import logging
import math
from datetime import datetime
from typing import Any, Literal

from server.core import content_keys, election_fence, pg

log = logging.getLogger(__name__)

# The tables this process warned of a refused rewrite on: the later refusals, tried each
# pass, log at info, while the alert and the `refused` count go on naming them.
_refusal_warned: set[str] = set()

WRAPS = "loom.content_key_wraps"
ANSWER_KEYS = "loom.answer_keys"
TABLES = (WRAPS, ANSWER_KEYS)
STATISTICS = "pg_catalog.pg_statistic"

# One more transaction that deleted keys of the table $1, counted, and the count: the
# table's row is held to the commit, so the counts commit in order. `owed_since` is set
# where null.
_COUNT_DELETE = """
INSERT INTO loom.content_key_rewrites AS w (relation, deletes, owed_since)
VALUES ($1, 1, now())
ON CONFLICT (relation) DO UPDATE
SET deletes = w.deletes + 1, owed_since = coalesce(w.owed_since, now())
RETURNING deletes
"""

# The saga $2's receipt raised to the answer key delete count $3 of org $1.
_ANSWER_KEY_SEQ = """
UPDATE loom.erasure_ledger SET answer_key_seq = GREATEST(answer_key_seq, $3)
WHERE org = $1 AND id = $2::uuid
"""

# The tables whose deletes a finished rewrite has not covered.
_OWED = (
    "SELECT relation FROM loom.content_key_rewrites "
    "WHERE deletes > covered AND relation = ANY($1::text[]) ORDER BY relation"
)

# Read before the wait: the count holds only deletes committed by then, which the copy
# leaves out, and one still in flight stays owed.
_COUNTED = (
    "SELECT deletes, clock_timestamp() AS read_at FROM loom.content_key_rewrites "
    "WHERE relation = $1"
)

# A finished rewrite's count `$2`, read at `$3`: nothing is owed once it reaches `deletes`,
# else the oldest delete it left was counted after `$3`.
_COVERED = """
UPDATE loom.content_key_rewrites
SET covered = GREATEST(covered, $2),
    owed_since = CASE WHEN deletes <= GREATEST(covered, $2) THEN NULL ELSE $3::timestamptz END
WHERE relation = $1
"""

# After a rewrite of the wraps covering count $1: each org whose last retirement's wrap
# delete it covered has every wrap below its oldest remaining one out of the table's file.
_CLEARED = """
UPDATE loom.content_key_retirements r
SET cleared_through = o.oldest - 1
FROM (SELECT org, min(generation) AS oldest FROM loom.content_key_wraps GROUP BY org) o
WHERE o.org = r.org AND r.wrap_deleted_seq <= $1 AND r.cleared_through < o.oldest - 1
"""

_FILENODE = "SELECT pg_relation_filenode($1::regclass)"
# Whether the role may vacuum table $1, by Postgres's rule: the table's owner, the
# database's owner for a table no other database shares, either through a role it has, or
# from Postgres 17 a role with MAINTAIN on the table (`pg_maintain` has it on every table).
# The CASE keeps the privilege's name from a Postgres 16, which does not know it.
_MAY_VACUUM = """
SELECT pg_has_role(c.relowner, 'USAGE')
    OR (NOT c.relisshared AND pg_has_role(d.datdba, 'USAGE'))
    OR CASE WHEN current_setting('server_version_num')::int >= 170000
            THEN has_table_privilege(c.oid, 'MAINTAIN') ELSE false END
FROM pg_class c, pg_database d
WHERE c.oid = $1::regclass AND d.datname = current_database()
"""

# not a setting: how long the rewrite's lock request may queue the table's readers
LOCK_TIMEOUT = "50ms"
# not a setting: how long a key table's rewrite may hold its readers, its lock wait included
COPY_TIMEOUT_MS = 150


async def count_delete(conn: Any, table: str) -> int:
    """Count, on `conn` and in the transaction that deleted keys of `table`, one more delete
    on it: the count."""
    return int(await conn.fetchval(_COUNT_DELETE, table))


async def count_answer_key_delete(conn: Any, org: str, saga: str = "") -> None:
    """Count one more delete on `loom.answer_keys`, in the transaction that deleted `org`'s
    answer keys; under saga `saga` its receipt records the count (`answer_key_seq`)."""
    seq = await count_delete(conn, ANSWER_KEYS)
    if saga:
        await conn.execute(_ANSWER_KEY_SEQ, org, saga, seq)


async def owed() -> list[str]:
    """The tables of keys a rewrite owes."""
    return [r["relation"] for r in await pg.fetch(_OWED, [*TABLES, STATISTICS])]


async def rewrite(
    table: str, *, until: float = math.inf
) -> Literal["rewritten", "busy", "refused", "waiting"]:
    """Rewrite `table` with a copy that leaves out every delete counted in it now:
    "rewritten"; "busy" when its lock was not taken within `LOCK_TIMEOUT`, a key table's
    copy did not finish within `COPY_TIMEOUT_MS` or a cancel request ended the rewrite,
    "refused" when its role may not vacuum it, and "waiting" when an older snapshot was
    still there at `until` (monotonic), each tried again at the next pass."""
    import asyncpg

    if not await pg.fetchval(_MAY_VACUUM, table):
        return _refused(table)  # no wait: it would end the same way
    row = await pg.fetchrow(_COUNTED, table)
    # The wait reads on the pool, a statement a second, so the dedicated session is held for
    # the rewrite alone.
    if not await content_keys.wait_for_older_snapshots(
        pg, f"the rewrite of {table}", catalog=table == STATISTICS, until=until
    ):
        return "waiting"
    # A key table's rewrite gives up past its statement timeout rather than hold the readers
    # queued behind it.
    timeout_ms = 0 if table == STATISTICS else COPY_TIMEOUT_MS
    async with pg.dedicated(statement_timeout_ms=timeout_ms) as conn:
        # Session settings, since VACUUM runs outside a transaction block, on a session that
        # closes after it: the lock request gives up rather than queue the table's readers,
        # and the commit does not wait for the standbys while it holds the table.
        await conn.execute(f"SET lock_timeout = '{LOCK_TIMEOUT}'")
        await conn.execute("SET synchronous_commit = local")
        filenode = await conn.fetchval(_FILENODE, table)
        try:
            await conn.execute(f"VACUUM FULL {table}")
        except asyncpg.exceptions.LockNotAvailableError:
            log.info("content keys: %s was busy past %s; rewritten next pass", table, LOCK_TIMEOUT)
            return "busy"
        except asyncpg.exceptions.QueryCanceledError:
            # Owed even when the cancel came after the commit: a new file can then be
            # another rewrite's, committed during the lock wait with the dead rows kept.
            # The catalog has no statement timeout, so only a cancel request ends it here.
            if timeout_ms:
                log.info(
                    "content keys: the copy of %s ran past %dms; rewritten next pass",
                    table,
                    timeout_ms,
                )
            else:
                log.info(
                    "content keys: the rewrite of %s was cancelled; rewritten next pass", table
                )
            return "busy"
        if await conn.fetchval(_FILENODE, table) == filenode:
            return _refused(table)
    await _record(table, int(row["deletes"]), row["read_at"])
    log.info("content keys: %s rewritten", table)
    return "rewritten"


def _refused(table: str) -> Literal["refused"]:
    """Log that the role may not rewrite `table`: a warning the first time in this process
    for that table."""
    log.log(
        logging.INFO if table in _refusal_warned else logging.WARNING,
        "content keys: the role may not rewrite %s, which needs the role to own the table or "
        "the database, or from Postgres 17 to hold MAINTAIN on it; rewritten once it may",
        table,
    )
    _refusal_warned.add(table)
    return "refused"


async def _record(table: str, counted: int, read_at: datetime) -> None:
    """The rewrite that read `counted` at `read_at` finished: in a transaction that waits
    for the standbys, so a rewrite they never received stays owed. The orgs' retirement rows
    go before the table's count, in the order an org's deletion takes them."""
    async with election_fence.transaction() as conn:
        if table == WRAPS:
            await conn.execute(_CLEARED, counted)
        await conn.execute(_COVERED, table, counted, read_at)
