"""Versioned control state: one JSON document per key, changed by compare-and-set.

A feature that has to change several values together, or has to order a change against a
reader that may not have seen it yet, keeps its control state as one document per subject here
instead of a lease and a row per value. `key` names the feature and its subject
(`<feature>:<subject>` or `<feature>/<subject>`; the prefix is the feature's), `body` is the
feature's whole state for the subject, `rev` the document's version, `gen` its incarnation and
`by` a nonce of the live write that made it (a delete keeps the nonce of the value it
replaces, so a tombstone names the write it superseded). A change reads the document,
decides the new body from what it read and writes it with one compare-and-set on
`(rev, gen)`: of two writers that read
one value one lands, the other reads again and decides again (`mutate`). `rev` is the fence a
reader of the key waits on, never a clock. Nothing here knows what a body holds.

`gen` is a random hex set when the key is created (or revived) and carried unchanged by every
compare-and-set. A delete is logical: `delete_if` writes a tombstone body
(`TOMBSTONE_BODY`, the reserved `{"__tombstone__": true}` flag) at `rev + 1` with the same
`gen` instead of removing the row, so the physical key is never recreated and `rev` never
restarts. `read` and `read_prefix` skip tombstones (`read` answers None); a conditional write
or delete never matches a tombstone. `create` revives a tombstoned key by compare-and-set from
the tombstone's `rev` and `gen` with a new `gen` and `rev = tombstone rev + 1`, so a key
deleted and created again is another document whose revision is past the first one.

`mutate` retries a decision when a write does not read back as landed. A compare-and-set sent
through Keeper can land and be superseded by another writer before its read-back observes it,
and a lost create answer retried by the driver can find its own key at revision 1; in both
cases `mutate` calls `decide` again on a key that already holds its write's effect. `decide`
must therefore be a function of the key as read alone: re-deciding after its own write landed
returns `keep` (or the same body and answer), so the change applies once. A lost answer is not
a lost write only where the answer is observed. `mutate` writes nothing when `decide` returns
`keep` or a body equal to the one it read, and answers the revision it read.

One contract, two backends, chosen once by the storage authority (`pg.enabled()`, as
`server/knowledge/store/documents.py` picks `pg_documents`; `control_state()`):

- ClickHouse authority: `KeeperControlState`, a key of the KeeperMap table
  `loom.control_state` (the `control_state` migration in `schemas/migrations`) under
  `keeper_map_strict_mode = 1`, the way `server/core/leases.py` takes a lease and
  `KeeperLeases.try_claim` (`server/tasks/store/repo.py`) raises `fence`: Keeper checks the
  znode version in the same multi-op as the write. ClickHouse-only and Lite (chDB embeds a
  Keeper, `server/core/chdb.py`) run it, and a ClickHouse-authority server opens no Postgres
  connection.
- Postgres authority: `pg_control_state.PgControlState`, a row of `loom.control_state`
  (the `control_state` migration in `schemas/pg_migrations`) with
  `UPDATE … WHERE rev = $n AND gen = $m`, imported only under `pg.enabled()`.

Both promise what `ControlStore` says; everything above (`mutate`, the features) is written
once. A compare-and-set, delete or revive answers whether this call's write landed, read back
by its nonce where the backend cannot say; `create` answers the revision it wrote (1, or the
tombstone's revision + 1 for a revive), or False when a live key is there. A lost race is an
answer and any other error is raised.

A key is checked (`check_key`) before either store is reached, so both refuse the same keys with
the same `ValueError`. A document over `DOC_INLINE_BYTES` of JSON text goes to ClickHouse as an
external table, not a bound value, which its form field limit (128 KiB) would refuse; neither
store has a size limit of Loom's.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import random
import secrets
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Literal, Protocol

from clickhouse_connect.driver.external import ExternalData

from server.core import pg, write_deadline
from server.core.errors import OverloadedError

log = logging.getLogger(__name__)

# The reserved body a delete writes: `delete_if` posts it at `rev + 1` with the same `gen`,
# keeping the row (and the Keeper znode) so a physical key is never recreated. A feature body
# equal to it is refused (`ValueError`).
TOMBSTONE_BODY: dict[str, Any] = {"__tombstone__": True}
TOMBSTONE_JSON = json.dumps(TOMBSTONE_BODY, sort_keys=True)

_STRICT = "SETTINGS keeper_map_strict_mode = 1"
READ = "SELECT key, rev, by, gen, body FROM loom.control_state"
# `insert_keeper_max_retries = 0`: the KeeperMap sink would otherwise retry its create multi
# inside the server after a Keeper connection loss, and a retry of a create that landed answers
# `Node exists`; with it off, `Node exists` on the one attempt `create` sent means the key was
# already there, and a lost answer surfaces as another error (state (c) of `create`).
INSERT = (
    f"INSERT INTO loom.control_state (key, rev, by, gen, body) {_STRICT}, async_insert = 0, "
    "insert_keeper_max_retries = 0 "
    "VALUES ({key:String}, 1, {by:String}, {gen:String}, {body:String})"
)
# The version and incarnation test sits in the WHERE: it is evaluated on the znode version the
# write checks, so a write that read an older value or another incarnation changes nothing.
# The tombstone term keeps a compare-and-set from matching a deleted key. The three mutating
# statements below spell out the table name so the static ClickHouse mutation inventory
# (`tests/unit/test_clickhouse_mutation_inventory.py`) sees these KeeperMap writes.
UPDATE = (
    "ALTER TABLE loom.control_state UPDATE rev = rev + 1, by = {by:String}, body = {body:String} "
    f"WHERE key = {{key:String}} AND rev = {{rev:UInt64}} AND gen = {{gen:String}} "
    f"AND body != {{tombstone:String}} {_STRICT}"
)
# A create revives a tombstoned key: a new generation at the tombstone's revision + 1.
REVIVE = (
    "ALTER TABLE loom.control_state UPDATE rev = rev + 1, by = {by:String}, gen = {gen:String}, "
    f"body = {{body:String}} "
    f"WHERE key = {{key:String}} AND rev = {{rev:UInt64}} AND gen = {{old_gen:String}} "
    f"AND body = {{tombstone:String}} {_STRICT}"
)
# delete_if writes the tombstone at rev + 1 with the same generation; never over a tombstone.
TOMBSTONE_UPDATE = (
    "ALTER TABLE loom.control_state UPDATE rev = rev + 1, body = {body:String} "
    f"WHERE key = {{key:String}} AND rev = {{rev:UInt64}} AND gen = {{gen:String}} "
    f"AND body != {{tombstone:String}} {_STRICT}"
)

# A document of more than `DOC_INLINE_BYTES` bytes of text is not bound as a value: ClickHouse
# refuses a bound value (a form field of the request) over `http_max_field_value_size`, 128 KiB
# by default, however small the document is for Keeper (a 134,000-character body, or 15,000
# emoji whose JSON escapes come to about 180 KB, are refused by the server). It is sent as an
# external table, a file part of the request that no field limit meets, and the statement reads
# it as `control_doc`: the same write, the same `WHERE` on `rev` and `gen`, with the body taken
# from the table instead of a bound value.
INSERT_DOC = (
    "INSERT INTO loom.control_state (key, rev, by, gen, body) "
    "SELECT {key:String}, 1, {by:String}, {gen:String}, body FROM control_doc "
    f"{_STRICT}, async_insert = 0, insert_keeper_max_retries = 0"
)
UPDATE_DOC = (
    "ALTER TABLE loom.control_state UPDATE rev = rev + 1, by = {by:String}, "
    "body = (SELECT body FROM control_doc) "
    f"WHERE key = {{key:String}} AND rev = {{rev:UInt64}} AND gen = {{gen:String}} "
    f"AND body != {{tombstone:String}} {_STRICT}"
)
REVIVE_DOC = (
    "ALTER TABLE loom.control_state UPDATE rev = rev + 1, by = {by:String}, gen = {gen:String}, "
    "body = (SELECT body FROM control_doc) "
    f"WHERE key = {{key:String}} AND rev = {{rev:UInt64}} AND gen = {{old_gen:String}} "
    f"AND body = {{tombstone:String}} {_STRICT}"
)
# The text length (ASCII: non-ASCII is escaped) from which a document goes as `control_doc`;
# half the server's default field limit, so a changed default or the other bound values of the
# statement never put an inline document over it.
DOC_INLINE_BYTES = 64 * 1024  # not a setting: the largest document bound inline
# The longest key, in UTF-8 bytes: Postgres cannot index a longer one (a btree row is 2704 bytes
# at most, and a key that does not compress fails at about 2.6 KB), ClickHouse refuses a key
# that fills its form field (128 KiB), and no feature's key is a tenth of it.
MAX_KEY_BYTES = 1024  # not a setting: the longest document key, the same on both stores

# How often a change decides again after the key moved under it before it answers OVERLOADED.
ATTEMPTS = 30  # not a setting: bounds a loop that only repeats while other writers win
# The pause after a lost write, drawn up to this many seconds times the attempt's number.
PAUSE_S = 0.02  # not a setting: spreads the writers that lost together


def key_exists(e: BaseException) -> bool:
    return "Node exists" in str(e)


def lost_race(e: BaseException) -> bool:
    return "Bad version" in str(e) or "No node" in str(e)


def is_tombstone(body: Any) -> bool:
    """Whether `body` is the reserved tombstone written by `delete_if`.

    The check is exact on the JSON value: only the single boolean `true` flag matches, so a
    body such as `{"__tombstone__": 1}` is an ordinary feature body and agrees with both
    backends' exact JSON comparison.
    """
    return (
        isinstance(body, dict)
        and len(body) == 1
        and type(body.get("__tombstone__")) is bool
        and body.get("__tombstone__") is True
    )


def check_key(key: str) -> None:
    """Refuse, before either store is reached, a key the two stores do not treat alike: one
    with a NUL character (KeeperMap stores it, a Postgres text column refuses it with
    SQLSTATE 22021), a lone surrogate (no UTF-8 encoding: Postgres refuses it with 22000,
    ClickHouse's driver with a 422, and KeeperMap would store another string's escape) or
    more than `MAX_KEY_BYTES` bytes (Postgres refuses an index row over 2704 bytes, ClickHouse
    a field over 128 KiB). The same `ValueError` whichever store the deployment runs, for a
    write, a read, a delete and the prefix or cursor of a prefix selector. What both stores
    accept alike stays accepted: the empty key, control characters, `/`, any other text."""
    if "\x00" in key:
        why = "holds a NUL character"
    elif _unencodable(key):
        why = "holds a lone surrogate (not UTF-8 text)"
    elif len(key.encode("utf-8")) > MAX_KEY_BYTES:
        why = f"is longer than {MAX_KEY_BYTES} bytes"
    else:
        return
    raise ValueError(f"a control-state key {why}")


def _reject_tombstone_body(body: dict[str, Any]) -> None:
    if is_tombstone(body):
        raise ValueError("the reserved tombstone body cannot be written as a feature body")


def _unencodable(text: str) -> bool:
    """Whether `text` has no UTF-8 encoding: it holds a lone surrogate. Postgres refuses such
    text (SQLSTATE 22000), and on KeeperMap `json.dumps` writes it as an ASCII escape that
    reads the same as the escape of another string (`"\\ud800\\udc00"` and `chr(0x10000)`
    serialize alike), so two distinct keys would collapse into one."""
    if text.isascii():
        return False
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return True
    return False


def _validate_body(value: Any, path: str = "$") -> None:
    """Refuse what a JSON control-state document cannot round-trip: an object key that is
    not a string (JSON stringifies keys, so a typed key never compares equal to its
    read-back), a non-finite number (NaN or Infinity, which no JSON number holds) and a
    string, as a value or as an object key, that holds a NUL character (KeeperMap stores
    it, a Postgres text column refuses it with SQLSTATE 22P05, so one backend would accept
    what the other refuses) or a lone surrogate (text with no UTF-8 encoding: Postgres refuses
    it with SQLSTATE 22000, and KeeperMap would store it as an escape that another string's
    escape equals). All are refused at any depth with a `ValueError` naming the path of the
    offending key or value, before a body is compared or written."""
    if isinstance(value, str):
        if "\x00" in value:
            raise ValueError(f"control-state body string at {path} holds a NUL character")
        if _unencodable(value):
            raise ValueError(
                f"control-state body string at {path} holds a lone surrogate (not UTF-8 text)"
            )
        return
    if isinstance(value, bool) or value is None:
        return
    if isinstance(value, (int, float)):
        if isinstance(value, float) and not math.isfinite(value):
            raise ValueError(f"control-state body number at {path} is not finite: {value!r}")
        return
    if isinstance(value, dict):
        for k, v in value.items():
            key_path = (
                f"{path}.{k}" if isinstance(k, str) and k.isidentifier() else f"{path}[{k!r}]"
            )
            if not isinstance(k, str):
                raise ValueError(
                    f"control-state body object key at {key_path} must be a string, "
                    f"got {type(k).__name__}"
                )
            if "\x00" in k:
                raise ValueError(
                    f"control-state body object key at {key_path} holds a NUL character"
                )
            if _unencodable(k):
                raise ValueError(
                    f"control-state body object key at {key_path} holds a lone surrogate "
                    "(not UTF-8 text)"
                )
            _validate_body(v, key_path)
        return
    if isinstance(value, list):
        for i, v in enumerate(value):
            _validate_body(v, f"{path}[{i}]")
        return
    raise TypeError(f"not a JSON body value at {path}: {type(value).__name__}")


def _landed(now: Versioned | None, rev: int, by: str, gen: str) -> bool:
    """Whether the key as read back after a compare-and-set on `rev` and `gen` carries
    evidence that this write landed: at `rev + 1` with this write's nonce, or a tombstone
    of this incarnation past `rev + 1` that keeps this write's nonce. A delete keeps the
    nonce of the value it replaced, so a tombstone naming this write proves this write
    was the value the delete superseded; the caller must still be told it landed, or a
    change deciding again would create the key again and revive the deleted one. A
    tombstone naming another writer (another writer's compare-and-set landed at
    `rev + 1`, then a delete tombstoned it at `rev + 2`), a live key past `rev + 1`,
    another incarnation or no key at all answers not landed: the caller reads again and
    decides again from what is there, so `decide` must be idempotent given the key as read."""
    if now is None:
        return False
    if (now.rev, now.by, now.gen) == (rev + 1, by, gen):
        return True
    return now.rev > rev + 1 and now.by == by and now.gen == gen and is_tombstone(now.body)


@dataclass(frozen=True)
class Versioned:
    """A key as one read returned it: `rev` is its version, `gen` its incarnation, `by` the
    nonce of the last live write that made it (a tombstone keeps the replaced write's), `body`
    the feature's state."""

    key: str
    rev: int
    gen: str
    by: str
    body: dict[str, Any]


class ControlStore(Protocol):
    """What a backend promises. Each write is atomic with its version and incarnation test."""

    async def read(self, key: str) -> Versioned | None:
        """The key as it reads now, None when it holds none or is tombstoned."""
        ...

    async def read_prefix(
        self, prefix: str, *, limit: int | None = None, after_key: str | None = None
    ) -> list[Versioned]:
        """Every live key that starts with `prefix` (up to `limit`), sorted by key, after
        `after_key` (exclusive) when given; tombstones are skipped."""
        ...

    async def create(self, key: str, body: dict[str, Any]) -> int | Literal[False]:
        """Make the key at revision 1 with a fresh `gen`, or revive a tombstoned key at its
        tombstone's revision + 1 with a fresh `gen`. The revision written (1, or the tombstone's
        revision + 1), or False when a live key is there. False can also mean this call's
        create or revive landed and a later incarnation superseded it before the read-back;
        as with `cas`, a caller deciding again must decide idempotently from the key it
        reads next."""
        ...

    async def cas(self, key: str, rev: int, gen: str, body: dict[str, Any]) -> bool:
        """Replace the body of a live `key` while it is at `rev` and `gen`, raising `rev` by
        one; True when this write landed, False when the key had moved on, is gone or is
        another incarnation. A tombstone is never matched. A caller that decides again after
        False must decide idempotently from the key it reads next: this write may have landed
        and been superseded."""
        ...

    async def delete_if(self, key: str, rev: int, gen: str) -> bool:
        """Tombstone a live `key` at `rev + 1` (same `gen`) while it is at `rev` and `gen`;
        True when it is gone (tombstoned by this write or an earlier one). A tombstone is
        never matched."""
        ...


class Keyed(Protocol):
    """What `mutate` asks of a backend: the read and the two writes of a key."""

    async def read(self, key: str) -> Versioned | None: ...

    async def create(self, key: str, body: dict[str, Any]) -> int | Literal[False]:
        """As `ControlStore.create`: False can also mean this write landed and was
        superseded before the read-back."""
        ...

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


def _with_body(
    inline: str, doc: str, params: dict[str, Any], text: str
) -> tuple[str, dict[str, Any], dict[str, Any]]:
    """The statement, its bound values and the extra arguments of the call that writes `text`:
    bound as `body` up to `DOC_INLINE_BYTES`, above it as the external table `control_doc`
    (one `RawBLOB` row: the text as it is, whole)."""
    if len(text) <= DOC_INLINE_BYTES:
        return inline, {**params, "body": text}, {}
    table = ExternalData(
        file_name="control_doc", data=text.encode("utf-8"), fmt="RawBLOB", structure=["body String"]
    )
    return doc, params, {"external_data": table}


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

    async def _read_raw(self, key: str) -> Versioned | None:
        from server.core.ch import decision_reads, sequential_reads

        check_key(key)
        with sequential_reads(), decision_reads():
            row = await self.ch.query_one(f"{READ} WHERE key = {{key:String}}", {"key": key})
        return None if row is None else _versioned(row)

    async def read(self, key: str) -> Versioned | None:
        now = await self._read_raw(key)
        return None if now is None or is_tombstone(now.body) else now

    async def read_prefix(
        self, prefix: str, *, limit: int | None = None, after_key: str | None = None
    ) -> list[Versioned]:
        from server.core.ch import decision_reads, sequential_reads

        check_key(prefix)
        if after_key is not None:
            check_key(after_key)
        sql = f"{READ} WHERE startsWith(key, {{prefix:String}}) AND body != {{tombstone:String}}"
        params: dict[str, Any] = {"prefix": prefix, "tombstone": TOMBSTONE_JSON}
        if after_key is not None:
            sql += " AND key > {after:String}"
            params["after"] = after_key
        sql += " ORDER BY key"
        if limit is not None:
            sql += " LIMIT {limit:UInt64}"
            params["limit"] = int(limit)
        with sequential_reads(), decision_reads():
            rows = await self.ch.query_all(sql, params)
        live = []
        for r in rows:
            v = _versioned(r)
            if not is_tombstone(v.body):
                live.append(v)
        return sorted(live, key=lambda v: v.key)

    async def create(self, key: str, body: dict[str, Any]) -> int | Literal[False]:
        """Create `key` with `body`, one write at most.

        The key is read first. (1) A tombstone: the create revives it by compare-and-set from
        that revision and generation, with a new `gen`; the revive answers the revision
        written, or False when another writer moved the key first (a lost race), and a
        replay of it by the client library lands nothing a second time, because the
        compare-and-set no longer matches. (2) A live key: False, nothing sent. (3) No key: an
        insert. Its answer is (a) success: revision 1; (b) an error, `Node exists` included.
        Neither is trusted to say whether this insert landed: the client library may resend
        a request on its own (clickhouse-connect 1.9 resends once after a dropped
        connection whatever `query_retries` says; each resend runs the block's check at the
        HTTP session, `ch.checked_attempts`), so a first send that landed answers
        `Node exists` to its resend, and by then other writers may have deleted, revived and
        deleted the key again. (4) A read-back follows (b): a key at this call's `gen` (live,
        or tombstoned by a delete, which keeps `gen`) answers revision 1, the insert landed;
        a live key of another incarnation or a tombstone of another incarnation answers False,
        and a tombstone is never revived after an insert, since this call cannot prove its own
        insert did not land and a revive of that tombstone would write this call's body a
        second time and undo the other writers' delete. `mutate` reads the key again and
        decides again from what is there (`decide` must be idempotent given the key as read),
        and the next create finds the tombstone in step (1). No row and an error that is not
        `Node exists` is raised. The write deadline is checked before the insert, before every
        send the driver makes through `checked_attempts` (its own resends included), and
        before the revive's `ALTER … UPDATE`, which a revive after the deadline never sends.
        False can also mean this call's write landed and a later incarnation superseded it
        before the read-back."""
        from server.core.ch import checked_attempts

        check_key(key)
        _reject_tombstone_body(body)
        by = _nonce()
        gen = _nonce()
        sql, params, extra = _with_body(
            INSERT, INSERT_DOC, {"key": key, "by": by, "gen": gen}, _body_text(body)
        )
        write_deadline.check("a control-state create")
        before = await self._read_raw(key)
        if before is not None:
            if is_tombstone(before.body):
                return await self._revive(key, before, by, gen, body)
            return False
        try:
            # The deadline gates every attempt the client may send internally (a 242
            # retry included), not just the first.
            with checked_attempts(lambda: write_deadline.check("a control-state create")):
                await self.ch.execute(sql, params=params, **extra)
            return 1
        except Exception as e:
            now = await self._read_raw(key)
            if now is not None and now.gen == gen:
                return 1
            if now is not None or key_exists(e):
                return False
            raise

    async def _revive(
        self, key: str, tombstone: Versioned, by: str, gen: str, body: dict[str, Any]
    ) -> int | Literal[False]:
        from server.core.ch import checked_attempts

        sql, params, extra = _with_body(
            REVIVE,
            REVIVE_DOC,
            {
                "key": key,
                "rev": tombstone.rev,
                "old_gen": tombstone.gen,
                "gen": gen,
                "by": by,
                "tombstone": TOMBSTONE_JSON,
            },
            _body_text(body),
        )
        write_deadline.check("a control-state revive")
        written = tombstone.rev + 1
        try:
            # The deadline gates every attempt the client may send internally (a 242
            # retry included), not just the first.
            with checked_attempts(lambda: write_deadline.check("a control-state revive")):
                await self.ch.execute(sql, params=params, **extra)
        except Exception as e:
            if not lost_race(e):
                now = await self._read_raw(key)
                if now is not None and now.gen == gen:
                    return written
                raise
        now = await self._read_raw(key)
        return written if now is not None and now.gen == gen else False

    async def cas(self, key: str, rev: int, gen: str, body: dict[str, Any]) -> bool:
        """Landed when the key reads back at `rev + 1` with this write's nonce and `gen`.
        Where it has moved past `rev + 1` the write may have landed and been replaced since: the
        caller reads again and decides again from what is there, so `decide` must be idempotent
        given the key as read. The read-back reads tombstones too: a delete that lands right
        after this write hides its nonce from `read`, and answering False there would let
        `mutate` create the key again and revive the deleted one."""
        from server.core.ch import checked_attempts

        check_key(key)
        _reject_tombstone_body(body)
        by = _nonce()
        sql, params, extra = _with_body(
            UPDATE,
            UPDATE_DOC,
            {"key": key, "rev": rev, "gen": gen, "by": by, "tombstone": TOMBSTONE_JSON},
            _body_text(body),
        )
        write_deadline.check("a control-state write")
        try:
            # The deadline gates every attempt the client may send internally (a 242
            # retry included), not just the first.
            with checked_attempts(lambda: write_deadline.check("a control-state write")):
                await self.ch.execute(sql, params=params, **extra)
        except Exception as e:
            if not lost_race(e):
                if _landed(await self._read_raw(key), rev, by, gen):
                    return True
                raise
        return _landed(await self._read_raw(key), rev, by, gen)

    async def delete_if(self, key: str, rev: int, gen: str) -> bool:
        """Post a tombstone at `rev + 1` with the same `gen` while the key is at `rev` and
        `gen`, keeping the replaced value's `by` so the tombstone names the write it
        superseded; True when it is gone (tombstoned by this write or an earlier one)."""
        from server.core.ch import checked_attempts

        check_key(key)
        params = {
            "key": key,
            "rev": rev,
            "gen": gen,
            "body": TOMBSTONE_JSON,
            "tombstone": TOMBSTONE_JSON,
        }
        write_deadline.check("a control-state delete")
        try:
            # The deadline gates every attempt the client may send internally (a 242
            # retry included), not just the first.
            with checked_attempts(lambda: write_deadline.check("a control-state delete")):
                await self.ch.execute(TOMBSTONE_UPDATE, params=params)
        except Exception as e:
            if not lost_race(e):
                if await self.read(key) is None:
                    return True
                raise
        return await self.read(key) is None


@contextmanager
def _send_fence(check: Callable[[], None] | None) -> Iterator[None]:
    """`check` (a mutate `before_write`, None for a caller with no fence) also runs at
    dispatch, once the connection is out of the pool, and before every attempt the
    ClickHouse client may send internally (a replica-bound 242 retry included): a lease
    that moved during a pool checkout, a tombstone read or a first attempt still refuses
    the next write. `pg.send_check` and `ch.checked_attempts` each compose it with any
    check already armed (the backend's own deadline fence): both decide."""
    if check is None:
        yield
        return
    from server.core.ch import checked_attempts

    with pg.send_check(check), checked_attempts(check):
        yield


@dataclass(frozen=True)
class Change[T]:
    """What a decision hands back: the new body (None writes nothing; a body equal to the one
    read writes nothing too) and the call's answer."""

    body: dict[str, Any] | None
    result: T


@dataclass(frozen=True)
class Done[T]:
    """The answer of a change, and the key's revision after it: this call's write (`create`
    returns the revision it wrote; a compare-and-set answers its `rev + 1`), or the revision
    it found when it had nothing to write. A compare-and-set that landed and was superseded
    before its read-back answers False and decides again, so the `rev` a change reports can
    be a later writer's: a fence a waiter may over-wait on, never an under-count."""

    result: T
    rev: int


def write[T](body: dict[str, Any], result: T) -> Change[T]:
    return Change(body, result)


def keep[T](result: T) -> Change[T]:
    return Change(None, result)


def _canonical_number(n: int | float) -> int | float:
    """A JSON number in the canonical form both backends round-trip to: KeeperMap stores
    the JSON text and jsonb stores numeric, rendering it without an exponent, so a float
    whose decimal expansion has no fraction reads back as an integer (`1e20` reads back
    as `100000000000000000000`), a floating zero has no sign (`-0.0` reads back as
    `0.0`), an integer stays an integer and a fraction keeps its scale (`1.0` stays
    `1.0`, distinct from `1`)."""
    if isinstance(n, int):
        return n
    if n == 0:
        return 0.0
    text = format(Decimal(str(n)), "f")
    return float(text) if "." in text else int(text)


def _canonical_body(value: Any) -> Any:
    """A JSON body value in the canonical form of `_canonical_number`, object keys
    sorted: applied before a body is compared and before it is written, so the same
    decision is a no-op on both backends whatever number spelling it handed back."""
    if isinstance(value, bool) or value is None or isinstance(value, str):
        return value
    if isinstance(value, (int, float)):
        return _canonical_number(value)
    if isinstance(value, dict):
        return {k: _canonical_body(v) for k, v in sorted(value.items())}
    if isinstance(value, list):
        return [_canonical_body(v) for v in value]
    raise TypeError(f"not a JSON body value: {type(value).__name__}")


class _CanonicalBody(dict[str, Any]):
    """A body already validated and in the canonical form, optionally carrying the JSON
    text its write sends: a backend write entry skips the second validation and
    canonicalization pass over it."""

    __slots__ = ("text",)

    def __init__(self, value: dict[str, Any], text: str | None = None) -> None:
        super().__init__(value)
        self.text = text


def _fast_body_ok(
    value: Any,
    _type: Callable[[object], type] = type,
    _str: type = str,
    _int: type = int,
    _bool: type = bool,
    _float: type = float,
    _dict: type = dict,
    _list: type = list,
    _copysign: Callable[[float, float], float] = math.copysign,
) -> bool:
    """Whether `value` is ready to be dumped as the body's canonical JSON: every object
    key is a plain string and every string (key or value) is NUL-free text with a UTF-8
    encoding, every value a plain JSON value, and every float already in
    the canonical form (`-0.0` and a float from 1e16 up are the ones that change, and a
    non-finite float falls through to the validator). Anything else (a subclass, a
    non-string key, a float to canonicalize) sends the body down the full path."""
    tx = _type(value)
    if tx is _dict:
        for k, v in value.items():
            if _type(k) is not _str or "\x00" in k or (not k.isascii() and _unencodable(k)):
                return False
            tv = _type(v)
            if tv is _dict:
                if not _fast_body_ok(v):
                    return False
            elif tv is _list:
                if not _fast_body_ok(v):
                    return False
            elif tv is _float:
                if v != v or v >= 1e16 or v <= -1e16 or (v == 0.0 and _copysign(1.0, v) < 0):
                    return False
            elif tv is _str:
                if "\x00" in v or (not v.isascii() and _unencodable(v)):
                    return False
            elif not (tv is _int or tv is _bool or v is None):
                return False
        return True
    if tx is _list:
        for v in value:
            tv = _type(v)
            if tv is _dict:
                if not _fast_body_ok(v):
                    return False
            elif tv is _list:
                if not _fast_body_ok(v):
                    return False
            elif tv is _float:
                if v != v or v >= 1e16 or v <= -1e16 or (v == 0.0 and _copysign(1.0, v) < 0):
                    return False
            elif tv is _str:
                if "\x00" in v or (not v.isascii() and _unencodable(v)):
                    return False
            elif not (tv is _int or tv is _bool or v is None):
                return False
        return True
    return False


def _validated_canonical(body: Any) -> Any:
    """`body` validated, and in the canonical form of `_canonical_number` when a number
    needed rewriting: one walk, and a body already in that form is returned as it is.
    `_fast_body_ok` checks every object key, value type and float in one pass; anything it
    does not accept goes through `_validate_body` (whose refusals name the path) and
    `_canonical_body`."""
    if _fast_body_ok(body):
        return body
    _validate_body(body)
    return _canonical_body(body)


def _body_text(body: dict[str, Any]) -> str:
    """The JSON text a Keeper write sends for `body`: validated, canonical numbers, sorted
    keys, the text cached on a body `mutate` prepared."""
    if isinstance(body, _CanonicalBody):
        if body.text is not None:
            return body.text
        return json.dumps(body, sort_keys=True, check_circular=False)
    canonical = _validated_canonical(body)
    return json.dumps(canonical, sort_keys=True, check_circular=False)


def _body_jsonb_text(body: dict[str, Any]) -> str:
    """The JSON text a Postgres write sends for `body`: validated and canonical; jsonb
    stores the value, not the text, so keys need no order and the text can stay compact."""
    if isinstance(body, _CanonicalBody):
        if body.text is not None:
            return body.text
        return json.dumps(body, separators=(",", ":"), ensure_ascii=False, check_circular=False)
    canonical = _validated_canonical(body)
    return json.dumps(canonical, separators=(",", ":"), ensure_ascii=False, check_circular=False)


def _canonical_json(value: Any) -> str:
    """The canonical JSON text of a body read back from a backend, for comparing a
    decision's body with the body read: the same shape the canonical form writes, so two
    bodies compare equal when their canonical forms are the same document."""
    if not _fast_body_ok(value):
        value = _canonical_body(value)
    return json.dumps(value, sort_keys=True, check_circular=False)


async def mutate[T](
    state: Keyed,
    key: str,
    decide: Callable[[Versioned | None], Awaitable[Change[T]]],
    *,
    before_write: Callable[[], None] | None = None,
) -> Done[T]:
    """Change `key`: read it, `decide` the new body, write it with one compare-and-set on the
    `rev` and `gen` read (a create when there is no key, or a revive of a tombstone). A write
    that lost to another writer's decides again from the key as it is then; `OverloadedError`
    (retry) when it keeps losing.

    `decide` must be a function of the key as read alone: re-deciding after a write of its own
    landed (a third writer superseded it before the read-back, or a driver retried a lost
    create answer) is a no-op — `keep`, or the same body and answer — so the change applies
    once. A body equal to the current body is a no-op too: nothing is written and the answer
    carries the revision read. Bodies compare and write in the canonical form both backends
    round-trip to: the number jsonb and KeeperMap both read back (`1e20` as the integer
    `100000000000000000000`, a floating zero `0.0` without sign, `1.0` still a float
    distinct from `1`), while a boolean is never a number. Integral floats come back as
    integers: from `1e16` up the read-back type is `int` (`1e15` stays a float).
    `decide` runs between the read
    and the write and may wait on
    anything: what it saw is only used if the key is still at the `rev` and `gen` it was read
    at when the write lands. The body read is snapshotted before `decide`, so a decision may
    edit the object it was handed in place: the comparison is against the body as read.
    `before_write` is called before each write is sent, for a caller
    that must know the write may land from there on whatever the answer."""
    for attempt in range(ATTEMPTS):
        cur = await state.read(key)
        original = None if cur is None else _canonical_json(cur.body)
        change = await decide(cur)
        body = change.body
        if body is not None:
            _reject_tombstone_body(body)
            body = _CanonicalBody(_validated_canonical(body))
            if cur is not None:
                body.text = json.dumps(body, sort_keys=True, check_circular=False)
        if body is None or (cur is not None and body.text == original):
            return Done(change.result, cur.rev if cur is not None else 0)
        if before_write is not None:
            before_write()
        with _send_fence(before_write):
            if cur is None:
                written = await state.create(key, body)
                if written is not False:
                    return Done(change.result, written)
                landed, rev = False, 0
            else:
                landed, rev = await state.cas(key, cur.rev, cur.gen, body), cur.rev + 1
        if landed:
            return Done(change.result, rev)
        await asyncio.sleep(random.uniform(0.0, PAUSE_S * min(attempt + 1, 10)))
    raise OverloadedError("a control key is being changed by other writers; retry", retry_after_s=5)


__all__ = [
    "TOMBSTONE_BODY",
    "Change",
    "ControlStore",
    "Done",
    "KeeperControlState",
    "Versioned",
    "control_state",
    "is_tombstone",
    "keep",
    "key_exists",
    "lost_race",
    "mutate",
    "write",
]
