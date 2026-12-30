"""A working-memory block written after restricted reads carries its label: stored in its
namespace's derived shadow, one head across the two names, read only through the request's
label scope (docs/architecture/labels.md, "Working memory"). A fake client answers the block
read with the rows given, and a fake loader gives the label scope; the run scratchpad's read
also runs as real SQL on clickhouse-local, where the binary is installed."""

from __future__ import annotations

import dataclasses
import re
from contextlib import asynccontextmanager
from typing import Any

import pytest
from fastapi import HTTPException

from server.auth import aliases
from server.core import instances, label_scope, lease_writes, request_work
from server.core.errors import BackendUnavailableError, OverloadedError, ValidationError
from server.core.label_scope import LabelScope
from server.core.set_ids import set_id
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.memory.api.models_working_memory import (
    WorkingMemoryAppendInput,
    WorkingMemoryDeleteInput,
    WorkingMemoryGetInput,
    WorkingMemoryRenderInput,
    WorkingMemoryReplaceInput,
    WorkingMemorySetInput,
)
from server.memory.app import after_write, labels, scratchpad
from server.memory.app import working_memory as wm
from server.memory.domain.labels import LabelSet
from server.settings import settings
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl

pytestmark = pytest.mark.asyncio

IDENTITY = {
    "org": "acme",
    "namespace": "c",
    "agent": "a",
    "user_id": "u",
    "session_id": "s",
    "run_id": "run-1",
    "block_key": "notes",
}
SHADOW = "c~derived"
R1 = ("r1#0",)
R1_SET = set_id(R1)
# The entry of a bot's read for one person, `p`.
FOR_P = ("user:p/sa:x",)


def _label(*entries: str) -> LabelSet:
    return LabelSet(entries=entries, reach_removed=(), writer_rule="person", writer_kind="person")


def _row(namespace: str, version: int, content: str, *, entries: tuple[str, ...] = ()) -> dict:
    return {
        "namespace": namespace,
        "block_key": "notes",
        "content": content,
        "char_limit": 4096,
        "version": version,
        "created_at": "first-write",
        "updated_at": None,
        "tombstoned_at": None,
        "input_namespaces": list(entries),
        "label_set_id": set_id(entries),
        "reach_removed": [],
        "derived_from_run": "",
    }


def _tombstone(row: dict[str, Any]) -> dict[str, Any]:
    return {**row, "tombstoned_at": "deleted"}


class _CH:
    """Answers the block read with `rows` and any other read, whose SQL `listing` keeps,
    with `listed`; records each insert and each label set stored, in order, in `events`."""

    def __init__(self, rows: list[dict[str, Any]], listed: list[dict[str, Any]] | None = None):
        self.rows = rows
        self.listed = listed or []
        self.listing: list[str] = []
        self.events: list[tuple[Any, ...]] = []

    async def query_all(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
        if "{names:Array(String)}" in sql:
            assert params["names"] == ["c", SHADOW]
            uid = params["uid"]
            return [dict(r) for r in self.rows if r.get("user_id", uid) == uid]
        self.listing.append(sql)
        return [dict(r) for r in self.listed]

    async def insert(self, table: str, rows: list[dict[str, Any]]) -> None:
        assert table == "loom.working_memory"
        self.events.append(("insert", [dict(r) for r in rows]))

    @property
    def inserted(self) -> list[dict[str, Any]]:
        """Every row inserted, in order."""
        return [r for e in self.events if e[0] == "insert" for r in e[1]]


@pytest.fixture
def served(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, int]]:
    """The blocks a read notes for the run's record: (namespace, label set id)."""
    noted: list[tuple[str, int]] = []

    def note(namespace: str, *, label_set_id: int, reach_removed: Any) -> None:
        noted.append((namespace, label_set_id))

    monkeypatch.setattr(request_work, "note_served_row", note)
    return noted


def _env(
    monkeypatch: pytest.MonkeyPatch,
    ch: _CH,
    *,
    admitted: bool,
    sets: tuple[int, ...] = (R1_SET,),
    fleet_at: int = label_scope.LABELLED_BLOCKS_MIGRATION,
) -> None:
    """The client, a lease that records nothing, a label scope of `c` whose loader read the
    shadow's `sets` (`[r1#0]`'s) and admits them when `admitted`, and a fleet whose every
    build runs `fleet_at`."""

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        shadows = {SHADOW: sets} if admitted else {}
        return LabelScope(targets=targets, shadows=shadows, loaded={SHADOW: frozenset(sets)})

    @asynccontextmanager
    async def fenced_many(names: list[str], *, ch: Any = None, wait_s: float = 0.0):
        yield lambda value: None

    async def record_write(org: str, target: str, label: LabelSet, *, actor: str) -> None:
        ch.events.append(("record_write", target, label.entries))

    async def fleet_at_cached(migration: int) -> bool:
        return fleet_at >= migration

    async def no_items(org: str, shadow: str, label_set: int) -> tuple[int, tuple[Any, ...]]:
        return 0, ()  # the shadow's sets carry no item

    monkeypatch.setattr(wm, "get_client", lambda: ch)
    monkeypatch.setattr(label_scope, "_loader", load)
    monkeypatch.setattr(lease_writes, "fenced_many", fenced_many)
    monkeypatch.setattr(labels, "record_write", record_write)
    monkeypatch.setattr(instances, "fleet_at_cached", fleet_at_cached)
    monkeypatch.setattr(labels, "items_of_set", no_items)


async def _labelled_r1(ctx: Any, declared: Any, **_: Any) -> LabelSet:
    return dataclasses.replace(_label(*R1), derived_from_run="x0")


async def test_a_labelled_set_is_stored_in_the_shadow_and_retires_the_target_head(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the block is stored under its namespace, before its label set, or with
    the namespace's head left live beside it, or when the head's tombstone is sent before
    the row or in its insert."""
    ch = _CH([_row("c", 10, "plain")])
    _env(monkeypatch, ch, admitted=True)
    monkeypatch.setattr(labels, "label_for_write", _labelled_r1)
    out = await wm.handle_working_memory_set_op(WorkingMemorySetInput(**IDENTITY, content="x"))

    assert [e[0] for e in ch.events] == ["record_write", "insert", "insert"]
    (_, [row]), (_, [retired]) = ch.events[1:]
    assert (row["namespace"], row["content"], row["tombstoned_at"]) == (SHADOW, "x", None)
    assert (row["input_namespaces"], row["label_set_id"]) == (list(R1), R1_SET)
    assert (row["reach_removed"], row["derived_from_run"]) == ([], "x0")
    assert (retired["content"], retired["derived_from_run"]) == ("plain", "")
    assert (retired["namespace"], retired["version"]) == ("c", row["version"])
    assert retired["tombstoned_at"] is not None and row["version"] > 10
    assert (out.label_checked, out.input_namespaces) == (True, ["r1"])


async def test_a_labelled_write_makes_its_request_one_that_touched_a_labelled_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The block a labelled write stores is noted, so the request's ledger row keeps no
    payload (`request_work.touched_labelled`); a plain write over a plain head is not."""

    async def plain(ctx: Any, declared: Any, **_: Any) -> LabelSet:
        return _label()

    for label_for_write, touched in ((_labelled_r1, True), (plain, False)):
        ch = _CH([_row("c", 10, "plain")])
        _env(monkeypatch, ch, admitted=True)
        monkeypatch.setattr(labels, "label_for_write", label_for_write)
        with request_work.bind(request_work.RequestWork()):
            await wm.handle_working_memory_set_op(WorkingMemorySetInput(**IDENTITY, content="x"))
            assert request_work.touched_labelled() is touched


async def test_a_labelled_block_waits_for_every_build_to_read_both_names(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a labelled block, or its label set, is stored while a build that reads
    and writes a block under its namespace alone still serves, or an unlabelled one waits
    for it."""
    ch = _CH([_row("c", 10, "plain")])
    _env(monkeypatch, ch, admitted=True, fleet_at=label_scope.LABELLED_BLOCKS_MIGRATION - 1)
    monkeypatch.setattr(labels, "label_for_write", _labelled_r1)

    with pytest.raises(OverloadedError) as refused:
        await wm.handle_working_memory_append_op(
            WorkingMemoryAppendInput(**IDENTITY, addition="more")
        )

    assert (refused.value.extra["reason"], refused.value.extra["retry_after_s"]) == (
        "rollout_incomplete",
        30,
    )
    assert ch.events == []  # neither the block nor its label set

    async def unlabelled(ctx: Any, declared: Any, **_: Any) -> LabelSet:
        return _label()

    monkeypatch.setattr(labels, "label_for_write", unlabelled)
    await wm.handle_working_memory_set_op(WorkingMemorySetInput(**IDENTITY, content="x"))
    assert [(r["namespace"], r["content"]) for r in ch.inserted] == [("c", "x")]


async def test_a_stored_write_is_counted_by_what_its_label_rests_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a block stored as content from outside Loom is not counted as a memory
    write is, or a write refused before its row is."""
    ch = _CH([])
    _env(monkeypatch, ch, admitted=True)
    counted: list[tuple[str, str]] = []
    monkeypatch.setattr(
        labels.metrics,
        "count_write_label_declared_empty",
        lambda op, declaration: counted.append((op, declaration)),
    )

    async def external(ctx: Any, declared: Any, **_: Any) -> LabelSet:
        return dataclasses.replace(_label(), declaration="external")

    monkeypatch.setattr(labels, "label_for_write", external)
    await wm.handle_working_memory_set_op(WorkingMemorySetInput(**IDENTITY, content="x"))
    with pytest.raises(HTTPException):  # the fake holds no block to replace in
        await wm.handle_working_memory_replace_op(
            WorkingMemoryReplaceInput(**IDENTITY, old="x", new="y")
        )

    assert counted == [("working_memory.set", "external")]


class _TombstoneLost(_CH):
    """Fails each insert that holds a tombstone: the other name's retirement."""

    async def insert(self, table: str, rows: list[dict[str, Any]]) -> None:
        if any(r["tombstoned_at"] is not None for r in rows):
            raise ConnectionError("connection reset")
        await super().insert(table, rows)


async def test_a_write_whose_tombstone_is_lost_leaves_its_row_served(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the other name's tombstone can land without the row: the block would
    read as missing, and an append resent after that read would store its addition alone."""
    ch = _TombstoneLost([_row("c", 10, "plain")])
    _env(monkeypatch, ch, admitted=True)

    with pytest.raises(BackendUnavailableError) as unknown:
        await wm.handle_working_memory_append(
            WorkingMemoryAppendInput(**IDENTITY, addition="more"), label=_label(*R1)
        )

    assert unknown.value.extra["outcome_unknown"] is True
    (row,) = ch.inserted
    ch.rows = [*ch.rows, row]  # what a read finds: the row landed, the tombstone did not
    got = await wm.handle_working_memory_get(WorkingMemoryGetInput(**IDENTITY))
    assert got.found and got.content == "plain\nmore"


async def test_a_write_is_accepted_once_its_row_lands_though_its_tombstone_is_lost(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """loom.write_trace's acceptance: stamped when the block's own row returns, so a write
    whose retirement of the other name then fails is accepted."""
    ch = _TombstoneLost([_row("c", 10, "plain")])
    _env(monkeypatch, ch, admitted=True)
    with request_work.http_owner({}):
        bag = request_work.begin()
        with pytest.raises(BackendUnavailableError):
            await wm.handle_working_memory_append(
                WorkingMemoryAppendInput(**IDENTITY, addition="more"), label=_label(*R1)
            )
    assert len(ch.inserted) == 1 and bag.accepted_at is not None


async def test_a_set_over_its_own_limit_is_refused_before_its_label_is_stored(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the op stores the label set of a set its size refuses."""
    ch = _CH([])
    _env(monkeypatch, ch, admitted=True)

    async def label_for_write(ctx: Any, declared: Any, **_: Any) -> LabelSet:
        return _label(*R1)

    monkeypatch.setattr(labels, "label_for_write", label_for_write)
    with pytest.raises(HTTPException) as refused:
        await wm.handle_working_memory_set_op(
            WorkingMemorySetInput(**IDENTITY, content="x" * 9, char_limit=8)
        )

    assert refused.value.detail["code"] == "WORKING_MEMORY_LIMIT_EXCEEDED"
    assert ch.events == []


async def test_an_append_keeps_the_label_of_the_head_it_was_served(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ch = _CH([_tombstone(_row("c", 5, "old")), _row(SHADOW, 5, "secret", entries=R1)])
    _env(monkeypatch, ch, admitted=True)

    out = await wm.handle_working_memory_append(
        WorkingMemoryAppendInput(**IDENTITY, addition="more"), label=_label()
    )

    (row,) = ch.inserted  # the namespace's row is a tombstone already
    assert (row["namespace"], row["content"]) == (SHADOW, "secret\nmore")
    assert (row["input_namespaces"], row["label_set_id"]) == (list(R1), R1_SET)
    assert out.input_namespaces == ["r1"]
    # The union is the head's own set, stored with the head: nothing to store first.
    assert [e[0] for e in ch.events] == ["insert"]


async def test_an_append_that_widens_the_label_stores_the_union_set_first(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ch = _CH([_row(SHADOW, 5, "secret", entries=R1)])
    _env(monkeypatch, ch, admitted=True)

    out = await wm.handle_working_memory_append(
        WorkingMemoryAppendInput(**IDENTITY, addition="more"), label=_label("r2#0")
    )

    assert ch.events[0] == ("record_write", "c", ("r1#0", "r2#0"))
    (row,) = ch.inserted
    assert row["label_set_id"] == set_id(("r1#0", "r2#0"))
    assert out.input_namespaces == ["r1", "r2"]


async def test_a_label_of_the_entries_of_a_head_that_carries_items_is_a_new_set() -> None:
    """Fails when a stored label of the entries alone of a head whose set carries items
    counts as stored with the head: the head's set id names its items too, so the label
    state may lack that set, and the row would name a set no read resolves."""
    head = {
        **_row(SHADOW, 5, "secret", entries=R1),
        "label_set_id": label_scope.label_identity(R1, 9),
    }
    assert wm._new_set(_label(*R1), _label(), head)
    # The head's own set and the write's own label were stored before the write.
    with_items = dataclasses.replace(_label(*R1), item_set_id=9)
    assert not wm._new_set(with_items, _label(), head)
    assert not wm._new_set(_label(*R1), _label(*R1), head)


async def test_an_append_that_widens_the_label_past_the_limit_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when an append over a block at the width limit stores a label wider than the
    limit, or stores its union set or its row before the refusal."""
    ch = _CH([_row(SHADOW, 5, "secret", entries=R1)])
    _env(monkeypatch, ch, admitted=True)
    monkeypatch.setattr(settings, "write_label_max_namespaces", 1)

    with pytest.raises(ValidationError) as refused:
        await wm.handle_working_memory_append(
            WorkingMemoryAppendInput(**IDENTITY, addition="more"), label=_label("r2#0")
        )

    assert (refused.value.extra["reason"], refused.value.extra["cause"]) == (
        "label_too_wide",
        "width",
    )
    assert ch.events == []


async def test_an_unlabelled_set_over_a_labelled_head_moves_it_to_the_namespace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ch = _CH([_tombstone(_row("c", 5, "old")), _row(SHADOW, 5, "secret", entries=R1)])
    _env(monkeypatch, ch, admitted=True)

    await wm.handle_working_memory_set(
        WorkingMemorySetInput(**IDENTITY, content="fresh"), label=_label()
    )

    row, retired = ch.inserted
    assert (row["namespace"], row["content"], row["label_set_id"]) == ("c", "fresh", 0)
    assert (retired["namespace"], retired["content"]) == (SHADOW, "secret")
    assert retired["tombstoned_at"] is not None and retired["version"] == row["version"]


async def test_a_writer_the_shadow_head_is_hidden_from_builds_on_its_own_head(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the hidden text joins the write or its reply, or stays live beside it
    once the write's tasks ran: it is tombstoned after the answer, above the write's
    row."""
    ch = _CH([_row("c", 5, "mine"), _row(SHADOW, 9, "secret", entries=R1)])
    _env(monkeypatch, ch, admitted=False)

    out = await wm.handle_working_memory_append(
        WorkingMemoryAppendInput(**IDENTITY, addition="more"), label=_label()
    )
    await after_write.drain()

    row, retired = ch.inserted
    assert (row["namespace"], row["content"]) == ("c", "mine\nmore")
    assert (row["input_namespaces"], out.input_namespaces) == ([], [])
    assert out.value_length == len("mine\nmore")
    assert (retired["namespace"], retired["tombstoned_at"] is not None) == (SHADOW, True)
    assert retired["version"] > row["version"] > 9


@pytest.mark.parametrize("order", ["tombstone first", "live first"])
async def test_a_get_serves_one_head_and_a_live_row_wins_a_tie(
    monkeypatch: pytest.MonkeyPatch, served: list[tuple[str, int]], order: str
) -> None:
    rows = [_tombstone(_row("c", 7, "old")), _row(SHADOW, 7, "secret", entries=R1)]
    ch = _CH(rows if order == "tombstone first" else rows[::-1])
    _env(monkeypatch, ch, admitted=True)

    got = await wm.handle_working_memory_get(WorkingMemoryGetInput(**IDENTITY))

    assert got.found and got.content == "secret"
    assert served == [(SHADOW, R1_SET)]


async def test_a_get_answers_a_hidden_head_as_missing(
    monkeypatch: pytest.MonkeyPatch, served: list[tuple[str, int]]
) -> None:
    ch = _CH([_tombstone(_row("c", 7, "old")), _row(SHADOW, 7, "secret", entries=R1)])
    _env(monkeypatch, ch, admitted=False)

    assert not (await wm.handle_working_memory_get(WorkingMemoryGetInput(**IDENTITY))).found
    assert served == []


async def test_a_render_resolves_each_key_once_and_notes_the_shadow_set(
    monkeypatch: pytest.MonkeyPatch, served: list[tuple[str, int]]
) -> None:
    """The newest live row per key decides after the label condition, a tombstone retiring
    the row of its own name alone; each served block is noted with its set."""
    ch = _CH([], [_row(SHADOW, 7, "secret", entries=R1)])
    _env(monkeypatch, ch, admitted=True)

    out = await wm.handle_working_memory_render_op(
        WorkingMemoryRenderInput(**{k: v for k, v in IDENTITY.items() if k != "block_key"})
    )

    assert out.rendered == '<working-memory block="notes">secret</working-memory>'
    (sql,) = ch.listing
    assert "AND tombstoned_at IS NULL\n" in sql and "ORDER BY block_key, version DESC" in sql
    assert sql.index("tombstoned_at IS NULL") < sql.index("LIMIT 1 BY block_key")
    # The names come from the label scope alone, the shadow's with its readable sets.
    assert "{ns:String}" not in sql and "label_set_id IN {ls_l0:Array(UInt64)}" in sql
    assert served == [(SHADOW, R1_SET)]


async def test_the_scratchpad_reads_keep_one_row_per_block(
    monkeypatch: pytest.MonkeyPatch, served: list[tuple[str, int]]
) -> None:
    """Fails when a scratchpad read keeps more than one row of a block, lets a tombstone
    stand as a block or hide the live row of the other name, or notes a block before the
    rendering picks the blocks it serves."""
    ch = _CH([], [_row(SHADOW, 7, "secret", entries=R1)])
    _env(monkeypatch, ch, admitted=True)
    monkeypatch.setattr(scratchpad, "request_scope", lambda: WHOLE_NAMESPACE)

    ran = await scratchpad.run_rows(ch, "acme", "c", "run-1", limit=5)
    await scratchpad._session_rows(ch, "acme", "c", agent="a", user_id="u", session_id="s", limit=5)

    assert [r["content"] for r in ran] == ["secret"]
    block = "agent, user_id, session_id, run_id, block_key"
    for sql in ch.listing:
        assert f"ORDER BY {block}, version DESC" in sql and "isNull(tombstoned_at)" not in sql
        assert sql.index("AND tombstoned_at IS NULL") < sql.index(f"LIMIT 1 BY {block}")
        assert "label_set_id IN {ls_l0:Array(UInt64)}" in sql
    assert len(ch.listing) == 2 and served == []


async def test_a_scratchpad_notes_only_the_blocks_its_text_carries(
    monkeypatch: pytest.MonkeyPatch, served: list[tuple[str, int]]
) -> None:
    """Fails when a block no reply carries is noted for the run's record: a session block
    whose key a run block holds, or one the cut at `max_chars` leaves out. Its label would
    then hide the run's later writes from readers they should reach."""
    plan = {**_row("c", 8, "ship friday"), "block_key": "plan"}
    ch = _CH([], [plan, _row(SHADOW, 7, "secret", entries=R1)])
    _env(monkeypatch, ch, admitted=True)
    monkeypatch.setattr(scratchpad, "request_scope", lambda: WHOLE_NAMESPACE)

    # The session read answers the run's keys again: each block is noted once.
    whole = await scratchpad.load("acme", "c", "a", "u", "s", "run-1", max_chars=2000, ch=ch)
    assert whole is not None and whole.block_keys == ["plan", "notes"]
    assert served == [("c", 0), (SHADOW, R1_SET)]

    served.clear()
    # "## plan\nship friday" is 19 characters, and the cut falls inside it.
    cut = await scratchpad.load("acme", "c", "a", "u", "s", "run-1", max_chars=25, ch=ch)
    assert cut is not None and cut.truncated and "secret" not in cut.rendered
    assert served == [("c", 0)]

    served.clear()
    # The ask's render counts the blocks' content: "ship friday" is 11 characters.
    text = await wm.render_run_blocks("acme", "c", "run-1", ch=ch, max_chars=11)
    assert text == _fenced_block("plan", "ship friday", text) and served == [("c", 0)]

    served.clear()
    text = await wm.render_run_blocks("acme", "c", "run-1", ch=ch, max_chars=14)
    assert text == "\n\n".join(
        [_fenced_block("plan", "ship friday", text), _fenced_block("notes", "sec", text)]
    )
    assert served == [("c", 0), (SHADOW, R1_SET)]


def _fenced_block(key: str, content: str, text: str) -> str:
    """The run block `key` as the ask's prompt prints it, under the code `text` opens
    its first marker with."""
    opened = re.search(r"<<memory [\w.:/#@+-]+ ([0-9a-f]{8})>>\n", text)
    assert opened is not None, text
    nonce = opened.group(1)
    return f"## run:{key}\n<<memory run:{key} {nonce}>>\n{content}\n<</memory {nonce}>>"


def _stored(namespace: str, key: str, version: int, content: str, **columns: Any) -> str:
    """An insert of one row of run-1's block `key` written at day `version`."""
    row = {
        **{k: v for k, v in IDENTITY.items() if k != "block_key"},
        "namespace": namespace,
        "block_key": key,
        "content": content,
        "version": version,
        "updated_at": f"2026-01-{version:02d} 00:00:00",
        **columns,
    }
    values = ", ".join(
        str(v) if isinstance(v, int) else repr(v) if isinstance(v, str) else f"{list(v)!r}"
        for v in row.values()
    )
    return f"INSERT INTO loom.working_memory ({', '.join(row)}) VALUES ({values})"


def _moved_blocks() -> LocalCH:
    """run-1's blocks on the table as schema.sql has it: `notes` set from r1's reads over a
    plain block, `plan` set plainly over a labelled block, each write's row stored with a
    tombstone of the other name's row at its version."""
    tombstone = {"tombstoned_at": "2026-01-09 00:00:00"}
    labelled = {"input_namespaces": list(R1), "label_set_id": R1_SET}
    return LocalCH(
        ddl("working_memory"),
        _stored("c", "notes", 7, "plain", **tombstone),
        _stored(SHADOW, "notes", 7, "secret", **labelled),
        _stored("c", "plan", 6, "ship friday"),
        _stored(SHADOW, "plan", 6, "old secret", **labelled, **tombstone),
    )


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.parametrize("admitted", [False, True], ids=["teammate", "writer"])
async def test_a_render_serves_a_labelled_block_to_its_readers_alone(
    monkeypatch: pytest.MonkeyPatch, served: list[tuple[str, int]], admitted: bool
) -> None:
    """working_memory.render as real SQL (`_moved_blocks`): per key the newest row the
    reader's scope admits serves, a live row before the other name's tombstone of its
    version, and a tombstone drops the key. Fails when a teammate who holds `c` and not
    `r1` is served the labelled text or the stale plain one, or its writer is not served
    the labelled text."""
    local = _moved_blocks()
    _env(monkeypatch, _CH([]), admitted=admitted)
    monkeypatch.setattr(wm, "get_client", lambda: local)

    out = await wm.handle_working_memory_render_op(
        WorkingMemoryRenderInput(**{k: v for k, v in IDENTITY.items() if k != "block_key"})
    )

    plan = '<working-memory block="plan">ship friday</working-memory>'
    if admitted:
        assert out.rendered == f'<working-memory block="notes">secret</working-memory>\n{plan}'
        assert served == [(SHADOW, R1_SET), ("c", 0)]
    else:
        assert out.rendered == plan and served == [("c", 0)]


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.parametrize("admitted", [False, True], ids=["teammate", "writer"])
async def test_the_run_scratchpad_serves_a_labelled_block_to_its_readers_alone(
    monkeypatch: pytest.MonkeyPatch, served: list[tuple[str, int]], admitted: bool
) -> None:
    """The run's read as real SQL, on the rows of `_moved_blocks`: per block the newest row
    the reader's scope admits serves, a live row before the other name's tombstone of its
    version, and a tombstone drops the block. Fails when a teammate who holds `c` and not
    `r1` is served the labelled text, or its writer is not."""
    local = _moved_blocks()
    _env(monkeypatch, _CH([]), admitted=admitted)
    monkeypatch.setattr(scratchpad, "request_scope", lambda: WHOLE_NAMESPACE)

    text = await wm.render_run_blocks("acme", "c", "run-1", ch=local)

    plan = _fenced_block("plan", "ship friday", text)
    if admitted:
        assert text == f"{_fenced_block('notes', 'secret', text)}\n\n{plan}"
        assert served == [(SHADOW, R1_SET), ("c", 0)]
    else:
        assert text == plan and served == [("c", 0)]


async def test_a_block_labelled_for_one_person_is_written_under_that_persons_handle(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a block whose label names a person is stored under another user than
    the person's login handle as the directory spells it (`P`, the entry's `p`), where a
    user erasure under that handle would not find it, or under the handle while the write
    named another user, the entry's spelling included: read by its exact identity, the
    block would be missing to its writer, and an append resent after that read would
    store a second copy."""
    ch = _CH(
        [
            {**_row(SHADOW, 5, "for p", entries=FOR_P), "user_id": "P"},
            {**_row("c", 6, "mine"), "user_id": "-"},
        ]
    )
    _env(monkeypatch, ch, admitted=True, sets=(set_id(FOR_P),))

    async def label_for_write(ctx: Any, declared: Any, **_: Any) -> LabelSet:
        return _label(*FOR_P)

    async def account_handle(org: str, name: str) -> str | None:
        return "P" if name == "p" else None

    monkeypatch.setattr(labels, "label_for_write", label_for_write)
    monkeypatch.setattr(aliases, "account_handle", account_handle)
    for user in ("-", "p"):
        with pytest.raises(ValidationError) as refused:
            await wm.handle_working_memory_append_op(
                WorkingMemoryAppendInput(**{**IDENTITY, "user_id": user}, addition="more")
            )
        assert refused.value.extra["reason"] == "person_entry_user"
        assert "user_id 'P'" in str(refused.value), user
    assert ch.events == []  # neither the block nor its label set

    as_p = {**IDENTITY, "user_id": "P"}
    out = await wm.handle_working_memory_append_op(
        WorkingMemoryAppendInput(**as_p, addition="more")
    )

    (row,) = ch.inserted
    assert (row["user_id"], row["namespace"], row["content"]) == ("P", SHADOW, "for p\nmore")
    assert out.input_namespaces == list(FOR_P)


async def test_a_delete_of_a_hidden_head_retires_it_and_answers_not_deleted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ch = _CH([_tombstone(_row("c", 5, "old")), _row(SHADOW, 7, "secret", entries=R1)])
    _env(monkeypatch, ch, admitted=False)

    out = await wm.handle_working_memory_delete(WorkingMemoryDeleteInput(**IDENTITY))
    await after_write.drain()

    assert out.deleted is False
    (retired,) = ch.inserted
    assert (retired["namespace"], retired["tombstoned_at"] is not None) == (SHADOW, True)
    assert retired["version"] > 7


async def test_a_delete_retires_the_block_under_both_names(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A block both names hold live (written by a build that stores no shadow) is gone
    under each after one delete."""
    ch = _CH([_row("c", 9, "plain"), _row(SHADOW, 7, "secret", entries=R1)])
    _env(monkeypatch, ch, admitted=True)

    out = await wm.handle_working_memory_delete(WorkingMemoryDeleteInput(**IDENTITY))

    assert out.deleted is True
    retired = ch.inserted
    assert sorted(r["namespace"] for r in retired) == ["c", SHADOW]
    assert len({r["version"] for r in retired}) == 1 and retired[0]["version"] > 9


@pytest.mark.parametrize(
    ("admitted", "touched"), [(True, True), (False, False)], ids=["served", "hidden"]
)
async def test_a_delete_of_a_served_labelled_block_makes_its_request_touch_one(
    monkeypatch: pytest.MonkeyPatch, admitted: bool, touched: bool
) -> None:
    """Fails when the delete of a labelled block its caller is served leaves the request's
    ledger row its key (`request_work.touched_labelled`), or the delete of one hidden
    from the caller, which it is served none of, marks it."""
    ch = _CH([_tombstone(_row("c", 5, "old")), _row(SHADOW, 7, "secret", entries=R1)])
    _env(monkeypatch, ch, admitted=admitted)
    with request_work.bind(request_work.RequestWork()):
        out = await wm.handle_working_memory_delete(WorkingMemoryDeleteInput(**IDENTITY))
        assert (out.deleted, request_work.touched_labelled()) == (touched, touched)


async def test_a_replace_refused_over_a_labelled_head_makes_its_request_touch_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a replace refused over a labelled head it is served, whose refusal names
    the block, leaves the request's ledger row its key and the refusal's message."""
    ch = _CH([_row(SHADOW, 7, "secret", entries=R1)])
    _env(monkeypatch, ch, admitted=True)
    with request_work.bind(request_work.RequestWork()):
        with pytest.raises(HTTPException) as refused:
            await wm.handle_working_memory_replace(
                WorkingMemoryReplaceInput(**IDENTITY, old="absent", new="x"), label=_label()
            )
        assert refused.value.detail["code"] == "SUBSTRING_NOT_FOUND"
        assert request_work.touched_labelled()
    assert ch.events == []


# --- a person's kept block beside the shared one ---------------------------------------------

X = "x@example.com"
KEPT = ("r1#0", label_scope.kept_entry(X))
KEPT_SET = set_id(KEPT)


def _kept_env(monkeypatch: pytest.MonkeyPatch, ch: _CH, *, person: str) -> None:
    """`_env` with a label scope of `c` whose shadow holds x's kept set, readable by x
    alone, and a request that reads as `person` under per-item rows."""
    from server.core.per_item_scope import Rows

    _env(monkeypatch, ch, admitted=True)

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return LabelScope(
            targets=targets,
            shadows={SHADOW: (KEPT_SET,) if person == X else ()},
            kept={SHADOW: frozenset({KEPT_SET})},
        )

    monkeypatch.setattr(label_scope, "_loader", load)
    monkeypatch.setattr(labels, "_reader", lambda: (person, Rows.ADMITTED))


async def _get(ch: _CH, monkeypatch: pytest.MonkeyPatch, person: str) -> str | None:
    _kept_env(monkeypatch, ch, person=person)
    got = await wm.handle_working_memory_get(WorkingMemoryGetInput(**IDENTITY))
    return got.content if got.found else None


async def test_a_kept_block_is_stored_beside_the_shared_one_and_never_retires_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """x's kept write tombstones nothing; a teammate's write of the shared block leaves
    x's kept block live. x reads the newer of the two, the teammate the shared one."""
    ch = _CH([_row("c", 10, "the team's plan")])
    _kept_env(monkeypatch, ch, person=X)
    await wm.handle_working_memory_set(
        WorkingMemorySetInput(**IDENTITY, content="my plan"), label=_label(*KEPT)
    )
    (row,) = ch.inserted
    assert (row["namespace"], row["content"], row["tombstoned_at"]) == (SHADOW, "my plan", None)
    assert row["label_set_id"] == KEPT_SET

    ch = _CH([_row("c", 10, "the team's plan"), _row(SHADOW, 12, "my plan", entries=KEPT)])
    _kept_env(monkeypatch, ch, person="y@example.com")
    await wm.handle_working_memory_set(
        WorkingMemorySetInput(**IDENTITY, content="the team's new plan"), label=_label()
    )
    (row,) = ch.inserted
    assert (row["namespace"], row["content"]) == ("c", "the team's new plan")
    assert await _get(ch, monkeypatch, X) == "my plan"
    assert await _get(ch, monkeypatch, "y@example.com") == "the team's plan"


async def test_a_delete_of_a_kept_block_leaves_the_shared_one_and_the_reverse(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """x, served their kept block, deletes it alone: the shared block stays for every
    reader, x included. A teammate served the shared block deletes it alone: x's kept
    block stays, and x reads it."""
    shared, kept = _row("c", 10, "the team's plan"), _row(SHADOW, 12, "my plan", entries=KEPT)
    ch = _CH([shared, kept])
    _kept_env(monkeypatch, ch, person=X)
    out = await wm.handle_working_memory_delete(WorkingMemoryDeleteInput(**IDENTITY))
    (gone,) = ch.inserted
    assert out.deleted and (gone["namespace"], gone["tombstoned_at"] is not None) == (SHADOW, True)
    after = _CH([shared, gone])
    assert await _get(after, monkeypatch, X) == "the team's plan"
    assert await _get(after, monkeypatch, "y@example.com") == "the team's plan"

    ch = _CH([shared, kept])
    _kept_env(monkeypatch, ch, person="y@example.com")
    out = await wm.handle_working_memory_delete(WorkingMemoryDeleteInput(**IDENTITY))
    (gone,) = ch.inserted
    assert out.deleted and (gone["namespace"], gone["tombstoned_at"] is not None) == ("c", True)
    after = _CH([gone, kept])
    assert await _get(after, monkeypatch, X) == "my plan"
    assert await _get(after, monkeypatch, "y@example.com") is None


async def test_a_delete_that_would_remove_only_a_kept_block_it_is_not_served_removes_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ch = _CH([_row(SHADOW, 12, "my plan", entries=KEPT)])
    _kept_env(monkeypatch, ch, person="y@example.com")
    out = await wm.handle_working_memory_delete(WorkingMemoryDeleteInput(**IDENTITY))
    assert out.deleted is False and ch.events == []


async def test_a_write_over_another_persons_kept_block_under_its_name_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A teammate's labelled write would land on x's kept block under the shadow, which the
    teammate does not read: 422 `row_key_held`, naming nothing of it, nothing stored."""
    ch = _CH([_row("c", 10, "the team's plan"), _row(SHADOW, 12, "my plan", entries=KEPT)])
    _kept_env(monkeypatch, ch, person="y@example.com")
    with pytest.raises(ValidationError) as raised:
        await wm.handle_working_memory_set(
            WorkingMemorySetInput(**IDENTITY, content="ours"), label=_label(*R1)
        )
    assert raised.value.extra == {"reason": "row_key_held"}
    assert "kept" not in str(raised.value)
    assert ch.events == []


async def test_a_declassified_kept_block_leaves_the_shared_one_live(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A declassification's rewrite of x's kept block, which stays kept and in the
    shadow, retires no shared block under the namespace."""
    ch = _CH([_row("c", 10, "the team's plan"), _row(SHADOW, 12, "my plan", entries=KEPT)])
    _kept_env(monkeypatch, ch, person=X)
    block = wm.BlockAt(**IDENTITY)
    kept_only = _label(label_scope.kept_entry(X))
    assert await wm.relabel_block(block, at=(SHADOW, 12), label=kept_only)
    (row,) = ch.inserted
    assert (row["namespace"], row["content"], row["tombstoned_at"]) == (SHADOW, "my plan", None)


async def test_a_write_or_delete_whose_label_state_is_unread_refuses_and_keeps_the_kept_block(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The loader could not read the shadow's sets (`shadows_unread`, a scope that names no
    org), and the kept block's set cannot be read by id in the block's org either: whether
    it is kept is unknown, so a shared write that would retire it and a delete that would
    remove it both answer 503 with nothing written, rather than take it for the shared
    block."""
    from server.auth import namespace_labels
    from server.auth.namespace_labels import LabelStateUnavailable
    from server.core.per_item_scope import Rows

    ch = _CH([_row("c", 10, "the team's plan"), _row(SHADOW, 12, "my plan", entries=KEPT)])
    _env(monkeypatch, ch, admitted=True)

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return LabelScope(targets=targets, shadows_unread=True)

    async def sets_by_id(org: str, shadow: str, ids: Any) -> dict[int, tuple[str, ...]]:
        assert (org, shadow, set(ids)) == ("acme", SHADOW, {KEPT_SET})
        raise RuntimeError("replica down")

    monkeypatch.setattr(label_scope, "_loader", load)
    monkeypatch.setattr(labels, "_reader", lambda: ("y@example.com", Rows.ADMITTED))
    monkeypatch.setattr(namespace_labels, "sets_by_id", sets_by_id)
    with pytest.raises(LabelStateUnavailable):
        await wm.handle_working_memory_set(
            WorkingMemorySetInput(**IDENTITY, content="the team's new plan"), label=_label()
        )
    with pytest.raises(LabelStateUnavailable):
        await wm.handle_working_memory_delete(WorkingMemoryDeleteInput(**IDENTITY))
    assert ch.events == []
