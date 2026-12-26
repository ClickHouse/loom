"""Stored copies after a strip rule change: a copy the current rules strip more of is
stripped again from its stored text and written over the version read, a copy a changed
or removed rule stripped waits for a fetch, and the sync fetches a copy so marked again
at its revision. A defect these fail on: a narrowed rule's copy written from text that
lacks what the rule now keeps, a person's copy at a synced address stripped, a rewrite
that loses the copy's passages or permissions or keeps the boilerplate in its
description, a copy at the current rules read again, a copy written after its pass
stopped, a thread's rewrite embedded on another path than its sync write or with a turn
map read from a replica that may lack it, a turn map read for a copy that is no
discussion, an unchanged chunk embedded again, a bound an earlier strip met kept, a
profile without strip rules reading the copies' metadata, a copy the catch-up wrote
derived again, left to a later pass or counted deferred, also when a later write of its
wave fails, a copy a required suite holds or the write path refuses stopping the rest of
its wave or going unreported, a copy whose write fails with another error of its own
splitting its wave down to it at every turn or failing no pass, a copy whose write a
later try may pass derived from its unstripped text, kept, or left unmarked and unlogged
so a sync whose listing marks no copy behind never strips it, or stripped again at every
turn when its failure is its own, a refusal only an operator's fix ends left for a later
try, a kept copy whose wave then
fails not left to the caller, a copy tried twice in one turn, the text of a copy the
rules leave whole read again in its turn or a re-strip's text reads not counted, and a
marked copy left unchanged by the sync."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from typing import Any

import pytest

from server.core.ch import sequential_reads_active
from server.core.errors import (
    BackendTimeoutError,
    ChecksRequiredError,
    HoldsUnreadableError,
    ProviderRefusedError,
    ProviderUnavailableError,
    SchemaPendingError,
    ValidationError,
)
from server.embedding.embedder import EmbedderKeyMissing
from server.knowledge.api.models_knowledge import KnowledgeUpsertInput
from server.knowledge.app import (
    boilerplate,
    copy_rewrite,
    item_links_write,
    screening,
    source_sync,
    writes,
)
from server.knowledge.domain import access_list, convert
from server.knowledge.domain import source_profile as profiles
from server.knowledge.domain.chunking import embed_input_digest, embedding_text
from server.knowledge.domain.discussion import Participant, Turn, TurnMap
from server.knowledge.domain.document_gate import HeldDocument
from server.knowledge.domain.item_derive import MAX_ATTEMPTS
from server.knowledge.domain.item_links import FAILED_ALONE
from server.knowledge.domain.source_profile import BoilerplateRule, SourceProfile, StoredProfile
from server.knowledge.domain.sources import SYNC_WORKER_ACTOR, KnowledgeSource
from server.knowledge.store import discussion_turns
from server.knowledge.store import documents as documents_store
from server.knowledge.store import vector_copy as copy_store
from server.knowledge.store.documents import DocumentRow
from server.memory.domain.provenance import pipeline_actor
from server.workers import pass_context
from tests.unit.embedder_tokens import TokenEmbedder
from tests.unit.source_claims_fake import FakeLeases
from tests.unit.test_knowledge_source_sync import DOCS, REV1, _file, _stored, _World
from tests.unit.test_knowledge_source_sync import world as world  # the fixture
from tests.unit.test_knowledge_writes import _Store

ORG, NS = "acme", "eng"
FOOTER = BoilerplateRule(id="footer", pattern=r"\n-- footer")
SRC = KnowledgeSource(ORG, NS, "docs", "gdrive", "id-docs")
# the same copies under a kind whose listing marks no copy behind
CHAT = KnowledgeSource(ORG, NS, "docs", "slack", "id-docs")
TAGS = ["source:docs"]
READERS = access_list.AccessList(emails=("ada@example.com",))
PERSON = "user:ada"  # a person's write at a synced address


def _row(
    uri: str, content: str, description: str = "", actor: str = SYNC_WORKER_ACTOR, **metadata: Any
) -> DocumentRow:
    return DocumentRow(
        org=ORG,
        namespace=NS,
        source_uri=uri,
        doc_id=f"id:{uri}",
        title="Title",
        content=content,
        description=description,
        tags=list(TAGS),
        metadata=json.dumps(metadata),
        version=4,
        revision=2,
        ingested_at=datetime(2026, 1, 1, tzinfo=UTC),
        access_json=access_list.to_json(READERS),
        actor=actor,
    )


class _Copies:
    """The profile, the stored heads the restrip reads, and the writes it makes."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, p: SourceProfile) -> None:
        self.stored = StoredProfile(p, 2)
        self.rows: dict[str, DocumentRow] = {}
        self.heads: dict[str, DocumentRow] = {}  # a head read before a later write
        self.writes: list[tuple[Any, dict[str, Any]]] = []
        self.head_reads: list[list[str]] = []
        self.text_reads: list[list[str]] = []
        self.maps: dict[tuple[str, str, int], TurnMap] = {}
        self.map_reads: list[bool] = []  # whether each turn map read was sequential

        async def heads(org: str, ns: str, uris: list[str], columns: Any, **_: Any) -> Any:
            self.head_reads.append(list(uris))
            rows = {u: self.heads.get(u) or self.rows[u] for u in uris if u in self.rows}
            return {u: {c: getattr(r, c) for c in columns} for u, r in rows.items()}

        async def got(org: str, ns: str, uris: list[str], **_: Any) -> list[DocumentRow]:
            self.text_reads.append(list(uris))
            return [self.rows[u] for u in uris]

        async def turn_maps(org: str, keys: Any) -> dict[Any, Any]:
            self.map_reads.append(sequential_reads_active())
            return {k: self.maps[k] for k in keys if k in self.maps}

        async def upsert(request: Any, **kw: Any) -> None:
            self.writes.append((request, kw))

        monkeypatch.setattr(documents_store, "head_columns", heads)
        monkeypatch.setattr(documents_store, "get_many_by_uris", got)
        monkeypatch.setattr(discussion_turns, "turn_maps_many", turn_maps)
        monkeypatch.setattr(writes, "handle_knowledge_upsert", upsert)


def _p(*rules: BoilerplateRule) -> SourceProfile:
    return SourceProfile.model_validate({"boilerplate": [r.model_dump() for r in rules]})


def _restrip(stored: StoredProfile, uris: list[str]) -> set[str]:
    """The copies a restrip of `uris` under `stored` wrote; none may be kept."""
    tried = boilerplate.Restrips()
    asyncio.run(boilerplate.restrip(SRC, stored, NS, uris, tried))
    assert tried.kept == {}
    return tried.written


def test_a_copy_the_rules_strip_more_of_is_written_again_from_its_stored_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    p = _p(FOOTER)
    store = _Copies(monkeypatch, p)
    store.rows["kb://a"] = _row("kb://a", "Body.\n-- footer", source_revision="r1")
    current = {
        profiles.STRIPPED_BY_KEY: [],
        profiles.STRIP_PROFILE_KEY: profiles.boilerplate_digest(p),
    }
    store.rows["kb://b"] = _row("kb://b", "Body.", **current)
    assert _restrip(store.stored, ["kb://a", "kb://b"]) == {"kb://a"}  # derived by its write
    assert store.text_reads == [["kb://a"]]  # the current copy's text is not read
    assert store.map_reads == []  # no discussion: no turn map
    ((request, kw),) = store.writes
    assert request.content == "Body."
    assert request.metadata["source_revision"] == "r1"
    assert request.metadata[profiles.STRIPPED_BY_KEY] == [profiles.strip_entry(FOOTER)]
    assert request.metadata[profiles.STRIP_PROFILE_KEY] == profiles.boilerplate_digest(p)
    assert kw["read_version"] == 4 and kw["rewrite"] is True
    assert kw["permissions"] == READERS


def test_a_rewrite_takes_the_description_again_or_strips_the_one_it_was_given(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    unsub = BoilerplateRule(id="unsub", pattern=r" ?\[unsubscribe\]\([^)]*\)")
    store = _Copies(monkeypatch, _p(unsub))
    text = "The parser drops a row. [unsubscribe](https://lists.example.com/u)\n\nMore."
    # one the sync took from the text, and one a chat's write gave
    store.rows["kb://a"] = _row("kb://a", text, convert.description_of(text))
    store.rows["kb://b"] = _row("kb://b", text, "Ada in #ops [unsubscribe](https://x.example.com)")
    assert _restrip(store.stored, ["kb://a", "kb://b"]) == {"kb://a", "kb://b"}
    described = {request.source_uri: request.description for request, _ in store.writes}
    assert described == {"kb://a": "The parser drops a row.", "kb://b": "Ada in #ops"}


def test_a_rewrite_embeds_as_the_sync_writes_and_keeps_no_earlier_strips_bound(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = _Copies(monkeypatch, _p(FOOTER))
    store.rows["kb://a"] = _row("kb://a", "Body.\n-- footer", **{profiles.STRIP_CAPPED_KEY: 3})
    store.rows["kb://t"] = _row("kb://t", "Ada: hi\n-- footer", source_kind="slack")
    turn = Turn(1, "Ada", 0, None, None, None, 0, 17, "", None)
    store.maps[(NS, "kb://t", 2)] = TurnMap(
        "chat", "issue_thread", datetime(2026, 1, 1, tzinfo=UTC), "turn", None, "", "",
        (Participant("Ada", "ada@example.com", "U1"),), (turn,), (), True,
    )  # fmt: skip
    assert _restrip(store.stored, ["kb://a", "kb://t"]) == {"kb://a", "kb://t"}
    by_uri = {request.source_uri: (request, kw) for request, kw in store.writes}
    (plain, plain_kw), (thread, thread_kw) = by_uri["kb://a"], by_uri["kb://t"]
    assert profiles.STRIP_CAPPED_KEY not in plain.metadata
    assert (plain_kw["embed_path"], plain_kw["turn_map"]) == ("sync", None)
    assert thread_kw["embed_path"] == "discussion"
    assert thread_kw["turn_map"].turns[0].char_end == len(thread.content) == 7
    # a map a sync wrote a moment ago is read where it was written
    assert store.map_reads == [True]


def test_a_copy_a_changed_or_removed_rule_stripped_waits_for_a_fetch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    narrowed = BoilerplateRule(id="footer", pattern=r"\n-- footer v2")
    store = _Copies(monkeypatch, _p(narrowed))
    store.rows["kb://a"] = _row(
        "kb://a",
        "Body.",
        **{
            profiles.STRIPPED_BY_KEY: [profiles.strip_entry(FOOTER)],
            profiles.STRIP_PROFILE_KEY: "x",
        },
    )
    assert _restrip(store.stored, ["kb://a"]) == set()
    assert store.writes == [] and store.text_reads == []


def test_a_persons_copy_at_a_synced_address_is_not_stripped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A person's write keeps the text its writer gave: a head of theirs is not read, and
    one written after the heads were read is read but not written."""
    store = _Copies(monkeypatch, _p(FOOTER))
    store.rows["kb://p"] = _row("kb://p", "Notes.\n-- footer", actor=PERSON)
    store.rows["kb://q"] = _row("kb://q", "Edited.\n-- footer", actor=PERSON)
    store.heads["kb://q"] = _row("kb://q", "Body.\n-- footer")
    assert _restrip(store.stored, ["kb://p", "kb://q"]) == set()
    assert store.text_reads == [["kb://q"]] and store.writes == []


def test_a_stopped_pass_writes_no_further_copy(monkeypatch: pytest.MonkeyPatch) -> None:
    store = _Copies(monkeypatch, _p(FOOTER))
    for uri in ("kb://a", "kb://b"):
        store.rows[uri] = _row(uri, "Body.\n-- footer")
    upsert = writes.handle_knowledge_upsert
    stopped = False

    async def stop_after_one(request: Any, **kw: Any) -> None:
        nonlocal stopped
        await upsert(request, **kw)
        stopped = True

    monkeypatch.setattr(writes, "handle_knowledge_upsert", stop_after_one)
    monkeypatch.setattr(pass_context, "stop_requested", lambda: stopped)
    with pytest.raises(pass_context.PassStopped):
        _restrip(store.stored, ["kb://a", "kb://b"])
    assert [request.source_uri for request, _ in store.writes] == ["kb://a"]


def test_a_profile_without_strip_rules_reads_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    store = _Copies(monkeypatch, _p())
    store.rows["kb://a"] = _row(
        "kb://a", "Body.", **{profiles.STRIPPED_BY_KEY: [profiles.strip_entry(FOOTER)]}
    )
    assert _restrip(store.stored, ["kb://a"]) == set()
    assert store.head_reads == store.text_reads == store.writes == []


def test_a_restrip_embeds_only_the_chunk_the_strip_changed(monkeypatch: pytest.MonkeyPatch) -> None:
    """Through the write path: the chunks the strip left as they were keep their stored
    vectors, and only the one it changed reaches the embedder."""
    FakeLeases.install(monkeypatch)
    store = _Store(monkeypatch)
    embedder = TokenEmbedder(dim=4)
    stored: dict[str, list[float]] = {}  # the copy's chunks' vectors, by embedding input

    async def vectors(org: str, ns: str, model: str, dim: int, shas: list[str], **_: Any) -> Any:
        return {sha: stored[sha] for sha in shas if sha in stored}

    async def heads(org: str, ns: str, uris: list[str], *_: Any, **__: Any) -> Any:
        return {u: {"metadata": "{}", "actor": SYNC_WORKER_ACTOR, "tags": TAGS} for u in uris}

    async def no_source(*_: Any) -> None:
        return None  # the rewrite screens under the default policy

    monkeypatch.setattr(writes, "get_embedder", lambda: embedder)
    monkeypatch.setattr(copy_store, "vectors_by_input", vectors)
    monkeypatch.setattr(documents_store, "head_columns", heads)
    monkeypatch.setattr(screening.sources_store, "get_source", no_source)
    text = "# One\n\nalpha\n\n# Two\n\nbeta\n-- footer"
    upsert = KnowledgeUpsertInput(
        org=ORG, namespace=NS, source_uri="kb://a", content=text, tags=TAGS
    )
    with pipeline_actor(SYNC_WORKER_ACTOR):  # as the sync wrote it
        asyncio.run(writes.handle_knowledge_upsert(upsert))
    for c in store.chunks:
        stored[embed_input_digest(embedding_text(c["context"], c["content"]))] = c["embedding"]
    embedder.calls.clear()
    assert _restrip(StoredProfile(_p(FOOTER), 2), ["kb://a"]) == {"kb://a"}
    assert store.documents[-1]["content"] == "# One\n\nalpha\n\n# Two\n\nbeta"
    assert len(stored) == 2 and [len(texts) for texts in embedder.calls] == [1]
    ((changed,),) = embedder.calls
    assert "beta" in changed and "footer" not in changed


class _Records:
    """The derivation records the link writer marks, by address, the ones among them that
    count `FAILED_ALONE`, and its read of the `pending` ones (`pending_of`), which with
    `failed_since` leaves those out, each written since."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.states: dict[str, str] = {}
        self.alone: set[str] = set()

        async def records(org: str, ns: str, uris: list[str]) -> dict[str, Any]:
            return {}

        async def insert(rows: list[dict[str, Any]]) -> None:
            self.states |= {r["source_uri"]: r["state"] for r in rows}
            for r in rows:
                (self.alone.add if r["counts"].get(FAILED_ALONE) else self.alone.discard)(
                    r["source_uri"]
                )

        async def pending(
            src: KnowledgeSource, ns: str, *, limit: int, failed_since: int | None = None, **_: Any
        ) -> list[str]:
            return sorted(
                u
                for u, state in self.states.items()
                if state == "pending" and (failed_since is None or u not in self.alone)
            )[:limit]

        monkeypatch.setattr(item_links_write.store, "derivation_records", records)
        monkeypatch.setattr(item_links_write.store, "insert_derivations", insert)
        monkeypatch.setattr(item_links_write, "pending_of", pending)


def _catch_up(
    monkeypatch: pytest.MonkeyPatch, store: _Copies, wave: Any, *, pending: bool = False
) -> _Records:
    """A catch-up of the source under `store`'s profile, its waves answered by `wave`;
    with `pending`, it reads the records the link writer marked `pending` after the
    copies asked. The records."""

    async def opened() -> bool:
        return True

    async def home(src: KnowledgeSource) -> str:
        return NS

    async def read(src: KnowledgeSource) -> StoredProfile:
        return store.stored

    async def none_pending(*_: Any) -> list[str]:
        return []

    monkeypatch.setattr(item_links_write, "links_open", opened)
    monkeypatch.setattr(item_links_write, "home_of", home)
    monkeypatch.setattr(item_links_write.source_profile, "read", read)
    monkeypatch.setattr(item_links_write, "catch_up_wave", wave)
    if not pending:
        monkeypatch.setattr(item_links_write, "_pending_after", none_pending)
    return _Records(monkeypatch)


def test_a_catch_up_derives_only_the_copies_a_restrip_did_not_write(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A copy stripped again is derived by its write and is not derived again; a copy a
    changed rule stripped is derived from its stored text, its wave asked to name it for
    a fetch against the profile's strip rules."""
    store = _Copies(monkeypatch, _p(FOOTER))
    store.rows["kb://a"] = _row("kb://a", "Body.\n-- footer")
    old = profiles.strip_entry(BoilerplateRule(id="footer", pattern=r"\n-- old footer"))
    store.rows["kb://b"] = _row(
        "kb://b", "Body.", **{profiles.STRIPPED_BY_KEY: [old], profiles.STRIP_PROFILE_KEY: "x"}
    )
    waves: list[tuple[list[str], dict[str, Any]]] = []

    async def wave(org: str, ns: str, uris: list[str], **kw: Any) -> int:
        waves.append((list(uris), kw))
        return len(uris)

    _catch_up(monkeypatch, store, wave)
    refetch: list[str] = []
    uris = ["kb://a", "kb://b"]
    done = asyncio.run(item_links_write.catch_up(SRC, uris, lambda: False, refetch=refetch))
    assert done.derived == 2
    assert [request.source_uri for request, _ in store.writes] == ["kb://a"]
    ((derived, kw),) = waves
    assert derived == ["kb://b"]
    assert kw["refetch"] is refetch and kw["strips"] == {profiles.strip_entry(FOOTER)}


def _failing_write(
    monkeypatch: pytest.MonkeyPatch, store: _Copies, uri: str, e: Exception, *, down: bool = False
) -> list[str]:
    """The write of `uri` raises `e`; every other write lands in `store`. A dependency
    check answers `down`. The dependencies checked."""
    upsert = writes.handle_knowledge_upsert
    asked: list[str] = []

    async def check(dep: str, *, src: KnowledgeSource | None = None) -> bool:
        asked.append(dep)
        return down

    async def write(request: Any, **kw: Any) -> None:
        if request.source_uri == uri:
            raise e
        await upsert(request, **kw)

    monkeypatch.setattr(writes, "handle_knowledge_upsert", write)
    monkeypatch.setattr(boilerplate.dependency_checks, "down", check)
    return asked


def test_a_copy_a_required_suite_holds_is_derived_and_the_rest_of_its_wave_stripped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A required regression suite refuses the stripped text of one copy: it is derived
    from its stored text and reported kept, and the copies after it are still stripped
    again."""
    store = _Copies(monkeypatch, _p(FOOTER))
    for uri in ("kb://a", "kb://b", "kb://c"):
        store.rows[uri] = _row(uri, "Body.\n-- footer")
    held = HeldDocument("kb://b", "billing", 2, "missing", 0, 0, 0, "0" * 64)
    _failing_write(monkeypatch, store, "kb://b", ChecksRequiredError([held]))
    waves: list[list[str]] = []

    async def wave(org: str, ns: str, uris: list[str], **_: Any) -> int:
        waves.append(list(uris))
        return len(uris)

    _catch_up(monkeypatch, store, wave)
    uris = ["kb://a", "kb://b", "kb://c"]
    tried = boilerplate.Restrips()
    done = asyncio.run(item_links_write.catch_up(SRC, uris, lambda: False, restrips=tried))
    assert done.derived == 3
    assert [request.source_uri for request, _ in store.writes] == ["kb://a", "kb://c"]
    assert waves == [["kb://b"]] and tried.kept == {"kb://b": "checks_required"}


def test_a_refused_restrip_is_kept_with_its_reason_and_a_kept_copy_not_tried_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The write path refuses one copy's stripped text: it is kept with the refusal's
    reason, so the caller can count it, and a later re-strip of the turn, as the
    catch-up's after the key step's, neither reads nor writes a copy already tried."""
    store = _Copies(monkeypatch, _p(FOOTER))
    for uri in ("kb://a", "kb://b"):
        store.rows[uri] = _row(uri, "Body.\n-- footer")
    _failing_write(monkeypatch, store, "kb://b", ValidationError("too big", reason="too_large"))
    tried = boilerplate.Restrips()
    asyncio.run(boilerplate.restrip(SRC, store.stored, NS, ["kb://a", "kb://b"], tried))
    assert tried.written == {"kb://a"} and tried.kept == {"kb://b": "too_large"}
    store.head_reads.clear()
    asyncio.run(boilerplate.restrip(SRC, store.stored, NS, ["kb://a", "kb://b"], tried))
    assert store.head_reads == [] and len(store.writes) == 1


def test_a_catch_up_counts_as_derived_only_the_copies_its_own_restrips_wrote(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A copy an earlier re-strip of the turn wrote is neither stripped again nor
    counted derived by a later catch-up given the same record."""
    store = _Copies(monkeypatch, _p(FOOTER))
    store.rows["kb://b"] = _row("kb://b", "Body.\n-- footer")

    async def wave(org: str, ns: str, uris: list[str], **_: Any) -> int:
        raise AssertionError("every copy was written")

    _catch_up(monkeypatch, store, wave)
    tried = boilerplate.Restrips(written={"kb://a"})
    uris = ["kb://b"]
    done = asyncio.run(item_links_write.catch_up(SRC, uris, lambda: False, restrips=tried))
    assert done.derived == 1
    assert tried.written == {"kb://a", "kb://b"}


def test_a_copy_written_before_its_waves_restrip_failed_is_neither_left_nor_deferred(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The second write of a wave's restrip fails as the store does, which stops the
    turn: the copy the first wrote was derived by its write, and only the wave's other
    copies are failed and counted deferred."""
    p = _p(FOOTER)
    store = _Copies(monkeypatch, p)
    for uri in ("kb://a", "kb://b"):
        store.rows[uri] = _row(uri, "Body.\n-- footer")
    current = {profiles.STRIP_PROFILE_KEY: profiles.boilerplate_digest(p)}
    store.rows["kb://c"] = _row("kb://c", "Body.", **current)
    _failing_write(monkeypatch, store, "kb://b", ConnectionError("unavailable"))
    waves: list[list[str]] = []

    async def wave(org: str, ns: str, uris: list[str], **_: Any) -> int:
        waves.append(list(uris))
        return len(uris)

    _catch_up(monkeypatch, store, wave)
    deferred: list[int] = []
    monkeypatch.setattr(item_links_write, "record_links_deferred", deferred.append)
    uris = ["kb://a", "kb://b", "kb://c"]
    done = asyncio.run(item_links_write.catch_up(SRC, uris, lambda: False))
    assert [request.source_uri for request, _ in store.writes] == ["kb://a"]
    assert (done.derived, done.left, waves, deferred) == (1, [], [], [2])
    assert [w for w, _ in done.failed] == [["kb://b", "kb://c"]]


def test_a_copy_whose_rewrite_fails_on_its_own_is_kept_and_derived_with_its_wave(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A program's own error in one copy's rewrite keeps that copy at its stored text:
    its wave derives it with the others, so no wave is split over it, nothing is failed
    or deferred, and its derive records it under the profile, so a later turn's listing
    does not strip it again. The pass records the failure."""
    store = _Copies(monkeypatch, _p(FOOTER))
    for uri in ("kb://a", "kb://b", "kb://c"):
        store.rows[uri] = _row(uri, "Body.\n-- footer")
    _failing_write(monkeypatch, store, "kb://b", RuntimeError("a defect of the write"))
    waves: list[list[str]] = []

    async def wave(org: str, ns: str, uris: list[str], **_: Any) -> int:
        waves.append(list(uris))
        return len(uris)

    _catch_up(monkeypatch, store, wave)
    deferred: list[int] = []
    monkeypatch.setattr(item_links_write, "record_links_deferred", deferred.append)
    noted: list[tuple[str, str]] = []
    monkeypatch.setattr(
        pass_context, "note_failure", lambda e, what="": noted.append((type(e).__name__, what))
    )
    tried = boilerplate.Restrips()
    uris = ["kb://a", "kb://b", "kb://c"]
    done = asyncio.run(item_links_write.catch_up(SRC, uris, lambda: False, restrips=tried))
    assert [request.source_uri for request, _ in store.writes] == ["kb://a", "kb://c"]
    assert tried.kept == {"kb://b": "RuntimeError"} and tried.later == {}
    assert (done.derived, done.left, done.failed, deferred) == (3, [], [], [])
    assert waves == [["kb://b"]] and noted == [("RuntimeError", "restrip")]


_LATER = [
    (ProviderUnavailableError("the embedder did not answer"), "provider_unavailable"),
    (BackendTimeoutError("a write past its deadline"), "backend_timeout"),
    (HoldsUnreadableError("holds not read"), "holds_unreadable"),
]


@pytest.mark.parametrize(("error", "reason"), _LATER)
def test_a_copy_whose_rewrite_a_later_try_may_pass_is_neither_derived_nor_kept(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, error: Exception, reason: str
) -> None:
    """The embedder, a statement's deadline or the legal holds fail one copy's rewrite:
    the copy is neither derived from its unstripped text nor kept, while its wave strips
    or derives the others. It is neither left nor failed: it is counted deferred, its
    record marked `pending` for a later turn to strip it, and logged once by its source
    with the reason. The pass records no failure, and a later re-strip of the turn does
    not try it again."""
    p = _p(FOOTER)
    store = _Copies(monkeypatch, p)
    for uri in ("kb://a", "kb://b"):
        store.rows[uri] = _row(uri, "Body.\n-- footer")
    current = {profiles.STRIP_PROFILE_KEY: profiles.boilerplate_digest(p)}
    store.rows["kb://c"] = _row("kb://c", "Body.", **current)
    _failing_write(monkeypatch, store, "kb://b", error)
    waves: list[list[str]] = []

    async def wave(org: str, ns: str, uris: list[str], **_: Any) -> int:
        waves.append(list(uris))
        return len(uris)

    records = _catch_up(monkeypatch, store, wave)
    deferred: list[int] = []
    monkeypatch.setattr(item_links_write, "record_links_deferred", deferred.append)
    noted: list[BaseException] = []
    monkeypatch.setattr(pass_context, "note_failure", lambda e, what="": noted.append(e))
    tried = boilerplate.Restrips()
    uris = ["kb://a", "kb://b", "kb://c"]
    with caplog.at_level("WARNING", logger=boilerplate.log.name):
        done = asyncio.run(item_links_write.catch_up(SRC, uris, lambda: False, restrips=tried))
    assert [request.source_uri for request, _ in store.writes] == ["kb://a"]
    assert tried.later == {"kb://b": reason} and tried.kept == {}
    assert waves == [["kb://c"]] and records.states == {"kb://b": "pending"}
    assert (done.derived, done.left, done.failed, deferred, noted) == (2, [], [], [1], [])
    (logged,) = [r.getMessage() for r in caplog.records if r.name == boilerplate.log.name]
    assert logged.endswith(f"id-docs left to strip again at a later turn: 1 ({reason})")
    store.head_reads.clear()
    asyncio.run(boilerplate.restrip(SRC, store.stored, NS, ["kb://b"], tried))
    assert store.head_reads == [] and len(store.writes) == 1


@pytest.mark.parametrize(
    ("error", "later"),
    [
        *[(e, True) for e, _ in _LATER],
        (TimeoutError(), True),  # the store's statement deadline
        (EmbedderKeyMissing("m", "acme", "no key"), True),  # a pass holds on the embedder
        (ProviderRefusedError("credentials refused"), False),
        (SchemaPendingError("not applied", table="t", migration="0001"), False),
        (ValidationError("too big", reason="too_large"), False),
        (RuntimeError("a defect"), False),
    ],
)
def test_a_rewrite_waits_for_a_later_try_only_on_a_dependency_that_did_not_answer(
    error: Exception, later: bool
) -> None:
    """A rewrite's failure passes at a later try when the store could not answer now or
    a dependency did not answer, as a background pass reads one; a refusal only an
    operator's fix ends, the write's own refusal and a program's error are the copy's."""
    assert copy_rewrite.passes_later(error) is later


def test_a_copy_left_for_a_later_turn_is_stripped_by_a_sync_whose_listing_marks_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The embedder, confirmed down, fails a copy's re-strip at every backfill pass until
    the lap gives it up: its record reads `pending`, so the next turn of a source whose
    listing marks no copy behind, which asks for none, reads it among the pending
    records, strips it and derives it by its write."""
    store = _Copies(monkeypatch, _p(FOOTER))
    store.rows["kb://b"] = _row("kb://b", "Body.\n-- footer")
    upsert = writes.handle_knowledge_upsert
    error = ProviderUnavailableError("no answer")
    _failing_write(monkeypatch, store, "kb://b", error, down=True)
    waves: list[list[str]] = []

    async def wave(org: str, ns: str, uris: list[str], **_: Any) -> int:
        waves.append(list(uris))
        return len(uris)

    records = _catch_up(monkeypatch, store, wave, pending=True)
    monkeypatch.setattr(item_links_write, "record_links_deferred", lambda _: None)
    for _ in range(MAX_ATTEMPTS):  # the lap's passes, each with its own record of re-strips
        done = asyncio.run(
            item_links_write.catch_up(
                SRC, ["kb://b"], lambda: False, pending=False, restrips=boilerplate.Restrips()
            )
        )
        assert (done.derived, done.left, done.failed) == (0, [], [])
    assert store.writes == [] and records.states == {"kb://b": "pending"}
    monkeypatch.setattr(writes, "handle_knowledge_upsert", upsert)  # the embedder answers
    done = asyncio.run(item_links_write.catch_up(CHAT, [], lambda: False))
    assert done.derived == 1 and waves == []
    assert [(request.source_uri, request.content) for request, _ in store.writes] == [
        ("kb://b", "Body.")
    ]


@pytest.mark.parametrize(
    ("error", "down", "alone", "asked"),
    [
        (ProviderUnavailableError("no answer"), False, True, ["embedder"]),
        (ProviderUnavailableError("no answer"), True, False, ["embedder"]),
        (BackendTimeoutError("past its deadline"), True, False, ["store"]),
        (TimeoutError(), True, True, []),  # names no dependency
    ],
)
def test_a_restrip_failure_is_the_copys_unless_its_dependency_is_down(
    monkeypatch: pytest.MonkeyPatch, error: Exception, down: bool, alone: bool, asked: list[str]
) -> None:
    """A re-strip a later try may pass is charged to its copy, as a background pass
    charges a failure, unless the dependency it names is confirmed down: a charged
    copy's `pending` record counts it failed alone, so the next turn's catch-up leaves
    it rather than strip it and send its text to the embedder again; one whose
    dependency is down is stripped at that turn."""
    store = _Copies(monkeypatch, _p(FOOTER))
    store.rows["kb://b"] = _row("kb://b", "Body.\n-- footer")
    checked = _failing_write(monkeypatch, store, "kb://b", error, down=down)

    async def wave(org: str, ns: str, uris: list[str], **_: Any) -> int:
        return len(uris)

    records = _catch_up(monkeypatch, store, wave, pending=True)
    monkeypatch.setattr(item_links_write, "record_links_deferred", lambda _: None)
    tried = boilerplate.Restrips()
    asyncio.run(item_links_write.catch_up(SRC, ["kb://b"], lambda: False, restrips=tried))
    assert records.states == {"kb://b": "pending"} and checked == asked
    assert records.alone == ({"kb://b"} if alone else set())
    store.head_reads.clear()
    asyncio.run(item_links_write.catch_up(CHAT, [], lambda: False))
    assert (store.head_reads != []) is not alone


@pytest.mark.parametrize("outcome", ["busy", "refused", "unavailable"])
def test_a_copy_a_restrip_wrote_is_neither_left_nor_deferred_with_its_wave(
    monkeypatch: pytest.MonkeyPatch, outcome: str
) -> None:
    """A wave whose claims are busy, or that fails, leaves or fails only its copies no
    restrip wrote, and a failed one counts only those deferred: the written one was
    derived by its write."""
    p = _p(FOOTER)
    store = _Copies(monkeypatch, p)
    store.rows["kb://a"] = _row("kb://a", "Body.\n-- footer")
    current = {profiles.STRIP_PROFILE_KEY: profiles.boilerplate_digest(p)}
    store.rows["kb://b"] = _row("kb://b", "Body.", **current)

    async def wave(*_: Any, **__: Any) -> int | None:
        if outcome == "busy":
            return None
        # a refusal fails its wave alone; a store that does not answer stops the turn
        raise (ValueError if outcome == "refused" else ConnectionError)(outcome)

    _catch_up(monkeypatch, store, wave)
    deferred: list[int] = []
    monkeypatch.setattr(item_links_write, "record_links_deferred", deferred.append)
    uris = ["kb://a", "kb://b"]
    done = asyncio.run(item_links_write.catch_up(SRC, uris, lambda: False))
    assert done.derived == 1
    assert [request.source_uri for request, _ in store.writes] == ["kb://a"]
    assert deferred == ([] if outcome == "busy" else [1])
    if outcome == "busy":
        assert (done.left, done.failed) == (["kb://b"], [])
    else:
        assert done.left == [] and [w for w, _ in done.failed] == [["kb://b"]]


def test_a_copy_a_restrip_kept_whose_wave_then_fails_is_failed_with_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The write path refuses one copy's stripped text, and its wave's derive then fails
    the same way at every turn: the kept copy is failed, so a caller counts it only at
    the turn that derives it, or under the wave's error once it gives the copy up."""
    store = _Copies(monkeypatch, _p(FOOTER))
    store.rows["kb://a"] = _row("kb://a", "Body.\n-- footer")
    store.rows["kb://b"] = _row("kb://b", "Body.\n-- footer")
    _failing_write(monkeypatch, store, "kb://b", ValidationError("too big", reason="too_large"))

    async def wave(*_: Any, **__: Any) -> int:
        raise ValueError("a text this step cannot read")

    _catch_up(monkeypatch, store, wave)
    monkeypatch.setattr(item_links_write, "record_links_deferred", lambda _: None)
    tried = boilerplate.Restrips()
    uris = ["kb://a", "kb://b"]
    done = asyncio.run(item_links_write.catch_up(SRC, uris, lambda: False, restrips=tried))
    assert (done.derived, done.left) == (1, [])
    assert tried.kept == {"kb://b": "too_large"}
    assert [w for w, _ in done.failed] == [["kb://b"]]


def test_a_copy_a_restrip_leaves_as_it_is_is_read_once_a_turn(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A copy stored under other strip rules whose text the profile's rules leave whole
    writes nothing, and a later re-strip of the turn reads neither it nor a copy at the
    profile's rules again; the rows read with their text are counted."""
    p = _p(FOOTER)
    store = _Copies(monkeypatch, p)
    store.rows["kb://a"] = _row("kb://a", "Body.", **{profiles.STRIP_PROFILE_KEY: "x"})
    current = {profiles.STRIP_PROFILE_KEY: profiles.boilerplate_digest(p)}
    store.rows["kb://b"] = _row("kb://b", "Body.", **current)
    tried = boilerplate.Restrips()
    for _ in range(2):
        asyncio.run(boilerplate.restrip(SRC, store.stored, NS, ["kb://a", "kb://b"], tried))
    assert store.head_reads == [["kb://a", "kb://b"]] and store.text_reads == [["kb://a"]]
    assert tried.unchanged == {"kb://a", "kb://b"} and tried.texts_read == 1
    assert store.writes == [] and tried.written == set()


# ---- the sync ----


def test_a_copy_marked_for_a_fetch_is_fetched_again_at_its_revision(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.files = [_file("doc1", DOCS, REV1)]
    uri = _stored(world, "doc1", DOCS, "# Design\n\nWe chose the planner.")
    asyncio.run(source_sync.run_sync(full=True))
    assert world.upserts == []  # unchanged at its revision

    async def marked(src: Any, copies: list[dict[str, str]]) -> None:
        for c in copies:
            c["boilerplate_refetch"] = "1"

    monkeypatch.setattr(source_sync, "mark_refetch", marked)
    asyncio.run(source_sync.run_sync(full=True))
    assert [inp.source_uri for inp, _ in world.upserts] == [uri]
