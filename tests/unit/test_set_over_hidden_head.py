"""memory.set over a key whose only live version is one its caller is not served: a version
under the name the row lands in that carries a removal entry the caller does not hold. The
write answers as a write at a new key does, field for field except its version, drawn above
that one, with the same statements counted for the request and the same audit rows and
`degraded` notes, whichever store holds the memory. The stub that keeps the hidden
version's search document from serving its readers the replaced value is still written, by
the step beside its embed, as private work (`set_after_answer._cover_hidden_head`), so the
step takes as long as at a new key while the provider call outlasts the stub (under
Postgres the publication and the stub), and at most the stub's send longer otherwise. The
fakes are the ones `test_memory_set_after_answer.py` writes through."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from typing import Any

import pytest

from server.core import label_scope, request_work
from server.core.datetimes import naive_utc_now
from server.core.logging_config import request_id_var
from server.memory.app import set_after_answer, set_commit
from server.memory.app import write as write_mod
from server.memory.domain.conflicts import ConflictResult
from server.memory.store import MemoryRow, pg_publish
from server.memory.store.rows import build_memory_version_row, identity_key
from server.observability import degradations
from server.settings import settings
from tests.unit.clock_fake import ManualClock, idle_time
from tests.unit.memory_store import pair_read_from
from tests.unit.test_memory_set_after_answer import _new, _steps_ran, _under_postgres
from tests.unit.test_memory_set_verdict import _existing_row, _wire

# A removal entry the caller does not hold: a version that carries it is hidden from it.
_LAPSED = "r9#0"
# The answer's fields a write at a new key draws afresh, whatever the key held.
_DRAWN = {"memory_id", "version"}


class _World:
    """What one write sent and answered: the statements it ran, each with whether the
    request counted it (`request_work.current`, which private work hides), the stubs it
    inserted, its audit rows, its answer and its version, and the request's `degraded`
    notes once its step ended, which the transport adds to the response it builds."""

    def __init__(self) -> None:
        self.sent: list[tuple[str, str, bool]] = []
        self.stubs: list[dict[str, Any]] = []
        self.audit: list[dict[str, Any]] = []
        self.answer: dict[str, Any] = {}
        self.version = 0
        self.notes: list[str] = []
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
    by a removal entry it does not hold; written a minute ahead, as by a writer whose clock
    runs ahead, so the row's version is drawn above it."""
    return _existing_row().model_copy(
        update={
            "memory_key": "release_day",
            "reach_removed": [_LAPSED],
            "version": time.time_ns() + 60_000_000_000,
        }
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
        if stub:
            world[0].stubs += rows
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
        degradations.begin()
        out = await write_mod.handle_memory_set(_new())
        world.answer, world.version = out.model_dump(exclude=_DRAWN), out.version
        world.answered_before = [what for kind, what, _ in world.sent if kind == "insert"]
        await _steps_ran()
        # The step shares the request's note list: the transport, which may build the
        # response once the step ran, lists every note in it.
        world.notes = degradations.current()
    world.audit = [
        {**row, "subject": {k: v for k, v in row["subject"].items() if k != "memory_id"}}
        for row in calls.audit
    ]
    calls.audit.clear()


async def _both_worlds(
    monkeypatch: pytest.MonkeyPatch,
    ch: Any,
    calls: Any,
    before: Callable[[dict[str, Any] | None], None] | None = None,
) -> tuple[_World, _World, MemoryRow]:
    """The same write over a hidden version of its key, which the ClickHouse fake holds as
    the key's row, and at a new key: each in a task of its own, so no request state of one
    reaches the other, after a first write at a new key that fills the process's caches,
    which would otherwise spare the second world reads. `before`: called before each write
    with the hidden version's row, None for none. Returns the two worlds and the hidden
    version."""
    _caller_lacks_the_removal(monkeypatch)
    hidden = _hidden_head()
    held: list[MemoryRow] = []
    _key_holds(monkeypatch, held)
    running: list[_World] = []
    _logged(monkeypatch, ch, running)
    worlds = []
    for head in (None, hidden, None):
        held[:] = [head] if head is not None else []
        ch.heads.clear()
        row = build_memory_version_row(head) if head is not None else None
        if row is not None:
            ch.heads[identity_key(row)] = row
        running[:] = [_World()]
        if before is not None:
            before(row)
        await asyncio.create_task(_write(running[0], calls))
        worlds.append(running[0])
    return worlds[1], worlds[2], hidden


def _assert_covers(stub: dict[str, Any], head: MemoryRow, world: _World) -> None:
    """The stub read back: of the hidden version's key, at the row's version above it, with
    no vector, held from the embedding worker for its grace."""
    assert identity_key(stub) == identity_key(build_memory_version_row(head))
    assert stub["version"] == world.version > head.version
    assert stub["embedding_dim"] == 0 and stub["embedding"] == []
    assert stub["embed_retry_at"] is not None
    assert stub["embed_retry_at"].replace(tzinfo=None) > naive_utc_now()


@pytest.mark.asyncio
async def test_a_write_over_a_hidden_head_answers_and_counts_as_one_at_a_new_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the stub of the row's search document that covers a hidden head's
    document is a statement the request counts, or the request sends it at all (its
    `Server-Timing` and its ledger row would show the stub's reads and insert, and its
    duration their round trips, which a write at a new key does not make), when any field
    of the answer or any audit row differs, or when the step does not insert that stub,
    over the hidden head's key above its version, before its own document: the head's
    readers would be served the replaced value until the step's document is in."""
    ch, calls = _wire(monkeypatch, ConflictResult(verdict="clear", peers=[]))
    hidden, new, head = await _both_worlds(monkeypatch, ch, calls)
    assert hidden.answer == new.answer and new.answer["conflict_verdict"] == "pending"
    assert hidden.counted() == new.counted()
    assert hidden.audit == new.audit
    assert new.documents() == [("loom.memory_embeddings", True)]
    assert hidden.documents() == [
        ("loom.memory_embeddings:stub", False),
        ("loom.memory_embeddings", True),
    ]
    assert hidden.answered_before == new.answered_before == ["loom.memory"]
    [stub] = hidden.stubs
    _assert_covers(stub, head, hidden)


@pytest.mark.asyncio
async def test_a_stub_over_a_hidden_head_that_fails_names_nothing_in_the_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a stub over a hidden head's document that is not written names
    `memory.set: replaced_value_served` in the answer's `degraded`, as one over a served
    head does: a write at a new key, which has no stub, names nothing, so the note would
    tell the caller the key held a version it cannot read. The step runs in a copy of the
    request's context, which shares the request's note list, and may run before the
    transport builds the response from that list: the step's note has to stay off it. For
    the same reason its warning is the operator's line of no request: one carrying the
    request id would tell that request from a write at a new key."""
    from tests.unit.test_hidden_removals_private import _Lines

    ch, calls = _wire(monkeypatch, ConflictResult(verdict="clear", peers=[]))
    insert = ch.insert

    async def no_stub(table: str, rows: list[dict[str, Any]], **kw: Any) -> None:
        if table == "loom.memory_embeddings" and rows[0]["embedding_dim"] == 0:
            raise RuntimeError("the insert failed")
        await insert(table, rows, **kw)

    monkeypatch.setattr(ch, "insert", no_stub)
    lines = _Lines()
    logging.getLogger().addHandler(lines)
    token = request_id_var.set("req-1")
    try:
        hidden, new, _ = await _both_worlds(monkeypatch, ch, calls)
    finally:
        request_id_var.reset(token)
        logging.getLogger().removeHandler(lines)
    stub_lines = [line for line in lines.lines if "stub was not written" in line[0]]
    assert [rid for _, rid in stub_lines] == [None]
    assert hidden.answer == new.answer and new.answer["degraded"] == []
    assert hidden.notes == new.notes == []
    assert hidden.counted() == new.counted()
    assert hidden.documents()[0] == ("loom.memory_embeddings:stub", False)


def _postgres_worlds(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[Any, Any, Any, list[dict[str, list[Any]]], Callable[[dict[str, Any] | None], None]]:
    """The fakes of a write under Postgres, and what each world sent: its commits (with the
    targets each owes and the documents it staged), its publication waits, the order of
    those waits and the search documents inserted, and those documents, each with whether
    the request counted it. The callable prepares each world, the hidden version's row in
    the authority's heads for that world."""
    ch, calls = _wire(monkeypatch, ConflictResult(verdict="clear", peers=[]))
    prepared_on = settings.storage_authority
    authority = _under_postgres(monkeypatch)
    sent: list[dict[str, list[Any]]] = []
    insert = set_after_answer.memory_repo.insert_embedding_rows

    async def noted(rows: list[dict[str, Any]], **kw: Any) -> Any:
        what = "stub" if rows[0]["embedding_dim"] == 0 else "document"
        sent[-1]["documents"].append((what, request_work.current() is not None))
        return await insert(rows, **kw)

    monkeypatch.setattr(set_after_answer.memory_repo, "insert_embedding_rows", noted)

    def each(head: dict[str, Any] | None) -> None:
        # Each write is prepared as on ClickHouse, and is under Postgres from its dispatch.
        monkeypatch.setattr(settings, "storage_authority", prepared_on)
        authority.commits, authority.published, authority.order = [], [], []
        authority.heads.clear()
        if head is not None:
            authority.heads[identity_key(head)] = dict(head)
        sent.append(
            {
                "commits": authority.commits,
                "published": authority.published,
                "order": authority.order,
                "documents": [],
            }
        )

    return ch, calls, authority, sent, each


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
    ch, calls, authority, sent, each = _postgres_worlds(monkeypatch)
    stubs: list[dict[str, Any]] = []
    insert = set_after_answer.memory_repo.insert_embedding_rows

    async def kept(rows: list[dict[str, Any]], **kw: Any) -> Any:
        stubs.extend(r for r in rows if r["embedding_dim"] == 0)
        return await insert(rows, **kw)

    monkeypatch.setattr(set_after_answer.memory_repo, "insert_embedding_rows", kept)
    hidden, new, head = await _both_worlds(monkeypatch, ch, calls, before=each)
    assert hidden.answer == new.answer and new.answer["conflict_verdict"] == "pending"
    commits = [[(targets, bool(staged)) for _, targets, staged in w["commits"]] for w in sent]
    hidden_sent, new_sent = sent[1], sent[2]
    assert commits[1] == commits[2] and len(commits[2]) == 1
    assert hidden_sent["published"] == new_sent["published"] == [False]
    assert hidden.counted() == new.counted()
    assert hidden.audit == new.audit
    assert new_sent["documents"] == [("document", True)]
    assert hidden_sent["documents"] == [("stub", False), ("document", True)]
    # Each step waits for the row's publication beside its embed; the stub goes in after
    # it, and the step's document after both.
    assert new_sent["order"] == ["published", "document"]
    assert hidden_sent["order"] == ["published", "document", "document"]
    [stub] = stubs
    _assert_covers(stub, head, hidden)


# The stub's send. With the provider call E and the publication P left at the step's start
# (0 on ClickHouse), the step over a hidden head ends max(0, S - max(0, E - P)) later.
_S = 0.05
# The step's first read of the row's head, after the embed, which both steps make.
_D = 0.02


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("store", "provider_s", "at_new_key", "later"),
    [
        ("clickhouse", 0.5, 0.5 + _D, 0.0),
        ("postgres", 0.5, 0.5 + _D, 0.0),
        # A provider faster than the stub: the stub's send past it.
        ("clickhouse", 0.01, 0.01 + _D, _S - 0.01),
        # Faster than the lanes: the stub's send after the publication, no more.
        ("postgres", 0.01, 0.1 + _D, _S),
        # Past the publication but not the stub: the stub's send past the provider call.
        ("postgres", 0.12, 0.12 + _D, _S - 0.02),
    ],
)
async def test_the_step_over_a_hidden_head_ends_no_later_than_the_stub_allows(
    monkeypatch: pytest.MonkeyPatch,
    store: str,
    provider_s: float,
    at_new_key: float,
    later: float,
) -> None:
    """Fails when the step over a hidden head sends its stub, and under Postgres waits for
    the row's publication, before it embeds the row rather than beside the embed, or when
    only that step waits for the publication beside its embed: the row would be searchable
    later than at a new key, a graph walk that waits for the step would wait longer, and
    the step's `worker.set_verdict` ledger row and its write trace would carry a longer
    `latency_ms`, by more than the stub's send past the provider call (and under Postgres
    past the publication). The lanes publish the row 0.1 s after its commit, a stub's send
    takes 0.05 s and the step's first read of the row's head 0.02 s, on a clock that moves
    only while every task waits."""
    clock = ManualClock(t=1000.0)
    if store == "postgres":
        ch, calls, _, _, each = _postgres_worlds(monkeypatch)
        commit, published = set_commit.commit_set_rows, pg_publish.own_write_published
        due: list[float] = []

        async def committed(*a: Any, **kw: Any) -> Any:
            due[:] = [clock.monotonic() + 0.1]
            return await commit(*a, **kw)

        async def lanes(*a: Any, **kw: Any) -> None:
            await asyncio.sleep(max(0.0, due[0] - clock.monotonic()))
            await published(*a, **kw)

        monkeypatch.setattr(set_commit, "commit_set_rows", committed)
        monkeypatch.setattr(pg_publish, "own_write_published", lanes)
        before: Callable[[dict[str, Any] | None], None] | None = each
    else:
        ch, calls = _wire(monkeypatch, ConflictResult(verdict="clear", peers=[]))
        before = None
    monkeypatch.setattr(set_after_answer, "time", clock)
    taken: list[float] = []

    def ledger_row(*, started: float, **_: Any) -> None:
        taken.append(clock.monotonic() - started)

    monkeypatch.setattr(set_after_answer, "emit_worker_cost_event_for", ledger_row)
    embed = set_after_answer._set_embed

    async def provider(w: Any, embedder: Any) -> None:
        await asyncio.sleep(provider_s)
        await embed(w, embedder)

    monkeypatch.setattr(set_after_answer, "_set_embed", provider)
    head_of = set_after_answer._document_head
    read: set[str] = set()

    async def head_read(w: Any, *a: Any, **kw: Any) -> Any:
        if w.memory_id not in read:
            read.add(w.memory_id)
            await asyncio.sleep(_D)
        return await head_of(w, *a, **kw)

    monkeypatch.setattr(set_after_answer, "_document_head", head_read)
    insert = set_after_answer.memory_repo.insert_embedding_rows
    stubs: list[float] = []

    async def sent(rows: list[dict[str, Any]], **kw: Any) -> Any:
        if rows[0]["embedding_dim"] == 0:
            stubs.append(clock.monotonic())
            await asyncio.sleep(_S)
        return await insert(rows, **kw)

    monkeypatch.setattr(set_after_answer.memory_repo, "insert_embedding_rows", sent)
    with idle_time(asyncio.get_running_loop(), clock):
        await _both_worlds(monkeypatch, ch, calls, before=before)
    _, over_hidden, at_new = taken
    assert len(stubs) == 1  # the hidden world's
    assert at_new == pytest.approx(at_new_key, abs=1e-6)
    assert over_hidden - at_new == pytest.approx(later, abs=1e-6)
