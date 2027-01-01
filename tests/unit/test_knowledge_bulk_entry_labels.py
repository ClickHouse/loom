"""Each entry of `knowledge.bulk_add` labelled on its own (`writes.handle_knowledge_bulk_add_op`):
an entry its label refuses is answered `refused` with the code, reason and message it
would answer alone, a plain entry goes to the batch path, and a labelled one is written
alone as knowledge.upsert writes it, in the target's derived shadow, with one audit row,
up to the call's bound; every outcome keeps its entry's place and carries its label."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import HTTPException
from loom._not_applied import check_applied
from pydantic import ValidationError as InvalidBody
from pydantic import field_validator

from server.core import audit_label, request_work
from server.core.errors import (
    BackendUnavailableError,
    ChecksRequiredError,
    DerivationRequiredError,
    LabelTooWideError,
)
from server.core.label_scope import LabelScope
from server.core.pg_lease import PublicationPending
from server.knowledge.api.models_knowledge import (
    DocumentChecksHeld,
    KnowledgeBulkAddInput,
    KnowledgeBulkAddOutput,
    KnowledgeUpsertInput,
    KnowledgeUpsertOutput,
    _KnowledgeBulkEntryOutcome,
    _KnowledgeBulkEntryResult,
)
from server.knowledge.app import writes
from server.knowledge.domain.document_gate import HeldDocument
from server.memory.api.models_labels import KeptIn
from server.memory.app import labels as write_labels
from server.memory.domain.labels import LabelSet, Pair, Resolved

PLAIN = LabelSet((), (), "bot", "service_account")
R1 = LabelSet(("r1#0",), (), "bot", "service_account")
KEPT = LabelSet(
    ("r1#0",),
    (),
    "person",
    "person",
    resolved=Resolved("kept", person="ana", reason="derived_from_mirror", kept_in=("c", "ana")),
)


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
        if declared.labels == ("refused",):
            raise DerivationRequiredError("no derivation", mcp_message="send labels")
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

    async def no_pair(*_: Any, **__: Any) -> Pair[Any]:
        return Pair(served=None, hidden=(), live=())

    async def plain(org: str, targets: Any) -> LabelScope:
        return LabelScope(targets=tuple(targets))  # leaves out no row

    async def emit(**row: Any) -> None:
        c.audited.append(row)

    monkeypatch.setattr(writes.write_labels, "label_for_write", label_for_write)
    monkeypatch.setattr(writes.write_labels, "record_write", nothing)
    monkeypatch.setattr(writes.write_labels, "person_user", nothing)
    monkeypatch.setattr(
        writes.write_labels.WriteContext,
        "current",
        classmethod(
            lambda cls, *a, **kw: SimpleNamespace(op=SimpleNamespace(name="knowledge.bulk_add"))
        ),
    )
    monkeypatch.setattr(writes.source_claims, "served_documents", served)
    monkeypatch.setattr(writes.source_claims, "document_pair", no_pair)
    monkeypatch.setattr(writes.label_scope, "scope", plain)
    monkeypatch.setattr(writes, "handle_knowledge_bulk_add", batch)
    monkeypatch.setattr(writes, "handle_knowledge_upsert", upsert)
    monkeypatch.setattr(writes.audit, "emit", emit)
    monkeypatch.setattr(writes.audit, "emit_unawaited", emit)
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
    # The batch's one row, then the row of the entry written alone: each names the writer
    # rule `loom doctor --rollback-to` reads.
    batch, alone = calls.audited
    assert (batch["event_type"], batch["namespace"], batch["subject"]) == (
        "knowledge.bulk_add",
        "c",
        {
            "count": 1,
            "source_uris": ["plain.md"],
            "revisions": [1],
            "writer_rule": "bot",
            "writer_kind": "service_account",
            # No row the request noted at its address carries a label: none is stored.
            audit_label.FIELD: [],
        },
    )
    assert (alone["event_type"], alone["namespace"], alone["subject"]["source_uri"]) == (
        "knowledge.bulk_add",
        "c",
        "labelled.md",
    )
    assert alone["subject"]["writer_rule"] == "bot"


def _entries(*uris: str, **fields: Any) -> list[dict[str, Any]]:
    return [{"source_uri": u, "content": "# Doc\n\nText.\n", **fields} for u in uris]


async def test_the_batchs_audit_row_takes_the_labels_noted_at_every_address_it_stored(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the batch's audit row takes the labels the request noted only at the
    addresses it names: it names the first `labels.AUDITED_ENTRIES` stored documents and
    counts them all, so a labelled row noted at an address past them would be counted to
    every reader of the namespace, a reader its label hides included."""
    emitted: list[dict[str, Any]] = []

    async def emit(**row: Any) -> None:
        emitted.append(row["subject"])

    monkeypatch.setattr(writes.audit, "emit", emit)
    named = write_labels.AUDITED_ENTRIES
    uris = [f"doc-{i}.md" for i in range(named + 50)]
    removed = {"input_namespaces": [], "label_set_id": 0, "reach_removed": ["fin#0:default"]}
    batch = KnowledgeBulkAddInput(org="acme", namespace="c", entries=_entries(*uris))
    out = KnowledgeBulkAddOutput(
        written=[],
        outcomes=[
            _KnowledgeBulkEntryOutcome(source_uri=u, outcome="published", revision=1, written=True)
            for u in uris
        ],
        embedding_model="m",
        embedding_dim=3,
    )
    with request_work.bind(request_work.RequestWork()):
        for uri in uris[named:]:
            audit_label.note({"org": "acme", "namespace": "c", "source_uri": uri, **removed})
        await writes._audit_batch(batch, out, [PLAIN] * len(uris))
        (subject,) = emitted
        stored = audit_label.stored_subject("acme", "c", subject)
    assert (stored["count"], len(stored["source_uris"])) == (named + 50, named)
    assert stored.get(audit_label.FIELD) == [{"namespace": "c", **removed}]


async def test_an_entry_held_as_a_draft_answers_how_it_is_kept(
    calls: Calls, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an entry kept for its person that review holds as a draft answers no
    `withheld`, as knowledge.upsert answers it for a draft: the draft has no `written` row,
    so its outcome is the one row that can say so. A written entry answers it on its
    `written` row alone."""

    async def kept(*_: Any, **__: Any) -> LabelSet:
        return KEPT

    async def upsert(body: Any, **_: Any) -> KnowledgeUpsertOutput:
        drafted = body.source_uri == "drafted.md"
        return KnowledgeUpsertOutput(
            doc_id="" if drafted else "d2",
            chunks_created=0 if drafted else 2,
            chunks_superseded=0,
            embedding_model="m",
            embedding_dim=3,
            outcome="draft" if drafted else "published",
            revision=0 if drafted else 1,
            written=not drafted,
            draft_id="dr1" if drafted else "",
        )

    monkeypatch.setattr(writes.write_labels, "label_for_write", kept)
    monkeypatch.setattr(writes, "handle_knowledge_upsert", upsert)
    out = await writes.handle_knowledge_bulk_add_op(
        KnowledgeBulkAddInput(
            org="acme", namespace="c", entries=_entries("drafted.md", "written.md", labels=["r1"])
        )
    )
    assert out.outcomes is not None
    drafted, written = out.outcomes
    assert drafted.withheld is not None
    assert (drafted.outcome, drafted.withheld.reason, drafted.withheld.kept_in) == (
        "draft",
        "derived_from_mirror",
        KeptIn(namespace="c", user_id="ana"),
    )
    assert written.withheld is None
    [row] = out.written
    assert row.source_uri == "written.md"
    assert row.withheld == drafted.withheld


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
        "claimed.md": HTTPException(status_code=409, detail="the address is being written"),
        "down.md": BackendUnavailableError("down"),
        "bug.md": unbuilt.value,
    }
    monkeypatch.setattr(writes, "KnowledgeUpsertInput", _RefusesInvalid)
    alone = _entries("locked.md", "claimed.md", "invalid.md", labels=["r1"])
    out = await writes.handle_knowledge_bulk_add_op(
        KnowledgeBulkAddInput(org="acme", namespace="c", entries=_entries("plain.md") + alone)
    )
    assert out.outcomes is not None
    _, locked, claimed, invalid = out.outcomes
    assert locked.refused is not None and claimed.refused is not None
    assert invalid.refused is not None
    assert (locked.outcome, locked.refused.code, locked.refused.message) == (
        "refused",
        "LOCKED",
        "no",
    )
    # A refusal whose detail is text keeps it as its message, coded by its status.
    assert (claimed.refused.code, claimed.refused.message) == (
        "409",
        "the address is being written",
    )
    assert (invalid.outcome, invalid.refused.code, invalid.refused.message) == (
        "refused",
        "VALIDATION_FAILED",
        "source_uri: Value error, not taken by a single write",
    )
    # A refused entry stored no document, so it names no namespace of its label.
    assert invalid.input_namespaces == []
    for uri, raised in (("down.md", BackendUnavailableError), ("bug.md", InvalidBody)):
        with pytest.raises(raised):
            await writes.handle_knowledge_bulk_add_op(
                KnowledgeBulkAddInput(
                    org="acme", namespace="c", entries=_entries(uri, labels=["r1"])
                )
            )


def _call(*entries: list[dict[str, Any]]) -> KnowledgeBulkAddInput:
    return KnowledgeBulkAddInput(
        org="acme", namespace="c", entries=[e for es in entries for e in es]
    )


@pytest.mark.parametrize("pending", ["batch", "alone", "batch, result not known"])
async def test_a_write_not_yet_published_stops_no_other_entry(
    calls: Calls, monkeypatch: pytest.MonkeyPatch, pending: str
) -> None:
    """Fails when a batch, or an entry written alone, that is committed but not yet published
    leaves the other entries unwritten or the batch without its audit row: the caller is told
    not to repeat the call. The refusal names what was refused, by code alone."""
    batch = writes.handle_knowledge_bulk_add

    async def unpublished(input: KnowledgeBulkAddInput) -> KnowledgeBulkAddOutput:
        refusal = PublicationPending()
        answer = await batch(input)
        refusal.answer = None if "not known" in pending else answer
        raise refusal

    if pending == "alone":
        calls.raises["first.md"] = PublicationPending()
    else:
        monkeypatch.setattr(writes, "handle_knowledge_bulk_add", unpublished)
    calls.raises["locked.md"] = HTTPException(
        status_code=423,
        detail={"code": "LOCKED", "message": "locked by ana", "reason": "ana"},
    )
    with pytest.raises(PublicationPending) as told:
        await writes.handle_knowledge_bulk_add_op(
            _call(
                _entries("plain.md"),
                _entries("wide.md", labels=["wide"]),
                _entries("first.md", "locked.md", "last.md", labels=["r1"]),
            )
        )
    assert calls.batched == [["plain.md"]]
    assert sorted(u for _, u in calls.alone) == ["first.md", "last.md", "locked.md"]
    audited = [r["subject"]["source_uris"] for r in calls.audited if "source_uris" in r["subject"]]
    assert audited == ([] if "not known" in pending else [["plain.md"]])
    detail = told.value.to_detail()
    assert detail.get("refused_entries") == (
        None
        if "not known" in pending
        else [
            {"index": 1, "key": "wide.md", "reason": "label_too_wide"},
            {"index": 3, "key": "locked.md", "reason": "LOCKED"},
        ]
    )
    assert "ana" not in str(detail)


async def test_an_entry_that_failed_is_raised_before_a_pending_one(
    calls: Calls, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the call answers that it is committed while an entry of it is not stored:
    the refusal forbids the retry that stores it."""
    calls.raises = {"first.md": PublicationPending(), "down.md": BackendUnavailableError("down")}
    with pytest.raises(BackendUnavailableError, match="down"):
        await writes.handle_knowledge_bulk_add_op(
            _call(_entries("first.md", "down.md", labels=["r1"]))
        )


@pytest.mark.parametrize(("transport", "said"), [("mcp", "send labels"), ("http", "no derivation")])
async def test_a_refused_entry_names_only_mcp_fields_over_mcp(
    calls: Calls, monkeypatch: pytest.MonkeyPatch, transport: str, said: str
) -> None:
    """Fails when an entry refused for its label, or for its write alone, tells an MCP
    client to send a field MCP does not list, as the refusal's HTTP text does."""
    monkeypatch.setattr(write_labels, "call_transport", lambda: transport)
    calls.raises = {"alone.md": DerivationRequiredError("no derivation", mcp_message="send labels")}
    entries = _entries("label.md", labels=["refused"]) + _entries("alone.md", labels=["r1"])
    out = await writes.handle_knowledge_bulk_add_op(
        KnowledgeBulkAddInput(org="acme", namespace="c", entries=entries)
    )
    assert out.outcomes is not None
    assert [(o.refused.reason, o.refused.message) for o in out.outcomes if o.refused] == [
        ("derivation_required", said),
        ("derivation_required", said),
    ]


async def test_the_holds_of_the_batch_and_of_the_entries_written_alone_keep_request_order(
    calls: Calls, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a required suite's hold of an entry written alone fails the call, or is
    listed after the batch's holds rather than at its entry's place in the request."""
    batch = writes.handle_knowledge_bulk_add

    async def holding(input: KnowledgeBulkAddInput) -> KnowledgeBulkAddOutput:
        out = await batch(input)
        out.skipped_checks_required = [
            DocumentChecksHeld(source_uri=e.source_uri, suite="s", revision=1)
            for e in input.entries
        ]
        return out

    held = HeldDocument("c.md", "s", 1, "unchecked", 0, 0, 0, "sha-c")
    monkeypatch.setattr(writes, "handle_knowledge_bulk_add", holding)
    calls.raises = {"c.md": ChecksRequiredError([held])}
    entries = _entries("b.md") + _entries("c.md", labels=["r1"]) + _entries("d.md")
    out = await writes.handle_knowledge_bulk_add_op(
        KnowledgeBulkAddInput(org="acme", namespace="c", entries=entries)
    )
    got = [(h.source_uri, h.content_sha256) for h in out.skipped_checks_required]
    assert got == [("b.md", ""), ("c.md", "sha-c"), ("d.md", "")]
    assert out.outcomes is not None and out.outcomes[1].refused is not None
    assert out.outcomes[1].refused.code == "CHECKS_REQUIRED"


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


async def test_the_entries_written_alone_read_the_target_holds_once_before_any_write(
    calls: Calls, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the entries written alone read the target's holds each before their
    claims, or only over a document at their address that the caller is not served: every
    one decides over them before its claim (`writes._target_holds`), and they run at once,
    so the call reads them once before any write. The writes are faked, so the read under
    each entry's claim, which an entry that reaches its commit makes, is not among these.
    Holds it cannot read refuse the whole call before the batch or any entry is written,
    as every entry written alone would answer them."""
    from server.core import request_work
    from server.core.errors import HoldsUnreadableError
    from server.knowledge.domain.legal_holds import EMPTY, HeldSet, HoldsUnreadable

    read: list[str] = []
    unreadable = False

    async def held_set(org: str, namespace: str) -> HeldSet:
        read.append(namespace)
        if unreadable:
            raise HoldsUnreadable("the holds store did not answer")
        return EMPTY

    monkeypatch.setattr(writes.legal_holds, "held_set", held_set)
    uris = [f"d{i}.md" for i in range(3)]
    call = KnowledgeBulkAddInput(
        org="acme",
        namespace="c",
        entries=[*_entries("plain.md"), *_entries(*uris, labels=["r1"])],
    )
    with request_work.bind(request_work.RequestWork()):
        await writes.handle_knowledge_bulk_add_op(call)
    assert read == ["c"]
    assert (calls.batched, sorted(calls.alone)) == (
        [["plain.md"]],
        [("c~derived", u) for u in uris],
    )
    read.clear()
    calls.batched.clear()
    calls.alone.clear()
    unreadable = True
    with request_work.bind(request_work.RequestWork()), pytest.raises(HoldsUnreadableError) as e:
        await writes.handle_knowledge_bulk_add_op(call)
    assert e.value.message == writes.unreadable_message("retag")
    assert (read, calls.batched, calls.alone) == (["c"], [], [])
