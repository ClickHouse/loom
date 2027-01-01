"""A person's `memory.restore` of a decision's row clears the stamp a document's restore
(`knowledge.restore`, the cascade's revive) writes on the row's `retired` edges before it
restores the row (`decision_lineage.clear_person_restore`), under the key's write lock and
before it writes the row, so those edges mark that person's restore
(`lineage.restore_marked`) whichever of the two restores writes first, and a failed read or
clear refuses the restore with nothing written. The restores a document's restore makes
itself keep the stamp for the live write after them, a restore of a row already served
reads and writes no edge, and neither does a restore of another identity. A document's
restore that finds the row served, read tombstoned with its edge unstamped, clears its
stamp and counts the row in none. Each test runs
the real memory.restore on clickhouse-local over edges that land as
`decision_sources.set_edge_state` lands them: only on an edge still at the version read."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

import pytest
from fastapi import HTTPException

from server.core.errors import BackendUnavailableError, OverloadedError
from server.memory.api.models_crud import MemoryRestoreInput, MemoryRestoreOutput
from server.memory.app import blacklist_guard, decision_lineage, decision_review, restore
from server.memory.domain.lineage import DOCUMENT_RESTORE, EXTRACTOR_AGENT, LineageEdge
from server.memory.store import decision_sources, key_write_lock, records
from server.observability import audit
from tests.unit.clickhouse_local import CLICKHOUSE
from tests.unit.test_decision_counts_served_rows import _request, _stored_decision
from tests.unit.test_decision_counts_served_rows import lapsed as lapsed  # the fixture
from tests.unit.test_decision_counts_served_rows import restoring as restoring  # the fixture
from tests.unit.test_decision_lineage_app import M1, _edge, _row

pytestmark = [
    pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed"),
    pytest.mark.usefixtures("lapsed", "no_blacklisted_values"),
]

KEY = "decision:seen"


class _Edges:
    """The decision's edges as `decision_sources` stores them: a read answers each at its
    stored version, and a rewrite lands only on an edge still at the version its caller
    read, at the next one. `landed` lists each rewrite that landed as (address, state,
    `kept_by`); `reads` counts the reads of a key's edges, and `events` orders the reads and
    rewrites. `fail` makes every read (`read`) or rewrite (`write`) raise, or (`moved`) has
    another writer rewrite each edge just before a rewrite of it."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, edges: list[LineageEdge]) -> None:
        self.stored = {e.source_uri: e for e in edges}
        self.landed: list[tuple[str, str, str]] = []
        self.reads = 0
        self.events: list[str] = []
        self.fail = ""

        async def edges_of_documents(org: str, dns: str, uris: Any, **kw: Any) -> Any:
            return [e for e in self.stored.values() if e.source_uri in uris]

        async def edges_of_decisions(org: str, keys: Any, **kw: Any) -> Any:
            self.reads += 1
            self.events.append("read")
            if self.fail == "read":
                raise BackendUnavailableError("the edge read failed")
            return {k: [e for e in self.stored.values() if e.key == k] for k in keys}

        async def set_edge_state(
            edges: Any,
            *,
            state: str,
            cause: str = "",
            kept_by: str = "",
            pass_id: str = "",
            **kw: Any,
        ) -> int:
            self.events.append("write")
            if self.fail == "write":
                raise BackendUnavailableError("the edge write failed")
            written = 0
            for e in edges:
                if self.fail == "moved":
                    moved = self.stored[e.source_uri]
                    self.stored[e.source_uri] = replace(moved, version=moved.version + 1)
                now = self.stored[e.source_uri]
                if now.version != e.version:
                    continue
                self.stored[e.source_uri] = replace(
                    now,
                    state=state,
                    cause=cause,
                    kept_by=kept_by,
                    pass_id=pass_id,
                    version=now.version + 1,
                )
                self.landed.append((e.source_uri, state, kept_by))
                written += 1
            return written

        monkeypatch.setattr(decision_sources, "edges_of_documents", edges_of_documents)
        monkeypatch.setattr(decision_sources, "edges_of_decisions", edges_of_decisions)
        monkeypatch.setattr(decision_sources, "set_edge_state", set_edge_state)


def _retired(*, stamped: bool) -> list[LineageEdge]:
    """The row's own edges at a.md and b.md, both deleted and the row retired (R10); a.md's
    stamped a document's restore with `stamped`."""
    row = _row(KEY, memory_id=M1)
    now = datetime.now(UTC).replace(tzinfo=None)
    return [
        _edge(
            row,
            state="retired",
            cause="deleted",
            kept_by=DOCUMENT_RESTORE if stamped else "",
            changed_at=now,
        ),
        _edge(row, "b.md", state="retired", cause="deleted", changed_at=now),
    ]


def _person(agent: str = EXTRACTOR_AGENT) -> MemoryRestoreInput:
    """memory.restore of the decision's row, or of `agent`'s row at its key, as a person
    asks for it."""
    return MemoryRestoreInput(
        org="o",
        namespace="ns",
        agent=agent,
        user_id="-",
        session_id="-",
        memory_key=KEY,
    )


async def _head(agent: str = EXTRACTOR_AGENT) -> Any:
    """The key's head as stored, tombstoned or not."""
    key = ("ns", agent, "-", "-", KEY)
    return (await decision_lineage._heads("o", [key], include_tombstoned=True))[key]


async def _marks_a_persons_restore(fake: _Edges) -> bool:
    """Whether the key's head is served and its own edges as stored mark a person's
    restore, as R8 reads them."""
    head = await _head()
    assert decision_lineage.served(head)
    return decision_lineage.restore_marked_by(head, list(fake.stored.values()))


def _record_locks(monkeypatch: pytest.MonkeyPatch, fake: _Edges) -> None:
    """The key's write lock, with each take and let-go recorded in `fake.events`."""

    @asynccontextmanager
    async def hold(*_key: str, **_kw: Any) -> AsyncIterator[None]:
        fake.events.append("lock")
        try:
            yield
        finally:
            fake.events.append("unlock")

    monkeypatch.setattr(key_write_lock.key_write_locks, "hold", hold)


def _document_restore(monkeypatch: pytest.MonkeyPatch) -> None:
    """A document restore's other reads and writes: a free review lease, the caller's
    namespaces, no other writer's record and its audit row."""

    @asynccontextmanager
    async def review_lease(org: str, memory_id: str, **kw: Any) -> AsyncIterator[None]:
        yield

    async def in_scope(org: str, ns: str, role: Any, *, hides_answer: bool = True) -> bool:
        return True

    async def no_writer(*_: Any, **__: Any) -> None:
        return None

    async def emit_many(*_: Any, **__: Any) -> None:
        return None

    monkeypatch.setattr(decision_review, "review_lease", review_lease)
    monkeypatch.setattr(decision_lineage, "row_in_scope", in_scope)
    monkeypatch.setattr(records, "live_writer_record", no_writer)
    monkeypatch.setattr(audit, "emit_many", emit_many)


async def test_a_persons_restore_clears_the_stamp_a_document_restore_cut_short_left(
    restoring: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A restore of a.md stamped a.md's edge and stopped before it restored the row, and
    no pass ran since; a person then restores the row. Fails when the person's restore
    leaves the stamp: the row's own edges then mark no person's restore, so a privacy
    mark that reaches the key purges the row (R9), and R10 retires it once a.md is deleted
    again, whether or not a pass ever selects the key to clear the stamp; or when the edges
    are read or cleared outside the key's write lock."""
    await restoring.insert("loom.memory", [_stored_decision(KEY, M1)])
    fake = _Edges(monkeypatch, _retired(stamped=True))
    _record_locks(monkeypatch, fake)
    with _request():
        assert (await restore.handle_memory_restore(_person())).restored
    assert fake.landed == [("a.md", "retired", "")]
    assert fake.events == ["lock", "read", "write", "unlock"]
    assert await _marks_a_persons_restore(fake)


async def test_a_persons_restore_between_a_document_restores_stamp_and_row_is_the_persons(
    restoring: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A restore of a.md stamped a.md's edge, and before it restored the row a person
    restored it in a request of their own; the document's restore then finds the row
    served and counts it in none. Fails when the person's restore leaves the stamp: the
    document restore's live write, over the version its stamp wrote, must miss the edge the
    person's clear moved, so the row reads as the person's restore."""
    await restoring.insert("loom.memory", [_stored_decision(KEY, M1)])
    fake = _Edges(monkeypatch, _retired(stamped=False))
    _document_restore(monkeypatch)
    real = restore.handle_memory_restore

    async def person_first(input: MemoryRestoreInput) -> MemoryRestoreOutput:
        # The person's request carries no mark of a document's restore.
        mark = decision_lineage._DOCUMENT_RESTORE_CALL.set(False)
        try:
            assert (await real(input)).restored
        finally:
            decision_lineage._DOCUMENT_RESTORE_CALL.reset(mark)
        return await real(input)

    monkeypatch.setattr(restore, "handle_memory_restore", person_first)
    with _request():
        assert await decision_lineage.restore_for_document("o", "docs", "a.md") == (0, 0, 0)
    assert fake.landed == [("a.md", "retired", DOCUMENT_RESTORE), ("a.md", "retired", "")]
    assert await _marks_a_persons_restore(fake)


async def test_a_document_restore_that_stamps_after_a_persons_edge_read_counts_the_row_in_none(
    restoring: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A restore of a.md reads the row tombstoned; a person's restore of it reads the row's
    edges, the document's stamp lands, and the person's restore then writes the row, so
    the document's restore finds the row served. Fails when the document's restore counts
    the row restored and turns a.md's edge live over its stamp: the row would answer to its
    documents, and a removal of b.md would take a row the person was told is restored."""
    await restoring.insert("loom.memory", [_stored_decision(KEY, M1)])
    fake = _Edges(monkeypatch, _retired(stamped=False))
    _document_restore(monkeypatch)
    reads, writes = decision_sources.edges_of_decisions, decision_sources.set_edge_state
    read, stamped, written = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def read_before_the_stamp(org: str, keys: Any, **kw: Any) -> Any:
        got = await reads(org, keys, **kw)
        read.set()
        await stamped.wait()
        return got

    async def stamp_after_the_read(edges: Any, **kw: Any) -> int:
        if kw.get("kept_by") != DOCUMENT_RESTORE:
            return int(await writes(edges, **kw))
        await read.wait()
        landed = int(await writes(edges, **kw))
        stamped.set()
        await written.wait()
        return landed

    monkeypatch.setattr(decision_sources, "edges_of_decisions", read_before_the_stamp)
    monkeypatch.setattr(decision_sources, "set_edge_state", stamp_after_the_read)

    async def document() -> tuple[int, int, int]:
        with _request():
            return await decision_lineage.restore_for_document("o", "docs", "a.md")

    async def person() -> MemoryRestoreOutput:
        try:
            with _request():
                return await restore.handle_memory_restore(_person())
        finally:
            written.set()

    async with asyncio.timeout(30):
        counts, out = await asyncio.gather(document(), person())
    assert out.restored and counts == (0, 0, 0)
    assert fake.landed == [("a.md", "retired", DOCUMENT_RESTORE), ("a.md", "retired", "")]
    assert await _marks_a_persons_restore(fake)


async def test_a_document_restores_own_memory_restore_leaves_the_stamp_to_its_live_write(
    restoring: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A restore of a.md through the real memory.restore. Fails when the memory.restore
    the document's restore makes reads the edges or clears the stamp it wrote: its live
    write over the stamped version would then miss, and the row it brought back would
    read as a person's restore."""
    await restoring.insert("loom.memory", [_stored_decision(KEY, M1)])
    fake = _Edges(monkeypatch, _retired(stamped=False))
    _document_restore(monkeypatch)
    with _request():
        assert await decision_lineage.restore_for_document("o", "docs", "a.md") == (1, 0, 0)
    assert fake.landed == [("a.md", "retired", DOCUMENT_RESTORE), ("a.md", "live", "")]
    assert fake.reads == 0
    assert not await _marks_a_persons_restore(fake)


async def test_a_restore_of_a_served_row_reads_and_writes_no_edge(
    restoring: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A restore of a.md stamped a.md's edge and restored the row, and its live write did
    not land. A person's memory.restore of the row, served already, restores nothing.
    Fails when it reads the edges or clears the stamp: the row would then read as a
    restore no person made, and R8 would keep it under a privacy cause."""
    served = _stored_decision(KEY, M1, tombstoned_at=None, source_trace="")
    await restoring.insert("loom.memory", [served])
    fake = _Edges(monkeypatch, _retired(stamped=True))
    with _request():
        assert not (await restore.handle_memory_restore(_person())).restored
    assert (fake.reads, fake.landed) == (0, [])
    assert not await _marks_a_persons_restore(fake)


@pytest.mark.parametrize("fail", ["read", "write", "moved"])
async def test_a_decisions_restore_whose_stamp_cannot_be_cleared_writes_nothing(
    restoring: Any, monkeypatch: pytest.MonkeyPatch, fail: str
) -> None:
    """A restore of a.md stamped a.md's edge and stopped before it restored the row; a
    person's restore of the row then cannot read the row's edges, cannot rewrite them, or
    finds the stamped edge rewritten since its read. Fails when the restore writes the row
    all the same: no pass clears a stamp on a served row and a retry finds the row live,
    so the row would answer to its documents for good. Refused with nothing written, the
    restore is retried and clears the stamp."""
    await restoring.insert("loom.memory", [_stored_decision(KEY, M1)])
    fake = _Edges(monkeypatch, _retired(stamped=True))
    fake.fail = fail
    refused = OverloadedError if fail == "moved" else BackendUnavailableError
    with _request(), pytest.raises(refused):
        await restore.handle_memory_restore(_person())
    assert fake.landed == [] and (await _head()).tombstoned_at is not None
    fake.fail = ""
    with _request():
        assert (await restore.handle_memory_restore(_person())).restored
    assert await _marks_a_persons_restore(fake)


async def test_a_persons_restore_refused_after_its_clear_leaves_the_row_tombstoned_unstamped(
    restoring: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A restore of a.md stamped a.md's edge and stopped before it restored the row; a
    person's restore of the row clears the stamp, and the blacklist then refuses the row's
    text. Fails when the refused restore writes the row, or when the stamp is cleared only
    after the row's write, which the refusal skips: the row is left tombstoned with the
    stamp cleared, as the cascade's pass leaves it (`decision_cascade_acts._nothing`)."""
    await restoring.insert("loom.memory", [_stored_decision(KEY, M1)])
    fake = _Edges(monkeypatch, _retired(stamped=True))

    async def refuse(*_: Any, **__: Any) -> Any:
        raise HTTPException(422, {"code": "BLACKLISTED", "message": "refused"})

    monkeypatch.setattr(blacklist_guard, "enforce_rows", refuse)
    with _request(), pytest.raises(HTTPException) as refused:
        await restore.handle_memory_restore(_person())
    assert refused.value.status_code == 422
    assert fake.landed == [("a.md", "retired", "")]
    assert (await _head()).tombstoned_at is not None


async def test_a_persons_restore_whose_answer_was_lost_holds_on_its_retry(
    restoring: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A restore of a.md stamped a.md's edge and stopped before it restored the row; a
    person's restore then writes the row and fails before it answers (here the supersede
    of the key's other name). Its retry finds the row live and writes nothing. Fails when
    the stamp is cleared only after the row's write, by a step the failure skipped: the
    row would answer to its documents for good."""
    await restoring.insert("loom.memory", [_stored_decision(KEY, M1)])
    fake = _Edges(monkeypatch, _retired(stamped=True))

    async def lost(*_: Any, **__: Any) -> None:
        raise BackendUnavailableError("the answer was lost")

    with monkeypatch.context() as m:
        m.setattr(restore, "_supersede_other_name", lost)
        with _request(), pytest.raises(BackendUnavailableError):
            await restore.handle_memory_restore(_person())
    with _request():
        assert not (await restore.handle_memory_restore(_person())).restored
    assert fake.landed == [("a.md", "retired", "")]
    assert await _marks_a_persons_restore(fake)


async def test_a_restore_of_another_identitys_row_reads_no_edge(
    restoring: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An agent's own row at the decision's key, tombstoned, beside the extractor's stamped
    edges. Fails when its restore reads the decision's edges or clears the stamp: only an
    undelete of the extractor's row pays for the edge read."""
    await restoring.insert("loom.memory", [_stored_decision(KEY, M1, agent="planner")])
    fake = _Edges(monkeypatch, _retired(stamped=True))
    with _request():
        assert (await restore.handle_memory_restore(_person("planner"))).restored
    assert (fake.reads, fake.landed) == (0, [])
