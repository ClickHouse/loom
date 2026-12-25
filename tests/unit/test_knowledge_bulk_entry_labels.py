"""Each entry of `knowledge.bulk_add` labelled on its own (`writes.handle_knowledge_bulk_add_op`):
an entry its label refuses is answered `refused` with the code, reason and message it
would answer alone, a plain entry goes to the batch path, and a labelled one is written
alone as knowledge.upsert writes it, in the target's derived shadow, with one audit row,
up to the call's bound; every outcome keeps its entry's place and carries its label."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from fastapi import HTTPException
from loom._not_applied import check_applied
from pydantic import ValidationError as InvalidBody
from pydantic import field_validator

from server.core.errors import BackendUnavailableError, LabelTooWideError
from server.knowledge.api.models_knowledge import (
    KnowledgeBulkAddInput,
    KnowledgeBulkAddOutput,
    KnowledgeUpsertInput,
    KnowledgeUpsertOutput,
    _KnowledgeBulkEntryOutcome,
    _KnowledgeBulkEntryResult,
)
from server.knowledge.app import writes
from server.memory.app import labels as write_labels
from server.memory.domain.labels import LabelSet

PLAIN = LabelSet((), (), "bot", "service_account")
R1 = LabelSet(("r1#0",), (), "bot", "service_account")


class Calls:
    def __init__(self) -> None:
        self.batched: list[list[str]] = []
        self.alone: list[tuple[str, str]] = []
        self.audited: list[dict[str, Any]] = []
        self.raises: dict[str, Exception] = {}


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
        if body.source_uri in c.raises:
            raise c.raises[body.source_uri]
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

    async def served(*_: Any, **__: Any) -> dict[str, Any]:
        return {}

    async def emit(**row: Any) -> None:
        c.audited.append(row)

    monkeypatch.setattr(writes.write_labels, "label_for_write", label_for_write)
    monkeypatch.setattr(writes.write_labels, "record_write", nothing)
    monkeypatch.setattr(writes.write_labels, "person_user", nothing)
    monkeypatch.setattr(
        writes.write_labels.WriteContext, "current", classmethod(lambda cls, *a, **kw: None)
    )
    monkeypatch.setattr(writes.source_claims, "served_documents", served)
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
    assert (refused.code, refused.reason, refused.refused_action, refused.message) == (
        "VALIDATION_FAILED",
        "label_too_wide",
        "bulk_add",
        "too wide",
    )
    # Two entries sent `labels`; the refused one's was not applied.
    assert out.labels_applied == 1
    assert [w.source_uri for w in out.written] == ["plain.md", "labelled.md"]
    assert calls.batched == [["plain.md"]]
    assert calls.alone == [("c~derived", "labelled.md")]
    ((row),) = calls.audited
    assert (row["event_type"], row["namespace"], row["subject"]["source_uri"]) == (
        "knowledge.bulk_add",
        "c",
        "labelled.md",
    )


def _entries(*uris: str, **fields: Any) -> list[dict[str, Any]]:
    return [{"source_uri": u, "content": "# Doc\n\nText.\n", **fields} for u in uris]


async def test_entries_written_alone_prove_their_links(calls: Calls) -> None:
    """Fails when a call whose every entry is written alone, or refused, answers no link
    counts: the SDKs read a null count as `derived_from` not applied, for a call the
    server applied or that stored nothing."""
    cited = [{"source_uri": "src.md", "revision": 1}]
    body = {
        "org": "acme",
        "namespace": "c",
        "entries": _entries("a.md", "b.md", labels=["r1"], derived_from=cited),
    }
    out = await writes.handle_knowledge_bulk_add_op(KnowledgeBulkAddInput(**body))
    assert (out.sources_linked, out.replaces_linked) == (2, 0)
    check_applied("knowledge.bulk_add", body, out.model_dump(mode="json"))
    refused = {**body, "entries": _entries("a.md", labels=["wide"], derived_from=cited)}
    out = await writes.handle_knowledge_bulk_add_op(KnowledgeBulkAddInput(**refused))
    assert (out.written, out.sources_linked, out.replaces_linked) == ([], 0, 0)
    check_applied("knowledge.bulk_add", refused, out.model_dump(mode="json"))


class _RefusesInvalid(KnowledgeUpsertInput):
    """knowledge.upsert's body, refusing one address its bulk entry accepted."""

    @field_validator("source_uri")
    @classmethod
    def _refused_here(cls, uri: str) -> str:
        if uri == "invalid.md":
            raise ValueError("not taken by a single write")
        return uri


async def test_a_4xx_of_a_write_alone_answers_its_entry(
    calls: Calls, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a labelled entry its own write refuses, or whose body the single write
    rejects, fails the call or answers without the code and the message that names what
    to fix, or when a 5xx, or a model the write itself fails to build, is answered on the
    entry."""
    with pytest.raises(InvalidBody) as unbuilt:
        KnowledgeUpsertOutput.model_validate({})
    calls.raises = {
        "locked.md": HTTPException(status_code=423, detail={"code": "LOCKED", "message": "no"}),
        "down.md": BackendUnavailableError("down"),
        "bug.md": unbuilt.value,
    }
    monkeypatch.setattr(writes, "KnowledgeUpsertInput", _RefusesInvalid)
    out = await writes.handle_knowledge_bulk_add_op(
        KnowledgeBulkAddInput(
            org="acme",
            namespace="c",
            entries=_entries("plain.md") + _entries("locked.md", "invalid.md", labels=["r1"]),
        )
    )
    assert out.outcomes is not None
    _, locked, invalid = out.outcomes
    assert locked.refused is not None and invalid.refused is not None
    assert (locked.outcome, locked.refused.code, locked.refused.message) == (
        "refused",
        "LOCKED",
        "no",
    )
    assert (invalid.outcome, invalid.refused.code, invalid.refused.message) == (
        "refused",
        "VALIDATION_FAILED",
        "source_uri: Value error, not taken by a single write",
    )
    assert invalid.input_namespaces == ["r1"]
    for uri, raised in (("down.md", BackendUnavailableError), ("bug.md", InvalidBody)):
        with pytest.raises(raised):
            await writes.handle_knowledge_bulk_add_op(
                KnowledgeBulkAddInput(
                    org="acme", namespace="c", entries=_entries(uri, labels=["r1"])
                )
            )


async def test_each_entry_to_write_alone_past_the_bound_is_refused_on_its_own(
    calls: Calls,
) -> None:
    """Fails when entries past the bound on writes alone refuse the whole call, or are
    written, or answer without the reason and the message that says to send them again."""
    uris = [f"d{i}.md" for i in range(write_labels.ALONE_MAX + 1)]
    out = await writes.handle_knowledge_bulk_add_op(
        KnowledgeBulkAddInput(
            org="acme",
            namespace="c",
            entries=_entries(*uris, labels=["r1"]) + _entries("plain.md"),
        )
    )
    assert calls.batched == [["plain.md"]]
    assert calls.alone == [("c~derived", u) for u in uris[:-1]]
    assert out.outcomes is not None
    past = out.outcomes[-2]
    assert (past.source_uri, past.outcome, past.written) == (uris[-1], "refused", False)
    assert past.refused is not None
    assert (past.refused.code, past.refused.reason, past.refused.message) == (
        "VALIDATION_FAILED",
        "labelled_entries_over_limit",
        write_labels.past_alone_max().message,
    )
    assert [w.source_uri for w in out.written] == [*uris[:-1], "plain.md"]
    assert out.labels_applied == len(uris)


async def test_entries_are_written_alone_at_once_and_answered_in_place(
    calls: Calls, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the entries written alone wait on one another, which a large labelled
    call would wait on past a client's timeout, when more than `labels.ALONE_AT_ONCE` are
    written at once, or when an entry's outcome or result follows the order the writes
    ended in rather than the request's."""
    upsert = writes.handle_knowledge_upsert
    writing, most, ended = 0, 0, []

    async def slowed(body: Any, **options: Any) -> KnowledgeUpsertOutput:
        nonlocal writing, most
        writing += 1
        most = max(most, writing)
        await asyncio.sleep(0.05 if body.source_uri == "d0.md" else 0.01)
        writing -= 1
        ended.append(body.source_uri)
        return await upsert(body, **options)

    monkeypatch.setattr(writes, "handle_knowledge_upsert", slowed)
    uris = [f"d{i}.md" for i in range(6)]
    out = await writes.handle_knowledge_bulk_add_op(
        KnowledgeBulkAddInput(org="acme", namespace="c", entries=_entries(*uris, labels=["r1"]))
    )
    assert most == write_labels.ALONE_AT_ONCE and ended[-1] == "d0.md"
    assert out.outcomes is not None
    assert [o.source_uri for o in out.outcomes] == uris
    assert [w.source_uri for w in out.written] == uris
