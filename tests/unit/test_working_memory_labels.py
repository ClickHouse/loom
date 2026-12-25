"""A working-memory block written after restricted reads carries its label: stored in its
namespace's derived shadow, one head across the two names, read only through the request's
label scope (docs/architecture/labels.md, "Working memory"). ClickHouse-free: a fake client
answers the block read with the rows given, and a fake loader gives the label scope."""

from __future__ import annotations

from contextlib import asynccontextmanager
from typing import Any

import pytest

from server.core import label_scope, lease_writes, request_work
from server.core.label_scope import LabelScope
from server.core.set_ids import set_id
from server.memory.api.models_working_memory import (
    WorkingMemoryAppendInput,
    WorkingMemoryDeleteInput,
    WorkingMemoryGetInput,
    WorkingMemoryRenderInput,
    WorkingMemorySetInput,
)
from server.memory.app import labels
from server.memory.app import working_memory as wm
from server.memory.domain.labels import LabelSet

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
            return [dict(r) for r in self.rows]
        self.listing.append(sql)
        return [dict(r) for r in self.listed]

    async def insert(self, table: str, rows: list[dict[str, Any]]) -> None:
        assert table == "loom.working_memory"
        self.events.append(("insert", [dict(r) for r in rows]))

    @property
    def inserted(self) -> list[dict[str, Any]]:
        (rows,) = [e[1] for e in self.events if e[0] == "insert"]
        return rows


@pytest.fixture
def served(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, int]]:
    """The blocks a read notes for the run's record: (namespace, label set id)."""
    noted: list[tuple[str, int]] = []

    def note(namespace: str, *, label_set_id: int, reach_removed: Any) -> None:
        noted.append((namespace, label_set_id))

    monkeypatch.setattr(request_work, "note_served_row", note)
    return noted


def _env(monkeypatch: pytest.MonkeyPatch, ch: _CH, *, admitted: bool) -> None:
    """The client, a lease that records nothing, and a label scope of `c` that admits the
    shadow's `[r1#0]` set when `admitted`."""

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return LabelScope(targets=targets, shadows={SHADOW: (R1_SET,)} if admitted else {})

    @asynccontextmanager
    async def fenced_many(names: list[str], *, ch: Any = None, wait_s: float = 0.0):
        yield lambda value: None

    async def record_write(org: str, target: str, label: LabelSet, *, actor: str) -> None:
        ch.events.append(("record_write", target, label.entries))

    async def no_items(org: str, shadow: str, label_set: int) -> tuple[int, tuple[Any, ...]]:
        return 0, ()  # the shadow's sets carry no item

    monkeypatch.setattr(wm, "get_client", lambda: ch)
    monkeypatch.setattr(label_scope, "_loader", load)
    monkeypatch.setattr(lease_writes, "fenced_many", fenced_many)
    monkeypatch.setattr(labels, "record_write", record_write)
    monkeypatch.setattr(labels, "items_of_set", no_items)


async def test_a_labelled_set_is_stored_in_the_shadow_and_retires_the_target_head(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the block is stored under its namespace, before its label set, or with
    the namespace's head left live beside it."""
    ch = _CH([_row("c", 10, "plain")])
    _env(monkeypatch, ch, admitted=True)

    async def label_for_write(ctx: Any, declared: Any) -> LabelSet:
        return _label(*R1)

    monkeypatch.setattr(labels, "label_for_write", label_for_write)
    out = await wm.handle_working_memory_set_op(WorkingMemorySetInput(**IDENTITY, content="x"))

    assert [e[0] for e in ch.events] == ["record_write", "insert"]
    row, retired = ch.inserted
    assert (row["namespace"], row["content"], row["tombstoned_at"]) == (SHADOW, "x", None)
    assert (row["input_namespaces"], row["label_set_id"]) == (list(R1), R1_SET)
    assert (retired["namespace"], retired["version"]) == ("c", row["version"])
    assert retired["tombstoned_at"] is not None and row["version"] > 10
    assert (out.label_checked, out.input_namespaces) == (True, ["r1"])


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
    """Fails when the hidden text joins the write or its reply, or stays live beside it."""
    ch = _CH([_row("c", 5, "mine"), _row(SHADOW, 9, "secret", entries=R1)])
    _env(monkeypatch, ch, admitted=False)

    out = await wm.handle_working_memory_append(
        WorkingMemoryAppendInput(**IDENTITY, addition="more"), label=_label()
    )

    row, retired = ch.inserted
    assert (row["namespace"], row["content"]) == ("c", "mine\nmore")
    assert (row["input_namespaces"], out.input_namespaces) == ([], [])
    assert out.value_length == len("mine\nmore")
    assert (retired["namespace"], retired["tombstoned_at"] is not None) == (SHADOW, True)
    assert row["version"] == retired["version"] > 9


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
    """The newest row per key decides after the label condition, a live row before a
    tombstone of its version, and a tombstone drops the key; each served block is noted
    with its set."""
    ch = _CH([], [_row(SHADOW, 7, "secret", entries=R1)])
    _env(monkeypatch, ch, admitted=True)

    out = await wm.handle_working_memory_render(
        WorkingMemoryRenderInput(**{k: v for k, v in IDENTITY.items() if k != "block_key"})
    )

    assert out.rendered == '<working-memory block="notes">secret</working-memory>'
    (sql,) = ch.listing
    assert "ORDER BY block_key, version DESC, isNull(tombstoned_at) DESC" in sql
    assert "LIMIT 1 BY block_key" in sql and "WHERE tombstoned_at IS NULL" in sql
    # The names come from the label scope alone, the shadow's with its readable sets.
    assert "{ns:String}" not in sql and "label_set_id IN {ls_l0:Array(UInt64)}" in sql
    assert served == [(SHADOW, R1_SET)]


async def test_a_delete_of_a_hidden_head_retires_it_and_answers_not_deleted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ch = _CH([_tombstone(_row("c", 5, "old")), _row(SHADOW, 7, "secret", entries=R1)])
    _env(monkeypatch, ch, admitted=False)

    out = await wm.handle_working_memory_delete(WorkingMemoryDeleteInput(**IDENTITY))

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
