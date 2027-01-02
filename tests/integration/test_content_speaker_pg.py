"""The speaker erasure's rewrite on content shards of the test's own (LOOM_PG_DSN,
LOOM_CH_*) (docs/architecture/content-shards.md#erasure): a meeting whose turn maps name the
person by email is found by the HMACs of the stored scope, its live head rewritten through
the content writer without her turns and participant, the other speaker's kept, and every
version read ended with an `erased` head; a document only an older version of which names
her keeps its head and loses that version; the masking pass then deletes the ended versions'
segments and turn rows, and the census finds nothing left; a document an active legal hold
names is left as it is and fails the step, which writes the rest."""

from __future__ import annotations

import json
import time
import uuid
from collections.abc import AsyncIterator, Sequence
from datetime import datetime
from typing import Any

import pytest

from scripts.gates.testsupport.fault_gate import directory_cases
from server.core import content_directory, pg
from server.erasure.app import content_masking, speaker_saga
from server.erasure.domain import scopes
from server.erasure.domain.speaker_match import HashedPerson
from server.knowledge.app import content_documents, content_speaker
from server.knowledge.app.content_documents import Text
from server.knowledge.app.legal_holds import hold_row
from server.knowledge.domain import content_batch as cb
from server.knowledge.domain import content_cutover as cc
from server.knowledge.domain import content_seal
from server.knowledge.domain.chunking import Chunk
from server.knowledge.domain.content_batch import StoredHead
from server.knowledge.domain.content_seal import doc_address
from server.knowledge.domain.discussion import Participant, Turn, TurnMap, speaker_key
from server.knowledge.domain.legal_holds import Hold, Target
from server.knowledge.domain.sources import source_tag
from server.knowledge.domain.speaker_text import SPEAKER_ERASURE_ACTOR
from server.knowledge.store import (
    discussion_turns,
    pg_legal_holds,
    shard_speaker,
    shard_writes,
    source_keys,
)
from server.knowledge.store.documents import DocumentRow, build_document_row
from server.settings import settings
from tests.integration._content_shards import Shards, writer_shards
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio

MEETING = "zoom://meetings/planning"
STANDUP = "zoom://meetings/standup"
ANA = Participant("Ana Ruiz", "ana@acme.com", "")
BEN = Participant("Ben Ode", "ben@acme.com", "")
WHEN = datetime(2026, 10, 2, 15, 0)
SHIP = "We ship the export on Friday after the review is done"
DEMO = "Then the demo moves to Monday morning for everyone"
LATER = "The launch notes go out once the export has shipped"


@pytest.fixture
async def shards(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Shards]:
    monkeypatch.setattr(settings, "content_writer_batch_seconds", 0.05)
    async with writer_shards(monkeypatch) as found:
        yield found


def _meeting(turns: Sequence[tuple[Participant, str]]) -> tuple[str, TurnMap]:
    """A transcript's text, one `<name>: <words>` paragraph a turn, and its turn map."""
    text, spans = "", []
    for who, words in turns:
        text += "\n\n" if text else ""
        start = len(text)
        text += f"{who.name}: {words}"
        spans.append((start, len(text)))
    people = tuple(dict.fromkeys(who for who, _ in turns))
    turn_map = TurnMap(
        kind="meeting",
        item_type="meeting_transcript",
        item_time=WHEN,
        time_precision="turn",
        recording_start=WHEN,
        recording_link="",
        topic="",
        participants=people,
        turns=tuple(
            Turn(n, who.name, people.index(who), None, None, None, start, end, "", None)
            for n, ((who, _), (start, end)) in enumerate(zip(turns, spans, strict=True), 1)
        ),
        low_confidence=(),
        confidence_available=False,
    )
    return text, turn_map


async def _write(
    entry: content_directory.Entry,
    uri: str,
    turns: Sequence[tuple[Participant, str]],
    *,
    revision: int,
    tags: Sequence[str] = (),
) -> int:
    """A revision of the meeting at `uri` over its head, with its turn map carried as a
    write carries it: the content version written."""
    text, turn_map = _meeting(turns)
    head = await _head(entry, uri)
    row = dict(
        build_document_row(
            prior=None,
            org=entry.org,
            namespace=entry.namespace,
            source_uri=uri,
            content=text,
            title="Weekly planning",
            tags=list(tags),
            metadata=json.dumps({"ingested_format": "transcript"}),
            revision=revision,
            version=time.time_ns(),
        )
    )
    owner = DocumentRow.model_validate(row)
    turn_row: dict[str, Any] = {**discussion_turns.turn_row(owner, turn_map, version=1)}
    turn_row["doc_id"] = uuid.UUID(owner.doc_id)
    key = await _speaker_key(entry.org)
    carried = cc.carried_row(
        "discussion_turns", turn_row, lambda keys: content_seal.speaker_hmacs(key, keys)
    )
    refused = await content_documents.commit(
        [row],
        over={uri: head.content_version if head else 0},
        texts={uri: Text([Chunk(idx=0, text=text, context="a meeting")])},
        carried={uri: {"discussion_turns": [carried]}},
    )
    assert refused == {}
    written = await _head(entry, uri)
    assert written is not None and written.revision == revision
    return written.content_version


async def _speaker_key(org: str) -> content_seal.SpeakerKey:
    async with pg.connection() as conn:
        key = await source_keys.speaker_key(conn, org)
    assert key is not None
    return key


async def _versions(entry: content_directory.Entry, uri: str) -> list[StoredHead]:
    c = await content_directory.writer_client(entry.shard_of(doc_address(uri)))
    found = await shard_writes.heads_of(c, entry.org_id, entry.ns_id, [doc_address(uri)])
    return sorted(found, key=lambda h: h.content_version)


async def _head(entry: content_directory.Entry, uri: str) -> StoredHead | None:
    return cb.current(await _versions(entry, uri))


def _states(heads: Sequence[StoredHead]) -> list[str]:
    return [h.state for h in heads]


async def _run(entry: content_directory.Entry) -> speaker_saga.SpeakerRun:
    """A run of the erasure of Ana's words in `entry`'s namespace, its scope stored as
    `prepare` stores it, the HMACs of her email's speaker key among it."""
    request = {
        "namespaces": [entry.namespace],
        "identifiers": {"emails": [ANA.email], "speaker_names": []},
        "selection": {},
        "titles": {},
        "retitle_later": False,
        "include_naming_decisions": False,
    }
    clear = scopes.parse_speaker_scope(json.dumps(request))
    keys = await speaker_saga._request_shard_keys(entry.org, clear)
    assert keys is not None and len(keys) == 1
    scope = scopes.parse_speaker_scope(
        scopes.hash_speaker_scope(
            entry.org,
            clear,
            preview_sha256="",
            narrowed={},
            decisions_reach="scope",
            person_keys=[],
            shard_keys=keys,
        )
    )
    run = speaker_saga.SpeakerRun(
        org=entry.org,
        erasure_id=str(uuid.uuid4()),
        scope=scope,
        person=HashedPerson.of_scope(entry.org, scope),
        detail=speaker_saga._fresh_detail(),
        requested_at=WHEN,
        actor="human:ada",
        reference="T-1",
        namespaces=(entry.namespace,),
    )
    run.chosen = (entry.namespace, {}, {})  # the preview listed nothing here
    return run


async def _named(entry: content_directory.Entry, who: Participant) -> list[str]:
    """The addresses whose stored turn rows name `who` by email, as a speaker step finds
    them."""
    keys = await content_speaker.shard_keys(entry.org, [speaker_key("email", who.email)])
    assert keys is not None
    c = await content_directory.writer_client(entry.shard_ids()[0])
    found = await shard_speaker.naming(c, entry.org_id, entry.ns_id, keys, 100)
    return [uri for _key, uri in found]


async def _rows(entry: content_directory.Entry, table: str, uri: str) -> int:
    c = await content_directory.writer_client(entry.shard_of(doc_address(uri)))
    row = await c.query_one(
        f"SELECT count() AS n FROM {table} WHERE org_id = {{org_id:UInt64}} "
        "AND ns_id = {ns_id:UInt64} AND doc_key = {k:FixedString(16)}",
        {"org_id": entry.org_id, "ns_id": entry.ns_id, "k": doc_address(uri)},
    )
    return int(row["n"]) if row else 0


async def test_the_rewrite_reaches_the_shard_and_the_masking_pass_takes_the_rest(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    entry = await directory_cases.place(unique_org("sp-shard"), "docs", shards.pooled[0])
    await _write(entry, MEETING, [(ANA, SHIP)], revision=1)
    await _write(entry, MEETING, [(ANA, SHIP), (BEN, DEMO)], revision=2)
    await _write(entry, STANDUP, [(ANA, LATER), (BEN, DEMO)], revision=1)
    standup = await _write(entry, STANDUP, [(BEN, DEMO)], revision=2)
    run = await _run(entry)
    assert sorted(await _named(entry, ANA)) == [MEETING, STANDUP]
    residue: dict[str, int] = {}
    await speaker_saga._shard_residue(run, residue)
    assert residue == {speaker_saga.SHARD_RESIDUE: 2}

    assert await speaker_saga._rewrite_shards(run) == 1

    # The meeting's new head holds Ben's words alone, and its versions read before end.
    versions = await _versions(entry, MEETING)
    assert _states(versions) == ["erased", "erased", "live"]
    head = versions[-1]
    assert head.revision == 3
    assert head.row["actor"] == SPEAKER_ERASURE_ACTOR
    [doc] = (await content_speaker.load(entry, [MEETING])).values()
    assert doc.loaded is not None
    assert doc.loaded.text == f"[A turn was removed]\n\nBen Ode: {DEMO}"
    assert doc.loaded.row.title == "Weekly planning"
    assert json.loads(doc.loaded.row.metadata) == {"ingested_format": "transcript"}
    assert (doc.loaded.row.revision, doc.loaded.row.source_class) == (3, "asserted")
    assert [p.email for p in doc.loaded.turn_map.participants] == [BEN.email]
    # The removed turn's marker names no speaker.
    assert [t.speaker for t in doc.loaded.turn_map.turns] == ["", BEN.name]
    # The standup's head never named her and stays; the version that did ends.
    standups = await _versions(entry, STANDUP)
    assert _states(standups) == ["erased", "live"]
    assert standups[-1].content_version == standup
    # Ben is still found, in both documents' heads.
    assert sorted(await _named(entry, BEN)) == [MEETING, STANDUP]
    residue = {}
    await speaker_saga._shard_residue(run, residue)
    assert residue == {}
    # A second run finds nothing to change.
    assert await speaker_saga._rewrite_shards(run) == 0
    assert _states(await _versions(entry, MEETING)) == ["erased", "erased", "live"]

    # The ended versions' rows stay, refused by the head check, until the masking pass.
    assert await _rows(entry, "segments", MEETING) == 3
    monkeypatch.setattr(settings, "knowledge_content_recount_settle_s", 0.001)
    await content_masking.mask_shard(shards.pooled[0], content_masking.Result())
    assert await _rows(entry, "segments", MEETING) == 1
    assert await _rows(entry, "discussion_turns", MEETING) == 1
    assert await _rows(entry, "segments", STANDUP) == 1
    assert await _named(entry, ANA) == []


async def test_a_held_document_is_left_and_fails_the_step_which_writes_the_rest(
    shards: Shards,
) -> None:
    entry = await directory_cases.place(unique_org("sp-shard-held"), "docs", shards.pooled[0])
    held = await _write(
        entry, MEETING, [(ANA, SHIP), (BEN, DEMO)], revision=1, tags=[source_tag("zoom")]
    )
    await _write(entry, STANDUP, [(ANA, LATER), (BEN, DEMO)], revision=1)
    now = datetime.now()
    hold = Hold(
        org=entry.org,
        namespace=entry.namespace,
        hold_no=1,
        state="active",
        reason="matter",
        targets=(Target("source", "zoom"),),
        placed_by="human:ann",
        placed_at=now,
        updated_by="human:ann",
        updated_at=now,
        released_by="",
        released_at=None,
        erased_at=None,
        version=time.time_ns(),
    )
    await pg_legal_holds.record([hold_row(hold)])
    run = await _run(entry)

    with pytest.raises(speaker_saga.SpeakerShardsHeld, match="1 documents"):
        await speaker_saga._rewrite_shards(run)

    versions = await _versions(entry, MEETING)
    assert _states(versions) == ["live"] and versions[0].content_version == held
    assert _states(await _versions(entry, STANDUP)) == ["erased", "live"]
    # The census leaves the held document to its hold.
    residue: dict[str, int] = {}
    await speaker_saga._shard_residue(run, residue)
    assert residue == {}
