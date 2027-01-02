"""The redacted operand sweep (server/memory/workers/redacted_operands.py).

Once no process that stores an operand with no content hash can still write, the walk
deletes, at each key that holds a redacted version, the operands stated beside a redacted
text the key's live head does not hold and, with any such text, the key's operands
stored with no hash. The operands stated beside any other text stay, and so does every
operand of a key whose head holds the stamped text, of a key only an `anonymize` expiry
stamped, of a key with no stamp, of a folded profile version's key and of a key whose
stamped version is stored under its label's name, and so does an operand another writer
stored at a stamped key. No lock on a key's head holds the delete. The walk writes no
other table, deletes on the redaction's removal path, waits while such a process may
still write, and under the Postgres memory authority while a version such a process
could have redacted still owes ClickHouse its row, starts again when such a process
beats after it began, goes on from the cursor a pass left, which names no user, session
or key, and a second walk deletes nothing. It holds at a shut cell gate and at an org
whose move between cells has not ended, passes by an org that moved away, and sends once
more a read or a delete the store could not answer. The cases run the statements on
clickhouse-local and skip without the binary.
"""

from __future__ import annotations

import json
import logging
import math
import re
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from clickhouse_connect.driver.binding import format_bind_value

from server.core import governance_journal, instances, org_move, org_registry, pg
from server.core.ch import decision_reads_var, statement_timeout_var
from server.core.ch_params import FIELD_BYTES
from server.core.hashing import sha256_value
from server.core.naming import key_names
from server.core.past_time import CLOCK_MARGIN_S
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.memory.api.models_bulk import MemoryBulkSetInput, _BulkSetEntry, _BulkSetResult
from server.memory.app import key_walk
from server.memory.app.triple_projections import write_derived_facts
from server.memory.domain import redaction_lineage
from server.memory.domain.expire_reasons import ANONYMIZED_REASON
from server.memory.domain.redaction_lineage import REDACTED_VALUE
from server.memory.store import pg_memory, reads, records_copy, redaction
from server.memory.workers import redacted_operands
from server.memory.workers.redacted_operands import Cursor
from server.workers import pass_context
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl, run
from tests.unit.test_redact_derived_facts import _Inserted, _stored

_MID = "00000000-0000-0000-0000-0000000000e1"
# The text the stamped versions held, the text of an older version and of the live head.
_TEXT = "I bought a Trek bike."
_OLDER = "I ride an old bike."
_LIVE = "I sold the bike."
_SHA = sha256_value(_TEXT)
# What a version stored without a content hash holds for one.
_NO_HASH = "0"
# Milliseconds since the newest beat of a process below the migration: none ever ran.
_NEVER = 10**12
_TABLE = re.compile(r"\bloom\.(\w+)")
# The rows of a granule of `loom.memory_versions`, and of the operands in the cost case.
_GRANULE = 128
_OPERAND_COLUMNS = "org, namespace, agent, user_id, session_id, memory_key, content_sha256"
# The agent, user and session a bulk write of agent `a` that names no user and no session
# stores its rows under.
_WRITER = ("a", "-", "-")


def _row(
    table: str,
    namespace: str,
    key: str,
    version: int,
    text: str,
    reason: str | None,
    sha: str = "",
    *,
    org: str = "o",
    who: tuple[str, str, str] = _WRITER,
) -> str:
    """A version of `key` that held `text`, under the (agent, user, session) `who` in
    `org`: as written when `reason` is None, else as a redaction stamped with `reason`
    leaves it."""
    value = REDACTED_VALUE if reason is not None else json.dumps(text)
    agent, user, session = who
    return (
        f"INSERT INTO loom.{table} (org, namespace, agent, user_id, session_id, memory_key, "
        "memory_type, value, memory_id, content_sha256, version, redacted_at, redaction_reason) "
        f"VALUES ('{org}', '{namespace}', '{agent}', '{user}', '{session}', '{key}', 'semantic', "
        f"'{value}', '{_MID}', '{sha or sha256_value(text)}', {version}, "
        f"{'now()' if reason is not None else 'NULL'}, '{reason or ''}')"
    )


def _with(statement: str, **columns: str) -> str:
    """`statement`, an insert `_row` built, with each of `columns` and its value added."""
    head, values = statement.split(") VALUES (", 1)
    names = "".join(f", {name}" for name in columns)
    held = "".join(f", '{value}'" for value in columns.values())
    return f"{head}{names}) VALUES ({values[:-1]}{held})"


def _key(
    namespace: str,
    key: str,
    *versions: tuple[str, str | None],
    sha: str = "",
    org: str = "o",
    who: tuple[str, str, str] = _WRITER,
) -> list[str]:
    """The history of `key`, a (text, reason) a version from version 1 on, and its head:
    the last of them."""
    rows = [
        _row("memory_versions", namespace, key, at, text, reason, sha, org=org, who=who)
        for at, (text, reason) in enumerate(versions, 1)
    ]
    text, reason = versions[-1]
    head = _row("memory", namespace, key, len(versions), text, reason, sha, org=org, who=who)
    return [*rows, head]


async def _operands(
    namespace: str,
    key: str,
    *stated: tuple[str, str | None],
    org: str = "o",
    who: tuple[str, str, str] = _WRITER,
) -> list[str]:
    """The rows `write_derived_facts` builds for the operands `stated` at `key`, an
    (object, text) each, one bulk write an operand: stated beside the row that holds
    `text`, or by an entry that wrote no row (None), which stores no hash, as a process
    that does not name the column stores every operand."""
    held = _Inserted()
    agent, user, session = who
    for thing, text in stated:
        operand = {"predicate": "bought", "object": thing, "category": "bikes"}
        entry = _BulkSetEntry(memory_key=key, value=text or _TEXT, derived=[operand])
        wrote = text is not None
        result = _BulkSetResult(
            memory_key=key, version=1 if wrote else 0, memory_id=_MID if wrote else ""
        )
        write = MemoryBulkSetInput(
            org=org,
            namespace=namespace,
            agent=agent,
            user_id=user,
            session_id=session,
            entries=[entry],
        )
        await write_derived_facts(write, [result], ch=held)
    return _stored(held.rows)


class _Store:
    """clickhouse-local kept under a path, holding the operands and the memory tables the
    walk reads, with the newest beat of a process below the migration, the store's clock,
    and every statement the walk sends."""

    def __init__(self, path: Path) -> None:
        self.ch = KeptCH(path, ddl("derived_facts"), ddl("memory"), ddl("memory_versions"))
        self.seed = self.ch.execute
        self.below: tuple[int, bool] = (_NEVER, False)
        self.now_ms = 10_000_000
        self.written: list[str] = []
        self.read: list[tuple[str, dict[str, Any]]] = []
        self.cursor = ""

    async def hold(self, *statements: str) -> None:
        for statement in statements:
            await self.seed(statement)

    async def read_below(self, _ch: Any, migration: int) -> tuple[int, bool]:
        assert migration == redacted_operands.OPERAND_HASH_MIGRATION == 543
        return self.below

    async def clock_ms(self) -> int:
        return self.now_ms

    async def run_pass(self) -> dict[str, Any]:
        """One pass from the cursor the last one left, as the supervisor hands it on: a
        pass that leaves none keeps the one before it."""
        self.written.clear()
        self.read.clear()
        ctx = pass_context.begin(redacted_operands.WORKER, resume_cursor=self.cursor)
        try:
            outcome: dict[str, Any] = await redacted_operands.run_pass()
        finally:
            pass_context.clear()
        self.cursor = ctx.cursor or self.cursor
        return outcome

    async def operands(self) -> list[tuple[str, str, str]]:
        """(namespace, memory_key, object) of each operand the table holds, sorted."""
        rows = await self.ch.query_all(
            "SELECT namespace, memory_key, object FROM loom.derived_facts "
            "ORDER BY namespace, memory_key, object"
        )
        return [(r["namespace"], r["memory_key"], r["object"]) for r in rows]

    async def operands_by_writer(self) -> list[tuple[str, ...]]:
        """(agent, user, session, memory_key, object) of each operand, sorted."""
        columns = "agent, user_id, session_id, memory_key, object"
        rows = await self.ch.query_all(
            f"SELECT {columns} FROM loom.derived_facts ORDER BY {columns}"
        )
        return [tuple(str(r[c]) for c in columns.split(", ")) for r in rows]

    def pages(self) -> list[tuple[str, ...]]:
        """(org, namespace, agent, user, session, memory_key) each read of a page of keys
        in the last pass went on from."""
        columns = ("org", "ns", "a", "u", "s", "k")
        return [tuple(p[c] for c in columns) for sql, p in self.read if "JOIN" in sql]

    async def memories(self) -> list[dict[str, Any]]:
        """Every row of the memory tables: what the walk must leave as it is."""
        return [
            row
            for table in ("memory", "memory_versions")
            for row in await self.ch.query_all(
                f"SELECT '{table}' AS held, * FROM loom.{table} "
                "ORDER BY namespace, memory_key, version"
            )
        ]

    def tables_named(self) -> set[str]:
        statements = [*self.written, *(sql for sql, _params in self.read)]
        return {table for sql in statements for table in _TABLE.findall(sql)}


@pytest.fixture
def store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, census_guard: Callable[[Any], None]
) -> _Store:
    """A `_Store` the walk reads and writes, each of its writes handed to the governance
    guard first: a delete outside its removal path raises. The process has reached no key
    of a walk."""
    held = _Store(tmp_path)
    ch = held.ch
    send, read_all = ch.execute, ch.query_all

    async def execute(sql: str, params: Any = None, **kw: Any) -> int:
        held.written.append(sql)
        return await send(sql, params, **kw)

    # Every read: `KeptCH.query_one` reads through `query_all`.
    async def query_all(sql: str, params: Any = None, **kw: Any) -> list[Any]:
        held.read.append((sql, dict(params or {})))
        return await read_all(sql, params, **kw)

    monkeypatch.setattr(ch, "execute", execute)
    monkeypatch.setattr(ch, "query_all", query_all)
    census_guard(ch)
    monkeypatch.setattr(reads, "_default_client", lambda: ch)
    monkeypatch.setattr(redaction, "_default_client", lambda: ch)
    monkeypatch.setattr(instances, "read_below", held.read_below)
    monkeypatch.setattr(redacted_operands, "get_client", lambda: ch)
    monkeypatch.setattr(key_walk, "clock_ms", held.clock_ms)
    monkeypatch.setattr(redacted_operands._place, "reached", None)
    return held


class _Authority:
    """The Postgres memory authority beside a `_Store`: whether a version redacted at
    least as long ago as a pass asks with still owes ClickHouse its row, answered as the
    org and namespace of one, and the seconds each pass asked with."""

    def __init__(self) -> None:
        self.owed = False
        self.asked: list[float] = []

    async def redacted_owed(self, ago_s: float) -> tuple[str, str] | None:
        self.asked.append(ago_s)
        return ("acme", "held") if self.owed else None


@pytest.fixture
def authority(store: _Store, monkeypatch: pytest.MonkeyPatch) -> _Authority:
    """The Postgres memory authority over `store`: its read of the redacted versions that
    still owe ClickHouse their row, and the live heads of a key, which are the rows the
    store's `loom.memory` holds under the key's names."""
    held = _Authority()

    async def live_heads_of_key(key: tuple[str, ...], **how: Any) -> list[dict[str, Any]]:
        org, namespace, agent, user, session, memory_key = key
        assert how["scope"] is WHOLE_NAMESPACE
        return await store.ch.query_all(
            "SELECT * FROM loom.memory FINAL WHERE org = {org:String} "
            "AND namespace IN {names:Array(String)} AND agent = {a:String} "
            "AND user_id = {u:String} AND session_id = {s:String} "
            "AND memory_key = {k:String} AND tombstoned_at IS NULL",
            {
                "org": org,
                "names": key_names(namespace),
                "a": agent,
                "u": user,
                "s": session,
                "k": memory_key,
            },
        )

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_memory, "redacted_owed", held.redacted_owed)
    monkeypatch.setattr(pg_memory, "live_heads_of_key", live_heads_of_key)
    return held


async def _erased_key(store: _Store) -> None:
    """`spend`, whose first version a redaction stamped below a head with other text,
    holding an operand stored with no hash and one the head stated; `gear`, with no stamp,
    holding an operand stored with no hash."""
    await store.hold(
        *_key("n", "spend", (_TEXT, "person erasure|erasure"), (_LIVE, None)),
        *_key("n", "gear", (_TEXT, None)),
        *await _operands("n", "spend", ("tyre pump", None), ("helmet", _LIVE)),
        *await _operands("n", "gear", ("tent", None)),
    )


_LEFT = [("n", "gear", "tent"), ("n", "spend", "helmet")]


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.parametrize(
    "reason",
    ["person erasure|erasure", "source removal|cascade", "person erasure e1|erasure", "pii|admin"],
    ids=["person-erasure", "source-removal", "erasure-of-a-derived-row", "callers-redaction"],
)
async def test_a_key_with_a_stamped_version_holds_no_operand_stored_with_no_hash(
    store: _Store, reason: str, caplog: pytest.LogCaptureFixture
) -> None:
    """A key one of whose versions carries a redaction's stamp, whatever its reason, below
    a head with other text: afterwards the table holds the operand the head stated and the
    operand of the key with no stamp, and the memory tables hold every row as it was. The
    walk sends one statement that writes, a delete from `loom.derived_facts`, and names no
    table but that one and the two memory tables it reads. Its log names the org, the
    namespace and the count of that delete, and no key. Fails when the stamped key keeps
    its operand stored with no hash, or when the walk writes a record, version or cache
    table."""
    await store.hold(
        *_key("n", "spend", (_TEXT, reason), (_LIVE, None)),
        *_key("n", "gear", (_TEXT, None)),
        *await _operands("n", "spend", ("tyre pump", None), ("helmet", _LIVE)),
        *await _operands("n", "gear", ("tent", None)),
    )
    before = await store.memories()
    caplog.set_level(logging.INFO, logger=redacted_operands.__name__)

    outcome = await store.run_pass()

    assert await store.operands() == _LEFT
    assert outcome == {"namespaces": 1, "keys_checked": 1, "operands_deleted": 1, "passed": 1}
    [delete] = store.written
    assert delete.startswith("DELETE FROM loom.derived_facts\nWHERE ")
    [logged] = [r.getMessage() for r in caplog.records if "derived facts" in r.getMessage()]
    assert logged == "redacted operand sweep deleted 1 derived facts in o/n"
    assert store.tables_named() == {"derived_facts", "memory_versions", "memory"}
    assert await store.memories() == before


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_an_operand_goes_with_its_stamped_text_and_stays_beside_any_other(
    store: _Store,
) -> None:
    """`spend` held a text, then the stamped text, then its head's; `note` holds one
    version, stamped, which is its head. Afterwards the table holds the operands stated
    beside the older text and beside the head's text of `spend`, and none stated beside a
    stamped text: a stamped head holds no text that keeps an operand. Fails when a hashed
    operand of a stamped text is left, or when one of other text is deleted."""
    await store.hold(
        *_key("n", "spend", (_OLDER, None), (_TEXT, "pii|admin"), (_LIVE, None)),
        *_key("n", "note", (_TEXT, "pii|admin")),
        *await _operands(
            "n", "spend", ("old saddle", _OLDER), ("trek bike", _TEXT), ("helmet", _LIVE)
        ),
        *await _operands("n", "note", ("ticket", _TEXT)),
    )

    outcome = await store.run_pass()

    assert await store.operands() == [("n", "spend", "helmet"), ("n", "spend", "old saddle")]
    assert outcome["operands_deleted"] == 2


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_a_key_whose_head_holds_the_stamped_text_keeps_every_operand(store: _Store) -> None:
    """A pin copied the stamped text to the head. Afterwards the table holds the operand
    stated beside that text and the operand stored with no hash, and the walk sent no
    statement that writes: they are the head's. Fails when the walk deletes by the stamp
    alone."""
    everything = [("n", "spend", "trek bike"), ("n", "spend", "tyre pump")]
    await store.hold(
        *_key("n", "spend", (_TEXT, "pii|admin"), (_TEXT, None)),
        *await _operands("n", "spend", ("trek bike", _TEXT), ("tyre pump", None)),
    )

    outcome = await store.run_pass()

    assert await store.operands() == everything
    assert store.written == []
    assert outcome == {"namespaces": 1, "keys_checked": 1, "operands_deleted": 0, "passed": 1}


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_an_expirys_stamp_a_labels_version_and_no_stamp_keep_every_operand(
    store: _Store,
) -> None:
    """`spend` carries only the stamp of an `anonymize` expiry, `gear` none, and the
    stamped version of `plan` is stored under its label's name, where no operand is.
    Afterwards the table holds every operand, and the walk read no head and sent no
    statement that writes."""
    await store.hold(
        *_key("n", "spend", (_TEXT, f"{ANONYMIZED_REASON}:30d"), (_LIVE, None)),
        *_key("n", "gear", (_TEXT, None)),
        *_key("n", "plan", (_LIVE, None)),
        _row("memory_versions", "n~derived", "plan", 2, _TEXT, "pii|admin"),
        *await _operands("n", "spend", ("tyre pump", None), ("trek bike", _TEXT)),
        *await _operands("n", "gear", ("tent", None), ("stove", _TEXT)),
        *await _operands("n", "plan", ("map", None), ("compass", _TEXT)),
    )
    everything = await store.operands()
    assert len(everything) == 6

    outcome = await store.run_pass()

    assert await store.operands() == everything
    assert store.written == []
    assert outcome == {"namespaces": 1, "keys_checked": 0, "operands_deleted": 0, "passed": 1}
    assert store.tables_named() == {"derived_facts", "memory_versions"}


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_a_second_walk_deletes_nothing_and_sends_no_delete(store: _Store) -> None:
    """After a walk that passed, a walk begun again with its cursor lost finds no key that
    holds an operand a stamp names and sends no statement that writes; a second delete of
    the page the first walk deleted counts no operand and sends none; and a pass that
    holds the passed cursor reads no table at all. The table holds what the first walk
    left."""
    await _erased_key(store)
    assert (await store.run_pass())["operands_deleted"] == 1
    passed = store.cursor

    store.cursor = ""
    outcome = await store.run_pass()

    assert outcome == {"namespaces": 1, "keys_checked": 0, "operands_deleted": 0, "passed": 1}
    assert store.written == []
    assert await store.operands() == _LEFT

    page = [("a", "-", "-", "spend", ""), ("a", "-", "-", "spend", _SHA)]
    with governance_journal.journalled_by("memory.redact"):
        assert await redaction.purge_operand_page("o", "n", page) == 0
    assert store.written == []

    store.cursor = passed
    assert await store.run_pass() == {"passed": 1}
    assert (store.written, store.read) == ([], [])
    assert store.cursor == passed
    assert await store.operands() == _LEFT


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.parametrize("live", [False, True], ids=["inside-the-margin", "live"])
async def test_the_walk_waits_while_a_process_below_the_migration_may_still_write(
    store: _Store, live: bool
) -> None:
    """The newest beat of a process below the migration is a live window and the shutdown
    drain old, or older with the process still live: the pass reads no table, leaves no
    cursor and the table holds every operand. One millisecond past the margin, with no
    such process live, the walk begins and the stamped key loses its operand stored with
    no hash."""
    margin_ms = int(instances.older_build_margin_s() * 1000)
    await _erased_key(store)
    everything = await store.operands()
    store.below = (margin_ms * 2, True) if live else (margin_ms, False)

    outcome = await store.run_pass()

    assert list(outcome) == ["waiting"]
    assert (store.cursor, store.written, store.read) == ("", [], [])
    assert await store.operands() == everything

    store.below = (margin_ms + 1, False)
    assert (await store.run_pass())["passed"] == 1
    assert await store.operands() == _LEFT


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_a_beat_after_the_walk_began_starts_a_passed_walk_again(store: _Store) -> None:
    """The walk passed; then a process below the migration stores an operand with no hash
    at the stamped key and beats. The next pass drops the cursor and deletes nothing, the
    passes inside the margin of that beat wait, and the first pass past it walks again
    from the first namespace: afterwards the table holds what the first walk left, and
    the cursor is passed again, begun after the beat. Fails when a passed walk is never
    read again, which leaves the late operand."""
    margin_ms = int(instances.older_build_margin_s() * 1000)
    await _erased_key(store)
    assert (await store.run_pass())["passed"] == 1
    assert Cursor.parse(store.cursor) == Cursor(10_000_000, (), True)

    await store.hold(*await _operands("n", "spend", ("bike rack", None)))
    late = [*_LEFT, ("n", "spend", "bike rack")]
    store.now_ms, store.below = 20_000_000, (5_000, False)
    assert await store.run_pass() == {"restarted": 1}
    assert Cursor.parse(store.cursor) is None and store.cursor != ""
    assert (store.written, store.read) == ([], [])

    assert list(await store.run_pass()) == ["waiting"]
    assert sorted(await store.operands()) == sorted(late)

    store.now_ms, store.below = 20_000_000 + margin_ms, (5_000 + margin_ms + 1, False)
    assert (await store.run_pass())["operands_deleted"] == 1
    assert await store.operands() == _LEFT
    again = Cursor.parse(store.cursor)
    assert again == Cursor(20_000_000 + margin_ms, (), True)

    assert await store.run_pass() == {"passed": 1}
    assert store.cursor == again.text()


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_under_postgres_the_walk_waits_while_a_redacted_version_owes_clickhouse_its_row(
    store: _Store, authority: _Authority, caplog: pytest.LogCaptureFixture
) -> None:
    """Under the Postgres memory authority no process below the migration can still
    write, and a version one could have redacted still owes ClickHouse its row. The pass
    answers `waiting`, with another text than the wait for such a process, reads no
    ClickHouse table, writes nothing and leaves no cursor: the table holds every operand.
    Its log names the org and namespace of the revision it waits for; the outcome names
    neither. Once no such version is owed, the next pass walks and the stamped key loses
    its operand stored with no hash. Fails when the walk starts while such a version is
    owed."""
    caplog.set_level(logging.INFO, logger=redacted_operands.__name__)
    await _erased_key(store)
    everything = await store.operands()
    authority.owed = True

    outcome = await store.run_pass()

    assert list(outcome) == ["waiting"] and outcome["waiting"] != redacted_operands._WAITING
    assert "acme" not in outcome["waiting"] and "held" not in outcome["waiting"]
    [logged] = [r.getMessage() for r in caplog.records if "waits for a delivery" in r.getMessage()]
    assert "acme/held" in logged
    assert (store.cursor, store.written, store.read) == ("", [], [])
    assert await store.operands() == everything

    authority.owed = False
    assert (await store.run_pass())["passed"] == 1
    assert await store.operands() == _LEFT


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_under_postgres_a_walk_dropped_for_a_later_beat_asks_again_before_it_starts(
    store: _Store, authority: _Authority
) -> None:
    """The walk passed under the Postgres memory authority; then a process below the
    migration beats. The next pass drops the cursor, and the first pass past that beat's
    margin asks the authority again, with the new beat's age, before it walks: while a
    version is owed it waits and leaves no walk. Fails when a walk that starts again
    starts unasked."""
    margin_s = instances.older_build_margin_s()
    margin_ms = int(margin_s * 1000)
    await _erased_key(store)
    assert (await store.run_pass())["passed"] == 1
    first = list(authority.asked)
    assert len(first) == 1

    store.now_ms, store.below = 20_000_000, (5_000, False)
    assert await store.run_pass() == {"restarted": 1}
    assert authority.asked == first

    store.now_ms, store.below = 20_000_000 + margin_ms, (5_000 + margin_ms + 1, False)
    authority.owed = True
    assert list(await store.run_pass()) == ["waiting"]
    assert authority.asked == [*first, (5_000 + margin_ms + 1) / 1000 - margin_s - CLOCK_MARGIN_S]
    assert Cursor.parse(store.cursor) is None

    authority.owed = False
    assert (await store.run_pass())["passed"] == 1
    assert len(authority.asked) == 3


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_a_pass_asks_for_the_owed_redacted_versions_only_where_a_walk_may_start(
    store: _Store, authority: _Authority, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A pass asks the Postgres authority whether a redacted version still owes ClickHouse
    its row only once no process below the migration can still write: a pass inside the
    margin of such a process's beat does not ask. It asks with how long ago such a process
    could last stamp a row: the age of its newest beat less the margin it may still write
    in and the clock margin between servers, so a version redacted later holds no walk. A
    beat one second past its margin asks with less than none: a time still ahead. Each
    pass that may start a walk reads the beat again and asks with its age then. A pass
    that holds a cursor does not ask, a walk under way or one that has passed, and under
    the ClickHouse authority no pass asks. Fails when the walk starts unasked, and when
    it asks with another age than the beat's less the margin and the clock margin."""
    margin_s = instances.older_build_margin_s()
    margin_ms = int(margin_s * 1000)
    await _erased_key(store)

    def ago_s(age_ms: int) -> float:
        return age_ms / 1000 - margin_s - CLOCK_MARGIN_S

    store.below = (margin_ms, False)
    assert list(await store.run_pass()) == ["waiting"]
    assert authority.asked == []

    store.below, authority.owed = (margin_ms + 1_000, False), True
    assert list(await store.run_pass()) == ["waiting"]
    assert authority.asked == [ago_s(margin_ms + 1_000)]
    assert -CLOCK_MARGIN_S < authority.asked[0] < 0

    # The walk begins with no room for a page: the pass leaves its cursor at the start.
    store.below, store.now_ms, authority.owed = (_NEVER, False), 10_060_123, False
    left = [redacted_operands._PAGE_ROOM_S]
    monkeypatch.setattr(pass_context, "time_left", lambda: left.pop(0) if left else math.inf)
    assert await store.run_pass() == {}
    asked = [ago_s(margin_ms + 1_000), ago_s(_NEVER)]
    assert authority.asked == asked
    assert Cursor.parse(store.cursor) == Cursor(10_060_123)

    authority.owed = True
    assert (await store.run_pass())["passed"] == 1
    assert await store.run_pass() == {"passed": 1}
    assert authority.asked == asked
    assert await store.operands() == _LEFT

    # Under the ClickHouse authority a walk with no cursor starts unasked.
    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr(redacted_operands._place, "reached", None)
    store.cursor = ""
    assert (await store.run_pass())["passed"] == 1
    assert authority.asked == asked


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_the_walk_goes_on_from_the_cursor_a_pass_left(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Five stamped keys in one namespace and one in the next, two keys a page and room
    for one page a pass. After each pass the table holds the operands of the keys past
    the page it read, and the cursor it left names the agent it stopped in and no user,
    session or key. The process goes on from the key it reached: its second pass reads on
    from that key, never from the agent's first. A process that holds no such key, as
    after a restart, reads the agent's keys again from the first, finds the one left and
    ends the namespace. The fourth pass takes the next namespace, and the fifth, with none
    left, marks the walk passed, with a cursor that names no place."""
    monkeypatch.setattr(redaction, "OPERAND_PAGE", 2)
    asked: list[int] = []

    def room_for_one_page() -> float:
        asked.append(1)
        return math.inf if len(asked) == 1 else 0.0

    monkeypatch.setattr(pass_context, "time_left", room_for_one_page)
    keys = [("n", f"k{i}") for i in range(1, 6)] + [("n2", "k1")]
    for namespace, key in keys:
        await store.hold(
            *_key(namespace, key, (_TEXT, "pii|admin"), (_LIVE, None)),
            *await _operands(namespace, key, (f"{key} pump", None)),
        )

    async def left_after_a_pass() -> tuple[list[tuple[str, str]], Any]:
        asked.clear()
        await store.run_pass()
        held = [(namespace, key) for namespace, key, _object in await store.operands()]
        return held, Cursor.parse(store.cursor)

    # As a stored cursor is read back: before the first key of agent `a`.
    in_agent = Cursor(10_000_000, ("o", "n", "a", "", "", ""))
    assert await left_after_a_pass() == (keys[2:], in_agent)
    assert json.loads(store.cursor)["after"] == ["o", "n", "a"]
    assert await left_after_a_pass() == (keys[4:], in_agent)
    assert store.pages() == [("o", "n", "a", "-", "-", "k2")]
    assert json.loads(store.cursor)["after"] == ["o", "n", "a"]

    monkeypatch.setattr(redacted_operands._place, "reached", None)
    assert await left_after_a_pass() == (keys[5:], Cursor(10_000_000, ("o", "n")))
    assert store.pages() == [("o", "n", "a", "", "", "")]
    assert await left_after_a_pass() == ([], Cursor(10_000_000, ("o", "n2")))
    assert await left_after_a_pass() == ([], Cursor(10_000_000, (), True))


# A stamped key under each of four writers, (agent, user, session, key), in the order the
# walk reads them: by writer first, so the keys' own names come in falling order.
_STAMPED_AT = (
    ("a", "u1", "s1", "spend"),
    ("a", "u1", "s2", "gear"),
    ("a", "u2", "s1", "bike"),
    ("b", "u1", "s1", "axe"),
)


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_a_stamp_under_one_writer_takes_no_operand_another_writer_stored_at_the_key(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Four writers that differ in agent, user or session each hold one key with a
    redacted version below a head with other text. The three that differ from the first
    in one of those also hold `spend`, the first writer's stamped key, with no stamp: a
    version with the redacted text below their head, an operand stated beside it and one
    stored with no hash. One key a page. Afterwards each stamped key has lost its operand
    stored with no hash, the three unstamped `spend` keys hold both of theirs, and each
    page went on from the key before it in (agent, user, session, key) order. Fails when
    a stamp reaches an operand by the name of its key alone, and when the pages follow
    another order than the one they go on by."""
    monkeypatch.setattr(redaction, "OPERAND_PAGE", 1)
    others = []
    for agent, user, session, key in _STAMPED_AT:
        who = (agent, user, session)
        await store.hold(
            *_key("n", key, (_TEXT, "pii|admin"), (_LIVE, None), who=who),
            *await _operands("n", key, (f"{key} pump", None), who=who),
        )
        if key != "spend":
            others.append(who)
    for who in others:
        await store.hold(
            *_key("n", "spend", (_TEXT, None), (_LIVE, None), who=who),
            *await _operands("n", "spend", ("trek bike", _TEXT), ("tyre pump", None), who=who),
        )

    outcome = await store.run_pass()

    assert await store.operands_by_writer() == sorted(
        (*who, "spend", thing) for who in others for thing in ("trek bike", "tyre pump")
    )
    assert outcome == {"namespaces": 1, "keys_checked": 4, "operands_deleted": 4, "passed": 1}
    assert store.pages() == [("o", "n", *at) for at in (("", "", "", ""), *_STAMPED_AT)]


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_the_walk_passes_by_what_an_org_that_moved_to_another_cell_left(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An org a move lists `moved` sorts before the org of the stamped key, and the rows
    it left here hold a stamped key of their own. The walk reads no key of it, sends no
    delete for it and goes on: afterwards the moved org's rows are as they were, and the
    other org's stamped key has lost its operand stored with no hash. Fails when
    the walk stops at that org, where the move's fence refuses a delete, which leaves
    every later namespace unread."""
    listed = {"gone": org_move.Listing("moved", "elsewhere", "")}
    monkeypatch.setattr(org_registry, "listing", listed.get)
    await store.hold(
        *_key("n", "spend", (_TEXT, "pii|admin"), (_LIVE, None), org="gone"),
        *await _operands("n", "spend", ("roof rack", None), org="gone"),
    )
    await _erased_key(store)

    outcome = await store.run_pass()

    assert await store.operands() == sorted([*_LEFT, ("n", "spend", "roof rack")])
    assert outcome == {"namespaces": 1, "keys_checked": 1, "operands_deleted": 1, "passed": 1}
    assert store.pages() == [("o", "n", "", "", "", "")]
    assert len(store.written) == 1
    assert Cursor.parse(store.cursor) == Cursor(10_000_000, (), True)


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.parametrize("held_by", ["moving", "sealed", "incoming", "cell_gate"])
async def test_the_walk_holds_at_an_org_whose_move_has_not_ended_and_at_a_shut_cell_gate(
    store: _Store, monkeypatch: pytest.MonkeyPatch, held_by: str
) -> None:
    """The walk sweeps the namespace of a first org, then reaches an org a move lists
    `moving`, `sealed` or `incoming`, or finds the cell gate shut. The pass answers
    `waiting`, reads no key of the second org and leaves the cursor past the first org's
    namespace: the table holds every operand of the second org. Once the move has ended
    with the org held here, or the gate is open, the next pass goes on from that cursor
    and the second org's stamped key loses its operand stored with no hash. Fails when the
    walk passes such an org by, which leaves its keys unread once it is held here."""
    hold = [True]
    if held_by == "cell_gate":
        # The gate shuts once the first namespace's delete is sent.
        monkeypatch.setattr(org_registry, "gate_shut", lambda: hold[0] and bool(store.written))
    else:
        listing = org_move.Listing(held_by, "elsewhere", "")
        monkeypatch.setattr(
            org_registry, "listing", lambda org: listing if hold[0] and org == "o" else None
        )
    await store.hold(
        *_key("n", "spend", (_TEXT, "pii|admin"), (_LIVE, None), org="early"),
        *await _operands("n", "spend", ("roof rack", None), ("bell", _LIVE), org="early"),
    )
    await _erased_key(store)
    swept_once = {"namespaces": 1, "keys_checked": 1, "operands_deleted": 1}

    outcome = await store.run_pass()

    assert outcome.pop("waiting") and outcome == swept_once
    assert store.pages() == [("early", "n", "", "", "", "")]
    assert Cursor.parse(store.cursor) == Cursor(10_000_000, ("early", "n"))
    assert await store.operands() == sorted(
        [*_LEFT, ("n", "spend", "bell"), ("n", "spend", "tyre pump")]
    )

    hold[0] = False
    assert await store.run_pass() == {**swept_once, "passed": 1}
    assert store.pages() == [("o", "n", "", "", "", "")]
    assert await store.operands() == sorted([*_LEFT, ("n", "spend", "bell")])


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.parametrize("read", ["next_operand_namespace", "redacted_operand_keys"])
async def test_a_read_the_store_could_not_answer_is_sent_once_more_in_the_pass(
    store: _Store, monkeypatch: pytest.MonkeyPatch, read: str
) -> None:
    """The read of the next namespace, or of a page of keys, fails. With an error a retry
    would not pass, the pass ends with it after one attempt; with one a retry may pass,
    twice in a row, it ends after two: the table holds every operand. When the second
    attempt answers, the pass goes on and the stamped key loses its operand stored with
    no hash."""
    answer = getattr(redaction, read)
    failures: list[Exception] = []
    attempts: list[tuple[Any, ...]] = []

    async def failing(*args: Any) -> Any:
        attempts.append(args)
        if failures:
            raise failures.pop(0)
        return await answer(*args)

    monkeypatch.setattr(redaction, read, failing)
    await _erased_key(store)
    everything = await store.operands()

    failures[:] = [ValueError("a statement the store refuses")]
    with pytest.raises(ValueError, match="refuses"):
        await store.run_pass()
    assert len(attempts) == 1

    failures[:] = [ConnectionResetError("reset"), ConnectionResetError("reset again")]
    with pytest.raises(ConnectionResetError, match="again"):
        await store.run_pass()
    assert len(attempts) == 3 and attempts[1] == attempts[2]
    assert (await store.operands(), store.written) == (everything, [])

    failures[:] = [ConnectionResetError("reset")]
    assert (await store.run_pass())["passed"] == 1
    assert attempts[3] == attempts[4]
    assert await store.operands() == _LEFT


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_a_delete_the_store_could_not_answer_leaves_its_page_to_be_sent_again(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The page's delete fails. With an error a retry would not pass, the pass ends with
    it after one attempt; with one a retry may pass, twice in a row, it ends after two,
    each of which read the page again: the table holds every operand, and the next pass
    reads the same page. When the second attempt answers, the stamped key loses its
    operand stored with no hash. Fails when a failed delete moves the walk past its
    page."""
    purge = redaction.purge_operand_page
    failures: list[Exception] = []
    attempts: list[tuple[Any, ...]] = []

    async def failing(*args: Any, **kw: Any) -> int:
        attempts.append(args)
        if failures:
            raise failures.pop(0)
        return await purge(*args, **kw)

    monkeypatch.setattr(redaction, "purge_operand_page", failing)
    await _erased_key(store)
    everything = await store.operands()
    first_page = [("o", "n", "", "", "", "")]

    failures[:] = [ValueError("a statement the store refuses")]
    with pytest.raises(ValueError, match="refuses"):
        await store.run_pass()
    assert len(attempts) == 1 and store.pages() == first_page

    failures[:] = [ConnectionResetError("reset"), ConnectionResetError("reset again")]
    with pytest.raises(ConnectionResetError, match="again"):
        await store.run_pass()
    assert len(attempts) == 3 and store.pages() == first_page * 2
    assert (await store.operands(), store.written) == (everything, [])

    failures[:] = [ConnectionResetError("reset")]
    assert (await store.run_pass())["operands_deleted"] == 1
    assert len(attempts) == 5 and store.pages() == first_page * 2
    assert await store.operands() == _LEFT


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.parametrize("mode", ["read_only", "no_delete"])
async def test_a_lock_on_the_keys_head_does_not_hold_the_delete(store: _Store, mode: str) -> None:
    """`spend` holds a stamped version below a head with other text that a lock holds, in
    either mode. The walk deletes as it does at any key, as a recorded redaction that is
    replayed does: afterwards the table holds the operand the head stated, and neither
    the operand stated beside the stamped text nor the one stored with no hash. Fails
    when a lock placed after a redaction keeps the operands that redaction names."""
    *versions, head = _key("n", "spend", (_TEXT, "pii|admin"), (_LIVE, None))
    stated = (("tyre pump", None), ("trek bike", _TEXT), ("helmet", _LIVE))
    await store.hold(
        *versions, _with(head, lock_mode=mode), *await _operands("n", "spend", *stated)
    )

    outcome = await store.run_pass()

    assert await store.operands() == [("n", "spend", "helmet")]
    assert outcome == {"namespaces": 1, "keys_checked": 1, "operands_deleted": 2, "passed": 1}


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_a_folded_profile_version_a_redaction_stamped_names_no_operand(
    store: _Store,
) -> None:
    """A redaction of a memory stamps the profile versions folded from it and deletes no
    operand at their key. `profile` is such a key, under agent `-`, with a stamped folded
    version below its head and an operand stored with no hash. Afterwards the table holds
    that operand, and the walk read no head and sent no statement that writes. Fails when
    a stamp a redaction of another memory left deletes an operand at the profile's key."""
    who = ("-", "u1", "-")
    folded = [
        _with(row.replace("'semantic'", "'profile'"), source_trace=f"profile.fold:all:{_MID}")
        for row in _key("n", "profile", (_TEXT, "pii|admin"), (_LIVE, None), who=who)
    ]
    await store.hold(*folded, *await _operands("n", "profile", ("tyre pump", None), who=who))
    everything = await store.operands()
    assert everything == [("n", "profile", "tyre pump")]

    outcome = await store.run_pass()

    assert await store.operands() == everything
    assert store.written == []
    assert outcome == {"namespaces": 1, "keys_checked": 0, "operands_deleted": 0, "passed": 1}
    assert store.tables_named() == {"derived_facts", "memory_versions"}


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_a_page_starts_only_with_its_room_left_in_the_pass(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A pass starts a page only with more than a page's room left in it. With exactly
    that much left it reads no table, leaves the cursor at the walk's start and the table
    holds every operand; with a moment more it reads one page. Fails when a pass starts a
    page it has no room for."""
    await _erased_key(store)
    everything = await store.operands()
    left = [redacted_operands._PAGE_ROOM_S]
    monkeypatch.setattr(pass_context, "time_left", lambda: left.pop(0) if left else 0.0)

    assert await store.run_pass() == {}
    assert (store.read, store.written) == ([], [])
    assert Cursor.parse(store.cursor) == Cursor(10_000_000)
    assert await store.operands() == everything

    left[:] = [redacted_operands._PAGE_ROOM_S + 0.5]
    assert await store.run_pass() == {"namespaces": 1, "keys_checked": 1, "operands_deleted": 1}
    assert await store.operands() == _LEFT
    assert redacted_operands._PAGE_ROOM_S == 120.0


def test_the_walk_runs_as_the_worker_the_registry_names() -> None:
    """The supervisor runs the walk as `redacted_operand_sweep`: the name its status rows,
    its query tag and its lease carry."""
    assert redacted_operands.WORKER == "redacted_operand_sweep"


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_each_read_of_the_walk_reads_the_namespace_it_names_and_not_the_table(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two orgs of two namespaces, each namespace ten granules of operands and ten of
    versions. The namespaces come back in the tables' order, an org's first after the last
    of the org before it though its name sorts lower, and each of those reads starts at
    its bound: it reads the granule the bound is in and none before it. A page of keys
    reads the operands and the versions of its namespace and a granule on either side of
    each. Fails when a read takes a bound the primary key cannot use and reads a table
    from its start."""
    coarse = "index_granularity = 8192"
    assert coarse in ddl("derived_facts")
    assert f"index_granularity = {_GRANULE}" in ddl("memory_versions")
    rows = 10 * _GRANULE
    place = (
        f"if(number < {2 * rows}, 'o', 'p'), "
        f"['n', 'z', 'a', 'm'][intDiv(number, {rows}) + 1], 'a', '-', '-', "
        "concat('k', leftPad(toString(number % 40), 2, '0'))"
    )
    ch = KeptCH(
        tmp_path,
        ddl("derived_facts").replace(coarse, f"index_granularity = {_GRANULE}"),
        ddl("memory_versions"),
        "INSERT INTO loom.derived_facts (org, namespace, agent, user_id, session_id, "
        f"memory_key, subject, predicate, object) SELECT {place}, 'user', 'bought', "
        f"toString(number) FROM numbers({4 * rows})",
        # Forty keys a namespace, the first version of each stamped by a redaction.
        "INSERT INTO loom.memory_versions (org, namespace, agent, user_id, session_id, "
        "memory_key, memory_type, value, memory_id, content_sha256, version, redacted_at, "
        f"redaction_reason) SELECT {place}, 'semantic', '\"x\"', generateUUIDv4(), "
        f"'{_SHA}', intDiv(number % {rows}, 40) + 1, "
        f"if(number % {rows} < 40, now(), NULL), if(number % {rows} < 40, 'pii|admin', '') "
        f"FROM numbers({4 * rows})",
    )
    sent: list[tuple[str, dict[str, Any]]] = []
    read_all = ch.query_all

    # Every read: `KeptCH.query_one` reads through `query_all`.
    async def query_all(sql: str, params: Any = None, **kw: Any) -> list[Any]:
        sent.append((sql, dict(params or {})))
        return await read_all(sql, params, **kw)

    monkeypatch.setattr(ch, "query_all", query_all)

    found = [("", "")]
    while (following := await redaction.next_operand_namespace(found[-1], ch=ch)) is not None:
        found.append(following)
    page = await redaction.redacted_operand_keys("o", "z", ("", "", "", ""), ch=ch)

    assert found[1:] == [("o", "n"), ("o", "z"), ("p", "a"), ("p", "m")]
    assert [held.memory_key for held in page] == [f"k{i:02d}" for i in range(40)]
    *bounds, _past_the_last, keys = sent
    read = [ch.rows_read(sql, params) for sql, params in bounds]
    # The rows past each bound and its granule: the table, then a namespace fewer each time.
    most = [past * rows + _GRANULE for past in (4, 3, 2, 1)]
    assert [n <= m for n, m in zip(read, most, strict=True)] == [True] * 4, read
    assert 2 * rows <= ch.rows_read(*keys) <= 2 * rows + 4 * _GRANULE


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
def test_the_page_delete_takes_the_named_operands_of_one_namespace_alone() -> None:
    """The delete and its count twin select, in one org and namespace, the operands at the
    named (identity, key, content hash): the table then holds every operand that differs
    in org, namespace, agent, user, session, key or hash, and a second count finds
    none."""
    at = ("o", "n", "a", "u1", "s1", "k")
    named = [(*at[2:], ""), (*at[2:], _SHA)]
    [scrub] = redaction.operand_page_scrubs("o", "n", named)
    assert (scrub.table, scrub.update) == ("loom.derived_facts", "DELETE FROM loom.derived_facts")
    elsewhere = [(*at[:i], "other", *at[i + 1 :]) for i in range(len(at))]
    facts = [
        *((*at, stamp) for stamp in ("", _SHA, sha256_value(_OLDER))),
        *((*other, stamp) for other in elsewhere for stamp in ("", _SHA)),
    ]
    values = ", ".join(str((*fact, "user", "buy", "bike")) for fact in facts)
    setup = [
        ddl("derived_facts"),
        f"INSERT INTO loom.derived_facts ({_OPERAND_COLUMNS}, subject, predicate, object) "
        f"VALUES {values}",
    ]

    assert run(setup, scrub.count_sql(), scrub.params) == [{"n": 2}]
    left = run(
        [*setup, scrub.update_sql()],
        f"SELECT {_OPERAND_COLUMNS} FROM loom.derived_facts",
        scrub.params,
    )
    assert sorted(tuple(r.values()) for r in left) == sorted(
        fact for fact in facts if fact[:6] != at or fact[6] not in ("", _SHA)
    )
    assert run([*setup, scrub.update_sql()], scrub.count_sql(), scrub.params) == [{"n": 0}]


def test_the_operands_of_a_page_are_deleted_in_statements_that_each_fit_one_parameter() -> None:
    """Operands whose rendering outgrows one bound parameter go in several deletes, each
    with a list that fits, which together name every operand once."""
    operands = [("a", "-", "-", f"key-{i:04d}-" + "k" * 400, _SHA) for i in range(300)]

    scrubs = redaction.operand_page_scrubs("o", "n", [*operands, *operands])

    assert len(scrubs) > 1
    for scrub in scrubs:
        assert len(format_bind_value(scrub.params["operands"]).encode()) <= FIELD_BYTES
        assert (scrub.params["org"], scrub.params["ns"]) == ("o", "n")
    assert [o for scrub in scrubs for o in scrub.params["operands"]] == operands


_KEY = ("a", "-", "-", "spend")
_OTHER_SHA = sha256_value(_OLDER)


@pytest.mark.parametrize(
    ("stamped", "head", "gone"),
    [
        # no head, or a head with other text: the stamped text's operands and those of no hash
        ([_SHA], None, ["", _SHA]),
        ([_SHA], sha256_value(_LIVE), ["", _SHA]),
        # the head holds the stamped text: they are its own
        ([_SHA], _SHA, []),
        # a second stamped text the head does not hold takes those of no hash with its own
        ([_SHA, _OTHER_SHA], _SHA, ["", _OTHER_SHA]),
        # a version stored without a content hash names no text: those of no hash alone,
        # under a head that holds the same placeholder too
        ([_NO_HASH], None, [""]),
        ([_NO_HASH], _NO_HASH, [""]),
    ],
    ids=["no-head", "other-head", "head-holds-it", "two-stamps", "no-hash", "no-hash-head"],
)
def test_a_key_loses_what_a_redaction_of_each_stamped_version_deletes(
    stamped: Sequence[str], head: str | None, gone: Sequence[str]
) -> None:
    """The operands a key loses, by the content hashes of its stamped versions and of its
    live head that is not redacted: what `memory.redact` of each stamped version deletes
    from `loom.derived_facts`."""
    heads = {} if head is None else {_KEY: head}

    found = redaction_lineage.operands_gone({_KEY: stamped}, heads)

    assert found == [(*_KEY, sha) for sha in gone]


def test_a_stored_cursor_names_the_agent_the_walk_reached_and_no_user_session_or_key() -> None:
    """Inside a namespace the stored cursor holds the walk's start, the org, the namespace
    and the agent, and is read back before that agent's first key: a status row names no
    user, session or memory key. A cursor between namespaces is read back as it was left.
    One whose agent outgrows the status row's column is stored at the namespace's first
    key, so the next pass reads that namespace again and no earlier one."""
    inside = Cursor(7, ("o", "n", "a", "u1", "s1", "spend"))
    assert json.loads(inside.text()) == {"since": 7, "after": ["o", "n", "a"], "passed": False}
    assert Cursor.parse(inside.text()) == Cursor(7, ("o", "n", "a", "", "", ""))
    between = Cursor(7, ("o", "n"), True)
    assert Cursor.parse(between.text()) == between

    long = Cursor(7, ("o", "n", "a" * (pass_context.MAX_CURSOR + 1), "u1", "s1", "spend"))

    assert len(long.text()) <= pass_context.MAX_CURSOR
    assert Cursor.parse(long.text()) == Cursor(7, ("o", "n", "", "", "", ""))


@pytest.mark.parametrize(
    "text",
    [
        "",
        "{}",
        "[1, 2]",
        "not json",
        '{"since": 7, "after": ["o"], "passed": false}',
        '{"since": 7, "after": ["o", "n", "a", "u1", "s1", "spend"], "passed": false}',
    ],
    ids=["none", "no-walk", "not-an-object", "not-json", "half-a-namespace", "a-key"],
)
def test_a_cursor_that_names_no_place_the_walk_stores_starts_the_walk_again(text: str) -> None:
    assert Cursor.parse(text) is None


async def test_the_walk_reads_the_clock_of_the_store_that_judges_the_beats(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The start of a walk and the time of a beat are read in epoch milliseconds on
    ClickHouse's clock, and under the Postgres authority on Postgres's: the store whose
    clock `instances.read_below` judges the beats on."""

    class _Clock:
        async def query_one(self, sql: str, params: Any = None, **kw: Any) -> dict[str, int]:
            assert "now64" in sql
            return {"t": 1_700_000_000_123_456_789}

    async def postgres_clock() -> datetime:
        return datetime.fromtimestamp(1_800_000_000.5, UTC)

    monkeypatch.setattr(key_walk, "get_client", _Clock)
    monkeypatch.setattr(records_copy, "clock", postgres_clock)

    monkeypatch.setattr(pg, "enabled", lambda: False)
    assert await key_walk.clock_ms() == 1_700_000_000_123
    monkeypatch.setattr(pg, "enabled", lambda: True)
    assert await key_walk.clock_ms() == 1_800_000_000_500


async def test_a_keys_head_is_read_strong_and_is_the_unredacted_one_under_its_namespace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The head a key's operands are judged by is read through the read either authority
    serves, with sequential consistency and whatever a reader may see. It is the head
    stored under the namespace itself that is not redacted: a head under the namespace's
    derived shadow and a redacted head hold no text that keeps an operand."""
    asked: list[tuple[Any, ...]] = []
    heads: list[SimpleNamespace] = []

    async def live_heads_of_key(identity: Any, memory_key: str, **how: Any) -> list[Any]:
        asked.append((identity.org, identity.namespace, identity.agent, memory_key, how))
        return heads

    monkeypatch.setattr(reads, "live_heads_of_key", live_heads_of_key)
    shadow = SimpleNamespace(namespace="n~derived", redacted_at=None, content_sha256=_SHA)
    scrubbed_at = datetime.fromtimestamp(1_800_000_000, UTC)
    stamped = SimpleNamespace(namespace="n", redacted_at=scrubbed_at, content_sha256=_SHA)
    live = SimpleNamespace(namespace="n", redacted_at=None, content_sha256=_OTHER_SHA)

    heads[:] = [shadow, stamped]
    assert await redacted_operands._head_sha("o", "n", _KEY) == ""
    heads[:] = [shadow, live]
    assert await redacted_operands._head_sha("o", "n", _KEY) == _OTHER_SHA
    assert asked == [("o", "n", "a", "spend", {"scope": WHOLE_NAMESPACE, "strong": True})] * 2


async def test_a_pages_read_has_a_deadline_of_its_own_and_its_head_reads_decide(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The read of a page's keys runs under the page read's deadline, in place of a
    read's own, and the head read of each key, which decides what the page deletes, is a
    decision read under the read's own deadline. Neither outlasts the page. Fails when
    the page's read is left to a read's deadline, or a head is read outside the decision
    block."""
    seen: dict[str, Any] = {}

    async def keys(org: str, namespace: str, after: Any) -> list[Any]:
        seen["page"] = statement_timeout_var.get()
        return [redaction.RedactedOperands("a", "-", "-", "spend", (_SHA,))]

    async def live_heads_of_key(identity: Any, memory_key: str, **how: Any) -> list[Any]:
        seen["head"] = (statement_timeout_var.get(), decision_reads_var.get())
        return [SimpleNamespace(namespace="n", redacted_at=None, content_sha256=_SHA)]

    monkeypatch.setattr(redaction, "redacted_operand_keys", keys)
    monkeypatch.setattr(reads, "live_heads_of_key", live_heads_of_key)

    found, deleted = await redacted_operands._swept("o", "n", ("", "", "", ""))

    assert ([held.memory_key for held in found], deleted) == (["spend"], 0)
    assert seen == {"page": redacted_operands._PAGE_READ_S, "head": (0.0, True)}
    assert redacted_operands._PAGE_READ_S == 60.0
    assert (statement_timeout_var.get(), decision_reads_var.get()) == (0.0, False)
