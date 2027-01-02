"""The speaker rewrite on content shards (`speaker_saga._rewrite_shards`): what it does to a
document by its heads (`shard_plan`), the pages it reads, a held document, a head that
moves, the refusal of a scope stored without shard keys, the keys a confirmation stores,
the errors a rewrite answers, and nothing at all under ClickHouse alone. The stores are
stand-ins; tests/integration/test_content_speaker_pg.py runs the step on shards of its
own."""

from __future__ import annotations

import contextlib
import dataclasses
import json
import os
import uuid
from collections.abc import AsyncIterator, Collection, Sequence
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
from server.erasure.app import saga, saga_steps, speaker_preview, speaker_saga
from server.erasure.domain import scopes
from server.erasure.domain import speaker_match as sm
from server.erasure.domain.speaker_match import label_hash
from server.erasure.store import census, speaker_items
from server.knowledge.app import (
    content_documents,
    content_erasure,
    content_speaker,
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
    """The content_speaker calls of one namespace and its directory row
    (`content_erasure.placed`): documents by address, the held ones, and what each call
    did."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, docs: dict[str, ShardDocument]) -> None:
        self.docs = docs
        self.held: set[str] = set()
        self.moves = 0  # heads that move under the next rewrites
        self.rewritten: list[str] = []
        self.ended: list[tuple[list[tuple[str, int]], set[str]]] = []
        self.keys: list[Sequence[str]] = []
        self.loads = 0
        self.placed_calls = 0
        monkeypatch.setattr(speaker_saga.pg, "enabled", lambda: True)
        monkeypatch.setattr(content_erasure, "placed", self.placed)
        monkeypatch.setattr(content_speaker, "speaker_key", self.speaker_key)
        monkeypatch.setattr(content_speaker, "found", self.found)
        monkeypatch.setattr(content_speaker, "load", self.load)
        monkeypatch.setattr(content_speaker, "held", self.held_of)
        monkeypatch.setattr(content_speaker, "rewrite", self.rewrite)
        monkeypatch.setattr(content_speaker, "end", self.end)
        monkeypatch.setattr(speaker_documents, "audit_rewritten", AsyncMock())

    async def placed(self, org: str, namespaces: Sequence[str]) -> list[Any]:
        self.placed_calls += 1
        return [ENTRY]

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

    async def held_of(self, entry: Any, docs: Collection[ShardDocument]) -> set[str]:
        return {d.source_uri for d in docs} & self.held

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


async def test_a_held_document_is_left_and_the_census_keeps_the_saga_for_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The step writes the rest and completes, so main's later steps run, and the run keeps
    the held count (`shards_held`). The census counts the held document apart
    (`SHARD_HELD`), whose step it reopens, and a census with nothing else left fails the
    saga with SpeakerShardsHeld, which spends no attempt."""
    shard = Shard(
        monkeypatch,
        {URI: _doc(["live"], ANAS), OTHER: _doc(["live", "live"], ANAS_OTHER, uri=OTHER)},
    )
    shard.held = {URI}
    run = _run()
    assert await speaker_saga._rewrite_shards(run) == 1
    assert run.shards_held == 1
    assert shard.rewritten == [OTHER]
    assert shard.ended == [([(OTHER, 1), (OTHER, 2)], {OTHER})]
    # The census after it: the rewritten document is done, the held one counted apart.
    shard.docs[OTHER] = _doc(["erased", "erased", "live"], BENS, uri=OTHER)
    out: dict[str, int] = {}
    await speaker_saga._shard_residue(_run(), out)
    assert out == {speaker_saga.SHARD_HELD: 1}
    assert census.steps_to_reopen(out, "speaker") == {"speaker.rewrite"}


async def test_a_replay_runs_every_step_past_a_held_shard_document_then_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A restore's replay runs no census: main's later steps run, then the replay fails at
    `speaker.rewrite` with SpeakerShardsHeld, and the step writes no Postgres mark, so a
    later replay runs it again. With nothing held the step is marked and the replay ends."""
    shard = Shard(
        monkeypatch,
        {URI: _doc(["live"], ANAS), OTHER: _doc(["live", "live"], ANAS_OTHER, uri=OTHER)},
    )
    shard.held = {URI}
    marks: list[str] = []
    after: list[str] = []

    async def mark(run: speaker_saga.SpeakerRun, name: str) -> None:
        marks.append(name)

    async def purge_versions(run: speaker_saga.SpeakerRun) -> None:
        after.append("speaker.purge_versions")

    @contextlib.asynccontextmanager
    async def claim(org: str, erasure_id: str) -> AsyncIterator[None]:
        yield

    run = _run(restored=True)
    run.namespaces = ()  # the shards' part of the step alone

    async def start_run(*_a: Any, **_kw: Any) -> speaker_saga.SpeakerRun:
        return run

    monkeypatch.setattr(speaker_saga, "_mark_pg_step", mark)
    monkeypatch.setattr(speaker_saga, "saga_claim", claim)
    monkeypatch.setattr(speaker_saga, "start_run", start_run)
    steps = [
        ("speaker.rewrite", speaker_saga.step_rewrite),
        ("speaker.purge_versions", purge_versions),
    ]
    with pytest.raises(saga_steps.ErasureStepError) as failed:
        await speaker_saga.replay_steps(sw.ORG, sw.ERASURE_ID, "{}", {}, steps)  # type: ignore[arg-type]
    assert failed.value.step == "speaker.rewrite"
    assert isinstance(failed.value.cause, saga_steps.SpeakerShardsHeld)
    assert "names 1 of the documents" in str(failed.value)
    assert shard.rewritten == [OTHER] and after == ["speaker.purge_versions"]
    assert marks == []

    shard.held, shard.rewritten = set(), []
    await speaker_saga.replay_steps(sw.ORG, sw.ERASURE_ID, "{}", {}, steps)  # type: ignore[arg-type]
    assert URI in shard.rewritten and run.shards_held == 0
    assert marks == ["speaker.rewrite"]


async def test_a_census_that_finds_only_held_shard_documents_gives_the_attempt_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    left = {speaker_saga.SHARD_HELD: 2, "loom.discussion_turns": 0}

    async def residue(run: speaker_saga.SpeakerRun) -> dict[str, int]:
        return dict(left)

    async def nothing(*_a: Any, **_kw: Any) -> None:
        return None

    monkeypatch.setattr(speaker_saga, "speaker_residue", residue)
    monkeypatch.setattr(speaker_saga, "_wait_for_turns", nothing)
    monkeypatch.setattr(saga_steps, "every_replica_done", nothing)
    holder: dict[str, Any] = {}
    with pytest.raises(saga_steps.SpeakerShardsHeld) as held:
        await speaker_saga.step_verify(_run(), holder)
    assert holder["per_table"] == left and holder["count"] == 2
    step = saga_steps.ErasureStepError("verify.residue", held.value)
    assert saga._gives_back_attempt(step)
    assert isinstance(step.cause, saga._TRANSIENT_FAILURES)  # one warning line a retry
    assert str(step).startswith("verify.residue: SpeakerShardsHeld: an active legal hold names 2")
    # Anything else left is residue, whose attempt counts.
    left["loom.discussion_turns"] = 1
    with pytest.raises(saga_steps.ErasureResidueError) as found:
        await speaker_saga.step_verify(_run(), {})
    assert not isinstance(found.value, saga_steps.SpeakerShardsHeld)
    assert not saga._gives_back_attempt(saga_steps.ErasureStepError("verify.residue", found.value))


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

    monkeypatch.setattr(content_erasure, "placed", none_placed)
    assert await speaker_saga._rewrite_shards(_run(shard_keys=None)) == 0


async def test_the_census_counts_the_documents_the_step_still_changes(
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
    assert out == {speaker_saga.SHARD_RESIDUE: 2, speaker_saga.SHARD_HELD: 1}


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
    monkeypatch.setattr(content_erasure, "placed", placed)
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
