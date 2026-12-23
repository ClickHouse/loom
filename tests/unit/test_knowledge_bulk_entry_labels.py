"""Each entry of `knowledge.bulk_add` labelled on its own (`writes.handle_knowledge_bulk_add_op`):
an entry its label refuses is answered `refused` with the code and reason it would answer
alone, a plain entry goes to the batch path, and a labelled one is written alone as
knowledge.upsert writes it, in the target's derived shadow, with one audit row; every
outcome keeps its entry's place and carries its label."""

from __future__ import annotations

from typing import Any

import pytest

from server.core.errors import LabelTooWideError
from server.knowledge.api.models_knowledge import (
    KnowledgeBulkAddInput,
    KnowledgeBulkAddOutput,
    KnowledgeUpsertOutput,
    _KnowledgeBulkEntryOutcome,
    _KnowledgeBulkEntryResult,
)
from server.knowledge.app import writes
from server.memory.domain.labels import LabelSet

PLAIN = LabelSet((), (), "bot", "service_account")
R1 = LabelSet(("r1#0",), (), "bot", "service_account")


class Calls:
    def __init__(self) -> None:
        self.batched: list[list[str]] = []
        self.alone: list[tuple[str, str]] = []
        self.audited: list[dict[str, Any]] = []


@pytest.fixture
def calls(monkeypatch: pytest.MonkeyPatch) -> Calls:
    c = Calls()

    async def label_for_write(ctx: Any, declared: Any, *, replaced: Any = None) -> LabelSet:
        if declared.labels == ("wide",):
            raise LabelTooWideError("too wide", namespaces=("a", "b"), limit=1, cause="width")
        return R1 if declared.labels else PLAIN

    async def batch(input: KnowledgeBulkAddInput) -> KnowledgeBulkAddOutput:
        uris = [e.source_uri for e in input.entries]
        c.batched.append(uris)
        return KnowledgeBulkAddOutput(
            written=[
                _KnowledgeBulkEntryResult(source_uri=u, doc_id="d", chunks_created=1) for u in uris
            ],
            outcomes=[
                _KnowledgeBulkEntryOutcome(
                    source_uri=u, outcome="published", revision=1, written=True
                )
                for u in uris
            ],
            embedding_model="m",
            embedding_dim=3,
        )

    async def upsert(body: Any, **_: Any) -> KnowledgeUpsertOutput:
        c.alone.append((body.namespace, body.source_uri))
        return KnowledgeUpsertOutput(
            doc_id="d2",
            chunks_created=2,
            chunks_superseded=0,
            embedding_model="m",
            embedding_dim=3,
            outcome="published",
            revision=1,
            written=True,
        )

    async def nothing(*_: Any, **__: Any) -> Any:
        return None

    async def served(*_: Any) -> dict[str, Any]:
        return {}

    async def emit(**row: Any) -> None:
        c.audited.append(row)

    monkeypatch.setattr(writes.write_labels, "label_for_write", label_for_write)
    monkeypatch.setattr(writes.write_labels, "record_write", nothing)
    monkeypatch.setattr(writes.write_labels, "person_user", nothing)
    monkeypatch.setattr(
        writes.write_labels.WriteContext, "current", classmethod(lambda cls, *a: None)
    )
    monkeypatch.setattr(writes, "_served_labels", served)
    monkeypatch.setattr(writes, "handle_knowledge_bulk_add", batch)
    monkeypatch.setattr(writes, "handle_knowledge_upsert", upsert)
    monkeypatch.setattr(writes.audit, "emit", emit)
    return c


async def test_each_entry_is_answered_in_its_place_with_its_label(calls: Calls) -> None:
    entry = {"content": "# Doc\n\nText.\n"}
    out = await writes.handle_knowledge_bulk_add_op(
        KnowledgeBulkAddInput(
            org="acme",
            namespace="c",
            entries=[
                {**entry, "source_uri": "plain.md"},
                {**entry, "source_uri": "labelled.md", "labels": ["r1"]},
                {**entry, "source_uri": "wide.md", "labels": ["wide"]},
            ],
        )
    )
    assert out.outcomes is not None
    got = [(o.source_uri, o.outcome, o.label_checked, o.input_namespaces) for o in out.outcomes]
    assert got == [
        ("plain.md", "published", True, []),
        ("labelled.md", "published", True, ["r1"]),
        ("wide.md", "refused", None, []),
    ]
    refused = out.outcomes[2].refused
    assert refused is not None
    assert (refused.code, refused.reason, refused.refused_action) == (
        "VALIDATION_FAILED",
        "label_too_wide",
        "bulk_add",
    )
    assert [w.source_uri for w in out.written] == ["plain.md", "labelled.md"]
    assert calls.batched == [["plain.md"]]
    assert calls.alone == [("c~derived", "labelled.md")]
    ((row),) = calls.audited
    assert (row["event_type"], row["namespace"], row["subject"]["source_uri"]) == (
        "knowledge.bulk_add",
        "c",
        "labelled.md",
    )
