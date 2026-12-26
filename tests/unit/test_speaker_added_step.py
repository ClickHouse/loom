"""`speaker.added`: each kept row the requester added from the identifier search is
recorded with its outcome before its write, then erased by its label and kind: a memory
tombstoned from the memory authority's head by the id the preview read, with every
version of that id redacted, an upload erased whole, a synced document erased with its
source named, a held one, live or deleted, left to its hold with the outcome its release
applies, the person's item in a namespace the preview did not search rewritten without
their units, a repository's document purged below its head and kept, or `erased` once
its head names the person no more. A left-out row or one labelled to stay is never
touched; a resume keeps each recorded outcome and finishes its writes, unless a hold
covers the document now, which it then leaves to the hold; each item keeps the removals
its head carried, by which the receipt names it to a reader; a document or memory
`speaker.derived` erased first reads as one this step erased; the census counts what an
outcome left.

A defect these fail on: a write before its record, an upload's removal naming no source,
a held document erased or recorded as erased, a held item given a second wait row, a
held repository document waiting on a row whose release erases it, a whole item erased
where only the person's units go, a kept head purged, a document a hold placed before a
resume covers removed or purged below its head, a memory left live because ClickHouse
holds no unredacted version of it yet, a resume that records an erased document as
already removed, a row `speaker.derived` erased first recorded as already removed (which
tells the requester the preview recorded a derived row of it), an item that loses its
head's removals, a repository's heads all held at once to be matched again, or a census
that counts a clear head's rows as an erased document's or a held one's at all, or skips
a memory found already removed, or another memory written at a recorded memory's key
since tombstoned, redacted or counted."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Mapping, Sequence
from types import SimpleNamespace
from typing import Any

import pytest

import server.memory.store as memory_repo
from server.core.datetimes import naive_utc_now
from server.erasure.app import hold_waits, speaker_added, speaker_derived, speaker_saga
from server.erasure.domain import keep_out, scopes
from server.erasure.domain import speaker_match as sm
from server.erasure.store import derived_rows, speaker_items
from server.knowledge.app import document_removals, document_state, legal_holds
from server.knowledge.app import speaker_documents as docs
from server.knowledge.app.document_state import HeadFacts
from server.knowledge.domain.legal_holds import HeldSet
from server.knowledge.domain.removals import Removal
from server.knowledge.store.document_purge import PurgeResult
from server.memory.app import derived_erasure, handlers
from tests.unit import speaker_world as sw
from tests.unit.speaker_world import EMAIL, ERASURE_ID, NS, ORG, PREVIEW_ID, World

FORMS = keep_out.form_kinds(ORG, keep_out.Identifiers(emails=[EMAIL]), [])
MEMORY = "11111111-1111-4111-8111-111111111111"
MKEY = ["agent", "-", "-", "fact"]  # the memory's key in its namespace
# Another memory, written at MEMORY's key after MEMORY was deleted.
REWRITTEN = "22222222-2222-4222-8222-222222222222"
# The real reads, before the fixture replaces them.
_TOMBSTONE = derived_erasure.tombstone_id
_UNREDACTED = derived_rows.unredacted_versions_by_ids
UPLOAD, SYNCED, HELD = "upload://ops/notes", "drive://ops/sheet", "drive://ops/held"
ITEM, REPO, CLEAR = "zoom://ops/standup", "repo-doc:r1:README.md", "repo-doc:r1:NOTES.md"
LEFT, STAYS = "drive://ops/left", "drive://ops/stays"
REMOVAL = "finance#0:default_label"


async def _no_versions(
    org: str, memories: Sequence[Any], **kw: Any
) -> AsyncIterator[dict[Any, list[int]]]:
    """No version of any memory left to redact."""
    for page in ():
        yield page


def _head(uri: str, *, deleted: bool = False) -> HeadFacts:
    tags = ("source:drive",) if uri.startswith("drive://") else ()
    return HeadFacts(1, deleted, None, "-", f"doc-{uri}", 4, {}, tags)


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> World:
    w = World().install(monkeypatch)
    w.writes: list[str] = []  # type: ignore[attr-defined]
    writes: list[str] = w.writes  # type: ignore[attr-defined]
    w.on_hold: set[str] = {HELD}  # type: ignore[attr-defined]
    w.deleted: set[str] = set()  # type: ignore[attr-defined]
    w.gone: set[str] = set()  # type: ignore[attr-defined]
    # address -> the privacy records a removal left of it, newest first
    w.removed: dict[str, list[Removal]] = {}  # type: ignore[attr-defined]
    world_waits = hold_waits.record_waits

    async def head_facts(org: str, ns: str, uris: Sequence[str]) -> dict[str, HeadFacts]:
        return {
            u: _head(u, deleted=u in w.deleted)  # type: ignore[attr-defined]
            for u in uris
            if u not in w.gone  # type: ignore[attr-defined]
        }

    async def held_set(org: str, ns: str) -> HeldSet:
        return HeldSet({}, {HELD: (7,)})

    async def removed_records_of(org: str, ns: str, uris: Sequence[str]) -> Any:
        removed: dict[str, list[Removal]] = w.removed  # type: ignore[attr-defined]
        return {u: removed[u] for u in uris if u in removed}

    async def held_documents(org: str, ns: str, uris: Sequence[str], **kw: Any) -> Any:
        return {u: (7,) for u in uris if u in w.on_hold}  # type: ignore[attr-defined]

    def unrecorded(uris: Sequence[str]) -> str:
        """A write's mark when a row it changes has no outcome recorded yet."""
        ok = all((ERASURE_ID, speaker_added.ITEM, "ops", u) in w.item_store for u in uris)
        return "" if ok else "UNRECORDED "

    async def erase_derived(
        org: str, ns: str, revisions: Mapping[str, int | None], **kw: Any
    ) -> tuple[PurgeResult, list[str]]:
        # An added document is erased at whatever its head is now.
        assert set(revisions.values()) == {None}
        uris = list(revisions)
        writes.append(f"{unrecorded(uris)}erase:{','.join(uris)}")
        return PurgeResult(done=uris, left=[], statements=1), []

    async def version_heads(org: str, ns: str, uris: Sequence[str]) -> dict[str, int]:
        return {u: 4 for u in uris}

    async def purge_older_versions(org: str, ns: str, below: Any, **kw: Any) -> PurgeResult:
        writes.append(f"{unrecorded(list(below))}below:{','.join(sorted(below))}")
        return PurgeResult(done=list(below), left=[], statements=1)

    async def derived_heads(org: str, ns: str, uris: Sequence[str]) -> dict[str, Any]:
        text = {REPO: f"maintainer: {EMAIL}", CLEAR: "maintainer: someone else"}
        return {u: SimpleNamespace(content=text[u]) for u in uris if u in text}

    async def unredacted_versions_by_ids(
        org: str, memories: Sequence[Any], **kw: Any
    ) -> AsyncIterator[dict[Any, list[int]]]:
        yield {at: [1] for at in memories}

    async def tombstone(org: str, key: Any, *, trace: str, memory_id: str) -> bool:
        writes.append(f"{unrecorded([MEMORY])}tombstone:{key[4]}")
        return True

    async def redact(org: str, versions: Any, **kw: Any) -> int:
        writes.append(f"{unrecorded([MEMORY])}redact:{len(versions)}")
        return len(versions)

    async def record_waits(
        org: str, ns: str, erasure_id: str, kind: str, held: Any, **kw: Any
    ) -> Any:
        writes.append(f"{unrecorded(list(held))}waits:{','.join(sorted(held))}")
        return await world_waits(org, ns, erasure_id, kind, held, **kw)

    async def rewrite_page(
        run: Any, ns: str, sel: Any, page: Sequence[str], held: Any, not_live: set[str]
    ) -> int:
        writes.append(f"{unrecorded(page)}rewrite:{','.join(page)}")
        return len(page)

    monkeypatch.setattr(document_state, "head_facts", head_facts)
    monkeypatch.setattr(document_removals, "removed_records_of", removed_records_of)
    monkeypatch.setattr(legal_holds, "held_set", held_set)
    monkeypatch.setattr(legal_holds, "held_documents", held_documents)
    monkeypatch.setattr(docs, "erase_derived", erase_derived)
    monkeypatch.setattr(docs, "version_heads", version_heads)
    monkeypatch.setattr(docs, "purge_older_versions", purge_older_versions)
    monkeypatch.setattr(docs, "derived_heads", derived_heads)
    monkeypatch.setattr(derived_rows, "unredacted_versions_by_ids", unredacted_versions_by_ids)
    monkeypatch.setattr(derived_erasure, "tombstone_id", tombstone)
    monkeypatch.setattr(derived_erasure, "redact", redact)
    monkeypatch.setattr(speaker_saga, "rewrite_page", rewrite_page)
    monkeypatch.setattr(hold_waits, "record_waits", record_waits)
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
        (MEMORY, "memory", "erased_whole", {"mkey": MKEY, "memory_id": MEMORY}),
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


def _values(world: World) -> dict[str, dict[str, Any]]:
    return {
        key: json.loads(value)
        for kind, _ns, key, value in world.items
        if kind == speaker_added.ITEM
    }


def _released(world: World) -> dict[str, str]:
    """What the release of each held row applies, as the step recorded it."""
    return {
        key: json.loads(value)["released"]
        for kind, _ns, key, value in world.items
        if kind == speaker_added.ITEM and json.loads(value)["outcome"] == "held"
    }


async def test_each_kept_row_is_recorded_before_its_write_then_erased_by_its_label(
    world: World,
) -> None:
    """Each write is logged as UNRECORDED when a row it changes has no outcome recorded
    yet, so the writes listed below prove every record came first."""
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
    # An upload's removal names its source as a synced one's does: none.
    assert writes == [
        f"waits:{HELD}",
        f"erase:{SYNCED},{UPLOAD}",
        f"rewrite:{ITEM}",
        f"below:{CLEAR},{REPO},{ITEM}",
        "tombstone:fact",
        "redact:1",
    ]
    assert [(w["scope_type"], w["docs"]) for w in world.waits] == [
        (speaker_added.WAIT, {HELD: (7,)})
    ]
    assert erased == 4  # the memory, the upload, the synced document, the clear head
    assert run.counts["added_erased_document"] == 3
    assert (run.counts["added_units_removed"], run.counts["added_head_kept"]) == (1, 1)


async def test_each_item_keeps_its_heads_removals_and_heads_are_matched_a_page_at_a_time(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The receipt names a row to a reader by the removals its head carried when it was
    added, so each item keeps them; a repository's heads are matched again a PAGE at a
    time, so the step holds one page's texts."""
    for key in (SYNCED, MEMORY):
        at = (ERASURE_ID, speaker_items.PREVIEW_ADDED, "ops", key)
        added = {**json.loads(world.item_store[at]), "reach_removed": [REMOVAL]}
        world.item_store[at] = speaker_items.dumps(added)
    read: list[list[str]] = []
    heads = docs.derived_heads

    async def derived_heads(org: str, ns: str, uris: Sequence[str]) -> dict[str, Any]:
        read.append(list(uris))
        return await heads(org, ns, uris)

    monkeypatch.setattr(docs, "derived_heads", derived_heads)
    monkeypatch.setattr(speaker_added, "PAGE", 1)
    await speaker_added.step(_run())
    removals = {u: v["reach_removed"] for u, v in _values(world).items() if v["reach_removed"]}
    assert removals == {SYNCED: [REMOVAL], MEMORY: [REMOVAL]}
    assert read == [[CLEAR], [REPO]]
    assert _outcomes(world)[CLEAR] == ("head_clear", "erased")


async def test_a_held_item_waits_through_the_rewrite_and_a_deleted_held_document_waits(
    world: World,
) -> None:
    world.on_hold = {HELD, ITEM, UPLOAD}  # type: ignore[attr-defined]
    world.deleted = {UPLOAD}  # type: ignore[attr-defined]
    await speaker_added.step(_run())
    outcomes = _outcomes(world)
    assert outcomes[ITEM] == ("matched_item", "held")
    assert outcomes[UPLOAD] == ("erased_whole", "held")
    assert _released(world) == {HELD: "erased", ITEM: "units_removed", UPLOAD: "erased"}
    writes: list[str] = world.writes  # type: ignore[attr-defined]
    # The rewrite leaves a held item to its hold through its own wait row; the item's
    # versions stay until the release.
    assert f"rewrite:{ITEM}" in writes
    assert f"erase:{SYNCED}" in writes
    assert f"below:{CLEAR},{REPO}" in writes
    assert [(w["scope_type"], w["docs"]) for w in world.waits] == [
        (speaker_added.WAIT, {HELD: (7,), UPLOAD: (7,)})
    ]


async def test_a_resume_keeps_each_recorded_outcome_and_finishes_its_writes(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A purge left incomplete fails the step after its records; on the retry the erased
    documents have no head, and keep the outcome, doc id and source recorded for them."""
    writes: list[str] = world.writes  # type: ignore[attr-defined]
    finish = docs.erase_derived

    async def unfinished(
        org: str, ns: str, revisions: Mapping[str, int | None], **kw: Any
    ) -> tuple[PurgeResult, list[str]]:
        return PurgeResult(done=[], left=list(revisions), statements=1), []

    monkeypatch.setattr(docs, "erase_derived", unfinished)
    run = _run()
    with pytest.raises(speaker_saga.SpeakerPurgeIncomplete):
        await speaker_added.step(run)
    first = _values(world)
    assert first[SYNCED]["outcome"] == "erased" and first[SYNCED]["source"] == "drive"
    world.gone = {SYNCED, UPLOAD}  # type: ignore[attr-defined]
    monkeypatch.setattr(docs, "erase_derived", finish)
    await speaker_added.step(run)
    again = _values(world)
    assert again[SYNCED] == first[SYNCED] and again[UPLOAD] == first[UPLOAD]
    assert again[HELD] == first[HELD]
    # The writes are done again from the record: the removal of both erased documents.
    assert f"erase:{SYNCED},{UPLOAD}" in writes
    assert run.counts["added_erased_document"] == 3


def _purged(uri: str, pass_id: str) -> Removal:
    """The privacy record a purge by the erasure `pass_id` left of `uri`'s document."""
    return Removal(
        removal_id=f"r-{pass_id}",
        kind="privacy",
        cause="erasure",
        state="purged",
        source_name="drive" if uri.startswith("drive://") else "",
        item_type="",
        item_time=None,
        hold_ids=(),
        pass_id=pass_id,
        source_uri=uri,
        doc_id=f"doc-{uri}",
    )


async def test_a_document_the_derived_step_erased_reads_as_one_this_step_erased(
    world: World,
) -> None:
    """`speaker.derived` runs first and erases an added document the preview recorded as a
    derived row in reach, one the per-item check hid from the requester included: no row
    of it is left, and the removal that took it is this erasure's. Its receipt row, its
    recorded doc id and the count read as for the same document left to this step, never
    `already_removed`, which would tell the requester the preview recorded a row of it
    they were not shown. One another removal took reads `already_removed`."""
    run = _run()
    await speaker_added.step(run)
    left_to_step = _values(world)
    counted = run.counts["added_erased_document"]
    for key in [k for k in world.item_store if k[1] == speaker_added.ITEM]:
        del world.item_store[key]
    world.gone = {SYNCED, UPLOAD}  # type: ignore[attr-defined]
    world.removed = {  # type: ignore[attr-defined]
        SYNCED: [_purged(SYNCED, ERASURE_ID)],
        UPLOAD: [_purged(UPLOAD, "another-erasure")],
    }
    run = _run()
    await speaker_added.step(run)
    derived_first = _values(world)
    assert derived_first[SYNCED] == left_to_step[SYNCED]
    assert speaker_added._receipt_row(
        "ops", SYNCED, derived_first[SYNCED], released=False
    ) == speaker_added._receipt_row("ops", SYNCED, left_to_step[SYNCED], released=False)
    assert derived_first[UPLOAD]["outcome"] == "already_removed"
    assert run.counts["added_erased_document"] == counted


async def test_a_hold_placed_before_a_resume_holds_each_recorded_document(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each outcome was recorded and the step stopped before its writes; a hold placed
    since covers them at the resume. None is removed, rewritten or purged below its head:
    each is recorded `held` again with its recorded outcome as what its release applies,
    and waits, the person's item through the rewrite's own wait row and a repository's
    document, its head clear or not, through the wait row that purges below its head."""
    recorded = [
        (SYNCED, "erased_whole", "erased"),
        (ITEM, "matched_item", "units_removed"),
        (REPO, "head_kept", "head_kept"),
        (CLEAR, "head_clear", "erased"),
    ]
    for uri, label, outcome in recorded:
        value = speaker_items.dumps({"kind": "document", "label": label, "outcome": outcome})
        world.item_store[(ERASURE_ID, speaker_added.ITEM, "ops", uri)] = value
    world.on_hold = {HELD, SYNCED, ITEM, REPO, CLEAR}  # type: ignore[attr-defined]
    run = _run()
    await speaker_added.step(run)
    assert _released(world) == {
        HELD: "erased",
        SYNCED: "erased",
        ITEM: "units_removed",
        REPO: "head_kept",
        CLEAR: "erased",
    }
    # Each record again supersedes the one it replaces.
    assert {u: v["rev"] for u, v in _values(world).items() if u != HELD and "rev" in v} == {
        SYNCED: 1,
        ITEM: 1,
        REPO: 1,
        CLEAR: 1,
    }
    assert world.writes == [  # type: ignore[attr-defined]
        f"waits:{HELD},{SYNCED}",
        f"waits:{CLEAR},{REPO}",
        f"erase:{UPLOAD}",
        f"rewrite:{ITEM}",
        "tombstone:fact",
        "redact:1",
    ]
    assert [(w["scope_type"], w["docs"]) for w in world.waits] == [
        (speaker_added.WAIT, {HELD: (7,), SYNCED: (7,)}),
        (speaker_added.WAIT_BELOW, {REPO: (7,), CLEAR: (7,)}),
    ]
    # The census leaves every held document to its hold, the clear head's versions too.
    asked: list[str] = []

    async def residue_of(org: str, ns: str, docs_: Any) -> dict[str, int]:
        asked.extend(sorted(docs_))
        return {}

    async def memory_left_by_ids(org: str, memories: Sequence[Any]) -> Any:
        return {}

    monkeypatch.setattr(docs, "deleted_residue", residue_of)
    monkeypatch.setattr(docs, "version_residue", residue_of)
    monkeypatch.setattr(derived_rows, "memory_left_by_ids", memory_left_by_ids)
    assert await speaker_added.residue(run) == {} and asked == [UPLOAD]


async def test_a_memory_is_tombstoned_from_its_authority_whatever_clickhouse_holds(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ClickHouse holds no unredacted version of the memory yet (a delivery owed by the
    Postgres authority): the authority's live head is tombstoned and the memory erased."""

    monkeypatch.setattr(derived_rows, "unredacted_versions_by_ids", _no_versions)
    await speaker_added.step(_run())
    assert _outcomes(world)[MEMORY] == ("erased_whole", "erased")
    assert "tombstone:fact" in world.writes  # type: ignore[attr-defined]


async def test_a_memory_with_no_live_head_and_nothing_to_redact_is_already_removed(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def gone(org: str, key: Any, **kw: Any) -> bool:
        return False

    monkeypatch.setattr(derived_erasure, "tombstone_id", gone)
    monkeypatch.setattr(derived_rows, "unredacted_versions_by_ids", _no_versions)
    run = _run()
    await speaker_added.step(run)
    assert _outcomes(world)[MEMORY] == ("erased_whole", "already_removed")
    # Written ahead as erased, then recorded with what the writes found.
    assert run.counts["added_erased_memory"] == 1


async def test_a_memory_the_derived_step_erased_stays_erased(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`speaker.derived` judged the memory's key `erase` as a derived memory and erased it
    first: no live head and nothing to redact is left, and the row stays `erased`, as for
    a memory this step erased. A `keep` decision on the key leaves it `already_removed`."""

    async def gone(org: str, key: Any, **kw: Any) -> bool:
        return False

    monkeypatch.setattr(derived_erasure, "tombstone_id", gone)
    monkeypatch.setattr(derived_rows, "unredacted_versions_by_ids", _no_versions)
    derived = (
        ERASURE_ID,
        speaker_derived.ITEM,
        "ops",
        derived_rows.memory_key_text("memory", ("ops", *MKEY)),
    )
    for action, outcome in (("erase", "erased"), ("keep", "already_removed")):
        for key in [k for k in world.item_store if k[1] == speaker_added.ITEM]:
            del world.item_store[key]
        world.item_store[derived] = speaker_items.dumps({"kind": "memory", "action": action})
        await speaker_added.step(_run())
        assert _outcomes(world)[MEMORY] == ("erased_whole", outcome)


async def test_a_memory_whose_key_was_written_again_is_left_to_the_new_memory(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The recorded memory was deleted after the preview and its key written again: the
    key's live head and its newer version are another memory, under a new id, which no
    preview showed. Its head is not tombstoned and its version is not redacted; the
    recorded memory, with nothing left, is `already_removed`, and the census counts
    nothing of the new one."""
    columns = ("namespace", "agent", "user_id", "session_id", "memory_key")
    at = dict(zip(columns, ("ops", *MKEY), strict=True))

    async def get_by_key(identity: Any, memory_key: str, **kw: Any) -> Any:
        return SimpleNamespace(memory_id=REWRITTEN, tombstoned_at=None, version=3)

    async def write_tombstone_row(head: Any, **kw: Any) -> None:
        raise AssertionError(f"{head.memory_id} tombstoned")

    async def query_all_sliced(ch: Any, sql: str, params: Any, slice_key: str) -> Any:
        # The store holds both memories at the key; a statement reads only the key and
        # id pairs it binds.
        assert slice_key == "memories" and params[slice_key] == [("ops", *MKEY, MEMORY)]
        if sql == derived_rows._MEMORY_LEFT_BY_IDS:
            rows = [
                {**at, "id": MEMORY, "n": 0, "live": False},
                {**at, "id": REWRITTEN, "n": 1, "live": True},
            ]
            return [r for r in rows if (*at.values(), r["id"]) in params[slice_key]]
        assert sql == derived_rows._UNREDACTED_BY_IDS
        versions = [(MEMORY, 1, True), (MEMORY, 2, True), (REWRITTEN, 3, False)]
        return [
            {**at, "id": m, "version": n}
            for m, n, redacted in versions
            if not redacted and (*at.values(), m) in params[slice_key]
        ]

    redacted: list[Any] = []

    async def redact(org: str, versions: Any, **kw: Any) -> int:
        redacted.extend(versions)
        return len(versions)

    async def no_residue(org: str, ns: str, docs_: Any) -> dict[str, int]:
        return {}

    async def no_units(run: Any, ns: str, uris: Sequence[str]) -> int:
        return 0

    monkeypatch.setattr(derived_erasure, "tombstone_id", _TOMBSTONE)
    monkeypatch.setattr(memory_repo, "get_by_key", get_by_key)
    monkeypatch.setattr(handlers, "_write_tombstone_row", write_tombstone_row)
    monkeypatch.setattr(derived_erasure, "redact", redact)
    monkeypatch.setattr(derived_rows, "unredacted_versions_by_ids", _UNREDACTED)
    monkeypatch.setattr(derived_rows, "query_all_sliced", query_all_sliced)
    monkeypatch.setattr(derived_rows, "_default_client", lambda: None)
    run = _run()
    await speaker_added.step(run)
    assert _outcomes(world)[MEMORY] == ("erased_whole", "already_removed")
    assert redacted == []
    monkeypatch.setattr(docs, "deleted_residue", no_residue)
    monkeypatch.setattr(docs, "version_residue", no_residue)
    monkeypatch.setattr(speaker_added, "_units_left", no_units)
    assert "added:loom.memory" not in await speaker_added.residue(run)


async def test_a_memory_with_more_versions_than_a_page_has_every_version_redacted(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The first read takes a page of every memory's versions; a memory that filled its
    page is read on from its next version until a page comes back short, and each page
    is redacted as it is read. A version a copy holds redacted is never read."""
    columns = ("namespace", "agent", "user_id", "session_id", "memory_key")
    at = dict(zip(columns, ("ops", *MKEY), strict=True))
    stored = range(1, 2 * derived_rows.VERSIONS_PAGE + 2)
    sinces: list[int] = []

    async def query_all_sliced(ch: Any, sql: str, params: Any, slice_key: str) -> Any:
        assert sql == derived_rows._UNREDACTED_BY_IDS
        assert params[slice_key] == [("ops", *MKEY, MEMORY)]
        sinces.append(params["since"])
        found = [n for n in stored if n >= params["since"] and n != 5][: params["lim"]]
        return [{**at, "id": MEMORY, "version": n} for n in found]

    redacted: list[Any] = []

    async def redact(org: str, versions: Any, **kw: Any) -> int:
        redacted.extend(versions)
        return len(versions)

    monkeypatch.setattr(derived_rows, "unredacted_versions_by_ids", _UNREDACTED)
    monkeypatch.setattr(derived_rows, "query_all_sliced", query_all_sliced)
    monkeypatch.setattr(derived_rows, "_default_client", lambda: None)
    monkeypatch.setattr(derived_erasure, "redact", redact)
    await speaker_added.step(_run())
    assert redacted == [(MEMORY, n) for n in stored if n != 5]
    page = derived_rows.VERSIONS_PAGE
    assert sinces == [0, page + 2, 2 * page + 2]
    assert _outcomes(world)[MEMORY] == ("erased_whole", "erased")


async def test_the_cached_answers_go_where_only_added_documents_were_written(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A namespace the preview did not search where the step erased, rewrote or purged
    below the heads of added documents alone, with no added memory, has its cached
    answers dropped; one where it wrote nothing keeps them."""
    del world.item_store[(ERASURE_ID, speaker_items.PREVIEW_ADDED, "ops", MEMORY)]
    dropped: list[set[str]] = []

    async def drop_answer_caches(org: str, namespaces: Any) -> None:
        dropped.append(set(namespaces))

    monkeypatch.setattr(speaker_saga, "drop_answer_caches", drop_answer_caches)
    await speaker_added.step(_run())
    assert dropped == [{"ops"}]
    # Each document held now: the step only records their waits.
    world.on_hold = {UPLOAD, SYNCED, HELD, ITEM, REPO, CLEAR}  # type: ignore[attr-defined]
    for key in list(world.item_store):
        if key[1] == speaker_added.ITEM:
            del world.item_store[key]
    world.writes.clear()  # type: ignore[attr-defined]
    await speaker_added.step(_run())
    assert dropped[1:] == [set()]
    assert not any(w.startswith(("erase:", "below:")) for w in world.writes)  # type: ignore[attr-defined]


async def test_the_census_counts_what_each_outcome_left(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = _run()
    await speaker_added.step(run)
    asked: dict[str, Any] = {}

    async def deleted_residue(org: str, ns: str, by_uri: Any) -> dict[str, int]:
        asked["deleted"] = sorted(by_uri)
        return {"versions:loom.documents": 1}

    async def version_residue(org: str, ns: str, heads: Any) -> dict[str, int]:
        asked["below"] = sorted(heads)
        return {"loom.document_versions": 2}

    async def memory_left_by_ids(org: str, memories: Sequence[Any]) -> Any:
        asked["memories"] = list(memories)
        return {at: derived_rows.MemoryLeft(versions=3, live_head=True) for at in memories}

    async def units_left(run: Any, ns: str, uris: Sequence[str]) -> int:
        asked["units"] = list(uris)
        return 0

    monkeypatch.setattr(docs, "deleted_residue", deleted_residue)
    monkeypatch.setattr(docs, "version_residue", version_residue)
    monkeypatch.setattr(derived_rows, "memory_left_by_ids", memory_left_by_ids)
    monkeypatch.setattr(speaker_added, "_units_left", units_left)
    left = await speaker_added.residue(run)
    assert left == {
        "added:loom.memory": 4,  # three versions holding text, and a live head
        "added:loom.documents": 1,
        "added:loom.document_versions": 2,
    }
    # The erased documents' rows; below every kept head, the clear one's too, and the
    # rewritten item's; never the held document.
    assert asked["deleted"] == [SYNCED, UPLOAD]
    assert asked["below"] == [CLEAR, REPO, ITEM]
    assert asked["units"] == [ITEM]
    assert asked["memories"] == [(("ops", *MKEY), MEMORY)]


async def test_the_census_reads_a_memory_found_already_removed(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def gone(org: str, key: Any, **kw: Any) -> bool:
        return False

    async def memory_left_by_ids(org: str, memories: Sequence[Any]) -> Any:
        return {at: derived_rows.MemoryLeft(versions=1, live_head=False) for at in memories}

    monkeypatch.setattr(derived_erasure, "tombstone_id", gone)
    monkeypatch.setattr(derived_rows, "unredacted_versions_by_ids", _no_versions)
    run = _run()
    await speaker_added.step(run)
    assert _outcomes(world)[MEMORY] == ("erased_whole", "already_removed")
    monkeypatch.setattr(derived_rows, "memory_left_by_ids", memory_left_by_ids)
    left = await speaker_added.residue(run)
    assert left["added:loom.memory"] == 1
