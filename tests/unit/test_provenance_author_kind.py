"""Who wrote a document's text: the author kind of a write, of each chunk of a chat or
meeting, and the kinds and evidence classes stored before every live process stores
them (none of a write's own: a write that keeps the head's text keeps the head's)."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from server.knowledge.api.models_knowledge import (
    KnowledgeAddInput,
    KnowledgeUpsertInput,
    _KnowledgeBulkEntry,
)
from server.knowledge.app import writes
from server.knowledge.domain import provenance
from server.knowledge.domain.discussion import Turn, TurnMap
from server.knowledge.store.documents import DocumentRow, build_document_row
from tests.unit.source_claims_fake import claims as claims  # the fixture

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


def test_text_only_bots_and_agents_wrote_is_machine_written() -> None:
    """A chunk or document whose turns only bots and agents wrote ranks and is cut as
    machine-written, so the search and the get leave out the same text."""
    turns = _map("bot", "agent", "person")
    assert provenance.turns_author_kind(_map("bot", "agent")) == "bot"
    assert provenance.chunk_author_kinds([(0, 20), (15, 25)], turns, "") == ["bot", "person"]
    assert provenance.machine_turns(turns, "") == [(0, 10), (10, 20)]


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


def _stamp(actor: str) -> dict[str, str]:
    """A writer's own text, as `actor` writes it."""
    return {"actor": actor, "source_class": "asserted"}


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
        assert asyncio.run(writes.writer_author_kind(_stamp(actor))) == kind
        # Another actor than the request's writer is judged by its own kind alone.
        other = _stamp("process:sa:ada-ci-4d5e6f")
        assert asyncio.run(writes.writer_author_kind(other)) == "agent"
    finally:
        set_current_auth(None)


@pytest.mark.parametrize("ready", [True, False])
def test_no_kind_is_written_before_every_process_stores_it(
    monkeypatch: pytest.MonkeyPatch, ready: bool
) -> None:
    async def fleet(_: int) -> bool:
        return ready

    monkeypatch.setattr(writes, "fleet_at_cached", fleet)
    kind = asyncio.run(writes.writer_author_kind(_stamp("process:sa:release-bot")))
    stated = asyncio.run(writes.writer_author_kind(_stamp("process:worker"), "bot"))
    assert (kind, stated) == (("agent", "bot") if ready else (None, None))


def _body(**over: Any) -> KnowledgeAddInput:
    fields: dict[str, Any] = {"org": "acme", "namespace": "team", "source_uri": "kb://a.md"}
    return KnowledgeAddInput(**(fields | {"content": "text"} | over))


@pytest.mark.parametrize(
    ("source_class", "body"),
    [
        # A service account's bulk load of rows copied from elsewhere.
        ("imported", _KnowledgeBulkEntry(source_uri="kb://a.md", content="text")),
        # An agent's store of a page it fetched.
        ("external", _body()),
    ],
)
def test_text_a_writer_copied_from_outside_loom_takes_no_kind_from_its_token(
    monkeypatch: pytest.MonkeyPatch,
    source_class: str,
    body: KnowledgeAddInput | _KnowledgeBulkEntry,
) -> None:
    """The token decides the kind only of text its writer wrote: copied text stores ''
    unless the write declares it machine-written."""

    async def fleet(_: int) -> bool:
        return True

    monkeypatch.setattr(writes, "fleet_at_cached", fleet)
    stamp = writes.authorship_of(
        agent="", session_id="", source_class=source_class, actor="process:sa:release-bot"
    )
    kind = asyncio.run(writes.writer_author_kind(stamp))
    assert kind == ""
    assert writes._plan(None, body, stamp, kind=kind).author_kind == ""
    declared = body.model_copy(update={"author_kind": "bot"})
    assert writes._plan(None, declared, stamp, kind=kind).author_kind == "bot"
    # The same writer's own text is agent text.
    own = {**stamp, "source_class": "asserted"}
    assert asyncio.run(writes.writer_author_kind(own)) == "agent"


STAMP = {"actor": "human:ada@acme.example.com", "source_class": "asserted"}


def test_a_plan_before_the_gate_writes_no_kind_and_no_class() -> None:
    plan = writes._plan(None, _body(author_kind="bot", evidence_class="reported"), STAMP)
    assert (plan.author_kind, plan.refine, plan.evidence_class) == ("", False, "")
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


BO = {
    "agent": "notes",
    "user_id": "u-bo",
    "session_id": "s-1",
    "actor": "human:bo@acme.example.com",
}


def _loader(source_class: str) -> dict[str, str]:
    """A service account's write that declares its text `source_class`."""
    return {
        "agent": "loader",
        "user_id": "-",
        "session_id": "s-9",
        "actor": "process:sa:release-bot",
        "source_class": source_class,
    }


@pytest.mark.parametrize(
    ("held", "declared", "stored"),
    [
        ("derived", "imported", "imported"),
        ("derived", "external", "external"),
        ("derived", "derived", "derived"),
        ("derived", "asserted", "derived"),
        ("asserted", "external", "external"),
        ("imported", "imported", "imported"),
        ("imported", "external", "imported"),
        ("imported", "derived", "imported"),
        ("imported", "asserted", "imported"),
        ("external", "imported", "imported"),
        ("external", "asserted", "external"),
        # A head that stores no class is read as copied text: a write that copies
        # nothing leaves it as it is, and one that declares a copied class stores that.
        ("", "external", "external"),
        ("", "imported", "imported"),
        ("", "asserted", ""),
    ],
)
def test_a_write_that_keeps_the_text_stores_the_copied_class_its_writer_declares(
    held: str, declared: str, stored: str
) -> None:
    """Fails when a write that leaves a live document's text as it is and declares that
    text copied from outside Loom stores the document's weaker class, so a read does not
    fence it; when a write that declares no copied class changes the document's class;
    or when any other author column, the text's author kind, its evidence class or its
    time is not the document's."""
    head = _head(**BO, source_class=held, author_kind="person", evidence_class="firsthand")
    plan = writes._plan(head, _body(title="New"), _loader(declared), kind="")
    assert plan.author == {**BO, "source_class": stored}
    assert (plan.author_kind, plan.evidence_class, plan.written_at) == (
        "person",
        "firsthand",
        WHEN,
    )
    # Other text is its writer's own, with the class the write declares.
    other = writes._plan(head, _body(content="other"), _loader(declared), kind="")
    assert other.author == _loader(declared)


BUILT_FROM = [{"source_uri": "kb://b.md", "revision": 1}]


@pytest.mark.parametrize(
    ("held", "stamped", "kept", "changed"),
    [
        ("imported", "derived", "imported", "imported"),
        ("external", "asserted", "external", "external"),
        # A rewrite's stamp declares nothing of the text it keeps: a class Loom knows
        # stays the document's, and other text takes the stricter of the two.
        ("derived", "imported", "derived", "imported"),
        ("asserted", "derived", "asserted", "derived"),
        ("asserted", "imported", "asserted", "imported"),
        ("derived", "asserted", "derived", "derived"),
        ("asserted", "asserted", "asserted", "asserted"),
        # A head that stores no class is read as copied text, and a rewrite that declares
        # no copied class leaves it as it is.
        ("", "asserted", "", ""),
        ("", "imported", "imported", "imported"),
        ("", "external", "external", "external"),
    ],
)
@pytest.mark.parametrize("content", ["text", "other"])
def test_an_internal_rewrite_that_keeps_the_text_keeps_a_class_loom_knows(
    content: str, held: str, stamped: str, kept: str, changed: str
) -> None:
    """A rewrite of a stored document (a key rewrite, a rechunk, a speaker's erasure)
    writes it again as its request is stamped. Fails when one that keeps the document's
    text stores another class than the one the document holds, where Loom knows that
    class; when one of other text, or over a document that holds no class Loom knows,
    stores a weaker class than the document holds or than its stamp declares; when one
    that keeps the text stores another author than the document's, or one of other text
    another than its stamp's; or when either changes the kind of the text."""
    head = _head(**BO, source_class=held, author_kind="person")
    plan = writes._plan(head, _body(content=content), _loader(stamped), kind="", keep_kind=True)
    same_text = content == head.content
    who = {**_loader(stamped), **(BO if same_text else {})}
    assert plan.author == {**who, "source_class": kept if same_text else changed}
    assert plan.author_kind == "person"
    # Over a deleted document, and at an address that holds none, the stamp's own class.
    gone = head.model_copy(update={"superseded_at": WHEN})
    for over in (gone, None):
        fresh = writes._plan(over, _body(content=content), _loader(stamped), keep_kind=True)
        assert fresh.author == _loader(stamped)


def _other_original() -> writes._Fresh:
    """An original a write brings that is not the one `_filed` holds."""
    return writes._Fresh(sha="sha-2", size=1, content_type="", filename="", b64="")


def _filed(held: str) -> DocumentRow:
    """A live document of class `held` that holds an original."""
    return _head(**BO, source_class=held, author_kind="person", blob_path="sha-1")


@pytest.mark.parametrize(
    ("held", "declared", "stored", "built"),
    [
        # A copied class, the document's or the write's, is never stored as a weaker one.
        ("imported", "asserted", "imported", "imported"),
        ("imported", "derived", "imported", "imported"),
        ("imported", "external", "imported", "imported"),
        ("external", "asserted", "external", "external"),
        ("external", "imported", "imported", "imported"),
        ("derived", "external", "external", "external"),
        ("asserted", "imported", "imported", "imported"),
        # A head that stores no class is read as copied text, under the class the write
        # declares when that is a copied one.
        ("", "asserted", "", ""),
        ("", "external", "external", "external"),
        # Neither class is copied: the uploader's own, and its list decides.
        ("derived", "asserted", "asserted", "derived"),
        ("asserted", "derived", "derived", "derived"),
    ],
)
def test_a_new_original_sent_with_kept_text_leaves_copied_text_copied(
    held: str, declared: str, stored: str, built: str
) -> None:
    """Fails when a write that sends a live document's own text with another original
    stores that text under a weaker class than the copied one the document holds or the
    write declares, with or without `derived_from`, so a read no longer fences it; when
    text written in Loom takes another class than its uploader's; or when the row is not
    its uploader's, at the write's own time."""
    head, fresh = _filed(held), _other_original()
    plan = writes._plan(head, _body(), _loader(declared), fresh, kind="")
    assert plan.author == {**_loader(declared), "source_class": stored}
    assert plan.written_at is None
    listed = writes._plan(head, _body(derived_from=BUILT_FROM), _loader(declared), fresh, kind="")
    assert listed.author == {**_loader(declared), "source_class": built}
    # The original the document holds, sent again: the document's author, as with none.
    again = writes._Fresh(sha="sha-1", size=1, content_type="", filename="", b64="")
    kept = writes._plan(head, _body(), _loader(declared), again, kind="")
    assert kept.author == writes._plan(head, _body(), _loader(declared), kind="").author
    assert kept.author["actor"] == BO["actor"] and kept.written_at == WHEN


@pytest.mark.parametrize(
    ("held", "declared", "sent", "stored"),
    [
        # The list decides between Loom's own classes, whoever wrote the text.
        ("asserted", "asserted", BUILT_FROM, "derived"),
        ("derived", "asserted", [], "asserted"),
        # Text the document holds as copied stays copied under any list.
        ("imported", "asserted", BUILT_FROM, "imported"),
        ("imported", "asserted", [], "imported"),
        ("external", "derived", BUILT_FROM, "external"),
        ("imported", "external", BUILT_FROM, "imported"),
        ("", "asserted", [], ""),
        # A copied class the write declares is stored over a weaker one, with its list.
        ("derived", "external", BUILT_FROM, "external"),
    ],
)
def test_a_built_from_list_sent_with_kept_text_leaves_copied_text_copied(
    held: str, declared: str, sent: list[dict[str, Any]], stored: str
) -> None:
    """Fails when a write that keeps a live document's text and sends `derived_from`
    stores text the document holds as copied from outside Loom under a class of Loom's
    own, so a read no longer fences it; or when the list no longer decides the class of
    text written in Loom. New text takes the class of its write."""
    head = _head(**BO, source_class=held, author_kind="person")
    plan = writes._plan(head, _body(derived_from=sent), _loader(declared), kind="")
    assert plan.author == {**BO, "source_class": stored}
    other = writes._plan(
        head, _body(content="other", derived_from=BUILT_FROM), _loader("asserted"), kind=""
    )
    assert other.author == _loader("derived")


@pytest.mark.parametrize(
    ("held", "declared", "unchanged"),
    [
        ("asserted", "imported", False),
        ("derived", "external", False),
        ("external", "imported", False),
        ("imported", "imported", True),
        ("imported", "external", True),
        ("derived", "asserted", True),
        ("asserted", "derived", True),
        # A weaker class than the copied one the document holds stores that one again.
        ("imported", "asserted", True),
        ("external", "derived", True),
        ("", "asserted", True),
        ("", "external", False),
    ],
)
def test_a_write_that_changes_only_the_class_it_stores_is_not_unchanged(
    held: str, declared: str, unchanged: bool
) -> None:
    """Fails when a guarded write, or an entry of a replacing load, that sends a live
    document's own fields and declares its text copied under a stricter class than the
    document holds settles as unchanged, so the declared class is never stored; or when
    one that would store the class the document already holds is written again."""
    head = _head(**BO, source_class=held, revision=3)
    guarded = _body(expected_revision=3)
    settled = writes.settle_text(guarded, head, _loader(declared), kind=None)
    assert (settled is not None and settled.outcome == "unchanged") is unchanged
    entry = _KnowledgeBulkEntry(source_uri=head.source_uri, content=head.content)
    assert writes._leaves_as_is(entry, head, _loader(declared), None) is unchanged
    # A guarded write that brings another original stores it, whatever class it declares.
    filed = head.model_copy(update={"blob_path": "sha-1"})
    resent = writes.settle_text(guarded, filed, _loader(declared), _other_original(), kind=None)
    assert resent is None


def test_a_write_that_keeps_the_text_and_sends_no_class_keeps_the_heads() -> None:
    """A title edit or a sync that never sends the field keeps what the writer stated; ''
    clears it, and new text that sends none stores ''."""
    from server.knowledge.domain import write_outcome

    head = _head(evidence_class="firsthand")
    retitled = writes._plan(head, _body(title="New"), STAMP, kind="person")
    assert retitled.evidence_class == "firsthand"
    cleared = writes._plan(head, _body(title="New", evidence_class=""), STAMP, kind="person")
    assert cleared.evidence_class == ""
    replaced = writes._plan(head, _body(content="other"), STAMP, kind="person")
    assert replaced.evidence_class == ""
    # A guarded resend of the same fields without the class still settles unchanged.
    same = writes._proposed(_body(), kind="person", source_class=head.source_class)
    assert write_outcome.holds_fields(head, same)
    unset = writes._proposed(_body(evidence_class=""), kind="person", source_class="")
    assert not write_outcome.holds_fields(head, unset)


def test_before_the_gate_a_write_that_keeps_the_text_keeps_its_kind_and_class() -> None:
    """A head stored past the gate keeps its kind and class through a re-save, a title
    edit or an internal rewrite while the gate reads closed (a rollback, an unread
    heartbeat); new text over it stores neither, as a head stored before it holds ''."""
    head = _head(author_kind="bot", evidence_class="inferred")
    resaved = writes._plan(head, _body(title="New", evidence_class="firsthand"), STAMP)
    assert (resaved.author_kind, resaved.evidence_class) == ("bot", "inferred")
    rewritten = writes._plan(head, _body(content="other"), STAMP, keep_kind=True)
    assert (rewritten.author_kind, rewritten.evidence_class) == ("bot", "inferred")
    assert resaved.refine and rewritten.refine  # its turns state each chunk's kind again
    replaced = writes._plan(head, _body(content="other", evidence_class="firsthand"), STAMP)
    assert (replaced.author_kind, replaced.refine, replaced.evidence_class) == ("", False, "")
    # '' carried is no kind: the turns of a head stored before the gate state none either.
    before = writes._plan(_head(), _body(), STAMP)
    assert (before.author_kind, before.refine, before.evidence_class) == ("", False, "")


@pytest.mark.parametrize("kind", ["person", None])
def test_a_resent_class_settles_as_the_class_the_write_stores(kind: str | None) -> None:
    """Past the gate a write stores the class it sends, so a resend of the same text with
    another class is a change; before it the write keeps the head's class, so the resend
    settles unchanged, whatever class it sends."""
    from server.knowledge.domain import write_outcome

    head = _head(evidence_class="inferred")
    proposed = writes._proposed(_body(evidence_class="reported"), kind=kind, source_class="")
    assert write_outcome.holds_fields(head, proposed) is (kind is None)
    same = writes._proposed(_body(evidence_class="inferred"), kind=kind, source_class="")
    assert write_outcome.holds_fields(head, same)


class _Stop(Exception):
    """Ends an upsert once it reaches `prepare_text`."""


def _upsert_args(
    monkeypatch: pytest.MonkeyPatch, stamp: dict[str, str] | None, rewrite: bool
) -> tuple[dict[str, Any], list[str]]:
    """What an upsert hands `prepare_text`, and the actors its writer's kind was read for."""
    seen: dict[str, Any] = {}
    reads: list[str] = []

    async def prepare(body: Any, **kw: Any) -> Any:
        seen.update(kw)
        raise _Stop

    async def same(body: Any, stamp: Any) -> Any:
        return body

    async def no_links(*_: Any, **__: Any) -> None:
        return None

    async def writer_kind(stamp: dict[str, str], stated: str | None = None) -> str:
        reads.append(stamp["actor"])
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
    return seen, reads


@pytest.mark.parametrize(
    ("stamp", "rewrite", "kept"),
    [(STAMP, True, True), (None, True, True), (STAMP, False, False), (None, False, False)],
)
def test_only_an_internal_rewrite_keeps_the_heads_kind(
    monkeypatch: pytest.MonkeyPatch, stamp: dict[str, str] | None, rewrite: bool, kept: bool
) -> None:
    """An upsert that says it rewrites keeps the head's kind and evidence class, whatever
    stamp it carries; any other upsert decides them from its writer, read once for the
    write."""
    seen, reads = _upsert_args(monkeypatch, stamp, rewrite)
    assert (seen["keep_kind"], seen["writer_kind"], len(reads)) == (kept, "person", 1)


def test_a_person_labelled_upsert_stores_the_class_it_sends_over_a_live_head(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A write whose label names a person is stamped as that person, which is no rewrite:
    over a live head of another class it stores the class its body sends, as a write
    without the label does."""
    person = {**STAMP, "user_id": "p1"}
    seen, _ = _upsert_args(monkeypatch, person, rewrite=False)
    head = _head(author_kind="bot", evidence_class="inferred")
    for body in (
        _body(evidence_class="firsthand"),
        _body(content="other", evidence_class="firsthand"),
    ):
        plan = writes._plan(
            head, body, person, kind=seen["writer_kind"], keep_kind=seen["keep_kind"]
        )
        assert plan.evidence_class == "firsthand", body.content


@pytest.mark.parametrize(
    ("bundled", "stored"),
    [
        ({"author_kind": "bot", "evidence_class": "reported"}, ("bot", "reported")),
        ({"author_kind": "person", "evidence_class": ""}, ("person", "")),
        ({}, ("", "")),  # a bundle of a build before them
    ],
)
def test_an_instance_import_stores_the_kind_and_class_its_bundle_brings(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    bundled: dict[str, Any],
    stored: tuple[str, str],
) -> None:
    """The export bundles every column of a document row: the target stores who wrote it
    and how its writer knew it on the source, never the importer's own kind."""
    from tests.unit.test_hidden_carry_on_same_text import imported

    async def fleet(_: int) -> bool:
        return True

    monkeypatch.setattr(writes, "fleet_at_cached", fleet)
    store = imported(tmp_path, monkeypatch, bundled)
    row = store.documents[-1]
    assert (row["author_kind"], row["evidence_class"]) == stored
    assert {c["author_kind"] for c in store.chunks if c["doc_version"] == row["version"]} == {
        stored[0]
    }


AGENT_ACTOR = "process:ci-bot"


def test_a_draft_keeps_the_kind_and_class_its_writer_declared() -> None:
    """The person who publishes a draft did not write it: the draft stores its writer's
    kind, as the body declares it, and the body's class, past the gate only."""
    from server.knowledge.app import drafts as drafts_app
    from server.knowledge.domain.drafts import Live
    from server.knowledge.store import document_drafts

    declared = writes.proposal_of(
        _body(author_kind="bot", evidence_class="reported"), kind="person", source_class="asserted"
    )
    assert (declared.author_kind, declared.evidence_class) == ("bot", "reported")
    own = writes.proposal_of(_body(), kind="agent", source_class="asserted")
    assert own.author_kind == "agent"
    before = writes.proposal_of(
        _body(author_kind="bot", evidence_class="reported"), kind=None, source_class="asserted"
    )
    assert (before.author_kind, before.evidence_class) == ("", "")
    stamp = {"agent": "ci-bot", "user_id": "-", "session_id": "s1", "actor": AGENT_ACTOR}
    row = drafts_app._draft_row(
        "acme",
        "team",
        "kb://a.md",
        None,
        {**stamp, "source_class": "asserted"},
        declared,
        "a" * 64,
        (),
        Live(False, 0),
        drafts_app._DryRun(),
        WHEN.replace(tzinfo=None),
    )
    read = document_drafts.decoded(document_drafts.encoded(row))
    assert (read.author_kind, read.evidence_class) == ("bot", "reported")


@pytest.mark.parametrize(
    ("stored", "published"),
    [
        (("bot", "reported"), ("bot", "reported")),
        # A draft stored before the gate: its writer's kind, no class.
        (("", ""), ("agent", "")),
    ],
)
def test_a_published_draft_stores_its_writers_kind_and_class(
    monkeypatch: pytest.MonkeyPatch, stored: tuple[str, str], published: tuple[str, str]
) -> None:
    """Past the gate a publish writes the draft as its writer wrote it, not as the
    publisher's text."""
    from server.knowledge.app import drafts as drafts_app
    from tests.unit.test_document_drafts import _row

    seen: dict[str, Any] = {}

    async def fleet(_: int) -> bool:
        return True

    async def prepare(body: Any, **kw: Any) -> Any:
        seen.update(kw, body=body)
        return "prepared"

    async def screened(body: Any) -> Any:
        return body, SimpleNamespace(drop_original=False)

    async def no_links(_: Any) -> None:
        return None

    monkeypatch.setattr(writes, "fleet_at_cached", fleet)
    monkeypatch.setattr(writes, "prepare_text", prepare)
    monkeypatch.setattr(writes, "screened_body", screened)
    monkeypatch.setattr(drafts_app, "_links", no_links)
    draft = _row(author_kind=stored[0], evidence_class=stored[1], actor=AGENT_ACTOR)
    asyncio.run(drafts_app._prepared(draft, SimpleNamespace()))
    stamp = drafts_app._author_stamp(draft)
    plan = writes._plan(None, seen["body"], stamp, kind=seen["writer_kind"])
    assert (plan.author_kind, plan.evidence_class) == published


@pytest.mark.parametrize(
    ("sent", "published"),
    [
        # A held write that clears the class: its publish clears the document's.
        ("", ""),
        # One that sends none: its publish keeps the document's over the same text.
        (None, "inferred"),
        ("reported", "reported"),
    ],
)
def test_a_held_write_s_class_publishes_as_its_writer_sent_it(
    sent: str | None, published: str
) -> None:
    """A draft keeps whether its write sent a class, cleared it or sent none, through its
    stored row, so its publish over the document's text stores what the writer asked."""
    from server.knowledge.app import drafts as drafts_app
    from server.knowledge.store import document_drafts
    from tests.unit.test_document_drafts import _row

    body = _body() if sent is None else _body(evidence_class=sent)
    proposed = writes.proposal_of(body, kind="agent", source_class="asserted")
    stored = document_drafts.decoded(
        document_drafts.encoded(_row(content="text", evidence_class=proposed.evidence_class))
    )
    upsert = asyncio.run(drafts_app._body(stored))
    assert upsert.evidence_class == sent
    head = _head(evidence_class="inferred")
    plan = writes._plan(head, upsert, drafts_app._author_stamp(stored), kind="agent")
    assert plan.evidence_class == published


@pytest.mark.parametrize(
    ("held", "content", "stored"),
    [
        # The text the document holds: the draft's own value, which a read names copied,
        # or the copied class the document names.
        ("", "text", ""),
        ("asserted", "text", ""),
        ("external", "text", "external"),
        ("imported", "text", "imported"),
        # Other text: the draft's own value, which a read names copied.
        ("asserted", "other", ""),
        ("", "other", ""),
    ],
)
def test_a_draft_row_that_stores_no_class_never_publishes_as_text_written_in_loom(
    held: str, content: str, stored: str
) -> None:
    """A draft row stores no class when its write kept the text of a document that stores
    none. Fails when its publish stores a class of Loom's own on the document: the text
    of a row that stores no class is read as copied, and stays so."""
    from server.knowledge.app import drafts as drafts_app
    from tests.unit.test_document_drafts import _row

    draft = _row(content=content, source_class="")
    upsert = asyncio.run(drafts_app._body(draft))
    head = _head(source_class=held)
    plan = writes._plan(head, upsert, drafts_app._author_stamp(draft), kind="agent")
    assert plan.author["source_class"] == stored
