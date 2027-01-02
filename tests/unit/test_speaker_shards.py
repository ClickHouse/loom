"""A speaker erasure on content shards: the rewrite (`speaker_saga._rewrite_shards`), what it
does to a document by its heads (`shard_plan`), the pages it reads, a held document's wait,
a head that moves, the refusal of a scope stored without shard keys, the keys a confirmation
stores, the errors a rewrite answers, and the census; the versions the derived and added
steps end (`end_shard_documents`), their waits and their census; the release of each
scope's wait; and nothing at all under ClickHouse alone. The stores are stand-ins;
tests/integration/test_content_speaker_pg.py runs the steps on shards of its own."""

from __future__ import annotations

import dataclasses
import json
import os
import uuid
from collections import defaultdict
from collections.abc import AsyncIterator, Collection, Sequence
from dataclasses import replace
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.core.errors import (
    BackendUnavailableError,
    HoldsUnreadableError,
    MoveHoldsWriters,
    PreconditionFailedError,
)
from server.erasure.app import (
    hold_waits,
    saga,
    saga_steps,
    speaker_added,
    speaker_derived,
    speaker_preview,
    speaker_saga,
)
from server.erasure.domain import held_scope, scopes
from server.erasure.domain import speaker_match as sm
from server.erasure.domain.speaker_match import label_hash
from server.erasure.store import derived_rows, speaker_items
from server.knowledge.app import (
    content_documents,
    content_erasure,
    content_holds,
    content_speaker,
    legal_holds,
    speaker_documents,
    writes,
)
from server.knowledge.app.content_speaker import ShardDocument
from server.knowledge.app.speaker_documents import LoadedDoc, PlannedRewrite
from server.knowledge.app.writer_client import WriterStarting
from server.knowledge.domain import content_batch as cb
from server.knowledge.domain import content_seal
from server.knowledge.domain.chunking import Chunk
from server.knowledge.domain.content_seal import SpeakerKey, doc_address
from server.knowledge.domain.discussion import speaker_key
from server.knowledge.store.pg_documents import DocumentErased, HeadMoved
from tests.unit import speaker_world as sw

URI = "kb://eng/m1"
OTHER = "kb://eng/m2"
KEY = "a" * 64
MIRROR = "acl-0123456789abcdef0123abcd"
ENTRY = SimpleNamespace(org=sw.ORG, namespace=sw.NS)
SPEAKER_KEY = SpeakerKey(os.urandom(32))

ANAS = sw.meeting(URI, [("Ana Ruiz", sw.SHIP), ("Ben Ode", sw.DEMO)])
BENS = sw.meeting(URI, [("Ben Ode", sw.DEMO)], (sw.BEN,))
ANAS_OTHER = sw.meeting(OTHER, [("Ana Ruiz", sw.SHIP), ("Ben Ode", sw.DEMO)])
# A head that names her by a name alone: no participant of hers.
NAMED = sw.meeting(URI, [("Ana Ruiz", sw.SHIP), ("Ben Ode", sw.DEMO)], (sw.BEN,))


def _head(version: int, state: str, uri: str = URI) -> cb.StoredHead:
    return cb.StoredHead(doc_address(uri), version, 1, state, version, "", (), (), {})


def _doc(states: Sequence[str], loaded: LoadedDoc | None = None, uri: str = URI) -> ShardDocument:
    """A document whose versions 1, 2, ... have the newest head rows of `states`."""
    heads = tuple(_head(v, state, uri) for v, state in enumerate(states, 1))
    head = cb.current(heads)
    return ShardDocument(uri, heads, head, loaded if head is not None else None)


def _run(*, restored: bool = False, **request: Any) -> speaker_saga.SpeakerRun:
    shard_keys = request.pop("shard_keys", [KEY])
    run = sw.run_of(sw.stored(sw.request(**request), shard_keys=shard_keys), restored=restored)
    run.chosen = (sw.NS, {}, {})  # the selection read, as a step caches it
    return run


def _names(request: dict[str, Any]) -> dict[str, Any]:
    return {"names": ("Ana Ruiz",), **request}


# -- shard_plan -----------------------------------------------------------------------------


def test_a_live_head_that_holds_the_person_is_rewritten_and_every_version_read_ends() -> None:
    """A version an erasure ended, and one whose batch did not land, are not ended again."""
    plan, ends = speaker_saga.shard_plan(
        _run(), sw.NS, {}, _doc(["live", "erased", "withdrawn", "live"], ANAS)
    )
    assert plan is not None and plan.writes() and plan.new
    assert ends == [(URI, 1), (URI, 4)]


def test_a_live_head_with_nothing_to_change_stays_and_the_versions_below_end() -> None:
    plan, ends = speaker_saga.shard_plan(_run(), sw.NS, {}, _doc(["deleted", "live"], BENS))
    assert plan is None and ends == [(URI, 1)]
    # A head that holds no turn map is one with nothing to change.
    plan, ends = speaker_saga.shard_plan(_run(), sw.NS, {}, _doc(["live", "live"], None))
    assert plan is None and ends == [(URI, 1)]


def test_a_listed_document_is_judged_by_the_shards_own_versions() -> None:
    """Whatever main's copies recorded of it: the versions below a head with nothing to
    change end, and a head that still holds her is rewritten."""
    listed = {URI: (label_hash(sw.ORG, "Ana Ruiz"),)}
    doc = _doc(["live", "live"], BENS)
    assert speaker_saga.shard_plan(_run(), sw.NS, listed, doc) == (None, [(URI, 1)])
    plan, ends = speaker_saga.shard_plan(_run(), sw.NS, listed, _doc(["live", "live"], ANAS))
    assert plan is not None and ends == [(URI, 1), (URI, 2)]


def test_a_deleted_head_ends_with_every_version_unless_it_names_her_by_a_name_alone() -> None:
    run = _run(**_names({}))
    assert speaker_saga.shard_plan(run, sw.NS, {}, _doc(["live", "deleted"], ANAS)) == (
        None,
        [(URI, 1), (URI, 2)],
    )
    # Found past the preview by a version below, the head naming her by a name alone stays.
    assert speaker_saga.shard_plan(run, sw.NS, {}, _doc(["live", "deleted"], NAMED)) == (
        None,
        [(URI, 1)],
    )
    # Listed by the preview, the head goes whatever it names.
    listed = {URI: (label_hash(sw.ORG, "Ana Ruiz"),)}
    assert speaker_saga.shard_plan(run, sw.NS, listed, _doc(["live", "deleted"], NAMED)) == (
        None,
        [(URI, 1), (URI, 2)],
    )
    # A deleted head whose text no longer opens goes with the rest.
    assert speaker_saga.shard_plan(run, sw.NS, {}, _doc(["live", "deleted"], None)) == (
        None,
        [(URI, 1), (URI, 2)],
    )


def test_a_document_with_no_head_ends_every_version_left() -> None:
    assert speaker_saga.shard_plan(_run(), sw.NS, {}, _doc(["live", "erased"])) == (
        None,
        [(URI, 1)],
    )
    assert speaker_saga.shard_plan(_run(), sw.NS, {}, _doc(["live", "taken_back"])) == (
        None,
        [(URI, 1), (URI, 2)],
    )


def test_a_live_head_named_by_a_name_alone_past_the_preview_stays() -> None:
    plan, ends = speaker_saga.shard_plan(_run(**_names({})), sw.NS, {}, _doc(["live"], NAMED))
    assert plan is None and ends == []


# -- the pages ------------------------------------------------------------------------------


async def test_the_pages_are_the_listed_documents_then_those_the_keys_find(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A document the narrowing leaves out is read in neither; a mirror has no listed page,
    as on the cell; a key read's addresses are read PAGE at a time."""
    asked: list[tuple[Sequence[str], Collection[str]]] = []
    many = [f"kb://eng/found-{n:02}" for n in range(speaker_saga.PAGE + 1)]

    async def found(
        entry: Any, keys: Sequence[str], *, skip: Collection[str] = ()
    ) -> AsyncIterator[list[str]]:
        asked.append((keys, skip))
        yield many

    monkeypatch.setattr(content_speaker, "found", found)
    sel = {URI: ("h",), OTHER: ()}
    run = _run()
    pages = [p async for p in speaker_saga._shard_pages(run, ENTRY, sel, [KEY])]  # type: ignore[arg-type]
    assert pages == [[URI], many[: speaker_saga.PAGE], many[speaker_saga.PAGE :]]
    assert asked == [([KEY], {URI, OTHER})]
    mirror = SimpleNamespace(org=sw.ORG, namespace="eng-mirror")
    pages = [p async for p in speaker_saga._shard_pages(run, mirror, sel, [KEY])]  # type: ignore[arg-type]
    assert pages == [many[: speaker_saga.PAGE], many[speaker_saga.PAGE :]]


# -- the step -------------------------------------------------------------------------------


class Shard:
    """The content_speaker calls of one namespace: documents by address, the held ones, and
    what each call did."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, docs: dict[str, ShardDocument]) -> None:
        self.docs = docs
        self.held: set[str] = set()
        self.moves = 0  # heads that move under the next rewrites
        self.rewritten: list[str] = []
        self.ended: list[tuple[list[tuple[str, int]], set[str]]] = []
        self.keys: list[Sequence[str]] = []
        self.waits: list[tuple[str, list[tuple[str, tuple[int, ...], tuple[int, ...]]]]] = []
        # address -> the scope of its wait: one per document, the newest step's, as the
        # shard's `hold_waits` keys a wait without its scope.
        self.waited: dict[str, str] = {}
        self.loads = 0
        self.placed_calls = 0
        self.applies = False  # whether `end` erases the versions it ends in `docs`
        self.records: list[speaker_items.Item] = []  # the saga's items written
        monkeypatch.setattr(speaker_saga.pg, "enabled", lambda: True)
        monkeypatch.setattr(speaker_items, "insert_items", self.insert_items)
        monkeypatch.setattr(content_speaker, "placed", self.placed)
        monkeypatch.setattr(content_speaker, "speaker_key", self.speaker_key)
        monkeypatch.setattr(content_speaker, "found", self.found)
        monkeypatch.setattr(content_speaker, "load", self.load)
        monkeypatch.setattr(content_speaker, "load_keys", self.load_keys)
        monkeypatch.setattr(content_speaker, "heads", self.heads)
        monkeypatch.setattr(content_speaker, "stored", self.stored)
        monkeypatch.setattr(content_speaker, "held", self.held_of)
        monkeypatch.setattr(content_speaker, "wait", self.wait)
        monkeypatch.setattr(content_speaker, "waited", self.waited_of)
        monkeypatch.setattr(content_speaker, "rewrite", self.rewrite)
        monkeypatch.setattr(content_speaker, "end", self.end)
        monkeypatch.setattr(speaker_documents, "audit_rewritten", AsyncMock())

    async def insert_items(
        self, org: str, erasure_id: str, at: Any, rows: Sequence[speaker_items.Item]
    ) -> None:
        self.records += rows

    async def placed(self, org: str, namespaces: Sequence[str]) -> list[Any]:
        self.placed_calls += 1
        return [SimpleNamespace(org=sw.ORG, namespace=ns) for ns in namespaces]

    async def speaker_key(self, org: str) -> SpeakerKey:
        return SPEAKER_KEY

    async def found(
        self, entry: Any, keys: Sequence[str], *, skip: Collection[str] = ()
    ) -> AsyncIterator[list[str]]:
        self.keys.append(keys)
        if uris := sorted(u for u in self.docs if u not in skip):
            yield uris

    async def load(self, entry: Any, uris: Sequence[str]) -> dict[str, ShardDocument]:
        self.loads += 1
        return {u: self.docs[u] for u in uris if u in self.docs}

    async def load_keys(self, entry: Any, doc_keys: Collection[bytes]) -> dict[str, ShardDocument]:
        self.loads += 1
        return {u: d for u, d in self.docs.items() if doc_address(u) in doc_keys}

    async def heads(self, entry: Any, uris: Sequence[str]) -> dict[str, ShardDocument]:
        self.loads += 1
        return {u: replace(self.docs[u], loaded=None) for u in uris if u in self.docs}

    async def stored(self, entry: Any, doc_keys: Collection[bytes]) -> dict[bytes, ShardDocument]:
        self.loads += 1
        return {
            doc_address(u): replace(d, loaded=None)
            for u, d in self.docs.items()
            if doc_address(u) in doc_keys
        }

    async def held_of(self, entry: Any, uris: Collection[str]) -> dict[str, tuple[int, ...]]:
        return {u: (7,) for u in uris if u in self.held}

    async def wait(
        self, entry: Any, erasure_id: str, scope_type: str, waits: Sequence[content_speaker.Wait]
    ) -> None:
        if waits:
            found = [(w.doc.source_uri, w.holds, w.versions) for w in waits]
            self.waits.append((scope_type, found))
            self.waited |= {w.doc.source_uri: scope_type for w in waits}

    async def waited_of(self, entry: Any, erasure_id: str, uris: Collection[str]) -> set[str]:
        assert erasure_id == sw.ERASURE_ID
        return set(uris) & self.waited.keys()

    async def rewrite(
        self, entry: Any, key: SpeakerKey, d: LoadedDoc, planned: PlannedRewrite
    ) -> bool:
        assert key is SPEAKER_KEY and sw.SHIP not in planned.rewrite.text
        if self.moves:
            self.moves -= 1
            return False
        self.rewritten.append(d.source_uri)
        return True

    async def end(
        self,
        entry: Any,
        ends: Sequence[tuple[str, int]],
        *,
        kept: Collection[str],
        erasure_id: str,
        actor: str,
    ) -> None:
        self.ended.append((list(ends), set(kept)))
        if self.applies:
            for uri, version in ends:
                self.docs[uri] = _erased(self.docs[uri], version)


def _erased(d: ShardDocument, version: int) -> ShardDocument:
    heads = tuple(
        replace(h, state="erased") if h.content_version == version else h for h in d.heads
    )
    head = cb.current(heads)
    return replace(d, heads=heads, head=head, loaded=d.loaded if head is not None else None)


async def test_the_step_rewrites_and_ends_what_each_plan_names(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The documents are found by the stored scope's shard keys, and the versions end after
    the page's rewrites, the rewritten document's head kept."""
    gone = _doc(["live", "deleted"], ANAS_OTHER, uri=OTHER)
    shard = Shard(monkeypatch, {URI: _doc(["live", "live"], ANAS), OTHER: gone})
    assert await speaker_saga._rewrite_shards(_run(shard_keys=[KEY, "b" * 64])) == 1
    assert shard.keys == [(KEY, "b" * 64)]
    assert shard.rewritten == [URI]
    assert shard.ended == [([(URI, 1), (URI, 2), (OTHER, 1), (OTHER, 2)], {URI})]
    speaker_documents.audit_rewritten.assert_awaited_once()  # type: ignore[attr-defined]
    # Recorded before the writes, for the receipt: the rewrite, over the revision planned,
    # and the deleted document ended whole.
    rewrite = {"action": "rewrite", "rev": 2, "turns": 1, "retitled": False, "new": True}
    assert [(kind, ns, uri, json.loads(v)) for kind, ns, uri, v in shard.records] == [
        (speaker_saga.SHARD_DOCUMENT, sw.NS, URI, rewrite),
        (speaker_saga.SHARD_DOCUMENT, sw.NS, OTHER, {"action": "deleted", "rev": 2}),
    ]


async def test_the_receipt_counts_each_recorded_shard_document_main_did_not_record(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A rewrite counts once its head is past the revision recorded, a deleted document
    ended whole as a deleted one purged, versions ended below a head as a copy purged; an
    address main's records name is counted by main's, and one a wait of the erasure keeps
    by its release. A listed one main found no copy of counts as the shard's change, or as
    the wait that keeps it, not as already removed."""
    shard = Shard(
        monkeypatch,
        {URI: _doc(["live"], ANAS), OTHER: _doc(["live"], ANAS_OTHER, uri=OTHER)},
    )
    shard.waited = {"kb://eng/held": held_scope.SPEAKER_WAIT}
    recorded = {
        URI: {"action": "rewrite", "rev": 0, "turns": 2, "retitled": True, "new": True},
        OTHER: {"action": "rewrite", "rev": 1, "turns": 1},  # its head did not move
        "kb://eng/gone": {"action": "deleted", "rev": 1},
        "kb://eng/below": {"action": "ended", "rev": 1},
        "kb://eng/main": {"action": "ended", "rev": 1},
        "kb://eng/held": {"action": "ended", "rev": 1},
    }
    run = _run()

    main = {
        "document": {"kb://eng/main": "{}"},
        "already_removed": {"kb://eng/below": "", "kb://eng/held": ""},
    }

    async def values(kind: str, ns: str, keys: Sequence[str]) -> dict[str, str]:
        return {k: v for k, v in main.get(kind, {}).items() if k in keys}

    run.values = values  # type: ignore[method-assign]
    out = {**dict.fromkeys(speaker_saga._DOCUMENT_COUNTS, 0), "already_removed": 2}
    assert await speaker_saga._count_shard_page(run, sw.NS, out, recorded) == 3
    assert out == {
        **dict.fromkeys(out, 0),
        "documents_rewritten": 1,
        "turns_removed": 2,
        "titles_rewritten": 1,
        "found_after_preview": 1,
        "deleted_documents_purged": 1,
        "copies_purged": 1,
    }


async def test_a_held_document_waits_for_its_hold_and_the_rest_are_written(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The wait names no versions: its release judges the document as it is then."""
    shard = Shard(
        monkeypatch,
        {URI: _doc(["live"], ANAS), OTHER: _doc(["live", "live"], ANAS_OTHER, uri=OTHER)},
    )
    shard.held = {URI}
    assert await speaker_saga._rewrite_shards(_run()) == 1
    assert shard.waits == [(held_scope.SPEAKER_WAIT, [(URI, (7,), ())])]
    assert shard.rewritten == [OTHER]
    assert shard.ended == [([(OTHER, 1), (OTHER, 2)], {OTHER})]


async def test_a_head_that_moves_is_planned_again_once_then_fails_the_step(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    shard = Shard(monkeypatch, {URI: _doc(["live"], ANAS)})
    shard.moves = 1
    assert await speaker_saga._rewrite_shards(_run()) == 1
    assert shard.rewritten == [URI] and shard.loads == 2
    shard.moves, shard.rewritten = 2, []
    with pytest.raises(BackendUnavailableError, match="changed while the erasure"):
        await speaker_saga._rewrite_shards(_run())
    assert shard.rewritten == []


async def test_a_scope_stored_without_shard_keys_is_refused_once_a_namespace_is_placed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A restore's replay of a completed erasure reads the listed documents alone."""
    shard = Shard(monkeypatch, {URI: _doc(["live"], ANAS)})
    with pytest.raises(PreconditionFailedError) as refused:
        await speaker_saga._rewrite_shards(_run(shard_keys=None))
    assert refused.value.extra.get("reason") == "preview_stale"
    assert shard.rewritten == [] and shard.loads == 0
    assert await speaker_saga._rewrite_shards(_run(shard_keys=None, restored=True)) == 1

    async def none_placed(org: str, namespaces: Sequence[str]) -> list[Any]:
        return []

    monkeypatch.setattr(content_speaker, "placed", none_placed)
    assert await speaker_saga._rewrite_shards(_run(shard_keys=None)) == 0


async def test_the_census_counts_what_the_step_still_changes_but_what_a_wait_keeps(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A held document no wait keeps counts, as on the cell: the step runs again and writes
    its wait."""
    shard = Shard(
        monkeypatch,
        {
            URI: _doc(["live"], ANAS),
            OTHER: _doc(["live", "live"], BENS, uri=OTHER),
            "kb://eng/done": _doc(["live"], BENS, uri="kb://eng/done"),
            "kb://eng/held": _doc(["live"], ANAS, uri="kb://eng/held"),
        },
    )
    shard.held = {"kb://eng/held"}
    out: dict[str, int] = {}
    await speaker_saga._shard_residue(_run(), out)
    assert out == {speaker_saga.SHARD_RESIDUE: 3}
    shard.waited = {"kb://eng/held": held_scope.SPEAKER_WAIT}
    out = {}
    await speaker_saga._shard_residue(_run(), out)
    assert out == {speaker_saga.SHARD_RESIDUE: 2}
    # A wait another step of the erasure wrote over it keeps it too.
    shard.waited = {"kb://eng/held": held_scope.ADDED_ERASE}
    out = {}
    await speaker_saga._shard_residue(_run(), out)
    assert out == {speaker_saga.SHARD_RESIDUE: 2}


async def test_a_document_whose_holds_ended_before_its_release_counts_whatever_its_wait(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a wait of another step leaves a document whose holds ended to a release
    that keeps its head: the rewrite, which would leak a removed turn, writes nothing, and
    the census must still find the head."""
    monkeypatch.setattr(speaker_documents, "planned_rewrite", lambda *a, **k: None)
    shard = Shard(monkeypatch, {URI: _doc(["live"], ANAS)})

    async def residue() -> dict[str, int]:
        out: dict[str, int] = {}
        await speaker_saga._shard_residue(_run(), out)
        return out

    for scope in sorted(held_scope.SPEAKER_SCOPES):
        shard.waited, shard.held = {URI: scope}, {URI}
        assert await residue() == {}
        shard.held = set()
        assert await speaker_saga._rewrite_shards(_run()) == 0
        assert shard.rewritten == [] and await residue() == {speaker_saga.SHARD_RESIDUE: 1}


async def test_clickhouse_alone_reads_and_writes_no_shard(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    shard = Shard(monkeypatch, {URI: _doc(["live"], ANAS)})
    monkeypatch.setattr(speaker_saga.pg, "enabled", lambda: False)
    read = AsyncMock()
    monkeypatch.setattr(speaker_items, "read_shard_keys", read)
    monkeypatch.setattr(content_speaker, "shard_keys", read)
    assert await speaker_saga._rewrite_shards(_run(shard_keys=None)) == 0
    out: dict[str, int] = {}
    await speaker_saga._shard_residue(_run(shard_keys=None), out)
    scope = scopes.parse_speaker_scope(json.dumps(sw.request(preview_id=sw.PREVIEW_ID)))
    assert await speaker_saga._stored_shard_keys(sw.ORG, scope) is None
    assert await speaker_preview._identified_shard_keys(sw.ORG, {("slack", "U1")}) is None
    assert out == {} and shard.placed_calls == 0 and shard.loads == 0
    read.assert_not_awaited()


async def test_the_reads_of_documents_only_a_shard_holds_read_main_alone_under_clickhouse(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The preview, the steps, the status and a hold's view read no directory row and no
    shard under ClickHouse alone: each entry point answers main's reads as they are."""
    monkeypatch.setattr(speaker_saga.pg, "enabled", lambda: False)
    refused = AsyncMock(side_effect=AssertionError("a shard read under ClickHouse alone"))
    for name in (
        "placed",
        "shard_keys",
        "load",
        "heads",
        "documents_from",
        "head_facts",
        "held",
        "names_any",
    ):
        monkeypatch.setattr(content_speaker, name, refused)
    for name in ("erasure_waits", "holds_waiting", "released"):
        monkeypatch.setattr(content_holds, name, refused)
    main = {URI: ANAS.row}
    monkeypatch.setattr(speaker_documents, "derived_heads", AsyncMock(return_value=main))
    served = {URI: SimpleNamespace(row=ANAS.row)}
    monkeypatch.setattr(speaker_documents, "served_heads", AsyncMock(return_value=served))
    link = SimpleNamespace(namespace=sw.NS, source_uri=OTHER, item_namespace=sw.NS, item_uri=URI)
    monkeypatch.setattr(derived_rows, "documents_from", AsyncMock(return_value=[link]))
    version = derived_rows.Version(1, ("t", sw.SHIP))

    async def below(org: str, ns: str, revs: dict[str, int]) -> AsyncIterator[list[Any]]:
        yield [(u, version) for u in revs]

    monkeypatch.setattr(derived_rows, "revisions_below", below)

    # The preview: no directory row, so no key, no probe and no shard page.
    assert await speaker_preview._content_entries(sw.ORG) == []
    assert await speaker_preview._shard_hmacs(sw.ORG, set()) == {}
    assert await speaker_preview._on_shards({}, [], skip=set()) == []
    # The steps' head reads and their links.
    assert await speaker_saga.shard_documents(sw.ORG, sw.NS, [URI], {}) == {}
    assert await speaker_saga.derived_heads(sw.ORG, sw.NS, [URI, OTHER]) == (main, {})
    assert await speaker_saga.shard_heads(sw.ORG, sw.NS, [URI]) == {}
    assert await speaker_derived._links(sw.ORG, [(sw.NS, URI)], ()) == [(sw.NS, OTHER, sw.NS, URI)]
    pages = speaker_derived._revisions_below(sw.ORG, sw.NS, {URI: 2}, set())
    assert [page async for page in pages] == [[(URI, version)]]
    assert await speaker_added._served(sw.ORG, sw.NS, [URI]) == (served, {})
    assert await speaker_added._shard_holds(sw.ORG, sw.NS, [URI]) == {}
    assert await speaker_added._shard_facts(_run(), sw.NS, [URI], {}) == ({}, {})
    # The status, the receipt and a hold's view.
    for derived in (False, True):
        assert await hold_waits.shard_waits(sw.ORG, [sw.ERASURE_ID], derived=derived) == []
    assert await speaker_added._released_on_shards(sw.ORG, sw.ERASURE_ID, {sw.NS: [URI]}) == set()
    assert await speaker_added._shard_released_erased(sw.ORG, sw.ERASURE_ID) == 0
    assert await legal_holds._shard_waiting(sw.ORG, [sw.NS]) == []
    refused.assert_not_awaited()


# -- the keys a confirmation stores ---------------------------------------------------------


async def _hmacs(org: str, keys: Collection[str]) -> dict[str, str]:
    return dict(
        zip(sorted(keys), content_seal.speaker_hmacs(SPEAKER_KEY, sorted(keys)), strict=True)
    )


async def test_the_preview_records_the_shard_keys_of_the_ids_it_found_in_each_block(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A chat member id as a Slack id, another upstream id as a `uid`: each block records
    those it answers, [] for none."""
    monkeypatch.setattr(speaker_preview.pg, "enabled", lambda: True)
    monkeypatch.setattr(content_speaker, "shard_keys", _hmacs)
    found = {("slack", "U77"), ("zoom", "z-1")}
    keys = await speaker_preview._identified_shard_keys(sw.ORG, found)
    member = content_seal.speaker_hmacs(SPEAKER_KEY, [speaker_key("slack_id", "U77")])[0]
    account = content_seal.speaker_hmacs(SPEAKER_KEY, [speaker_key("uid", "zoom:z-1")])[0]
    assert keys == {("slack", "U77"): member, ("zoom", "z-1"): account}
    ctx = SimpleNamespace(shard_keys=keys)
    matched = [sm.MatchedId("slack", "U77", "identity"), sm.MatchedId("zoom", "z-2", "supplied")]
    [row] = speaker_preview._Ctx.shard_row(ctx, sw.NS, matched)  # type: ignore[arg-type]
    assert row == (
        speaker_items.PREVIEW_SHARD_KEYS,
        sw.NS,
        "",
        speaker_items.dumps({"keys": [member]}),
    )
    [row] = speaker_preview._Ctx.shard_row(ctx, sw.NS, [])  # type: ignore[arg-type]
    assert row[3] == speaker_items.dumps({"keys": []})
    assert speaker_preview._Ctx.shard_row(SimpleNamespace(shard_keys=None), sw.NS, matched) == []  # type: ignore[arg-type]


async def test_a_confirmation_stores_the_shard_keys_of_the_request_and_of_the_found_ids(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Her email's and Slack member id's HMACs, with those the record holds of the ids the
    preview found in the scope's namespaces; none when a namespace's block recorded none
    (an earlier build's, or one written with no speaker key), or with no speaker key now,
    while no namespace of the request is on a shard, and `preview_stale` once one is, an
    included mirror too, before any step runs."""
    recorded = {sw.NS: ["c" * 64], "ops": ["d" * 64, "c" * 64]}
    on_shards: list[str] = []
    asked_placed: list[Sequence[str]] = []

    async def read(org: str, preview_id: str, namespaces: Sequence[str]) -> dict[str, list[str]]:
        assert preview_id == sw.PREVIEW_ID
        return {ns: recorded[ns] for ns in namespaces if ns in recorded}

    async def placed(org: str, namespaces: Sequence[str]) -> list[Any]:
        asked_placed.append(tuple(namespaces))
        return [SimpleNamespace(namespace=ns) for ns in namespaces if ns in on_shards]

    monkeypatch.setattr(speaker_saga.pg, "enabled", lambda: True)
    monkeypatch.setattr(speaker_items, "read_shard_keys", read)
    monkeypatch.setattr(content_speaker, "shard_keys", _hmacs)
    monkeypatch.setattr(content_speaker, "placed", placed)
    request = sw.request(
        preview_id=sw.PREVIEW_ID,
        slack_ids=["U0123ABCD"],
        namespaces=[sw.NS, "ops"],
        mirrors={MIRROR: "include"},
    )
    scope = scopes.parse_speaker_scope(json.dumps(request))
    asked = await _hmacs(
        sw.ORG, [speaker_key("email", sw.EMAIL), speaker_key("slack_id", "U0123ABCD")]
    )
    assert await speaker_saga._stored_shard_keys(sw.ORG, scope) == sorted(
        {*asked.values(), "c" * 64, "d" * 64}
    )
    assert asked_placed == []
    del recorded["ops"]
    assert await speaker_saga._stored_shard_keys(sw.ORG, scope) is None
    assert asked_placed == [(sw.NS, "ops", MIRROR)]
    on_shards.append(MIRROR)
    with pytest.raises(PreconditionFailedError) as refused:
        await speaker_saga._stored_shard_keys(sw.ORG, scope)
    assert refused.value.extra.get("reason") == "preview_stale"
    assert "Preview again" in str(refused.value)

    async def no_key(org: str, keys: Collection[str]) -> None:
        return None

    on_shards.clear()
    recorded["ops"] = []
    monkeypatch.setattr(content_speaker, "shard_keys", no_key)
    assert await speaker_saga._stored_shard_keys(sw.ORG, scope) is None
    on_shards.append("ops")
    with pytest.raises(PreconditionFailedError):
        await speaker_saga._stored_shard_keys(sw.ORG, scope)


# -- what a rewrite answers -----------------------------------------------------------------


async def test_a_rewrite_answers_a_move_a_hold_read_and_a_head_gone_as_the_saga_needs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Written over the loaded head as a rewrite; False for a head moved, deleted or gone
    since the load (HeadMoved raised before anything is sent, or the writer's refusal);
    MoveHoldsWriters, whose attempt the saga gives back, for a move's WriterStarting;
    HoldsUnreadableError as it is, whose attempt the saga gives back too; any other refusal
    BackendUnavailableError."""
    # What each commit raises, or the refusal it answers (None: written).
    raised: list[BaseException | None] = []
    refused: list[Exception | None] = []
    sent: list[dict[str, Any]] = []

    async def commit(rows: Sequence[dict[str, Any]], **kw: Any) -> dict[str, Exception]:
        assert kw["rewrite"] is True and kw["over"] == {URI: ANAS.row.version}
        sent.append(dict(rows[0]))
        if (error := raised.pop(0)) is not None:
            raise error
        answer = refused.pop(0)
        return {} if answer is None else {URI: answer}

    async def plan_text(text: str, **_kw: Any) -> list[Chunk]:
        return [Chunk(idx=0, text=text, context="")]

    async def moving(_entry: Any) -> bool:
        return True

    monkeypatch.setattr(content_documents, "commit", commit)
    monkeypatch.setattr(writes, "plan_text", plan_text)
    monkeypatch.setattr(content_erasure, "_moving", moving)
    # As a shard's load reads it: a row id main never stored.
    loaded = dataclasses.replace(
        ANAS, row=ANAS.row.model_copy(update={"doc_id": str(uuid.uuid4())})
    )
    p = speaker_saga.plan_document(_run(), sw.NS, loaded, {})
    assert p is not None
    planned = speaker_documents.planned_rewrite(loaded, p.m, p.retitle_at, erasure_id="e")
    assert planned is not None

    async def rewrite() -> bool:
        return await content_speaker.rewrite(ENTRY, SPEAKER_KEY, loaded, planned)  # type: ignore[arg-type]

    raised[:], refused[:] = [None, HeadMoved(URI), None], [None, HeadMoved(URI)]
    assert await rewrite() is True
    assert sent[0]["revision"] == ANAS.row.revision + 1 and sw.SHIP not in sent[0]["content"]
    assert (await rewrite(), await rewrite()) == (False, False)
    raised[:] = [WriterStarting(30)]
    with pytest.raises(MoveHoldsWriters) as held:
        await rewrite()
    assert saga._gives_back_attempt(saga_steps.ErasureStepError("speaker.rewrite", held.value))
    unread = HoldsUnreadableError("holds")
    raised[:], refused[:] = [None, None], [unread, DocumentErased()]
    with pytest.raises(HoldsUnreadableError) as holds:
        await rewrite()
    assert holds.value is unread
    assert saga._gives_back_attempt(saga_steps.ErasureStepError("speaker.rewrite", holds.value))
    with pytest.raises(BackendUnavailableError, match="refused a speaker erasure's rewrite"):
        await rewrite()


# -- the versions a step ends --------------------------------------------------------------


def test_a_pick_names_the_versions_no_erasure_ended() -> None:
    """A version's revision is its number here."""
    d = _doc(["deleted", "erased", "deleted", "live"])
    assert d.ends() == [(URI, 1), (URI, 3), (URI, 4)]
    assert d.ends_below() == [(URI, 1), (URI, 3)]
    assert d.ends_through(3) == [(URI, 1), (URI, 3)]
    # A scrub keeps the head, even when it names the head's revision.
    assert d.ends_at({2, 3, 4}) == [(URI, 3)]
    assert d.ends_of({2, 3, 4}) == [(URI, 3), (URI, 4)]
    assert d.newest() == 4
    gone = _doc(["deleted", "erased"])
    assert gone.ends_below() == gone.ends() == [(URI, 1)]


def _every(d: ShardDocument) -> list[tuple[str, int]]:
    return d.ends()


def _through(revision: int) -> speaker_saga.ShardPick:
    return lambda d: d.ends_through(revision)


async def test_a_derived_documents_ends_wait_for_a_hold_with_the_versions_they_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A document its pick names nothing of is left alone, one whose head stays is audited
    with its older versions, and the census counts a held document until its wait is
    written."""
    done = "kb://eng/done"
    shard = Shard(
        monkeypatch,
        {
            URI: _doc(["deleted", "live"]),
            OTHER: _doc(["deleted", "live"], uri=OTHER),
            done: _doc(["erased", "live"], uri=done),
        },
    )
    shard.held = {OTHER}
    picks = {sw.NS: {URI: _every, OTHER: _through(1), done: _through(1)}}
    scope = held_scope.DERIVED_ERASE
    assert await speaker_saga.shard_documents_left(_run(), picks) == 2
    assert await speaker_saga.end_shard_documents(_run(), scope, picks) == {sw.NS}
    assert shard.waits == [(scope, [(OTHER, (7,), (1,))])]
    assert shard.ended == [([(URI, 1), (URI, 2)], set())]
    assert await speaker_saga.shard_documents_left(_run(), picks) == 1  # URI's stand-in
    # Once its hold ends, the step ends the held document's versions itself.
    shard.held = set()
    assert await speaker_saga.shard_documents_left(_run(), picks) == 2

    shard.ended, shard.waits = [], []
    assert await speaker_saga.end_shard_documents(_run(), scope, {sw.NS: {done: _every}}) == {sw.NS}
    assert shard.ended == [([(done, 2)], set())]
    # Nothing to end: no namespace changed.
    shard.docs[done] = _doc(["erased", "erased"], uri=done)
    assert await speaker_saga.end_shard_documents(_run(), scope, {sw.NS: {done: _every}}) == set()


async def test_a_held_added_documents_wait_names_no_versions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Its release reads the heads as they are then, as the cell's release of a held added
    document does."""
    shard = Shard(monkeypatch, {URI: _doc(["deleted", "live"]), OTHER: _doc(["live"], uri=OTHER)})
    shard.held = {URI, OTHER}
    for scope in (held_scope.ADDED_ERASE, held_scope.ADDED_BELOW):
        pick = speaker_added._release_pick(scope)
        await speaker_saga.end_shard_documents(_run(), scope, {sw.NS: {URI: pick, OTHER: pick}})
    assert shard.waits == [
        (held_scope.ADDED_ERASE, [(URI, (7,), ()), (OTHER, (7,), ())]),
        (held_scope.ADDED_BELOW, [(URI, (7,), ())]),
    ]
    assert shard.ended == [([], set())] * 2


def _entry(selected: frozenset[str] | None = None) -> Any:
    scope = sw.stored(sw.request())
    return sw.entry_of(scope, selected=None if selected is None else {"x": selected})


def _erased_record(**value: Any) -> dict[str, Any]:
    """The saga's `erased` record of an address."""
    return {"rev": 2, "deleted": False, **value}


def test_the_release_plan_judges_a_head_as_the_cells_release_does() -> None:
    se = _entry()
    plan = speaker_saga.released_shard_plan(
        se, _doc(["deleted", "live"], ANAS), mirror=False, record=None, erasure_id=sw.ERASURE_ID
    )
    assert plan is not None
    planned, ends = plan
    assert planned is not None and sw.SHIP not in planned.rewrite.text
    assert ends == [(URI, 1), (URI, 2)]
    # A live head that no longer holds her stays, and the versions below it end.
    assert speaker_saga.released_shard_plan(
        se, _doc(["deleted", "live"], BENS), mirror=False, record=None, erasure_id=""
    ) == (None, [(URI, 1)])
    # A deleted head that holds her ends with every version, and so does the deleted
    # document the saga recorded erased, by its doc_id.
    deleted = _erased_record(deleted=True, doc_id=BENS.row.doc_id)
    for doc, record in ((ANAS, None), (BENS, deleted)):
        assert speaker_saga.released_shard_plan(
            se, _doc(["live", "deleted"], doc), mirror=False, record=record, erasure_id=""
        ) == (None, [(URI, 1), (URI, 2)])
    # Any other deleted head stays, as on the cell: one no record names, one recorded erased
    # under a live head, and a document written at the address during the hold.
    since = _erased_record(deleted=True, doc_id="d-3-written-since")
    for record in (None, _erased_record(), since):
        assert speaker_saga.released_shard_plan(
            se, _doc(["live", "deleted"], BENS), mirror=False, record=record, erasure_id=""
        ) == (None, [(URI, 1)])
    # No head: every version left ends.
    assert speaker_saga.released_shard_plan(
        se, _doc(["deleted", "erased"]), mirror=False, record=None, erasure_id=""
    ) == (None, [(URI, 1)])


def test_a_release_whose_rewrite_would_leak_writes_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(speaker_documents, "planned_rewrite", lambda *a, **k: None)
    plan = speaker_saga.released_shard_plan(
        _entry(), _doc(["live"], ANAS), mirror=False, record=None, erasure_id=""
    )
    assert plan is None


class Release(Shard):
    """A shard whose namespace's entry is `entry`, the saga's `erased` records, and the
    decisions each document's head quotes, purged unless `unconfirmed`."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, docs: dict[str, ShardDocument]) -> None:
        super().__init__(monkeypatch, docs)
        self.entry: Any = _entry()
        self.erased: dict[str, str] = {}
        self.decisions: dict[str, set[Any]] = {}
        self.unconfirmed: set[Any] = set()
        self.purged: list[set[Any]] = []
        self.noted: list[tuple[bytes, list[str]]] = []
        self.dropped: list[set[str]] = []
        monkeypatch.setattr(speaker_saga.mirrors, "home_of", self.home_of)
        monkeypatch.setattr(speaker_saga.speaker_entries, "entry", self.entry_of)
        monkeypatch.setattr(speaker_saga.speaker_items, "values", self.values)
        monkeypatch.setattr(speaker_saga, "_in_reach", self.in_reach)
        monkeypatch.setattr(speaker_saga, "_purge_keys", self.purge)
        monkeypatch.setattr(speaker_saga, "drop_answer_caches", self.drop)
        monkeypatch.setattr(content_speaker, "note_decisions", self.note)

    async def home_of(self, org: str, ns: str) -> str:
        return ns

    async def entry_of(self, org: str, ns: str, entry_id: str) -> Any:
        assert entry_id == speaker_saga.speaker_entries.entry_id_of(sw.ERASURE_ID, ns)
        return self.entry

    async def values(
        self, org: str, erasure_id: str, kind: str, ns: str, keys: Sequence[str]
    ) -> dict[str, str]:
        assert kind == "erased"
        return {k: v for k, v in self.erased.items() if k in keys}

    async def in_reach(self, org: str, ns: str, d: LoadedDoc, *a: Any, **k: Any) -> set[Any]:
        return self.decisions.get(d.source_uri, set())

    async def purge(self, org: str, ns: str, keys: set[Any], *, erasure_id: str) -> set[Any]:
        if keys:
            self.purged.append(set(keys))
        return keys & self.unconfirmed

    async def drop(self, org: str, namespaces: Collection[str]) -> None:
        self.dropped.append(set(namespaces))

    async def note(
        self, entry: Any, erasure_id: str, d: ShardDocument, freed: Any, keys: Collection[str]
    ) -> None:
        self.noted.append((doc_address(d.source_uri), sorted(keys)))


def _freed(*uris: str, keys: Collection[str] = ()) -> dict[bytes, content_speaker.Freed]:
    return {doc_address(u): content_speaker.Freed((7,), frozenset(keys)) for u in uris}


DECISION = ("eng", "-", "-", "-", "decisions/ship")
RECORDED = ("eng", "-", "-", "-", "decisions/demo")


async def test_the_release_rewrites_the_held_documents_and_ends_their_versions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A rewrite whose head moved keeps its wait for a later pass, with nothing of it
    ended; so does one that would leak."""
    shard = Release(
        monkeypatch,
        {URI: _doc(["deleted", "live"], ANAS), OTHER: _doc(["live", "live"], BENS, uri=OTHER)},
    )
    docs = _freed(URI, OTHER)
    left = await speaker_saga.release_on_shard(ENTRY, sw.ERASURE_ID, docs)  # type: ignore[arg-type]
    assert left == set() and shard.rewritten == [URI]
    assert shard.ended == [([(URI, 1), (URI, 2), (OTHER, 1)], {OTHER, URI})]
    speaker_documents.audit_rewritten.assert_awaited_once()  # type: ignore[attr-defined]

    shard.ended, shard.rewritten, shard.moves = [], [], 1
    left = await speaker_saga.release_on_shard(ENTRY, sw.ERASURE_ID, docs)  # type: ignore[arg-type]
    assert left == {doc_address(URI)} and shard.ended == [([(OTHER, 1)], {OTHER})]

    shard.ended = []
    monkeypatch.setattr(speaker_documents, "planned_rewrite", lambda *a, **k: None)
    left = await speaker_saga.release_on_shard(ENTRY, sw.ERASURE_ID, docs)  # type: ignore[arg-type]
    assert left == {doc_address(URI)} and shard.rewritten == []


async def test_the_release_ends_the_deleted_document_the_saga_recorded_erased_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """By the doc_id its record names, as `_release_deleted` does on the cell: a document
    written at the address during the hold and deleted keeps its deleted head."""
    shard = Release(monkeypatch, {URI: _doc(["live", "deleted"], BENS)})
    shard.erased = {URI: json.dumps(_erased_record(deleted=True, doc_id=BENS.row.doc_id))}
    assert await speaker_saga.release_on_shard(ENTRY, sw.ERASURE_ID, _freed(URI)) == set()  # type: ignore[arg-type]
    assert shard.ended == [([(URI, 1), (URI, 2)], set())]

    shard.ended = []
    shard.erased = {URI: json.dumps(_erased_record(deleted=True, doc_id="d-3-written-since"))}
    assert await speaker_saga.release_on_shard(ENTRY, sw.ERASURE_ID, _freed(URI)) == set()  # type: ignore[arg-type]
    assert shard.ended == [([(URI, 1)], {URI})]


async def test_the_release_purges_the_decisions_first_and_waits_while_one_is_unconfirmed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Those its head quotes and those its waits record, the new ones named on the waits
    before the purge, as `erase_released` does on the cell."""
    shard = Release(monkeypatch, {URI: _doc(["deleted", "live"], ANAS)})
    shard.decisions = {URI: {DECISION}}
    shard.unconfirmed = {DECISION}
    recorded = [speaker_saga.key_text(RECORDED)]
    docs = _freed(URI, keys=recorded)
    left = await speaker_saga.release_on_shard(ENTRY, sw.ERASURE_ID, docs)  # type: ignore[arg-type]
    assert left == {doc_address(URI)}
    assert shard.purged == [{DECISION, RECORDED}]
    noted = sorted([*recorded, speaker_saga.key_text(DECISION)])
    assert shard.noted == [(doc_address(URI), noted)]
    assert shard.rewritten == [] and shard.ended == [([], set())]

    shard.unconfirmed, shard.purged = set(), []
    left = await speaker_saga.release_on_shard(ENTRY, sw.ERASURE_ID, docs)  # type: ignore[arg-type]
    assert left == set() and shard.rewritten == [URI]
    assert shard.purged == [{DECISION, RECORDED}]


async def test_a_release_whose_entry_is_gone_purges_only_the_recorded_decisions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A namespace erasure removed the entry with the namespace's documents; the keys the
    waits record may lie in other namespaces of the entry's reach."""
    shard = Release(monkeypatch, {URI: _doc(["live"], ANAS)})
    shard.entry = None
    docs = _freed(URI, keys=[speaker_saga.key_text(RECORDED)])
    assert await speaker_saga.release_on_shard(ENTRY, sw.ERASURE_ID, docs) == set()  # type: ignore[arg-type]
    assert shard.purged == [{RECORDED}] and shard.loads == 0 and shard.ended == []


async def test_a_release_reaches_the_versions_of_a_headless_document_the_saga_recorded_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """As `erase_released` does on the cell: a document with no head left that the saga
    did not record `erased` purges only the keys its waits record."""
    shard = Release(monkeypatch, {URI: _doc(["erased"])})
    headless = AsyncMock(return_value={DECISION})
    monkeypatch.setattr(speaker_saga, "_headless_reach", headless)
    assert await speaker_saga.release_on_shard(ENTRY, sw.ERASURE_ID, _freed(URI)) == set()  # type: ignore[arg-type]
    assert shard.purged == [] and shard.noted == []
    headless.assert_not_awaited()

    shard.erased = {URI: json.dumps(_erased_record())}
    assert await speaker_saga.release_on_shard(ENTRY, sw.ERASURE_ID, _freed(URI)) == set()  # type: ignore[arg-type]
    assert shard.purged == [{DECISION}]
    assert shard.noted == [(doc_address(URI), [speaker_saga.key_text(DECISION)])]


async def test_the_release_of_an_added_wait_reads_the_heads_as_they_are_then(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A version written during the hold is taken too, by the rule the wait's scope names;
    a derived document's wait ends only the versions it names. The namespace's cached
    answers go once anything ended."""
    erased, below, derived = "kb://eng/a", "kb://eng/b", "kb://eng/c"
    shard = Release(
        monkeypatch,
        {
            erased: _doc(["deleted", "live", "live"], uri=erased),
            below: _doc(["deleted", "live", "live"], uri=below),
            derived: _doc(["deleted", "live", "live"], uri=derived),
        },
    )
    waits = [
        (doc_address(erased), held_scope.ADDED_ERASE, ()),
        (doc_address(below), held_scope.ADDED_BELOW, ()),
        (doc_address(derived), held_scope.DERIVED_ERASE, (1,)),
    ]
    await speaker_saga.release_ends_on_shard(ENTRY, sw.ERASURE_ID, waits)  # type: ignore[arg-type]
    [(ended, kept)] = shard.ended
    assert sorted(ended) == [
        (erased, 1),
        (erased, 2),
        (erased, 3),
        (below, 1),
        (below, 2),
        (derived, 1),
    ]
    assert kept == {below, derived} and shard.dropped == [{sw.NS}]

    shard.ended, shard.dropped = [], []
    shard.docs = {erased: _doc(["erased", "erased"], uri=erased)}
    await speaker_saga.release_ends_on_shard(ENTRY, sw.ERASURE_ID, waits[:1])  # type: ignore[arg-type]
    assert shard.ended == [([], set())] and shard.dropped == []


# -- the derived and added steps -----------------------------------------------------------


def test_the_derived_picks_end_what_each_recorded_document_decision_names() -> None:
    erase = json.dumps({"kind": "document", "action": "erase", "uri": URI, "revision": 3})
    scrub = json.dumps({"kind": "document", "action": "scrub", "uri": OTHER, "revisions": [1]})
    kept = json.dumps({"kind": "document", "action": "keep", "uri": "kb://eng/k"})
    memory = json.dumps({"kind": "memory", "action": "erase", "head": 2})
    rows = [
        ("derived", sw.NS, k, v)
        for k, v in (("a", erase), ("b", scrub), ("c", kept), ("d", memory))
    ]
    picks = speaker_derived._shard_picks(rows)
    assert {scope: {ns: sorted(p) for ns, p in by.items()} for scope, by in picks.items()} == {
        held_scope.DERIVED_ERASE: {sw.NS: [URI]},
        held_scope.DERIVED_SCRUB: {sw.NS: [OTHER]},
    }
    d = _doc(["deleted", "deleted", "live", "live"])
    assert picks[held_scope.DERIVED_ERASE][sw.NS][URI](d) == [(URI, 1), (URI, 2), (URI, 3)]
    other = _doc(["deleted", "live"], uri=OTHER)
    assert picks[held_scope.DERIVED_SCRUB][sw.NS][OTHER](other) == [(OTHER, 1)]


def _added(**v: Any) -> dict[str, Any]:
    return {"kind": "document", **v}


def test_the_added_picks_follow_each_outcome_and_the_one_a_hold_keeps_for_its_release() -> None:
    rows = [
        (sw.NS, "kb://eng/a", _added(outcome="erased", label="erased_whole")),
        (sw.NS, "kb://eng/b", _added(outcome="erased", label="head_clear")),
        (sw.NS, "kb://eng/c", _added(outcome="head_kept")),
        (sw.NS, "kb://eng/d", _added(outcome="held", released="erased", label="erased_whole")),
        (sw.NS, "kb://eng/e", _added(outcome="units_removed")),  # the rewrite's, searched
        ("other", "kb://other/f", _added(outcome="units_removed")),
        ("other", "kb://other/g", _added(outcome="held", released="units_removed")),
        # Main holds it no more: its copy on the shard takes what its label applies.
        (sw.NS, "kb://eng/h", _added(outcome="already_removed", label="head_kept")),
        (sw.NS, "m1", {"kind": "memory", "outcome": "erased"}),
    ]
    picks, units = speaker_added._shard_picks(_run(), rows)
    assert {scope: sorted(by[sw.NS]) for scope, by in picks.items()} == {
        held_scope.ADDED_ERASE: ["kb://eng/a", "kb://eng/d"],
        held_scope.ADDED_BELOW: ["kb://eng/b", "kb://eng/c", "kb://eng/h"],
    }
    assert units == {"other": ["kb://other/f", "kb://other/g"]}
    # A repository's document keeps its head on the shard, a deleted one too, as the cell's
    # purge below a head keeps it.
    below = picks[held_scope.ADDED_BELOW][sw.NS]["kb://eng/c"]
    assert below(_doc(["deleted", "live"])) == [(URI, 1)]
    assert below(_doc(["live", "deleted"])) == [(URI, 1)]
    whole = picks[held_scope.ADDED_ERASE][sw.NS]["kb://eng/a"]
    assert whole(_doc(["deleted", "live"])) == [(URI, 1), (URI, 2)]


def _recorded(rows: Sequence[tuple[str, str, str, str]]) -> Any:
    async def recorded(kind: str, ns: Any, *, limit: int) -> AsyncIterator[list[Any]]:
        yield [r for r in rows if r[0] == kind]

    return recorded


async def test_the_derived_step_ends_its_documents_on_shards_and_drops_their_caches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Whatever main's copies were judged; the census counts what the shard still holds."""
    shard = Release(monkeypatch, {URI: _doc(["live", "live", "live"])})
    erase = json.dumps({"kind": "document", "action": "erase", "uri": URI, "revision": 2})
    run = _run()
    run.recorded = _recorded([("derived", sw.NS, "a", erase)])  # type: ignore[method-assign]
    run.save = AsyncMock()  # type: ignore[method-assign]
    monkeypatch.setattr(speaker_derived, "_judge", AsyncMock())
    monkeypatch.setattr(speaker_derived, "_apply", AsyncMock(return_value=(set(), 0)))
    monkeypatch.setattr(speaker_derived, "_counts", AsyncMock(return_value=({}, set())))
    monkeypatch.setattr(speaker_derived.speaker_outside, "note_recorded", AsyncMock())
    monkeypatch.setattr(speaker_derived.speaker_outside, "mark", AsyncMock())
    monkeypatch.setattr(speaker_derived.speaker_outside, "note_reached", lambda *a: None)
    scope = held_scope.DERIVED_ERASE
    picks = speaker_derived._shard_picks([("derived", sw.NS, "a", erase)])[scope]
    assert await speaker_saga.shard_documents_left(run, picks) == 1
    shard.applies = True
    await speaker_derived.step(run)
    assert shard.ended == [([(URI, 1), (URI, 2)], {URI})]
    assert shard.dropped == [{sw.NS}]
    assert await speaker_saga.shard_documents_left(run, picks) == 0


async def test_the_added_step_ends_and_rewrites_its_documents_on_shards(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A document main holds no more takes what its label applies on the shard; the
    person's item in a namespace the preview did not search is rewritten there."""
    item = "kb://other/item"
    meeting = sw.meeting(item, [("Ana Ruiz", sw.SHIP), ("Ben Ode", sw.DEMO)])
    shard = Release(
        monkeypatch, {URI: _doc(["deleted", "live"]), item: _doc(["live"], meeting, uri=item)}
    )
    gone = "already_removed"
    rows = [
        ("added", sw.NS, URI, json.dumps(_added(outcome=gone, label="erased_whole"))),
        ("added", "other", item, json.dumps(_added(outcome=gone, label="matched_item"))),
    ]
    run = _run()
    run.recorded = _recorded(rows)  # type: ignore[method-assign]
    run.save = AsyncMock()  # type: ignore[method-assign]
    assert await speaker_added.residue(run) == {speaker_added.SHARD_RESIDUE: 2}
    shard.applies = True
    await speaker_added.step(run)
    assert shard.rewritten == [item]
    assert ([(URI, 1), (URI, 2)], set()) in shard.ended
    assert shard.dropped == [{sw.NS, "other"}]


async def test_the_derived_and_added_steps_read_no_record_for_shards_under_clickhouse_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(speaker_derived.pg, "enabled", lambda: False)
    monkeypatch.setattr(speaker_added.pg, "enabled", lambda: False)
    run = _run()
    run.recorded = None  # type: ignore[assignment,method-assign]  # a read would fail
    await speaker_derived._apply_shards(run)
    await speaker_added._apply_shards(run)


# -- a copy on main and on a shard -----------------------------------------------------------


def test_a_shard_copy_whose_head_moved_on_from_mains_is_judged_apart() -> None:
    """A copy whose head is at main's revision and state follows main's judgement; one
    past it, or deleted where main's is live, is judged on its own; one with no head is
    not."""
    d = _doc(["live", "live"], ANAS)  # its head at revision 2
    assert not speaker_saga.moved_on(d, (2, False))
    assert speaker_saga.moved_on(d, (1, False))
    assert speaker_saga.moved_on(d, (2, True))
    assert not speaker_saga.moved_on(_doc(["erased"]), (1, False))


def _wait(uri: str, *, waiting: bool, holds: tuple[int, ...] = (7,)) -> content_holds.ShardWait:
    return content_holds.ShardWait(sw.NS, sw.ERASURE_ID, doc_address(uri), waiting, holds)


async def test_a_shard_wait_counts_only_where_mains_rows_do_not(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A document main holds a row of for the erasure is counted by that row: its shard
    wait counts only while it waits and main's row is done, as `settled`, and adds nothing
    to what the erasure skipped. One main holds no row of counts waiting or done and
    skipped. Main's rows are read for the addresses the shards found alone."""
    monkeypatch.setattr(hold_waits.pg, "enabled", lambda: True)
    both, settled, alone, done, freed = (f"kb://eng/{n}" for n in "abcde")
    found = [
        _wait(both, waiting=True),
        _wait(settled, waiting=True),
        _wait(alone, waiting=True),
        _wait(done, waiting=False, holds=()),
        _wait(freed, waiting=False, holds=()),
    ]
    monkeypatch.setattr(content_holds, "erasure_waits", AsyncMock(return_value=found))
    main = [
        (sw.ERASURE_ID, sw.NS, both, True),
        (sw.ERASURE_ID, sw.NS, settled, False),
        (sw.ERASURE_ID, sw.NS, done, False),
    ]
    states = AsyncMock(return_value=main)
    monkeypatch.setattr(hold_waits.store, "wait_states", states)

    out = await hold_waits.shard_waits(sw.ORG, [sw.ERASURE_ID], derived=False)

    assert out == [
        hold_waits.ShardWaits(sw.NS, sw.ERASURE_ID, False, (), 1, 1),
        hold_waits.ShardWaits(
            sw.NS, sw.ERASURE_ID, True, (7,), 2, 1, settled=(doc_address(settled),)
        ),
    ]
    states.assert_awaited_once_with(sw.ORG, [sw.ERASURE_ID], [sw.NS], {w.doc_key for w in found})
    skipped: dict[str, int] = defaultdict(int)
    waits: dict[tuple[str, int | None, str], list[int]] = defaultdict(lambda: [0, 0])
    hold_waits._count_shard_waits(out, {sw.NS: None}, skipped, waits)
    assert skipped == {sw.ERASURE_ID: 2}
    assert dict(waits) == {(sw.ERASURE_ID, 7, sw.NS): [2, 0]}


async def test_a_holds_view_counts_a_shard_wait_only_where_main_waits_on_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A hold's waiting erasures count a document main still waits on by main's row, and
    one under each hold its shard's waits name otherwise."""
    monkeypatch.setattr(legal_holds.pg, "enabled", lambda: True)
    found = [
        (sw.NS, 7, sw.ERASURE_ID, doc_address(URI)),
        (sw.NS, 7, sw.ERASURE_ID, doc_address(OTHER)),
        (sw.NS, 8, sw.ERASURE_ID, doc_address(OTHER)),
    ]
    monkeypatch.setattr(content_holds, "holds_waiting", AsyncMock(return_value=found))
    waiting = AsyncMock(return_value={(sw.NS, sw.ERASURE_ID, URI)})
    monkeypatch.setattr(legal_holds.store, "waiting_addresses", waiting)

    assert await legal_holds._shard_waiting(sw.ORG, [sw.NS]) == [
        (sw.NS, 7, sw.ERASURE_ID, 1),
        (sw.NS, 8, sw.ERASURE_ID, 1),
    ]
    waiting.assert_awaited_once_with(
        sw.ORG, [sw.ERASURE_ID], [sw.NS], {doc_address(URI), doc_address(OTHER)}
    )


async def test_a_derived_documents_shard_waits_are_those_of_its_erase_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The receipt's derived figures count a shard's waits of documents erased whole, never
    a scrub's; the hold fields count every other scope's, one row a document."""
    entry = SimpleNamespace(
        org=sw.ORG, namespace=sw.NS, org_id=1, ns_id=2, state="live", shard_ids=lambda: [3]
    )
    monkeypatch.setattr(
        content_holds.content_directory, "org_entries", AsyncMock(return_value=[entry])
    )
    monkeypatch.setattr(content_holds.content_directory, "writer_client", AsyncMock())
    monkeypatch.setattr(content_holds.content_directory, "owned_keys", lambda on, shard: {})
    asked: list[tuple[tuple[str, ...], bool]] = []

    async def erasure_waits(c: Any, org_id: int, names: Any, erasures: Any, **kw: Any) -> list[Any]:
        asked.append((tuple(kw["scopes"]), kw["within"]))
        return []

    monkeypatch.setattr(content_holds.store, "erasure_waits", erasure_waits)
    await content_holds.erasure_waits(sw.ORG, [sw.ERASURE_ID], derived=True)
    await content_holds.erasure_waits(sw.ORG, [sw.ERASURE_ID], derived=False)
    erase, scrub = held_scope.DERIVED_ERASE, held_scope.DERIVED_SCRUB
    assert asked == [((erase,), True), ((erase, scrub), False)]


async def test_a_refused_shard_rewrite_records_nothing_for_the_receipt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A rewrite that would leak a removed turn writes nothing and records nothing: its
    head keeps her words, so the receipt counts none of it, and the versions below it
    end."""
    shard = Shard(monkeypatch, {URI: _doc(["live", "live"], ANAS)})
    monkeypatch.setattr(speaker_documents, "planned_rewrite", lambda *a, **kw: None)
    assert await speaker_saga._rewrite_shards(_run()) == 0
    assert shard.rewritten == [] and shard.records == []
    assert shard.ended == [([(URI, 1)], {URI})]


class _Finds:
    """The content_speaker reads of the preview's shard pages, and the pages loaded."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, docs: dict[str, ShardDocument]) -> None:
        self.docs = docs
        self.loaded: list[list[str]] = []
        monkeypatch.setattr(content_speaker, "found", self.found)
        monkeypatch.setattr(content_speaker, "heads", self.heads)
        monkeypatch.setattr(content_speaker, "load", self.load)
        monkeypatch.setattr(content_speaker, "held", AsyncMock(return_value={}))

    async def found(
        self, entry: Any, keys: Sequence[str], *, skip: Collection[str] = ()
    ) -> AsyncIterator[list[str]]:
        assert keys == [KEY]
        yield sorted(u for u in self.docs if u not in skip)

    async def heads(self, entry: Any, uris: Sequence[str]) -> dict[str, ShardDocument]:
        return {u: replace(self.docs[u], loaded=None) for u in uris if u in self.docs}

    async def load(self, entry: Any, uris: Sequence[str]) -> dict[str, ShardDocument]:
        self.loaded.append(list(uris))
        return {u: self.docs[u] for u in uris}


def _on_main(uris: Collection[str]) -> Any:
    async def head_facts(org: str, ns: str, keys: Sequence[str]) -> dict[str, Any]:
        return {u: SimpleNamespace(revision=1, deleted=False) for u in keys if u in uris}

    return head_facts


async def test_the_preview_loads_a_shards_documents_only_under_its_bound(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The shard pages read the heads first and list those main holds no head of and those
    whose head moved on from main's, live and deleted apart; past the bound of each, the
    rest count in `documents_more` unloaded. One main's pages listed is skipped."""
    uris = {n: f"kb://eng/{n}" for n in ("a1", "a2", "a3", "m", "n", "z", "listed")}
    meetings = {n: sw.meeting(u, [("Ana Ruiz", sw.SHIP)]) for n, u in uris.items()}
    docs = {uris[n]: _doc(["live"], meetings[n], uri=uris[n]) for n in ("a1", "a2", "a3", "n")}
    docs[uris["m"]] = _doc(["live", "live"], meetings["m"], uri=uris["m"])  # moved on
    docs[uris["z"]] = _doc(["live", "deleted"], meetings["z"], uri=uris["z"])
    docs[uris["listed"]] = _doc(["live"], meetings["listed"], uri=uris["listed"])
    finds = _Finds(monkeypatch, docs)
    monkeypatch.setattr(
        speaker_preview.document_state, "head_facts", _on_main({uris["m"], uris["n"]})
    )
    monkeypatch.setattr(speaker_preview, "PAGE", 1)
    monkeypatch.setattr(speaker_preview, "MAX_PREVIEW_DOCUMENTS", 2)
    listed: list[tuple[list[str], bool]] = []

    async def list_page(
        ctx: Any, ns: str, person: Any, block: Any, loaded: Any, on_hold: Any, *, deleted: bool
    ) -> None:
        listed.append((sorted(loaded), deleted))
        if deleted:
            block.gone_listed += len(loaded)
        else:
            block.live_listed += len(loaded)

    monkeypatch.setattr(speaker_preview, "_list_page", list_page)
    ctx = SimpleNamespace(input=SimpleNamespace(org=sw.ORG), shard_hmacs={"k": KEY})
    person = SimpleNamespace(speaker_keys=lambda: ["k"])
    block = speaker_preview._Block(finder=None)  # type: ignore[arg-type]
    block.documents.append(SimpleNamespace(source_uri=uris["listed"]))  # type: ignore[arg-type]

    await speaker_preview._shard_pages(ctx, ENTRY, person, block)  # type: ignore[arg-type]

    assert listed == [([uris["a1"]], False), ([uris["a2"]], False), ([uris["z"]], True)]
    assert finds.loaded == [[uris["a1"]], [uris["a2"]], [uris["z"]]]
    assert block.more == 2  # a3 and the moved meeting, past the bound of live documents


async def test_mains_page_leaves_a_document_whose_shard_head_moved_on_to_the_shard_pages(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    moved, same = (
        sw.meeting(URI, [("Ana Ruiz", sw.SHIP)]),
        sw.meeting(OTHER, [("Ana Ruiz", sw.SHIP)]),
    )
    loaded = {URI: moved, OTHER: same}
    monkeypatch.setattr(speaker_preview.docs, "load_current", AsyncMock(return_value=loaded))
    _Finds(
        monkeypatch,
        {URI: _doc(["live"] * 3, moved), OTHER: _doc(["live", "live"], same, uri=OTHER)},
    )
    listed: list[list[str]] = []

    async def list_page(
        ctx: Any, ns: str, person: Any, block: Any, page: Any, *a: Any, **kw: Any
    ) -> None:
        listed.append(sorted(page))

    monkeypatch.setattr(speaker_preview, "_list_page", list_page)
    ctx = SimpleNamespace(input=SimpleNamespace(org=sw.ORG), placed={sw.NS: ENTRY})
    block = speaker_preview._Block(finder=None)  # type: ignore[arg-type]
    held = SimpleNamespace(empty=lambda: True)

    await speaker_preview._page(ctx, sw.NS, None, held, block, [URI, OTHER], deleted=False)  # type: ignore[arg-type]

    # sw.meeting's heads are at revision 2: the shard's head of URI is at 3.
    assert listed == [[OTHER]] and block.moved == {URI}


async def test_the_added_receipt_counts_a_release_once_on_either_side(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A held added document main holds a wait row of is released by that row, but while
    its shard's wait still waits; one main holds no row of is released once every wait of
    it on its shard is done, and counted erased when its record waited to be erased."""
    monkeypatch.setattr(speaker_added.pg, "enabled", lambda: True)
    a, b, c, d = (f"kb://eng/{n}" for n in "abcd")
    main = {a: {"state": "done"}, b: {"state": "done"}}

    async def stored_rows(org: str, ns: str, eid: str, uris: Sequence[str]) -> dict[str, Any]:
        return {u: main[u] for u in uris if u in main}

    monkeypatch.setattr(speaker_added.waits_store, "stored_rows", stored_rows)
    monkeypatch.setattr(
        speaker_added.waits_store, "done_addresses", AsyncMock(return_value={sw.NS: [a, b]})
    )
    still = [_wait(b, waiting=True)]  # main's row done, its shard's copy still held
    monkeypatch.setattr(content_holds, "erasure_waits", AsyncMock(return_value=still))
    released = {sw.NS: {doc_address(c), doc_address(a)}}
    asked: list[Any] = []

    async def shard_released(org: str, eid: str, scopes: Any, by_ns: Any) -> Any:
        asked.append(by_ns)
        return released

    monkeypatch.setattr(content_holds, "released", shard_released)
    erase = json.dumps({"kind": "document", "outcome": "held", "released": "erased"})
    record = {u: erase for u in (a, b, c, d)}

    async def values(org: str, eid: str, kind: str, ns: str, keys: Sequence[str]) -> Any:
        return {k: record[k] for k in keys}

    entry = SimpleNamespace(namespace=sw.NS)
    monkeypatch.setattr(
        speaker_added.content_directory, "org_entries", AsyncMock(return_value=[entry])
    )

    async def stored(entry: Any, keys: Collection[bytes]) -> dict[bytes, Any]:
        return {doc_address(u): _doc(["erased"], uri=u) for u in (a, c) if doc_address(u) in keys}

    monkeypatch.setattr(content_speaker, "stored", stored)
    monkeypatch.setattr(speaker_added.speaker_items, "values", values)

    out = await speaker_added._released(sw.ORG, sw.ERASURE_ID, [(sw.NS, u) for u in (a, b, c, d)])

    assert out == {(sw.NS, a), (sw.NS, c)}
    assert asked == [{sw.NS: [c, d]}]
    # a by main's row, c by its shard's: b waits on its shard, and a's shard release is
    # main's row's to count.
    assert await speaker_added._released_erased(sw.ORG, sw.ERASURE_ID) == 2
