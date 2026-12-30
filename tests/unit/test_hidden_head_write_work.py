"""A labelled document write over a head its writer is not served does the counted work a
write at the same address holding nothing does, and answers and stores the same: what
depends on the hidden document (its removal, the retirement of its held rows, the reads
its parse record would add to the write's anchoring) runs as private work or not at all.

The counted work is read as every call of a store function outside private work, fakes
included (`_store_calls`): unit fakes send no statement, and each such call stands for
the statements a request counts in its `Server-Timing` and its ledger row.

A defect these fail on: a write that retires the held rows of a hidden head, removes a
live one or re-reads its address after, or counts the chunks it supersedes, as counted
work; one whose own anchoring reads anchor rows or edges because the address holds a
hidden document's parse record, or carries that record's section keys; one that retires
held rows when its own row did not land."""

from __future__ import annotations

import functools
import inspect
import sys
from collections import Counter
from collections.abc import Iterator
from contextlib import asynccontextmanager, contextmanager
from types import SimpleNamespace
from typing import Any

import pytest

from server.core import label_scope
from server.core.diagnostics import codes_only
from server.knowledge.api.models_knowledge import KnowledgeUpsertInput, KnowledgeUpsertOutput
from server.knowledge.app import writes
from server.knowledge.domain import screen
from server.knowledge.store import chunks as knowledge_repo
from server.knowledge.store import datasets as datasets_repo
from server.knowledge.store import document_anchors, document_parses, held_items
from server.knowledge.store.documents import DocumentRow
from tests.unit.document_store_fake import DocumentWrites
from tests.unit.test_link_effects import (
    AT,
    HIDDEN,
    NS,
    ORG,
    _anchoring_reads,
    _doc,
    _publication_pending,
    _Store,
    store,
)

__all__ = ["store"]  # the links and marks tables in memory, a fixture

UNSERVED = label_scope.LabelScope(targets=(NS,), shadows={})  # admits no labelled document
MINE = "# Mine\n\nMy own text.\n"
_STORE_MODULES = ("server.core.governance_journal", "server.observability.audit")
_DIFFER = {"doc_id", "revision"}  # the hidden head's revision still numbers the write's


@contextmanager
def _store_calls() -> Iterator[list[tuple[str, bool]]]:
    """Every call of a coroutine function of a store module (each `server.knowledge.store`
    module, the governance journal, the audit log) while the block runs, fakes included,
    as (module.function, whether it ran as private work)."""
    calls: list[tuple[str, bool]] = []
    wrapped: list[tuple[Any, str, Any]] = []

    def counted(fn: Any, key: str) -> Any:
        @functools.wraps(fn)
        async def call(*a: Any, **k: Any) -> Any:
            calls.append((key, codes_only()))
            return await fn(*a, **k)

        return call

    for name, module in list(sys.modules.items()):
        if not (name.startswith("server.knowledge.store.") or name in _STORE_MODULES):
            continue
        for attr, fn in list(vars(module).items()):
            if not attr.startswith("__") and inspect.iscoroutinefunction(fn):
                wrapped.append((module, attr, fn))
                setattr(module, attr, counted(fn, f"{name.rsplit('.', 1)[1]}.{attr}"))
    try:
        yield calls
    finally:  # set back by hand: monkeypatch may undo after a conftest stub it wraps
        for module, attr, fn in reversed(wrapped):
            setattr(module, attr, fn)


def _counted(calls: list[tuple[str, bool]]) -> Counter[str]:
    """How many times each store function was called outside private work."""
    return Counter(key for key, private in calls if not private)


def _body(content: str = MINE) -> KnowledgeUpsertInput:
    return KnowledgeUpsertInput(
        org=ORG, namespace=HIDDEN[0], source_uri=HIDDEN[1], title="Mine", content=content
    )


async def _write(content: str = MINE) -> tuple[KnowledgeUpsertOutput, list[tuple[str, bool]]]:
    """The labelled write of `content` at the hidden document's address, and its calls."""
    with _store_calls() as calls:
        out = await writes.handle_knowledge_upsert(_body(content), scope=UNSERVED)
    return out, calls


def _removal_runs(monkeypatch: pytest.MonkeyPatch, *, postgres: bool) -> None:
    """The removal of a live hidden head runs as stored: no hold, and its tombstone lands,
    its delete's effects run; under Postgres the tombstone commits and is still to publish
    (`PublicationPending`), so its effects are the publication's."""
    if postgres:
        _publication_pending(monkeypatch)
        return

    async def held_set(org: str, namespace: str) -> Any:
        return SimpleNamespace(covers=lambda names, uri: False)

    @asynccontextmanager
    async def removal(path: str, **_: Any) -> Any:
        yield []

    async def forget_published(org: str, namespace: str, versions: Any) -> None:
        return None

    async def no_late_chunks(*_: Any, **__: Any) -> dict[str, int]:
        return {}

    monkeypatch.setattr(writes.legal_holds, "held_set", held_set)
    monkeypatch.setattr(writes.governance_journal, "removal", removal)
    monkeypatch.setattr(datasets_repo, "forget_published", forget_published)
    monkeypatch.setattr(knowledge_repo, "count_active_by_uri", no_late_chunks)


def _hidden(docs: DocumentWrites, *, removed: bool, **over: Any) -> DocumentRow:
    """Another label's document at the address: live for the write to remove, else
    deleted before."""
    fields = {"namespace": HIDDEN[0], "label_set_id": 7, "user_id": "hid"} | over
    row = _doc(HIDDEN[1], superseded_at=None if removed else AT, **fields)
    docs.documents[HIDDEN[1]] = row
    return row


def _emptied(docs: DocumentWrites, store: _Store) -> None:
    """The address as one that never held a document."""
    docs.documents.clear()
    docs.chunks.clear()
    store.edges, store.marks = [], {}


@pytest.mark.asyncio
@pytest.mark.document_anchors  # the write's effects run
@pytest.mark.parametrize("postgres", [False, True])
async def test_a_write_removes_a_hidden_head_as_private_work(
    store: _Store, monkeypatch: pytest.MonkeyPatch, postgres: bool
) -> None:
    """Fails when a write over a live document its writer is not served removes it, or
    reads the address again after, as counted work: its tombstone's statements, its
    delete's effects (the parse record, marks and edges read and written, the pages built
    from it observed), its governance record and its chunk counts would show in the
    request's counted statements, which a write at an empty address does not send. The
    removal lands, as private work, before the row."""
    _anchoring_reads(monkeypatch)
    docs = DocumentWrites(monkeypatch, postgres=postgres)
    _removal_runs(monkeypatch, postgres=postgres)
    hidden = _hidden(docs, removed=True)
    out, over_hidden = await _write()
    mine = docs.documents[HIDDEN[1]]
    _emptied(docs, store)
    first, at_empty = await _write()
    assert _counted(over_hidden) == _counted(at_empty)
    assert out.model_dump(exclude=_DIFFER) == first.model_dump(exclude=_DIFFER)
    assert (mine.label_set_id, mine.content) == (0, MINE)
    assert mine.version > hidden.version + 1  # over the removal's tombstone
    removal = [key for key, private in over_hidden if key == "documents.insert_one" and private]
    assert removal == ["documents.insert_one"]  # the tombstone, as private work


HELD_REF = "0123abcd"  # a placeholder reference, `screen.REF_CHARS` hex digits
AHEAD_NS = 10**15  # about eleven days, in nanoseconds
HELD = screen.HELD_TEMPLATE.format(kind="api_key", ref=HELD_REF)


@pytest.mark.asyncio
@pytest.mark.document_anchors  # the write's effects run
@pytest.mark.parametrize("stored", [True, False], ids=["stored", "not-stored"])
@pytest.mark.parametrize("removed", [True, False], ids=["removed", "deleted-before"])
async def test_a_write_over_a_hidden_head_retires_its_held_rows_as_private_work(
    store: _Store, monkeypatch: pytest.MonkeyPatch, removed: bool, stored: bool
) -> None:
    """Fails when a write over a document its writer is not served, whose text held a
    value the screen held, retires that document's held rows as counted work: the
    DELETE would run only because the hidden text held a placeholder the new text
    drops, which a write at an empty address never sends. They go as private work once
    the row is in, as a write over a served document retires them, the new text's own
    references kept; a write whose row did not land retires nothing."""
    _anchoring_reads(monkeypatch)
    docs = DocumentWrites(monkeypatch)
    _removal_runs(monkeypatch, postgres=False)
    retired: list[tuple[dict[str, Any], bool]] = []  # (kept references by address, private)

    async def retire_absent(org: str, namespace: str, kept: Any, **_: Any) -> None:
        retired.append(({u: sorted(r) for u, r in kept.items()}, codes_only()))

    monkeypatch.setattr(held_items, "retire_absent", retire_absent)
    _hidden(docs, removed=removed, content=f"# Theirs\n\nThe key: {HELD}\n")
    if not stored:
        cut = RuntimeError("the insert was cut off")

        async def fails(row: Any, **_: Any) -> None:
            if row["superseded_at"] is None:  # the write's row; a removal's tombstone lands
                raise cut
            await docs.insert_many([row], admission=None, over={})

        monkeypatch.setattr(writes.documents_repo, "insert_one", fails)
        with pytest.raises(RuntimeError, match="cut off"):
            await _write()
        assert retired == []
        return
    out, over_hidden = await _write()
    _emptied(docs, store)
    first, at_empty = await _write()
    assert _counted(over_hidden) == _counted(at_empty)
    assert out.model_dump(exclude=_DIFFER) == first.model_dump(exclude=_DIFFER)
    # The hidden document's, as private work, the new text keeping no reference; none
    # for the write at an empty address.
    assert retired == [({HIDDEN[1]: []}, True)]


class _Parses:
    """The parse records in memory, the newest version of each address's, and no anchor
    row stored."""

    def __init__(self, store: _Store, monkeypatch: pytest.MonkeyPatch) -> None:
        self.records: dict[str, Any] = {}

        async def records(org: str, ns: str, uris: Any, **_: Any) -> dict[str, Any]:
            return {u: self.records[u] for u in uris if u in self.records}

        async def insert(rows: Any, **_: Any) -> None:
            store._landed(document_parses.TABLE, rows)
            for r in rows:
                held = self.records.get(r["source_uri"])
                if held is None or held["version"] <= r["version"]:
                    self.records[r["source_uri"]] = r

        async def for_documents(org: str, ns: str, uris: Any, **_: Any) -> dict[str, Any]:
            return {}

        monkeypatch.setattr(document_parses, "records", records)
        monkeypatch.setattr(document_parses, "insert", insert)
        monkeypatch.setattr(document_anchors, "for_documents", for_documents)


@pytest.mark.asyncio
@pytest.mark.document_anchors  # the write's effects run
@pytest.mark.parametrize("removed", [True, False], ids=["removed", "deleted-before"])
async def test_a_write_over_a_hidden_head_anchors_as_over_no_parse_record(
    store: _Store, monkeypatch: pytest.MonkeyPatch, removed: bool
) -> None:
    """Fails when a write over a document its writer is not served anchors over that
    document's parse record, which the address still holds (tombstoned): a record that
    counted anchors adds a read of the anchor rows, one an older parse version wrote adds
    a read of the edges (`older_record`), and its section keys carry to the new
    document's sections. None of that happens at an empty address: the write plans as
    over no record, and its record goes past the hidden one's version."""
    _anchoring_reads(monkeypatch)
    docs = DocumentWrites(monkeypatch)
    _removal_runs(monkeypatch, postgres=False)
    parses = _Parses(store, monkeypatch)
    # The hidden document's own write recorded its parse; its section has its own key.
    await writes.handle_knowledge_upsert(_body("# Mine\n\nTheir text.\n"))
    theirs = parses.records[HIDDEN[1]]
    parses.records[HIDDEN[1]] = theirs | {
        "sections": [s._replace(key="their-section") for s in theirs["sections"]],
        "explicit_anchors": 2,
        "parse_version": 1,
        "version": theirs["version"] + AHEAD_NS,  # stored by a clock ahead of this one
    }
    row = docs.documents[HIDDEN[1]]
    gone = {} if removed else {"version": row.version + 1, "superseded_at": AT}
    docs.documents[HIDDEN[1]] = row.model_copy(update={"label_set_id": 7, **gone})
    out, over_hidden = await _write()
    mine, record = docs.documents[HIDDEN[1]], parses.records[HIDDEN[1]]
    _emptied(docs, store)
    parses.records.clear()
    first, at_empty = await _write()
    assert _counted(over_hidden) == _counted(at_empty)
    assert out.model_dump(exclude=_DIFFER) == first.model_dump(exclude=_DIFFER)
    # The address's newest record is the write's own, past the hidden one's tombstone,
    # with the section keys a write at an empty address gives its text.
    assert (record["doc_version"], record["tombstoned_at"]) == (mine.version, None)
    keys = [s.key for s in parses.records[HIDDEN[1]]["sections"]]
    assert [s.key for s in record["sections"]] == keys
