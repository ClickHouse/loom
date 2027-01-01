"""The reads that serve a request its rows note each labelled row they serve, a writer's
own shadow row too, so an audit row of the request that names one carries its label
(`audit_label.note`), the row of an op that writes nothing too. A write's read that leaves
no row out (`get_by_key_for_write`, `kind_heads_for_write`) notes nothing, and a read with
no label condition notes only a row the caller's label scope admits
(`audit_label.note_admitted`).
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from server.core import label_scope, pg, request_work
from server.core.label_scope import LabelScope
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.memory import store as memory_repo
from server.memory.api.models_lifecycle import MemoryEvidenceInput
from server.memory.app import evidence_reads
from server.memory.store import pg_memory, reads
from server.observability.audit import audit_row, input_subject

ORG, TARGET, SHADOW = "acme", "c", "c~derived"
READ_SET = 7
REMOVAL = "finance#0:default_label"
MEMORY_ID = "11111111-1111-1111-1111-111111111111"
OTHER_ID = "22222222-2222-2222-2222-222222222222"
WHO = {"agent": "a", "user_id": "-", "session_id": "-"}
IDENTITY = memory_repo.Identity(org=ORG, namespace=TARGET, **WHO)
# The label of a labelled write's version row, stored in the target's shadow.
LABEL = {
    "namespace": SHADOW,
    "input_namespaces": ["r1#0"],
    "label_set_id": READ_SET,
    "reach_removed": [],
}
# The label of a row of the target that carries a removal.
REMOVED = {
    "namespace": TARGET,
    "input_namespaces": [],
    "label_set_id": 0,
    "reach_removed": [REMOVAL],
}
# What a read that serves the labelled row notes: its label under its key, id and hash.
NOTED = {
    (ORG, TARGET, "plan"): [LABEL],
    (ORG, TARGET, MEMORY_ID): [LABEL],
    (ORG, TARGET, "h1"): [LABEL],
}
# Scopes of the target whose loader read the shadow's label set: one that reads it, one
# that reads no shadow set.
LOADED = {SHADOW: frozenset({READ_SET})}
READS_SET = LabelScope(targets=(TARGET,), shadows={SHADOW: (READ_SET,)}, loaded=LOADED)
NO_SHADOW = LabelScope(targets=(TARGET,), loaded=LOADED)


@pytest.fixture
def bag() -> Iterator[request_work.RequestWork]:
    """A request's work bag, bound for the test alone."""
    work = request_work.RequestWork()
    with request_work.bind(work):
        yield work


def _scope(monkeypatch: pytest.MonkeyPatch, scope: LabelScope) -> None:
    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return scope

    monkeypatch.setattr(label_scope, "_loader", load)


def _memory(**over: Any) -> memory_repo.MemoryRow:
    """The labelled write's version row of key `plan`, as a read hydrates it."""
    fields: dict[str, Any] = {
        "memory_id": MEMORY_ID,
        "org": ORG,
        "namespace": SHADOW,
        "memory_key": "plan",
        "memory_type": "semantic",
        "value": "text",
        "confidence": 1.0,
        "version": 3,
        "pinned": False,
        "created_at": datetime(2030, 1, 1, tzinfo=UTC),
        "expires_at": None,
        "content_sha256": "h1",
        "input_namespaces": ["r1#0"],
        "label_set_id": READ_SET,
        "actor": "bot",
        **WHO,
    }
    return memory_repo.MemoryRow(**(fields | over))


def _labels(op: str, body: Any) -> Any:
    """The labels the transport's audit row of `op` over `body` stores."""
    row = audit_row(op, ORG, TARGET, "a", input_subject(body))
    return json.loads(row["subject"]).get("row_labels")


# ---- the reads ------------------------------------------------------------------------


async def test_a_key_read_notes_the_head_it_serves_and_a_write_read_notes_none(
    bag: request_work.RequestWork, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def head(*_: Any, **__: Any) -> memory_repo.MemoryRow:
        return _memory()

    monkeypatch.setattr(reads, "_get_by_key", head)
    assert await reads.get_by_key_for_write(IDENTITY, "plan") is not None
    assert bag.row_labels == {}
    assert await reads.get_by_key(IDENTITY, "plan", scope=WHOLE_NAMESPACE) is not None
    assert bag.row_labels == NOTED


class _KeyHeadCH:
    """ClickHouse holding `head` as the key's head an open-axis read finds, and no link."""

    def __init__(self, head: dict[str, Any]) -> None:
        self.head = head

    async def query_all(self, sql: str, params: dict[str, Any] | None = None) -> list[Any]:
        return [self.head] if "memory_key = {k:String}" in sql and "FINAL" in sql else []


@pytest.mark.parametrize("authority", ["clickhouse", "postgres"])
async def test_the_evidence_reads_open_axis_head_is_noted_as_a_key_read_notes_it(
    bag: request_work.RequestWork, monkeypatch: pytest.MonkeyPatch, authority: str
) -> None:
    """memory.evidence under a concrete agent and a `*` session misses on its exact read
    and serves the head its open-axis read finds (`evidence_reads._key_head`), on either
    authority. It is noted as a key read notes the head it serves, so the call's audit
    rows carry its label and its ledger row keeps no argument. Fails when the head is
    served unnoted."""
    # The columns ClickHouse's read selects, its content hash as the padded bytes of a
    # FixedString, and the authority's head with its org and its hash as text.
    head: dict[str, Any] = {
        "memory_id": MEMORY_ID,
        "memory_key": "plan",
        "value": "text",
        "sensitivity": "",
        "content_sha256": b"h1".ljust(64, b"\x00"),
        "memory_type": "semantic",
        "source_resource_id": "",
        "source_class": "",
        **WHO,
        "session_id": "s1",
        **LABEL,
    }
    if authority == "postgres":
        head |= {"org": ORG, "content_sha256": "h1"}

        async def heads(*_: Any, **__: Any) -> dict[str, dict[str, Any]]:
            return {"plan": head}

        monkeypatch.setattr(pg, "enabled", lambda: True)
        monkeypatch.setattr(pg_memory, "heads_for_identity", heads)

    async def missed(*_: Any, **__: Any) -> None:
        return None

    async def trusted(*_: Any, **__: Any) -> None:
        return None

    monkeypatch.setattr(memory_repo, "get_by_key", missed)
    monkeypatch.setattr("server.core.ch.get_client", lambda: _KeyHeadCH(head))
    monkeypatch.setattr(evidence_reads, "apply_page_trust", trusted)
    asked = MemoryEvidenceInput(
        org=ORG,
        namespace=TARGET,
        agent=WHO["agent"],
        user_id=WHO["user_id"],
        session_id="*",
        memory_key="plan",
    )
    out = await evidence_reads.handle_memory_evidence(asked)
    assert bag.row_labels == NOTED
    assert request_work.touched_labelled()
    assert (out.found, out.memory_id) == (True, MEMORY_ID)


class _SourcesCH:
    """ClickHouse holding one `derived_from` link of a derived row to `source`, and
    `source` as the row of that id."""

    def __init__(self, source: dict[str, Any]) -> None:
        self.source = source

    async def query_all(self, sql: str, params: dict[str, Any] | None = None) -> list[Any]:
        if "memory_belief_sources" in sql:
            link = {"eid": MEMORY_ID, "support_type": "derived_from"}
            return [link | {"char_start": 0, "char_end": 0}]
        return [self.source] if "memory_id IN {ids:Array(UUID)}" in sql else []


@pytest.mark.parametrize("authority", ["clickhouse", "postgres"])
async def test_the_evidence_reads_source_memories_are_noted_as_an_id_read_notes_its_row(
    bag: request_work.RequestWork, monkeypatch: pytest.MonkeyPatch, authority: str
) -> None:
    """memory.evidence of a derived row serves the text of a source memory its links cite,
    here a labelled row of the shadow, on either authority. It is noted as a read by id
    notes the row it serves, under its key and id, and under the authority its content
    hash too, so the call's audit rows that name it carry its label and the call's ledger
    row keeps no argument. Fails when the source is served unnoted."""
    # The columns ClickHouse's read selects, with no content hash, and the authority's
    # head with its org and its hash.
    source: dict[str, Any] = {
        "memory_id": MEMORY_ID,
        "memory_key": "plan",
        "value": "text",
        "created_at": datetime(2030, 1, 1, tzinfo=UTC),
        "source_class": "",
        **LABEL,
    }
    noted = {k: v for k, v in NOTED.items() if k[2] != "h1"}
    if authority == "postgres":
        source |= {"org": ORG, "content_sha256": "h1"}
        noted = NOTED

        async def heads(*_: Any, **__: Any) -> list[dict[str, Any]]:
            return [source]

        monkeypatch.setattr(pg, "enabled", lambda: True)
        monkeypatch.setattr(pg_memory, "source_heads_by_ids", heads)

    async def derived(*_: Any, **__: Any) -> Any:
        row = {"memory_id": OTHER_ID, "namespace": TARGET, "memory_key": "summary", **WHO}
        return SimpleNamespace(**row, value="summary", sensitivity="", source_class="derived")

    async def trusted(*_: Any, **__: Any) -> None:
        return None

    monkeypatch.setattr(memory_repo, "get_by_key", derived)
    monkeypatch.setattr("server.core.ch.get_client", lambda: _SourcesCH(source))
    monkeypatch.setattr(evidence_reads, "apply_page_trust", trusted)
    asked = MemoryEvidenceInput(org=ORG, namespace=TARGET, **WHO, memory_key="summary")
    out = await evidence_reads.handle_memory_evidence(asked)
    assert [(it.evidence_id, it.content) for it in out.items] == [(MEMORY_ID, "[plan] text")]
    assert bag.row_labels == noted
    assert request_work.touched_labelled()


async def test_an_id_read_notes_its_row_a_writer_own_row_too(
    bag: request_work.RequestWork, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a writer's own shadow row, which it reads by id whatever its label scope
    (`own_actor`), goes unnoted when the scope leaves it out: the audit row of a call that
    acts on it would then name it to every reader of the target, though the row builder
    noted it when it was written."""

    async def found(*_: Any, **__: Any) -> memory_repo.MemoryRow:
        return _memory()

    monkeypatch.setattr(reads, "_row_by_id", found)
    by_id = {"scope": WHOLE_NAMESPACE, "org": ORG, "namespace": TARGET, "ch": object()}
    _scope(monkeypatch, NO_SHADOW)
    assert await reads.get_by_id(MEMORY_ID, **by_id, own_actor="bot") is not None
    assert bag.row_labels == NOTED
    bag.row_labels.clear()
    # A read is served only what its scope admits, so whatever it finds is noted.
    _scope(monkeypatch, NO_SHADOW)
    assert await reads.get_by_id(MEMORY_ID, **by_id) is not None
    assert bag.row_labels == NOTED


async def test_a_read_of_heads_by_id_notes_the_heads_it_serves(
    bag: request_work.RequestWork, monkeypatch: pytest.MonkeyPatch
) -> None:
    removed = _memory(
        memory_id=OTHER_ID,
        namespace=TARGET,
        memory_key="old",
        content_sha256="h2",
        input_namespaces=[],
        label_set_id=0,
        reach_removed=[REMOVAL],
    )

    async def stored(*_: Any, **__: Any) -> list[memory_repo.MemoryRow]:
        return [_memory(), removed]

    monkeypatch.setattr(reads, "_clickhouse_rows_by_ids", stored)
    _scope(
        monkeypatch,
        LabelScope(targets=(TARGET,), shadows={SHADOW: (READ_SET,)}, unheld={TARGET: (REMOVAL,)}),
    )
    assert list(await reads.heads_by_ids(ORG, TARGET, [MEMORY_ID, OTHER_ID])) == [MEMORY_ID]
    assert bag.row_labels == NOTED


def _kind_row(**over: Any) -> dict[str, Any]:
    """A row of key `plan` as the kind heads read selects it."""
    return {
        "agent": "a",
        "user_id": "-",
        "session_id": "-",
        "memory_key": "plan",
        "memory_id": MEMORY_ID,
        "memory_type": "hypothesis",
        "tags": [],
        "actor": "bot",
        "created_at": datetime(2030, 1, 1, tzinfo=UTC),
        "version": 3,
        "sensitivity": "",
        "head_value": "text",
        "source_class": "agent",
        "namespace": SHADOW,
        "input_namespaces": ["r1#0"],
        "label_set_id": READ_SET,
        "reach_removed": [],
        **over,
    }


async def test_a_kind_read_notes_the_rows_it_serves_and_a_write_read_notes_none(
    bag: request_work.RequestWork, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def sliced(*_: Any, **__: Any) -> list[dict[str, Any]]:
        return [_kind_row()]

    monkeypatch.setattr(reads, "query_all_sliced", sliced)
    assert await reads.kind_heads_for_write(ORG, TARGET, ["plan"], ch=object())
    assert bag.row_labels == {}
    assert await reads.kind_heads(ORG, TARGET, ["plan"], scope=WHOLE_NAMESPACE, ch=object())
    # The read selects no content hash: the row is noted under its key and id.
    assert bag.row_labels == {(ORG, TARGET, "plan"): [LABEL], (ORG, TARGET, MEMORY_ID): [LABEL]}


async def test_under_postgres_a_kind_read_notes_the_heads_it_serves(
    bag: request_work.RequestWork, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The Postgres heads are read under the label scope; each one served is noted, under
    the org the read was asked for, and none the condition leaves out."""
    from server.core import pg

    head = _kind_row(
        namespace=TARGET,
        input_namespaces=[],
        label_set_id=0,
        reach_removed=[REMOVAL],
        value="text",
    )
    hidden = {**head, "memory_key": "old", "memory_id": OTHER_ID, "reach_removed": ["x#0:y"]}

    async def readable(*_: Any, label: LabelScope, **__: Any) -> list[dict[str, Any]]:
        # The statement's label condition keeps a head as `admits` keeps a fetched row.
        return [r for r in (head, hidden) if label_scope.admits(r, label)]

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(reads.pg_memory, "readable_key_heads", readable)
    _scope(monkeypatch, LabelScope(targets=(TARGET,), unheld={TARGET: ("x#0:y",)}))
    kept = await reads.kind_heads(ORG, TARGET, ["plan", "old"], scope=WHOLE_NAMESPACE)
    assert [h.memory_key for h in kept] == ["plan"]
    assert bag.row_labels == {
        (ORG, TARGET, "plan"): [REMOVED],
        (ORG, TARGET, MEMORY_ID): [REMOVED],
    }


async def test_a_key_pair_notes_the_version_it_serves_a_writer_own_too(
    bag: request_work.RequestWork, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.memory.app import labels

    _scope(monkeypatch, NO_SHADOW)
    assert (await labels.split_key(IDENTITY, [_memory()])).served is None
    assert bag.row_labels == {}
    pair = await labels.split_key(IDENTITY, [_memory()], own_actor="bot")
    assert pair.served is not None
    assert bag.row_labels == NOTED
    bag.row_labels.clear()
    _scope(monkeypatch, READS_SET)
    assert (await labels.split_key(IDENTITY, [_memory()])).served is not None
    assert bag.row_labels == NOTED


async def test_the_document_reads_note_the_document_they_serve(
    bag: request_work.RequestWork, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`document_pair` (a keyed document write or delete) and `served_document`
    (`knowledge.get` and the writes that answer from the served document) note it; a
    document the scope leaves out is noted by neither."""
    from server.knowledge.app import source_claims

    document = SimpleNamespace(
        org=ORG,
        namespace=SHADOW,
        source_uri="notes/a.md",
        doc_id="d-1",
        content_sha256="h3",
        version=2,
        superseded_at=None,
        input_namespaces=["r1#0"],
        label_set_id=READ_SET,
        reach_removed=[],
    )

    async def get_one(org: str, namespace: str, source_uri: str, **_: Any) -> Any:
        return document if namespace == SHADOW else None

    monkeypatch.setattr(source_claims.documents_repo, "get_one", get_one)
    _scope(monkeypatch, NO_SHADOW)
    assert (await source_claims.document_pair(ORG, TARGET, "notes/a.md")).served is None
    assert await source_claims.served_document(ORG, TARGET, "notes/a.md") is None
    assert bag.row_labels == {}
    noted = {
        (ORG, TARGET, "notes/a.md"): [LABEL],
        (ORG, TARGET, "d-1"): [LABEL],
        (ORG, TARGET, "h3"): [LABEL],
    }
    _scope(monkeypatch, READS_SET)
    assert (await source_claims.document_pair(ORG, TARGET, "notes/a.md")).served is document
    assert bag.row_labels == noted
    bag.row_labels.clear()
    assert await source_claims.served_document(ORG, TARGET, "notes/a.md") is document
    assert bag.row_labels == noted


async def test_the_document_heads_a_bulk_write_reads_note_those_they_serve(
    bag: request_work.RequestWork, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`served_documents` (the heads `knowledge.bulk_add` labels its entries over) notes
    each document it serves by its address: its rows hold the label columns alone, so the
    org and address are the read's."""
    from server.knowledge.app import source_claims

    async def head_reach(org: str, namespace: str, uris: list[str], **_: Any) -> Any:
        if namespace != SHADOW:
            return {}
        return {
            "notes/a.md": {
                "namespace": SHADOW,
                "version": 2,
                "input_namespaces": ["r1#0"],
                "label_set_id": READ_SET,
                "reach_removed": [],
            }
        }

    monkeypatch.setattr(source_claims.documents_repo, "head_reach", head_reach)
    _scope(monkeypatch, NO_SHADOW)
    assert await source_claims.served_documents(ORG, TARGET, ["notes/a.md"]) == {}
    assert bag.row_labels == {}
    _scope(monkeypatch, READS_SET)
    assert list(await source_claims.served_documents(ORG, TARGET, ["notes/a.md"])) == ["notes/a.md"]
    assert bag.row_labels == {(ORG, TARGET, "notes/a.md"): [LABEL]}


# ---- ops that write nothing ------------------------------------------------------------


async def test_an_unlock_of_an_unlocked_row_names_it_only_to_its_readers(
    bag: request_work.RequestWork, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when `memory.unlock` of a row with no lock, which writes nothing, leaves the
    head it read unnoted: the call's audit row, which names the key, is then listed to
    every reader of the target."""
    from server.memory.api.models_lock import MemoryUnlockInput
    from server.memory.app.lock import handle_memory_unlock

    async def head(*_: Any, **__: Any) -> memory_repo.MemoryRow:
        return _memory()

    monkeypatch.setattr(reads, "_get_by_key", head)
    body = MemoryUnlockInput(org=ORG, namespace=TARGET, memory_key="plan", **WHO)
    assert (await handle_memory_unlock(body)).reason == "not_locked"
    assert _labels("memory.unlock", body) == [LABEL]


@pytest.mark.parametrize("own", [False, True], ids=["reader", "own_row_left_out"])
async def test_an_unpin_of_an_unpinned_row_names_it_only_to_its_readers(
    bag: request_work.RequestWork, monkeypatch: pytest.MonkeyPatch, own: bool
) -> None:
    """Fails when `memory.unpin` of a row with no pin, which writes nothing, leaves the
    version its key pair served unnoted, a writer's own version its label scope leaves out
    too (a bot that no longer reads a namespace the row came from). The read under the
    key's lock is a fake that notes nothing, so the pair's note alone labels the row."""
    from server.memory.api.models_crud import MemoryUnpinInput
    from server.memory.app import handlers as mem
    from tests.unit.claims_fake import fake_key_locks

    fake_key_locks(monkeypatch)

    async def live(*_: Any, **__: Any) -> list[memory_repo.MemoryRow]:
        return [_memory()]

    async def by_id(*_: Any, **__: Any) -> memory_repo.MemoryRow:
        return _memory()

    monkeypatch.setattr(mem, "get_client", lambda: object())
    monkeypatch.setattr(memory_repo, "live_heads_of_key", live)
    monkeypatch.setattr(memory_repo, "get_by_id", by_id)
    if own:
        # The row's writer, whose scope reads no shadow set.
        monkeypatch.setattr(mem, "writer_actor", lambda *_: "bot")
    _scope(monkeypatch, NO_SHADOW if own else READS_SET)
    body = MemoryUnpinInput(org=ORG, namespace=TARGET, memory_key="plan", **WHO)
    out = await mem.handle_memory_unpin(body)
    assert (out.unpinned, out.reason) == (False, "not_pinned")
    assert _labels("memory.unpin", body) == [LABEL]


# ---- the reads an op makes outside the store's served reads -----------------------------

# A scope of the target that leaves out the rows carrying the removal.
HIDES_REMOVAL = LabelScope(targets=(TARGET,), unheld={TARGET: (REMOVAL,)})


async def test_a_read_with_no_label_condition_loads_a_scope_only_to_note_a_labelled_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`note_admitted` judges only labelled rows, and only inside a request: a plain row,
    or a read outside a request, loads no label scope, so it adds no read that can fail."""
    from server.core import audit_label

    asked: list[Any] = []

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        asked.append(targets)
        return HIDES_REMOVAL

    monkeypatch.setattr(label_scope, "_loader", load)
    plain = {"org": ORG, "namespace": TARGET, "memory_key": "p", "reach_removed": []}
    removed = {"org": ORG, "namespace": TARGET, "memory_key": "old", "reach_removed": [REMOVAL]}
    await audit_label.note_admitted(ORG, TARGET, plain, removed)
    assert asked == []
    work = request_work.RequestWork()
    with request_work.bind(work):
        await audit_label.note_admitted(ORG, TARGET, plain)
        assert asked == []
        await audit_label.note_admitted(ORG, TARGET, plain, removed)
        assert asked == [(TARGET,)] and work.row_labels == {}


class _Stop(Exception):
    """Raised by the step after the read, to end the call there."""


@pytest.mark.parametrize("admitted", [True, False], ids=["admitted", "left_out"])
async def test_a_restore_routes_by_the_head_its_scope_serves_and_notes_it(
    bag: request_work.RequestWork, monkeypatch: pytest.MonkeyPatch, admitted: bool
) -> None:
    """`memory.restore` routes by the key's head as the request's label scope serves it
    under the target and its shadow (`get_by_key`, which notes it): a head the scope
    admits is noted before the call acts on it, an already-live row's answer included,
    and one the scope leaves out is not served, so the call answers as for a key with no
    version and notes nothing, and the caller's own audit row stays listed to it."""
    from server.memory.api.models_crud import MemoryRestoreInput, MemoryRestoreOutput
    from server.memory.app import restore

    head = _memory(namespace=TARGET, input_namespaces=[], label_set_id=0, reach_removed=[REMOVAL])
    asked: list[tuple[str, bool]] = []

    async def served(identity: Any, key: str, **kw: Any) -> memory_repo.MemoryRow | None:
        # The statement's label condition: the scope leaves out a row carrying a removal
        # the request does not hold.
        asked.append((identity.namespace, kw["for_write"]))
        return head if admitted else None

    async def stop(*_: Any, **__: Any) -> bool:
        raise _Stop

    monkeypatch.setattr(reads, "_get_by_key", served)
    monkeypatch.setattr(restore, "_plain_restore_finishes_an_undo", stop)
    monkeypatch.setattr(restore, "get_client", lambda: object())
    body = MemoryRestoreInput(org=ORG, namespace=TARGET, memory_key="plan", **WHO)
    if admitted:
        with pytest.raises(_Stop):
            await restore.handle_memory_restore(body)
    else:
        assert await restore.handle_memory_restore(body) == MemoryRestoreOutput(restored=False)
    assert asked == [(TARGET, False)]
    noted = {
        (ORG, TARGET, "plan"): [REMOVED],
        (ORG, TARGET, MEMORY_ID): [REMOVED],
        (ORG, TARGET, "h1"): [REMOVED],
    }
    assert bag.row_labels == (noted if admitted else {})


@pytest.mark.parametrize("admitted", [True, False], ids=["admitted", "left_out"])
async def test_a_metadata_edit_notes_the_document_it_reads_when_its_scope_admits_it(
    bag: request_work.RequestWork, monkeypatch: pytest.MonkeyPatch, admitted: bool
) -> None:
    """`knowledge.update_metadata` reads the document under the namespace and its derived
    shadow whatever the label scope admits (`source_claims.document_pair`): the one the
    scope admits is noted before the call acts on it, an unchanged answer's audit row
    included, and one it leaves out answers as a missing document, noted for none."""
    from fastapi import HTTPException

    from server.knowledge.api.models_knowledge import KnowledgeUpdateMetadataInput
    from server.knowledge.app import writes

    document = SimpleNamespace(
        org=ORG,
        namespace=TARGET,
        source_uri="notes/a.md",
        doc_id="d-1",
        content_sha256="h3",
        input_namespaces=[],
        label_set_id=0,
        reach_removed=[REMOVAL],
    )

    async def get_one(org: str, namespace: str, *_: Any, **__: Any) -> Any:
        return document if namespace == TARGET else None

    def stop(*_: Any) -> None:
        raise _Stop

    monkeypatch.setattr(writes.documents_repo, "get_one", get_one)
    monkeypatch.setattr(writes, "_refuse_ingested_reindex", stop)
    if not admitted:
        _scope(monkeypatch, HIDES_REMOVAL)
    body = KnowledgeUpdateMetadataInput(org=ORG, namespace=TARGET, source_uri="notes/a.md")
    with pytest.raises(_Stop if admitted else HTTPException):
        await writes._update_metadata(body)
    noted = {
        (ORG, TARGET, "notes/a.md"): [REMOVED],
        (ORG, TARGET, "d-1"): [REMOVED],
        (ORG, TARGET, "h3"): [REMOVED],
    }
    assert bag.row_labels == (noted if admitted else {})


class _OneTarget:
    """A ClickHouse client whose one row is the version a redact names."""

    def __init__(self) -> None:
        self.sql = ""

    async def query_one(self, sql: str, params: Any = None, **_: Any) -> dict[str, Any]:
        self.sql = sql
        return {
            "org": ORG,
            "memory_id": MEMORY_ID,
            "namespace": TARGET,
            "agent": "a",
            "user_id": "-",
            "session_id": "-",
            "memory_key": "plan",
            "version": 2,
            "content_sha256": "h1",
            "tags": [],
            "redacted_at": None,
            "expires_at": None,
            "source_trace": "",
            "memory_type": "semantic",
            "input_namespaces": [],
            "label_set_id": 0,
            "reach_removed": [REMOVAL],
        }


@pytest.mark.parametrize("admitted", [True, False], ids=["admitted", "left_out"])
async def test_a_redact_notes_the_version_it_scrubs_when_its_scope_admits_it(
    bag: request_work.RequestWork, monkeypatch: pytest.MonkeyPatch, admitted: bool
) -> None:
    """Fails when `memory.redact`, whose scrub writes no version row, leaves the version it
    read with no label condition (`find_history_target`) unnoted: its audit rows, filed
    under the row's namespace, then name the memory id to every reader there. The version
    is noted once the caller may redact it, when the scope admits it, and noted for none
    when the scope leaves it out, whose call answers as for a missing version whatever
    stops it at its gate."""
    from server.auth import authz
    from server.memory.api.models_crud import MemoryRedactInput, MemoryRedactOutput
    from server.memory.app import curation
    from server.memory.store import history

    client = _OneTarget()

    async def may(*_: Any, **__: Any) -> bool:
        return True

    async def stop(*_: Any, **__: Any) -> None:
        raise _Stop

    monkeypatch.setattr(history, "_default_client", lambda: client)
    monkeypatch.setattr(authz, "row_in_scope", may)
    monkeypatch.setattr(curation, "gate_row", stop)
    if not admitted:
        _scope(monkeypatch, HIDES_REMOVAL)
    body = MemoryRedactInput(org=ORG, memory_id=MEMORY_ID, version=2)
    if admitted:
        with pytest.raises(_Stop):
            await curation.handle_memory_redact(body)
    else:
        assert await curation.handle_memory_redact(body) == MemoryRedactOutput(redacted=False)
    assert "label_set_id" in client.sql and "reach_removed" in client.sql
    noted = {
        (ORG, TARGET, "plan"): [REMOVED],
        (ORG, TARGET, MEMORY_ID): [REMOVED],
        (ORG, TARGET, "h1"): [REMOVED],
    }
    assert bag.row_labels == (noted if admitted else {})


async def test_under_postgres_the_version_a_redact_names_carries_its_label_columns(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The journal's revision is read with the label columns its row holds, so the
    redact's note judges it as ClickHouse's version is judged."""
    from server.core import pg
    from server.memory.store import history

    seen: list[str] = []

    async def fetchrow(sql: str, *_: Any) -> dict[str, Any]:
        seen.append(sql)
        return {
            "org": ORG,
            "memory_id": MEMORY_ID,
            "namespace": SHADOW,
            "memory_key": "plan",
            "version": 2,
            "input_namespaces": ["r1#0"],
            "label_set_id": READ_SET,
            "reach_removed": [],
        }

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "unstorable", lambda _org: False)
    monkeypatch.setattr(pg, "fetchrow", fetchrow)
    target = await history.find_history_target(ORG, MEMORY_ID, 2)
    assert target is not None
    assert (target.input_namespaces, target.label_set_id, target.reach_removed) == (
        ("r1#0",),
        READ_SET,
        (),
    )
    assert "label_set_id" in seen[0] and "input_namespaces" in seen[0]
