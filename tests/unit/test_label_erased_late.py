"""A write whose rows land long after its label was checked asks again right before their
insert (`labels.erased_since`, `labels.set_erased_since`): a capture's turns stored apart
after its model call, their raw-turn chunks after the embedding call, and a retry of a
failed chunk write. A namespace erasure that gave a namespace the label names a new
incarnation in between may have read what the name reaches already, and no reader holds
the label, so nothing of them is stored. The reached heads under the Postgres authority are
counted on a connection of their own, with no statement timeout."""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator
from datetime import datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.auth import namespace_labels
from server.auth.namespace_labels import (
    LabelStateUnavailable,
    NamespaceLabelFacts,
    ShadowSet,
    ShadowSets,
)
from server.core import instances, label_scope, pg
from server.core.errors import DerivationPendingError
from server.core.naming import shadow_of
from server.memory.api.models_bulk import MemorySetFromMessagesInput
from server.memory.app import chunk_projection, labels
from server.memory.app import projection_failures as pf
from server.memory.app.extract import handler
from server.memory.app.labels import Attribution
from server.memory.app.pipeline_state import WorkflowState
from server.memory.domain.labels import LabelSet
from server.observability import degradations
from tests.unit.test_extraction_stored_apart import KEPT_FOR_P, Linked, project

TEXT = "Spent 4.50 on snacks."
SHADOW = shadow_of("n")
# The second an erasure of `r1` was recorded in, as its incarnation.
ERASED_AT = 1_700_000_000 * 1_000_000_000
# The label set of the turns' label in the shadow, and its columns on a chunk.
SET_ID = 7
COLUMNS = {"label_set_id": SET_ID, "reach_removed": []}


class Incarnations:
    """`namespace_labels.facts` over `now`, which an erasure moves; each read is counted.
    `loaded` is this process's copy of the shadow's live sets, each read of it counted in
    `copies`, and `stored` every live set a read by id finds."""

    def __init__(self) -> None:
        self.now: dict[str, int] = {}
        self.reads: list[list[str]] = []
        self.loaded = ShadowSets((ShadowSet(SET_ID, ("r1#0",)),))
        self.stored: dict[int, ShadowSet] = {SET_ID: ShadowSet(SET_ID, ("r1#0",))}
        self.by_id: list[list[int]] = []
        self.copies = 0

    async def __call__(self, org: str, names: Any) -> dict[str, NamespaceLabelFacts]:
        self.reads.append(list(names))
        return {n: NamespaceLabelFacts(incarnation=self.now.get(n, 0)) for n in names}

    async def shadow_sets(self, org: str, shadows: Any) -> dict[str, ShadowSets]:
        self.copies += 1
        return {s: self.loaded for s in shadows}

    async def live_sets_by_id(self, org: str, shadow: str, ids: Any) -> tuple[ShadowSet, ...]:
        self.by_id.append(list(ids))
        return tuple(self.stored[i] for i in sorted(ids) if i in self.stored)


@pytest.fixture
def incarnations(monkeypatch: pytest.MonkeyPatch) -> Incarnations:
    """The namespaces' incarnations, and the shadow's one live set, which names `r1#0`."""
    fake = Incarnations()
    monkeypatch.setattr(namespace_labels, "facts", fake)
    monkeypatch.setattr(namespace_labels, "shadow_sets", fake.shadow_sets)
    monkeypatch.setattr(namespace_labels, "live_sets_by_id", fake.live_sets_by_id)
    return fake


@pytest.fixture(autouse=True)
def _fleet_erases_turns_apart(monkeypatch: pytest.MonkeyPatch) -> None:
    real = instances.fleet_at_cached

    async def fleet_at_cached(migration: int) -> bool:
        return migration == label_scope.CAPTURE_TURNS_MIGRATION or await real(migration)

    monkeypatch.setattr(instances, "fleet_at_cached", fleet_at_cached)


def _request() -> MemorySetFromMessagesInput:
    return MemorySetFromMessagesInput(
        org="o", namespace="n", agent="a", session_id="s1", messages=[{"content": TEXT}]
    )


async def test_turns_stored_apart_whose_label_an_erasure_moved_after_the_model_call_store_no_evidence(
    incarnations: Incarnations, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a capture writes the evidence rows of turns stored apart whose label
    names a namespace an erasure gave a new incarnation after the label was checked, before
    the model call: no reader holds them, and the erasure's step may have read what the
    name reaches already. Fails too when a label still current is not written, or when the
    skip is not noted."""
    evidence_write = AsyncMock(return_value=["e1"])
    monkeypatch.setattr(handler, "_source_evidence_ids", evidence_write)
    monkeypatch.setattr(labels, "_record_entries", AsyncMock())
    label = LabelSet(("r1#0",), (), "bot", "service_account")
    msgs = [{"role": "user", "content": TEXT}]
    turns = await handler._turns(_request(), Attribution(label, "p1"))
    assert turns.entries == ("r1#0",)
    # The label is current: the turns are written.
    evidence = handler._EvidenceWrite.start(turns, msgs, None)
    assert await evidence.ids(fact_stored_apart=True) == ["e1"]
    # An erasure of r1 between the label's check and the write: nothing is written.
    incarnations.now["r1"] = ERASED_AT
    evidence_write.reset_mock()
    degradations.begin()
    evidence = handler._EvidenceWrite.start(turns, msgs, None)
    assert await evidence.ids(fact_stored_apart=True) == []
    evidence_write.assert_not_called()
    assert degradations.current() == [
        "memory_evidence: projection_skipped (an erasure replaced a namespace the label names)"
    ]


class _CH:
    """Records inserts by table; a read of evidence rows answers the failed call's turn."""

    def __init__(self) -> None:
        self.inserts: dict[str, list[dict[str, Any]]] = {}

    async def insert(self, table: str, rows: list[dict[str, Any]], **_: Any) -> None:
        self.inserts.setdefault(table, []).extend(dict(r) for r in rows)

    async def query_all(self, sql: str, *_: Any, **__: Any) -> list[dict[str, Any]]:
        if "FROM loom.memory_evidence" not in sql:
            return []
        return [{"role": "user", "content": TEXT, "user_id": "p1", "evidence_id": "e1"}]


@pytest.fixture
def writer(monkeypatch: pytest.MonkeyPatch) -> _CH:
    """The chunk writer over a recording client, each chunk embedded."""

    async def embedded(text: str, ranges: Any, chunks: list[str], embed: Any) -> list[Any]:
        return [SimpleNamespace(written=True, vector=[1.0, 0.0]) for _ in chunks]

    async def stored(client: Any, table: str, rows: Any) -> None:
        await client.insert(table, list(rows))

    ch = _CH()
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    monkeypatch.setattr("server.embedding.get_embedder", lambda: SimpleNamespace(model_name="m"))
    monkeypatch.setattr(chunk_projection, "embed_chunks_of", embedded)
    monkeypatch.setattr(chunk_projection, "naive_utc_now", lambda: datetime(2026, 1, 1))
    monkeypatch.setattr("server.memory.store.refusals.insert_content_rows", stored)
    monkeypatch.setattr(
        "server.memory.store.conflict_resolver.under_erasure", AsyncMock(return_value=False)
    )
    return ch


def _capture() -> SimpleNamespace:
    return SimpleNamespace(
        org="o", namespace=SHADOW, agent="a", user_id="p1", session_id="s1", source_class=None
    )


async def test_chunks_whose_label_an_erasure_moved_during_the_embedding_call_are_not_stored(
    incarnations: Incarnations, writer: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when raw-turn chunks stored apart are inserted while an entry of their label
    set names an incarnation an erasure replaced during their embedding call, or while the
    shadow holds their label set no more, either of which no reader serves; or when chunks
    of a current label are not stored."""
    msgs = [{"role": "user", "content": TEXT}]
    await chunk_projection.write_memory_chunks(_capture(), msgs, ["k1"], ["e1"], label=COLUMNS)
    assert len(writer.inserts["loom.memory_chunks"]) == 1
    writer.inserts.clear()

    async def embedded(text: str, ranges: Any, chunks: list[str], embed: Any) -> list[Any]:
        incarnations.now["r1"] = ERASED_AT  # the erasure, during the embedding call
        return [SimpleNamespace(written=True, vector=[1.0, 0.0]) for _ in chunks]

    monkeypatch.setattr(chunk_projection, "embed_chunks_of", embedded)
    with pytest.raises(labels.LabelErased):
        await chunk_projection.write_memory_chunks(_capture(), msgs, ["k1"], ["e1"], label=COLUMNS)
    assert writer.inserts == {}
    # A set the shadow holds no more, read by id first.
    incarnations.now.clear()
    gone = {"label_set_id": SET_ID + 1, "reach_removed": []}
    with pytest.raises(labels.LabelErased):
        await chunk_projection.write_memory_chunks(_capture(), msgs, ["k1"], ["e1"], label=gone)
    assert writer.inserts == {}
    assert incarnations.by_id == [[SET_ID + 1]]


@pytest.mark.parametrize("capped", [False, True])
async def test_a_set_the_loaded_copy_lacks_is_read_by_id(
    incarnations: Incarnations, capped: bool
) -> None:
    """A chunk's label set that this process's copy of the shadow's sets lacks, stored
    since the copy was read or past the sets a read loads, is read by id and judged by its
    entries. Fails when such a set refuses the chunks, which a capture would retry with a
    new embedding call each time and never store; when one whose entries an erasure moved,
    or one the shadow holds no more, is stored; or when the whole shadow is read again."""
    incarnations.loaded = ShadowSets((), capped=capped)
    later = SET_ID + 1
    incarnations.stored[later] = ShadowSet(later, ("r1#0",))
    columns = {"label_set_id": later, "reach_removed": []}
    assert await labels.set_erased_since("o", SHADOW, columns) is False
    incarnations.now["r1"] = ERASED_AT
    assert await labels.set_erased_since("o", SHADOW, columns) is True
    incarnations.now.clear()
    del incarnations.stored[later]
    assert await labels.set_erased_since("o", SHADOW, columns) is True
    # Each check read the copy once and the set by id once, never the whole shadow again.
    assert (incarnations.copies, incarnations.by_id) == (3, [[later]] * 3)
    # A set the copy holds is judged without a read by id.
    incarnations.loaded = ShadowSets((ShadowSet(SET_ID, ("r1#0",)),), capped=capped)
    assert await labels.set_erased_since("o", SHADOW, COLUMNS) is False
    assert (incarnations.copies, len(incarnations.by_id)) == (4, 3)


@pytest.mark.parametrize("unread", ["shadow_sets", "live_sets_by_id", "facts"])
async def test_a_chunk_label_whose_state_cannot_be_read_stores_nothing(
    incarnations: Incarnations, writer: _CH, monkeypatch: pytest.MonkeyPatch, unread: str
) -> None:
    """Fails when chunks stored apart are inserted, or the write is taken as erased, while
    their label set or the incarnations its entries name cannot be read: the write is
    refused retryable (`LABEL_STATE_TEXT`)."""

    async def down(*_: Any, **__: Any) -> Any:
        raise LabelStateUnavailable("the label state is unreachable")

    incarnations.loaded = ShadowSets()
    monkeypatch.setattr(namespace_labels, unread, down)
    msgs = [{"role": "user", "content": TEXT}]
    with pytest.raises(DerivationPendingError) as refused:
        await chunk_projection.write_memory_chunks(_capture(), msgs, ["k1"], ["e1"], label=COLUMNS)
    assert refused.value.message == labels.LABEL_STATE_TEXT
    assert writer.inserts == {}


async def test_turns_stored_apart_whose_label_state_cannot_be_read_store_no_evidence(
    incarnations: Incarnations, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a capture writes the evidence rows of turns stored apart while the
    incarnations their label names cannot be read right before the write, or skips them
    without saying why."""
    evidence_write = AsyncMock(return_value=["e1"])
    monkeypatch.setattr(handler, "_source_evidence_ids", evidence_write)
    msgs = [{"role": "user", "content": TEXT}]
    turns = handler._Turns(_request(), COLUMNS, entries=("r1#0",))

    async def down(*_: Any, **__: Any) -> Any:
        raise LabelStateUnavailable("the label state is unreachable")

    monkeypatch.setattr(namespace_labels, "facts", down)
    degradations.begin()
    evidence = handler._EvidenceWrite.start(turns, msgs, None)
    assert await evidence.ids(fact_stored_apart=True) == []
    evidence_write.assert_not_called()
    assert degradations.current() == ["memory_evidence: projection_skipped (label state unread)"]


async def test_a_capture_notes_chunks_an_erasure_moved_and_records_no_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when chunks whose label an erasure moved are recorded as a failed write, whose
    retry would only give them up, or are skipped without a note."""
    failures: list[dict[str, Any]] = []

    async def write_chunks(*_: Any, **__: Any) -> None:
        raise labels.LabelErased(SHADOW)

    async def record(_input: Any, **kw: Any) -> None:
        failures.append(kw)

    monkeypatch.setattr(handler, "write_memory_chunks", write_chunks)
    monkeypatch.setattr(handler, "_link_written_memories_to_evidence", Linked())
    monkeypatch.setattr(handler, "_write_session_summary", AsyncMock())
    monkeypatch.setattr(handler, "record_input_projection_failure", record)
    request = _request()
    stored = request.model_copy(update={"namespace": SHADOW, "user_id": "p1"})
    state = WorkflowState(
        written=[{"memory_key": "k1", "memory_id": "m1", "version": 1, "withheld": KEPT_FOR_P}],
        apart=frozenset({"k1"}),
        attributed=True,
    )
    degradations.begin()
    turns = handler._Turns(stored, COLUMNS, entries=("r1#0",))
    await project(request, [{"role": "user", "content": TEXT}], state, ["e1"], turns)
    assert failures == []
    assert degradations.current() == [
        "memory_chunks: projection_skipped (an erasure replaced a namespace the label names)"
    ]


async def test_a_chunk_retry_gives_up_chunks_whose_label_an_erasure_moved_since(
    incarnations: Incarnations, writer: _CH
) -> None:
    """Fails when the repair of a failed chunk write of turns stored apart stores chunks
    whose label set names an incarnation an erasure replaced after the failed call, or
    leaves the failure open, or gives it up without saying why."""
    failure = pf.ProjectionFailureRow(
        failure_id="f1",
        org="o",
        namespace=SHADOW,
        agent="a",
        projection=pf.CHUNKS_APART,
        source_operation="memory.set_from_messages",
        source_resource_id="memory.set_from_messages:s1:-",
        memory_keys=["k1"],
        error_type="RuntimeError",
        error_message="insert failed",
        payload={**COLUMNS, "user_id": "p1", "evidence_ids": ["e1"]},
    )
    incarnations.now["r1"] = ERASED_AT
    retried = await pf._retry(failure, ch=writer)
    assert (retried.resolved, retried.abandoned, retried.reason) == (False, True, pf.LABEL_ERASED)
    assert "loom.memory_chunks" not in writer.inserts
    # The label current again (a failure of an earlier incarnation's set): stored.
    incarnations.now.clear()
    assert (await pf._retry(failure, ch=writer)).resolved
    assert len(writer.inserts["loom.memory_chunks"]) == 1


async def test_the_reached_postgres_heads_are_counted_on_a_long_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the census's count of the reached Postgres heads runs on a pooled
    connection, whose statement timeout a large shadow's count would pass on every try."""
    from server.erasure.store import steps_pg

    classes: list[str] = []
    sent: list[tuple[str, tuple[Any, ...]]] = []

    class Conn:
        async def fetchrow(self, sql: str, *args: Any) -> dict[str, int]:
            sent.append((sql, args))
            return {"memory": 2, "blocks": 0, "threads": 1}

    @contextlib.asynccontextmanager
    async def dedicated(*, session_class: str = "short", **_: Any) -> AsyncIterator[Conn]:
        classes.append(session_class)
        yield Conn()

    async def pooled(*_: Any, **__: Any) -> None:
        raise AssertionError("counted on a pooled connection")

    monkeypatch.setattr(pg, "dedicated", dedicated)
    monkeypatch.setattr(pg, "fetchrow", pooled)
    reach = steps_pg.LabelReach((7,), ("r1#0:everyone",), None)
    counts = await steps_pg.count_pg_reached("acme", SHADOW, reach)
    assert counts == {
        steps_pg.PG_REACHED["memory"]: 2,
        steps_pg.PG_REACHED["threads"]: 1,
    }
    assert classes == ["long"]
    ((sql, args),) = sent
    assert sql == steps_pg._COUNT_REACHED and args[:2] == ("acme", SHADOW)
