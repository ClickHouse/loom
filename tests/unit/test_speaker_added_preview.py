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
namespaces accepted, a row listed to a caller who no longer reads its namespace, a first
call's added row labelled before the call's own rows are written, an added row the hash
does not cover, or a page that cannot be followed."""

from __future__ import annotations

import json
import sys
from collections.abc import Sequence
from types import SimpleNamespace
from typing import Any

import pytest

from server.auth import authz
from server.core import label_scope
from server.core.datetimes import naive_utc_now
from server.core.errors import ValidationError
from server.erasure.api.models_speaker import (
    AddedRowsPage,
    ErasureSpeakerPreviewInput,
    SpeakerIdentifiersInput,
)
from server.erasure.app import speaker_added, speaker_preview
from server.erasure.domain import added_rows as ar
from server.erasure.domain import keep_out
from server.erasure.domain import speaker_match as sm
from server.erasure.store import derived_rows, speaker_items
from server.erasure.store import ledger as erasure_ledger
from server.knowledge.app import copy_freshness, legal_holds
from server.knowledge.app import speaker_documents as docs
from server.knowledge.domain import hidden_text
from server.knowledge.domain.legal_holds import HeldSet
from server.memory.app import id_namespace
from server.memory.store import reads as memory_reads
from tests.unit import speaker_world as sw
from tests.unit.speaker_world import EMAIL, NS, ORG, PREVIEW_ID, World

FORMS = keep_out.form_kinds(ORG, keep_out.Identifiers(emails=[EMAIL]), [])
MEMORY = "11111111-1111-4111-8111-111111111111"
MIRRORED = "33333333-3333-4333-8333-333333333333"
# A memory of the namespace carrying a removal, as REMOVED below.
REMOVED_MEMORY = "55555555-5555-4555-8555-555555555555"
# The namespace that holds each memory id: MIRRORED's is a mirror's.
HOLDERS = {MEMORY: NS, MIRRORED: "acl-0123456789abcdef01234567", REMOVED_MEMORY: NS}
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

    async def namespaces_for_ids(org: str, ids: Sequence[str], *a: Any) -> dict[str, str]:
        return {i: HOLDERS[i] for i in ids if i in HOLDERS}

    async def written_heads_by_ids(
        org: str, ns: str, ids: Sequence[str], **kw: Any
    ) -> dict[str, Any]:
        # A high-sensitivity row: matched by its key alone, listed without its value.
        def head(memory_id: str) -> SimpleNamespace:
            return SimpleNamespace(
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
    monkeypatch.setattr(memory_reads, "written_heads_by_ids", written_heads_by_ids)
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


PAGES = [
    AddedRowsPage(namespace=NS, documents=["drive://eng/sheet", "drive://eng/plain"]),
    AddedRowsPage(namespace="hr", documents=["drive://hr/review", "drive://hr/none"]),
    AddedRowsPage(memories=[MEMORY, "22222222-2222-4222-8222-222222222222"]),
]


async def test_each_key_is_read_again_and_labelled_or_answered(world: World) -> None:
    out = await speaker_preview.speaker_preview(_input(added_rows=PAGES), caller=None)
    assert out.continued and out.namespaces == []
    assert [(r.namespace, r.key, r.label, r.synced) for r in out.added_rows] == [
        (NS, MEMORY, "erased_whole", False),
        (NS, "drive://eng/sheet", "erased_whole", True),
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


async def test_a_memory_id_a_mirror_holds_is_answered_missing(world: World) -> None:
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
    mirror = HOLDERS[MIRRORED]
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
    # The record still holds both rows: the hash covers what was recorded.
    assert out.added_rows_total == 2


async def test_a_listed_line_is_the_current_text_never_the_files(world: World) -> None:
    await speaker_preview.speaker_preview(_input(added_rows=PAGES[:1]), caller=None)
    TEXTS[(NS, "drive://eng/sheet")] = "budget\nreply: thanks"
    try:
        out = await speaker_preview.speaker_preview(_input(), caller=None)
    finally:
        TEXTS[(NS, "drive://eng/sheet")] = f"budget\nowner: {EMAIL}\nreply: thanks"
    [sheet] = out.added_rows
    assert (sheet.lines, sheet.lines_gone) == ([], 1)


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
    assert row.lines_gone == 0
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
    recorded by a caller who held the removal it is left out of this one's list, its
    address never named, while the hash still covers it. Deleted since, it is judged by
    the removals the record kept, never listed as gone."""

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
    assert (out.added_rows, out.added_rows_total) == ([], 2)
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
    assert (out.added_rows, out.added_rows_total) == ([], 2)
    # A caller who holds the removal is shown each one gone.
    monkeypatch.setattr(label_scope, "_loader", None)
    out = await speaker_preview.speaker_preview(_input(), caller=None)
    assert [(r.key, r.lines, r.lines_gone) for r in out.added_rows] == [
        (REMOVED_MEMORY, [], 1),
        (REMOVED, [], 1),
    ]


async def test_the_added_rows_are_listed_a_page_at_a_time(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ar, "ADDED_LISTED", 1)
    first = await speaker_preview.speaker_preview(_input(added_rows=PAGES), caller=None)
    assert [r.key for r in first.added_rows] == [MEMORY]
    assert first.added_next is not None
    assert first.added_next.op == "erasure.speaker_preview"
    cursor = first.added_next.arguments["added_cursor"]
    second = await speaker_preview.speaker_preview(_input(added_cursor=cursor), caller=None)
    assert [r.key for r in second.added_rows] == ["drive://eng/sheet"]
    assert second.added_next is None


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


def test_a_continuation_names_the_preview_it_adds_to() -> None:
    with pytest.raises(ValueError, match="added_cursor continues a preview"):
        ErasureSpeakerPreviewInput(
            org=ORG,
            namespaces=[NS],
            identifiers=SpeakerIdentifiersInput(emails=[EMAIL]),
            added_cursor="c",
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

    async def namespaces_for_ids(org: str, ids: Sequence[str], *a: Any) -> dict[str, str]:
        return {}  # no id is held in a namespace the caller reads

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
    ids = speaker_preview._Ids(
        chat=(),
        stored_in=frozenset(),
        logins=(),
        names={},
        names_unread={},
        repositories={},
        resolved=(),
    )
    page = AddedRowsPage(namespace=NS, documents=[sheet])
    out = await speaker_preview._person_and_added(
        _input(preview_id=None, added_rows=[page]),
        None,
        (fresh, record),
        (sm.ClearPerson.of([EMAIL], [], []), frozenset()),
        ids,
        [],
        None,
    )
    [row] = out["added_rows"]
    assert (row.key, row.label) == (sheet, "covered_by_selection")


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
