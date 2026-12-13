"""`conversation.undo_import`: a call tombstones the next page of one import batch (the
caller's live, unsaved turns of it, at most ten threads and one bound parameter of keys)
under every page thread's lease, with the embeddings reconciled before and after its one
waited mutation, then the metadata row of each thread it emptied; a dry run counts the
batch's distinct turns."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

import pytest
from pydantic import ValidationError

from server.core.ch_params import FIELD_BYTES, fits
from server.knowledge.api.models_conversations import (
    ConversationUndoImportInput,
    ConversationUndoImportOutput,
)
from server.knowledge.app import conversation_undo
from server.knowledge.app.conversation_undo import handle_conversation_undo_import
from tests.unit.claims_fake import HeldLease, held_leases

ME = ("human:a@x.io", "process:a-token")
BATCH = "imp_0123456789abcdef"
OTHER_BATCH = "imp_fedcba9876543210"


@dataclass
class Row:
    agent: str
    thread_id: str
    msg_id: str
    writer: str = ME[0]
    batch: str = BATCH
    is_saved: bool = False
    tombstoned_at: datetime | None = None
    namespace: str = "n"


@dataclass
class BatchCH:
    """loom.conversations and loom.conversation_threads as the undo's statements see
    them: the page and size reads and the page mutation are evaluated over `rows`, the
    emptied-thread read and its insert over `threads` (thread id to its live version);
    embedding reconciles are logged."""

    rows: list[Row]
    leases: list[HeldLease] = field(default_factory=list)
    events: list[tuple[str, Any]] = field(default_factory=list)
    alters: list[dict[str, Any]] = field(default_factory=list)
    threads: dict[str, dict[str, Any]] = field(default_factory=dict)

    def _batch(self, p: dict[str, Any]) -> list[Row]:
        assert p["org"] == "o"
        return [
            r
            for r in self.rows
            if r.namespace == p["ns"]
            and r.writer in p["writers"]
            and r.batch == p["batch"]
            and r.tombstoned_at is None
            and not r.is_saved
        ]

    async def query_all(self, sql: str, params: dict[str, Any] | None = None, **_: Any) -> Any:
        p = dict(params or {})
        if "uniqExact(agent, thread_id, msg_id)" in sql:
            rows = self._batch(p)
            self.events.append(("size", None))
            return [
                {
                    "turns": len({(r.agent, r.thread_id, r.msg_id) for r in rows}),
                    "threads": len({(r.agent, r.thread_id) for r in rows}),
                }
            ]
        if "SELECT DISTINCT agent, thread_id, msg_id" in sql:
            keys = sorted({(r.agent, r.thread_id, r.msg_id) for r in self._batch(p)})
            self.events.append(("page", None))
            return [{"agent": a, "thread_id": t, "msg_id": m} for a, t, m in keys[: p["turns"]]]
        if sql.startswith("SELECT 1 FROM ("):  # the reconcile's check: nothing left unheld
            return []
        if "FROM loom.conversation_threads FINAL" in sql:
            assert (p["org"], p["ns"]) == ("o", "n")
            live = {r.thread_id for r in self.rows if r.namespace == "n" and not r.tombstoned_at}
            self.events.append(("emptied", None))
            return [
                dict(self.threads[tid])
                for tid in p["tids"]
                if tid in self.threads
                and self.threads[tid]["tombstoned_at"] is None
                and tid not in live
            ]
        raise AssertionError(f"unexpected read: {sql[:120]}")

    async def insert(self, table: str, rows: list[dict[str, Any]], **_: Any) -> None:
        assert table == "loom.conversation_threads"
        self.events.append(("thread_rows", sorted(r["thread_id"] for r in rows)))
        for row in rows:
            if row["updated_at"] >= self.threads[row["thread_id"]]["updated_at"]:
                self.threads[row["thread_id"]] = row

    async def execute(self, sql: str, params: dict[str, Any] | None = None, **_: Any) -> None:
        p = dict(params or {})
        if sql.startswith("INSERT INTO loom.conversation_embeddings"):
            self.events.append(("reconcile", (p["agent"], p["tid"], tuple(p["ids"]))))
            return
        assert "ALTER TABLE loom.conversations" in sql and "mutations_sync = 2" in sql
        self.alters.append(p)
        self.events.append(("alter", [lease.released for lease in self.leases]))
        keys = set(p["keys"])
        for r in self._batch(p):
            if r.thread_id in p["tids"] and (r.agent, r.thread_id, r.msg_id) in keys:
                r.tombstoned_at = p["now"]


@pytest.fixture
def leases(monkeypatch: pytest.MonkeyPatch) -> list[HeldLease]:
    return held_leases(monkeypatch)


def _install(monkeypatch: pytest.MonkeyPatch, rows: list[Row], leases: list[HeldLease]) -> BatchCH:
    ch = BatchCH(rows, leases)
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)

    async def writers(org: str, me: str) -> tuple[str, ...]:
        assert (org, me) == ("o", ME[0])
        return ME

    monkeypatch.setattr(conversation_undo, "session_owner", lambda: ME[0])
    monkeypatch.setattr(conversation_undo, "my_writer_list", writers)
    return ch


async def _undo(dry_run: bool = False) -> ConversationUndoImportOutput:
    return await handle_conversation_undo_import(
        ConversationUndoImportInput(org="o", namespace="n", batch_id=BATCH, dry_run=dry_run)
    )


def _live(rows: list[Row]) -> set[str]:
    return {r.msg_id for r in rows if r.tombstoned_at is None}


async def test_undo_tombstones_only_the_callers_batch_rows(
    monkeypatch: pytest.MonkeyPatch, leases: list[HeldLease]
) -> None:
    rows = [
        Row("ingest-cli", "t1", "mine-1"),
        Row("ingest-cli", "t1", "mine-token", writer=ME[1]),
        Row("ingest-cli", "t1", "saved", is_saved=True),
        Row("ingest-cli", "t1", "other-batch", batch=OTHER_BATCH),
        Row("ingest-cli", "t1", "other-writer", writer="process:someone-else"),
        Row("ingest-cli", "t1", "other-namespace", namespace="m"),
    ]
    ch = _install(monkeypatch, rows, leases)
    out = await _undo()
    assert out == ConversationUndoImportOutput(
        batch_id=BATCH, turns_removed=2, threads=1, more=False
    )
    assert _live(rows) == {"saved", "other-batch", "other-writer", "other-namespace"}
    [alter] = ch.alters
    assert alter["writers"] == list(ME) and alter["batch"] == BATCH and alter["ns"] == "n"
    assert await _undo() == ConversationUndoImportOutput(batch_id=BATCH)
    assert len(ch.alters) == 1  # nothing left: no second mutation


async def test_undo_pages_threads_and_reports_more(
    monkeypatch: pytest.MonkeyPatch, leases: list[HeldLease]
) -> None:
    rows = [Row("ingest-cli", f"t{i:02d}", f"m{i:02d}-{j}") for i in range(25) for j in range(2)]
    ch = _install(monkeypatch, rows, leases)
    outs = [await _undo() for _ in range(3)]
    assert [(o.turns_removed, o.threads, o.more) for o in outs] == [
        (20, 10, True),
        (20, 10, True),
        (10, 5, False),
    ]
    assert len(ch.alters) == 3 and _live(rows) == set()
    assert ch.alters[0]["tids"] == [f"t{i:02d}" for i in range(10)]


async def test_undo_dry_run_counts_without_tombstoning(
    monkeypatch: pytest.MonkeyPatch, leases: list[HeldLease]
) -> None:
    rows = [Row("ingest-cli", "t1", "a"), Row("ingest-cli", "t2", "b"), Row("bot", "t2", "c")]
    ch = _install(monkeypatch, rows, leases)
    out = await _undo(dry_run=True)
    assert (out.turns_removed, out.threads, out.more) == (3, 3, False)
    assert ch.alters == [] and leases == [] and _live(rows) == {"a", "b", "c"}
    assert [e for e, _ in ch.events] == ["size"]


async def test_another_writers_batch_finds_nothing(
    monkeypatch: pytest.MonkeyPatch, leases: list[HeldLease]
) -> None:
    rows = [Row("ingest-cli", "t1", f"m{i}", writer="human:b@x.io") for i in range(3)]
    ch = _install(monkeypatch, rows, leases)
    assert await _undo(dry_run=True) == ConversationUndoImportOutput(batch_id=BATCH)
    assert await _undo() == ConversationUndoImportOutput(batch_id=BATCH)
    assert ch.alters == [] and leases == [] and len(_live(rows)) == 3


async def test_undo_without_a_writer_reads_nothing(
    monkeypatch: pytest.MonkeyPatch, leases: list[HeldLease]
) -> None:
    ch = _install(monkeypatch, [Row("ingest-cli", "t1", "m")], leases)

    async def nobody(org: str, me: str) -> tuple[str, ...]:
        return ()

    monkeypatch.setattr(conversation_undo, "my_writer_list", nobody)
    assert await _undo() == ConversationUndoImportOutput(batch_id=BATCH)
    assert ch.events == []


def _lease_name(thread_id: str) -> str:
    identity = json.dumps(["o", "n", thread_id], separators=(",", ":"))
    return "conversation-saved:" + hashlib.sha256(identity.encode()).hexdigest()


async def test_undo_holds_every_page_thread_lease_in_order(
    monkeypatch: pytest.MonkeyPatch, leases: list[HeldLease]
) -> None:
    rows = [
        Row("bot", "t3", "a"),
        Row("ingest-cli", "t1", "b"),
        Row("ingest-cli", "t2", "c"),
        Row("bot", "t1", "d"),  # t1 again under another agent: one lease
    ]
    ch = _install(monkeypatch, rows, leases)
    out = await _undo()
    assert (out.turns_removed, out.threads) == (4, 4)
    assert [lease.name for lease in leases] == [_lease_name(t) for t in ("t1", "t2", "t3")]
    [held_during_alter] = [state for event, state in ch.events if event == "alter"]
    assert held_during_alter == [False, False, False]  # none released yet
    assert all(lease.released for lease in leases)


async def test_undo_page_is_one_mutation_within_one_parameter(
    monkeypatch: pytest.MonkeyPatch, leases: list[HeldLease]
) -> None:
    rows = [Row("ingest-cli", "t1", f"{i:04d}-" + "x" * 95) for i in range(1500)]
    ch = _install(monkeypatch, rows, leases)
    removed = []
    for _ in range(10):
        before = len(ch.alters)
        out = await _undo()
        removed.append(out.turns_removed)
        assert len(ch.alters) == before + 1
        alter = ch.alters[-1]
        assert fits(alter["keys"], limit=FIELD_BYTES) and len(alter["tids"]) <= 10
        assert out.more is (len(_live(rows)) > 0)
        if not out.more:
            break
    assert sum(removed) == 1500 and _live(rows) == set()
    assert removed[0] < 1000  # the page read's 1,000 keys do not fit one parameter


async def test_undo_reconciles_embeddings_before_and_after_the_mutation(
    monkeypatch: pytest.MonkeyPatch, leases: list[HeldLease]
) -> None:
    rows = [Row("ingest-cli", "t1", "a"), Row("ingest-cli", "t1", "b"), Row("bot", "t2", "c")]
    ch = _install(monkeypatch, rows, leases)
    await _undo()
    reconcile_t1 = ("reconcile", ("ingest-cli", "t1", ("a", "b")))
    reconcile_t2 = ("reconcile", ("bot", "t2", ("c",)))
    assert [e if e[0] != "alter" else ("alter",) for e in ch.events] == [
        ("page", None),
        reconcile_t2,
        reconcile_t1,
        ("alter",),
        reconcile_t2,
        reconcile_t1,
        ("emptied", None),
    ]


def _thread_row(tid: str, title: str, updated_at: datetime) -> dict[str, Any]:
    return {
        "org": "o",
        "namespace": "n",
        "agent": "ingest-cli",
        "thread_id": tid,
        "title": title,
        "metadata": '{"k": 1}',
        "run_id": "-",
        "user_id": "-",
        "created_at": datetime(2026, 1, 2, 3, 4, 5),
        "updated_at": updated_at,
        "tombstoned_at": None,
    }


async def test_undo_that_empties_a_thread_tombstones_its_title(
    monkeypatch: pytest.MonkeyPatch, leases: list[HeldLease]
) -> None:
    """A thread the page leaves with no live turn loses its metadata row: the titler wrote
    that title from the turns removed. A thread still holding a turn keeps it."""
    rows = [
        Row("ingest-cli", "emptied", "a"),
        Row("ingest-cli", "emptied", "b"),
        Row("ingest-cli", "shared", "c"),
        Row("plugin", "shared", "typed-live", batch=""),
        Row("ingest-cli", "untitled", "d"),
    ]
    ch = _install(monkeypatch, rows, leases)
    later = datetime(2099, 1, 1)  # a clock ahead of the undo's: the tombstone still wins
    ch.threads = {
        "emptied": _thread_row("emptied", "Staging deploy notes", later),
        "shared": _thread_row("shared", "Shared thread", datetime(2026, 1, 3)),
    }
    shared_before = dict(ch.threads["shared"])
    out = await _undo()
    assert (out.turns_removed, out.threads) == (4, 3)
    [alter] = ch.alters
    assert ch.threads["emptied"] == {
        **_thread_row("emptied", "", later),
        "tombstoned_at": alter["now"],
    }
    assert ch.threads["shared"] == shared_before
    assert ("thread_rows", ["emptied"]) in ch.events


async def test_undo_counts_distinct_turns(
    monkeypatch: pytest.MonkeyPatch, leases: list[HeldLease]
) -> None:
    rows = [
        Row("ingest-cli", "t1", "a"),
        Row("ingest-cli", "t1", "a"),
        Row("ingest-cli", "t1", "b"),
    ]
    ch = _install(monkeypatch, rows, leases)
    assert (await _undo(dry_run=True)).turns_removed == 2
    out = await _undo()
    assert (out.turns_removed, out.more) == (2, False)
    assert _live(rows) == set() and len(ch.alters) == 1


@pytest.mark.parametrize(
    "batch_id", ["imp_0123", "imp_0123456789ABCDEF", "0123456789abcdef", "imp_0123456789abcdefa"]
)
def test_batch_id_pattern_is_enforced(batch_id: str) -> None:
    with pytest.raises(ValidationError):
        ConversationUndoImportInput(org="o", namespace="n", batch_id=batch_id)
    assert ConversationUndoImportInput(org="o", namespace="n", batch_id=BATCH).dry_run is False


def test_undo_is_in_the_destructive_group() -> None:
    """Fails when a policy that denies `Destructive` actions would still allow the op: it
    tombstones stored turns although no word of its name says delete."""
    from server.knowledge.api.ops_conversations import conversation_undo_import
    from server.transport.action_schema import effect_class

    assert effect_class(conversation_undo_import) == "destructive"
