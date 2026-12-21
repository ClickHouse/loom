"""Who wrote a document's text: the author kind of a write, of each chunk of a chat or
meeting, and the kinds and evidence classes stored before every live process stores
them (none)."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import Any

import pytest

from server.knowledge.api.models_knowledge import KnowledgeAddInput
from server.knowledge.app import writes
from server.knowledge.domain import provenance
from server.knowledge.domain.discussion import Turn, TurnMap
from server.knowledge.store.documents import DocumentRow, build_document_row

WHEN = datetime(2031, 5, 6, 9, 0, tzinfo=UTC)


def _turn(n: int, kind: str) -> Turn:
    return Turn(
        turn_id=n,
        speaker=f"speaker {n}",
        speaker_ref=-1,
        offset_start_ms=None,
        offset_end_ms=None,
        said_at=WHEN,
        char_start=(n - 1) * 10,
        char_end=n * 10,
        permalink="",
        asr_confidence=None,
        author_kind=kind,  # type: ignore[arg-type]
    )


def _map(*kinds: str) -> TurnMap:
    return TurnMap(
        kind="chat",
        item_type="thread",
        item_time=WHEN,
        time_precision="turn",
        recording_start=None,
        recording_link="",
        topic="",
        participants=(),
        turns=tuple(_turn(n, k) for n, k in enumerate(kinds, start=1)),
        low_confidence=(),
        confidence_available=False,
        recording_files=0,
    )


def test_a_chunk_takes_the_kind_its_turns_share() -> None:
    turns = _map("bot", "bot", "person", "")
    # Chunks over turns 1-2 (bots), 2-3 (a bot and a person), 4 (none stated) and past
    # every turn.
    ranges = [(0, 20), (15, 25), (31, 39), (45, 60)]
    assert provenance.chunk_author_kinds(ranges, turns, "agent") == [
        "bot",
        "person",
        "agent",
        "agent",
    ]


def test_without_a_turn_map_every_chunk_takes_the_document_kind() -> None:
    assert provenance.chunk_author_kinds([(0, 5), (5, 9)], None, "person") == ["person"] * 2


def test_a_document_takes_the_kind_every_turn_states() -> None:
    assert provenance.turns_author_kind(_map("bot", "", "bot")) == "bot"
    assert provenance.turns_author_kind(_map("bot", "person")) == "person"
    assert provenance.turns_author_kind(_map("", "")) == ""
    assert provenance.turns_author_kind(None) == ""


def test_a_writer_may_declare_its_text_machine_written_never_a_persons() -> None:
    assert provenance.declared_kind("bot", "person") == "bot"
    assert provenance.declared_kind("agent", "person") == "agent"
    assert provenance.declared_kind("person", "agent") == "agent"
    assert provenance.declared_kind("", "agent") == "agent"
    with pytest.raises(ValueError, match="author_kind"):
        KnowledgeAddInput(
            org="acme", namespace="team", source_uri="kb://a.md", content="x", author_kind="person"
        )


def test_a_token_no_person_stands_behind_writes_agent_text() -> None:
    assert writes.actor_author_kind("process:sa:release-bot") == "agent"
    assert writes.actor_author_kind("process:sa:release-bot", person=True) == "agent"
    assert writes.actor_author_kind("process:ingest-pipeline") == "agent"
    assert writes.actor_author_kind("human:ada@acme.example.com") == "person"
    assert writes.actor_author_kind("") == ""
    assert writes.actor_author_kind("worker:knowledge-source-sync") == ""


def test_a_personal_token_writes_a_persons_text(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.auth import context, own_namespace

    monkeypatch.setattr(writes, "writer_actor", lambda: "process:tok-ada")
    monkeypatch.setattr(context, "current_auth", lambda: object())
    monkeypatch.setattr(own_namespace, "person_behind", lambda auth: "ada@acme.example.com")
    assert writes.actor_author_kind("process:tok-ada", person=True) == "person"
    assert writes._person_behind("process:tok-ada")
    # Another actor than the request's writer is judged by its own kind alone.
    assert not writes._person_behind("process:tok-ben")
    monkeypatch.setattr(own_namespace, "person_behind", lambda auth: "")
    assert not writes._person_behind("process:tok-ada")


@pytest.mark.parametrize("ready", [True, False])
def test_no_kind_is_written_before_every_process_stores_it(
    monkeypatch: pytest.MonkeyPatch, ready: bool
) -> None:
    async def fleet(_: int) -> bool:
        return ready

    monkeypatch.setattr(writes, "fleet_at_cached", fleet)
    kind = asyncio.run(writes.writer_author_kind("process:sa:release-bot"))
    stated = asyncio.run(writes.writer_author_kind("process:worker", "bot"))
    assert (kind, stated) == (("agent", "bot") if ready else (None, None))


def _body(**over: Any) -> KnowledgeAddInput:
    fields: dict[str, Any] = {"org": "acme", "namespace": "team", "source_uri": "kb://a.md"}
    return KnowledgeAddInput(**(fields | {"content": "text"} | over))


STAMP = {"actor": "human:ada@acme.example.com", "source_class": "asserted"}


def test_a_plan_before_the_gate_writes_no_kind_and_no_class() -> None:
    plan = writes._plan(None, _body(author_kind="bot", evidence_class="reported"), STAMP)
    assert (plan.author_kind, plan.evidence_class) == (None, "")
    row = build_document_row(
        prior=None, org="acme", namespace="team", source_uri="kb://a.md", content="x", version=1
    )
    assert (row["author_kind"], row["evidence_class"]) == ("", "")


def test_a_plan_after_the_gate_writes_the_declared_kind_and_class() -> None:
    plan = writes._plan(
        None, _body(author_kind="bot", evidence_class="reported"), STAMP, kind="person"
    )
    assert (plan.author_kind, plan.evidence_class) == ("bot", "reported")


def test_a_resave_of_the_same_text_keeps_who_wrote_it() -> None:
    head = DocumentRow(
        org="acme",
        namespace="team",
        source_uri="kb://a.md",
        doc_id="00000000-0000-4000-8000-000000000001",
        content="text",
        version=1,
        ingested_at=WHEN,
        author_kind="bot",
        evidence_class="inferred",
    )
    plan = writes._plan(head, _body(evidence_class="firsthand"), STAMP, kind="person")
    assert (plan.author_kind, plan.evidence_class) == ("bot", "firsthand")
    kept = writes._plan(head, _body(content="other"), STAMP, kind="person", keep_kind=True)
    assert (kept.author_kind, kept.evidence_class) == ("bot", "inferred")


@pytest.mark.parametrize("ready", [True, False])
def test_a_resent_class_settles_as_the_class_the_write_stores(
    monkeypatch: pytest.MonkeyPatch, ready: bool
) -> None:
    """Before every process stores classes the head holds '' and the write would store ''
    again: a resend of the same text settles unchanged, whatever class it sends."""
    from server.knowledge.domain import write_outcome

    async def fleet(_: int) -> bool:
        return ready

    monkeypatch.setattr(writes, "fleet_at_cached", fleet)
    written = asyncio.run(writes._class_written("reported"))
    assert written == ("reported" if ready else "")
    head = DocumentRow(
        org="acme",
        namespace="team",
        source_uri="kb://a.md",
        doc_id="00000000-0000-4000-8000-000000000001",
        content="text",
        version=1,
        ingested_at=WHEN,
        evidence_class="",
    )
    proposed = writes._proposed(_body(evidence_class=written), STAMP)
    assert write_outcome.holds_fields(head, proposed) is not ready
