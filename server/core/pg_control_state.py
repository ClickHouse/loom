"""`ControlStore` on Postgres: a row of `loom.control_state` per key (the `control_state`
migration in `schemas/pg_migrations`).

The Postgres authority's backend of `server/core/control_state.py`, imported only under
`pg.enabled()` (`control_state.control_state`), so a ClickHouse-authority server opens no
Postgres connection. A write is one statement whose WHERE tests the version and incarnation,
so it lands or it does not and says which: `UPDATE … WHERE key = $1 AND rev = $2 AND gen = $3
RETURNING` for a compare-and-set, `INSERT … ON CONFLICT DO NOTHING RETURNING` for a create,
and an `UPDATE` that writes the reserved tombstone body at `rev + 1` (same `gen`, keeping
the replaced value's `by`) for a delete. A row is never physically deleted:
`read`/`read_prefix` skip tombstones, `create` revives a tombstone by `UPDATE` from its
revision and generation with a new `gen` and
`rev = tombstone rev + 1`, and `cas`/`delete_if` never match a tombstone, so a key's revision
never restarts. Each statement is its own short transaction on the pool (`pg.fetchrow`), and no
ClickHouse call waits inside one. Every write (the insert, the revive, a compare-and-set and a
delete) is refused past the request's write deadline, so a revive cannot make a tombstone live
after erasure assumed writes stopped. Each write re-checks the deadline at dispatch
(`pg.send_check`), so a pool checkout that overruns the deadline refuses the statement
too, not only one that started its call too late.
"""

from __future__ import annotations

import json
import secrets
from typing import Any, Literal

from server.core import election_fence, pg, write_deadline
from server.core.control_state import (
    TOMBSTONE_BODY,
    Versioned,
    _body_jsonb_text,
    check_key,
    is_tombstone,
)

READ = "SELECT key, rev, by, gen, body FROM loom.control_state"
INSERT = (
    "INSERT INTO loom.control_state (key, rev, by, gen, body) "
    "VALUES ($1, 1, $2, $3, $4::text::jsonb) "
    "ON CONFLICT (key) DO NOTHING RETURNING rev"
)
UPDATE = (
    "UPDATE loom.control_state SET rev = rev + 1, by = $4, body = $5::text::jsonb "
    "WHERE key = $1 AND rev = $2 AND gen = $3 AND body <> $6::jsonb RETURNING rev"
)
REVIVE = (
    "UPDATE loom.control_state SET rev = rev + 1, by = $4, gen = $5, body = $6::text::jsonb "
    "WHERE key = $1 AND rev = $2 AND gen = $3 AND body = $7::jsonb RETURNING rev"
)
# delete_if writes the tombstone at rev + 1 with the same generation; never over a tombstone.
TOMBSTONE_UPDATE = (
    "UPDATE loom.control_state SET rev = rev + 1, body = $4 "
    "WHERE key = $1 AND rev = $2 AND gen = $3 AND body <> $5::jsonb RETURNING rev"
)
# The sweep's delete additionally carries the leader's captured term in the same
# statement's WHERE (form (a) of the election-fence contract): the fence's FOR KEY SHARE
# lock and the deletion share one transaction, so a delete whose term ended matches no
# row — a former leader's detached sweep cannot tombstone a key its successor holds live.
# `fence(6, 7)` is true for an unfenced term; $6/$7 are the term's (unfenced, token) pair —
# `fence_args()`'s shape, drawn from the sweep's captured term, after the five value args.
# A feature's delete (no captured term) stays unfenced: it is not leader-only code.
TOMBSTONE_UPDATE_FENCED = (
    "UPDATE loom.control_state SET rev = rev + 1, body = $4 "
    "WHERE key = $1 AND rev = $2 AND gen = $3 AND body <> $5::jsonb "
    f"AND {election_fence.fence(6, 7)} RETURNING rev"
)


def _versioned(r: Any) -> Versioned:
    body = json.loads(json.dumps(r["body"]))
    return Versioned(str(r["key"]), int(r["rev"]), str(r["gen"]), str(r["by"]), body)


def _reject_tombstone_body(body: dict[str, Any]) -> None:
    if is_tombstone(body):
        raise ValueError("the reserved tombstone body cannot be written as a feature body")


class PgControlState:
    """The Postgres backend of the control-state contract."""

    async def _read_raw(self, key: str) -> Versioned | None:
        check_key(key)
        row = await pg.fetchrow(f"{READ} WHERE key = $1", key)
        return None if row is None else _versioned(row)

    async def read(self, key: str) -> Versioned | None:
        now = await self._read_raw(key)
        return None if now is None or is_tombstone(now.body) else now

    async def read_prefix(
        self, prefix: str, *, limit: int | None = None, after_key: str | None = None
    ) -> list[Versioned]:
        check_key(prefix)
        if after_key is not None:
            check_key(after_key)
        sql = f"{READ} WHERE starts_with(key, $1) AND body <> $2::jsonb"
        args: list[Any] = [prefix, TOMBSTONE_BODY]
        if after_key is not None:
            args.append(after_key)
            sql += f" AND key > ${len(args)}"
        sql += " ORDER BY key"
        if limit is not None:
            args.append(int(limit))
            sql += f" LIMIT ${len(args)}"
        rows = await pg.fetch(sql, *args)
        live = []
        for row in rows:
            v = _versioned(row)
            if not is_tombstone(v.body):
                live.append(v)
        return live

    async def create(self, key: str, body: dict[str, Any]) -> int | Literal[False]:
        """As the contract: False when a live key is there, and also when a revive this call
        sent was superseded by another incarnation before the read-back. The insert is one
        statement: its answer is a row (created), no row (`DO NOTHING` met a key, so this
        insert did not land and a tombstone read back is the one in the way, revived once) or
        an error, which is raised before any read-back: a lost answer never revives a key
        another writer deleted after the insert landed."""
        check_key(key)
        _reject_tombstone_body(body)
        body_text = _body_jsonb_text(body)
        by = secrets.token_hex(8)
        gen = secrets.token_hex(8)
        with pg.send_check(lambda: write_deadline.check("a control-state create")):
            row = await pg.fetchrow(INSERT, key, by, gen, body_text)
        if row is not None:
            return int(row["rev"])
        current = await self._read_raw(key)
        if current is None:
            return False
        if current.gen == gen:
            return 1
        if is_tombstone(current.body):
            return await self._revive(key, current, by, gen, body)
        return False

    async def _revive(
        self, key: str, tombstone: Versioned, by: str, gen: str, body: dict[str, Any]
    ) -> int | Literal[False]:
        body_text = _body_jsonb_text(body)
        write_deadline.check("a control-state revive")
        with pg.send_check(lambda: write_deadline.check("a control-state revive")):
            row = await pg.fetchrow(
                REVIVE, key, tombstone.rev, tombstone.gen, by, gen, body_text, TOMBSTONE_BODY
            )
        if row is not None:
            return int(row["rev"])
        now = await self._read_raw(key)
        return tombstone.rev + 1 if now is not None and now.gen == gen else False

    async def cas(self, key: str, rev: int, gen: str, body: dict[str, Any]) -> bool:
        check_key(key)
        _reject_tombstone_body(body)
        body_text = _body_jsonb_text(body)
        write_deadline.check("a control-state write")
        with pg.send_check(lambda: write_deadline.check("a control-state write")):
            return (
                await pg.fetchrow(
                    UPDATE, key, rev, gen, secrets.token_hex(8), body_text, TOMBSTONE_BODY
                )
                is not None
            )

    async def delete_if(self, key: str, rev: int, gen: str, *, term: Any = None) -> bool:
        """Tombstone while the row is at `rev` and `gen`. A sweep's delete (a captured
        `term`) is additionally fenced by that term in the same statement: when the term
        has ended, the fence matches no row and the read-back decides — a live key (the
        new leader's) answers False, the row stays live. A feature's delete is not
        leader-only code: no captured term (None) sends the unfenced statement, and
        `election_fence.UNFENCED` (`on` mode's term) rides the fenced statement with
        its unfenced arg true — true for every term, so it deletes without reading a
        token. `NO_TERM` is neither: fenced with no token, it matches no row."""
        check_key(key)
        write_deadline.check("a control-state delete")
        args: tuple[Any, ...] = (key, rev, gen, TOMBSTONE_BODY, TOMBSTONE_BODY)
        with pg.send_check(lambda: write_deadline.check("a control-state delete")):
            if term is None:
                row = await pg.fetchrow(TOMBSTONE_UPDATE, *args)
            else:
                row = await pg.fetchrow(TOMBSTONE_UPDATE_FENCED, *args, not term.fenced, term.token)
        if row is not None:
            return True
        return await self.read(key) is None
