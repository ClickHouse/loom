"""Versioned control state: one JSON document per key, changed by compare-and-set.

A feature that has to change several values together, or has to order a change against a
reader that may not have seen it yet, keeps its control state as one document per subject here
instead of a lease and a row per value. `key` names the feature and its subject
(`<feature>:<subject>` or `<feature>/<subject>`; the prefix is the feature's), `body` is the
feature's whole state for the subject, `rev` the document's version, `gen` its incarnation and
`by` a nonce of the write that made it. A change reads the document, decides the new body from
what it read and writes it with one compare-and-set on `(rev, gen)`: of two writers that read
one value one lands, the other reads again and decides again (`mutate`). `rev` is the fence a
reader of the key waits on, never a clock. Nothing here knows what a body holds.

`gen` is a random hex set when the key is created and carried unchanged by every
compare-and-set. A key deleted and created again is another document, so a conditional write
or delete that read the earlier incarnation cannot match the new one even though its `rev`
starts again at 1.

`mutate` retries a decision when a write does not read back as landed. A compare-and-set sent
through Keeper can land and be superseded by another writer before its read-back observes it,
and a lost create answer retried by the driver can find its own key at revision 1; in both
cases `mutate` calls `decide` again on a key that already holds its write's effect. `decide`
must therefore be a function of the key as read alone: re-deciding after its own write landed
returns `keep` (or the same body and answer), so the change applies once. A lost answer is not
a lost write only where the answer is observed.

One contract, two backends, chosen once by the storage authority (`pg.enabled()`, as
`server/knowledge/store/documents.py` picks `pg_documents`; `control_state()`):

- ClickHouse authority: `KeeperControlState`, a key of the KeeperMap table
  `loom.control_state` (migration 248) under `keeper_map_strict_mode = 1`, the way
  `server/core/leases.py` takes a lease and `KeeperLeases.try_claim`
  (`server/tasks/store/repo.py`) raises `fence`: Keeper checks the znode version in the same
  multi-op as the write. ClickHouse-only and Lite (chDB embeds a Keeper, `server/core/chdb.py`)
  run it, and a ClickHouse-authority server opens no Postgres connection.
- Postgres authority: `pg_control_state.PgControlState`, a row of `loom.control_state`
  (pg migration 051) with `UPDATE … WHERE rev = $n AND gen = $m`, imported only under
  `pg.enabled()`.

Both promise what `ControlStore` says; everything above (`mutate`, the features) is written
once. A write answers whether this call's write landed, read back by its nonce where the
backend cannot say; a lost race is an answer and any other error is raised.
"""

from __future__ import annotations

import asyncio
import json
import random
import secrets
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Protocol

from server.core import pg
from server.core.errors import OverloadedError

TABLE = "loom.control_state"

_STRICT = "SETTINGS keeper_map_strict_mode = 1"
READ = f"SELECT key, rev, by, gen, body FROM {TABLE}"
INSERT = (
    f"INSERT INTO {TABLE} (key, rev, by, gen, body) {_STRICT}, async_insert = 0 "
    "VALUES ({key:String}, 1, {by:String}, {gen:String}, {body:String})"
)
# The version and incarnation test sits in the WHERE: it is evaluated on the znode version the
# write checks, so a write that read an older value or another incarnation changes nothing.
UPDATE = (
    f"ALTER TABLE {TABLE} UPDATE rev = rev + 1, by = {{by:String}}, body = {{body:String}} "
    f"WHERE key = {{key:String}} AND rev = {{rev:UInt64}} AND gen = {{gen:String}} {_STRICT}"
)
DELETE = (
    f"ALTER TABLE {TABLE} DELETE "
    f"WHERE key = {{key:String}} AND rev = {{rev:UInt64}} AND gen = {{gen:String}} {_STRICT}"
)

# How often a change decides again after the key moved under it before it answers OVERLOADED.
ATTEMPTS = 30  # not a setting: bounds a loop that only repeats while other writers win
# The pause after a lost write, drawn up to this many seconds times the attempt's number.
PAUSE_S = 0.02  # not a setting: spreads the writers that lost together
# One leader sweep pass stops after this many documents or this many seconds; the next pass
# continues from the start of the prefixes.
SWEEP_DEAD_MAX_DOCS = 100  # not a setting: bounds one pass off the heartbeat
SWEEP_DEAD_BUDGET_S = 1.0  # not a setting: bounds one pass off the heartbeat


def key_exists(e: BaseException) -> bool:
    return "Node exists" in str(e)


def lost_race(e: BaseException) -> bool:
    return "Bad version" in str(e) or "No node" in str(e)


@dataclass(frozen=True)
class Versioned:
    """A key as one read returned it: `rev` is its version, `gen` its incarnation, `by` the
    nonce of the write that made it, `body` the feature's state."""

    key: str
    rev: int
    gen: str
    by: str
    body: dict[str, Any]


class ControlStore(Protocol):
    """What a backend promises. Each write is atomic with its version and incarnation test."""

    async def read(self, key: str) -> Versioned | None:
        """The key as it reads now, None when it holds none."""
        ...

    async def read_prefix(self, prefix: str, *, limit: int | None = None) -> list[Versioned]:
        """Every key that starts with `prefix` (up to `limit`), sorted by key."""
        ...

    async def create(self, key: str, body: dict[str, Any]) -> bool:
        """Make the key at revision 1 with a fresh `gen`; False when there is one."""
        ...

    async def cas(self, key: str, rev: int, gen: str, body: dict[str, Any]) -> bool:
        """Replace the body of `key` while it is at `rev` and `gen`, raising `rev` by one; True
        when this write landed, False when the key had moved on, is gone or is another
        incarnation. A caller that decides again after False must decide idempotently from the
        key it reads next: this write may have landed and been superseded."""
        ...

    async def delete_if(self, key: str, rev: int, gen: str) -> bool:
        """Delete the key while it is at `rev` and `gen`; True when it is gone (whoever
        deleted it)."""
        ...


class Keyed(Protocol):
    """What `mutate` asks of a backend: the read and the two writes of a key."""

    async def read(self, key: str) -> Versioned | None: ...

    async def create(self, key: str, body: dict[str, Any]) -> bool: ...

    async def cas(self, key: str, rev: int, gen: str, body: dict[str, Any]) -> bool: ...


def control_state(ch: Any = None) -> ControlStore:
    """The backend of this deployment's storage authority, chosen where the server starts."""
    if pg.enabled():
        from server.core.pg_control_state import PgControlState

        return PgControlState()
    return KeeperControlState(ch)


def _versioned(r: dict[str, Any]) -> Versioned:
    return Versioned(
        str(r["key"]), int(r["rev"]), str(r["gen"]), str(r["by"]), json.loads(str(r["body"]))
    )


def _nonce() -> str:
    return secrets.token_hex(8)


def _client(ch: Any) -> Any:
    if ch is not None:
        return ch
    from server.core.ch import get_client

    return get_client()


class KeeperControlState:
    """The statements over `loom.control_state` as a KeeperMap table, through one client."""

    def __init__(self, ch: Any = None) -> None:
        self._arg = ch

    @property
    def ch(self) -> Any:
        return _client(self._arg)

    async def read(self, key: str) -> Versioned | None:
        from server.core.ch import sequential_reads

        with sequential_reads():
            row = await self.ch.query_one(f"{READ} WHERE key = {{key:String}}", {"key": key})
        return None if row is None else _versioned(row)

    async def read_prefix(self, prefix: str, *, limit: int | None = None) -> list[Versioned]:
        from server.core.ch import sequential_reads

        sql = f"{READ} WHERE startsWith(key, {{prefix:String}})"
        params: dict[str, Any] = {"prefix": prefix}
        if limit is not None:
            sql += " LIMIT {limit:UInt64}"
            params["limit"] = int(limit)
        with sequential_reads():
            rows = await self.ch.query_all(sql, params)
        return sorted((_versioned(r) for r in rows), key=lambda v: v.key)

    async def create(self, key: str, body: dict[str, Any]) -> bool:
        """An insert whose answer was lost reads back as ours. `Node exists` also reads back:
        the driver's retry of an insert that landed sees its own `(rev, by, gen)` and answers
        True; a key someone else created answers False."""
        by = _nonce()
        gen = _nonce()
        params = {"key": key, "by": by, "gen": gen, "body": json.dumps(body, sort_keys=True)}
        try:
            await self.ch.execute(INSERT, params=params)
            return True
        except Exception as e:
            now = await self.read(key)
            if now is not None and (now.rev, now.by, now.gen) == (1, by, gen):
                return True
            if key_exists(e):
                return False
            raise

    async def cas(self, key: str, rev: int, gen: str, body: dict[str, Any]) -> bool:
        """Landed when the key reads back at `rev + 1` with this write's nonce and `gen`.
        Where it has moved past `rev + 1` the write may have landed and been replaced since: the
        caller reads again and decides again from what is there, so `decide` must be idempotent
        given the key as read."""
        by = _nonce()
        params = {
            "key": key,
            "rev": rev,
            "gen": gen,
            "by": by,
            "body": json.dumps(body, sort_keys=True),
        }
        try:
            await self.ch.execute(UPDATE, params=params)
        except Exception as e:
            if not lost_race(e):
                now = await self.read(key)
                if now is not None and (now.rev, now.by, now.gen) == (rev + 1, by, gen):
                    return True
                raise
        now = await self.read(key)
        return now is not None and (now.rev, now.by, now.gen) == (rev + 1, by, gen)

    async def delete_if(self, key: str, rev: int, gen: str) -> bool:
        try:
            await self.ch.execute(DELETE, params={"key": key, "rev": rev, "gen": gen})
        except Exception as e:
            if not lost_race(e):
                raise
        return await self.read(key) is None


@dataclass(frozen=True)
class Change[T]:
    """What a decision hands back: the new body (None writes nothing) and the call's answer."""

    body: dict[str, Any] | None
    result: T


@dataclass(frozen=True)
class Done[T]:
    """The answer of a change, and the key's revision after it: this call's write, or the
    revision it found when it had nothing to write."""

    result: T
    rev: int


def write[T](body: dict[str, Any], result: T) -> Change[T]:
    return Change(body, result)


def keep[T](result: T) -> Change[T]:
    return Change(None, result)


async def mutate[T](
    state: Keyed,
    key: str,
    decide: Callable[[Versioned | None], Awaitable[Change[T]]],
    *,
    before_write: Callable[[], None] | None = None,
) -> Done[T]:
    """Change `key`: read it, `decide` the new body, write it with one compare-and-set on the
    `rev` and `gen` read (a create when there is no key). A write that lost to another writer's
    decides again from the key as it is then; `OverloadedError` (retry) when it keeps losing.

    `decide` must be a function of the key as read alone: re-deciding after a write of its own
    landed (a third writer superseded it before the read-back, or a driver retried a lost
    create answer) is a no-op — `keep`, or the same body and answer — so the change applies
    once. `decide` runs between the read and the write and may wait on anything: what it saw is
    only used if the key is still at the `rev` and `gen` it was read at when the write lands.
    `before_write` is called before each write is sent, for a caller that must know the write
    may land from there on whatever the answer."""
    for attempt in range(ATTEMPTS):
        cur = await state.read(key)
        change = await decide(cur)
        if change.body is None:
            return Done(change.result, cur.rev if cur is not None else 0)
        if before_write is not None:
            before_write()
        if cur is None:
            landed, rev = await state.create(key, change.body), 1
        else:
            landed, rev = await state.cas(key, cur.rev, cur.gen, change.body), cur.rev + 1
        if landed:
            return Done(change.result, rev)
        await asyncio.sleep(random.uniform(0.0, PAUSE_S * min(attempt + 1, 10)))
    raise OverloadedError("a control key is being changed by other writers; retry", retry_after_s=5)


# Keys their feature lets die: per key prefix, whether a document is dead. Registered by the
# feature when it is imported; the leader's sweep (`server/core/instances.py`) calls them.
_DEAD: dict[str, Callable[[Versioned], Awaitable[bool]]] = {}


def register_dead(prefix: str, is_dead: Callable[[Versioned], Awaitable[bool]]) -> None:
    """The keys under `prefix` that `is_dead` names are deleted by `sweep_dead`."""
    _DEAD[prefix] = is_dead


def dead_prefixes() -> bool:
    """Whether any feature registered a dead-key predicate for `sweep_dead`."""
    return bool(_DEAD)


async def sweep_dead(
    ch: Any = None,
    *,
    max_docs: int = SWEEP_DEAD_MAX_DOCS,
    budget_s: float = SWEEP_DEAD_BUDGET_S,
) -> int:
    """Delete the dead documents of every registered feature, at the revision and incarnation
    read (a key written meanwhile is left for the next sweep); the number deleted. One call
    examines at most `max_docs` documents and stops after `budget_s` seconds, so the next pass
    continues on the leader's next prune rather than stalling a heartbeat."""
    state = control_state(ch)
    deadline = time.monotonic() + budget_s
    deleted = 0
    seen = 0
    for prefix, is_dead in list(_DEAD.items()):
        if seen >= max_docs or time.monotonic() >= deadline:
            break
        docs = await state.read_prefix(prefix, limit=max_docs - seen)
        for doc in docs:
            if seen >= max_docs or time.monotonic() >= deadline:
                break
            seen += 1
            if await is_dead(doc) and await state.delete_if(doc.key, doc.rev, doc.gen):
                deleted += 1
    return deleted


__all__ = [
    "TABLE",
    "Change",
    "ControlStore",
    "Done",
    "KeeperControlState",
    "Versioned",
    "control_state",
    "dead_prefixes",
    "keep",
    "key_exists",
    "lost_race",
    "mutate",
    "register_dead",
    "sweep_dead",
    "write",
]
