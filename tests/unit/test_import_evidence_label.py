"""memory.import_evidence labels the chunks it stores from what the caller's runs read, as
an ingest write's implicit `labels: []` is labelled (`labels.Declared.implicit_empty`): a
label that names a namespace or a person stores them in the target's derived shadow under
its set id, a removal rides them in the target, and a run that read nothing stores them in
the target unlabelled. Text per-item reads attribute, a person entry the import's user does
not name and label state that cannot be read refuse the call before anything is written.
The run's record is faked (`test_label_for_write.world`); the label is computed for real.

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

from server.core import label_scope
from server.core.errors import DerivationPendingError, DerivedFromMirrorError, ValidationError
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
from server.operations.registry import OPERATIONS_BY_NAME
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
    write does: it is stored as before, with no label state written, and never refused
    `derivation_required`."""
    out = await evidence_transfer.handle_memory_import_evidence(_import())
    assert _stored(bound) == _row(NS, 0, [])
    assert bound.recorded == [] and out.chunks_written == 1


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
