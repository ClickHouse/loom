"""The speaker rewrite on content shards (`speaker_saga._rewrite_shards`): what it does to a
document by its heads (`shard_plan`), the pages it reads, a held document, a head that
moves, the refusal of a scope stored without shard keys, and nothing at all under ClickHouse
alone. The stores are stand-ins; tests/integration/test_content_speaker_pg.py runs the step
on shards of its own."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Collection, Sequence
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.core.errors import BackendUnavailableError, PreconditionFailedError
from server.erasure.app import speaker_saga
from server.erasure.domain import scopes
from server.erasure.domain.speaker_match import label_hash
from server.knowledge.app import content_speaker, speaker_documents
from server.knowledge.app.content_speaker import ShardDocument
from server.knowledge.app.speaker_documents import LoadedDoc, PlannedRewrite
from server.knowledge.domain import content_batch as cb
from server.knowledge.domain.content_seal import doc_address
from tests.unit import speaker_world as sw

URI = "kb://eng/m1"
OTHER = "kb://eng/m2"
KEY = "a" * 64
ENTRY = SimpleNamespace(org=sw.ORG, namespace=sw.NS)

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


def test_a_listed_document_the_cells_copies_found_removed_keeps_its_versions() -> None:
    """As on the cell, whose rewrite recorded it `already_removed`: no copy holds a passage
    of hers the preview showed."""
    listed = {URI: (label_hash(sw.ORG, "Ana Ruiz"),)}
    doc = _doc(["live", "live"], BENS)
    assert speaker_saga.shard_plan(_run(), sw.NS, listed, doc, removed={URI}) == (None, [])
    assert speaker_saga.shard_plan(_run(), sw.NS, listed, doc) == (None, [(URI, 1)])
    # A head that still holds her is rewritten whatever the cell recorded.
    plan, ends = speaker_saga.shard_plan(
        _run(), sw.NS, listed, _doc(["live", "live"], ANAS), removed={URI}
    )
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
    as on the cell."""
    asked: list[tuple[Sequence[str], Collection[str]]] = []

    async def found(
        entry: Any, keys: Sequence[str], *, skip: Collection[str] = ()
    ) -> AsyncIterator[list[str]]:
        asked.append((keys, skip))
        yield ["kb://eng/found"]

    monkeypatch.setattr(content_speaker, "found_pages", found)
    sel = {URI: ("h",), OTHER: ()}
    run = _run()
    pages = [p async for p in speaker_saga._shard_pages(run, ENTRY, sel, [KEY])]  # type: ignore[arg-type]
    assert pages == [[URI], ["kb://eng/found"]]
    assert asked == [([KEY], {URI, OTHER})]
    mirror = SimpleNamespace(org=sw.ORG, namespace="eng-mirror")
    pages = [p async for p in speaker_saga._shard_pages(run, mirror, sel, [KEY])]  # type: ignore[arg-type]
    assert pages == [["kb://eng/found"]]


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
        self.loads = 0
        self.placed_calls = 0
        monkeypatch.setattr(speaker_saga.pg, "enabled", lambda: True)
        monkeypatch.setattr(content_speaker, "placed", self.placed)
        monkeypatch.setattr(content_speaker, "found_pages", self.found_pages)
        monkeypatch.setattr(content_speaker, "load", self.load)
        monkeypatch.setattr(content_speaker, "held", self.held_of)
        monkeypatch.setattr(content_speaker, "rewrite", self.rewrite)
        monkeypatch.setattr(content_speaker, "end", self.end)
        monkeypatch.setattr(speaker_documents, "audit_rewritten", AsyncMock())

    async def placed(self, org: str, namespaces: Sequence[str]) -> list[Any]:
        self.placed_calls += 1
        return [ENTRY]

    async def found_pages(
        self, entry: Any, keys: Sequence[str], *, skip: Collection[str] = ()
    ) -> AsyncIterator[list[str]]:
        yield sorted(u for u in self.docs if u not in skip)

    async def load(self, entry: Any, uris: Sequence[str]) -> dict[str, ShardDocument]:
        self.loads += 1
        return {u: self.docs[u] for u in uris if u in self.docs}

    async def held_of(self, entry: Any, docs: Collection[ShardDocument]) -> set[str]:
        return {d.source_uri for d in docs} & self.held

    async def rewrite(self, entry: Any, d: LoadedDoc, planned: PlannedRewrite) -> bool:
        assert sw.SHIP not in planned.rewrite.text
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


async def test_the_step_rewrites_and_ends_what_each_plan_names(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The versions end after the page's rewrites, the rewritten document's head kept."""
    gone = _doc(["live", "deleted"], ANAS_OTHER, uri=OTHER)
    shard = Shard(monkeypatch, {URI: _doc(["live", "live"], ANAS), OTHER: gone})
    assert await speaker_saga._rewrite_shards(_run()) == 1
    assert shard.rewritten == [URI]
    assert shard.ended == [([(URI, 1), (URI, 2), (OTHER, 1), (OTHER, 2)], {URI})]
    speaker_documents.audit_rewritten.assert_awaited_once()  # type: ignore[attr-defined]


async def test_a_held_document_is_left_and_fails_the_step_once_the_rest_are_done(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    shard = Shard(
        monkeypatch,
        {URI: _doc(["live"], ANAS), OTHER: _doc(["live", "live"], ANAS_OTHER, uri=OTHER)},
    )
    shard.held = {URI}
    with pytest.raises(speaker_saga.SpeakerShardsHeld, match="1 documents"):
        await speaker_saga._rewrite_shards(_run())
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


async def test_the_census_counts_the_unheld_documents_the_step_still_changes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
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
    assert out == {speaker_saga.SHARD_RESIDUE: 2}


async def test_clickhouse_alone_reads_and_writes_no_shard(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    shard = Shard(monkeypatch, {URI: _doc(["live"], ANAS)})
    monkeypatch.setattr(speaker_saga.pg, "enabled", lambda: False)
    assert await speaker_saga._rewrite_shards(_run(shard_keys=None)) == 0
    out: dict[str, int] = {}
    await speaker_saga._shard_residue(_run(shard_keys=None), out)
    scope = scopes.parse_speaker_scope(json.dumps(sw.request()))
    assert await speaker_saga._request_shard_keys(sw.ORG, scope) is None
    assert out == {} and shard.placed_calls == 0 and shard.loads == 0
