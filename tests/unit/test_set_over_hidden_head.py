"""memory.set over a key whose only live version is one its caller is not served: a version
under the row's own name that carries a removal entry the caller does not hold. The write
answers as a write at a new key does, field for field, with the same statements counted for
the request and the same audit rows, whichever store holds the memory: no answer, count or
audit row tells the caller that a hidden version exists. The stub that keeps the hidden
version's search document from serving its readers the replaced value is still written, by
the step after the answer, first, as private work (`set_after_answer._cover_hidden_head`).
The fakes are the ones `test_memory_set_after_answer.py` writes through."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from server.core import label_scope, request_work
from server.memory.app import set_after_answer
from server.memory.app import write as write_mod
from server.memory.domain.conflicts import ConflictResult
from server.memory.store import MemoryRow
from server.settings import settings
from tests.unit.memory_store import pair_read_from
from tests.unit.test_memory_set_after_answer import _new, _steps_ran, _under_postgres
from tests.unit.test_memory_set_verdict import _existing_row, _wire

# A removal entry the caller does not hold: a version that carries it is hidden from it.
_LAPSED = "r9#0"
# The answer's fields a write at a new key draws afresh, whatever the key held.
_DRAWN = {"memory_id", "version"}


class _World:
    """What one write sent and answered: the statements it ran, each with whether the
    request counted it (`request_work.current`, which private work hides), its audit rows
    and its answer."""

    def __init__(self) -> None:
        self.sent: list[tuple[str, str, bool]] = []
        self.audit: list[dict[str, Any]] = []
        self.answer: dict[str, Any] = {}
        # The tables the request inserted into before it answered.
        self.answered_before: list[str] = []

    def counted(self) -> list[tuple[str, str]]:
        """The statements the request counted, in no order: concurrent ones may swap."""
        return sorted((kind, what) for kind, what, counted in self.sent if counted)

    def documents(self) -> list[tuple[str, bool]]:
        """The search documents inserted, in order, each with whether it was counted."""
        return [
            (what, counted)
            for kind, what, counted in self.sent
            if kind == "insert" and what.startswith("loom.memory_embeddings")
        ]


def _hidden_head() -> MemoryRow:
    """The key's live version, embedded, under the row's own name, hidden from the caller
    by a removal entry it does not hold."""
    return _existing_row().model_copy(
        update={"memory_key": "release_day", "reach_removed": [_LAPSED]}
    )


def _caller_lacks_the_removal(monkeypatch: pytest.MonkeyPatch) -> None:
    async def loader(_org: str, targets: tuple[str, ...] | None) -> label_scope.LabelScope:
        return label_scope.LabelScope(targets=targets, unheld={"personal": (_LAPSED,)})

    monkeypatch.setattr(label_scope, "_loader", loader)


def _key_holds(monkeypatch: pytest.MonkeyPatch, held: list[MemoryRow]) -> None:
    async def by_key(*_: Any, **__: Any) -> MemoryRow | None:
        return held[0] if held else None

    pair_read_from(monkeypatch, by_key)


def _logged(monkeypatch: pytest.MonkeyPatch, ch: Any, world: list[_World]) -> None:
    """Every statement the ClickHouse fake runs, noted on the running world."""
    insert, query_all, query_one = ch.insert, ch.query_all, ch.query_one

    def note(kind: str, what: str) -> None:
        world[0].sent.append((kind, what, request_work.current() is not None))

    async def logged_insert(table: str, rows: list[dict[str, Any]], **kw: Any) -> None:
        stub = table == "loom.memory_embeddings" and rows and rows[0]["embedding_dim"] == 0
        note("insert", f"{table}:stub" if stub else table)
        await insert(table, rows, **kw)

    async def logged_all(sql: str, *a: Any, **kw: Any) -> Any:
        note("query", " ".join(sql.split())[:60])
        return await query_all(sql, *a, **kw)

    async def logged_one(sql: str, *a: Any, **kw: Any) -> Any:
        note("query", " ".join(sql.split())[:60])
        return await query_one(sql, *a, **kw)

    monkeypatch.setattr(ch, "insert", logged_insert)
    monkeypatch.setattr(ch, "query_all", logged_all)
    monkeypatch.setattr(ch, "query_one", logged_one)


async def _write(world: _World, calls: Any) -> None:
    """One memory.set, in a request of its own whose work bag counts its statements, and
    the step that follows its answer."""
    with request_work.bind(request_work.RequestWork()):
        out = await write_mod.handle_memory_set(_new())
        world.answer = out.model_dump(exclude=_DRAWN)
        world.answered_before = [what for kind, what, _ in world.sent if kind == "insert"]
        await _steps_ran()
    world.audit = [
        {**row, "subject": {k: v for k, v in row["subject"].items() if k != "memory_id"}}
        for row in calls.audit
    ]
    calls.audit.clear()


async def _both_worlds(
    monkeypatch: pytest.MonkeyPatch, ch: Any, calls: Any, before: Any = None
) -> tuple[_World, _World]:
    """The same write over a hidden version of its key, and at a new key: each in a task of
    its own, so no request state of one reaches the other, after a first write at a new key
    that fills the process's caches, which would otherwise spare the second world reads."""
    _caller_lacks_the_removal(monkeypatch)
    held: list[MemoryRow] = []
    _key_holds(monkeypatch, held)
    running: list[_World] = []
    _logged(monkeypatch, ch, running)
    worlds = []
    for head in (None, _hidden_head(), None):
        held[:] = [head] if head is not None else []
        ch.heads.clear()
        running[:] = [_World()]
        if before is not None:
            before()
        await asyncio.create_task(_write(running[0], calls))
        worlds.append(running[0])
    return worlds[1], worlds[2]


@pytest.mark.asyncio
async def test_a_write_over_a_hidden_head_answers_and_counts_as_one_at_a_new_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the stub of the row's search document that covers a hidden head's
    document is a statement the request counts, or the request sends it at all (its
    `Server-Timing` and its ledger row would show the stub's reads and insert, and its
    duration their round trips, which a write at a new key does not make), when any field
    of the answer or any audit row differs, or when the step does not insert that stub
    before it embeds the row: the head's readers would be served the replaced value until
    the step's document is in."""
    ch, calls = _wire(monkeypatch, ConflictResult(verdict="clear", peers=[]))
    hidden, new = await _both_worlds(monkeypatch, ch, calls)
    assert hidden.answer == new.answer and new.answer["conflict_verdict"] == "pending"
    assert hidden.counted() == new.counted()
    assert hidden.audit == new.audit
    assert new.documents() == [("loom.memory_embeddings", True)]
    assert hidden.documents() == [
        ("loom.memory_embeddings:stub", False),
        ("loom.memory_embeddings", True),
    ]
    assert hidden.answered_before == new.answered_before == ["loom.memory"]


@pytest.mark.asyncio
async def test_a_stub_over_a_hidden_head_that_fails_names_nothing_in_the_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a stub over a hidden head's document that is not written names
    `memory.set: replaced_value_served` in the answer's `degraded`, as one over a served
    head does: a write at a new key, which has no stub, names nothing, so the note would
    tell the caller the key held a version it cannot read."""
    ch, calls = _wire(monkeypatch, ConflictResult(verdict="clear", peers=[]))
    insert = ch.insert

    async def no_stub(table: str, rows: list[dict[str, Any]], **kw: Any) -> None:
        if table == "loom.memory_embeddings" and rows[0]["embedding_dim"] == 0:
            raise RuntimeError("the insert failed")
        await insert(table, rows, **kw)

    monkeypatch.setattr(ch, "insert", no_stub)
    hidden, new = await _both_worlds(monkeypatch, ch, calls)
    assert hidden.answer == new.answer and new.answer["degraded"] == []
    assert hidden.counted() == new.counted()
    assert hidden.documents()[0] == ("loom.memory_embeddings:stub", False)


@pytest.mark.asyncio
async def test_under_postgres_a_write_over_a_hidden_head_answers_pending_as_at_a_new_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the write waits for its verdict because the key holds a live version the
    caller is not served: it would answer that verdict (`clear`) after its embed and check,
    where a write at a new key answers `pending` at its commit, so its answer, its latency
    and its receipt would tell the caller a hidden version exists. Fails too when its
    commit, its publication, its counted statements or its audit rows differ from the new
    key's, or when no stub covers the hidden head's document once the lanes published the
    row: the lanes leave the delivery of a document the step inserts out of a search's gap
    once its row is in, and the replaced value would serve the head's readers until then."""
    ch, calls = _wire(monkeypatch, ConflictResult(verdict="clear", peers=[]))
    prepared_on = settings.storage_authority
    authority = _under_postgres(monkeypatch)
    # Each world's commits (with the targets each owes and the documents it staged), its
    # publication waits, and the search documents inserted, each with whether the request
    # counted it.
    sent: list[dict[str, list[Any]]] = []
    insert = set_after_answer.memory_repo.insert_embedding_rows

    async def noted(rows: list[dict[str, Any]], **kw: Any) -> Any:
        what = "stub" if rows[0]["embedding_dim"] == 0 else "document"
        sent[-1]["documents"].append((what, request_work.current() is not None))
        return await insert(rows, **kw)

    monkeypatch.setattr(set_after_answer.memory_repo, "insert_embedding_rows", noted)

    def each() -> None:
        # Each write is prepared as on ClickHouse, and is under Postgres from its dispatch.
        monkeypatch.setattr(settings, "storage_authority", prepared_on)
        authority.commits, authority.published, authority.order = [], [], []
        authority.heads.clear()
        sent.append(
            {
                "commits": authority.commits,
                "published": authority.published,
                "order": authority.order,
                "documents": [],
            }
        )

    hidden, new = await _both_worlds(monkeypatch, ch, calls, before=each)
    assert hidden.answer == new.answer and new.answer["conflict_verdict"] == "pending"
    commits = [[(targets, bool(staged)) for _, targets, staged in w["commits"]] for w in sent]
    hidden_sent, new_sent = sent[1], sent[2]
    assert commits[1] == commits[2] and len(commits[2]) == 1
    assert hidden_sent["published"] == new_sent["published"] == [False]
    assert hidden.counted() == new.counted()
    assert hidden.audit == new.audit
    assert new_sent["documents"] == [("document", True)]
    assert hidden_sent["documents"] == [("stub", False), ("document", True)]
    # The stub goes in once the lanes published the row, as the step's document does.
    assert new_sent["order"] == ["published", "document"]
    assert hidden_sent["order"] == ["published", "document", "published", "document"]
