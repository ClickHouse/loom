"""memory.import_evidence labels the chunks it stores from what the caller's runs read, as
an ingest write's implicit `labels: []` is labelled (`labels.Declared.implicit_empty`): a
label that names a namespace or a person stores them in the target's derived shadow under
its set id, a removal rides them in the target, and a run that read nothing stores them in
the target unlabelled. Text per-item reads attribute, a person entry the import's user does
not name and label state that cannot be read refuse the call before anything is written.
A label that names a namespace waits for every live build, as does one that would store a
chunk with no user in the shadow, and one wider than the setting allows is refused, with
nothing written either way. A labelled import marks its request as
one that touched a labelled row, its audit row names the chunks' label and a stored write is
counted by what its label rests on. The run's record is faked (`test_label_for_write.world`);
the label is computed for real.

A defect this fails on: a bot exports the chunks of a restricted namespace and imports them,
in the same run, into a namespace whose every reader is then served them.
"""

from __future__ import annotations

import hashlib
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

import pytest

from server.core import instances, label_scope, request_work
from server.core.errors import (
    DerivationPendingError,
    DerivedFromMirrorError,
    LabelTooWideError,
    OverloadedError,
    ValidationError,
)
from server.core.naming import shadow_of
from server.memory.api.models_evidence_transfer import (
    EvidenceChunk,
    EvidenceDigest,
    MemoryImportEvidenceInput,
)
from server.memory.app import evidence_transfer, labels
from server.memory.app.chunk_links import SOURCES_TABLE
from server.memory.domain import labels as rules
from server.memory.domain.labels import LabelSet
from server.observability import metrics
from server.operations.registry import OPERATIONS_BY_NAME
from server.settings import settings
from tests.unit.evidence_import_world import VECTOR, ImportCH
from tests.unit.evidence_import_world import wired as wired  # the fixture
from tests.unit.test_label_for_write import BOT, World, _reads
from tests.unit.test_label_for_write import world as world  # the fixture

ORG = "acme"
NS = "ns"
TEXT = "the vault opens at the north door"
# The bot's token run, under no delegator and no audience (`rules.token_run_key`).
TOKEN_RUN = "tok:jti-x::"
# The label computation the import world replaces with a caller that read nothing.
CHUNK_LABEL = evidence_transfer._chunk_label


@dataclass
class Bound:
    """The request the import runs in: the bot's audience, the label state it stored (each
    label with the chunks stored before it) and the per-item check's texts."""

    ch: ImportCH
    audience: str = ""
    recorded: list[tuple[str, LabelSet, int]] = field(default_factory=list)
    items_text: list[str] = field(default_factory=list)

    def chunks(self) -> list[dict[str, Any]]:
        return self.ch.inserts.get("loom.memory_chunks", [])


@pytest.fixture
def bound(
    world: World, wired: tuple[ImportCH, list[str]], monkeypatch: pytest.MonkeyPatch
) -> Iterator[Bound]:
    """The import of the bot `BOT`, its label computed from `world`'s records, with the
    label state it stores and its per-item check kept."""
    b = Bound(wired[0])

    def current(cls: Any, /, org: str, target: str, op: str, **kw: Any) -> labels.WriteContext:
        return labels.WriteContext(
            org, target, OPERATIONS_BY_NAME[op], None, BOT, b.audience, user_id=kw["user_id"]
        )

    async def record_write(org: str, target: str, label: LabelSet, *, actor: str) -> None:
        b.recorded.append((target, label, len(b.chunks())))

    async def refuse_drawn_from_items(ctx: labels.WriteContext, text: str = "") -> None:
        assert ctx.op.name == "memory.import_evidence"
        b.items_text.append(text)

    monkeypatch.setattr(evidence_transfer, "_chunk_label", CHUNK_LABEL)
    monkeypatch.setattr(labels.WriteContext, "current", classmethod(current))
    monkeypatch.setattr(labels, "record_write", record_write)
    monkeypatch.setattr(labels, "refuse_drawn_from_items", refuse_drawn_from_items)
    yield b


def _import(user_id: str = "-", **more: Any) -> MemoryImportEvidenceInput:
    chunk = EvidenceChunk(
        session_id="s1", chunk_index=0, content=TEXT, memory_keys=["vault_door"], **more
    )
    return MemoryImportEvidenceInput(
        org=ORG, namespace=NS, agent="a", user_id=user_id, chunks=[chunk]
    )


def _row(namespace: str, label_set_id: int, removed: list[str], user: str = "-") -> dict[str, Any]:
    """The chunk row `_import` stores, but for its time."""
    return {
        "org": ORG,
        "namespace": namespace,
        "agent": "a",
        "user_id": user,
        "import_user_id": "" if user == "-" else user,
        "session_id": "s1",
        "chunk_index": 0,
        "content_sha256": hashlib.sha256(TEXT.encode()).hexdigest(),
        "content": TEXT,
        "embedding": VECTOR,
        "embedding_model": "fake-embed",
        "embedding_dim": len(VECTOR),
        "parent_memory_key": "vault_door",
        "line_start": 0,
        "line_end": 0,
        "source_url": "okf:import",
        "source_class": "imported",
        "tombstoned_at": None,
        "label_set_id": label_set_id,
        "reach_removed": removed,
    }


def _stored(b: Bound) -> dict[str, Any]:
    [row] = b.chunks()
    assert isinstance(row.pop("created_at"), datetime)
    return row


async def test_chunks_a_run_read_from_a_restricted_namespace_are_stored_in_the_shadow(
    bound: Bound, world: World
) -> None:
    """Fails when the chunks land in the target with no label: every reader of the target
    would be served text only the readers of `vault` may read."""
    world.records[TOKEN_RUN] = _reads("vault")
    out = await evidence_transfer.handle_memory_import_evidence(_import())
    set_id = label_scope.label_identity(("vault#0",), 0)
    assert _stored(bound) == _row(shadow_of(NS), set_id, [])
    # The label set is stored before the chunk that names it.
    [(target, label, before)] = bound.recorded
    assert (target, label.entries, label.label_set_id, before) == (NS, ("vault#0",), set_id, 0)
    assert bound.items_text == [evidence_transfer.IMPORT_FROM_ITEMS_TEXT]
    [link] = bound.ch.inserts[SOURCES_TABLE]
    assert (link["namespace"], link["memory_key"]) == (shadow_of(NS), "vault_door")
    assert (out.chunks_written, out.links_written) == (1, 1)


async def test_a_run_that_read_nothing_stores_the_chunks_in_the_target_unlabelled(
    bound: Bound,
) -> None:
    """A bot's import that read nothing declares content from outside Loom, as an ingest
    write does: it is stored in the target with no label columns and no label state
    written, and never refused `derivation_required`."""
    out = await evidence_transfer.handle_memory_import_evidence(_import())
    assert _stored(bound) == _row(NS, 0, [])
    # `record_write` stores nothing for a label with no entry and no removal.
    [(target, label, _)] = bound.recorded
    assert (target, label.entries, label.reach_removed, label.declaration) == (
        NS,
        (),
        (),
        "implicit",
    )
    assert out.chunks_written == 1


async def test_a_removal_rides_the_chunks_in_the_target(bound: Bound, world: World) -> None:
    """A namespace every reader of the target reads anyway leaves its removal on the chunk,
    stored in the target's summary first, so a reader the removal leaves out is not served
    it."""
    world.records[TOKEN_RUN] = _reads("handbook")
    world.everyone = {"handbook"}
    await evidence_transfer.handle_memory_import_evidence(_import())
    assert _stored(bound) == _row(NS, 0, ["handbook#0:everyone"])
    [(target, label, before)] = bound.recorded
    assert (target, label.reach_removed, before) == (NS, ("handbook#0:everyone",), 0)


async def test_a_bot_reading_for_one_person_files_the_chunks_under_that_person(
    bound: Bound,
) -> None:
    """A read for the audience `user:ada` answers Ada alone: the chunks carry her entry in
    the bot's form and are stored as hers, in the shadow; an import that names another user
    is refused before anything is written."""
    bound.audience = "user:ada"
    assert BOT is not None
    entry = rules.person_entry("user:ada", BOT.family)
    await evidence_transfer.handle_memory_import_evidence(_import())
    set_id = label_scope.label_identity((entry,), 0)
    assert _stored(bound) == _row(shadow_of(NS), set_id, [], user="ada")
    bound.ch.inserts.clear()
    with pytest.raises(ValidationError) as refused:
        await evidence_transfer.handle_memory_import_evidence(_import(user_id="bob"))
    assert refused.value.extra["reason"] == "person_entry_user"
    assert bound.ch.inserts == {}


async def test_text_per_item_reads_attribute_is_refused_with_nothing_written(
    bound: Bound, wired: tuple[ImportCH, list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """An imported chunk is served to every reader its label admits, never through an
    item's access list: chunks drawn from per-item reads are refused, as a decision's text
    is, before the blacklist or the embedder sees them."""

    async def refuse(ctx: labels.WriteContext, text: str = "") -> None:
        raise DerivedFromMirrorError(text, namespaces=())

    monkeypatch.setattr(labels, "refuse_drawn_from_items", refuse)
    with pytest.raises(DerivedFromMirrorError) as refused:
        await evidence_transfer.handle_memory_import_evidence(_import())
    assert refused.value.message == evidence_transfer.IMPORT_FROM_ITEMS_TEXT
    assert bound.ch.inserts == {} and wired[1] == []


async def test_unreadable_label_state_refuses_the_call_with_nothing_written(
    bound: Bound, world: World
) -> None:
    world.records[TOKEN_RUN] = _reads("vault")
    world.fail_state = True
    with pytest.raises(DerivationPendingError):
        await evidence_transfer.handle_memory_import_evidence(_import())
    assert bound.ch.inserts == {} and bound.recorded == []


async def test_a_label_naming_a_namespace_waits_for_every_build_with_nothing_written(
    bound: Bound, world: World
) -> None:
    """Fails when a labelled chunk, or its label set, is stored while a live build does not
    store labels: that build would serve the shadow's rows as it reads them."""
    world.records[TOKEN_RUN] = _reads("vault")
    world.labels_ready = False
    with pytest.raises(OverloadedError) as refused:
        await evidence_transfer.handle_memory_import_evidence(_import())
    assert refused.value.extra["reason"] == "rollout_incomplete"
    assert bound.ch.inserts == {} and bound.recorded == []


@pytest.fixture
def before_import_gate(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """A live replica runs a build below `label_scope.IMPORT_CHUNKS_MIGRATION`; every other
    gate is passed. Returns the gates asked."""
    asked: list[int] = []

    async def fleet_at_cached(migration: int) -> bool:
        asked.append(migration)
        return migration != label_scope.IMPORT_CHUNKS_MIGRATION

    monkeypatch.setattr(instances, "fleet_at_cached", fleet_at_cached)
    return asked


@pytest.mark.parametrize("read", ["vault", "handbook"], ids=["shadow", "removal"])
async def test_a_labelled_chunk_with_no_user_waits_for_every_replica_to_run_the_gate(
    bound: Bound,
    world: World,
    wired: tuple[ImportCH, list[str]],
    before_import_gate: list[int],
    read: str,
) -> None:
    """Fails when an import stores a chunk with no user under a label while an older
    replica serves. In the shadow, that replica's user erasure matches such a chunk under
    the shadow's name alone, so it would leave one whose parent row lies in the target and
    pass its census. In the target with a removal, it names a chunk with no user by every
    link at its position, so the chunk the removal hides from a reader would name and hold
    the one that reader is served. The call is refused before the blacklist, the label
    state or the embedder sees anything."""
    world.records[TOKEN_RUN] = _reads(read)
    world.everyone = {"handbook"}
    with pytest.raises(OverloadedError) as refused:
        await evidence_transfer.handle_memory_import_evidence(_import())
    assert refused.value.extra == {
        "reason": "rollout_incomplete",
        "retryable": True,
        "retry_after_s": 30,
    }
    assert bound.ch.inserts == {} and bound.recorded == [] and wired[1] == []
    assert label_scope.IMPORT_CHUNKS_MIGRATION in before_import_gate


async def test_a_chunk_bound_to_a_user_or_stored_unlabelled_does_not_wait_for_the_gate(
    bound: Bound, world: World, before_import_gate: list[int]
) -> None:
    """Every build's user erasure matches a chunk bound to its user, and one stored in the
    target under the target's name; every build names a bound chunk by its own links, and
    an unlabelled one is a row of the target for every reader of it. Neither waits for the
    import gate."""
    await evidence_transfer.handle_memory_import_evidence(_import())
    assert _stored(bound) == _row(NS, 0, [])
    bound.ch.inserts.clear()
    world.records[TOKEN_RUN] = _reads("vault")
    await evidence_transfer.handle_memory_import_evidence(_import(user_id="u1"))
    set_id = label_scope.label_identity(("vault#0",), 0)
    assert _stored(bound) == _row(shadow_of(NS), set_id, [], user="u1")
    assert label_scope.IMPORT_CHUNKS_MIGRATION not in before_import_gate


async def test_a_call_mixing_a_bound_chunk_and_one_with_no_user_is_refused_whole(
    bound: Bound, world: World, before_import_gate: list[int]
) -> None:
    """Fails when the gate refuses only the chunk with no user, or stores the bound one: a
    refusal before anything is stored covers the whole call."""
    world.records[TOKEN_RUN] = _reads("vault")
    chunks = [
        EvidenceChunk(session_id="s1", chunk_index=0, content=TEXT, user_id="u1"),
        EvidenceChunk(session_id="s1", chunk_index=1, content=TEXT, user_id="-"),
    ]
    body = MemoryImportEvidenceInput(org=ORG, namespace=NS, agent="a", chunks=chunks)
    with pytest.raises(OverloadedError) as refused:
        await evidence_transfer.handle_memory_import_evidence(body)
    assert refused.value.extra["reason"] == "rollout_incomplete"
    assert bound.ch.inserts == {} and bound.recorded == []


async def test_a_label_wider_than_the_setting_refuses_the_call_with_nothing_written(
    bound: Bound, world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "write_label_max_namespaces", 1)
    world.records[TOKEN_RUN] = _reads("vault", "attic")
    with pytest.raises(LabelTooWideError) as refused:
        await evidence_transfer.handle_memory_import_evidence(_import())
    assert (refused.value.extra["cause"], refused.value.extra["limit"]) == ("width", 1)
    assert bound.ch.inserts == {} and bound.recorded == []


async def test_a_labelled_import_marks_its_request_as_one_that_touched_a_labelled_row(
    bound: Bound, world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a labelled chunk is not noted before it is sent: the request's ledger row
    would keep its payload (`request_work.touched_labelled`), and so would that of a send
    that failed after its chunk may have landed. A chunk stored unlabelled is not noted."""
    with request_work.bind(request_work.RequestWork()):
        await evidence_transfer.handle_memory_import_evidence(_import())
        assert request_work.touched_labelled() is False
    world.records[TOKEN_RUN] = _reads("vault")
    with request_work.bind(request_work.RequestWork()):
        await evidence_transfer.handle_memory_import_evidence(_import())
        assert request_work.touched_labelled() is True
    sent = bound.ch.insert

    async def reset(table: str, rows: list[dict[str, Any]], **kw: Any) -> None:
        await sent(table, rows, **kw)
        if table == "loom.memory_chunks":
            raise ConnectionError("connection reset")

    monkeypatch.setattr(bound.ch, "insert", reset)
    with request_work.bind(request_work.RequestWork()):
        with pytest.raises(ConnectionError):
            await evidence_transfer.handle_memory_import_evidence(_import())
        assert request_work.touched_labelled() is True


async def test_the_audit_row_names_the_chunks_label_and_a_stored_write_is_counted(
    bound: Bound, world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the import's audit row does not say what the chunks' label rests on, as
    a labelled write's does (`labels.audit_fields`), or when a stored import declared as
    content from outside Loom is not counted, or one that stores no chunk is."""
    counted: list[tuple[str, str]] = []
    monkeypatch.setattr(
        metrics,
        "count_write_label_declared_empty",
        lambda op, declaration: counted.append((op, declaration)),
    )
    op = OPERATIONS_BY_NAME["memory.import_evidence"]
    assert op.audit_subject is evidence_transfer.import_audit_subject
    sent = _import()
    out = await evidence_transfer.handle_memory_import_evidence(sent)
    subject = evidence_transfer.import_audit_subject(sent, out)
    assert {k: subject[k] for k in ("writer_rule", "label_checked", "declaration")} == {
        "writer_rule": "bot",
        "label_checked": True,
        "declaration": "implicit",
    }
    # The input as its subject shapes it: the chunks keep their length alone, never a text.
    assert (subject["namespace"], list(subject["chunks"])) == (NS, ["chars"])
    assert counted == [("memory.import_evidence", "implicit")]

    world.records[TOKEN_RUN] = _reads("vault")
    sent = _import()
    out = await evidence_transfer.handle_memory_import_evidence(sent)
    subject = evidence_transfer.import_audit_subject(sent, out)
    assert (subject["writer_rule"], subject["declaration"]) == ("bot", "")
    # A label that rests on a read is not declared empty.
    assert counted == [("memory.import_evidence", "implicit")]

    digests_alone = MemoryImportEvidenceInput(org=ORG, namespace=NS, agent="a")
    out = await evidence_transfer.handle_memory_import_evidence(digests_alone)
    assert "writer_rule" not in evidence_transfer.import_audit_subject(digests_alone, out)


async def test_a_call_of_digests_alone_reads_no_label(bound: Bound, world: World) -> None:
    """A digest is served only to a reader of every row it repeats, so it takes no label:
    a call that stores no chunk computes none, and an unreadable label state refuses
    nothing."""
    world.fail_state = True
    world.records[TOKEN_RUN] = _reads("vault")
    out = await evidence_transfer.handle_memory_import_evidence(
        MemoryImportEvidenceInput(
            org=ORG,
            namespace=NS,
            agent="a",
            digests=[
                EvidenceDigest(
                    session_id="s1",
                    summary_text="a parade happened",
                    key_facts=["a parade happened"],
                    derived_from=["source:s1"],
                )
            ],
        )
    )
    assert out.digests_written == 1 and bound.items_text == [] and world.state_reads == []
