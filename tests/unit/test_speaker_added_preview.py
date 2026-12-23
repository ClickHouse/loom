"""A person preview's rows added from the identifier search: a call with `preview_id`
reads each added key's current text again and records it with a label, never trusting
the line the search's file showed; a key the caller cannot read and one that does not
exist answer the same `missing`; a row whose text names the person on no line answers
`no_match`; the record's added rows are listed a page at a time with the lines that
match now, and the preview's hash covers them.

A defect these fail on: a forged or stale line listed, an unreadable key told apart from
a missing one, a continuation with other identifiers accepted, an added row the hash
does not cover, or a page that cannot be followed."""

from __future__ import annotations

from collections.abc import Sequence
from types import SimpleNamespace
from typing import Any

import pytest

from server.auth import authz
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
from server.erasure.store import added_rows as added_store
from server.erasure.store import speaker_items
from server.knowledge.app import legal_holds
from server.knowledge.app import speaker_documents as docs
from server.knowledge.domain.legal_holds import HeldSet
from server.memory.app import id_namespace
from tests.unit import speaker_world as sw
from tests.unit.speaker_world import EMAIL, NS, ORG, PREVIEW_ID, World

FORMS = keep_out.form_sha256(ORG, keep_out.Identifiers(emails=[EMAIL]), [])
MEMORY = "11111111-1111-4111-8111-111111111111"
TEXTS = {
    (NS, "drive://eng/sheet"): f"budget\nowner: {EMAIL}\nreply: thanks",
    (NS, "drive://eng/plain"): "nothing about anyone",
    ("hr", "drive://hr/review"): f"owner: {EMAIL}",
}


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> World:
    w = World().install(monkeypatch)

    async def write_preview(org: str, preview_id: str, rows: Any, **_: Any) -> None:
        for kind, ns, key, value in rows:
            w.item_store[(preview_id, kind, ns, key)] = value

    async def row_reach(org: str, ns: str, role: Any = None) -> bool | None:
        return ns != "hr"

    async def derived_heads(org: str, ns: str, uris: Sequence[str]) -> dict[str, Any]:
        return {
            u: SimpleNamespace(content=TEXTS[(ns, u)], revision=3, tags=["source:drive"])
            for u in uris
            if (ns, u) in TEXTS
        }

    async def held_set(org: str, ns: str) -> HeldSet:
        return HeldSet({}, {})

    async def held_documents(org: str, ns: str, uris: Sequence[str], **kw: Any) -> Any:
        return {}

    async def namespaces_for_ids(org: str, ids: Sequence[str], *a: Any) -> dict[str, str]:
        return {i: NS for i in ids if i == MEMORY}

    async def memory_heads(org: str, pairs: Sequence[tuple[str, str]]) -> dict[Any, Any]:
        # A high-sensitivity row: matched by its key alone, listed without its value.
        key = f"contact {EMAIL}"
        head = added_store.AddedMemory(NS, "agent", "-", "-", key, MEMORY, 2, "v", True, False)
        return {p: head for p in pairs if p == (NS, MEMORY)}

    async def load_current(org: str, ns: str, uris: Sequence[str]) -> dict[str, Any]:
        return {}

    monkeypatch.setattr(speaker_items, "write_preview", write_preview)
    monkeypatch.setattr(authz, "row_reach", row_reach)
    monkeypatch.setattr(docs, "derived_heads", derived_heads)
    monkeypatch.setattr(docs, "load_current", load_current)
    monkeypatch.setattr(legal_holds, "held_set", held_set)
    monkeypatch.setattr(legal_holds, "held_documents", held_documents)
    monkeypatch.setattr(id_namespace, "namespaces_for_ids", namespaces_for_ids)
    monkeypatch.setattr(added_store, "memory_heads", memory_heads)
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
    part = await speaker_added.added_part(ORG, PREVIEW_ID)
    assert out.preview_sha256 == sm.preview_sha256({NS: "p", ar.ADDED_PART: part or ""})
    assert out.added_rows_total == 2 and out.added_next is None


async def test_a_listed_line_is_the_current_text_never_the_files(world: World) -> None:
    await speaker_preview.speaker_preview(_input(added_rows=PAGES[:1]), caller=None)
    TEXTS[(NS, "drive://eng/sheet")] = "budget\nreply: thanks"
    try:
        out = await speaker_preview.speaker_preview(_input(), caller=None)
    finally:
        TEXTS[(NS, "drive://eng/sheet")] = f"budget\nowner: {EMAIL}\nreply: thanks"
    [sheet] = out.added_rows
    assert (sheet.lines, sheet.lines_gone) == ([], 1)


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


def test_a_continuation_names_the_preview_it_adds_to() -> None:
    with pytest.raises(ValueError, match="added_cursor continues a preview"):
        ErasureSpeakerPreviewInput(
            org=ORG,
            namespaces=[NS],
            identifiers=SpeakerIdentifiersInput(emails=[EMAIL]),
            added_cursor="c",
        )
    assert sw.PREVIEW_ID == PREVIEW_ID
