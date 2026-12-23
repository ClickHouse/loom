"""`speaker.added`: each kept row the requester added from the identifier search is
recorded with its outcome before its write, then erased by its label and kind: a memory
tombstoned with every version redacted, an upload erased whole, a synced document erased
with its source named, a held one left to its hold, the person's item in a namespace the
preview did not search rewritten without their units, a repository's document purged
below its head and kept, or `erased` once its head names the person no more. A left-out
row or one labelled to stay is never touched; the census counts what an outcome left.

A defect these fail on: a write before its record, a synced document erased as an
upload, a held document erased, a whole item erased where only the person's units go,
or a kept head purged."""

from __future__ import annotations

import json
from collections.abc import Sequence
from types import SimpleNamespace
from typing import Any

import pytest

from server.core.datetimes import naive_utc_now
from server.erasure.app import speaker_added, speaker_saga
from server.erasure.domain import keep_out, scopes
from server.erasure.domain import speaker_match as sm
from server.erasure.store import derived_rows, speaker_items
from server.knowledge.app import document_state, legal_holds
from server.knowledge.app import speaker_documents as docs
from server.knowledge.app.document_state import HeadFacts
from server.knowledge.domain.legal_holds import HeldSet
from server.knowledge.store.document_purge import PurgeResult
from server.memory.app import derived_erasure
from tests.unit import speaker_world as sw
from tests.unit.speaker_world import EMAIL, ERASURE_ID, NS, ORG, PREVIEW_ID, World

FORMS = keep_out.form_sha256(ORG, keep_out.Identifiers(emails=[EMAIL]), [])
MEMORY = "11111111-1111-4111-8111-111111111111"
UPLOAD, SYNCED, HELD = "upload://ops/notes", "drive://ops/sheet", "drive://ops/held"
ITEM, REPO, CLEAR = "zoom://ops/standup", "repo-doc:r1:README.md", "repo-doc:r1:NOTES.md"
LEFT, STAYS = "drive://ops/left", "drive://ops/stays"


def _head(uri: str, *, deleted: bool = False) -> HeadFacts:
    tags = ("source:drive",) if uri.startswith("drive://") else ()
    return HeadFacts(1, deleted, None, "-", f"doc-{uri}", 4, {}, tags)


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> World:
    w = World().install(monkeypatch)
    w.writes: list[str] = []  # type: ignore[attr-defined]
    writes: list[str] = w.writes  # type: ignore[attr-defined]

    async def head_facts(org: str, ns: str, uris: Sequence[str]) -> dict[str, HeadFacts]:
        return {u: _head(u) for u in uris}

    async def held_set(org: str, ns: str) -> HeldSet:
        return HeldSet({}, {HELD: (7,)})

    async def held_documents(org: str, ns: str, uris: Sequence[str], **kw: Any) -> Any:
        return {u: (7,) for u in uris if u == HELD}

    def unrecorded(uris: Sequence[str]) -> str:
        """A write's mark when a row it changes has no outcome recorded yet."""
        ok = all((ERASURE_ID, speaker_added.ITEM, "ops", u) in w.item_store for u in uris)
        return "" if ok else "UNRECORDED "

    def eraser(name: str) -> Any:
        async def erase(org: str, ns: str, uris: Sequence[str], **kw: Any) -> PurgeResult:
            writes.append(f"{unrecorded(uris)}{name}:{','.join(uris)}")
            return PurgeResult(done=list(uris), left=[], statements=1)

        return erase

    async def version_heads(org: str, ns: str, uris: Sequence[str]) -> dict[str, int]:
        return {u: 4 for u in uris}

    async def purge_older_versions(org: str, ns: str, below: Any, **kw: Any) -> PurgeResult:
        writes.append(f"{unrecorded(list(below))}below:{','.join(sorted(below))}")
        return PurgeResult(done=list(below), left=[], statements=1)

    async def derived_heads(org: str, ns: str, uris: Sequence[str]) -> dict[str, Any]:
        text = {REPO: f"maintainer: {EMAIL}", CLEAR: "maintainer: someone else"}
        return {u: SimpleNamespace(content=text[u]) for u in uris if u in text}

    async def memory_versions(org: str, key: Any, **kw: Any) -> list[Any]:
        return [derived_rows.MemoryVersion(MEMORY, 1, "v", False, False)]

    async def tombstone(org: str, key: Any, *, trace: str) -> bool:
        writes.append(f"{unrecorded([MEMORY])}tombstone:{key[4]}")
        return True

    async def redact(org: str, versions: Any, **kw: Any) -> int:
        writes.append(f"redact:{len(versions)}")
        return len(versions)

    async def rewrite_page(run: Any, ns: str, sel: Any, page: Sequence[str], held: Any) -> int:
        writes.append(f"{unrecorded(page)}rewrite:{','.join(page)}")
        return len(page)

    monkeypatch.setattr(document_state, "head_facts", head_facts)
    monkeypatch.setattr(legal_holds, "held_set", held_set)
    monkeypatch.setattr(legal_holds, "held_documents", held_documents)
    monkeypatch.setattr(docs, "erase_synced", eraser("synced"))
    monkeypatch.setattr(docs, "erase_derived", eraser("upload"))
    monkeypatch.setattr(docs, "version_heads", version_heads)
    monkeypatch.setattr(docs, "purge_older_versions", purge_older_versions)
    monkeypatch.setattr(docs, "derived_heads", derived_heads)
    monkeypatch.setattr(derived_rows, "memory_versions", memory_versions)
    monkeypatch.setattr(derived_erasure, "tombstone", tombstone)
    monkeypatch.setattr(derived_erasure, "redact", redact)
    monkeypatch.setattr(speaker_saga, "_rewrite_page", rewrite_page)
    _copy(w)
    return w


def _copy(world: World) -> None:
    """The saga's copy of a preview record with one added row of each label and kind."""
    record = speaker_added.PersonRecord(
        at=naive_utc_now(),
        digest="d",
        person=sm.HashedPerson(ORG, frozenset(), frozenset(), frozenset()),
        forms=FORMS,
        parts={NS: "p"},
    )
    kind, ns, key, value = record.item()
    world.item_store[(ERASURE_ID, kind, ns, key)] = value
    rows = [
        (MEMORY, "memory", "erased_whole", {"mkey": ["agent", "-", "-", "fact"]}),
        (UPLOAD, "document", "erased_whole", {}),
        (SYNCED, "document", "erased_whole", {"synced": True}),
        (HELD, "document", "erased_whole", {"synced": True}),
        (ITEM, "document", "matched_item", {}),
        (REPO, "document", "head_kept", {"repo_file": True}),
        (CLEAR, "document", "head_kept", {"repo_file": True}),
        (LEFT, "document", "erased_whole", {"synced": True}),
        (STAYS, "document", "not_erased_outside", {"synced": True}),
    ]
    for k, kind_, label, extra in rows:
        value = speaker_items.dumps({"kind": kind_, "label": label, "searched": False, **extra})
        world.item_store[(ERASURE_ID, speaker_items.PREVIEW_ADDED, "ops", k)] = value


def _run() -> speaker_saga.SpeakerRun:
    req = {**sw.request(preview_id=PREVIEW_ID), "added_left_out": [f"ops/{LEFT}"]}
    stored = scopes.hash_speaker_scope(
        ORG,
        scopes.parse_speaker_scope(json.dumps(req)),
        preview_sha256="",
        narrowed={},
        decisions_reach="scope",
        added_namespaces=["ops"],
    )
    return sw.run_of(stored)


def _outcomes(world: World) -> dict[str, tuple[str, str]]:
    out: dict[str, tuple[str, str]] = {}
    for kind, _ns, key, value in world.items:
        if kind == speaker_added.ITEM:
            v = json.loads(value)
            out[key] = (v["label"], v["outcome"])
    return out


async def test_each_kept_row_is_recorded_before_its_write_then_erased_by_its_label(
    world: World,
) -> None:
    run = _run()
    erased = await speaker_added.step(run)
    assert _outcomes(world) == {
        MEMORY: ("erased_whole", "erased"),
        UPLOAD: ("erased_whole", "erased"),
        SYNCED: ("erased_whole", "erased"),
        HELD: ("erased_whole", "held"),
        ITEM: ("matched_item", "units_removed"),
        REPO: ("head_kept", "head_kept"),
        CLEAR: ("head_clear", "erased"),
    }
    writes: list[str] = world.writes  # type: ignore[attr-defined]
    assert writes == [
        f"synced:{SYNCED}",
        f"upload:{UPLOAD}",
        f"rewrite:{ITEM}",
        f"below:{CLEAR},{REPO},{ITEM}",
        "tombstone:fact",
        "redact:1",
    ]
    assert [w["docs"] for w in world.waits] == [{HELD: (7,)}]
    assert erased == 4  # the memory, the upload, the synced document, the clear head
    assert run.counts["added_erased_document"] == 3
    assert (run.counts["added_units_removed"], run.counts["added_head_kept"]) == (1, 1)
