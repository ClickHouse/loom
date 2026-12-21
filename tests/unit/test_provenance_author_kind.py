"""Who wrote a document's text: the author kind of a write, of each chunk of a chat or
meeting, and the kinds and evidence classes stored before every live process stores
them (none of a write's own: a write that keeps the head's text keeps the head's)."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from server.knowledge.api.models_knowledge import KnowledgeAddInput, KnowledgeUpsertInput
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
    assert writes.actor_author_kind("process:ingest-pipeline") == "agent"
    assert writes.actor_author_kind("human:ada@acme.example.com") == "person"
    assert writes.actor_author_kind("") == ""
    assert writes.actor_author_kind("worker:knowledge-source-sync") == ""


def _personal_token(monkeypatch: pytest.MonkeyPatch, *, personal: bool) -> str:
    """Bind a token minted as a personal one (its own `sa:` subject, read as its creator)
    or as a general service-account token of the same person on a server with sign-in;
    the actor it writes as."""
    from server.auth.context import set_current_auth
    from server.auth.jwt import AuthInfo
    from server.operations.base import Role
    from server.settings import settings

    monkeypatch.setattr(type(settings), "auth_actually_required", lambda _s: True)
    set_current_auth(
        AuthInfo(
            subject="sa:ada-laptop-1a2b3c",
            org="acme",
            namespaces=("team",),
            roles=(Role.WRITER,),
            is_service_account=True,
            creator="ada@acme.example.com",
            reads_as_creator=personal,
        )
    )
    return writes.writer_actor()


@pytest.mark.parametrize(("personal", "kind"), [(True, "person"), (False, "agent")])
def test_a_personal_token_writes_a_persons_text(
    monkeypatch: pytest.MonkeyPatch, personal: bool, kind: str
) -> None:
    from server.auth.context import set_current_auth

    async def fleet(_: int) -> bool:
        return True

    monkeypatch.setattr(writes, "fleet_at_cached", fleet)
    try:
        actor = _personal_token(monkeypatch, personal=personal)
        assert actor == "process:sa:ada-laptop-1a2b3c"
        assert asyncio.run(writes.writer_author_kind(actor)) == kind
        # Another actor than the request's writer is judged by its own kind alone.
        assert asyncio.run(writes.writer_author_kind("process:sa:ada-ci-4d5e6f")) == "agent"
    finally:
        set_current_auth(None)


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


def _head(**over: Any) -> DocumentRow:
    fields: dict[str, Any] = {
        "org": "acme",
        "namespace": "team",
        "source_uri": "kb://a.md",
        "doc_id": "00000000-0000-4000-8000-000000000001",
        "content": "text",
        "version": 1,
        "ingested_at": WHEN,
    }
    return DocumentRow(**(fields | over))


def test_a_resave_of_the_same_text_keeps_who_wrote_it() -> None:
    head = _head(author_kind="bot", evidence_class="inferred")
    plan = writes._plan(head, _body(evidence_class="firsthand"), STAMP, kind="person")
    assert (plan.author_kind, plan.evidence_class) == ("bot", "firsthand")
    kept = writes._plan(head, _body(content="other"), STAMP, kind="person", keep_kind=True)
    assert (kept.author_kind, kept.evidence_class) == ("bot", "inferred")


def test_before_the_gate_a_write_that_keeps_the_text_keeps_its_kind_and_class() -> None:
    """A head stored past the gate keeps its kind and class through a re-save, a title
    edit or an internal rewrite while the gate reads closed (a rollback, an unread
    heartbeat); new text over it stores neither, as a head stored before it holds ''."""
    head = _head(author_kind="bot", evidence_class="inferred")
    resaved = writes._plan(head, _body(title="New", evidence_class="firsthand"), STAMP)
    assert (resaved.author_kind, resaved.evidence_class) == ("bot", "inferred")
    rewritten = writes._plan(head, _body(content="other"), STAMP, keep_kind=True)
    assert (rewritten.author_kind, rewritten.evidence_class) == ("bot", "inferred")
    replaced = writes._plan(head, _body(content="other", evidence_class="firsthand"), STAMP)
    assert (replaced.author_kind, replaced.evidence_class) == (None, "")
    # '' carried is no kind: the turns of a head stored before the gate state none either.
    before = writes._plan(_head(), _body(), STAMP)
    assert (before.author_kind, before.evidence_class) == (None, "")


@pytest.mark.parametrize("kind", ["person", None])
def test_a_resent_class_settles_as_the_class_the_write_stores(kind: str | None) -> None:
    """Past the gate a write stores the class it sends, so a resend of the same text with
    another class is a change; before it the write keeps the head's class, so the resend
    settles unchanged, whatever class it sends."""
    from server.knowledge.domain import write_outcome

    head = _head(evidence_class="inferred")
    proposed = writes._proposed(_body(evidence_class="reported"), STAMP, kind=kind)
    assert write_outcome.holds_fields(head, proposed) is (kind is None)
    same = writes._proposed(_body(evidence_class="inferred"), STAMP, kind=kind)
    assert write_outcome.holds_fields(head, same)


class _Stop(Exception):
    """Ends an upsert once it reaches `prepare_text`."""


@pytest.mark.parametrize(
    ("stamp", "rewrite", "kept"), [(STAMP, False, True), (None, True, True), (None, False, False)]
)
def test_only_an_internal_rewrite_keeps_the_heads_kind(
    monkeypatch: pytest.MonkeyPatch, stamp: dict[str, str] | None, rewrite: bool, kept: bool
) -> None:
    """An upsert that carries its stamp or says it rewrites keeps the head's kind and
    class; a caller's upsert decides them from its writer, read once for the write."""
    seen: dict[str, Any] = {}
    reads: list[str] = []

    async def prepare(body: Any, **kw: Any) -> Any:
        seen.update(kw)
        raise _Stop

    async def same(body: Any, stamp: Any) -> Any:
        return body

    async def no_links(*_: Any, **__: Any) -> None:
        return None

    async def writer_kind(actor: str, stated: str | None = None) -> str:
        reads.append(actor)
        return "person"

    monkeypatch.setattr(writes, "prepare_text", prepare)
    monkeypatch.setattr(writes, "_building_on_draft", same)
    monkeypatch.setattr(writes.link_targets, "resolve", no_links)
    monkeypatch.setattr(writes, "writer_author_kind", writer_kind)
    screened = SimpleNamespace(remapped=lambda h: h, turn_map=lambda t: t, drop_original=False)
    body = KnowledgeUpsertInput(org="acme", namespace="team", source_uri="kb://a.md", content="x")
    with pytest.raises(_Stop):
        asyncio.run(
            writes.handle_knowledge_upsert(body, stamp=stamp, rewrite=rewrite, screened=screened)
        )
    assert (seen["keep_kind"], seen["writer_kind"], len(reads)) == (kept, "person", 1)
