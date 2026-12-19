"""The keep-out content test: a synced document a person erasure erased whole is not stored
again while a version of it writes one of the person's forms (an email, a chat mention or
display name, a login, an account mention, a name of up to five words), its stored copy is
retired, and a version that writes none is stored."""

from __future__ import annotations

import dataclasses
import threading
from collections.abc import Iterator
from typing import Any

import pytest

from server.core.errors import LoomServerError
from server.erasure.app import speaker_entries
from server.erasure.domain import keep_out
from server.erasure.domain import speaker_match as sm
from server.erasure.domain.person_hash import person_hash
from server.knowledge.app import discussion_writes, source_sync, suppression
from server.knowledge.app.removal_audit import address_sha256
from server.knowledge.domain.assigned_source import assigned_uri
from server.memory.domain.provenance import pipeline_actor
from tests.unit import test_source_worker_ops as ops
from tests.unit.source_claims_fake import claims as claims  # the fixture
from tests.unit.test_knowledge_writes import _source
from tests.unit.test_source_worker_ops import library as library  # the fixture
from tests.unit.test_source_worker_ops import world as world  # the fixture

ORG = "o"
URI = "gdrive://acme/f/onboarding"
ANA = keep_out.Identifiers(
    emails=["ana@acme.com"],
    upstream_ids=["github:ana-dev", "github:583231"],
    member_ids={"U02ANA": ["Ana Ruiz"]},
)
ANA_NAMES = ["Ana Maria de la Ruiz"]


def _entry(
    *, added: tuple[str, ...] = (URI,), forms: frozenset[str] | None = None
) -> sm.SuppressionEntry:
    return sm.SuppressionEntry(
        entry_id="sx_1",
        erasure_id="er_1",
        reference="",
        person=sm.HashedPerson(ORG, frozenset(), frozenset(), frozenset()),
        retitle_later=False,
        retitled=frozenset(),
        selected={},
        kept_titles=frozenset(),
        decision_reach=None,
        include_naming_decisions=None,
        state="active",
        added=frozenset(address_sha256(a) for a in added),
        forms=keep_out.form_sha256(ORG, ANA, ANA_NAMES) if forms is None else forms,
    )


def _held(
    text: str, *, title: str = "Onboarding", entry: sm.SuppressionEntry | None = None
) -> bool:
    found = keep_out.version_held(ORG, [entry or _entry()], address_sha256(URI), title, text)
    return found is not None


@pytest.mark.parametrize(
    "text",
    [
        "Questions go to Ana@Acme.com.",
        "Thanks @Ana Ruiz for the checklist",
        "cc <@U02ANA|ana> on the rollout",
        "Approved by ana-dev after review",
        "Ask @ana-dev",
        "<@583231> owns this step",
        "Notes from Ana Maria de la Ruiz, week one",
        # The local part of an email is a login-shaped token of its own.
        "Ask ana-dev@example.com",
    ],
    ids=[
        "email",
        "display-name",
        "raw-mention",
        "login",
        "login-mention",
        "account",
        "name",
        "login-as-local-part",
    ],
)
def test_a_version_writing_a_form_of_the_person_is_held(text: str) -> None:
    assert _held(text)


def test_a_form_in_the_title_alone_holds_the_version() -> None:
    assert _held("Week one checklist", title="Shadowing ana-dev")


@pytest.mark.parametrize(
    "text",
    [
        "Week one checklist, reviewed by the platform team",
        # A numeric account id names the account only as a mention.
        "Ticket 583231 is closed",
        # An email whose local part only starts with a login of the person.
        "Ask ana-dev2@example.com",
        # Four of the name's five words are another person's.
        "Notes from Maria de la Ruiz",
    ],
)
def test_a_version_writing_no_form_is_stored(text: str) -> None:
    assert not _held(text)


def test_a_document_the_entry_did_not_erase_whole_is_never_held() -> None:
    other = _entry(added=("gdrive://acme/f/other",))
    assert not _held("Questions go to ana@acme.com", entry=other)
    assert not _held("Questions go to ana@acme.com", entry=_entry(forms=frozenset()))


async def test_the_text_is_read_once_for_every_entry_that_erased_the_document(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ben = dataclasses.replace(
        _entry(forms=frozenset({person_hash(ORG, "form", "ben@acme.com")})), entry_id="sx_2"
    )
    other = dataclasses.replace(_entry(added=("gdrive://acme/f/other",)), entry_id="sx_3")
    s = suppression.Suppressor.of(ORG, [_entry(), ben, other])
    read: list[str] = []
    hashes = keep_out.form_hashes

    def counted(org: str, text: str) -> Iterator[str]:
        read.append(text)
        return hashes(org, text)

    async def held(uri: str, text: str) -> str:
        entry = await s.kept_out_by(uri, "Onboarding", text)
        return entry.entry_id if entry else ""

    monkeypatch.setattr(keep_out, "form_hashes", counted)
    # The entry whose form the text writes is the one named.
    assert await held(URI, "Questions go to ben@acme.com") == "sx_2"
    assert await held(URI, "Questions go to ana@acme.com") == "sx_1"
    assert await held(URI, "Week one checklist") == ""
    assert await held("gdrive://acme/f/third", "Questions go to ana@acme.com") == ""
    assert len(read) == 3


async def test_a_long_text_is_hashed_off_the_event_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    """Hashing every form of a long text takes seconds: it runs in a worker thread, and a
    document no entry erased whole starts none."""
    threads: list[str] = []
    real = keep_out.version_held

    def recorded(*args: Any) -> Any:
        threads.append(threading.current_thread().name)
        return real(*args)

    monkeypatch.setattr(keep_out, "version_held", recorded)
    s = suppression.Suppressor.of(ORG, [_entry()])
    assert await s.kept_out_by(URI, "Onboarding", "Questions go to ana@acme.com") is not None
    assert await s.kept_out_by("gdrive://acme/f/other", "Onboarding", "ana@acme.com") is None
    assert len(threads) == 1 and threads[0] != threading.main_thread().name


def test_a_texts_forms_are_hashed_as_they_are_read() -> None:
    hashes = keep_out.form_hashes(ORG, "Questions go to Ana@Acme.com, and more words")
    assert next(hashes) == person_hash(ORG, "form", "ana@acme.com")


def test_an_entry_stores_no_form_in_the_clear() -> None:
    stored = keep_out.form_sha256(ORG, ANA, ANA_NAMES)
    clear = keep_out.forms_of(ANA, ANA_NAMES)
    assert clear == (
        "ana@acme.com",
        "ana-dev",
        "@ana-dev",
        "<@583231>",
        "@Ana Ruiz",
        "@U02ANA",
        "<@U02ANA>",
        "Ana Maria de la Ruiz",
    )
    assert stored and not set(clear) & stored
    # Another org's entry holds other hashes of the same forms.
    assert stored.isdisjoint(keep_out.form_sha256("other", ANA, ANA_NAMES))


def test_a_name_longer_than_a_search_reads_adds_no_hash() -> None:
    six = ["Ana Maria de la Ruiz Ortega"]
    assert keep_out.form_sha256(ORG, keep_out.Identifiers(), six) == frozenset()


# ---- the sync write ----


@pytest.fixture
def sync(monkeypatch: pytest.MonkeyPatch) -> dict[str, list[str]]:
    """write_document with the address free and the writes recorded: the upserts and the
    retirements it asked for. The namespace keeps the entry `_entry()` out."""
    calls: dict[str, list[str]] = {"upserts": [], "retired": []}

    async def free(*_: Any) -> bool:
        return True

    async def upsert(request: Any, **_: Any) -> None:
        calls["upserts"].append(request.content)

    async def retire(src: Any, uri: str, *, decided: Any) -> bool:
        calls["retired"].append(uri)
        return True

    async def entries(org: str, namespace: str) -> tuple[sm.SuppressionEntry, ...]:
        return (_entry(),)

    monkeypatch.setattr(source_sync, "_may_write", free)
    monkeypatch.setattr(source_sync.writes, "handle_knowledge_upsert", upsert)
    monkeypatch.setattr(source_sync, "retire", retire)
    monkeypatch.setattr(speaker_entries, "active_entries", entries)
    return calls


async def _write(uri: str, content: str) -> bool:
    item = {"id": "f1", "name": "Onboarding", "modifiedTime": "2026-12-02T03:04:05Z"}
    with pipeline_actor(source_sync.SYNC_WORKER_ACTOR):
        return await source_sync.write_document(
            _source(), item, uri, content, ingested_format="markdown"
        )


async def test_a_held_version_is_not_written_and_the_stored_copy_is_retired(
    sync: dict[str, list[str]],
) -> None:
    assert await _write(URI, "Questions go to ana@acme.com") is False
    assert sync == {"upserts": [], "retired": [URI]}


async def test_a_version_without_the_persons_forms_is_stored(
    sync: dict[str, list[str]],
) -> None:
    assert await _write(URI, "Week one checklist") is True
    assert sync == {"upserts": ["Week one checklist"], "retired": []}


async def test_another_document_writing_the_persons_forms_is_stored(
    sync: dict[str, list[str]],
) -> None:
    other = "gdrive://acme/f/other"
    assert await _write(other, "Questions go to ana@acme.com") is True
    assert sync == {"upserts": ["Questions go to ana@acme.com"], "retired": []}


async def test_a_failed_keep_out_read_is_kept_for_the_turn(
    sync: dict[str, list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an ungated turn reads the namespace's entries again for each write after
    a read that failed, or stores a write past it."""
    reads: list[str] = []

    async def failing(org: str, namespace: str) -> tuple[sm.SuppressionEntry, ...]:
        reads.append(namespace)
        raise ValueError("more than 1,000 active suppression entries")

    monkeypatch.setattr(speaker_entries, "active_entries", failing)
    with discussion_writes.turn_reads():
        for content in ("Week one checklist", "Week two checklist"):
            with pytest.raises(suppression.SuppressionUnreadable):
                await _write(URI, content)
    assert len(reads) == 1 and sync["upserts"] == []


# ---- the source worker's put ----


def _worker_entry(src: Any, *document_ids: str) -> sm.SuppressionEntry:
    """An entry of the worker's namespace that erased the source's copies of
    `document_ids` whole, holding Ana's forms."""
    return dataclasses.replace(
        _entry(added=tuple(assigned_uri(src.source_id, d) for d in document_ids)),
        forms=keep_out.form_sha256(ops.ORG, ANA, ANA_NAMES),
    )


def _erased(monkeypatch: pytest.MonkeyPatch, found: Any) -> list[str]:
    """`speaker_entries.erased_whole_at` answering the entries of `found` that erased the
    address, or raising `found`; the address hashes read."""
    reads: list[str] = []

    async def erased_whole_at(org: str, ns: str, at: str) -> tuple[sm.SuppressionEntry, ...]:
        reads.append(at)
        if isinstance(found, Exception):
            raise found
        return tuple(e for e in found if at in e.added)

    monkeypatch.setattr(speaker_entries, "erased_whole_at", erased_whole_at)
    return reads


def test_a_put_of_a_held_version_answers_unchanged_and_retires_the_copy(
    world: ops._World, library: ops._Library, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the put stores a version that names the person at an address an erasure
    erased whole, keeps the source's copy there, answers a status a worker does not know,
    or holds a version without the person's forms or one at another address."""
    src = world.assign()
    uri = library.seed(src.source_id, "page-1")
    reads = _erased(monkeypatch, (_worker_entry(src, "page-1"),))
    claim = ops._claim().claim
    writes, embeds = library.writes, library.embedder.calls
    named = "Questions go to ana@acme.com"
    # Sent again, as a worker does each turn: the copy is retired once.
    answers = [ops._put(claim, ops._upload(revision="r2", text=named)) for _ in range(2)]
    assert [(a.status, a.source_uri) for a in answers] == [("unchanged", uri)] * 2
    assert (library.writes, library.embedder.calls) == (writes, embeds)
    assert library.copies(src.source_id) == [] and library.deletes == [[uri]]
    [retired] = [a for a in library.audits if a["event_type"] == "knowledge.delete"]
    assert retired["subject"]["reason"] == "kept_out"
    assert reads[0] == address_sha256(uri)
    # A version that writes none of the person's forms is stored, and so is a document
    # the erasure did not erase whole.
    assert ops._put(claim, ops._upload(revision="r3")).status == "stored"
    assert ops._put(claim, ops._upload("page-2", text=named)).status == "stored"


def test_a_put_past_an_unreadable_keep_out_ends_the_turn(
    world: ops._World, library: ops._Library, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a put whose keep-out list cannot be read stores the document or keeps
    the turn's lease."""
    src = world.assign()
    _erased(monkeypatch, RuntimeError("store down"))
    claim = ops._claim().claim
    with pytest.raises(LoomServerError) as refused:
        ops._put(claim, ops._upload())
    assert refused.value.to_detail()["code"] == "CLAIM_LOST"
    assert world.leases == {} and library.copies(src.source_id) == []
