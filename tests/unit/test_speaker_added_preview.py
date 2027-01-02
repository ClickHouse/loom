"""A person preview's rows added from the identifier search: a call with `preview_id`
reads each added key's current text again and records it with a label, never trusting
the line the search's file showed; a key the caller cannot read and one that does not
exist answer the same `missing`; a row whose text names the person on no line answers
`no_match`; the record's added rows are listed a page at a time with the lines that
match now, as a read serves the text to the caller, each one in a namespace the current
caller reads, and the preview's hash covers them. Preview again answers only for the
keys its caller sent: a carried row the caller does not read is never named.

A defect these fail on: a forged or stale line listed, a line of a passage the original
hid listed or numbered otherwise than knowledge.get numbers it, a withheld copy read or
listed, a document or memory carrying a removal the caller does not hold read or listed,
deleted since or not, a matched head read twice, an unreadable key told apart from a
missing one, a carried key of a namespace the caller does not read named, a memory id of
a mirror or code store left unanswered, a continuation with other identifiers or
namespaces accepted, an org-wide continuation refused a namespace its first call answered
or reading across the org again, a row listed to a caller who no longer reads its
namespace, a first call's added row labelled before the call's own rows are written, an
added row taken as covered by a recorded row the per-item check hides or one built only
from the person's copies, an added row the hash does not cover, a page that cannot be
followed, a later page that reads the whole record again, a cursor or a carried leave-out
that names a row its caller is not shown, a page of such rows that ends the list, an
added document labelled while its namespace's holds cannot be read or refused as a bare
server error, a namespace or memory id whose grant could not be read left out, answered
`missing` or labelled `not_erased_outside` unsaid, a call that adds rows refused or
unsaid where a grant on the page it lists could not be read before it recorded one, or
its listing, where that grant reads once the rows are recorded, serving a field class
hidden from the request or refusing with those rows gone from the record or the hash."""

from __future__ import annotations

import base64
import json
import sys
from collections.abc import Sequence
from types import SimpleNamespace
from typing import Any

import pytest

import server.memory.store as memory_repo
from server.auth import authz, fail_closed, org_view
from server.auth import context as auth_context
from server.auth.jwt import AuthInfo
from server.auth.org_view import OrgWideView
from server.core import grant_cache, label_scope
from server.core.datetimes import naive_utc_now
from server.core.errors import AuthInsufficientError, HoldsUnreadableError, ValidationError
from server.core.field_classes import Declaration
from server.core.read_envelope import NextCall
from server.core.secrets_at_rest import seal_handle
from server.erasure.api.models_speaker import (
    AddedRowsPage,
    ErasureSpeakerPreviewInput,
    SpeakerIdentifiersInput,
)
from server.erasure.app import speaker_added, speaker_derived, speaker_preview
from server.erasure.domain import added_rows as ar
from server.erasure.domain import keep_out
from server.erasure.domain import speaker_match as sm
from server.erasure.store import derived_rows, speaker_items
from server.erasure.store import ledger as erasure_ledger
from server.knowledge.app import copy_freshness, field_masking, legal_holds
from server.knowledge.app import speaker_documents as docs
from server.knowledge.domain import hidden_text
from server.knowledge.domain.legal_holds import HeldSet, HoldsUnreadable
from server.memory.app import id_namespace
from server.memory.store import reads as memory_reads
from server.memory.store.rows import IdHead
from server.observability import degradations
from server.operations.base import Role
from tests.unit import speaker_world as sw
from tests.unit._field_class_world import parties_world
from tests.unit.principals import acting_as, principal
from tests.unit.speaker_world import EMAIL, NS, ORG, PREVIEW_ID, World

FORMS = keep_out.form_kinds(ORG, keep_out.Identifiers(emails=[EMAIL]), [])
MEMORY = "11111111-1111-4111-8111-111111111111"
MIRRORED = "33333333-3333-4333-8333-333333333333"
# A memory of the namespace carrying a removal, as REMOVED below.
REMOVED_MEMORY = "55555555-5555-4555-8555-555555555555"
# The namespace each memory id resolves to for the caller; MIRRORED is held in a mirror
# alone, which no caller reaches.
HOLDERS = {MEMORY: NS, REMOVED_MEMORY: NS}
MIRROR = "acl-0123456789abcdef01234567"
# The real resolver and reach check, before the fixture replaces them.
NAMESPACES_FOR_IDS, ROW_REACH = id_namespace.namespaces_for_ids, authz.row_reach
# A memory id whose holder's grant could not be read.
UNVERIFIED = "66666666-6666-4666-8666-666666666666"
UNREAD = {"hr"}
TEXTS = {
    (NS, "drive://eng/sheet"): f"budget\nowner: {EMAIL}\nreply: thanks",
    (NS, "drive://eng/plain"): "nothing about anyone",
    ("hr", "drive://hr/review"): f"owner: {EMAIL}",
}
# A document whose original hid a passage naming the person: knowledge.get serves it
# without that passage (and the separator before it).
SECRET = f"secret: {EMAIL}"
HIDDEN_TEXT = f"budget\n\n{SECRET}\n\nowner: {EMAIL}"
HIDDEN = {
    (NS, "drive://eng/hidden"): hidden_text.spans_json(
        [
            hidden_text.HiddenSpan(
                hidden_text.passage_sha256(SECRET),
                "vanish",
                "",
                HIDDEN_TEXT.index(SECRET),
                HIDDEN_TEXT.index(SECRET) + len(SECRET),
            )
        ],
        checked=True,
    )
}
TEXTS[(NS, "drive://eng/hidden")] = HIDDEN_TEXT
# A copy of an assigned source, withheld from every read while its source's connection
# is unverified.
COPY = "source-doc:0b6f5a4e-2d1c-4f7a-9e3b-5c8d7a6f1e21/plan"
TEXTS[(NS, COPY)] = f"owner: {EMAIL}"
WITHHELD: set[str] = set()
GONE: set[str] = set()  # documents and memories deleted since they were recorded
# A row of the namespace carrying a removal (labels.md): served only to a caller who holds
# it, as knowledge.get serves it.
REMOVED = "drive://eng/removed"
ENTRY = "finance#0:default_label"
TEXTS[(NS, REMOVED)] = f"owner: {EMAIL}"


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> World:
    w = World().install(monkeypatch)

    async def write_preview(org: str, preview_id: str, rows: Any, **_: Any) -> None:
        for kind, ns, key, value in rows:
            w.item_store[(preview_id, kind, ns, key)] = value

    async def row_reach(org: str, ns: str, role: Any = None) -> bool | None:
        return ns not in UNREAD

    async def derived_heads(org: str, ns: str, uris: Sequence[str]) -> dict[str, Any]:
        return {
            u: SimpleNamespace(
                namespace=ns,
                content=TEXTS[(ns, u)],
                revision=3,
                tags=["source:drive"],
                hidden_json=HIDDEN.get((ns, u), ""),
                hidden_visible=[],
                reach_removed=[ENTRY] if u == REMOVED else [],
            )
            for u in uris
            if (ns, u) in TEXTS and u not in GONE
        }

    async def served(org: str, ns: str, uris: Sequence[str], **kw: Any) -> list[str]:
        return [u for u in uris if u not in WITHHELD]

    async def held_set(org: str, ns: str) -> HeldSet:
        return HeldSet({}, {})

    async def held_documents(org: str, ns: str, uris: Sequence[str], **kw: Any) -> Any:
        return {}

    async def namespaces_for_ids(
        org: str, ids: Sequence[str], *a: Any
    ) -> tuple[dict[str, str], bool]:
        return {i: HOLDERS[i] for i in ids if i in HOLDERS}, UNVERIFIED in ids

    async def heads_by_ids_for_write(
        org: str, ns: str, ids: Sequence[str], **kw: Any
    ) -> dict[str, Any]:
        # A high-sensitivity row: matched by its key alone, listed without its value.
        def head(memory_id: str) -> SimpleNamespace:
            return SimpleNamespace(
                memory_id=memory_id,
                namespace=NS,
                agent="agent",
                user_id="-",
                session_id="-",
                memory_key=f"contact {EMAIL}",
                version=2,
                value_text="v",
                value="v",
                sensitivity="high",
                redacted_at=None,
                status="active",
                reach_removed=[ENTRY] if memory_id == REMOVED_MEMORY else [],
                label_set_id=0,
            )

        live = {MEMORY, REMOVED_MEMORY} - GONE
        return {i: head(i) for i in ids if ns == NS and i in live}

    async def loaded(org: str, ns: str, rows: Sequence[Any]) -> dict[str, Any]:
        return {}

    async def load_current(org: str, ns: str, uris: Sequence[str]) -> dict[str, Any]:
        raise AssertionError("a matched head is read once: its turn map comes from that row")

    monkeypatch.setattr(speaker_items, "write_preview", write_preview)
    monkeypatch.setattr(authz, "row_reach", row_reach)
    monkeypatch.setattr(docs, "derived_heads", derived_heads)
    monkeypatch.setattr(copy_freshness, "served", served)
    monkeypatch.setattr(docs, "loaded", loaded)
    monkeypatch.setattr(docs, "load_current", load_current)
    monkeypatch.setattr(legal_holds, "held_set", held_set)
    monkeypatch.setattr(legal_holds, "held_documents", held_documents)
    monkeypatch.setattr(id_namespace, "namespaces_for_ids", namespaces_for_ids)
    monkeypatch.setattr(memory_reads, "heads_by_ids_for_write", heads_by_ids_for_write)
    record = speaker_added.PersonRecord(
        at=naive_utc_now(),
        digest=speaker_added.identifiers_digest(ORG, [EMAIL], [], [], []),
        person=sm.HashedPerson(ORG, frozenset(), frozenset(), frozenset()),
        forms=FORMS,
        parts={NS: "p"},
    )
    kind, ns, key, value = record.item()
    w.item_store[(PREVIEW_ID, kind, ns, key)] = value
    return w


def _input(**kw: Any) -> ErasureSpeakerPreviewInput:
    base: dict[str, Any] = {
        "org": ORG,
        "namespaces": [NS],
        "identifiers": SpeakerIdentifiersInput(emails=[EMAIL]),
        "preview_id": PREVIEW_ID,
    }
    return ErasureSpeakerPreviewInput(**{**base, **kw})


# A first call's resolved ids: none matched.
_NO_IDS = speaker_preview._Ids(
    chat=(),
    stored_in=frozenset(),
    logins=(),
    items=(),
    names={},
    names_unread={},
    account_names={},
    directory_unread={},
    repositories={},
    resolved=(),
    identified=frozenset(),
)

PAGES = [
    AddedRowsPage(namespace=NS, documents=["drive://eng/sheet", "drive://eng/plain"]),
    AddedRowsPage(namespace="hr", documents=["drive://hr/review", "drive://hr/none"]),
    AddedRowsPage(memories=[MEMORY, "22222222-2222-4222-8222-222222222222"]),
]


async def test_each_key_is_read_again_and_labelled_or_answered(world: World) -> None:
    out = await speaker_preview.speaker_preview(_input(added_rows=PAGES), caller=None)
    assert out.continued and out.namespaces == []
    assert [(r.namespace, r.key, r.label, r.erases, r.synced) for r in out.added_rows] == [
        (NS, MEMORY, "erased_whole", True, False),
        (NS, "drive://eng/sheet", "erased_whole", True, True),
    ]
    memory, sheet = out.added_rows
    assert [(x.line, x.text) for x in sheet.lines] == [(2, f"owner: {EMAIL}")]
    assert sheet.words == ar.words_of("erased_whole", "document", synced=True)
    assert memory.value_withheld and memory.lines and memory.words == ar.ROW_ERASED_WORDS
    answered = {(u.namespace, u.key): u.reason for u in out.added_unrecorded}
    # An unreadable namespace's key and a key that does not exist answer alike.
    assert answered == {
        (NS, "drive://eng/plain"): "no_match",
        ("hr", "drive://hr/review"): "missing",
        ("hr", "drive://hr/none"): "missing",
        ("", "22222222-2222-4222-8222-222222222222"): "missing",
    }
    part, total = await speaker_added.added_part(ORG, PREVIEW_ID)
    assert out.preview_sha256 == sm.preview_sha256({NS: "p", ar.ADDED_PART: part or ""})
    assert total == out.added_rows_total == 2 and out.added_next is None


async def test_a_memory_id_a_mirror_holds_is_answered_missing(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No caller reaches a mirror (`check_authorized` refuses every reserved name), so an
    id only a mirror holds resolves to no namespace and answers as one none holds."""

    async def live_heads(org: str, ids: Sequence[str], **kw: Any) -> list[IdHead]:
        return [IdHead(MIRROR, MIRRORED, None, "active", False)]

    async def soft_deleted(org: str) -> frozenset[str]:
        return frozenset()

    monkeypatch.setattr(id_namespace, "namespaces_for_ids", NAMESPACES_FOR_IDS)
    monkeypatch.setattr(memory_repo, "live_heads", live_heads)
    monkeypatch.setattr(id_namespace, "soft_deleted", soft_deleted)
    monkeypatch.setattr(authz, "row_reach", ROW_REACH)
    page = AddedRowsPage(memories=[MIRRORED])
    out = await speaker_preview.speaker_preview(_input(added_rows=[page]), caller=None)
    assert out.added_rows == []
    assert [(u.namespace, u.key, u.reason) for u in out.added_unrecorded] == [
        ("", MIRRORED, "missing")
    ]


async def test_a_key_only_a_per_item_row_could_hold_answers_as_a_missing_one(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A forged search file can name a row stored in a mirror or a derived shadow, which
    only a requester every item's list admits may read: each key answers exactly as a key
    that does not exist, with no line, and nothing is recorded for it."""
    shadow_id = "44444444-4444-4444-8444-444444444444"
    monkeypatch.setitem(HOLDERS, shadow_id, f"{NS}~derived")
    mirror = MIRROR
    pages = [
        AddedRowsPage(namespace=mirror, documents=["drive://eng/sheet"], memories=[MEMORY]),
        AddedRowsPage(namespace=f"{NS}~derived", documents=["drive://eng/sheet"]),
        AddedRowsPage(memories=[MIRRORED, shadow_id, "22222222-2222-4222-8222-222222222222"]),
    ]
    out = await speaker_preview.speaker_preview(_input(added_rows=pages), caller=None)
    assert out.added_rows == []
    answered = {(u.namespace, u.key): (u.reason, u.words) for u in out.added_unrecorded}
    missing = ("missing", ar.UNRECORDED_WORDS["missing"])
    assert answered == {
        (mirror, "drive://eng/sheet"): missing,
        (mirror, MEMORY): missing,
        (f"{NS}~derived", "drive://eng/sheet"): missing,
        ("", MIRRORED): missing,
        ("", shadow_id): missing,
        ("", "22222222-2222-4222-8222-222222222222"): missing,
    }
    assert not any(k[1] == speaker_items.PREVIEW_ADDED for k in world.item_store)


async def test_a_row_whose_namespace_the_caller_no_longer_reads_is_not_listed(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    await speaker_preview.speaker_preview(_input(added_rows=PAGES), caller=None)
    read: list[str] = []

    async def derived_heads(org: str, ns: str, uris: Sequence[str]) -> dict[str, Any]:
        read.append(ns)
        return {}

    monkeypatch.setattr(docs, "derived_heads", derived_heads)
    monkeypatch.setattr(sys.modules[__name__], "UNREAD", {"hr", NS})
    out = await speaker_preview.speaker_preview(_input(), caller=None)
    assert out.added_rows == [] and read == []
    # The record still holds both rows, which the hash covers, and the count, of the
    # rows the caller is shown, leaves out.
    assert out.added_rows_total == 0
    assert [k[2] for k in world.item_store if k[1] == speaker_items.PREVIEW_ADDED] == [NS, NS]


async def test_a_preview_is_refused_where_a_class_is_hidden_in_a_namespace_its_added_rows_name(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a preview reads, records or lists an added document of a namespace it
    did not search for a request a field class is hidden from there: an admin of the
    searched namespace alone, who reads `b` under a grant that lists no class. Fails
    also when it refuses that admin a page of the namespace it administers, or the page
    of `b` once the grant lists the class; or when the refusal names a value. Fails also
    when a call with pages of `a` and of `b` reads a head or records a row of either
    before it is refused; when a page of `b` the caller does not read is refused and not
    answered `missing`; or when a first call that names the page of `b` records an added
    row or reads a head of `b`."""
    address = "doc://made-up/two"
    monkeypatch.setitem(TEXTS, ("b", address), f"owner: {EMAIL} of ACME-7")
    monkeypatch.setitem(TEXTS, ("a", "doc://made-up/one"), f"owner: {EMAIL}")
    parties_world(
        monkeypatch, [Declaration("b", "customer", "customer_id", "facet:plans/customer")]
    )
    read: list[tuple[str, tuple[str, ...]]] = []
    heads = docs.derived_heads
    unread: set[str] = set()  # the namespaces the caller does not read

    async def derived_heads(org: str, ns: str, uris: Sequence[str]) -> dict[str, Any]:
        read.append((ns, tuple(uris)))
        return await heads(org, ns, uris)

    async def reads(org: str, ns: str, role: Role = Role.VIEWER) -> bool:
        return ns not in unread and (ns == NS or role == Role.VIEWER)

    async def administers(org: str, ns: str, role: Role = Role.VIEWER, **_: Any) -> bool:
        return ns == NS

    monkeypatch.setattr(docs, "derived_heads", derived_heads)
    monkeypatch.setattr(authz, "row_reach", reads)
    monkeypatch.setattr(authz, "row_in_scope", administers)
    alone = principal("admin", org=ORG, namespaces=(NS,), subject="ci", service_account=False)
    page = AddedRowsPage(namespace="b", documents=[address])

    async def preview(*pages: AddedRowsPage) -> Any:
        with acting_as(alone):
            return await speaker_preview.speaker_preview(
                _input(added_rows=list(pages)), caller=alone
            )

    def for_the_class(found: AuthInsufficientError) -> None:
        assert found.status_code == 403
        assert found.extra == {"reason": "field_class_not_granted"}
        message = found.message
        assert "erasure.speaker_preview" in message and "'customer_id'" in message
        assert speaker_added._SENT_ALONE in message and field_masking._GRANT_STEP in message
        assert "ACME-7" not in message

    async def refused(*pages: AddedRowsPage) -> None:
        with pytest.raises(AuthInsufficientError) as found:
            await preview(*pages)
        for_the_class(found.value)

    async def listing_the_class(org: str, subject: str) -> grant_cache.GrantMap:
        return grant_cache.GrantMap(ranks={"b": 1}, classes={"b": frozenset({"customer_id"})})

    own = await preview(PAGES[0])
    assert [(r.namespace, r.key) for r in own.added_rows] == [(NS, "drive://eng/sheet")]
    read.clear()
    await refused(page)
    assert read == [] and not any(k[2] == "b" for k in world.item_store)
    # Pages of `a` and of `b` in one call, the caller reading both: the class hidden in
    # `b` alone refuses the call before a head of either is read or a row recorded.
    await refused(AddedRowsPage(namespace="a", documents=["doc://made-up/one"]), page)
    assert read == [] and not any(k[2] in ("a", "b") for k in world.item_store)
    # A page of `b` while the caller does not read it answers its key `missing`.
    unread.add("b")
    unreadable = await preview(page)
    assert [(u.namespace, u.key, u.reason) for u in unreadable.added_unrecorded] == [
        ("b", address, "missing")
    ]
    assert not any(ns == "b" for ns, _uris in read)
    unread.clear()
    # A first call that names the page of `b` is refused before it records an added row
    # or reads a head of `b`.
    fresh = "44444444-4444-4444-8444-444444444444"
    read.clear()
    with acting_as(alone), pytest.raises(AuthInsufficientError) as first:
        await speaker_preview._person_and_added(
            _input(preview_id=None, added_rows=[page]),
            alone,
            (fresh, speaker_items.PreviewWriter(ORG, fresh)),
            sm.ClearPerson.of([EMAIL], [], []),
            _NO_IDS,
            [],
            None,
        )
    for_the_class(first.value)
    assert read == []
    assert not any(k[:2] == (fresh, speaker_items.PREVIEW_ADDED) for k in world.item_store)
    # A row of `b` recorded while the grant listed the class is not listed once it does not.
    no_grants = grant_cache.grant_map
    monkeypatch.setattr(grant_cache, "grant_map", listing_the_class)
    granted = await preview(page)
    assert ("b", address) in [(r.namespace, r.key) for r in granted.added_rows]
    monkeypatch.setattr(grant_cache, "grant_map", no_grants)
    read.clear()
    await refused()
    assert read == []


async def test_a_call_that_adds_rows_checks_the_page_it_lists_before_it_records_one(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A call with `preview_id` that adds rows opens `added_cursor` and asks for the
    field classes of the page it lists, as recorded so far, before it records a row.
    Fails when such a call, refused for a class hidden in `b` where the page holds a
    document or for a cursor this op did not issue, changes the record or the added
    rows' part of the hash, or reads a head; when the refusal for the class does not
    name both the op and the namespace; when a call that adds rows through a
    `carried_cursor` alone is not refused the same way; when a call made while the
    classes of `b` cannot be read answers other than 503 `field_classes_unavailable`,
    changes the record or reads a head; when the same call is not served, with its row
    recorded, once the grant lists the class; when a call is refused for a document of
    `b` its caller is not shown, lists it or does not record its own row; or when the
    check judges a recorded row past the page the call lists."""
    one, two, three = "doc://made-up/one", "doc://made-up/two", "doc://made-up/three"
    monkeypatch.setitem(TEXTS, ("a", one), f"owner: {EMAIL}")
    monkeypatch.setitem(TEXTS, ("b", two), f"owner: {EMAIL}")
    monkeypatch.setitem(TEXTS, (NS, three), f"owner: {EMAIL}")
    parties_world(
        monkeypatch, [Declaration("b", "customer", "customer_id", "facet:plans/customer")]
    )
    read: list[tuple[str, tuple[str, ...]]] = []
    heads = docs.derived_heads
    unread: set[str] = set()  # the namespaces the caller does not read

    async def derived_heads(org: str, ns: str, uris: Sequence[str]) -> dict[str, Any]:
        read.append((ns, tuple(uris)))
        return await heads(org, ns, uris)

    async def reads(org: str, ns: str, role: Role = Role.VIEWER) -> bool:
        return ns not in unread and (ns == NS or role == Role.VIEWER)

    async def administers(org: str, ns: str, role: Role = Role.VIEWER, **_: Any) -> bool:
        return ns == NS

    async def listing_the_class(org: str, subject: str) -> grant_cache.GrantMap:
        return grant_cache.GrantMap(ranks={"b": 1}, classes={"b": frozenset({"customer_id"})})

    async def unreadable(org: str, subject: str) -> grant_cache.GrantMap:
        raise ConnectionError("down")

    def for_the_class(found: AuthInsufficientError) -> None:
        assert found.status_code == 403
        assert found.extra == {"reason": "field_class_not_granted"}
        assert "erasure.speaker_preview" in found.message and "namespace 'b'" in found.message

    # A completed erasure whose copy of its record holds a document of the searched
    # namespace, and the call that carries it into this record.
    carrying = _carrying(world, monkeypatch, {(NS, "drive://eng/sheet"): "document"}, [])
    monkeypatch.setattr(docs, "derived_heads", derived_heads)
    monkeypatch.setattr(authz, "row_reach", reads)
    monkeypatch.setattr(authz, "row_in_scope", administers)
    alone = principal("admin", org=ORG, namespaces=(NS,), subject="ci", service_account=False)
    no_grants = grant_cache.grant_map

    async def preview(*pages: AddedRowsPage, **kw: Any) -> Any:
        with acting_as(alone):
            return await speaker_preview.speaker_preview(
                _input(added_rows=list(pages), **kw), caller=alone
            )

    def added() -> dict[tuple[str, str], str]:
        """The record's added rows: (namespace, key) -> value."""
        return {
            (ns, key): value
            for (pid, kind, ns, key), value in world.item_store.items()
            if (pid, kind) == (PREVIEW_ID, speaker_items.PREVIEW_ADDED)
        }

    # Documents of `a` and `b` recorded while the grant lists the class of `b`.
    monkeypatch.setattr(grant_cache, "grant_map", listing_the_class)
    await preview(
        AddedRowsPage(namespace="a", documents=[one]),
        AddedRowsPage(namespace="b", documents=[two]),
    )
    assert set(added()) == {("a", one), ("b", two)}
    stored = dict(world.item_store)
    part = await speaker_added.added_part(ORG, PREVIEW_ID)

    # The class hidden: a call that adds a document of the searched namespace is refused
    # for the page it lists, with nothing recorded and no head read.
    monkeypatch.setattr(grant_cache, "grant_map", no_grants)
    read.clear()
    with pytest.raises(AuthInsufficientError) as refused:
        await preview(PAGES[0])
    for_the_class(refused.value)
    assert world.item_store == stored and read == []
    assert await speaker_added.added_part(ORG, PREVIEW_ID) == part

    # A call that adds rows through a `carried_cursor` alone is refused the same way.
    with pytest.raises(AuthInsufficientError) as carried:
        await preview(carried_cursor=carrying.arguments["carried_cursor"])
    for_the_class(carried.value)
    assert world.item_store == stored and read == []
    assert await speaker_added.added_part(ORG, PREVIEW_ID) == part

    # The classes of `b` unreadable: the call answers 503, with nothing recorded and no
    # head read.
    monkeypatch.setattr(grant_cache, "grant_map", unreadable)
    with pytest.raises(field_masking.FieldClassesUnavailable) as unavailable:
        await preview(PAGES[0])
    assert unavailable.value.status_code == 503
    assert unavailable.value.extra["reason"] == "field_classes_unavailable"
    assert world.item_store == stored and read == []
    assert await speaker_added.added_part(ORG, PREVIEW_ID) == part

    # A cursor this op did not issue refuses the call before a row is recorded.
    monkeypatch.setattr(grant_cache, "grant_map", listing_the_class)
    with pytest.raises(ValidationError, match="cursor is not one this op issued") as unissued:
        await preview(PAGES[0], added_cursor="bm90IGEgY3Vyc29y")
    assert unissued.value.status_code == 422
    assert world.item_store == stored and read == []
    assert await speaker_added.added_part(ORG, PREVIEW_ID) == part

    # The grant lists the class: the same call is served, and its row recorded.
    served = await preview(PAGES[0])
    assert [(r.namespace, r.key) for r in served.added_rows] == [
        ("a", one),
        ("b", two),
        (NS, "drive://eng/sheet"),
    ]
    assert set(added()) == {("a", one), ("b", two), (NS, "drive://eng/sheet")}
    assert await speaker_added.added_part(ORG, PREVIEW_ID) != part

    # Only the rows the caller is shown are judged: with the class hidden again and `b`
    # not read by the caller, a call that adds a document of the searched namespace is
    # served, lists no row of `b` and records its row.
    monkeypatch.setattr(grant_cache, "grant_map", no_grants)
    unread.add("b")
    shown = await preview(AddedRowsPage(namespace=NS, documents=[three]))
    assert [(r.namespace, r.key) for r in shown.added_rows] == [
        ("a", one),
        (NS, three),
        (NS, "drive://eng/sheet"),
    ]
    assert (NS, three) in added()
    unread.clear()

    # The check judges the page the call lists and no row past it: with the class still
    # hidden, a call whose page ends before the document of `b` is served and records.
    monkeypatch.setattr(ar, "ADDED_LISTED", 1)
    out = await preview(AddedRowsPage(namespace=NS, documents=["drive://eng/hidden"]))
    assert [(r.namespace, r.key) for r in out.added_rows] == [("a", one)]
    assert out.added_next is not None
    assert (NS, "drive://eng/hidden") in added()


async def test_a_call_that_adds_rows_judges_a_shown_document_past_many_hidden_rows(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A document of `b`, where a field class is hidden from the request, follows more
    recorded rows of a namespace the caller does not read than one read of the record
    takes. Fails when a call that adds rows is not refused for the class, or records a
    row, changes the added rows' part of the hash or reads a head first: the check it
    makes before it records reads on past the hidden rows to the document, as its listing
    would."""
    two = "doc://made-up/two"
    monkeypatch.setitem(TEXTS, ("b", two), f"owner: {EMAIL}")
    parties_world(
        monkeypatch, [Declaration("b", "customer", "customer_id", "facet:plans/customer")]
    )
    read: list[tuple[str, tuple[str, ...]]] = []
    heads = docs.derived_heads
    unread: set[str] = set()

    async def derived_heads(org: str, ns: str, uris: Sequence[str]) -> dict[str, Any]:
        read.append((ns, tuple(uris)))
        return await heads(org, ns, uris)

    async def reads(org: str, ns: str, role: Role = Role.VIEWER) -> bool:
        return ns not in unread and (ns == NS or role == Role.VIEWER)

    async def administers(org: str, ns: str, role: Role = Role.VIEWER, **_: Any) -> bool:
        return ns == NS

    async def listing_the_class(org: str, subject: str) -> grant_cache.GrantMap:
        return grant_cache.GrantMap(ranks={"b": 1}, classes={"b": frozenset({"customer_id"})})

    monkeypatch.setattr(docs, "derived_heads", derived_heads)
    monkeypatch.setattr(authz, "row_reach", reads)
    monkeypatch.setattr(authz, "row_in_scope", administers)
    alone = principal("admin", org=ORG, namespaces=(NS,), subject="ci", service_account=False)
    no_grants = grant_cache.grant_map

    async def preview(*pages: AddedRowsPage) -> Any:
        with acting_as(alone):
            return await speaker_preview.speaker_preview(
                _input(added_rows=list(pages)), caller=alone
            )

    monkeypatch.setattr(grant_cache, "grant_map", listing_the_class)
    await preview(AddedRowsPage(namespace="b", documents=[two]))
    # Rows of `a`, recorded by a caller who reads it, sort before the document of `b`.
    value = json.dumps({"kind": "document", "label": "erased_whole", "line_sha256": []})
    hidden = ar.ADDED_LISTED + 100
    for n in range(hidden):
        world.item_store[(PREVIEW_ID, speaker_items.PREVIEW_ADDED, "a", f"doc://a/{n:04}")] = value
    unread.add("a")
    stored = dict(world.item_store)
    part = await speaker_added.added_part(ORG, PREVIEW_ID)

    monkeypatch.setattr(grant_cache, "grant_map", no_grants)
    read.clear()
    world.item_reads.clear()
    with pytest.raises(AuthInsufficientError) as refused:
        await preview(PAGES[0])
    assert refused.value.extra == {"reason": "field_class_not_granted"}
    assert "namespace 'b'" in refused.value.message
    assert world.item_store == stored and read == []
    assert await speaker_added.added_part(ORG, PREVIEW_ID) == part
    # The check read on past the first read of the record, all rows of `a`.
    reads_of_the_record = [n for kind, _ns, n in world.item_reads if kind == "preview_added"]
    assert reads_of_the_record[:2] == [ar.ADDED_LISTED + 1, 4 * (ar.ADDED_LISTED + 1)]
    assert hidden > ar.ADDED_LISTED + 1


async def test_a_namespace_whose_grant_could_not_be_read_is_left_out_and_said(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    await speaker_preview.speaker_preview(_input(added_rows=PAGES), caller=None)
    unverified: list[bool] = []

    async def row_reach(org: str, ns: str, role: Any = None) -> bool | None:
        return None if ns == NS else ns not in UNREAD

    monkeypatch.setattr(authz, "row_reach", row_reach)
    monkeypatch.setattr(fail_closed, "note_answered_unverified", lambda: unverified.append(True))
    with degradations.scoped():
        out = await speaker_preview.speaker_preview(_input(), caller=None)
        notes = degradations.current()
    assert out.added_rows == [] and out.added_rows_total == 0
    assert unverified and any("added_rows_unchecked" in n for n in notes)


async def test_a_key_behind_a_grant_that_could_not_be_read_answers_missing_and_is_said(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A document of a namespace whose grant could not be read, and a memory id sent with
    no namespace whose holder's grant could not be read, answer `missing` as a key the
    caller cannot read does, and the answer's `degraded` notes say rows went unchecked:
    the requester sends the call again rather than confirming without them."""

    async def row_reach(org: str, ns: str, role: Any = None) -> bool | None:
        return None if ns == "hr" else True

    monkeypatch.setattr(authz, "row_reach", row_reach)
    for page in (
        AddedRowsPage(namespace="hr", documents=["drive://hr/review"]),
        AddedRowsPage(memories=[UNVERIFIED]),
    ):
        with degradations.scoped():
            out = await speaker_preview.speaker_preview(_input(added_rows=[page]), caller=None)
            notes = degradations.current()
        assert out.added_rows == []
        assert [(u.key, u.reason) for u in out.added_unrecorded] == [
            (k, "missing") for k in (*page.documents, *page.memories)
        ]
        assert any("added_rows_unchecked" in n for n in notes)
    # A memory id no namespace holds answers the same, with nothing to say.
    with degradations.scoped():
        page = AddedRowsPage(memories=["22222222-2222-4222-8222-222222222222"])
        await speaker_preview.speaker_preview(_input(added_rows=[page]), caller=None)
        assert not any("added_rows_unchecked" in n for n in degradations.current())


async def test_a_row_whose_erase_grant_could_not_be_read_is_left_and_said(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Whether the caller may erase in a namespace the preview did not search could not be
    read: its row is labelled `not_erased_outside`, as for a caller who may not, and the
    answer's `degraded` notes say a grant went unread, so the requester previews again
    rather than confirming a narrower erasure unaware."""
    uri = "drive://ops/plan"
    monkeypatch.setitem(TEXTS, ("ops", uri), f"owner: {EMAIL}")

    async def row_reach(org: str, ns: str, role: Role = Role.VIEWER) -> bool | None:
        return None if role == Role.ADMIN else True

    monkeypatch.setattr(authz, "row_reach", row_reach)
    page = AddedRowsPage(namespace="ops", documents=[uri])
    with degradations.scoped():
        out = await speaker_preview.speaker_preview(_input(added_rows=[page]), caller=None)
        notes = degradations.current()
    assert [(r.key, r.label, r.erases) for r in out.added_rows] == [
        (uri, "not_erased_outside", False)
    ]
    assert any("added_rows_unchecked" in n for n in notes)


async def _unread_before_the_add(world: World, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """A record that holds a document of `b`, which declares a field class, added by an
    admin of the searched namespace alone while the grant listed the class. From then on
    the grant that decides whether that caller reads `b` cannot be read until the record
    holds the document of the searched namespace a call adds, and reads after: the
    stand-in answers by the record, never by a count of asks. Answers the call, the
    record's added keys, the heads read, the marks made and the grants that list no
    class."""
    two = "doc://made-up/two"
    monkeypatch.setitem(TEXTS, ("b", two), f"owner: {EMAIL}")
    parties_world(
        monkeypatch, [Declaration("b", "customer", "customer_id", "facet:plans/customer")]
    )
    no_class = grant_cache.grant_map
    read: list[tuple[str, tuple[str, ...]]] = []
    marks: list[bool] = []
    unread: set[str] = set()  # the namespaces whose grant cannot be read before the add
    heads = docs.derived_heads

    def added() -> set[tuple[str, str]]:
        return {
            (ns, key)
            for (pid, kind, ns, key) in world.item_store
            if (pid, kind) == (PREVIEW_ID, speaker_items.PREVIEW_ADDED)
        }

    async def derived_heads(org: str, ns: str, uris: Sequence[str]) -> dict[str, Any]:
        read.append((ns, tuple(uris)))
        return await heads(org, ns, uris)

    async def reads(org: str, ns: str, role: Role = Role.VIEWER) -> bool | None:
        if ns in unread and (NS, "drive://eng/sheet") not in added():
            return None
        return ns == NS or role == Role.VIEWER

    async def administers(org: str, ns: str, role: Role = Role.VIEWER, **_: Any) -> bool:
        return ns == NS

    async def listing_the_class(org: str, subject: str) -> grant_cache.GrantMap:
        return grant_cache.GrantMap(ranks={"b": 1}, classes={"b": frozenset({"customer_id"})})

    monkeypatch.setattr(docs, "derived_heads", derived_heads)
    monkeypatch.setattr(authz, "row_reach", reads)
    monkeypatch.setattr(authz, "row_in_scope", administers)
    monkeypatch.setattr(grant_cache, "grant_map", listing_the_class)
    monkeypatch.setattr(fail_closed, "note_answered_unverified", lambda: marks.append(True))
    alone = principal("admin", org=ORG, namespaces=(NS,), subject="ci", service_account=False)

    async def preview(*pages: AddedRowsPage) -> Any:
        with acting_as(alone):
            return await speaker_preview.speaker_preview(
                _input(added_rows=list(pages)), caller=alone
            )

    await preview(AddedRowsPage(namespace="b", documents=[two]))
    assert added() == {("b", two)} and not marks
    unread.add("b")
    read.clear()
    return SimpleNamespace(preview=preview, added=added, read=read, marks=marks, no_class=no_class)


async def test_a_call_that_adds_rows_says_a_grant_it_could_not_read_before_it_recorded_one(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A call with `preview_id` that adds rows asks, before it records one, whether its
    caller reads each namespace on the page it lists as recorded so far. Where that
    cannot be read for `b` the call is served: the request is marked the server's
    failure and the answer's `degraded` notes say rows went unchecked. The listing asks
    again once the row is recorded, reads the grant then, and shows the document of `b`
    beside the one the call added. Fails when such a call is refused, makes no mark,
    writes no note, or lists other rows than those two."""
    w = await _unread_before_the_add(world, monkeypatch)
    with degradations.scoped():
        out = await w.preview(PAGES[0])
        notes = degradations.current()
    assert [(r.namespace, r.key) for r in out.added_rows] == [
        ("b", "doc://made-up/two"),
        (NS, "drive://eng/sheet"),
    ]
    assert w.marks and any("added_rows_unchecked" in n for n in notes)


async def test_a_listing_that_reads_a_grant_unread_before_the_add_refuses_a_hidden_class_and_keeps_the_rows(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The listing of a call with `preview_id` that adds rows asks again once the rows
    are recorded. Where the grant of `b` could not be read before the add and reads at
    the listing, and a field class of `b` is hidden from the request, the listing
    refuses the call 403 `field_class_not_granted`, naming the op and the namespace,
    before a head of `b` is read. The row the call recorded stays in the record, the
    added rows' part of the hash covers it, and the request stays marked the server's
    failure. Fails when that call is served, is refused otherwise or before it records
    its row, reads a head of `b`, makes no mark, or leaves the record or the added
    rows' part of the hash without the row."""
    w = await _unread_before_the_add(world, monkeypatch)
    part = await speaker_added.added_part(ORG, PREVIEW_ID)
    monkeypatch.setattr(grant_cache, "grant_map", w.no_class)
    with pytest.raises(AuthInsufficientError) as refused:
        await w.preview(PAGES[0])
    assert refused.value.status_code == 403
    assert refused.value.extra == {"reason": "field_class_not_granted"}
    message = refused.value.message
    assert "erasure.speaker_preview" in message and "namespace 'b'" in message
    assert (NS, "drive://eng/sheet") in w.added()
    assert await speaker_added.added_part(ORG, PREVIEW_ID) != part
    assert not any(ns == "b" for ns, _uris in w.read)
    assert w.marks


async def test_a_listed_line_is_the_current_text_never_the_files(world: World) -> None:
    await speaker_preview.speaker_preview(_input(added_rows=PAGES[:1]), caller=None)
    TEXTS[(NS, "drive://eng/sheet")] = "budget\nreply: thanks"
    try:
        out = await speaker_preview.speaker_preview(_input(), caller=None)
    finally:
        TEXTS[(NS, "drive://eng/sheet")] = f"budget\nowner: {EMAIL}\nreply: thanks"
    [sheet] = out.added_rows
    assert (sheet.lines, sheet.lines_gone, sheet.gone_line) == ([], 1, ar.NO_LINE_LEFT)


async def test_a_line_of_a_passage_the_original_hid_is_recorded_but_never_listed(
    world: World,
) -> None:
    """The record keeps both lines that name the person, so the erasure judges the stored
    text; the listing shows the one a read serves, numbered as knowledge.get numbers it,
    and counts no line gone."""
    page = AddedRowsPage(namespace=NS, documents=["drive://eng/hidden"])
    out = await speaker_preview.speaker_preview(_input(added_rows=[page]), caller=None)
    [row] = out.added_rows
    assert [(x.line, x.text) for x in row.lines] == [(3, f"owner: {EMAIL}")]
    assert (row.lines_gone, row.gone_line) == (0, "")
    recorded = world.item_store[(PREVIEW_ID, speaker_items.PREVIEW_ADDED, NS, "drive://eng/hidden")]
    assert len(json.loads(recorded)["line_sha256"]) == 2


async def test_a_copy_every_read_withholds_is_answered_missing_and_never_listed(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    page = AddedRowsPage(namespace=NS, documents=[COPY])
    monkeypatch.setattr(sys.modules[__name__], "WITHHELD", {COPY})
    out = await speaker_preview.speaker_preview(_input(added_rows=[page]), caller=None)
    assert out.added_rows == []
    assert [(u.key, u.reason) for u in out.added_unrecorded] == [(COPY, "missing")]
    # Recorded while its source was verified, then withheld: left out of the list, as a
    # key sent now answers missing, while the hash still covers it.
    monkeypatch.setattr(sys.modules[__name__], "WITHHELD", set())
    await speaker_preview.speaker_preview(_input(added_rows=[page]), caller=None)
    monkeypatch.setattr(sys.modules[__name__], "WITHHELD", {COPY})
    out = await speaker_preview.speaker_preview(_input(), caller=None)
    assert (out.added_rows, out.added_rows_total) == ([], 1)


async def test_a_row_carrying_a_removal_the_caller_does_not_hold_is_answered_missing(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A document or memory of the namespace whose removal the caller does not hold is
    left out of every read the caller makes, as knowledge.get and memory.get_by_id leave
    it out: it answers as a missing one, so the call tells nothing of it, and once
    recorded by a caller who held the removal it is left out of this one's list and
    count, its address never named, while the hash still covers it. Deleted since, it is
    judged by the removals the record kept, never listed as gone."""

    async def unheld(org: str, targets: tuple[str, ...] | None) -> label_scope.LabelScope:
        return label_scope.LabelScope(targets=targets, unheld={NS: (ENTRY,)})

    pages = [AddedRowsPage(namespace=NS, documents=[REMOVED], memories=[REMOVED_MEMORY])]
    monkeypatch.setattr(label_scope, "_loader", unheld)
    out = await speaker_preview.speaker_preview(_input(added_rows=pages), caller=None)
    assert out.added_rows == []
    assert [(u.key, u.reason) for u in out.added_unrecorded] == [
        (REMOVED, "missing"),
        (REMOVED_MEMORY, "missing"),
    ]
    # Recorded by a caller who holds the removal, then listed to one who does not.
    monkeypatch.setattr(label_scope, "_loader", None)
    held = (await speaker_preview.speaker_preview(_input(added_rows=pages), caller=None)).added_rows
    assert [(r.key, [x.line for x in r.lines]) for r in held] == [
        (REMOVED_MEMORY, [1]),
        (REMOVED, [1]),
    ]
    monkeypatch.setattr(label_scope, "_loader", unheld)
    out = await speaker_preview.speaker_preview(_input(), caller=None)
    assert (out.added_rows, out.added_rows_total) == ([], 0)
    assert REMOVED not in out.model_dump_json() and REMOVED_MEMORY not in out.model_dump_json()
    # The record keeps the removals each head carried, which a receipt's reader must hold.
    recorded = {
        key: json.loads(v)["reach_removed"]
        for (pid, kind, _ns, key), v in world.item_store.items()
        if (pid, kind) == (PREVIEW_ID, speaker_items.PREVIEW_ADDED)
    }
    assert recorded == {REMOVED: [ENTRY], REMOVED_MEMORY: [ENTRY]}
    # Deleted since: no live head is read, and the recorded removals still leave it out.
    monkeypatch.setattr(sys.modules[__name__], "GONE", {REMOVED, REMOVED_MEMORY})
    out = await speaker_preview.speaker_preview(_input(), caller=None)
    assert (out.added_rows, out.added_rows_total) == ([], 0)
    # A caller who holds the removal is shown each one gone.
    monkeypatch.setattr(label_scope, "_loader", None)
    out = await speaker_preview.speaker_preview(_input(), caller=None)
    assert [(r.key, r.lines, r.lines_gone, r.gone_line) for r in out.added_rows] == [
        (REMOVED_MEMORY, [], 1, ar.NO_LINE_LEFT),
        (REMOVED, [], 1, ar.NO_LINE_LEFT),
    ]


async def test_a_memory_id_sent_with_no_namespace_answers_as_sent_whatever_holds_it(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A memory id sent with no namespace whose row the caller's label scope withholds, one
    deleted since the search, and one no namespace holds get the same entry but for the
    key: under '', as each was sent, so the answer names no namespace that holds a row the
    caller is not shown."""

    async def unheld(org: str, targets: tuple[str, ...] | None) -> label_scope.LabelScope:
        return label_scope.LabelScope(targets=targets, unheld={NS: (ENTRY,)})

    monkeypatch.setattr(label_scope, "_loader", unheld)
    monkeypatch.setattr(sys.modules[__name__], "GONE", {MEMORY})
    nowhere = "22222222-2222-4222-8222-222222222222"
    page = AddedRowsPage(memories=[REMOVED_MEMORY, MEMORY, nowhere])
    out = await speaker_preview.speaker_preview(_input(added_rows=[page]), caller=None)
    assert out.added_rows == []
    answered = {u.key: u.model_dump(exclude={"key"}) for u in out.added_unrecorded}
    assert answered.keys() == {REMOVED_MEMORY, MEMORY, nowhere}
    assert answered[REMOVED_MEMORY] == answered[MEMORY] == answered[nowhere]
    assert answered[nowhere]["namespace"] == ""
    assert NS not in out.model_dump_json(include={"added_unrecorded"})


async def test_the_added_rows_are_listed_a_page_at_a_time(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ar, "ADDED_LISTED", 1)
    first = await speaker_preview.speaker_preview(_input(added_rows=PAGES), caller=None)
    assert [r.key for r in first.added_rows] == [MEMORY]
    assert first.added_next is not None
    assert first.added_next.op == "erasure.speaker_preview"
    cursor = first.added_next.arguments["added_cursor"]
    world.item_reads.clear()
    second = await speaker_preview.speaker_preview(_input(added_cursor=cursor), caller=None)
    assert [r.key for r in second.added_rows] == ["drive://eng/sheet"]
    assert second.added_next is None
    # A page past the first answers no hash and reads only its own rows: the first call's
    # hash covers every row, and a client following every page reads the record once.
    assert first.preview_sha256 and second.preview_sha256 == ""
    assert second.added_rows_total == first.added_rows_total == 2
    assert [limit for kind, _ns, limit in world.item_reads if kind == "preview_added"] == [
        ar.ADDED_LISTED + 1
    ]


async def test_a_call_lists_one_page_and_its_cursor_names_no_row(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Rows recorded by a caller who reads more: one carrying a removal this caller does
    not hold, and one of a namespace it does not read. A call reads the record on past
    the rows the caller is not shown until a shown row follows its page or the record
    ends, so they fill no page, end none and place no cursor, and its cursor, sealed,
    names no row to whoever holds it. Every row the caller is shown is listed once."""

    async def unheld(org: str, targets: tuple[str, ...] | None) -> label_scope.LabelScope:
        return label_scope.LabelScope(targets=targets, unheld={NS: (ENTRY,)})

    page = AddedRowsPage(namespace=NS, documents=[REMOVED], memories=[MEMORY])
    monkeypatch.setattr(label_scope, "_loader", None)
    await speaker_preview.speaker_preview(_input(added_rows=[page]), caller=None)
    unread, gone = ("hr", "drive://hr/review"), ("ops", "drive://ops/plan")
    for ns, key in (unread, gone):
        value = {"kind": "document", "label": "erased_whole", "line_sha256": []}
        world.item_store[(PREVIEW_ID, speaker_items.PREVIEW_ADDED, ns, key)] = json.dumps(value)
    monkeypatch.setattr(label_scope, "_loader", unheld)
    monkeypatch.setattr(ar, "ADDED_LISTED", 1)
    # In record order: MEMORY (listed), REMOVED (a removal this caller does not hold),
    # hr's (a namespace it does not read), ops's (listed, gone since).
    pages: list[list[tuple[str, str]]] = []
    totals: list[int] = []
    cursors: list[str] = []
    world.item_reads.clear()
    out = await speaker_preview.speaker_preview(_input(), caller=None)
    while True:
        pages.append([(r.namespace, r.key) for r in out.added_rows])
        totals.append(out.added_rows_total)
        if out.added_next is None:
            break
        cursors.append(out.added_next.arguments["added_cursor"])
        out = await speaker_preview.speaker_preview(_input(added_cursor=cursors[-1]), caller=None)
    assert pages == [[(NS, MEMORY)], [gone]]
    # Each call reads on past the hidden rows, each read on four times the rows of the
    # one before; the first also reads the record to hash it, a later one counts it.
    page_reads = [limit for kind, _ns, limit in world.item_reads if kind == "preview_added"]
    read = ar.ADDED_LISTED + 1
    assert page_reads == [read, 4 * read, speaker_added.BATCH, read, 4 * read]
    assert [kind for kind, _ns, _n in world.item_reads if kind.endswith(":counts")] == [
        "preview_added:counts"
    ]
    for cursor in cursors:
        opened = base64.urlsafe_b64decode(cursor)
        for named in (REMOVED, "drive://hr", MEMORY):
            assert named not in cursor and named.encode() not in opened
    # The count takes the rows the caller is shown, on the call that hashes the record and
    # on the one that only lists, and none of the two it is not shown.
    assert totals == [2, 2]


async def test_a_cursor_opens_only_for_its_preview_and_purpose(world: World) -> None:
    def sealed(preview_id: str) -> str:
        held = [*speaker_added._cursor_scope(ORG, preview_id), None]
        return seal_handle(speaker_added._LIST_CURSOR, json.dumps(held))

    listed = sealed(PREVIEW_ID)
    elsewhere = sealed("44444444-4444-4444-8444-444444444444")
    await speaker_preview.speaker_preview(_input(added_cursor=listed), caller=None)
    for cursor in (elsewhere, "bm90IGEgY3Vyc29y"):
        with pytest.raises(ValidationError, match="cursor is not one this op issued"):
            await speaker_preview.speaker_preview(_input(added_cursor=cursor), caller=None)
    with pytest.raises(ValidationError, match="cursor is not one this op issued"):
        await speaker_preview.speaker_preview(_input(carried_cursor=listed), caller=None)


async def test_a_continuation_with_other_identifiers_is_a_mismatch(world: World) -> None:
    other = SpeakerIdentifiersInput(emails=["ben@example.com"])
    with pytest.raises(ValidationError) as e:
        await speaker_preview.speaker_preview(_input(identifiers=other), caller=None)
    assert e.value.extra["reason"] == "preview_mismatch"


async def test_a_continuation_that_does_not_reach_every_searched_namespace_is_a_mismatch(
    world: World,
) -> None:
    with pytest.raises(ValidationError) as e:
        await speaker_preview.speaker_preview(_input(namespaces=["sales"]), caller=None)
    assert e.value.extra["reason"] == "preview_mismatch"


async def test_an_org_wide_continuation_admits_the_namespaces_its_record_answered(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An org-wide preview also answered a repository namespace whose change history holds
    the person's rows and no discussion document, which S0 does not find: a continuation
    admits each namespace the record answered by the first call's scope and the caller's
    view, by name alone, reading no S0, takes added rows and lists the next page. A
    namespace the caller's view hides since is a mismatch."""
    code = "code-app"
    record = speaker_added.PersonRecord(
        at=naive_utc_now(),
        digest=speaker_added.identifiers_digest(ORG, [EMAIL], [], [], []),
        person=sm.HashedPerson(ORG, frozenset(), frozenset(), frozenset()),
        forms=FORMS,
        parts={NS: "p", code: "q"},
    )
    kind, ns, key, value = record.item()
    world.item_store[(PREVIEW_ID, kind, ns, key)] = value
    hidden: set[str] = set()
    admitted: list[list[str]] = []

    async def every_namespace_scope(org: str) -> auth_context.OrgScopeFilter:
        return auth_context.OrgScopeFilter(accessible=True, where="", params={})

    async def admit(scope: auth_context.OrgScopeFilter, names: Sequence[str]) -> list[str]:
        admitted.append(list(names))
        return list(names)

    async def discussion_namespaces(org: str, **kw: Any) -> list[str]:
        raise AssertionError("a continuation reads no S0")

    async def view(auth: AuthInfo, org: str, **kw: Any) -> OrgWideView:
        return OrgWideView(frozenset(hidden), None)

    monkeypatch.setattr(auth_context, "every_namespace_scope", every_namespace_scope)
    monkeypatch.setattr(auth_context, "admitted", admit)
    monkeypatch.setattr(docs, "discussion_namespaces", discussion_namespaces)
    monkeypatch.setattr(org_view, "org_wide_view", view)
    monkeypatch.setattr(authz, "org_reach", lambda auth, org: True)
    monkeypatch.setattr(ar, "ADDED_LISTED", 1)
    admin = AuthInfo(
        subject="dana",
        org=ORG,
        namespaces=("*",),
        roles=(Role.ORG_ADMIN,),
        is_service_account=False,
    )
    star = {"namespaces": ["*"]}
    out = await speaker_preview.speaker_preview(_input(**star, added_rows=PAGES), caller=admin)
    assert [r.key for r in out.added_rows] == [MEMORY] and out.added_next is not None
    following = out.added_next.arguments
    rest = await speaker_preview.speaker_preview(
        _input(**star, added_cursor=following["added_cursor"]), caller=admin
    )
    assert [r.key for r in rest.added_rows] == ["drive://eng/sheet"]
    assert admitted == [[code, NS], [code, NS]]
    hidden.add(code)
    with pytest.raises(ValidationError) as e:
        await speaker_preview.speaker_preview(_input(**star), caller=admin)
    assert e.value.extra["reason"] == "preview_mismatch"


def test_a_continuation_names_the_preview_it_adds_to() -> None:
    for cursor in ("added_cursor", "carried_cursor"):
        with pytest.raises(ValueError, match=f"{cursor} continues a preview"):
            ErasureSpeakerPreviewInput(
                org=ORG,
                namespaces=[NS],
                identifiers=SpeakerIdentifiersInput(emails=[EMAIL]),
                **{cursor: "c"},
            )
    assert sw.PREVIEW_ID == PREVIEW_ID


def _completed_erasure(monkeypatch: pytest.MonkeyPatch, copied: Sequence[Any]) -> Any:
    """The full preview world, with a completed erasure of `eng` whose copy of its record
    holds the `copied` added rows; its caller reads `eng` alone. Its stored scope leaves
    out `vault/drive://vault/plan`."""
    from tests.unit import test_speaker_preview as full

    full.install_world(monkeypatch)
    scope = json.loads(sw.stored(sw.request(preview_id=PREVIEW_ID), org=full.ORG))
    scope["added_left_out"] = ["vault/drive://vault/plan"]
    row = {
        "org": full.ORG,
        "scope_type": "speaker",
        "status": "completed",
        "requested_at": naive_utc_now(),
        "scope_value": json.dumps(scope),
    }

    async def fetch(erasure_id: str) -> dict[str, Any] | None:
        return row if erasure_id == sw.ERASURE_ID else None

    async def items_page(org: str, record_id: str, kind: str, after: Any, limit: int) -> Any:
        found = record_id == sw.ERASURE_ID and kind == speaker_items.PREVIEW_ADDED
        return list(copied) if found and after is None else []

    async def row_reach(org: str, ns: str, role: Any = None) -> bool:
        return ns == "eng"

    async def served_heads(org: str, ns: str, uris: Sequence[str], **kw: Any) -> dict[str, Any]:
        return {}

    async def namespaces_for_ids(
        org: str, ids: Sequence[str], *a: Any
    ) -> tuple[dict[str, str], bool]:
        return {}, False  # no id is held in a namespace the caller reads

    monkeypatch.setattr(erasure_ledger, "fetch_request_status", fetch)
    monkeypatch.setattr(speaker_items, "items_page", items_page)
    monkeypatch.setattr(authz, "row_reach", row_reach)
    monkeypatch.setattr(docs, "served_heads", served_heads)
    monkeypatch.setattr(id_namespace, "namespaces_for_ids", namespaces_for_ids)
    return full


async def test_preview_again_names_no_carried_row_the_caller_does_not_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A completed erasure of `eng` also erased rows in `vault`. A namespace admin of `eng`
    who does not read `vault` previews it again: the carried rows of `vault`, and one of
    `eng` gone since, are neither recorded nor named anywhere in the answer."""
    vault_doc, vault_memory, gone = "drive://vault/plan", MIRRORED, "drive://eng/gone"
    full = _completed_erasure(
        monkeypatch,
        [
            (speaker_items.PREVIEW_ADDED, "eng", gone, json.dumps({"kind": "document"})),
            (speaker_items.PREVIEW_ADDED, "vault", vault_doc, json.dumps({"kind": "document"})),
            (speaker_items.PREVIEW_ADDED, "vault", vault_memory, json.dumps({"kind": "memory"})),
        ],
    )
    out = await speaker_preview.speaker_preview(
        full._input(from_erasure=sw.ERASURE_ID), caller=full.NS_ADMIN
    )
    answer = out.model_dump_json()
    assert out.added_unrecorded == [] and out.added_rows == []
    for named in ("vault", vault_doc, vault_memory, gone):
        assert named not in answer


async def test_a_key_sent_with_no_namespace_names_no_carried_row_of_the_same_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The call also sends, in a page with no namespace, the keys of the carried rows of
    `vault`, which the caller does not read: each is answered as a key no namespace holds,
    never under `vault`, so the answer confirms nothing of that namespace."""
    doc, memory = "drive://acme/plan", MIRRORED
    full = _completed_erasure(
        monkeypatch,
        [
            (speaker_items.PREVIEW_ADDED, "vault", doc, json.dumps({"kind": "document"})),
            (speaker_items.PREVIEW_ADDED, "vault", memory, json.dumps({"kind": "memory"})),
        ],
    )
    page = AddedRowsPage(memories=[doc, memory])
    out = await speaker_preview.speaker_preview(
        full._input(from_erasure=sw.ERASURE_ID, added_rows=[page]), caller=full.NS_ADMIN
    )
    assert out.added_rows == []
    assert [(u.namespace, u.key, u.reason) for u in out.added_unrecorded] == [
        ("", memory, "missing"),
        ("", doc, "missing"),
    ]
    assert "vault" not in out.model_dump_json()


async def test_a_first_call_carries_no_more_pages_than_its_own_leave(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A first call of Preview again resolves at most MAX_ADDED_PAGES pages, its own
    `added_rows` first: the carried rows past them are left for `carried_next`, which
    continues the same record after the last row carried."""
    full = _completed_erasure(
        monkeypatch,
        [
            (speaker_items.PREVIEW_ADDED, "eng", key, json.dumps({"kind": "document"}))
            for key in ("drive://eng/a", "drive://eng/b")
        ],
    )
    monkeypatch.setattr(ar, "ADDED_PAGE_KEYS", 1)
    monkeypatch.setattr(ar, "MAX_ADDED_PAGES", 2)
    page = AddedRowsPage(memories=[MEMORY])
    out = await speaker_preview.speaker_preview(
        full._input(from_erasure=sw.ERASURE_ID, added_rows=[page]), caller=full.NS_ADMIN
    )
    assert out.carried_next is not None
    arguments = out.carried_next.arguments
    assert arguments["preview_id"] == out.preview_id and "from_erasure" not in arguments
    scope = speaker_added._carry_scope(full.ORG, out.preview_id)
    cursor = arguments["carried_cursor"]
    opened = speaker_added._opened(speaker_added._CARRY_CURSOR, scope, cursor, 2)
    assert opened == [sw.ERASURE_ID, ["eng", "drive://eng/a"]]


def _carrying(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    copied: dict[tuple[str, str], str],
    left_out: list[str],
) -> NextCall:
    """A completed erasure whose copy of its record holds the `copied` rows, (namespace,
    key) -> kind, and whose stored scope leaves out `left_out`; the call that carries its
    first rows into PREVIEW_ID's record."""
    for (ns, key), kind in copied.items():
        value = json.dumps({"kind": kind})
        world.item_store[(sw.ERASURE_ID, speaker_items.PREVIEW_ADDED, ns, key)] = value
    scope = json.loads(sw.stored(sw.request(preview_id=PREVIEW_ID), org=ORG))
    scope["added_left_out"] = left_out
    row = {
        "org": ORG,
        "scope_type": "speaker",
        "status": "completed",
        "requested_at": naive_utc_now(),
        "scope_value": json.dumps(scope),
    }

    async def fetch(erasure_id: str) -> dict[str, Any] | None:
        return row if erasure_id == sw.ERASURE_ID else None

    async def row_in_scope(*a: Any, **kw: Any) -> bool:
        return True

    monkeypatch.setattr(erasure_ledger, "fetch_request_status", fetch)
    monkeypatch.setattr(authz, "row_in_scope", row_in_scope)
    start = speaker_added.Carried(sw.ERASURE_ID, [], (), None, more=True)
    call = speaker_added.carry_call(ORG, PREVIEW_ID, {}, start)
    assert call is not None
    return call


async def test_a_completed_erasures_rows_are_carried_a_call_at_a_time(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each call that follows `carried_next` carries the next MAX_ADDED_PAGES pages of the
    erasure's rows into the record, until none is left. A carried row the caller does not
    read, or that no longer names the person, is neither recorded nor named, and the last
    call's leave-outs and hash cover every row carried."""
    copied = {
        (NS, MEMORY): "memory",
        (NS, "drive://eng/plain"): "document",
        (NS, "drive://eng/sheet"): "document",
        ("hr", "drive://hr/review"): "document",
    }
    left_out = [ar.token(NS, MEMORY), ar.token(NS, "drive://eng/sheet")]
    call: NextCall | None = _carrying(world, monkeypatch, copied, left_out)
    monkeypatch.setattr(ar, "ADDED_PAGE_KEYS", 1)
    monkeypatch.setattr(ar, "MAX_ADDED_PAGES", 2)
    recorded: list[set[str]] = []
    while call is not None:
        out = await speaker_preview.speaker_preview(
            _input(carried_cursor=call.arguments["carried_cursor"]), caller=None
        )
        recorded.append(
            {
                k
                for (pid, kind, _ns, k) in world.item_store
                if (pid, kind) == (PREVIEW_ID, "preview_added")
            }
        )
        call = out.carried_next
    # The first call carries MEMORY and the plain document, the second the sheet and hr's.
    assert recorded == [{MEMORY}, {MEMORY, "drive://eng/sheet"}]
    assert out.added_unrecorded == []
    assert out.added_left_out == left_out
    part, total = await speaker_added.added_part(ORG, PREVIEW_ID)
    assert out.preview_sha256 == sm.preview_sha256({NS: "p", ar.ADDED_PART: part or ""})
    assert total == 2 and "drive://hr" not in out.model_dump_json()


async def test_a_carried_leave_out_names_no_row_the_caller_is_not_shown(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A caller who reads `hr` added hr's review to the same record, and another added a
    copy whose source has been unverified since; the erasure being carried left both rows
    out. This caller does not read `hr`, and every read withholds the copy now: its
    answer's leave-outs name only rows its listing shows."""
    review = ("hr", "drive://hr/review")
    value = json.dumps({"kind": "document", "label": "erased_whole", "line_sha256": []})
    for row in (review, (NS, COPY)):
        world.item_store[(PREVIEW_ID, speaker_items.PREVIEW_ADDED, *row)] = value
    monkeypatch.setattr(sys.modules[__name__], "WITHHELD", {COPY})
    left_out = [ar.token(NS, MEMORY), ar.token(*review), ar.token(NS, COPY)]
    call = _carrying(world, monkeypatch, {(NS, MEMORY): "memory"}, left_out)
    out = await speaker_preview.speaker_preview(
        _input(carried_cursor=call.arguments["carried_cursor"]), caller=None
    )
    assert out.added_left_out == [ar.token(NS, MEMORY)]
    answer = out.model_dump_json()
    assert "drive://hr" not in answer and COPY not in answer


async def test_a_namespace_whose_holds_could_not_be_read_refuses_the_call(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An added document is never labelled without its holds: a first call and a call with
    `preview_id` that add one answer 503 HOLDS_UNREADABLE, as a namespace block of the
    preview does, never a bare server error."""

    async def held_set(org: str, ns: str) -> HeldSet:
        raise HoldsUnreadable("ReadTimeout")

    monkeypatch.setattr(legal_holds, "held_set", held_set)
    page = AddedRowsPage(namespace=NS, documents=["drive://eng/sheet"])
    with pytest.raises(HoldsUnreadableError) as e:
        await speaker_preview.speaker_preview(_input(added_rows=[page]), caller=None)
    assert (e.value.code, e.value.status_code) == ("HOLDS_UNREADABLE", 503)
    fresh = "44444444-4444-4444-8444-444444444444"
    with pytest.raises(HoldsUnreadableError):
        await speaker_preview._person_and_added(
            _input(preview_id=None, added_rows=[page]),
            None,
            (fresh, speaker_items.PreviewWriter(ORG, fresh)),
            sm.ClearPerson.of([EMAIL], [], []),
            _NO_IDS,
            [],
            None,
        )


async def test_a_first_call_labels_its_added_rows_after_its_own_rows_are_written(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A first call's blocks gather their rows in the record's writer, which writes them
    in batches. A derived row the preview recorded, which the search also found, is
    covered by its selection, as it is through a call with `preview_id`."""
    fresh, sheet = "44444444-4444-4444-8444-444444444444", "drive://eng/sheet"
    record = speaker_items.PreviewWriter(ORG, fresh)
    derived = derived_rows.document_key(NS, sheet)
    await record.add([(speaker_items.PREVIEW_DERIVED, NS, derived, "{}"), record.marker(NS)])

    async def row_in_scope(*a: Any, **kw: Any) -> bool:
        return True

    monkeypatch.setattr(authz, "row_in_scope", row_in_scope)
    page = AddedRowsPage(namespace=NS, documents=[sheet])
    out = await speaker_preview._person_and_added(
        _input(preview_id=None, added_rows=[page]),
        None,
        (fresh, record),
        sm.ClearPerson.of([EMAIL], [], []),
        _NO_IDS,
        [],
        None,
    )
    [row] = out["added_rows"]
    # A leave-out of a covered row would change nothing: the row says it is not erased.
    assert (row.key, row.label, row.erases) == (sheet, "covered_by_selection", False)


# A derived row's sources as the preview records them: a listed item, one of the person's
# copies behind a mirror line, or both.
_LISTED = [[NS, "drive://eng/notes"]]
_COPIES = [[MIRROR, "drive://acme/standup-copy"]]
_BOTH = _COPIES + _LISTED


@pytest.mark.parametrize(
    ("state", "sources", "from_copies", "label"),
    [
        ("kept", _LISTED, False, "covered_by_selection"),
        ("listed", _LISTED, False, "covered_by_selection"),
        ("listed", _BOTH, False, "covered_by_selection"),
        (speaker_derived.HIDDEN_PER_ITEM, _BOTH, False, "erased_whole"),
        (speaker_derived.MIRRORED, _COPIES, False, "erased_whole"),
        ("listed", _COPIES, True, "erased_whole"),
        ("kept", _COPIES, True, "erased_whole"),
        ("listed", _BOTH, True, "erased_whole"),
    ],
)
async def test_a_row_hidden_or_resting_on_copies_covers_no_added_row(
    world: World, state: str, sources: list[list[str]], from_copies: bool, label: str
) -> None:
    """A document of a namespace the requester reads, which the preview recorded as a
    derived row the per-item check hides (per-item only through a copy among its sources),
    as one whose basis rests on the person's copies behind a mirror line (built only from
    them, or quoting the person in a copy and in none of its listed items), which a
    confirmation that leaves their lines keeps, or which an earlier build recorded
    `mirrored`, covers no added row of its key: the key is labelled as one the preview
    never recorded, so the label tells nothing of the hidden row, and `speaker.added`
    erases it whole whatever lines the request includes. A recorded row the requester is
    shown, or one the confirmation keeps, with a basis on a listed source still covers
    it."""
    sheet = "drive://eng/sheet"
    unrecorded = await speaker_preview.speaker_preview(
        _input(added_rows=[AddedRowsPage(namespace=NS, documents=[sheet])]), caller=None
    )
    recorded: dict[str, Any] = {
        "kind": "document",
        "state": state,
        "basis": "quotes",
        "sources": sources,
    }
    if from_copies:
        recorded[speaker_derived.FROM_COPIES] = True
    world.item_store[
        (PREVIEW_ID, speaker_items.PREVIEW_DERIVED, NS, derived_rows.document_key(NS, sheet))
    ] = speaker_items.dumps(recorded)
    out = await speaker_preview.speaker_preview(
        _input(added_rows=[AddedRowsPage(namespace=NS, documents=[sheet])]), caller=None
    )
    [row] = out.added_rows
    assert (row.key, row.label) == (sheet, label)
    uncovered = from_copies or state in speaker_derived.NOT_COVERING
    assert (label in ar.ERASING) is uncovered
    if uncovered:
        assert out.added_rows == unrecorded.added_rows


async def test_documents_are_read_a_page_at_a_time(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    read: list[int] = []
    heads = docs.derived_heads

    async def derived_heads(org: str, ns: str, uris: Sequence[str]) -> dict[str, Any]:
        read.append(len(uris))
        return await heads(org, ns, uris)

    monkeypatch.setattr(docs, "derived_heads", derived_heads)
    monkeypatch.setattr(speaker_added, "PAGE", 1)
    page = AddedRowsPage(
        namespace=NS, documents=["drive://eng/sheet", "drive://eng/plain", "drive://eng/hidden"]
    )
    out = await speaker_preview.speaker_preview(_input(added_rows=[page]), caller=None)
    assert [r.key for r in out.added_rows] == ["drive://eng/hidden", "drive://eng/sheet"]
    # One page's read to resolve each key, then one for each of the two rows listed.
    assert read == [1, 1, 1, 1, 1]
