"""The speaker erasure on content shards of the test's own (LOOM_PG_DSN, LOOM_CH_*)
(docs/architecture/content-shards.md#erasure): a meeting whose turn maps name the person by
email is found by the HMACs of the stored scope, its live head rewritten through the content
writer without her turns and participant, the other speaker's kept, and every version read
ended with an `erased` head; a document only an older version of which names her keeps its
head and loses that version; the masking pass and its daily step then leave no row of an
ended version in any shard table but its `erased` head, and the census finds nothing left. A
Slack thread that names her only by the member id the preview found from her email is
rewritten too; a copy in an included mirror keeps its permission list; a document an active
legal hold names waits for its release, which rewrites it, and counts in no step's census
once any step of the erasure wrote its wait; a wait written again, or restored from the
batch logs, keeps the decision keys a release noted on it; and the versions the derived and
added steps pick end, a held document's at the release, a deleted head kept below. Of
documents only the shard holds, the preview lists the meeting with its passage, the notes
built from it and the document added from the identifier search; the steps rewrite or end
each, judged on the shard's copies; the receipt counts what the rewrite changed there; and a
held one counts in the erasure's status and the hold's waiting erasures until its release,
once where main waits on it too, and a held added one in the receipt once its release ran."""

from __future__ import annotations

import json
import math
import time
import uuid
from collections.abc import AsyncIterator, Sequence
from datetime import datetime
from types import SimpleNamespace
from typing import Any

import pytest

from scripts.gates.testsupport.fault_gate import directory_cases
from server.core import content_directory, leases, pg
from server.core.datetimes import naive_utc_now
from server.erasure.api.models_speaker import (
    AddedRowsPage,
    ErasureSpeakerPreviewInput,
    ErasureSpeakerPreviewOutput,
    SpeakerIdentifiersInput,
)
from server.erasure.app import (
    content_masking,
    hold_waits,
    speaker_added,
    speaker_derived,
    speaker_entries,
    speaker_preview,
    speaker_saga,
)
from server.erasure.domain import held_scope, scopes
from server.erasure.domain import speaker_match as sm
from server.erasure.domain.person_hash import person_hash
from server.erasure.domain.scopes import IdentifiedHashes
from server.erasure.domain.speaker_match import HashedPerson
from server.erasure.store import (
    content_passes,
    pg_ledger,
    speaker_items,
    speaker_suppressions,
)
from server.knowledge.api.models_legal_holds import WaitingErasure
from server.knowledge.app import (
    content_cutover_run,
    content_documents,
    content_erasure,
    content_holds,
    content_restore,
    content_speaker,
    embed_drain,
    legal_holds,
    writer_client,
)
from server.knowledge.app import content_writer as cw
from server.knowledge.app.content_documents import Text
from server.knowledge.app.legal_holds import hold_row
from server.knowledge.domain import content_batch as cb
from server.knowledge.domain import content_cutover as cc
from server.knowledge.domain import content_seal
from server.knowledge.domain.access_groups import GROUP_ZERO
from server.knowledge.domain.access_list import AccessList, to_json
from server.knowledge.domain.chunking import Chunk
from server.knowledge.domain.content_batch import StoredHead
from server.knowledge.domain.content_postings import doc_key8
from server.knowledge.domain.content_seal import doc_address
from server.knowledge.domain.discussion import Participant, Turn, TurnMap, speaker_key
from server.knowledge.domain.document_links import target_key
from server.knowledge.domain.legal_holds import Hold, Target
from server.knowledge.domain.source_fields import ITEM_TYPE_KEY
from server.knowledge.domain.sources import source_tag
from server.knowledge.domain.speaker_text import SPEAKER_ERASURE_ACTOR
from server.knowledge.store import (
    discussion_turns,
    pg_legal_holds,
    shard_heads,
    shard_speaker,
    shard_writes,
    source_keys,
)
from server.knowledge.store import legal_holds as holds_store
from server.knowledge.store.documents import DocumentRow, build_document_row
from server.settings import settings
from tests.integration._content_shards import Shards, writer_shards
from tests.integration._resources import unique_org
from tests.integration.test_content_restore_pg import _backed_up

pytestmark = pytest.mark.asyncio

MEETING = "zoom://meetings/planning"
STANDUP = "zoom://meetings/standup"
THREAD = "slack://threads/launch"
NOTES = "kb://notes/planning"
RETRO = "kb://notes/retro"
CONTACTS = "kb://notes/contacts"
GONE = "zoom://meetings/retro"
ANA = Participant("Ana Ruiz", "ana@acme.com", "")
BEN = Participant("Ben Ode", "ben@acme.com", "")
# Her Slack account, whose map holds no email: the preview finds it from her email (S10).
ANA_MEMBER = "U0ANA1234"
ANA_ON_SLACK = Participant("Ana Ruiz", "", ANA_MEMBER)
BEN_ON_SLACK = Participant("Ben Ode", "", "U0BEN5678")
MIRROR = "acl-0123456789abcdef0123abcd"
WHEN = datetime(2026, 10, 2, 15, 0)
SHIP = "We ship the export on Friday after the review is done"
DEMO = "Then the demo moves to Monday morning for everyone"
LATER = "The launch notes go out once the export has shipped"
TRANSCRIPT = {"ingested_format": "transcript"}
SLACK = {"source_kind": "slack", ITEM_TYPE_KEY: "slack_thread"}
# The shard tables that hold a version's rows, by document key, beside its head.
VERSION_TABLES = ("segments", "discussion_turns", "vectors", "vector_codes", "chunk_terms")


@pytest.fixture
async def shards(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Shards]:
    monkeypatch.setattr(settings, "content_writer_batch_seconds", 0.05)
    async with writer_shards(monkeypatch) as found:
        yield found


def _discussion(
    turns: Sequence[tuple[Participant, str]], *, kind: str = "meeting"
) -> tuple[str, TurnMap]:
    """A discussion's text, one `<name>: <words>` paragraph a turn, and its turn map: a
    meeting's, or a Slack thread's (`kind` chat), whose participants a member id keys."""
    text, spans = "", []
    for who, words in turns:
        text += "\n\n" if text else ""
        start = len(text)
        text += f"{who.name}: {words}"
        spans.append((start, len(text)))
    people = tuple(dict.fromkeys(who for who, _ in turns))
    turn_map = TurnMap(
        kind=kind,
        item_type="meeting_transcript" if kind == "meeting" else "slack_thread",
        item_time=WHEN,
        time_precision="turn",
        recording_start=WHEN if kind == "meeting" else None,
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
    kind: str = "meeting",
    access: str = "",
) -> int:
    """A revision of the discussion at `uri` over its head, with its turn map carried as a
    write carries it, and in a mirror its permission list `access`: the content version
    written."""
    text, turn_map = _discussion(turns, kind=kind)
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
            metadata=json.dumps(TRANSCRIPT if kind == "meeting" else SLACK),
            revision=revision,
            version=time.time_ns(),
            access_json=access,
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
        texts={uri: Text([Chunk(idx=0, text=text, context="a discussion")])},
        carried={uri: {"discussion_turns": [carried]}},
    )
    assert refused == {}
    written = await _head(entry, uri)
    assert written is not None and written.revision == revision
    return written.content_version


async def _write_text(
    entry: content_directory.Entry,
    uri: str,
    text: str,
    *,
    built_from: str = "",
    tags: Sequence[str] = (),
) -> int:
    """A revision of the plain document at `uri` over its head, with `built_from` built
    from that address of the namespace: its `derived_from` edge carried as a write carries
    it. The content version written."""
    head = await _head(entry, uri)
    row = dict(
        build_document_row(
            prior=None,
            org=entry.org,
            namespace=entry.namespace,
            source_uri=uri,
            content=text,
            title="Planning notes",
            tags=list(tags),
            revision=head.revision + 1 if head else 1,
            version=time.time_ns(),
        )
    )
    link = {
        "target_namespace": entry.namespace,
        "target_key": target_key(entry.org, entry.namespace, built_from),
        "kind": "derived_from",
        "source_uri": uri,
        "edge_id": uuid.uuid4(),
        "version": time.time_ns(),
    }
    refused = await content_documents.commit(
        [row],
        over={uri: head.content_version if head else 0},
        texts={uri: Text([Chunk(idx=0, text=text, context="notes")])},
        carried={uri: {"document_link_targets": [link]}} if built_from else {},
    )
    assert refused == {}
    written = await _head(entry, uri)
    assert written is not None and written.state == "live"
    return written.content_version


async def _delete(entry: content_directory.Entry, uri: str) -> None:
    """The document at `uri` deleted by its writer: its head's tombstone."""
    head = await _head(entry, uri)
    assert head is not None
    row = build_document_row(
        prior=None,
        org=entry.org,
        namespace=entry.namespace,
        source_uri=uri,
        content="",
        title="Weekly planning",
        revision=head.revision,
        version=time.time_ns(),
        superseded_at=naive_utc_now(),
    )
    assert await content_documents.commit([dict(row)], over={uri: head.content_version}) == {}


async def _preview(
    entry: content_directory.Entry, *, added: Sequence[str] = ()
) -> ErasureSpeakerPreviewOutput:
    """The preview of Ana's words, asked by her email, in `entry`'s namespace, with the
    documents `added` from the identifier search, as a call with no principal asks it."""
    pages = [AddedRowsPage(namespace=entry.namespace, documents=list(added))] if added else []
    request = ErasureSpeakerPreviewInput(
        org=entry.org,
        namespaces=[entry.namespace],
        identifiers=SpeakerIdentifiersInput(emails=[ANA.email]),
        added_rows=pages,
    )
    return await speaker_preview.speaker_preview(request, caller=None)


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


async def _run(
    entry: content_directory.Entry,
    *,
    found: Sequence[str] = (),
    mirrors: Sequence[str] = (),
    preview_id: str = "",
) -> speaker_saga.SpeakerRun:
    """A run of the erasure of Ana's words, asked by her email, in `entry`'s namespace and
    the `mirrors` included, registered in the ledger, its scope stored as `prepare` stores
    it: with the Slack member ids the preview `found` from her email, whose HMACs its record
    holds as the preview writes them, and the HMACs of her email's speaker key. With
    `preview_id`, a preview's the test ran, confirmed with its added rows and copied under
    the erasure's id as the saga copies it."""
    listed = bool(preview_id)
    preview_id = preview_id or str(uuid.uuid4())
    request = {
        "preview_id": preview_id,
        "namespaces": [entry.namespace],
        "identifiers": {"emails": [ANA.email], "speaker_names": []},
        "selection": {},
        "titles": {},
        "mirrors": dict.fromkeys(mirrors, "include"),
        "retitle_later": False,
        "include_naming_decisions": False,
    }
    if not listed:
        ids = {(sm.CHAT_KIND, member) for member in found}
        hmacs = await speaker_preview._identified_shard_keys(entry.org, ids)
        matched = [sm.MatchedId(sm.CHAT_KIND, member, "identity") for member in found]
        rows = speaker_preview._Ctx.shard_row(
            SimpleNamespace(shard_keys=hmacs), entry.namespace, matched
        )  # type: ignore[arg-type]
        await speaker_items.write_preview(entry.org, preview_id, rows, written_at=naive_utc_now())
    clear = scopes.parse_speaker_scope(json.dumps(request))
    keys = await speaker_saga._stored_shard_keys(entry.org, clear)
    assert keys is not None and len(keys) == 1 + len(found)
    identified = IdentifiedHashes(
        slack_ids=frozenset(person_hash(entry.org, "slack_id", member) for member in found)
    )
    added = await speaker_added.plan(entry.org, clear)
    assert (added.stale, added.withheld) == ([], 0)
    stored = scopes.hash_speaker_scope(
        entry.org,
        clear,
        preview_sha256="",
        narrowed={},
        decisions_reach="scope",
        identified=identified,
        added_sha256=added.kept_sha256,
        person_keys=[],
        shard_keys=keys,
    )
    scope = scopes.parse_speaker_scope(stored)
    run = speaker_saga.SpeakerRun(
        org=entry.org,
        erasure_id=str(uuid.uuid4()),
        scope=scope,
        person=HashedPerson.of_scope(entry.org, scope),
        detail=speaker_saga._fresh_detail(),
        requested_at=WHEN,
        actor="human:ada",
        reference="T-1",
        namespaces=(entry.namespace, *mirrors),
    )
    # The saga's ledger row, which its items name.
    await pg_ledger.record(
        {
            "org": entry.org,
            "id": run.erasure_id,
            "scope_type": "speaker",
            "scope_value": stored,
            "requested_at": WHEN,
        }
    )
    if listed:
        await speaker_saga._copy_preview(run)
    else:
        run.chosen = (entry.namespace, {}, {})  # the preview listed nothing here
    return run


async def _embed(entry: content_directory.Entry) -> None:
    """The embedding drain over the namespace's shards: each live version's queued chunks
    embedded, their vectors and codes written."""
    embed_drain._fair.clear()
    await embed_drain.drain(entry.shard_ids())


async def _named(entry: content_directory.Entry, key: str) -> list[str]:
    """The addresses whose stored turn rows carry the speaker key `key`, as a speaker step
    finds them."""
    keys = await content_speaker.shard_keys(entry.org, [key])
    assert keys is not None
    c = await content_directory.writer_client(entry.shard_ids()[0])
    found = await shard_speaker.naming(c, entry.org_id, entry.ns_id, list(keys.values()), 100)
    return [uri for _key, uri in found]


async def _count(c: Any, sql: str, **params: Any) -> int:
    row = await c.query_one(f"SELECT count() AS n FROM {sql}", params)
    return int((row or {}).get("n") or 0)


async def _rows(entry: content_directory.Entry, table: str, uri: str) -> int:
    c = await content_directory.writer_client(entry.shard_of(doc_address(uri)))
    return await _count(
        c,
        f"{table} WHERE org_id = {{o:UInt64}} AND ns_id = {{n:UInt64}} "
        "AND doc_key = {k:FixedString(16)}",
        o=entry.org_id,
        n=entry.ns_id,
        k=doc_address(uri),
    )


async def _version_rows(entry: content_directory.Entry, uri: str, version: int) -> dict[str, int]:
    """The rows one version of the document has in each shard table that holds a version's
    text, turns, terms or vectors, and its head rows."""
    c = await content_directory.writer_client(entry.shard_of(doc_address(uri)))
    key = {"o": entry.org_id, "n": entry.ns_id, "v": version}
    of = "org_id = {o:UInt64} AND ns_id = {n:UInt64} AND content_version = {v:UInt64}"
    found = {}
    for table in ("heads", *VERSION_TABLES):
        where = f"{table} WHERE {of} AND doc_key = {{k:FixedString(16)}}"
        found[table] = await _count(c, where, **key, k=doc_address(uri))
    for table in ("postings", "pair_postings"):
        where = f"{table} WHERE {of} AND doc_key8 = {{k8:UInt64}}"
        found[table] = await _count(c, where, **key, k8=doc_key8(doc_address(uri)))
    return found


async def _mask(shards: Shards, monkeypatch: pytest.MonkeyPatch) -> None:
    """The masking pass on the pooled shard, then its daily step, which takes the ended
    versions' postings and pairs."""
    monkeypatch.setattr(settings, "knowledge_content_recount_settle_s", 0.001)
    shard_id = shards.pooled[0]
    await content_masking.mask_shard(shard_id, content_masking.Result())
    c = await content_directory.writer_client(shard_id)
    await content_masking.mask_postings(c, shard_id, await content_passes.now(c))


async def test_the_rewrite_reaches_the_shard_and_the_masking_pass_takes_the_rest(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    entry = await directory_cases.place(unique_org("sp-shard"), "docs", shards.pooled[0])
    await _write(entry, MEETING, [(ANA, SHIP)], revision=1)
    await _write(entry, STANDUP, [(ANA, LATER), (BEN, DEMO)], revision=1)
    # Each revision embedded while it is the head, so every version the erasure ends
    # holds vectors and their codes.
    await _embed(entry)
    await _write(entry, MEETING, [(ANA, SHIP), (BEN, DEMO)], revision=2)
    standup = await _write(entry, STANDUP, [(BEN, DEMO)], revision=2)
    await _embed(entry)
    run = await _run(entry)
    ana, ben = speaker_key("email", ANA.email), speaker_key("email", BEN.email)
    assert sorted(await _named(entry, ana)) == [MEETING, STANDUP]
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
    assert json.loads(doc.loaded.row.metadata) == TRANSCRIPT
    assert (doc.loaded.row.revision, doc.loaded.row.source_class) == (3, "asserted")
    assert doc.loaded.row.access_json == ""
    assert [p.email for p in doc.loaded.turn_map.participants] == [BEN.email]
    # The removed turn's marker names no speaker.
    assert [t.speaker for t in doc.loaded.turn_map.turns] == ["", BEN.name]
    # The standup's head never named her and stays; the version that did ends.
    standups = await _versions(entry, STANDUP)
    assert _states(standups) == ["erased", "live"]
    assert standups[-1].content_version == standup
    # Ben is still found, in both documents' heads.
    assert sorted(await _named(entry, ben)) == [MEETING, STANDUP]
    residue = {}
    await speaker_saga._shard_residue(run, residue)
    assert residue == {}
    # A second run finds nothing to change.
    assert await speaker_saga._rewrite_shards(run) == 0
    assert _states(await _versions(entry, MEETING)) == ["erased", "erased", "live"]

    # The ended versions' rows stay, refused by the head check, until the masking pass.
    ended = [(MEETING, h.content_version) for h in versions[:2]]
    ended.append((STANDUP, standups[0].content_version))
    before = {v: await _version_rows(entry, uri, v) for uri, v in ended}
    assert all(rows["segments"] and rows["discussion_turns"] for rows in before.values())
    assert all(rows["chunk_terms"] and rows["postings"] for rows in before.values())
    assert all(rows["vectors"] and rows["vector_codes"] for rows in before.values())
    await _mask(shards, monkeypatch)
    # Of an ended version only its `erased` head is left, which holds no title, tag, key or
    # sealed metadata; no shard table holds a row of its text, turns, terms or vectors.
    for uri, version in ended:
        rows = await _version_rows(entry, uri, version)
        assert rows == {**dict.fromkeys(rows, 0), "heads": 1}, (uri, version)
    for h in (*(await _versions(entry, MEETING))[:2], (await _versions(entry, STANDUP))[0]):
        assert (h.state, h.row["title"], h.row["enc"], h.tags) == ("erased", "", "", ())
    assert await _rows(entry, "segments", MEETING) == 1
    assert await _rows(entry, "discussion_turns", MEETING) == 1
    assert await _rows(entry, "segments", STANDUP) == 1
    assert await _named(entry, ana) == []


async def test_a_thread_naming_her_by_the_member_id_the_preview_found_is_rewritten(
    shards: Shards,
) -> None:
    """A Slack thread whose map keys her by her member id alone, past the preview's list: the
    erasure, asked by her email, finds it by the HMAC the preview recorded of the member id
    it found from that email."""
    entry = await directory_cases.place(unique_org("sp-shard-found"), "docs", shards.pooled[0])
    await _write(
        entry, THREAD, [(ANA_ON_SLACK, SHIP), (BEN_ON_SLACK, DEMO)], revision=1, kind="chat"
    )
    member = speaker_key("slack_id", ANA_MEMBER)
    assert await _named(entry, member) == [THREAD]
    assert await _named(entry, speaker_key("email", ANA.email)) == []
    run = await _run(entry, found=[ANA_MEMBER])

    assert await speaker_saga._rewrite_shards(run) == 1

    versions = await _versions(entry, THREAD)
    assert _states(versions) == ["erased", "live"]
    [doc] = (await content_speaker.load(entry, [THREAD])).values()
    assert doc.loaded is not None and SHIP not in doc.loaded.text
    assert [p.store_id for p in doc.loaded.turn_map.participants] == [BEN_ON_SLACK.store_id]
    residue: dict[str, int] = {}
    await speaker_saga._shard_residue(run, residue)
    assert residue == {}


async def test_a_copy_in_an_included_mirror_keeps_its_permission_list(shards: Shards) -> None:
    """The rewrite of a mirror's copy is written under the list its head names, with the
    time its source read it, so the copy's readers still read it."""
    org = unique_org("sp-shard-mirror")
    entry = await directory_cases.place(org, "docs", shards.pooled[0])
    mirror = await directory_cases.place(org, MIRROR, shards.pooled[0])
    access = to_json(AccessList(emails=(BEN.email,), checked_at="2026-01-02T03:04:05+00:00"))
    await _write(mirror, MEETING, [(ANA, SHIP), (BEN, DEMO)], revision=1, access=access)
    before = await _head(mirror, MEETING)
    assert before is not None and bytes(before.row["access_group"]) != GROUP_ZERO
    run = await _run(entry, mirrors=[MIRROR])

    assert await speaker_saga._rewrite_shards(run) == 1

    versions = await _versions(mirror, MEETING)
    assert _states(versions) == ["erased", "live"]
    after = versions[-1]
    assert bytes(after.row["access_group"]) == bytes(before.row["access_group"])
    assert after.row["access_checked_at"] == before.row["access_checked_at"]
    assert await shard_heads.head_lists(org, MIRROR, [MEETING]) == {MEETING: access}
    [doc] = (await content_speaker.load(mirror, [MEETING])).values()
    assert doc.loaded is not None and SHIP not in doc.loaded.text


async def _hold(entry: content_directory.Entry) -> Hold:
    """An active legal hold on the zoom source of `entry`'s namespace."""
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
    return hold


async def _suppressed(entry: content_directory.Entry, run: speaker_saga.SpeakerRun) -> None:
    """The entry the saga's `speaker.suppress` step stores, which the release judges by."""
    await speaker_suppressions.insert_entry(
        entry.org,
        entry.namespace,
        entry_id=speaker_entries.entry_id_of(run.erasure_id, entry.namespace),
        erasure_id=run.erasure_id,
        reference="T-1",
        emails=sorted(run.person.emails),
        slack_ids=[],
        names=[],
        title_tokens=[],
        retitled=[],
        kept_titles=[],
        selected={},
        decision_reach=[entry.namespace],
        include_naming_decisions=False,
        retitle_later=False,
        counts={"emails": 1, "slack_user_ids": 0, "speaker_names": 0},
    )


async def _release(entry: content_directory.Entry) -> content_holds.Released:
    """The hold let go and a pass of the release leg over the waits it kept."""
    await pg.execute(
        "UPDATE loom.legal_holds SET state = 'released' WHERE org = $1 AND namespace = $2",
        entry.org,
        entry.namespace,
    )
    result = content_holds.Released()
    await content_erasure.finish_waits(result, math.inf)
    assert (result.failed, result.unreadable, result.left) == ([], 0, False)
    return result


async def _waits(entry: content_directory.Entry) -> list[tuple[Any, ...]]:
    """The namespace's `hold_waits` rows on its shard: hold, erasure, address, scope,
    versions and done."""
    c = await content_directory.writer_client(entry.shard_ids()[0])
    rows = await c.query_all(
        "SELECT hold, erasure, doc_key, scope_type, versions, done FROM hold_waits FINAL "
        "WHERE org_id = {o:UInt64} AND ns_id = {n:UInt64} ORDER BY doc_key",
        {"o": entry.org_id, "n": entry.ns_id},
    )
    return [
        (
            int(r["hold"]),
            str(r["erasure"]),
            bytes(r["doc_key"]),
            r["scope_type"],
            list(r["versions"]),
            int(r["done"]),
        )
        for r in rows
    ]


async def test_a_held_document_waits_and_its_release_rewrites_it(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A document an active legal hold names is left as it is with a `speaker` wait per
    hold on its shard, the step writes the rest and fails nothing, and the census leaves it
    to its hold; once the hold is let go, the release leg rewrites it without her turns
    through the content writer and ends the version read, as the step would have, and the
    masking pass leaves that version no row but its head."""
    entry = await directory_cases.place(unique_org("sp-shard-held"), "docs", shards.pooled[0])
    held = await _write(
        entry, MEETING, [(ANA, SHIP), (BEN, DEMO)], revision=1, tags=[source_tag("zoom")]
    )
    await _write(entry, STANDUP, [(ANA, LATER), (BEN, DEMO)], revision=1)
    await _hold(entry)
    run = await _run(entry)

    assert await speaker_saga._rewrite_shards(run) == 1

    versions = await _versions(entry, MEETING)
    assert _states(versions) == ["live"] and versions[0].content_version == held
    assert _states(await _versions(entry, STANDUP)) == ["erased", "live"]
    wait = (1, run.erasure_id, doc_address(MEETING), held_scope.SPEAKER_WAIT, [])
    assert await _waits(entry) == [(*wait, 0)]
    # The erasure's removal requests stay held while the shard keeps the document.
    assert await hold_waits.erasures_waiting(entry.org, [run.erasure_id]) == {run.erasure_id}
    residue: dict[str, int] = {}
    await speaker_saga._shard_residue(run, residue)
    assert residue == {}

    await _suppressed(entry, run)
    assert (await _release(entry)).waits == 1

    assert _states(await _versions(entry, MEETING)) == ["erased", "live"]
    [doc] = (await content_speaker.load(entry, [MEETING])).values()
    assert doc.loaded is not None
    assert doc.loaded.text == f"[A turn was removed]\n\nBen Ode: {DEMO}"
    head = await _head(entry, MEETING)
    assert head is not None and head.row["actor"] == SPEAKER_ERASURE_ACTOR
    assert await _waits(entry) == [(*wait, 1)]
    assert await hold_waits.erasures_waiting(entry.org, [run.erasure_id]) == set()
    assert sorted(await _named(entry, speaker_key("email", BEN.email))) == [MEETING, STANDUP]
    await _mask(shards, monkeypatch)
    rows = await _version_rows(entry, MEETING, held)
    assert rows == {**dict.fromkeys(rows, 0), "heads": 1}
    assert await _named(entry, speaker_key("email", ANA.email)) == []


async def test_a_document_two_steps_leave_to_one_hold_counts_in_neither_census(
    shards: Shards,
) -> None:
    """`speaker.rewrite` and `speaker.added` both leave the person's held document to its
    hold: the shard keeps one wait of the erasure per hold and document, the newest step's,
    and either step's census leaves the document to it, as the cell's does, so neither step
    runs again to write its wait back over the other's."""
    entry = await directory_cases.place(unique_org("sp-shard-both"), "docs", shards.pooled[0])
    zoom = [source_tag("zoom")]
    await _write(entry, MEETING, [(ANA, SHIP), (BEN, DEMO)], revision=1, tags=zoom)
    await _hold(entry)
    run = await _run(entry)
    erase = held_scope.ADDED_ERASE
    picks = {entry.namespace: {MEETING: speaker_added._release_pick(erase)}}

    assert await speaker_saga._rewrite_shards(run) == 0
    assert [w[3] for w in await _waits(entry)] == [held_scope.SPEAKER_WAIT]
    assert await speaker_saga.end_shard_documents(run, erase, picks) == set()
    assert [w[3] for w in await _waits(entry)] == [erase]

    residue: dict[str, int] = {}
    await speaker_saga._shard_residue(run, residue)
    assert residue == {}
    assert await speaker_saga.shard_documents_left(run, picks) == 0


async def _decision_keys(entry: content_directory.Entry) -> list[tuple[str, list[str]]]:
    """The scope and decision keys of each of the namespace's `hold_waits` rows."""
    c = await content_directory.writer_client(entry.shard_ids()[0])
    rows = await c.query_all(
        "SELECT scope_type, decision_keys FROM hold_waits FINAL "
        "WHERE org_id = {o:UInt64} AND ns_id = {n:UInt64} ORDER BY doc_key",
        {"o": entry.org_id, "n": entry.ns_id},
    )
    return [(r["scope_type"], list(r["decision_keys"])) for r in rows]


async def _held_meeting(
    shards: Shards, label: str
) -> tuple[content_directory.Entry, speaker_saga.SpeakerRun]:
    """A namespace whose meeting an active hold names, and the erasure whose
    `speaker.rewrite` left it a `speaker` wait."""
    entry = await directory_cases.place(unique_org(label), "docs", shards.pooled[0])
    await _write(entry, MEETING, [(ANA, SHIP), (BEN, DEMO)], revision=1, tags=[source_tag("zoom")])
    await _hold(entry)
    run = await _run(entry)
    assert await speaker_saga._rewrite_shards(run) == 0
    return entry, run


async def _note(entry: content_directory.Entry, run: speaker_saga.SpeakerRun, key: str) -> None:
    """The release's note of the decision `key` on the meeting's wait, before its purge."""
    [doc] = (await content_speaker.load(entry, [MEETING])).values()
    await content_speaker.note_decisions(
        entry, run.erasure_id, doc, content_speaker.Freed((1,)), [key]
    )


async def test_a_wait_written_again_keeps_the_decision_keys_its_row_holds(
    shards: Shards,
) -> None:
    """Fails when a step that writes a held document's wait again, the same step run again
    or another step of the erasure, drops the decision keys a release pass noted on it: a
    decision whose heads that pass's purge deleted would then never be purged."""
    entry, run = await _held_meeting(shards, "sp-shard-keys")
    key = f"m:{entry.org}/{entry.namespace}/ship"
    await _note(entry, run, key)
    assert await _decision_keys(entry) == [(held_scope.SPEAKER_WAIT, [key])]

    assert await speaker_saga._rewrite_shards(run) == 0
    assert await _decision_keys(entry) == [(held_scope.SPEAKER_WAIT, [key])]
    erase = held_scope.ADDED_ERASE
    picks = {entry.namespace: {MEETING: speaker_added._release_pick(erase)}}
    assert await speaker_saga.end_shard_documents(run, erase, picks) == set()
    assert await _decision_keys(entry) == [(erase, [key])]


async def test_the_keys_a_release_notes_on_a_wait_outlive_a_restore_of_the_shard(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the note goes to the shard beside the writer: a restore from a backup
    taken before it replays the batch logs alone, and a purge left unconfirmed would lose
    the key it is tried again by."""
    # A per-org run waits out the directory caches and the longest read.
    monkeypatch.setattr(settings, "acl_watermark_max_stale_seconds", 0.5)
    monkeypatch.setattr(settings, "ch_timeout_read_s", 5.0)
    monkeypatch.setattr(content_restore, "POLL_S", 0.2)

    async def ask_hand_over(
        _address: str, lease: leases.RowLease, own: str
    ) -> tuple[int, float] | None:
        return await cw.hand_over(lease.name, lease.holder, lease.nonce, own)

    monkeypatch.setattr(writer_client, "ask_hand_over", ask_hand_over)
    entry, run = await _held_meeting(shards, "sp-shard-restore")
    shard_id = entry.shard_of(doc_address(MEETING))
    await _backed_up(monkeypatch, shard_id)
    key = f"m:{entry.org}/{entry.namespace}/ship"
    await _note(entry, run, key)

    report = await content_restore.restore_org(shard_id, entry.org)

    assert report.namespaces == 1
    content_directory.clear()
    assert await _decision_keys(entry) == [(held_scope.SPEAKER_WAIT, [key])]


async def test_an_unheld_added_documents_versions_end_and_a_deleted_head_stays_below(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`speaker.added` ends every version of a document it erases, and the versions below
    the head of one it purges below, a deleted head kept as the cell's purge below a head
    keeps it; the masking pass leaves the ended versions no row but their heads."""
    entry = await directory_cases.place(unique_org("sp-shard-unheld"), "docs", shards.pooled[0])
    await _write(entry, MEETING, [(ANA, SHIP)], revision=1)
    await _write(entry, MEETING, [(BEN, DEMO)], revision=2)
    head = await _head(entry, MEETING)
    assert head is not None
    delete = cb.Entry(
        MEETING,
        cb.Op.DELETE,
        over=cb.Read(head.content_version, head.head_version),
        content_version=head.content_version,
    )
    assert await cw.submit(entry, [delete]) == [None]
    await _write(entry, STANDUP, [(ANA, LATER)], revision=1)
    await _write(entry, STANDUP, [(ANA, LATER), (BEN, DEMO)], revision=2)
    run = await _run(entry)
    below, erase = held_scope.ADDED_BELOW, held_scope.ADDED_ERASE
    picks = {
        below: {entry.namespace: {MEETING: speaker_added._release_pick(below)}},
        erase: {entry.namespace: {STANDUP: speaker_added._release_pick(erase)}},
    }
    assert [await speaker_saga.shard_documents_left(run, p) for p in picks.values()] == [1, 1]

    for scope, p in picks.items():
        assert await speaker_saga.end_shard_documents(run, scope, p) == {entry.namespace}

    meetings, standups = await _versions(entry, MEETING), await _versions(entry, STANDUP)
    assert _states(meetings) == ["erased", "deleted"]
    assert _states(standups) == ["erased", "erased"]
    assert [await speaker_saga.shard_documents_left(run, p) for p in picks.values()] == [0, 0]
    assert await _waits(entry) == []
    await _mask(shards, monkeypatch)
    ended = [(MEETING, meetings[0].content_version)]
    ended += [(STANDUP, v.content_version) for v in standups]
    for uri, version in ended:
        rows = await _version_rows(entry, uri, version)
        assert rows == {**dict.fromkeys(rows, 0), "heads": 1}, (uri, version)
    assert await _named(entry, speaker_key("email", ANA.email)) == []


async def test_a_derived_documents_versions_end_and_a_held_ones_wait_for_the_release(
    shards: Shards,
) -> None:
    """`speaker.derived` and `speaker.added` end the versions each document's pick names
    on its shard, the head kept past them; a held document gets a wait of the step's scope
    naming those versions, which the release leg ends once the hold is let go."""
    entry = await directory_cases.place(unique_org("sp-shard-ends"), "docs", shards.pooled[0])
    meeting = await _write(entry, MEETING, [(ANA, SHIP)], revision=1, tags=[source_tag("zoom")])
    await _write(entry, MEETING, [(BEN, DEMO)], revision=2, tags=[source_tag("zoom")])
    await _write(entry, STANDUP, [(ANA, LATER)], revision=1)
    await _write(entry, STANDUP, [(BEN, DEMO)], revision=2)
    await _hold(entry)
    run = await _run(entry)
    through = speaker_derived._through(1)
    picks = {entry.namespace: {MEETING: through, STANDUP: through}}
    scope = held_scope.DERIVED_ERASE
    # The held document counts until its wait is written.
    assert await speaker_saga.shard_documents_left(run, picks) == 2

    assert await speaker_saga.end_shard_documents(run, scope, picks) == {entry.namespace}

    assert _states(await _versions(entry, STANDUP)) == ["erased", "live"]
    assert _states(await _versions(entry, MEETING)) == ["superseded", "live"]
    wait = (1, run.erasure_id, doc_address(MEETING), scope, [meeting])
    assert await _waits(entry) == [(*wait, 0)]
    assert await speaker_saga.shard_documents_left(run, picks) == 0

    assert (await _release(entry)).waits == 1
    assert _states(await _versions(entry, MEETING)) == ["erased", "live"]
    assert await _waits(entry) == [(*wait, 1)]


async def test_the_derived_step_ends_the_recorded_documents_versions_on_their_shard(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`speaker.derived` reads the erase and scrub of each document it recorded and ends
    their versions on the document's shard, the head kept; the census counts the documents
    until then, and the masking pass leaves the ended versions no row but their heads."""
    entry = await directory_cases.place(unique_org("sp-shard-derived"), "docs", shards.pooled[0])
    await _write(entry, MEETING, [(ANA, SHIP)], revision=1)
    await _write(entry, MEETING, [(BEN, DEMO)], revision=2)
    await _write(entry, STANDUP, [(ANA, LATER)], revision=1)
    await _write(entry, STANDUP, [(ANA, LATER), (BEN, DEMO)], revision=2)
    await _write(entry, STANDUP, [(BEN, DEMO)], revision=3)
    run = await _run(entry)
    erase = {"kind": "document", "uri": MEETING, "action": "erase", "revision": 1}
    scrub = {"kind": "document", "uri": STANDUP, "action": "scrub", "revisions": [1, 2]}
    items = [
        (speaker_derived.ITEM, entry.namespace, "doc:meeting", json.dumps(erase)),
        (speaker_derived.ITEM, entry.namespace, "doc:standup", json.dumps(scrub)),
    ]

    async def recorded(kind: str, ns: str | None, *, limit: int = 0) -> AsyncIterator[list[Any]]:
        # The record the step's judgement writes, which needs the saga's ledger row.
        assert kind == speaker_derived.ITEM
        yield items

    monkeypatch.setattr(run, "recorded", recorded)
    assert (await speaker_derived.residue(run)).get(speaker_derived.SHARD_RESIDUE) == 2

    assert await speaker_derived._apply_shards(run) == {entry.namespace}

    assert _states(await _versions(entry, MEETING)) == ["erased", "live"]
    assert _states(await _versions(entry, STANDUP)) == ["erased", "erased", "live"]
    assert speaker_derived.SHARD_RESIDUE not in await speaker_derived.residue(run)
    assert await speaker_derived._apply_shards(run) == set()
    ended = [(MEETING, v.content_version) for v in (await _versions(entry, MEETING))[:1]]
    ended += [(STANDUP, v.content_version) for v in (await _versions(entry, STANDUP))[:2]]
    await _mask(shards, monkeypatch)
    for uri, version in ended:
        rows = await _version_rows(entry, uri, version)
        assert rows == {**dict.fromkeys(rows, 0), "heads": 1}, (uri, version)
    assert await _named(entry, speaker_key("email", ANA.email)) == []


async def test_a_held_added_documents_release_reads_the_heads_it_finds_then(
    shards: Shards, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A held document `speaker.added` erases, or ends the versions below the head of,
    waits naming no version: its release ends what the rule picks on the heads it finds
    then, a version written during the hold among them, and the masking pass leaves those
    versions no row but their heads."""
    entry = await directory_cases.place(unique_org("sp-shard-added"), "docs", shards.pooled[0])
    zoom = [source_tag("zoom")]
    await _write(entry, MEETING, [(ANA, SHIP)], revision=1, tags=zoom)
    await _write(entry, MEETING, [(ANA, SHIP), (BEN, DEMO)], revision=2, tags=zoom)
    await _write(entry, STANDUP, [(ANA, LATER)], revision=1, tags=zoom)
    await _hold(entry)
    run = await _run(entry)
    below, erase = held_scope.ADDED_BELOW, held_scope.ADDED_ERASE
    below_picks = {entry.namespace: {MEETING: speaker_added._release_pick(below)}}
    erase_picks = {entry.namespace: {STANDUP: speaker_added._release_pick(erase)}}
    assert await speaker_saga.shard_documents_left(run, below_picks) == 1

    assert await speaker_saga.end_shard_documents(run, below, below_picks) == set()
    assert await speaker_saga.end_shard_documents(run, erase, erase_picks) == set()

    assert await speaker_saga.shard_documents_left(run, below_picks) == 0
    assert await speaker_saga.shard_documents_left(run, erase_picks) == 0
    meeting, standup = doc_address(MEETING), doc_address(STANDUP)
    waits = sorted(
        [(1, run.erasure_id, meeting, below, []), (1, run.erasure_id, standup, erase, [])]
    )
    assert await _waits(entry) == [(*w, 0) for w in waits]
    # Writes go on under the hold.
    await _write(entry, MEETING, [(BEN, DEMO)], revision=3, tags=zoom)
    await _write(entry, STANDUP, [(ANA, LATER), (BEN, DEMO)], revision=2, tags=zoom)

    assert (await _release(entry)).waits == 2

    meetings, standups = await _versions(entry, MEETING), await _versions(entry, STANDUP)
    assert _states(meetings) == ["erased", "erased", "live"]
    assert _states(standups) == ["erased", "erased"]
    assert await _waits(entry) == [(*w, 1) for w in waits]
    await _mask(shards, monkeypatch)
    ended = [(MEETING, v.content_version) for v in meetings[:2]]
    ended += [(STANDUP, v.content_version) for v in standups]
    for uri, version in ended:
        rows = await _version_rows(entry, uri, version)
        assert rows == {**dict.fromkeys(rows, 0), "heads": 1}, (uri, version)
    assert await _named(entry, speaker_key("email", ANA.email)) == []


# -- The reads of documents only a shard holds ----------------------------------------------


async def test_the_preview_lists_what_only_a_shard_holds(shards: Shards) -> None:
    """A namespace whose documents only its content shard holds: the preview lists the
    meeting whose turn map names her with the turn it selects, and records it for the
    confirmation; among the derived rows the notes built from it that quote her; and the
    document added from the identifier search with the line that names her. A meeting that
    does not name her is not listed."""
    entry = await directory_cases.place(unique_org("sp-shard-preview"), "docs", shards.pooled[0])
    await _write(entry, MEETING, [(ANA, SHIP), (BEN, DEMO)], revision=1)
    await _write(entry, STANDUP, [(BEN, DEMO)], revision=1)
    await _write_text(entry, NOTES, f"Planning notes: {SHIP}.", built_from=MEETING)
    await _write_text(entry, CONTACTS, f"Ask {ANA.email} about the export.")

    out = await _preview(entry, added=[CONTACTS])

    [block] = out.namespaces
    [doc] = block.documents
    text, turn_map = _discussion([(ANA, SHIP), (BEN, DEMO)])
    hers = turn_map.turns[0]
    assert (doc.source_uri, doc.revision, doc.deleted, doc.turns) == (MEETING, 1, False, 1)
    assert doc.turn_sha256s == [sm.turn_sha256(ANA.name, sm.turn_body(text, hers))]
    listed = await speaker_items.items_page(
        entry.org, out.preview_id, speaker_items.PREVIEW_DOC, None, 10
    )
    assert [key for _kind, _ns, key, _value in listed] == [MEETING]
    assert [(r.kind, r.key, r.basis) for r in block.derived_rows] == [("document", NOTES, "quotes")]
    [added] = out.added_rows
    assert (added.key, added.label) == (CONTACTS, "erased_whole")
    assert [line.text for line in added.lines] == [f"Ask {ANA.email} about the export."]


async def test_the_receipt_counts_what_the_rewrite_changed_on_a_shard(shards: Shards) -> None:
    """The rewrite records each document it changes on a content shard before its writes,
    and `speaker.purge_versions` counts them from that record as it counts main's: a head
    rewritten without her turn, found past the preview, a deleted document ended whole,
    and the versions ended below a head that stays."""
    entry = await directory_cases.place(unique_org("sp-shard-counts"), "docs", shards.pooled[0])
    await _write(entry, MEETING, [(ANA, SHIP), (BEN, DEMO)], revision=1)
    await _write(entry, STANDUP, [(ANA, LATER), (BEN, DEMO)], revision=1)
    await _write(entry, STANDUP, [(BEN, DEMO)], revision=2)
    await _write(entry, GONE, [(ANA, SHIP)], revision=1)
    await _delete(entry, GONE)
    run = await _run(entry)

    assert await speaker_saga._rewrite_shards(run) == 1

    assert _states(await _versions(entry, GONE)) == ["erased"]
    counts, purged, _line = await speaker_saga._purge_namespace(run, entry.namespace)
    assert purged == 0  # main holds none of them
    assert counts == {
        **dict.fromkeys(counts, 0),
        "documents_rewritten": 1,
        "turns_removed": 1,
        "found_after_preview": 1,
        "deleted_documents_purged": 1,
        "copies_purged": 1,
    }


async def test_the_steps_change_what_only_a_shard_holds_and_the_receipt_counts_it(
    shards: Shards,
) -> None:
    """The erasure of that preview: `speaker.rewrite` rewrites the listed meeting on its
    shard, which the receipt counts once, as rewritten, though main holds no copy of it;
    `speaker.derived` judges the notes on the shard's copies and ends every version there,
    a deleted one's by the version below its head that quotes her; `speaker.added` judges
    the added document by its shard's head and ends it whole."""
    entry = await directory_cases.place(unique_org("sp-shard-steps"), "docs", shards.pooled[0])
    await _write(entry, MEETING, [(ANA, SHIP), (BEN, DEMO)], revision=1)
    await _write_text(entry, NOTES, f"Planning notes: {SHIP}.", built_from=MEETING)
    await _write_text(entry, RETRO, f"Retro notes: {SHIP}.", built_from=MEETING)
    await _write_text(entry, RETRO, "Retro notes: nothing to add.", built_from=MEETING)
    await _delete(entry, RETRO)
    await _write_text(entry, CONTACTS, f"Ask {ANA.email} about the export.")
    out = await _preview(entry, added=[CONTACTS])
    [block] = out.namespaces
    assert sorted(r.key for r in block.derived_rows) == [NOTES, RETRO]
    run = await _run(entry, preview_id=out.preview_id)

    assert await speaker_saga.step_rewrite(run) == 1

    assert _states(await _versions(entry, MEETING)) == ["erased", "live"]
    await speaker_saga.step_purge_versions(run)
    counts = {k: run.counts[k] for k in ("documents_rewritten", "turns_removed")}
    assert counts == {"documents_rewritten": 1, "turns_removed": 1}
    assert (run.counts["already_removed"], run.counts["found_after_preview"]) == (0, 0)

    assert await speaker_derived.step(run) == 2

    assert _states(await _versions(entry, NOTES)) == ["erased"]
    assert _states(await _versions(entry, RETRO)) == ["erased", "erased"]
    assert run.counts["derived_erased_document"] == 2
    assert speaker_derived.SHARD_RESIDUE not in await speaker_derived.residue(run)

    assert await speaker_added.step(run) == 1

    assert _states(await _versions(entry, CONTACTS)) == ["erased"]
    assert run.counts["added_erased_document"] == 1
    assert speaker_added.SHARD_RESIDUE not in await speaker_added.residue(run)


async def test_a_held_document_on_a_shard_counts_as_waiting_until_its_release(
    shards: Shards,
) -> None:
    """A document a hold keeps on a content shard counts in the erasure's `held_skipped`
    and under that hold in its `waiting_on_holds`, and among the hold's waiting erasures, as
    a cell's wait does; a derived document's wait counts apart, in the receipt's derived
    fields. Once the hold is let go the waits are done: the status counts the document
    skipped and waiting on no hold, and the derived one erased."""
    entry = await directory_cases.place(unique_org("sp-shard-status"), "docs", shards.pooled[0])
    zoom = [source_tag("zoom")]
    await _write(entry, MEETING, [(ANA, SHIP), (BEN, DEMO)], revision=1, tags=zoom)
    await _write_text(entry, NOTES, f"Planning notes: {SHIP}.", tags=zoom)
    hold = await _hold(entry)
    # Main's copy too, which the status reads the holds from, as placing a hold writes it.
    await holds_store.write(hold_row(hold))
    run = await _run(entry)
    assert await speaker_saga._rewrite_shards(run) == 0
    picks = {entry.namespace: {NOTES: speaker_derived._through(1)}}
    assert await speaker_saga.end_shard_documents(run, held_scope.DERIVED_ERASE, picks) == set()
    scope = await pg.fetchval(
        "SELECT scope_value FROM loom.erasure_ledger WHERE org = $1 AND id = $2",
        entry.org,
        uuid.UUID(run.erasure_id),
    )
    erasures = [(run.erasure_id, "speaker", scope)]
    waiting = [{"hold_id": "H-1", "namespace": entry.namespace, "documents": 1, "turns": 0}]

    assert await hold_waits.hold_fields(entry.org, erasures) == {
        run.erasure_id: hold_waits.HoldFields(
            held_skipped=1, waiting_on_holds=waiting, holds_partial=False
        )
    }
    assert await legal_holds.waiting_by_hold(entry.org, [hold], None) == {
        (entry.namespace, 1): [WaitingErasure(erasure_id=run.erasure_id, documents=2)]
    }
    [derived] = (await speaker_derived.status_fields(entry.org, {run.erasure_id: {}})).values()
    assert (derived.held_total, derived.erased["document"]) == (1, 0)

    await _suppressed(entry, run)
    assert (await _release(entry)).waits == 2

    assert await hold_waits.hold_fields(entry.org, erasures) == {
        run.erasure_id: hold_waits.HoldFields(held_skipped=1, holds_partial=False)
    }
    assert await legal_holds.waiting_by_hold(entry.org, [hold], None) == {(entry.namespace, 1): []}
    [derived] = (await speaker_derived.status_fields(entry.org, {run.erasure_id: {}})).values()
    assert (derived.held_total, derived.erased["document"]) == (0, 1)


async def test_a_held_document_waited_on_in_main_and_on_a_shard_counts_once(
    shards: Shards,
) -> None:
    """A held document the erasure waits on both in main's rows and on its content shard,
    as a cutover leaves them until its last step, counts once in `held_skipped`, in
    `waiting_on_holds`, among the hold's waiting erasures and in the derived figures. Once
    that step writes main's rows done, the shard's waits count it, still once, and the
    derived document counts as waiting, not erased."""
    entry = await directory_cases.place(unique_org("sp-shard-both"), "docs", shards.pooled[0])
    zoom = [source_tag("zoom")]
    await _write(entry, MEETING, [(ANA, SHIP), (BEN, DEMO)], revision=1, tags=zoom)
    await _write_text(entry, NOTES, f"Planning notes: {SHIP}.", tags=zoom)
    hold = await _hold(entry)
    await holds_store.write(hold_row(hold))
    run = await _run(entry)
    assert await speaker_saga._rewrite_shards(run) == 0
    picks = {entry.namespace: {NOTES: speaker_derived._through(1)}}
    assert await speaker_saga.end_shard_documents(run, held_scope.DERIVED_ERASE, picks) == set()
    # Main's waits of the same documents, as the steps wrote them on main's tables.
    for uri, scope_type in ((MEETING, held_scope.SPEAKER_WAIT), (NOTES, held_scope.DERIVED_ERASE)):
        await hold_waits.record_waits(
            entry.org,
            entry.namespace,
            run.erasure_id,
            scope_type,
            {uri: (1,)},
            reference="T-1",
            source_names={uri: "zoom"},
        )
    scope = await pg.fetchval(
        "SELECT scope_value FROM loom.erasure_ledger WHERE org = $1 AND id = $2",
        entry.org,
        uuid.UUID(run.erasure_id),
    )
    erasures = [(run.erasure_id, "speaker", scope)]

    async def counted() -> tuple[Any, ...]:
        fields = (await hold_waits.hold_fields(entry.org, erasures))[run.erasure_id]
        by_hold = await legal_holds.waiting_by_hold(entry.org, [hold], None)
        assert by_hold is not None
        [derived] = (await speaker_derived.status_fields(entry.org, {run.erasure_id: {}})).values()
        return (
            fields.held_skipped,
            [(w["hold_id"], w["documents"]) for w in fields.waiting_on_holds],
            [(w.erasure_id, w.documents) for w in by_hold[(entry.namespace, 1)]],
            (derived.held_total, derived.erased["document"]),
        )

    once = (1, [("H-1", 1)], [(run.erasure_id, 2)], (1, 0))
    assert await counted() == once

    await content_cutover_run._settle_waits(entry)

    assert await counted() == once


async def test_a_held_added_document_only_a_shard_holds_is_listed_held_and_its_release_counted(
    shards: Shards,
) -> None:
    """A document the identifier search added that a hold keeps on its content shard, which
    main holds no copy of, is listed held by the preview, recorded held by `speaker.added`
    with a wait on its shard, and counted in the receipt as released and erased once that
    wait's release runs, not before."""
    entry = await directory_cases.place(unique_org("sp-shard-added-held"), "docs", shards.pooled[0])
    await _write_text(
        entry, CONTACTS, f"Ask {ANA.email} about the export.", tags=[source_tag("zoom")]
    )
    hold = await _hold(entry)
    await holds_store.write(hold_row(hold))
    out = await _preview(entry, added=[CONTACTS])
    [added] = out.added_rows
    assert (added.key, added.held) == (CONTACTS, True)
    run = await _run(entry, preview_id=out.preview_id)

    await speaker_added.step(run)

    assert _states(await _versions(entry, CONTACTS)) == ["live"]
    held = [(entry.namespace, CONTACTS)]
    assert await speaker_added._released(entry.org, run.erasure_id, held) == set()
    assert await speaker_added._released_erased(entry.org, run.erasure_id) == 0

    await _suppressed(entry, run)
    assert (await _release(entry)).waits == 1

    assert _states(await _versions(entry, CONTACTS)) == ["erased"]
    assert await speaker_added._released(entry.org, run.erasure_id, held) == set(held)
    assert await speaker_added._released_erased(entry.org, run.erasure_id) == 1
