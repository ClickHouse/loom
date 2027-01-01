"""The fields every decision row carries on every read (`server.memory.app.decision_trust`):
its origin, its outcome quote with the turn it was said in, and whether its source is gone.
One read round per page; a document in a namespace the caller may not read serves the
decision's own copy of the words and no link. A page that serves a `high` row without its
value serves none of the decision's people or check flags."""

from __future__ import annotations

import asyncio
import json
import re
from dataclasses import replace
from datetime import UTC, date, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, get_args

import pytest

from server.core import label_scope
from server.core.ifc import copied_class
from server.core.naming import shadow_of
from server.identity.api.models_worklist import WorklistItem
from server.knowledge.app import discussion_reads
from server.knowledge.app.discussion_reads import ItemFacts
from server.knowledge.app.document_state import HeadFacts
from server.memory.api import models_trust
from server.memory.api.models_conflicts import _ConflictRow
from server.memory.api.models_crud import MemoryGetOutput, _MemoryListEntry
from server.memory.api.models_graph import _MemoryRelatedHit
from server.memory.api.models_inspect import InspectRow
from server.memory.api.models_temporal import _MemoryTimelineEntry
from server.memory.app import decision_trust
from server.memory.app.decision_trust import (
    TrustFields,
    apply_head_trust,
    apply_page_trust,
    apply_trust,
    trust_fields,
    unread_row_origins,
)
from server.memory.domain import lineage
from server.memory.domain.lineage import EXTRACTOR_AGENT, LineageEdge, Quote
from server.memory.domain.provenance import SOURCE_CLASSES, fenced_class
from server.memory.store import decision_reviews
from server.memory.store.decision_proposals import Proposal
from server.memory.store.reads import LiveHead
from server.observability import degradations
from tests.unit.clock_fake import ManualClock, idle_time

ORG, NS, OTHER = "acme", "team", "board"
SAID = datetime(2026, 11, 3, 14, 12, tzinfo=UTC)
SECTION = "Weekly/10:00–15:00: Let us"
QUOTE = Quote(
    text="We ship the beta on Friday.",
    turn_id=4,
    speaker="Ben",
    offset_start_ms=754_000,
    offset_end_ms=760_000,
    said_at=SAID,
    permalink="",
    recording_file=1,
)
LATER = Quote(
    text="We ship the beta on Friday.",
    turn_id=9,
    speaker="Ben",
    offset_start_ms=5_000,
    offset_end_ms=9_000,
    said_at=datetime(2026, 11, 3, 14, 20, 5, tzinfo=UTC),
    permalink="",
    recording_file=2,
)
UNLOCATED = Quote(
    text="We ship the beta on Friday.",
    turn_id=None,
    speaker="",
    offset_start_ms=None,
    offset_end_ms=None,
    said_at=None,
    permalink="",
)


def _row(
    key: str = "beta-date",
    *,
    agent: str = EXTRACTOR_AGENT,
    memory_type: str = "decision",
    ns: str = NS,
    cite: str | None = "knowledge:team/zoom://m#Weekly",
) -> dict[str, Any]:
    return {
        "memory_id": f"id-{key}",
        "namespace": ns,
        "agent": agent,
        "user_id": "-",
        "session_id": "-",
        "memory_key": key,
        "memory_type": memory_type,
        "source_resource_id": cite,
        "sensitivity": "",
    }


# The head columns a decision's confirmation is folded from and its sensitivity, as a head
# read answers them.
_HEAD_COLUMNS: dict[str, Any] = {
    "sensitivity": "",
    "content_sha256": "c" * 64,
    "actor": "agent:writer",
    "status": "active",
    "pinned": False,
    "verified_by": "",
    "verified_sha256": "",
    "verified_at": None,
    "confirmed_at": None,
}


def _edge(
    row: dict[str, Any],
    *,
    origin: str = "meeting",
    state: str = "live",
    cause: str = "",
    quotes: tuple[Quote, ...] = (QUOTE,),
    doc_ns: str = NS,
    uri: str = "zoom://m",
    memory_id: str | None = None,
    check_flags: tuple[lineage.CheckFlag, ...] = (),
) -> LineageEdge:
    return LineageEdge(
        org=ORG,
        key=_key(row),
        doc_namespace=doc_ns,
        source_uri=uri,
        memory_id=memory_id or row["memory_id"],
        section=SECTION,
        doc_revision=2,
        origin=origin,
        item_type="meeting_transcript" if origin == "meeting" else "slack_thread",
        item_time=None,
        quotes=quotes,
        outcome_quote_sha256="",
        check_flags=check_flags,
        state=state,
        cause=cause,
        kept_by="pinned" if state == "kept" else "",
        pass_id="p",
    )


def _key(row: dict[str, Any]) -> tuple[str, str, str, str, str]:
    return (row["namespace"], row["agent"], row["user_id"], row["session_id"], row["memory_key"])


def _facts(uri: str = "zoom://m", *, files: int = 1) -> ItemFacts:
    return ItemFacts(
        source_uri=uri,
        revision=2,
        title="Weekly planning",
        topic="Weekly",
        item_time=None,
        source_name="zoom",
        source_link="https://drive.google.com/file/d/x",
        recording_link="https://zoom.us/rec/share/x",
        participant_emails=frozenset(),
        recording_files=files,
    )


def _head(metadata: dict[str, Any], *, deleted: bool = False) -> HeadFacts:
    return HeadFacts(
        version=1,
        deleted=deleted,
        superseded_at=None,
        user_id="-",
        doc_id="d",
        revision=2,
        metadata=metadata,
        tags=(),
    )


@pytest.fixture
def reads(monkeypatch):
    """The page's reads, scripted: edges by key, item facts by address, the viewer check
    and the document heads the fallback reads, each call counted, the keys whose
    versions are being stated again, and the live heads a row that waits for its shared
    row is told by, which decide whether it takes the lineage and active record stored
    under the namespace's key (`shared`: identity key -> the `LiveHead` served there)."""
    state = SimpleNamespace(
        edges={},
        facts={},
        facts_error=None,
        edge_error=None,
        readable=True,
        edge_calls=0,
        facts_calls=[],
        scope_calls=[],
        heads={},
        head_calls=0,
        records={},
        record_calls=[],
        head_rows={},
        proposals={},
        proposal_calls=[],
        proposal_error=None,
        active=[],
        pending={},
        rederiving={},
        rederiving_calls=0,
        shared={},
        shared_calls=[],
        pending_calls=[],
    )

    async def edges_of_decisions(org, keys):
        state.edge_calls += 1
        if state.edge_error:
            raise state.edge_error
        return {k: state.edges[k] for k in keys if k in state.edges}

    async def item_facts(org, ns, uris):
        state.facts_calls.append((ns, sorted(uris)))
        if state.facts_error:
            raise state.facts_error
        return {u: f for (n, u), f in state.facts.items() if n == ns and u in uris}

    async def row_reach(org, ns, role):
        state.scope_calls.append(ns)
        return state.readable

    async def head_facts(org, ns, keys):
        state.head_calls += 1
        return {k: v for k, v in state.heads.items() if k in set(keys)}

    monkeypatch.setattr(decision_trust.decision_sources, "edges_of_decisions", edges_of_decisions)
    monkeypatch.setattr(decision_trust.discussion_reads, "item_facts", item_facts)
    monkeypatch.setattr(decision_trust, "row_reach", row_reach)

    async def records_of(org, pairs, **kw):
        state.record_calls.append(sorted(pairs))
        return decision_reviews.RecordsRead(
            {m: list(state.records[m]) for _ns, m in pairs if m in state.records}, frozenset()
        )

    async def guidance_heads(keys):
        return {k: state.head_rows[k] for k in keys if k in state.head_rows}

    async def active_decision_records(org, ns, keys):
        # Kept under NS alone, as a decision's records are kept under its namespace
        # whichever name holds its row: a read under another name finds none.
        return [r for r in state.active if ns == NS and r.memory_key in keys]

    async def ids_of(org, ns, keys):
        state.proposal_calls.append((ns, sorted(keys)))
        if state.proposal_error:
            raise state.proposal_error
        return {
            key: frozenset(ids)
            for key, ids in state.proposals.items()
            if key[0] == ns and key[4] in keys
        }

    async def pending_of(org, ns, keys):
        state.pending_calls.append((ns, sorted(keys)))
        # Each proposal under the namespace its key names: a read under another finds none.
        found = {k: [p for p in v if p.key[0] == ns] for k, v in state.pending.items() if k in keys}
        return {k: held for k, held in found.items() if held}

    async def pending_rederivations(org, keys, **kw):
        state.rederiving_calls += 1
        return {k: set(v) for k, v in state.rederiving.items() if k in keys}

    async def served_live_heads(keys):
        state.shared_calls.append(list(keys))
        return {k: state.shared[k] for k in keys if k in state.shared}

    monkeypatch.setattr(discussion_reads.document_state, "head_facts", head_facts)
    monkeypatch.setattr(decision_trust.decision_reviews, "records_of", records_of)
    monkeypatch.setattr(decision_trust, "guidance_heads", guidance_heads)
    # The active decision records, which `active` scripts under NS: by default none.
    monkeypatch.setattr(decision_trust, "active_decision_records", active_decision_records)
    # The ids of each key's stored proposals, which `proposals` scripts by key.
    monkeypatch.setattr(decision_trust.decision_proposals, "ids_of", ids_of)
    # The pending proposals the review actions show, which `pending` scripts by memory key.
    monkeypatch.setattr(decision_trust.decision_proposals, "pending_of", pending_of)
    monkeypatch.setattr(decision_trust.decision_rederivations, "pending_of", pending_rederivations)
    monkeypatch.setattr(decision_trust, "served_live_heads", served_live_heads)
    return state


def _with_edge(reads: Any, row: dict[str, Any], *edges: LineageEdge) -> None:
    reads.edges[_key(row)] = list(edges)


async def _one(row: dict[str, Any], **kw: Any) -> TrustFields:
    return (await trust_fields(ORG, [row], **kw))[row["memory_id"]]


@pytest.mark.asyncio
async def test_the_pending_rederivations_are_read_only_for_a_field_that_needs_them(reads):
    row = _row()
    _with_edge(reads, row, _edge(row))
    reads.rederiving[_key(row)] = {"v2"}
    t = await _one(row, want=frozenset({"origin"}))
    assert (t.origin, t.rederiving, reads.rederiving_calls) == ("meeting", False, 0)
    t = await _one(row, want=frozenset({"rederiving"}))
    assert (t.rederiving, reads.rederiving_calls) == (True, 1)


@pytest.mark.asyncio
async def test_a_meeting_edge_serves_its_outcome_quote(reads):
    row = _row()
    _with_edge(reads, row, _edge(row))
    reads.facts[(NS, "zoom://m")] = _facts()
    t = await _one(row, with_links=True)
    assert t.origin == "meeting"
    assert t.check_flags == []
    assert t.quote is not None
    assert (t.quote.text, t.quote.speaker, t.quote.turn_id) == (QUOTE.text, "Ben", 4)
    assert t.quote.offset_text == "12:34 into the recording"
    assert t.quote.time_precision == "turn"
    assert (t.quote.link, t.quote.link_kind) == ("https://zoom.us/rec/share/x", "recording")
    assert t.quote.recording_files == 1
    assert reads.shared_calls == [], "a call with no kept version reads no shared row"
    assert t.source_gone is False


@pytest.mark.asyncio
async def test_a_recording_whose_link_is_not_kept_links_its_transcript(reads):
    row = _row()
    _with_edge(reads, row, _edge(row))
    reads.facts[(NS, "zoom://m")] = replace(_facts(), recording_link="")
    t = await _one(row, with_links=True)
    assert t.quote is not None
    assert (t.quote.link, t.quote.link_kind) == ("https://drive.google.com/file/d/x", "transcript")


@pytest.mark.asyncio
async def test_a_later_recording_file_is_named_with_the_count(reads):
    row = _row()
    _with_edge(reads, row, _edge(row, quotes=(LATER,)))
    reads.facts[(NS, "zoom://m")] = _facts(files=2)
    t = await _one(row, with_links=True)
    assert t.quote is not None
    assert (t.quote.recording_file, t.quote.recording_files) == (2, 2)
    assert t.quote.offset_text == "0:05 into recording 2 of 2"


@pytest.mark.asyncio
@pytest.mark.parametrize("without", ["no_links", "failed_read", "no_live_head", "foreign"])
async def test_without_item_facts_a_later_file_still_names_its_number(reads, without):
    doc_ns = OTHER if without == "foreign" else NS
    row = _row(cite=f"knowledge:{doc_ns}/zoom://m#Weekly")
    _with_edge(reads, row, _edge(row, quotes=(LATER,), doc_ns=doc_ns))
    if without != "no_live_head":
        reads.facts[(doc_ns, "zoom://m")] = _facts(files=2)
    if without == "failed_read":
        reads.facts_error = RuntimeError("down")
    if without == "foreign":
        reads.readable = False
    with degradations.scoped() as noted:
        t = await _one(row, with_links=without != "no_links")
    assert t.quote is not None
    assert (t.quote.recording_file, t.quote.recording_files) == (2, 0)
    assert t.quote.offset_text == "0:05 into recording 2"
    if without == "failed_read":
        assert any("decision_trust: item_facts_unread" in n for n in noted)


@pytest.mark.asyncio
@pytest.mark.parametrize(("files", "window"), [(2, ""), (1, "10:00–15:00"), (None, "")])
async def test_an_unlocated_quote_names_its_section_in_one_file_only(reads, files, window):
    row = _row()
    _with_edge(reads, row, _edge(row, quotes=(UNLOCATED,)))
    if files is not None:
        reads.facts[(NS, "zoom://m")] = _facts(files=files)
    t = await _one(row, with_links=True)
    assert t.quote is not None
    assert t.quote.time_precision == "section"
    assert t.quote.section_window == window
    assert t.quote.offset_text == ""


@pytest.mark.asyncio
async def test_a_meeting_link_needs_the_item_facts(reads):
    row = _row()
    _with_edge(reads, row, _edge(row))
    reads.facts[(NS, "zoom://m")] = _facts()
    assert (await _one(row)).quote.link == ""  # type: ignore[union-attr]
    assert (await _one(row, with_links=True)).quote.link == "https://zoom.us/rec/share/x"  # type: ignore[union-attr]


@pytest.mark.asyncio
async def test_a_chat_quote_links_its_message_with_no_facts_read(reads):
    row = _row(cite="knowledge:team/slack://t#Thread")
    chat = Quote(
        text="Ship it Friday.",
        turn_id=2,
        speaker="Ana",
        offset_start_ms=None,
        offset_end_ms=None,
        said_at=SAID,
        permalink="https://acme.slack.com/archives/C1/p2",
    )
    _with_edge(reads, row, _edge(row, origin="chat", quotes=(chat,), uri="slack://t"))
    t = await _one(row)
    assert t.origin == "chat"
    assert t.quote is not None
    assert t.quote.link == t.quote.permalink == "https://acme.slack.com/archives/C1/p2"
    assert t.quote.link_kind == "chat"
    assert (t.quote.offset_text, t.quote.time_precision) == ("", "turn")
    assert reads.facts_calls == []


@pytest.mark.asyncio
async def test_an_edgeless_row_reads_its_origin_from_the_cited_head(reads):
    row = _row(cite="knowledge:team/zoom://m#Weekly")
    reads.heads["zoom://m"] = _head({"ingested_format": "transcript"}, deleted=True)
    t = await _one(row)
    assert (t.origin, t.quote, t.source_gone) == ("meeting", None, False)


@pytest.mark.asyncio
async def test_a_citation_with_a_hash_picks_the_head_that_answers(reads):
    row = _row(cite="knowledge:team/doc#v2#Intro")
    reads.heads["doc#v2"] = _head({"source_kind": "slack"})
    assert (await _one(row)).origin == "chat"
    reads.heads = {"doc": _head({"ingested_format": "markdown"})}
    assert (await _one(row)).origin == "document"


@pytest.mark.asyncio
async def test_a_recorded_decision_reads_nothing_and_other_rows_are_absent(reads):
    recorded = _row("by-agent", agent="claude-code")
    fact = _row("a-fact", memory_type="fact")
    got = await trust_fields(ORG, [recorded, fact])
    assert got == {recorded["memory_id"]: TrustFields(origin="recorded")}
    assert reads.edge_calls == 0  # no extractor row: no read round
    assert reads.head_calls == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("state", "cause", "gone"),
    [("kept", "deleted", True), ("live", "", False), ("refused", "", False)],
)
async def test_source_gone_is_a_kept_edge_with_a_removal_cause(reads, state, cause, gone):
    row = _row()
    _with_edge(reads, row, _edge(row, state=state, cause=cause))
    assert (await _one(row)).source_gone is gone


@pytest.mark.asyncio
async def test_no_edge_is_no_source_gone(reads):
    row = _row(cite="knowledge:team/zoom://m#Weekly")
    reads.heads["zoom://m"] = _head({"ingested_format": "transcript"})
    assert (await _one(row)).source_gone is False


@pytest.mark.asyncio
async def test_the_live_edge_speaks_before_a_kept_one(reads):
    row = _row()
    kept = _edge(row, state="kept", cause="deleted", origin="chat", uri="slack://t")
    _with_edge(reads, row, kept, _edge(row))
    t = await _one(row)
    assert (t.origin, t.source_gone) == ("meeting", False)


@pytest.mark.asyncio
async def test_another_rows_edge_does_not_speak_for_this_one(reads):
    row = _row(cite="knowledge:team/doc.md#Intro")
    _with_edge(reads, row, _edge(row, memory_id="id-older-copy"))
    reads.heads["doc.md"] = _head({"ingested_format": "markdown"})
    t = await _one(row)
    assert (t.origin, t.quote) == ("document", None)


@pytest.mark.asyncio
async def test_a_failed_edge_read_falls_back_and_says_so(reads):
    row = _row(cite="knowledge:team/zoom://m#Weekly")
    reads.edge_error = RuntimeError("down")
    reads.heads["zoom://m"] = _head({"ingested_format": "transcript"})
    with degradations.scoped() as noted:
        t = await _one(row)
    assert t.origin == "meeting"
    assert any("decision_trust: edges_unread" in n for n in noted)


@pytest.mark.asyncio
async def test_under_a_timeout_an_edgeless_row_is_left_out(reads):
    row = _row(cite="knowledge:team/zoom://m#Weekly")
    reads.heads["zoom://m"] = _head({"ingested_format": "transcript"})
    assert await trust_fields(ORG, [row], timeout_s=1.0) == {}
    assert reads.head_calls == 0


@pytest.mark.asyncio
async def test_a_row_whose_citation_was_not_read_is_left_out(reads):
    row = _row()
    del row["source_resource_id"]
    assert await trust_fields(ORG, [row]) == {}


@pytest.mark.asyncio
async def test_one_statement_for_a_page_with_every_row_on_an_edge(reads):
    rows = [_row("a"), _row("b")]
    for r in rows:
        _with_edge(reads, r, _edge(r))
    got = await trust_fields(ORG, rows)
    assert set(got) == {"id-a", "id-b"}
    assert (reads.edge_calls, reads.facts_calls, reads.head_calls) == (1, [], 0)
    assert reads.scope_calls == []  # the cited namespace is the page's own


@pytest.mark.asyncio
async def test_a_read_that_wants_no_trust_field_reads_nothing(reads):
    row = _row()
    assert await trust_fields(ORG, [row], want=frozenset({"value"})) == {}
    assert reads.edge_calls == 0


def _list_entry(key: str) -> _MemoryListEntry:
    return _MemoryListEntry(
        memory_key=key, memory_type="decision", confidence=1.0, version=1, created_at=SAID
    )


def test_apply_trust_sets_only_the_fields_a_model_declares():
    entry = _list_entry("beta-date")
    t = TrustFields(origin="meeting", quote=None, source_gone=True)
    apply_trust(entry, t)
    assert entry.origin == "meeting"
    assert entry.check_flags == []
    dumped = entry.model_dump(mode="json")
    assert "quote" not in dumped and "source_gone" not in dumped


def test_a_row_that_is_no_decision_leaves_the_fields_out():
    entry = _list_entry("a-fact")
    apply_trust(entry, None)
    dumped = entry.model_dump(mode="json")
    assert "origin" not in dumped and "check_flags" not in dumped


@pytest.mark.asyncio
async def test_related_and_timeline_decisions_carry_their_origin(reads, monkeypatch):
    mined, recorded = _row("beta-date"), _row("by-agent", agent="claude-code")
    _with_edge(reads, mined, _edge(mined))

    asked: list[Any] = []

    async def guidance_heads(keys):
        asked.extend(keys)
        return {
            (ORG, *_key(r)): {
                "memory_id": r["memory_id"],
                "source_resource_id": r["source_resource_id"],
                **_HEAD_COLUMNS,
            }
            for r in (mined, recorded)
        }

    monkeypatch.setattr(decision_trust, "guidance_heads", guidance_heads)
    related = [
        _MemoryRelatedHit(
            memory_key=r["memory_key"],
            memory_type="decision",
            content_excerpt="x",
            overlap_count=1,
            shared_entities=["beta"],
        )
        for r in (mined, recorded)
    ]
    no_ids = [
        {k: v for k, v in r.items() if k not in ("memory_id", "source_resource_id")}
        for r in (mined, recorded)
    ]
    await apply_head_trust(ORG, list(zip(related, no_ids, strict=True)))
    assert [h.origin for h in related] == ["meeting", "recorded"]
    # A recorded decision's head is read too, for its confirmation: one read of both.
    assert asked == [(ORG, *_key(mined)), (ORG, *_key(recorded))]
    assert [h.confirmation.state for h in related] == ["unconfirmed", "unconfirmed"]
    timeline = [
        _MemoryTimelineEntry(
            memory_key=r["memory_key"],
            memory_type="decision",
            content_excerpt="x",
            created_at=SAID,
            namespace=NS,
        )
        for r in (mined, recorded)
    ]
    await apply_head_trust(ORG, list(zip(timeline, no_ids, strict=True)))
    assert [e.origin for e in timeline] == ["meeting", "recorded"]
    fact = _MemoryTimelineEntry(
        memory_key="f", memory_type="semantic", content_excerpt="x", created_at=SAID
    )
    await apply_head_trust(ORG, [(fact, {**no_ids[0], "memory_type": "semantic"})])
    assert "origin" not in fact.model_dump(mode="json")


# A decision in one namespace citing a meeting document in another: its facts and links
# are served only to a caller who may read that namespace.


def _foreign(reads: Any) -> dict[str, Any]:
    row = _row(cite=f"knowledge:{OTHER}/zoom://m#Weekly")
    _with_edge(reads, row, _edge(row, doc_ns=OTHER))
    reads.facts[(OTHER, "zoom://m")] = _facts()
    return row


@pytest.mark.asyncio
async def test_an_unreadable_document_namespace_serves_the_words_and_no_link(reads):
    row = _foreign(reads)
    reads.readable = False
    t = await _one(row, with_links=True)
    assert t.quote is not None
    assert (t.quote.text, t.quote.speaker, t.quote.said_at) == (QUOTE.text, "Ben", SAID)
    assert (t.quote.link, t.quote.permalink, t.quote.recording_files) == ("", "", 0)
    assert t.quote.link_kind == ""
    assert reads.scope_calls == [OTHER]
    assert reads.facts_calls == []  # no fact of a namespace the caller may not read


@pytest.mark.asyncio
async def test_a_readable_document_namespace_serves_its_link(reads):
    row = _foreign(reads)
    t = await _one(row, with_links=True)
    assert t.quote is not None
    assert t.quote.link == "https://zoom.us/rec/share/x"
    assert reads.scope_calls == [OTHER]


@pytest.mark.asyncio
async def test_an_unverifiable_check_reads_as_a_refusal_named_in_degraded(reads):
    row = _foreign(reads)
    reads.readable = None
    with degradations.scoped() as noted:
        t = await _one(row, with_links=True)
    assert t.quote is not None
    assert t.quote.link == ""
    assert reads.facts_calls == []
    assert any("identity: decision_source_unverified" in n for n in noted)


@pytest.mark.asyncio
async def test_a_chat_permalink_of_an_unreadable_namespace_is_withheld(reads):
    row = _row(cite=f"knowledge:{OTHER}/slack://t#Thread")
    chat = Quote(
        text="Ship it Friday.",
        turn_id=2,
        speaker="Ana",
        offset_start_ms=None,
        offset_end_ms=None,
        said_at=SAID,
        permalink="https://acme.slack.com/archives/C1/p2",
    )
    _with_edge(reads, row, _edge(row, origin="chat", quotes=(chat,), doc_ns=OTHER, uri="slack://t"))
    reads.readable = False
    t = await _one(row)
    assert t.quote is not None
    assert (t.quote.text, t.quote.link, t.quote.permalink) == ("Ship it Friday.", "", "")


@pytest.mark.asyncio
async def test_a_page_that_serves_no_quote_reads_no_cited_document(reads):
    """A list entry declares `origin` and `check_flags` alone: no viewer check, no item
    fact, and so no unverifiable grant named in `degraded`."""
    row = _foreign(reads)
    reads.readable = None
    entry = _list_entry(row["memory_key"])
    with degradations.scoped() as noted:
        await apply_page_trust(ORG, [(entry, row)])
    assert entry.origin == "meeting"
    assert (reads.scope_calls, reads.facts_calls) == ([], [])
    assert not any("decision_source_unverified" in n for n in noted)


@pytest.mark.asyncio
async def test_a_kept_version_and_the_shared_one_on_one_page_each_take_their_own_fields(
    monkeypatch: pytest.MonkeyPatch,
):
    """A page that serves the shared decision in `team` and a person's kept version of it
    in the derived shadow, with one id, beside another decision: the trust read answers
    by id, so the page is read in two calls, each holding one stored row of the id, within
    one time bound, and each entry takes the fields of the row it was served. Fails when
    the page is read in one call, where one row's fields serve both."""
    calls: list[tuple[list[tuple[str, str]], float | None]] = []

    async def trust_fields(org: str, rows: Any, *, timeout_s: float | None = None, **_: Any):
        calls.append(([(r["namespace"], r["memory_id"]) for r in rows], timeout_s))
        return {
            r["memory_id"]: TrustFields(origin="meeting" if r["namespace"] == NS else "chat")
            for r in rows
        }

    monkeypatch.setattr(decision_trust, "trust_fields", trust_fields)
    shared = {"namespace": NS, "memory_id": "id-1", "memory_type": "decision"}
    kept = {**shared, "namespace": shadow_of(NS)}
    other = {**shared, "memory_id": "id-2"}
    entries = [_list_entry(k) for k in ("shared", "kept", "other", "shared-again")]
    rows = [shared, kept, other, shared]
    await apply_page_trust(ORG, list(zip(entries, rows, strict=True)), timeout_s=1.0)
    assert [e.origin for e in entries] == ["meeting", "chat", "meeting", "meeting"]
    assert [c[0] for c in calls] == [
        [(NS, "id-1"), (NS, "id-2"), (NS, "id-1")],
        [(shadow_of(NS), "id-1")],
    ]
    assert all(t is not None and t <= 1.0 for _, t in calls)


@pytest.mark.asyncio
@pytest.mark.parametrize("copy_first", [False, True], ids=["original_first", "copy_first"])
async def test_a_copy_under_another_writer_and_its_original_on_one_page_each_take_their_own_fields(
    reads, records, copy_first: bool
):
    """A namespace restored into itself under another agent holds each decision's id at a
    second writer: the extractor's mined decision speaks from its meeting with its own
    record's owner, and the copy, another agent's row, reads as recorded with its own
    record's owner. A page that lists both serves each row what a page of that row alone
    serves, whichever comes first. Fails when the page is read in one call, where the trust
    read answers by id and one row's origin or record serves both."""
    original = _row()
    copy = {**original, "agent": "agent:restorer"}
    _with_edge(reads, original, _edge(original))
    records.by_ns = {
        NS: [
            _people_record(original, owner="Ana Ruiz", owner_basis="stated"),
            _people_record(copy, owner="Bo Chen", owner_basis="stated"),
        ]
    }

    async def page(rows: list[dict[str, Any]]) -> list[tuple[str | None, Any]]:
        entries = [_list_entry(r["memory_key"]) for r in rows]
        await apply_page_trust(ORG, list(zip(entries, rows, strict=True)))
        return [(e.origin, e.model_dump(mode="json").get("owner")) for e in entries]

    alone = {r["agent"]: (await page([r]))[0] for r in (original, copy)}
    assert alone == {
        EXTRACTOR_AGENT: ("meeting", "Ana Ruiz"),
        "agent:restorer": ("recorded", "Bo Chen"),
    }
    rows = [copy, original] if copy_first else [original, copy]
    assert await page(rows) == [alone[r["agent"]] for r in rows]


def _classed(*namespaces: str) -> list[Any]:
    from server.core.field_classes import Declaration

    return [Declaration(ns, "customer", "customer_id", "facet:plans/customer") for ns in namespaces]


@pytest.mark.asyncio
async def test_a_cited_documents_title_and_topic_mask_the_values_of_a_class_the_request_does_not_read(
    reads, monkeypatch
):
    """The title and the topic of the document a mined decision cites are masked under
    that document, counted under the surface `search`: the trust fields' `source_title`
    and a search hit's `quote.source_title` read the masked title. The participants'
    addresses, matched and never served, stay as read. The facts of a namespace the
    caller does not read, read for their participants alone, are left as read with no
    values read. A request that reads the class is answered the stored title, with no
    values read."""
    from server.core.field_classes import EVERY
    from server.memory.app.loom_search import fanout
    from tests.unit._field_class_world import classed_world

    classed = classed_world(monkeypatch, _classed(NS, OTHER))
    classed.value("zoom://m", "ACME-7", ns=NS)
    classed.value("zoom://m", "ACME-7", ns=OTHER)
    emails = frozenset({"acme-7@example.com"})
    stored = replace(
        _facts(), title="Call with ACME-7", topic="ACME-7 renewal", participant_emails=emails
    )
    row = _row()
    _with_edge(reads, row, _edge(row))
    reads.facts[(NS, "zoom://m")] = reads.facts[(OTHER, "zoom://m")] = stored

    t = await _one(row, with_links=True)
    assert (t.source_title, t.quote_source) == ("Call with masked", (NS, "zoom://m"))
    hit = fanout.decision_quote(t)
    assert hit is not None and hit.source_title == "Call with masked"
    assert classed.counted == [("customer_id", "search", 2)]
    assert [items for items, _, _ in classed.reads] == [[(NS, "zoom://m")]]

    cited = {NS: {"zoom://m"}, OTHER: {"zoom://m"}}
    reads.readable = False
    docs = await decision_trust.cited_documents(ORG, cited, {NS}, with_facts=True, for_emails=True)
    assert docs.readable == {NS}
    assert docs.facts[(NS, "zoom://m")] == replace(
        stored, title="Call with masked", topic="masked renewal"
    )
    assert docs.facts[(OTHER, "zoom://m")] == stored
    assert [items for items, _, _ in classed.reads] == [[(NS, "zoom://m")]] * 2

    classed.held[NS] = EVERY
    whole = await _one(row, with_links=True)
    assert whole.source_title == "Call with ACME-7"
    assert replace(whole, source_title="") == replace(t, source_title="")
    assert len(classed.reads) == len(classed.counted) == 2


@pytest.mark.asyncio
async def test_cited_documents_whose_classes_cannot_be_read_are_withheld(reads, monkeypatch):
    """Declarations that cannot be read withhold the facts of the cited document, as a
    facts read that fails does: the quote is served with its words and no title, address
    or link, a search hit names no quote source, and `degraded` names
    `decision_trust: item_facts_unread` with the reason `field_classes_unavailable`."""
    from server.knowledge.app import field_masking
    from server.memory.app.loom_search import fanout

    async def unread(org: str) -> Any:
        raise field_masking.FieldClassesUnavailable()

    monkeypatch.setattr(field_masking, "org_classes", unread)
    row = _row()
    _with_edge(reads, row, _edge(row))
    reads.facts[(NS, "zoom://m")] = replace(_facts(), title="Call with ACME-7")
    with degradations.scoped() as noted:
        t = await _one(row, with_links=True)
    assert t.quote is not None and (t.quote.text, t.quote.link) == (QUOTE.text, "")
    assert (t.source_title, t.quote_source) == ("", None)
    assert fanout.decision_quote(t) is None
    assert "decision_trust: item_facts_unread (field_classes_unavailable)" in noted


@pytest.mark.asyncio
async def test_a_record_whose_row_is_gone_reads_its_origin_from_its_edges(reads):
    """A decision record whose writer's row is gone: the extractor's key reads the origin
    its edges name (a refused one too), else `document`; never `recorded`. Another
    writer's key is absent."""
    gone, bare, recorded = _row("gone"), _row("bare"), _row("by-agent", agent="claude-code")
    _with_edge(reads, gone, _edge(gone, state="refused", memory_id="id-old"))
    got = await unread_row_origins(
        ORG, {_key(r): f"r-{r['memory_key']}" for r in (gone, bare, recorded)}
    )
    assert got == {
        _key(gone): TrustFields(origin="meeting"),
        _key(bare): TrustFields(origin="document"),
    }
    assert reads.edge_calls == 1


@pytest.mark.asyncio
async def test_a_record_whose_edges_are_unread_reads_document_and_says_so(reads):
    gone = _row("gone")
    reads.edge_error = RuntimeError("down")
    with degradations.scoped() as noted:
        got = await unread_row_origins(ORG, {_key(gone): "r-gone"})
    assert got == {_key(gone): TrustFields(origin="document")}
    assert any("decision_trust: edges_unread" in n for n in noted)


@pytest.mark.asyncio
async def test_a_record_whose_row_is_gone_never_reads_a_proposals_origin(reads):
    """Fails when a pending change a later chat proposed names the decision's origin: its
    edge supports the proposal, which waits for a reviewer."""
    gone = _row("gone")
    stating = replace(_edge(gone, memory_id="id-old"), record_ids=("r-gone",), stance="states")
    proposed = replace(
        _edge(gone, origin="chat", uri="slack://c", memory_id="id-old"),
        record_ids=("p-1",),
        stance="changes",
        said_at=LATER.said_at,
    )
    _with_edge(reads, gone, stating, proposed)
    reads.proposals[_key(gone)] = ["p-1"]
    got = await unread_row_origins(ORG, {_key(gone): "r-gone"})
    assert got == {_key(gone): TrustFields(origin="meeting")}
    assert reads.proposal_calls == [(NS, ["gone"])]


@pytest.mark.asyncio
async def test_no_recorded_key_reads_edges(reads):
    assert await unread_row_origins(ORG, {_key(_row("by-agent", agent="claude-code")): "r"}) == {}
    assert reads.edge_calls == 0


def test_every_origin_an_edge_can_hold_is_served():
    """An origin lineage can write must be one the served enum and the dashboard's words
    hold: an origin added to lineage alone would fail every read that serves its row."""
    words = (Path(__file__).resolve().parents[2] / "frontend/src/lib/decisionWords.ts").read_text()
    start = words.index("export const ORIGIN_WORDS")
    block = words[start : words.index("\n}", start)]
    keys = set(re.findall(r"^  ([a-z]+): \{", block, re.MULTILINE))
    assert set(get_args(models_trust.Origin)) == set(lineage.ORIGINS)
    assert keys == set(lineage.ORIGINS)


# ------------------------------------------------------------------ check flags


def _flag(field: str = "quote", quote_index: int | None = 0, offset_ms: int | None = 5_000):
    return lineage.CheckFlag(
        category="number",
        text="18",
        field=field,
        quote_index=quote_index,
        char_start=0,
        char_end=2,
        offset_ms=offset_ms,
        said_at=None,
        suggestion="",
    )


@pytest.mark.asyncio
async def test_a_quote_flag_names_its_own_quotes_recording_file(reads):
    from server.memory.domain.check_flags import check_lines

    row = _row()
    flag = _flag(quote_index=2)
    _with_edge(reads, row, _edge(row, quotes=(QUOTE, QUOTE, LATER), check_flags=(flag,)))
    reads.facts[(NS, "zoom://m")] = _facts(files=2)
    t = await _one(row, with_links=True)
    (served,) = t.check_flags
    assert (served.recording_file, served.offset_text) == (2, "0:05 into recording 2 of 2")
    assert (served.text, served.quote_index, served.reviewed) == ("18", 2, False)
    assert check_lines(t.check_flags) == ["Check the number 18 at 0:05 into recording 2 of 2"]
    assert decision_trust.facts_of(t).flags_open


@pytest.mark.asyncio
async def test_an_outcome_flag_takes_the_outcome_quotes_file(reads):
    row = _row()
    flag = _flag(field="outcome", quote_index=None)
    _with_edge(reads, row, _edge(row, quotes=(LATER, QUOTE), check_flags=(flag,)))
    reads.facts[(NS, "zoom://m")] = _facts(files=2)
    (served,) = (await _one(row, with_links=True)).check_flags
    assert (served.recording_file, served.offset_text) == (2, "0:05 into recording 2 of 2")


@pytest.mark.asyncio
async def test_without_item_facts_a_flag_still_names_its_file_number(reads):
    row = _row()
    _with_edge(reads, row, _edge(row, quotes=(LATER,), check_flags=(_flag(),)))
    (served,) = (await _one(row)).check_flags
    assert (served.recording_file, served.offset_text) == (2, "0:05 into recording 2")


@pytest.mark.asyncio
async def test_a_flag_whose_quote_has_no_turn_says_no_place(reads):
    from server.memory.domain.check_flags import check_lines

    row = _row()
    flag = _flag(offset_ms=None)
    _with_edge(reads, row, _edge(row, quotes=(UNLOCATED,), check_flags=(flag,)))
    t = await _one(row, with_links=True)
    (served,) = t.check_flags
    assert (served.recording_file, served.offset_text) == (0, "")
    assert check_lines(t.check_flags) == ["Check the number 18"]


@pytest.mark.asyncio
async def test_a_chat_edge_serves_no_flags(reads):
    row = _row()
    _with_edge(reads, row, _edge(row, origin="chat", check_flags=(_flag(),)))
    assert (await _one(row)).check_flags == []


@pytest.mark.asyncio
async def test_a_mined_decision_stored_in_the_shadow_speaks_by_its_namespace_s_edges(reads):
    """A labelled mined decision with no shared row at its key is stored in the derived
    shadow, while the extractor writes its edges and re-derivations under the namespace's
    key (`upstream.RowRef.under_target`). Fails when they are read under the shadow's key,
    which finds none: the row then serves no origin of its own, quote or check flags."""
    row = _row(ns=f"{NS}~derived")
    at_target = {**row, "namespace": NS}
    # The row carries no label entries, so its own head tells it is no kept version.
    reads.shared[(ORG, *_key(row))] = LiveHead(row["memory_id"], ("team#7",))
    _with_edge(reads, at_target, _edge(at_target, check_flags=(_flag(),)))
    reads.rederiving[_key(at_target)] = {"v2"}
    reads.facts[(NS, "zoom://m")] = _facts()
    t = await _one(row, with_links=True)
    assert t.origin == "meeting"
    assert t.quote is not None and t.quote.text == QUOTE.text
    assert [(f.text, f.recording_file) for f in t.check_flags] == [("18", 1)]
    assert t.rederiving


@pytest.mark.asyncio
async def test_a_confirm_at_the_current_content_reviews_every_flag(reads):
    from server.memory.domain.review_state import ReviewRecord

    # Review records are read by a memory id that is a UUID.
    row = {**_row(), **_HEAD_COLUMNS, "memory_id": "0b9c6f3e-5d0a-4c1e-9a43-1f6f2c7d8e90"}
    _with_edge(reads, row, _edge(row, check_flags=(_flag(), _flag(field="outcome"))))
    t = await _one(row, want=frozenset({"check_flags"}))
    assert [f.reviewed for f in t.check_flags] == [False, False]
    # The flags alone are wanted, and their `reviewed` is read from the review records.
    assert reads.record_calls
    reads.records[row["memory_id"]] = [
        ReviewRecord(
            review_id="r1",
            memory_id=row["memory_id"],
            action="confirm",
            via="decision.review",
            actor="human:ana@acme.com",
            at=SAID,
            participant=True,
            sha256_before="",
            sha256_after=_HEAD_COLUMNS["content_sha256"],
            fields=(),
            reason="",
            note="",
        )
    ]
    t = await _one(row, want=frozenset({"check_flags"}))
    assert [f.reviewed for f in t.check_flags] == [True, True]
    assert not decision_trust.facts_of(t).flags_open


def _people_record(row: dict[str, Any], **fields: Any) -> Any:
    """The active record of `row`'s writer, holding `fields`."""

    from server.memory.store.records import DecisionRecord

    return DecisionRecord(
        row["memory_key"],
        json.dumps({"outcome": "ship", **fields}),
        SAID,
        False,
        f"r-{row['memory_key']}",
        (row["agent"], row["user_id"], row["session_id"]),
    )


@pytest.fixture
def records(monkeypatch):
    """The active decision records the people read finds, by namespace; each read's
    namespace and keys kept in `calls`."""
    state = SimpleNamespace(by_ns={}, calls=[], error=None)

    async def active_decision_records(org, namespace, keys, **kw):
        state.calls.append((namespace, list(keys)))
        if state.error:
            raise state.error
        return [r for r in state.by_ns.get(namespace, []) if r.memory_key in keys]

    monkeypatch.setattr(decision_trust, "active_decision_records", active_decision_records)
    return state


@pytest.mark.asyncio
async def test_a_read_that_wants_a_people_field_reads_each_namespace_once(reads, records):
    """Fails when the people fields are read per row rather than once per namespace, or
    taken from another writer's record of the same key."""
    mine = _row("beta-date", agent="claude")
    theirs = {**_row("beta-date", agent="other"), "memory_id": "id-theirs"}
    away = _row("launch", agent="claude", ns=OTHER)
    records.by_ns = {
        NS: [_people_record(mine, owner="Ana Ruiz", owner_basis="stated")],
        OTHER: [_people_record(away, decision_maker="claude")],
    }
    with degradations.scoped():
        found = await trust_fields(ORG, [mine, theirs, away], want=frozenset({"owner"}))
        assert degradations.current() == []
    assert sorted(records.calls) == [(OTHER, ["launch"]), (NS, ["beta-date"])]
    people = found[mine["memory_id"]].people
    assert people is not None and people.owner is not None
    assert (people.owner.name, people.owner_basis) == ("Ana Ruiz", "stated")
    assert found[theirs["memory_id"]].people is None
    maker = found[away["memory_id"]].people
    assert maker is not None and maker.decision_maker_basis == "self"


@pytest.mark.asyncio
async def test_a_read_that_wants_an_address_looks_up_the_page_s_people_once(
    reads, records, monkeypatch
):
    """Fails when the persons' addresses are looked up per row or per namespace, or for a
    read that serves no address field."""

    from server.memory.domain.decision_people import PeopleAddresses

    pages: list[list[Any]] = []

    async def served_addresses(org, people, *, timeout_s):
        pages.append(list(people))
        return [PeopleAddresses(owner=f"entity:person/{i}") for i, _ in enumerate(people)]

    monkeypatch.setattr(decision_trust, "served_addresses", served_addresses)
    mine = _row("beta-date", agent="claude")
    away = _row("launch", agent="claude", ns=OTHER)
    ref = json.dumps({"name": "Ana Ruiz", "keys": ["ka"], "group": ""})
    records.by_ns = {
        NS: [_people_record(mine, owner="Ana Ruiz", owner_ref=ref)],
        OTHER: [_people_record(away, owner="Bob Lee")],
    }
    found = await trust_fields(ORG, [mine, away], want=frozenset({"owner", "owner_address"}))
    (page,) = pages
    assert sorted(p.owner.name for p in page) == ["Ana Ruiz", "Bob Lee"]
    served = {found[r["memory_id"]].people_addresses for r in (mine, away)}
    assert served == {
        PeopleAddresses(owner="entity:person/0"),
        PeopleAddresses(owner="entity:person/1"),
    }
    names = await trust_fields(ORG, [mine], want=frozenset({"owner"}))
    assert len(pages) == 1 and names[mine["memory_id"]].people_addresses is None


@pytest.mark.asyncio
async def test_a_read_of_every_trust_field_reads_the_people_but_no_address(
    reads, records, monkeypatch
):
    """Fails when a page read of every trust field leaves the people out, or pays for the
    persons' address lookup that only a read naming an address field serves."""

    async def served_addresses(org, people, *, timeout_s):
        raise AssertionError("no address field was asked for")

    monkeypatch.setattr(decision_trust, "served_addresses", served_addresses)
    row = _row("beta-date", agent="claude")
    records.by_ns = {NS: [_people_record(row, owner="Ana Ruiz")]}
    people = (await _one(row)).people
    assert people is not None and people.owner is not None and people.owner.name == "Ana Ruiz"
    assert records.calls == [(NS, ["beta-date"])]


@pytest.mark.asyncio
async def test_a_shadow_row_s_records_are_read_under_its_target_s_label_scope(reads, records):
    """A decision stored in the derived shadow is matched to the records read under its
    target's name, whose label scope admits the shadow rows the request may read, as a
    read at stored names is scoped (`label_scope.where_stored`). Fails when the records
    are read under the shadow's own name, whose scope holds none of its label sets and
    admits every record stored there, another person's kept one among them."""
    shadow = f"{NS}~derived"
    row = _row("beta-date", agent="claude", ns=shadow)
    # The row carries no label entries, so its own head tells it is no kept version.
    reads.shared[(ORG, *_key(row))] = LiveHead(row["memory_id"], ("team#7",))
    records.by_ns = {
        NS: [_people_record(row, owner="Ana Ruiz")],
        shadow: [_people_record(row, owner="Mal Hidden")],
    }
    people = (await _one(row, want=frozenset({"owner"}))).people
    assert people is not None and people.owner is not None and people.owner.name == "Ana Ruiz"
    assert records.calls == [(NS, ["beta-date"])]


@pytest.mark.asyncio
async def test_a_failed_people_read_leaves_them_unset_and_says_so(reads, records):
    row = _row("beta-date", agent="claude")
    records.error = ConnectionError("records")
    with degradations.scoped():
        found = await trust_fields(ORG, [row], want=frozenset({"owner", "origin"}))
        notes = degradations.current()
    assert found[row["memory_id"]].people is None and found[row["memory_id"]].origin == "recorded"
    assert notes == ["decision_trust: people_unread (ConnectionError)"]


@pytest.mark.asyncio
async def test_a_decision_read_alone_asks_for_its_people_fields(monkeypatch):
    """Fails when memory.get or memory.get_by_id of a decision leaves the people fields out
    of what it reads, or reads them for `fields` that name none."""
    from server.memory.store import MemoryRow

    wanted: list[frozenset[str] | None] = []

    async def fields_read(org, rows, *, want=None, **kw):
        wanted.append(want)
        return {}

    monkeypatch.setattr(decision_trust, "trust_fields", fields_read)
    row = MemoryRow.model_construct(memory_id="id-beta-date", memory_type="decision")
    for fields in (None, ["owner"], ["origin"]):
        await decision_trust.row_trust(ORG, row, fields)
    every, owner, origin = wanted
    assert every is not None and decision_trust.PEOPLE_WIRE <= every
    assert owner == frozenset({"owner"})
    assert origin is not None and not origin & decision_trust.PEOPLE_WIRE


def test_a_decision_read_alone_serves_the_people_fields_its_record_holds():
    """Fails when a single-row read serves a people field its record does not hold, or
    serves any on a row that is no decision."""
    from server.memory.api.models_crud import MemoryGetByIdOutput
    from server.memory.domain.decision_people import PeopleAddresses, read_people

    def served(out: MemoryGetByIdOutput) -> dict[str, Any]:
        names = models_trust.PEOPLE_SERVED
        return models_trust.without_unset_trust({n: getattr(out, n) for n in names}, out)

    people = read_people({"owner": "Ana Ruiz", "owner_basis": "asserted"}, writer_agent="claude")
    decision = MemoryGetByIdOutput.model_construct()
    found = PeopleAddresses(decision_maker="entity:person/nobody", owner="entity:person/ana")
    apply_trust(decision, TrustFields(origin="recorded", people=people, people_addresses=found))
    # No decision maker is stored, so neither it nor an address of one is served.
    assert served(decision) == {
        "owner": "Ana Ruiz",
        "owner_basis": "asserted",
        "owner_address": "entity:person/ana",
    }
    unread = MemoryGetByIdOutput.model_construct()
    apply_trust(unread, TrustFields(origin="recorded"))
    assert served(unread) == {}
    assert served(MemoryGetByIdOutput.model_construct()) == {}


# ------------------------------------------------- the class the people are read by

# Every class a row or a record can store: Loom's, none, and one Loom does not know.
_STORED = (*sorted(SOURCE_CLASSES), "", "mirrored")


def _classed_record(row: dict[str, Any], source_class: str) -> Any:
    """The active record of `row`'s writer, stored with `source_class`, whose people its
    writer sent or a person set: bases the fence reads by the row's class alone."""
    people = {"decision_maker": "Ana Ruiz", "decision_maker_basis": "asserted"}
    people |= {"owner": "Ben Lee", "owner_basis": "reviewed"}
    return _people_record(row, **people)._replace(source_class=source_class)


def _decision_row(source_class: str) -> Any:
    """The live decision row `beta-date` of the agent `claude`, stored with `source_class`."""
    from server.memory.store import MemoryRow

    return MemoryRow(
        org=ORG,
        namespace=NS,
        agent="claude",
        user_id="-",
        session_id="-",
        memory_key="beta-date",
        memory_type="decision",
        pinned=False,
        expires_at=None,
        value=json.dumps("Ship the beta on Friday"),
        confidence=1,
        version=1,
        created_at=SAID,
        memory_id="00000000-0000-4000-8000-000000000001",
        source_class=source_class,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("want", [None, frozenset({"owner"})], ids=["every field", "people"])
async def test_the_people_a_read_attaches_come_with_the_class_their_record_stores(
    reads, records, want
):
    """Fails when a read that attaches a record's people drops the class that record
    stores, or names one for a record that stores none."""
    copied, plain = _row("beta-date", agent="claude"), _row("launch", agent="claude")
    records.by_ns = {NS: [_classed_record(copied, "external"), _classed_record(plain, "")]}
    found = await trust_fields(ORG, [copied, plain], want=want)
    assert [found[r["memory_id"]].people_class for r in (copied, plain)] == ["external", ""]


@pytest.mark.asyncio
async def test_a_row_that_carries_a_records_people_names_the_class_a_decision_read_names(
    reads, records
):
    """Every pair of a row's class and its record's. A read that names the class its row
    is read by (`memory.get`), one that names the row's copied class alone
    (`memory.related`) and one that names the class its row stores, '' for a row that
    stores none (`memory.inspect`, `namespace.worklist`), all name, once they carry the
    record's people, the copied class a decision read names (`decision.read_class`), and
    keep their own where that is none; under a record that stores no class the last
    keeps the class its row stores. Fails when the people of a record a copy wrote are
    served under the class of a row written in Loom, a decision written in Loom is named
    copied, or a row that stores no class is named `external` under a record that
    stores it."""
    from server.memory.app.decision import read_class

    row = _row("beta-date", agent="claude")
    for record_class in _STORED:
        records.by_ns = {NS: [_classed_record(row, record_class)]}
        t = await _one(row, want=frozenset({"owner", "decision_maker"}))
        for row_class in _STORED:
            copied = read_class(record_class, SimpleNamespace(source_class=row_class))
            stored = MemoryGetOutput(found=True, source_class=fenced_class(row_class))
            apply_trust(stored, t)
            assert stored.source_class == (copied or fenced_class(row_class)), (
                row_class,
                record_class,
            )
            related = _MemoryRelatedHit(
                memory_key="beta-date",
                memory_type="decision",
                content_excerpt="x",
                overlap_count=1,
                shared_entities=["beta"],
                source_class=copied_class(fenced_class(row_class)),
            )
            apply_trust(related, t)
            assert related.source_class == copied, (row_class, record_class)
            assert (related.decision_maker, related.owner) == ("Ana Ruiz", "Ben Lee")
            for model in (InspectRow, WorklistItem):
                listed = model.model_construct(source_class=row_class)
                apply_trust(listed, t)
                named = (copied or row_class) if record_class else row_class
                assert listed.source_class == named, (model.__name__, row_class, record_class)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("fields", "served"),
    [
        (None, "external"),
        (["owner"], "external"),
        (["due"], "external"),
        (["value"], "derived"),
        # The review actions read the same record, and attach none of its people.
        (["origin", "review_actions"], "derived"),
    ],
)
async def test_a_read_alone_names_the_records_class_only_where_it_serves_a_people_field(
    reads, records, fields, served
):
    """`memory.get` of a decision whose record a copy wrote, under a row a model's
    inference replaced. Fails when a read whose `fields` take no people field names
    another class than the row's, or one that takes a people field names the row's
    alone."""
    row = _decision_row("derived")
    records.by_ns = {NS: [_classed_record(_row("beta-date", agent="claude"), "external")]}
    out = MemoryGetOutput(found=True, source_class=fenced_class(row.source_class))
    read = await decision_trust.row_trust(ORG, row, fields)
    decision_trust.apply_row_trust(out, read, upstream_state="not_applicable")
    assert out.source_class == served
    assert (out.owner is not None) == (served == "external")


@pytest.mark.asyncio
async def test_a_people_read_that_fails_names_the_rows_class(reads, records):
    """Fails when a read whose records could not be read names another class than the
    row's, or attaches people it did not read."""
    row = _row("beta-date", agent="claude")
    records.by_ns = {NS: [_classed_record(row, "external")]}
    records.error = ConnectionError("records")
    entry = _list_entry("beta-date")
    entry.source_class = "derived"
    with degradations.scoped():
        await apply_page_trust(ORG, [(entry, row)], want=frozenset({"owner"}))
        notes = degradations.current()
    assert (entry.source_class, entry.owner, entry.decision_maker) == ("derived", None, None)
    assert notes == ["decision_trust: people_unread (ConnectionError)"]


@pytest.mark.asyncio
async def test_related_and_timeline_decisions_name_the_class_their_record_is_read_by(
    reads, records
):
    """`memory.related` and `memory.timeline` read a decision's head, then its trust
    fields with its record's people (`apply_head_trust`). Fails when a hit or an entry
    serves the people of a record a copy wrote and names no copied class, or names one
    under a record written in Loom."""
    copied, plain = _row("beta-date", agent="claude"), _row("launch", agent="claude")
    reads.head_rows = {
        (ORG, *_key(r)): {
            "memory_id": r["memory_id"],
            "source_resource_id": r["source_resource_id"],
            **_HEAD_COLUMNS,
        }
        for r in (copied, plain)
    }
    records.by_ns = {NS: [_classed_record(copied, "external"), _classed_record(plain, "derived")]}
    no_ids = [
        {k: v for k, v in r.items() if k not in ("memory_id", "source_resource_id")}
        for r in (copied, plain)
    ]
    related = [
        _MemoryRelatedHit(
            memory_key=r["memory_key"],
            memory_type="decision",
            content_excerpt="x",
            overlap_count=1,
            shared_entities=["beta"],
        )
        for r in (copied, plain)
    ]
    timeline = [
        _MemoryTimelineEntry(
            memory_key=r["memory_key"],
            memory_type="decision",
            content_excerpt="x",
            created_at=SAID,
            namespace=NS,
        )
        for r in (copied, plain)
    ]
    for served in (related, timeline):
        await apply_head_trust(ORG, list(zip(served, no_ids, strict=True)))
        assert [(m.source_class, m.owner) for m in served] == [
            ("external", "Ben Lee"),
            ("", "Ben Lee"),
        ]


@pytest.mark.asyncio
async def test_a_read_of_a_copied_record_that_names_no_one_names_the_records_class(reads, records):
    """A record a copy wrote that names no decision maker, owner or due date, under a row
    a model's inference replaced. The read reads the record's people, so the row names
    the class that record is read by, as a decision row does, and sets no people field.
    Fails when such a row keeps its own class, or carries a people field."""
    row = _row("beta-date", agent="claude")
    records.by_ns = {NS: [_people_record(row)._replace(source_class="external")]}
    entry = _list_entry("beta-date")
    entry.source_class = "derived"
    await apply_page_trust(ORG, [(entry, row)], want=frozenset({"owner"}))
    assert entry.source_class == "external"
    assert (entry.decision_maker, entry.owner, entry.due) == (None, None, None)
    assert not decision_trust.PEOPLE_WIRE & entry.model_dump(mode="json").keys()


# ------------------------------------------------------------------ the latest quote


@pytest.mark.asyncio
async def test_the_newest_said_edge_of_a_state_speaks(reads):
    row = _row()
    first = replace(_edge(row), said_at=QUOTE.said_at, stance="states")
    later = replace(
        _edge(row, uri="zoom://n", quotes=(LATER,)), said_at=LATER.said_at, stance="restates"
    )
    _with_edge(reads, row, first, later)
    t = await _one(row)
    assert t.quote is not None and t.quote.turn_id == LATER.turn_id
    _with_edge(reads, row, later, first)
    assert (await _one(row)).quote.turn_id == LATER.turn_id, "whatever order the read answers"


def _restated(reads: Any, row: dict[str, Any], *, doc_ns: str = NS) -> LineageEdge:
    """The row's first source, the cited `zoom://m`, and a later one, `zoom://n` in
    `doc_ns`, that restates it and so speaks: its document's facts are set."""
    first = replace(_edge(row), said_at=QUOTE.said_at, stance="states")
    later = replace(
        _edge(row, uri="zoom://n", doc_ns=doc_ns, quotes=(LATER,)),
        said_at=LATER.said_at,
        stance="restates",
    )
    _with_edge(reads, row, first, later)
    reads.facts[(NS, "zoom://m")] = _facts()
    reads.facts[(doc_ns, "zoom://n")] = replace(
        _facts("zoom://n"), title="Weekly review", recording_link="https://zoom.us/rec/share/n"
    )
    return later


@pytest.mark.asyncio
@pytest.mark.parametrize("doc_ns", [NS, OTHER])
async def test_a_speaking_edge_links_the_document_it_quotes_not_the_cited_one(reads, doc_ns):
    row = _row()
    later = _restated(reads, row, doc_ns=doc_ns)
    t = await _one(row, with_links=True)
    assert t.quote is not None and t.quote.turn_id == LATER.turn_id
    assert t.quote.link == "https://zoom.us/rec/share/n"
    assert (t.source_title, t.quote_source) == ("Weekly review", later.address)
    assert reads.facts_calls == [(NS, ["zoom://m"]), (doc_ns, ["zoom://n"])], "cited, then quoted"


@pytest.mark.asyncio
async def test_a_quoted_document_the_citations_name_is_read_once(reads):
    row = _row()
    _with_edge(reads, row, _edge(row))
    reads.facts[(NS, "zoom://m")] = _facts()
    await _one(row, with_links=True)
    assert reads.facts_calls == [(NS, ["zoom://m"])]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("unread", "note"),
    [
        ("grant", "identity: decision_source_unverified"),
        ("grant_read", "decision_trust: quoted_facts_unread"),
        ("facts_read", "decision_trust: quoted_facts_unread"),
    ],
)
async def test_an_unread_quoted_document_serves_the_quote_without_its_link(
    reads, monkeypatch, unread, note
):
    """The quoted document's namespace grant cannot be verified, its read fails, or its
    facts read fails. The cited documents the review actions read were read, so
    `item_facts_unread` is not named."""
    row = _row()
    _restated(reads, row, doc_ns=OTHER)
    scripted = discussion_reads.item_facts

    async def row_reach(org, ns, role):
        if unread == "grant_read":
            raise RuntimeError("grants unreachable")
        return None if unread == "grant" else True

    async def item_facts(org, ns, uris):
        if unread == "facts_read" and ns == OTHER:
            raise RuntimeError("facts unreachable")
        return await scripted(org, ns, uris)

    monkeypatch.setattr(decision_trust, "row_reach", row_reach)
    monkeypatch.setattr(discussion_reads, "item_facts", item_facts)
    with degradations.scoped() as noted:
        t = await _one(row, with_links=True)
    assert t.quote is not None and (t.quote.turn_id, t.quote.link) == (LATER.turn_id, "")
    assert (t.source_title, t.quote_source) == ("", None)
    assert any(note in n for n in noted), noted
    assert not any("item_facts_unread" in n for n in noted), noted


@pytest.mark.asyncio
async def test_the_quoted_document_read_gets_only_the_time_left(reads, monkeypatch):
    """`timeout_s` bounds the trust reads together: a cited document read that takes most
    of it leaves too little for the quoted document's, which is cut at the bound the read
    started with, so the quote has no link. Time moves only while every task waits."""
    row = _row()
    _restated(reads, row, doc_ns=OTHER)
    scripted = discussion_reads.item_facts

    async def slow(org, ns, uris):
        await asyncio.sleep(0.7)
        return await scripted(org, ns, uris)

    clock = ManualClock(t=1000.0)
    monkeypatch.setattr(discussion_reads, "item_facts", slow)
    monkeypatch.setattr(decision_trust.time, "monotonic", clock.monotonic)
    with idle_time(asyncio.get_running_loop(), clock), degradations.scoped() as noted:
        t = await _one(row, with_links=True, timeout_s=1.0)
    assert clock.t == pytest.approx(1001.0), "the quoted document's read got the 0.3 s left"
    assert t.quote is not None and (t.quote.turn_id, t.quote.link) == (LATER.turn_id, "")
    assert (t.source_title, t.quote_source) == ("", None)
    assert any("decision_trust: quoted_facts_unread" in n for n in noted), noted


@pytest.mark.asyncio
async def test_with_no_time_left_the_quoted_document_is_not_read(reads):
    row = _row()
    later = _restated(reads, row, doc_ns=OTHER)
    docs = decision_trust.CitedDocs(set(), {}, set())
    with degradations.scoped() as noted:
        got = await decision_trust.speaking_documents(ORG, [later], {}, docs, {NS}, timeout_s=0.0)
    assert got == decision_trust.CitedDocs(set(), {}, {OTHER}), "its namespace reads unread"
    assert reads.facts_calls == [] and reads.scope_calls == []
    assert any("decision_trust: quoted_facts_unread" in n for n in noted), noted


@pytest.mark.asyncio
@pytest.mark.parametrize("first", [None, False])
async def test_a_namespace_the_cited_read_found_unreadable_stays_so_for_the_quoted_read(
    reads, monkeypatch, first
):
    """A cited namespace the caller is not found to read has its facts read as stored,
    for their participants alone. The read of a document a speaking edge quotes there
    asks for the grant again, and an answer of yes does not make the namespace readable:
    the answer serves no fact of it."""
    answers = [first, True]
    grants: list[str] = []

    async def row_reach(org, ns, role):
        grants.append(ns)
        return answers[len(grants) - 1]

    monkeypatch.setattr(decision_trust, "row_reach", row_reach)
    stored = replace(_facts(), title="Call with ACME-7")
    reads.facts[(OTHER, "zoom://m")] = stored
    reads.facts[(OTHER, "zoom://n")] = _facts("zoom://n")
    cited = {OTHER: {"zoom://m"}}
    later = _edge(_row(), doc_ns=OTHER, uri="zoom://n", quotes=(LATER,))
    docs = await decision_trust.cited_documents(ORG, cited, {NS}, with_facts=True, for_emails=True)
    assert (docs.readable, docs.facts) == (set(), {(OTHER, "zoom://m"): stored})
    got = await decision_trust.speaking_documents(ORG, [later], cited, docs, {NS}, for_emails=True)
    assert grants == [OTHER, OTHER], "the quoted document's read asked again"
    assert got.readable == set()
    assert set(got.facts) == {(OTHER, "zoom://m"), (OTHER, "zoom://n")}, "for the participants"
    assert got.unread == set()


@pytest.mark.asyncio
async def test_a_newer_kept_edge_does_not_speak_over_a_live_one(reads):
    row = _row()
    live = replace(_edge(row), said_at=QUOTE.said_at)
    kept = replace(
        _edge(row, state="kept", cause="deleted", uri="zoom://n", quotes=(LATER,)),
        said_at=LATER.said_at,
    )
    _with_edge(reads, row, kept, live)
    t = await _one(row)
    assert (t.quote.turn_id, t.source_gone) == (QUOTE.turn_id, False)


@pytest.mark.asyncio
async def test_a_folded_edge_yields_to_an_edge_of_its_state(reads):
    row = _row()
    first = replace(_edge(row), said_at=QUOTE.said_at, stance="states")
    folded = replace(_edge(row, uri="zoom://n", quotes=()), said_at=LATER.said_at, stance="folded")
    _with_edge(reads, row, folded, first)
    assert (await _one(row)).quote.turn_id == QUOTE.turn_id
    _with_edge(reads, row, folded)
    t = await _one(row)
    assert (t.origin, t.quote) == ("meeting", None)


@pytest.mark.asyncio
async def test_an_edge_an_erasure_emptied_yields_to_one_that_holds_a_quote(reads):
    """An erasure stamp empties a live edge's quotes and keeps its stance: the newest said
    then quotes nothing, and an older source of its state that holds a quote speaks."""
    row = _row()
    first = replace(_edge(row), said_at=QUOTE.said_at, stance="states")
    emptied = replace(
        _edge(row, origin="chat", uri="slack://c", quotes=(), cause=lineage.ERASURE_CAUSE),
        said_at=LATER.said_at,
        stance="restates",
    )
    _with_edge(reads, row, emptied, first)
    t = await _one(row)
    assert (t.origin, t.quote.turn_id) == ("meeting", QUOTE.turn_id)


@pytest.mark.asyncio
async def test_a_live_folded_edge_speaks_over_a_retired_one(reads):
    """Fold keeps a decision's first and latest sources: when both leave the read, a live
    source in between still speaks, so the decision's source is not gone."""
    row = _row()
    retired = replace(
        _edge(row, state="retired", cause="deleted", origin="chat", uri="slack://c"),
        said_at=LATER.said_at,
        stance="states",
    )
    folded = replace(_edge(row, uri="zoom://n", quotes=()), said_at=QUOTE.said_at, stance="folded")
    _with_edge(reads, row, retired, folded)
    t = await _one(row)
    assert (t.origin, t.quote, t.source_gone) == ("meeting", None, False)


# ------------------------------------------------------------------ versions and proposals


def _versioned(
    row: dict[str, Any], record_id: str, stance: str, *, said: Quote = QUOTE, **kw: Any
) -> LineageEdge:
    """An edge of `row` that supports the version `record_id` with `stance`, said when
    `said` was."""
    edge = _edge(row, quotes=(said,), **kw)
    return replace(edge, record_ids=(record_id,), stance=stance, said_at=said.said_at)


@pytest.mark.asyncio
async def test_each_live_row_of_an_identity_is_given_its_pending_revision(reads):
    """Fails when the proposal round keeps one memory id per stored key: a labelled write
    whose retirement of the other version failed leaves a live row of one identity under
    the namespace and one under its derived shadow, each with its own id, and both rest
    on the proposal stored under the namespace's key, so each is offered it."""
    own = _row()
    moved = {**_row(ns=shadow_of(NS)), "memory_id": "id-moved"}
    proposal = Proposal(
        key=_key(own), proposal_id="p-1", base_record_id="r-beta-date", record_json="{}",
        source_class="", said_at=SAID, doc_namespace=NS, source_uri="slack://c",
        doc_user_id="-", quotes=(LATER,), state="pending", decided_by="", decided_at=None,
        created_at=SAID, version=1,
    )  # fmt: skip
    reads.pending["beta-date"] = [proposal]
    found = await decision_trust._proposal_round(ORG, [own, moved], timeout_s=None)
    assert found == {"id-beta-date": proposal, "id-moved": proposal}


@pytest.mark.asyncio
async def test_an_edge_that_names_a_proposal_never_speaks(reads, records):
    """Fails when a pending change a later chat proposed speaks for the decision: its
    quote, origin and flags would describe text the decision does not serve."""
    row = _row()
    records.by_ns[NS] = [_people_record(row)]
    stating = _versioned(row, "r-beta-date", "states")
    proposed = _versioned(
        row,
        "p-1",
        "changes",
        said=LATER,
        origin="chat",
        uri="slack://c",
        check_flags=(_flag(),),
    )
    _with_edge(reads, row, proposed, stating)
    reads.proposals[_key(row)] = ["p-1"]
    t = await _one(row)
    assert (t.origin, t.quote.turn_id, t.check_flags) == ("meeting", QUOTE.turn_id, [])
    assert reads.proposal_calls == [(NS, ["beta-date"])]
    assert records.calls == [(NS, ["beta-date"])], "the people read found the active record"


@pytest.mark.asyncio
async def test_an_edge_of_the_active_record_speaks_before_a_newer_one_of_an_older_version(
    reads, records
):
    """A chat restated the first version after a meeting, said before it but read after,
    changed the decision: the meeting states the text served, so its quote speaks."""
    row = _row()
    records.by_ns[NS] = [_people_record(row)]
    current = _versioned(row, "r-beta-date", "changes")
    restated = _versioned(row, "r-v1", "restates", said=LATER, origin="chat", uri="slack://c")
    _with_edge(reads, row, restated, current)
    t = await _one(row)
    assert (t.origin, t.quote.turn_id) == ("meeting", QUOTE.turn_id)


@pytest.mark.asyncio
async def test_a_decision_rewritten_after_its_sources_speaks_by_its_newest(reads, records):
    """An outcome or a correction writes an active record no edge names: its sources still
    speak, the newest said first, so the decision keeps its origin and quote."""
    row = _row()
    records.by_ns[NS] = [_people_record(row)]
    first = _versioned(row, "r-v1", "states")
    later = _versioned(row, "r-v2", "changes", said=LATER, uri="zoom://n")
    _with_edge(reads, row, first, later)
    t = await _one(row)
    assert (t.origin, t.quote.turn_id) == ("meeting", LATER.turn_id)


@pytest.mark.asyncio
async def test_the_active_record_is_read_when_no_people_field_is_wanted(reads, records):
    row = _row()
    records.by_ns[NS] = [_people_record(row)]
    current = _versioned(row, "r-beta-date", "changes")
    restated = _versioned(row, "r-v1", "restates", said=LATER, uri="zoom://n")
    _with_edge(reads, row, restated, current)
    t = await _one(row, want=frozenset({"origin", "quote"}))
    assert t.quote.turn_id == QUOTE.turn_id
    assert records.calls == [(NS, ["beta-date"])]


@pytest.mark.asyncio
async def test_a_caller_that_read_the_active_record_saves_its_read(reads, records):
    row = _row()
    current = _versioned(row, "r-beta-date", "changes")
    restated = _versioned(row, "r-v1", "restates", said=LATER, uri="zoom://n")
    _with_edge(reads, row, restated, current)
    want = frozenset({"origin", "quote"})
    t = await _one(row, want=want, active={_key(row): "r-beta-date"})
    assert t.quote.turn_id == QUOTE.turn_id and records.calls == []


@pytest.mark.asyncio
async def test_edges_that_name_no_version_read_no_proposal(reads, records):
    row = _row()
    _with_edge(reads, row, _edge(row))
    await _one(row, want=frozenset({"origin", "quote"}))
    assert reads.proposal_calls == [] and records.calls == []


@pytest.mark.asyncio
async def test_unread_proposals_leave_the_edges_that_name_versions_out(reads):
    """Fails when a decision whose proposals were not read speaks by an edge that may be a
    proposal's: its edges are left out, and the cited document gives its origin."""
    row = _row()
    _with_edge(reads, row, _versioned(row, "p-1", "changes", origin="chat", uri="slack://c"))
    reads.proposal_error = RuntimeError("down")
    reads.heads["zoom://m"] = _head({"ingested_format": "transcript"})
    with degradations.scoped() as noted:
        t = await _one(row, want=frozenset({"origin", "quote"}))
    assert (t.origin, t.quote) == ("meeting", None)
    assert any("decision_trust: edges_unread" in n for n in noted), noted


@pytest.mark.asyncio
async def test_a_meeting_decision_restated_in_a_chat_keeps_its_text_flags(reads):
    """The chat speaks, so its quote and origin are served; the flags on the text come
    from the meeting that stated it, and the meeting's quote flags go with its quote."""
    row = _row()
    outcome, quoted = _flag(field="outcome", quote_index=None), _flag()
    stating = replace(
        _versioned(row, "r-v1", "states", check_flags=(outcome, quoted)), record_ids=()
    )
    restated = replace(
        _versioned(row, "r-v1", "restates", said=LATER, origin="chat", uri="slack://c"),
        record_ids=(),
    )
    _with_edge(reads, row, restated, stating)
    t = await _one(row)
    assert t.origin == "chat"
    assert [(f.field, f.recording_file) for f in t.check_flags] == [("outcome", 1)]


@pytest.mark.asyncio
async def test_a_meeting_that_restates_a_chat_serves_its_quote_flags_alone(reads):
    row = _row()
    outcome, quoted = _flag(field="outcome", quote_index=None), _flag()
    stating = replace(
        _versioned(row, "r-v1", "states", origin="chat", uri="slack://c"), record_ids=()
    )
    restated = replace(
        _versioned(row, "r-v1", "restates", said=LATER, check_flags=(outcome, quoted)),
        record_ids=(),
    )
    _with_edge(reads, row, stating, restated)
    t = await _one(row)
    assert t.origin == "meeting"
    assert [(f.field, f.recording_file) for f in t.check_flags] == [("quote", 2)]


# ------------------------------------------------------------------ a kept version's lineage


def _kept(
    reads: Any, row: dict[str, Any], *, served: bool = True, labelled: bool = True
) -> dict[str, Any]:
    """A person's kept version of the decision `row` in the derived shadow, with its
    identity and id; with `served`, the caller is served `row`, the shared row beside it
    (`reads.shared`). `labelled` gives it its label entries, as a memory row carries them;
    without them, as a listing's row comes, its own head names them."""
    kept = {**row, "namespace": shadow_of(NS)}
    entries = ("team#7", label_scope.kept_entry("ann"))
    if labelled:
        kept["input_namespaces"] = list(entries)
    else:
        reads.shared[(ORG, *_key(kept))] = LiveHead(row["memory_id"], entries)
    if served:
        reads.shared[(ORG, *_key(row))] = LiveHead(row["memory_id"], ())
    return kept


@pytest.mark.asyncio
@pytest.mark.parametrize("labelled", [True, False])
async def test_a_kept_version_beside_its_served_shared_row_takes_its_lineage(
    reads, records, labelled: bool
):
    """The caller is served the extractor's decision and their kept version of it. The
    kept version takes the lineage stored under the namespace's key: its edge speaks by the
    active record read there, so its meeting quote speaks and not the chat that restated
    an older version later; it counts the folded sources and is being stated again. Fails
    when a kept version's lineage is read under the shadow's key, or never read."""
    row = _row()
    kept = _kept(reads, row, labelled=labelled)
    records.by_ns = {NS: [_people_record(row)]}
    current = _versioned(row, "r-beta-date", "changes")
    restated = _versioned(row, "r-v1", "restates", said=LATER, origin="chat", uri="slack://c")
    folded = replace(_edge(row, uri="zoom://n", quotes=()), said_at=LATER.said_at, stance="folded")
    _with_edge(reads, row, restated, current, folded)
    reads.rederiving[_key(row)] = {"v2"}
    t = await _one(kept)
    assert t.quote is not None
    assert (t.origin, t.quote.turn_id) == ("meeting", QUOTE.turn_id)
    assert (t.lineage_folded, t.rederiving) == (1, True)
    asked = [(ORG, *_key(row))] if labelled else sorted([(ORG, *_key(kept)), (ORG, *_key(row))])
    assert reads.shared_calls == [asked]


@pytest.mark.asyncio
@pytest.mark.parametrize("shared", ["hidden", "another_id", "unread"])
@pytest.mark.parametrize("labelled", [True, False])
async def test_a_kept_version_beside_no_served_shared_row_takes_none_of_its_lineage(
    reads, monkeypatch: pytest.MonkeyPatch, shared: str, labelled: bool
):
    """The caller is served the kept version but not the shared row beside it: one under
    a removal the kept version does not carry, or a row of another id at the key, or a
    head read that failed. The kept version takes no origin, quote, flag or re-derivation
    of the namespace's key, as a kept version beside no shared row: its edges and
    re-derivations are read once, beside the head read, whatever that finds, and dropped,
    so no read follows from them (no version or proposal of the edge, no document it
    quotes); the failed read is named in `degraded`. A kept version that carries its
    label, as a memory row a read asks review actions on does, reads no pending proposal
    either. Fails when a kept version keeps the namespace's lineage whatever the shared
    row's reach."""
    row = _row(cite=None)
    kept = _kept(reads, row, served=False, labelled=labelled)
    if shared == "another_id":
        reads.shared[(ORG, *_key(row))] = LiveHead("id-other", ())
    scripted = decision_trust.served_live_heads
    if shared == "unread":

        async def failing(keys: Any) -> Any:
            await scripted(keys)
            raise RuntimeError("down")

        monkeypatch.setattr(decision_trust, "served_live_heads", failing)
    first = _versioned(row, "r-v1", "states", check_flags=(_flag(),))
    _with_edge(reads, row, first)
    reads.rederiving[_key(row)] = {"v2"}
    reads.pending["beta-date"] = ["a pending proposal of the namespace's key"]
    with degradations.scoped() as noted:
        got = await trust_fields(ORG, [kept], with_actions=labelled)
    assert got == {}
    asked = [(ORG, *_key(row))] if labelled else sorted([(ORG, *_key(kept)), (ORG, *_key(row))])
    assert reads.shared_calls == [asked]
    assert (reads.edge_calls, reads.rederiving_calls) == (1, 1)
    assert (reads.proposal_calls, reads.pending_calls, reads.facts_calls) == ([], [], [])
    assert any("decision_trust: shared_rows_unread" in n for n in noted) == (shared == "unread")


@pytest.mark.asyncio
@pytest.mark.parametrize("labelled", [True, False])
async def test_a_shared_row_of_another_id_on_the_page_keeps_the_lineage_its_kept_version_drops(
    reads, labelled: bool
):
    """One call reads a person's kept version of `beta-date` and the shared row served at
    its key, which holds another id, as a search that finds both answers them: the kept
    version takes none of that key's lineage, and the shared row keeps its origin, quote
    and check flags, read under the key both share. Fails when a dropped kept version takes
    its key's edges from the rows that still hold that key."""
    row = _row(cite=None)
    kept = _kept(reads, row, served=False, labelled=labelled)
    other = {**row, "memory_id": "id-other"}
    reads.shared[(ORG, *_key(row))] = LiveHead("id-other", ())
    _with_edge(reads, other, _edge(other, check_flags=(_flag(),)))
    got = await trust_fields(ORG, [other, kept])
    assert list(got) == ["id-other"]
    t = got["id-other"]
    assert t.quote is not None
    assert (t.origin, t.quote.turn_id) == ("meeting", QUOTE.turn_id)
    assert [f.field for f in t.check_flags] == ["quote"]
    assert reads.edge_calls == 1


@pytest.mark.asyncio
async def test_under_postgres_the_head_read_names_each_live_heads_id_and_label_entries(
    monkeypatch: pytest.MonkeyPatch,
):
    """Under the Postgres authority the head read a kept version's lineage waits for
    (`reads.served_live_heads`) takes each head's id, deletion and label entries from the
    authority's head as it stores it (`pg_memory.guidance_heads_in`): the shared row names
    its id and no entry, the kept version its id and its kept entry, and a deleted head is
    absent. Fails when the authority's head carries no column the read judges by, which
    takes a deleted shared row as served or a kept version as the shared one."""
    from server.core import pg
    from server.memory.domain.head_row import TYPED_HEAD_FIELDS
    from server.memory.store import pg_memory
    from server.memory.store import reads as store_reads

    shared = (ORG, NS, EXTRACTOR_AGENT, "-", "-", "beta-date")
    kept = (ORG, shadow_of(NS), *shared[2:])
    gone = (*shared[:5], "launch")
    beta, launch = "00000000-0000-4000-8000-000000000001", "00000000-0000-4000-8000-000000000002"
    entries = ["team#7", label_scope.kept_entry("ann")]

    def head(key: tuple[str, ...], memory_id: str, **over: Any) -> dict[str, Any]:
        """The head of `key` as `_GUIDANCE_HEADS` selects it: its typed columns and its
        stored row, sparse and without its sealed text."""
        names = ("org", "namespace", "agent", "user_id", "session_id", "memory_key")
        row = dict(zip(names, key, strict=True))
        row |= {"memory_id": memory_id, "memory_type": "decision", "version": 2}
        row |= {"content_sha256": "c" * 64, **over}
        stored = pg_memory.sparse_row(pg_memory.encode_row(row))
        typed = {c: row.get(c) for c in TYPED_HEAD_FIELDS}
        return {**typed, "procedural": False, "row": stored, "content_key": None}

    async def fetch(sql: str, *args: Any) -> list[dict[str, Any]]:
        return [
            head(shared, beta),
            head(kept, beta, label_set_id=7, input_namespaces=entries),
            head(gone, launch, tombstoned_at=datetime(2026, 1, 2, 3, 4, 5)),
        ]

    async def load(org: str, targets: tuple[str, ...] | None) -> label_scope.LabelScope:
        return label_scope.LabelScope(targets=targets, shadows={shadow_of(NS): (7,)})

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "fetch", fetch)
    monkeypatch.setattr(label_scope, "_loader", load)
    got = await store_reads.served_live_heads([shared, kept, gone])
    assert got == {shared: LiveHead(beta, ()), kept: LiveHead(beta, tuple(entries))}


@pytest.mark.asyncio
async def test_a_listed_shadow_row_whose_own_head_is_unread_takes_no_lineage(reads):
    """A listing's row in the derived shadow carries no label entries, and its own head is
    not served (gone since it was listed): whether it is a kept version is not known, so it
    takes none of the namespace's lineage, read beside its head read, though the shared row
    beside it is served. Fails when such a row is taken as the shared version."""
    row = _row(cite=None)
    kept = {**row, "namespace": shadow_of(NS)}
    reads.shared[(ORG, *_key(row))] = LiveHead(row["memory_id"], ())
    _with_edge(reads, row, _edge(row))
    assert await trust_fields(ORG, [kept]) == {}
    assert reads.edge_calls == 1


@pytest.mark.asyncio
async def test_a_kept_versions_lineage_is_read_beside_the_head_read_of_its_shared_row(
    reads, monkeypatch: pytest.MonkeyPatch
):
    """One call reads the extractor's decision `launch`, stored in its target, beside a
    kept version of `beta-date` whose shared row the caller is served. The head read of
    that shared row takes 0.7 s of a 1 s bound and each edge read 0.5 s: every row's edges
    are read beside the head read, so both rows speak and the call takes 0.7 s. Fails when
    the kept version's lineage reads wait for the head read, which leaves them 0.3 s. Time
    moves only while every task waits."""
    launch, row = _row("launch"), _row()
    kept = _kept(reads, row)
    _with_edge(reads, launch, _edge(launch))
    _with_edge(reads, row, _edge(row))
    scripted_edges, scripted_heads = (
        decision_trust.decision_sources.edges_of_decisions,
        decision_trust.served_live_heads,
    )

    async def slow_edges(org: str, keys: Any) -> Any:
        await asyncio.sleep(0.5)
        return await scripted_edges(org, keys)

    async def slow_heads(keys: Any) -> Any:
        await asyncio.sleep(0.7)
        return await scripted_heads(keys)

    clock = ManualClock(t=1000.0)
    monkeypatch.setattr(decision_trust.decision_sources, "edges_of_decisions", slow_edges)
    monkeypatch.setattr(decision_trust, "served_live_heads", slow_heads)
    monkeypatch.setattr(decision_trust.time, "monotonic", clock.monotonic)
    with idle_time(asyncio.get_running_loop(), clock), degradations.scoped() as noted:
        got = await trust_fields(ORG, [launch, kept], timeout_s=1.0)
    assert [got[r["memory_id"]].origin for r in (launch, kept)] == ["meeting", "meeting"]
    assert not any("decision_trust: edges_unread" in n for n in noted), noted
    assert clock.t == pytest.approx(1000.7), "the lineage was read beside the head read"


@pytest.mark.asyncio
async def test_each_round_of_a_page_reads_within_the_whole_bound(monkeypatch: pytest.MonkeyPatch):
    """A page that serves the shared decision and a person's kept version of it is read in
    two calls (`_id_rounds`), side by side, each within the page's whole bound: the first
    call's reads take most of it, and the second still answers its fields, so the page
    takes one call's time. Fails when the calls run one after the other within one bound,
    where the second has too little left and answers nothing. Time moves only while every
    task waits."""

    async def trust_fields(org: str, rows: Any, *, timeout_s: float | None = None, **_: Any):
        await asyncio.sleep(0.7)
        if timeout_s is not None and timeout_s < 0.7:
            return {}
        return {
            r["memory_id"]: TrustFields(origin="meeting" if r["namespace"] == NS else "chat")
            for r in rows
        }

    shared = {"namespace": NS, "memory_id": "id-1", "memory_type": "decision"}
    kept = {**shared, "namespace": shadow_of(NS)}
    entries = [_list_entry(k) for k in ("shared", "kept")]
    clock = ManualClock(t=1000.0)
    monkeypatch.setattr(decision_trust, "trust_fields", trust_fields)
    monkeypatch.setattr(decision_trust.time, "monotonic", clock.monotonic)
    with idle_time(asyncio.get_running_loop(), clock):
        await apply_page_trust(ORG, list(zip(entries, [shared, kept], strict=True)), timeout_s=1.0)
    assert [e.origin for e in entries] == ["meeting", "chat"]
    assert clock.t == pytest.approx(1000.7), "the two calls ran side by side"


# ------------------------------------------------------------------ the people fields


@pytest.mark.asyncio
async def test_a_read_that_wants_no_people_field_reads_no_record(reads, records):
    row = _row()
    _with_edge(reads, row, _edge(row))
    assert (await _one(row, want=frozenset({"origin", "quote"}))).people is None
    assert records.calls == []


def test_a_list_entry_serves_the_people_its_record_holds():
    from server.memory.domain.decision_people import read_people

    entry = _list_entry("beta-date")
    people = read_people(
        {"owner": "Ann Lee", "owner_basis": "stated", "due": "2026-12-01", "due_basis": "stated"},
        writer_agent=EXTRACTOR_AGENT,
    )
    apply_trust(entry, TrustFields(origin="meeting", people=people))
    dumped = entry.model_dump(mode="json")
    assert (dumped["owner"], dumped["owner_basis"], dumped["due"]) == (
        "Ann Lee",
        "stated",
        "2026-12-01",
    )
    assert "decision_maker" not in dumped and "decision_maker_basis" not in dumped


def test_a_search_hit_serves_the_people_and_leaves_them_out_on_another_row():
    from server.memory.api.models_search import _MemorySearchHit
    from server.memory.domain.decision_people import read_people

    hit = _MemorySearchHit(
        memory_key="beta-date",
        memory_type="decision",
        content_excerpt="ship Friday",
        distance=0.1,
        similarity=0.9,
    )
    people = read_people(
        {"decision_maker": "Ben", "decision_maker_basis": "asserted"}, writer_agent="agent-a"
    )
    apply_trust(hit, TrustFields(origin="recorded", people=people))
    dumped = hit.model_dump(mode="json")
    assert (dumped["decision_maker"], dumped["decision_maker_basis"]) == ("Ben", "asserted")
    assert "owner" not in dumped and "due" not in dumped
    other = _MemorySearchHit(
        memory_key="a-fact", memory_type="fact", content_excerpt="x", distance=0.5, similarity=0.5
    )
    assert not set(models_trust.PEOPLE_SERVED) & set(other.model_dump(mode="json"))


@pytest.mark.asyncio
async def test_a_read_of_the_people_alone_reads_no_edge(reads, records):
    mined, recorded = _row("a"), _row("b", agent="agent-a", cite=None)
    _with_edge(reads, mined, _edge(mined))
    records.by_ns[NS] = [
        _people_record(mined, owner="Ann Lee"),
        _people_record(recorded, owner="Ben"),
    ]
    got = await trust_fields(ORG, [mined, recorded], want=frozenset({"owner", "due"}))
    assert reads.edge_calls == reads.head_calls == 0
    assert reads.facts_calls == reads.record_calls == []
    assert [got[m].people.owner.name for m in ("id-a", "id-b")] == ["Ann Lee", "Ben"]
    # No origin was worked out, so none is set: a mined decision never reads `document`.
    assert {got[m].origin for m in ("id-a", "id-b")} == {""}
    entry = _list_entry("a")
    apply_trust(entry, got["id-a"])
    dumped = entry.model_dump(mode="json")
    assert dumped["owner"] == "Ann Lee" and "origin" not in dumped


def test_a_question_precedent_takes_the_people_of_its_decision_row():
    from server.memory.api.models_decision import DecisionRow
    from server.tasks.api.models_question import QuestionPrecedent

    row = DecisionRow(memory_key="k", owner="Ann Lee", owner_basis="stated", origin="recorded")
    view = QuestionPrecedent(memory_key="k", namespace=NS)
    apply_trust(view, row)
    dumped = view.model_dump(mode="json")
    assert (dumped["owner"], dumped["owner_basis"], dumped["origin"]) == (
        "Ann Lee",
        "stated",
        "recorded",
    )
    assert "decision_maker" not in dumped, "a decision with no maker named leaves it out"
    poll = QuestionPrecedent(memory_key="k", namespace=NS).model_dump(mode="json")
    assert not set(models_trust.PEOPLE_SERVED) & set(poll)


# ------------------------------------------------------------------ a kept version's people


def _record_columns(row: dict[str, Any], **fields: Any) -> dict[str, Any]:
    """The active record of `row`'s writer at its key as the records read selects it under
    either memory authority, holding `fields`."""
    return {
        "memory_key": row["memory_key"],
        "rid": "00000000-0000-4000-8000-00000000000a",
        "record_json": json.dumps({"outcome": "ship", **fields}),
        "valid_at": None,
        "created_at": SAID.replace(tzinfo=None),
        "identity_agent": row["agent"],
        "user_id": row["user_id"],
        "session_id": row["session_id"],
        "source_class": "",
        "version": 3,
        "proposed": False,
    }


@pytest.fixture(params=["clickhouse", "postgres"])
def stored_records(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch, reads: Any):
    """The active decision records the people read finds, read through
    `records.active_decision_records` in place of the scripted one `reads` sets, under the
    memory authority the case names: `rows` holds the record rows its statement answers,
    by key, whatever the request's label scope (a scope with no loader hides nothing)."""
    from server.core import pg
    from server.memory.store import records as records_store

    state = SimpleNamespace(rows=[])
    monkeypatch.setattr(
        decision_trust, "active_decision_records", records_store.active_decision_records
    )
    if request.param == "postgres":

        async def fetch(sql: str, *args: Any) -> list[dict[str, Any]]:
            assert "FROM loom.records r" in sql and "w.*" in sql, sql
            # The lateral join returns the writer's label columns even for an unlabelled row.
            writer = {
                "input_namespaces": [],
                "reach_removed": [],
                "label_set_id": 0,
                "derived_from_run": "",
            }
            return [r | writer for r in state.rows if r["memory_key"] in args[3]]

        monkeypatch.setattr(pg, "enabled", lambda: True)
        monkeypatch.setattr(pg, "fetch", fetch)
    else:

        async def query_all_sliced(ch: Any, sql: str, params: dict[str, Any], name: str) -> Any:
            assert "FROM loom.memory_records FINAL" in sql, sql
            return [r for r in state.rows if r["memory_key"] in params["keys"]]

        monkeypatch.setattr(records_store, "query_all_sliced", query_all_sliced)
        monkeypatch.setattr(records_store, "_default_client", lambda: object())
    return state


_EVERY_FIELD_OR_PEOPLE = pytest.mark.parametrize(
    "want", [None, frozenset({"owner"})], ids=["every_field", "people_alone"]
)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "want",
    [None, frozenset({"owner"}), frozenset({"owner_address"})],
    ids=["every_field", "people_alone", "addresses"],
)
@pytest.mark.parametrize("agent", [EXTRACTOR_AGENT, "agent-a"], ids=["mined", "recorded"])
@pytest.mark.parametrize("labelled", [True, False], ids=["labelled", "listed"])
async def test_a_kept_version_beside_a_shared_row_of_another_id_takes_none_of_its_people(
    reads,
    stored_records,
    monkeypatch: pytest.MonkeyPatch,
    want: frozenset[str] | None,
    agent: str,
    labelled: bool,
):
    """The caller is served a person's kept version of `beta-date` and, at its identity in
    the namespace, the shared row of another id, whose writer's active record names an
    owner no person confirmed. The kept version takes no lead or people from that record,
    whether the read serves every field (a mined kept version then takes the origin of its
    own citation, read with no time bound), the people fields alone or their addresses,
    which are looked up for the other row's people alone; the shared row of the other id
    takes them. The kept version carries its label entries, as a memory row does, or none,
    as a listed row comes, when its own head names them. Both rows are told apart by the
    one head read of the call. Fails when a key's active record serves every row at its
    identity whatever its id, or when a listed kept version is taken as no kept version."""
    from server.memory.domain.decision_people import PeopleAddresses

    looked_up: list[list[Any]] = []

    async def served_addresses(org: str, people: Any, *, timeout_s: Any) -> Any:
        looked_up.append(list(people))
        return [PeopleAddresses(owner="entity:person/0") for _ in people]

    monkeypatch.setattr(decision_trust, "served_addresses", served_addresses)
    row = _row(agent=agent)
    kept = _kept(reads, row, served=False, labelled=labelled)
    other = {**row, "memory_id": "id-other"}
    reads.shared[(ORG, *_key(row))] = LiveHead("id-other", ())
    stored_records.rows = [_record_columns(row, owner="Ana Ruiz", owner_basis="field")]
    got = await trust_fields(ORG, [other, kept], want=want)
    theirs = got["id-other"]
    assert theirs.people is not None and theirs.people.owner is not None
    assert theirs.people.owner.name == "Ana Ruiz"
    mine = got[kept["memory_id"]]
    assert mine.people is None and mine.people_class == ""
    assert mine.people_addresses is None
    assert (theirs.lead, mine.lead) == ((True, False) if want is None else (False, False))
    asked = [(ORG, *_key(row))] if labelled else sorted([(ORG, *_key(kept)), (ORG, *_key(row))])
    assert reads.shared_calls == [asked]
    if want is not None and "owner_address" in want:
        assert [[p.owner.name for p in page] for page in looked_up] == [["Ana Ruiz"]]
        assert theirs.people_addresses == PeopleAddresses(owner="entity:person/0")
    else:
        assert looked_up == []


@pytest.mark.asyncio
@_EVERY_FIELD_OR_PEOPLE
@pytest.mark.parametrize("shared", ["served", "hidden", "unread"])
async def test_a_kept_version_takes_the_people_of_its_shared_row_only_while_it_is_served(
    reads, stored_records, monkeypatch: pytest.MonkeyPatch, want: frozenset[str] | None, shared: str
):
    """A person's kept version of a decision a person recorded, read alone, keeps the
    shared row's id, and its writer's active record is the shared row's. It takes that
    record's people while the request is served the shared row, and none when the shared
    row is hidden from the request (even where the records read still finds its record,
    as one whose relabel did not reach it would be found) or its head read failed, which
    names itself in `degraded`. Fails when a kept version takes the record whatever the
    shared row's reach, or never takes it."""
    row = _row(agent="agent-a", cite=None)
    kept = _kept(reads, row, served=shared == "served")
    if shared == "unread":
        scripted = decision_trust.served_live_heads

        async def failing(keys: Any) -> Any:
            await scripted(keys)
            raise RuntimeError("down")

        monkeypatch.setattr(decision_trust, "served_live_heads", failing)
    stored_records.rows = [_record_columns(row, owner="Ana Ruiz")]
    with degradations.scoped() as noted:
        got = await trust_fields(ORG, [kept], want=want)
    people = got[kept["memory_id"]].people
    if shared == "served":
        assert people is not None and people.owner is not None
        assert people.owner.name == "Ana Ruiz"
    else:
        assert people is None
    assert reads.shared_calls == [[(ORG, *_key(row))]]
    assert any("decision_trust: shared_rows_unread" in n for n in noted) == (shared == "unread")


# --------------------------------------------- a high decision served without its value

_MINUTED_ID = "0b9c6f3e-5d0a-4c1e-9a43-1f6f2c7d8e90"
_PEOPLE = {
    "decision_maker": "Ana Ruiz",
    "decision_maker_basis": "stated",
    "owner": "Ben Lee",
    "owner_basis": "stated",
    "due": "2026-12-01",
    "due_basis": "stated",
}
# What a read that carries the decision's words serves of `_minuted`: who decided, who
# owns it, when it is due, and the flagged word.
_WORDS = ("Ana Ruiz", "Ben Lee", date(2026, 12, 1), ["18"])
_NO_WORDS: tuple[Any, ...] = (None, None, None, [])


def _minute(reads: Any, records: Any, stored: dict[str, Any]) -> None:
    """Makes `stored`, a decision's stored row, a mined meeting decision: its edge flags a
    word of its outcome, and its active record, which a copy wrote, names who decided, who
    owns it and when it is due."""
    flagged = _edge(stored, check_flags=(_flag(field="outcome", quote_index=None),))
    _with_edge(reads, stored, flagged)
    recorded = _people_record(stored, **_PEOPLE)._replace(source_class="external")
    records.by_ns = {stored["namespace"]: [recorded]}


def _minuted(reads: Any, records: Any, sensitivity: str) -> dict[str, Any]:
    """A mined meeting decision (`_minute`) stored with `sensitivity`, as a listing's
    statement reads its row."""
    row = {**_row(), **_HEAD_COLUMNS, "memory_id": _MINUTED_ID, "sensitivity": sensitivity}
    _minute(reads, records, row)
    return row


def test_the_head_read_of_a_located_decision_selects_its_sensitivity() -> None:
    """`apply_head_trust` reads a decision's sensitivity from its head (`guidance_heads`),
    and a head handed over without the column reads as `high`. Fails when the head read
    stops selecting `sensitivity`, or when a row Postgres stores without the field is
    decoded without it: every related or timeline decision would lose its people and
    check flags."""
    from server.memory.store import pg_memory
    from server.memory.store import reads as store_reads

    assert "sensitivity" in store_reads._GUIDANCE_COLUMNS
    assert pg_memory.decode_row({})["sensitivity"] == ""


def test_a_decision_served_without_its_words_is_no_people_lead() -> None:
    """A read that serves none of a `high` decision's people decides its guidance with
    none, and still lists the reviews the decision waits for, as its review queue row
    does. Fails when the trust fields such a read serves still say that no person
    confirmed its owner or decision maker (`lead`), so its `use_guidance` names
    `people_unconfirmed` of people the answer does not carry, or when they lose a review
    kind."""
    t = TrustFields(origin="meeting", lead=True, review_kinds=["people_lead"])
    told = decision_trust.facts_of(t)
    masked = decision_trust.without_words(t)
    served = decision_trust.facts_of(masked)
    assert told is not None and told.people_unconfirmed
    assert served is not None and not served.people_unconfirmed
    assert masked.review_kinds == ["people_lead"]


def _words(model: Any) -> tuple[Any, ...]:
    """The words of its decision `model` carries, in the order of `_WORDS`."""
    return (model.decision_maker, model.owner, model.due, [f.text for f in model.check_flags])


# The row model of each read that lists a `high` row without its value and writes no audit
# row, by its op.
_LISTINGS: dict[str, Any] = {
    "memory.list": _MemoryListEntry,
    "conflicts.list": _ConflictRow,
    "memory.inspect": InspectRow,
    "namespace.worklist": WorklistItem,
}


def _listed(op: str, sensitivity: str) -> Any:
    """A row of the listing `op` that names the class `derived` and holds no value."""
    model = _LISTINGS[op]
    blank = {"value": None} if "value" in model.model_fields else {}
    return model.model_construct(source_class="derived", sensitivity=sensitivity, **blank)


@pytest.mark.asyncio
@pytest.mark.parametrize("op", _LISTINGS)
async def test_a_listing_serves_no_people_and_no_check_flag_of_a_high_decision(reads, records, op):
    """A listing serves a `high` row without its value and writes no audit row. Fails
    when such a row carries its record's decision maker, owner or due date, or a check
    flag, whose `text` is a word of the decision; when it names the class of a record
    whose people it does not carry; or when it loses its origin or its confirmation,
    which hold no word of the decision."""
    row = _minuted(reads, records, "high")
    listed = _listed(op, "high")
    await apply_page_trust(ORG, [(listed, row)])
    assert _words(listed) == _NO_WORDS
    assert listed.source_class == "derived"
    assert (listed.origin, listed.confirmation.state) == ("meeting", "unconfirmed")
    dumped = listed.model_dump(mode="json", warnings=False)
    assert not decision_trust.PEOPLE_WIRE & dumped.keys()


@pytest.mark.asyncio
@pytest.mark.parametrize("op", _LISTINGS)
@pytest.mark.parametrize("sensitivity", ["", "low", "medium"])
async def test_a_listing_serves_the_people_and_check_flags_of_a_decision_that_is_not_high(
    reads, records, op, sensitivity
):
    """Fails when a decision that is not `high` loses its people, its check flags or its
    record's class on a listing, one whose row holds no value included: a `fields`
    whitelist leaves the value out, and a worklist item holds none."""
    row = _minuted(reads, records, sensitivity)
    listed = _listed(op, sensitivity)
    await apply_page_trust(ORG, [(listed, row)])
    assert _words(listed) == _WORDS
    assert listed.source_class == "external"


@pytest.mark.asyncio
@pytest.mark.parametrize("op", _LISTINGS)
async def test_a_row_handed_over_without_its_sensitivity_is_served_as_a_high_one(
    reads, records, op
):
    """Fails when a listing that hands the trust read a row without its `sensitivity`
    serves the decision's people, a check flag or its record's class on a row that holds
    no value: the read cannot tell that decision from a `high` one."""
    row = _minuted(reads, records, "")
    del row["sensitivity"]
    listed = _listed(op, "")
    await apply_page_trust(ORG, [(listed, row)])
    assert _words(listed) == _NO_WORDS
    assert (listed.source_class, listed.origin) == ("derived", "meeting")


@pytest.mark.asyncio
@pytest.mark.parametrize("want", [frozenset({"owner", "due"}), frozenset({"owner", "origin"})])
async def test_a_listing_that_asks_for_a_high_decisions_people_is_served_none(reads, records, want):
    """A `fields` whitelist that names the people fields, alone or beside another trust
    field. Fails when naming a people field serves it on a `high` row listed without its
    value, or names the record's class there."""
    row = _minuted(reads, records, "high")
    listed = _listed("memory.list", "high")
    await apply_page_trust(ORG, [(listed, row)], want=want)
    assert (listed.decision_maker, listed.owner, listed.due) == (None, None, None)
    assert listed.source_class == "derived"
    assert listed.origin == ("meeting" if "origin" in want else None)


@pytest.mark.asyncio
async def test_a_read_that_serves_a_high_decisions_value_serves_its_people_and_check_flags(
    reads, records
):
    """`memory.evidence` serves a `high` row's value and writes an audit row for the read.
    Fails when a read that serves the value the people and the flagged words belong to
    is served without them, as a listing is."""
    from server.memory.api.models_lifecycle import MemoryEvidenceOutput

    row = _minuted(reads, records, "high")
    out = MemoryEvidenceOutput(found=True, value="Ship the beta on the 18th")
    await apply_page_trust(ORG, [(out, row)], serves_high_value=True)
    assert _words(out) == _WORDS
    assert out.source_class == "external"


@pytest.mark.asyncio
async def test_a_model_that_holds_a_text_takes_no_people_of_a_high_decision_from_a_page(
    reads, records
):
    """The read says whether it serves the value and audits a `high` row
    (`serves_high_value`); the served model's fields do not. Fails when a model that holds
    a text in `value` for a `high` row takes the decision's people or a check flag from a
    page's trust read."""
    from server.memory.api.models_lifecycle import MemoryEvidenceOutput

    row = _minuted(reads, records, "high")
    out = MemoryEvidenceOutput(found=True, value="Ship the beta on the 18th")
    await apply_page_trust(ORG, [(out, row)])
    assert _words(out) == _NO_WORDS


@pytest.mark.asyncio
async def test_a_related_or_timeline_decision_whose_head_reads_high_serves_no_people(
    reads, records
):
    """`memory.related` and `memory.timeline` list no `high` row, and read a decision's
    head before its trust fields (`apply_head_trust`). A row labelled `high` after their
    statement located it reads `high` at that head read. Fails when such a hit or entry
    carries its record's people, a check flag or the record's class."""
    row = _minuted(reads, records, "")
    head = {k: row[k] for k in ("memory_id", "source_resource_id", *_HEAD_COLUMNS)}
    reads.head_rows = {(ORG, *_key(row)): {**head, "sensitivity": "high"}}
    located = {k: row[k] for k in ("namespace", "agent", "user_id", "session_id", "memory_key")}
    related = _MemoryRelatedHit(
        memory_key=row["memory_key"],
        memory_type="decision",
        content_excerpt="x",
        overlap_count=1,
        shared_entities=["beta"],
    )
    timeline = _MemoryTimelineEntry(
        memory_key=row["memory_key"],
        memory_type="decision",
        content_excerpt="x",
        created_at=SAID,
        namespace=NS,
    )
    for served in (related, timeline):
        await apply_head_trust(ORG, [(served, {**located, "memory_type": "decision"})])
        assert _words(served) == _NO_WORDS
        assert (served.source_class, served.origin) == ("", "meeting")


@pytest.mark.asyncio
@pytest.mark.parametrize("order", ["score", "recency"])
@pytest.mark.parametrize("fields", [[], ["owner", "decision_maker", "due", "check_flags"]])
async def test_memory_list_serves_no_people_of_a_high_decision_in_either_order(
    reads, records, monkeypatch, fields, order
):
    """`memory.list` over a store that lists one `high` decision: by recency its handler
    builds the entry of the `MemoryRow` listed (`query._handle_memory_list`), by score of
    its statement's row (`query._score_entries`), and each hands both to the page's trust
    read. Fails when either order serves the decision with its people or a check flag,
    whole or under `fields` that name them, or lists it without its key, id, type or
    sensitivity."""
    from server.memory import store as memory_repo
    from server.memory.api.models_crud import MemoryListInput
    from server.memory.app import query
    from server.memory.store import MemoryRow

    async def nothing(*_: Any, **__: Any) -> None:
        return None

    monkeypatch.setattr(query.labels, "view_of", nothing)
    monkeypatch.setattr(query, "mark_protected", nothing)
    stored = {**_minuted(reads, records, "high"), "org": ORG, "source_class": "derived"}
    stored |= {"value": json.dumps("Ship the beta on the 18th"), "created_at": SAID}
    # Selected by the score statement; the entry reads them for `expired`.
    stored |= {"expires_at": None, "on_expire": "", "tombstoned_at": None}
    asked = MemoryListInput(org=ORG, namespace=NS, agent="*", fields=fields)
    head = MemoryRow(
        **{k: v for k, v in stored.items() if k in MemoryRow.model_fields},
        confidence=1,
        version=1,
    )

    async def listed(*_: Any, **__: Any) -> list[MemoryRow]:
        return [head]

    async def one(*_: Any, **__: Any) -> int:
        return 1

    async def no_refs(*_: Any, **__: Any) -> dict[str, Any]:
        return {}

    # The namespace as the recency list reads it: the one row, at a version that stays.
    monkeypatch.setattr(memory_repo, "list_by_namespace", listed)
    monkeypatch.setattr(memory_repo, "count_by_namespace", one)
    monkeypatch.setattr(memory_repo, "namespace_version", one)
    monkeypatch.setattr(query, "_instruction_refs", no_refs)
    query.reset_list_counts_cache()
    if order == "score":
        (entry,) = await query._score_entries(asked, [stored], {}, code_states=False)
    else:
        (entry,) = (await query._handle_memory_list(asked, None)).entries
    assert _words(entry) == _NO_WORDS
    assert (entry.origin, entry.source_class) == ("meeting", "derived")
    assert not decision_trust.PEOPLE_WIRE & entry.model_dump(mode="json").keys()
    assert (entry.memory_key, entry.memory_id) == ("beta-date", _MINUTED_ID)
    assert (entry.memory_type, entry.sensitivity) == ("decision", "high")
    assert (entry.value, entry.value_truncated) == (None, True)


@pytest.mark.asyncio
@pytest.mark.parametrize("order", ["score", "recency"])
@pytest.mark.parametrize("sensitivity", ["high", "medium", ""])
async def test_memory_list_serves_no_people_tag_of_a_high_decision_in_either_order(
    reads, records, monkeypatch, sensitivity, order
):
    """A people tag names the decision's owner or decision maker, and a list serves a
    `high` decision without its value. Fails when either order of `memory.list` serves a
    people tag of a `high` decision, drops one of its other tags, or drops a tag of a
    decision that is not `high`."""
    from server.memory import store as memory_repo
    from server.memory.api.models_crud import MemoryListInput
    from server.memory.app import query
    from server.memory.store import MemoryRow

    async def nothing(*_: Any, **__: Any) -> None:
        return None

    monkeypatch.setattr(query.labels, "view_of", nothing)
    monkeypatch.setattr(query, "mark_protected", nothing)
    # With a known outcome, so the trust read asks no directory whether the owner left.
    known = "decision:outcome-known"
    tags = ["decision", "decision:owner:kb", "deploy", "Decision:Maker:ka", known]
    stored = {**_minuted(reads, records, sensitivity), "org": ORG, "source_class": "derived"}
    stored |= {"value": json.dumps("Ship the beta on the 18th"), "created_at": SAID}
    stored |= {"expires_at": None, "on_expire": "", "tombstoned_at": None, "tags": tags}
    asked = MemoryListInput(org=ORG, namespace=NS, agent="*")
    head = MemoryRow(
        **{k: v for k, v in stored.items() if k in MemoryRow.model_fields},
        confidence=1,
        version=1,
    )

    async def listed(*_: Any, **__: Any) -> list[MemoryRow]:
        return [head]

    async def one(*_: Any, **__: Any) -> int:
        return 1

    async def no_refs(*_: Any, **__: Any) -> dict[str, Any]:
        return {}

    monkeypatch.setattr(memory_repo, "list_by_namespace", listed)
    monkeypatch.setattr(memory_repo, "count_by_namespace", one)
    monkeypatch.setattr(memory_repo, "namespace_version", one)
    monkeypatch.setattr(query, "_instruction_refs", no_refs)
    query.reset_list_counts_cache()
    if order == "score":
        (entry,) = await query._score_entries(asked, [stored], {}, code_states=False)
    else:
        (entry,) = (await query._handle_memory_list(asked, None)).entries
    served = ["decision", "deploy", known] if sensitivity == "high" else tags
    assert entry.tags == served
    assert entry.sensitivity == sensitivity
