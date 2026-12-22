"""A meeting's participants on `knowledge.get`: a read serves each once, on its first
pages, and a later page serves none and counts them in `participant_count`. Over MCP a
copied meeting of `MAX_PARTICIPANTS` participants is walked by `cut.next` to its end at the
default transport ceiling, a namespace admin's read with their emails too; over HTTP with
no budget it is served whole. A budget with no room for the longest participant left
beside a page of text is refused for one that serves a page, and a walk at it reaches the
end. A read of a span that holds no text continues by the participant offset alone,
which tells each later page from a first page. A continuation that names no participant
offset, as a build that served the participants on every page names it, serves none.
`fields` that leave `discussion` out page no participant, and `fields` that leave
`content` out page them with no text."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.auth import authz
from server.code.domain.units import reply_chars
from server.core.read_envelope import ReplyBudget, bind_budget, continues
from server.knowledge.api.models_discussion import DiscussionDocument, DiscussionParticipant
from server.knowledge.api.models_knowledge import KnowledgeGetInput, KnowledgeGetOutput
from server.knowledge.app import discussion_hits, document_reads, source_access
from server.knowledge.domain import fetch_page
from server.knowledge.domain.discussion import Participant, TurnMap
from server.knowledge.domain.fetch_page import PAGE_MARGIN_CHARS, PAGE_MIN_CHARS
from server.knowledge.domain.transcript_upload import MAX_PARTICIPANTS
from server.knowledge.store import documents
from server.memory.domain import prompt_fence
from server.settings import settings
from server.transport import mcp_tools
from server.transport.reply_budget import reply_budget
from tests.unit.test_untrusted_fence import (
    _MEETING,
    Caller,
    _claude_code,
    _copied_document,
    _meeting_text,
    _sent_size,
)

_ASKED = {"source_uri": _MEETING, "namespace": "team"}


def _names(count: int) -> list[str]:
    return [f"Participant {n}" for n in range(count)]


def _walk(call: Caller, arguments: dict[str, Any]) -> list[dict[str, Any]]:
    """The pages a Claude Code walk of `loom_fetch` reads: the first, then each page its
    predecessor's `cut.next` names, as given, until a page names none."""
    pages: list[dict[str, Any]] = []
    try:
        while len(pages) < 60:
            page = call("loom_fetch", arguments)
            assert not page.get("isError"), page["structuredContent"]
            pages.append(page)
            cut = page["structuredContent"].get("cut")
            if cut is None:
                return pages
            assert cut["next"]["arguments"]["op"] == "knowledge.get"
            arguments = cut["next"]["arguments"]["arguments"]
    finally:
        mcp_tools._INSTRUCTED.clear()
    raise AssertionError("the walk did not end")


def _unfenced(value: str | None) -> str | None:
    return None if value is None else prompt_fence.fence_parts(value)[1]


def _served(pages: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], str]:
    """The participants the pages serve, in order and unfenced, and the text they join to."""
    people = [
        {"name": _unfenced(p["name"]), "email": _unfenced(p.get("email"))}
        for page in pages
        for p in page["structuredContent"]["discussion"].get("participants", [])
    ]
    # MCP leaves an empty field out: a page past the end of the text carries no `content`.
    text = "".join(_unfenced(page["structuredContent"].get("content")) or "" for page in pages)
    return people, text


def _check_walk(pages: list[dict[str, Any]], count: int, ceiling: int) -> list[dict[str, Any]]:
    """Every page fits `ceiling` and counts `count` participants; the pages that serve
    participants lead the walk, each beside a page of text (`PAGE_MIN_CHARS` as measured,
    cut at a line break in its second half), so each continuation reads on past the text
    the page before served, as `read_envelope.continues` tells a later page by; the last
    page alone is complete. The participants served."""
    sent = [page["structuredContent"] for page in pages]
    assert all(_sent_size(page) <= ceiling for page in pages)
    assert all(s["cut"]["next"]["arguments"]["arguments"]["reply_offset"] > 0 for s in sent[:-1])
    assert all(s["discussion"]["participant_count"] == count for s in sent)
    holding = [bool(s["discussion"].get("participants")) for s in sent]
    assert holding == sorted(holding, reverse=True)  # once a page serves none, none after do
    texts = [_served([page])[1] for page, held in zip(pages[:-1], holding, strict=False) if held]
    assert all(len(text) >= PAGE_MIN_CHARS // 2 for text in texts)
    assert [s["complete"] for s in sent] == [False] * (len(sent) - 1) + [True]
    return _served(pages)[0]


def test_a_copied_meeting_of_the_most_participants_is_walked_to_its_end_over_mcp(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """At the default transport ceiling the first pages of a copied meeting of
    `MAX_PARTICIPANTS` participants, their names fenced, serve each participant once, in
    order, each beside a page of text, and the pages after serve none; every page fits the
    ceiling and the walk joins to the text. With the participants on every page, the
    first page was refused as the ceiling's."""
    text = _meeting_text(2_000)
    _copied_document(monkeypatch, text, people=MAX_PARTICIPANTS)
    pages = _walk(_claude_code(monkeypatch), dict(_ASKED))
    people = _check_walk(pages, MAX_PARTICIPANTS, settings.mcp_reply_max_chars)
    assert [p["name"] for p in people] == _names(MAX_PARTICIPANTS)
    assert _served(pages)[1] == text
    first = pages[0]["structuredContent"]
    assert 0 < len(first["discussion"]["participants"]) < MAX_PARTICIPANTS
    assert first["discussion"]["participants"][0]["name"].startswith("<<data name ")
    served = _unfenced(first["content"])
    assert served and text.startswith(served)
    assert first["cut"]["remaining"] == len(text) - len(served)
    assert len(pages) > 3


@pytest.mark.parametrize(
    ("text", "span"),
    [
        ("", {}),
        (_meeting_text(40), {"chars": {"start": 300, "end": 300}}),
        (_meeting_text(40), {"chars": {"start": 10_000}}),
        (_meeting_text(40), {"lines": {"start": 50, "end": 60}}),
    ],
    ids=["empty text", "chars ending at their start", "chars past the end", "lines past the last"],
)
def test_a_read_of_an_empty_span_continues_by_its_participant_offset(
    monkeypatch: pytest.MonkeyPatch, text: str, span: dict[str, Any]
) -> None:
    """A read whose span holds no text serves the participants alone: each `cut.next`
    names a `reply_offset` of 0, which names no position, and the participant offset, by
    which `read_envelope.continues` tells the page it reads from a first page, as the
    per-document read count (`documents.agent_opens`) does. The walk serves each
    participant once, in order, every page within the ceiling; the read of an empty text
    is complete on its last page."""
    _copied_document(monkeypatch, text, people=MAX_PARTICIPANTS)
    pages = _walk(_claude_code(monkeypatch), {**_ASKED, **span})
    sent = [page["structuredContent"] for page in pages]
    calls = [{**_ASKED, **span}] + [s["cut"]["next"]["arguments"]["arguments"] for s in sent[:-1]]
    asked = [KnowledgeGetInput.model_validate({"org": "acme", **call}) for call in calls]
    assert len(pages) > 1
    assert [(a.reply_offset or 0, continues(a)) for a in asked] == [(0, False)] + [(0, True)] * (
        len(pages) - 1
    )
    assert all(_sent_size(page) <= settings.mcp_reply_max_chars for page in pages)
    assert all(s["discussion"]["participant_count"] == MAX_PARTICIPANTS for s in sent)
    people, served = _served(pages)
    assert [p["name"] for p in people] == _names(MAX_PARTICIPANTS) and served == ""
    assert [s["complete"] for s in sent] == [False] * (len(sent) - 1) + [text == ""]


def _admin_read(
    monkeypatch: pytest.MonkeyPatch, text: str, count: int, *, topic: str = "Standup"
) -> list[Participant]:
    """`knowledge.get` of `_MEETING` reads a transcript copied from outside Loom whose turn
    map holds `count` participants with emails and `topic`, the document's title too, for a
    caller with the admin role on its namespace, its marks, drafts and rules read as none.
    The participants."""
    people = [
        Participant(
            name=f"Participant {n}", email=f"participant.{n}@north-gate.example.com", store_id=""
        )
        for n in range(count)
    ]
    tm = TurnMap(
        kind="meeting",
        item_type="",
        item_time=None,
        time_precision="turn",
        recording_start=None,
        recording_link="",
        topic=topic,
        participants=tuple(people),
        turns=(),
        low_confidence=(),
        confidence_available=False,
    )
    row = documents.DocumentRow(
        org="acme",
        namespace="team",
        source_uri=_MEETING,
        doc_id="22222222-2222-4222-8222-222222222222",
        content=text,
        title=topic,
        metadata='{"ingested_format": "transcript"}',
        version=1,
        revision=1,
        ingested_at=datetime(2026, 1, 5, tzinfo=UTC),
        source_class="imported",
    )
    monkeypatch.setattr(discussion_hits, "turn_map_of", AsyncMock(return_value=tm))
    monkeypatch.setattr(authz, "row_reach", AsyncMock(return_value=["team"]))
    monkeypatch.setattr(
        source_access, "prepare", AsyncMock(return_value=SimpleNamespace(marked=False))
    )
    monkeypatch.setattr(documents, "get_one", AsyncMock(return_value=row))
    return people


def test_an_admin_s_read_of_the_most_participants_with_their_emails_is_walked_to_its_end(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A namespace admin is served each participant's email, which makes each one longer:
    the walk over MCP at the default ceiling takes more pages of participants, serves each
    with its email once, and still fits every page and reaches the end of the text."""
    text = _meeting_text(500)
    held = _admin_read(monkeypatch, text, MAX_PARTICIPANTS)
    pages = _walk(_claude_code(monkeypatch), dict(_ASKED))
    people = _check_walk(pages, MAX_PARTICIPANTS, settings.mcp_reply_max_chars)
    assert people == [{"name": p.name, "email": p.email} for p in held]
    assert _served(pages)[1] == text
    assert sum(bool(_served([page])[0]) for page in pages) > 2


def test_an_admin_s_read_of_the_discussion_alone_is_measured_no_shorter_than_sent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`fields: ["discussion"]` over MCP of a meeting with no topic or title, for an admin:
    no field of a page's skeleton is fenced, but each page sends fenced participants and so
    the line that says what the fences mean. Each page's measure, the skeleton's
    (`_without_text`) and that of the participants it holds (`_participant_chars`), is
    never below what the page sends, and the walk serves each participant with its email
    once. Measured without that line, the first page's measure was below what it sent."""
    held = _admin_read(monkeypatch, "", MAX_PARTICIPANTS, topic="")
    skeletons: list[int] = []
    costs: list[list[int]] = []
    without, participant_chars = document_reads._without_text, document_reads._participant_chars

    def measured_skeleton(*args: Any, **kwargs: Any) -> int:
        skeletons.append(without(*args, **kwargs))
        return skeletons[-1]

    def measured_people(*args: Any, **kwargs: Any) -> list[int]:
        costs.append(participant_chars(*args, **kwargs))
        return costs[-1]

    monkeypatch.setattr(document_reads, "_without_text", measured_skeleton)
    monkeypatch.setattr(document_reads, "_participant_chars", measured_people)
    pages = _walk(_claude_code(monkeypatch), {**_ASKED, "fields": ["discussion"]})
    assert len(pages) > 2 and len(skeletons) == len(costs) == len(pages)
    for page, skeleton, cost in zip(pages, skeletons, costs, strict=True):
        kept = len(page["structuredContent"]["discussion"]["participants"])
        assert skeleton + sum(cost[:kept]) >= _sent_size(page)
    assert _served(pages)[0] == [{"name": p.name, "email": p.email} for p in held]


def test_an_admin_s_read_over_http_with_no_budget_serves_the_meeting_whole(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """HTTP without `reply_chars` binds no budget: one answer serves every participant with
    their email, the whole text and no cut."""
    text = _meeting_text(500)
    held = _admin_read(monkeypatch, text, MAX_PARTICIPANTS)
    asked = KnowledgeGetInput.model_validate({"org": "acme", **_ASKED})

    async def over_http() -> KnowledgeGetOutput:
        with bind_budget(reply_budget(None, None, mcp=False)):  # as `http.py` binds it
            return await document_reads.handle_knowledge_get(asked)

    page = asyncio.run(over_http())
    assert page.discussion is not None
    assert page.discussion.participant_count == MAX_PARTICIPANTS
    assert [(p.name, p.email) for p in page.discussion.participants] == [
        (p.name, p.email) for p in held
    ]
    assert page.content == text and page.cut is None and page.complete is True


async def _read(budget: int, **fields: Any) -> KnowledgeGetOutput:
    """One call over HTTP under its own `reply_chars` of `budget`."""
    asked = KnowledgeGetInput.model_validate(
        {"org": "acme", **_ASKED, "reply_chars": budget, **fields}
    )
    with bind_budget(ReplyBudget(budget, "call")):
        return await document_reads.handle_knowledge_get(asked)


def test_the_first_page_serves_the_participants_and_the_pages_after_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A meeting whose participants fit the first page with text is served them there
    alone: each page its `cut.next` reads serves none and counts them, and the pages join
    to the text."""
    text = _meeting_text(1_500)
    _copied_document(monkeypatch, text, people=50)

    async def chain() -> list[KnowledgeGetOutput]:
        pages = [await _read(20_000)]
        while (cut := pages[-1].cut) is not None and cut.next is not None:
            assert "reply_participant_offset" not in cut.next.arguments
            pages.append(await _read(20_000, **cut.next.arguments))
        return pages

    pages = asyncio.run(chain())
    assert len(pages) > 2
    meetings = [p.discussion for p in pages]
    assert all(m is not None and m.participant_count == 50 for m in meetings)
    assert [len(m.participants) for m in meetings if m is not None] == [50] + [0] * (len(pages) - 1)
    assert "".join(p.content or "" for p in pages) == text
    assert all(reply_chars(p.model_dump(mode="json")) <= 20_000 for p in pages)


def test_a_continuation_that_names_no_participant_offset_serves_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A `cut.next` of a build that served every participant on each page names
    `reply_offset` and `reply_set` alone, and its first page served them all: the page it
    reads serves none, counts them and reads the text on from its offset."""
    text = _meeting_text(1_500)
    _copied_document(monkeypatch, text, people=50)
    first = asyncio.run(_read(20_000))
    assert first.cut is not None and first.cut.next is not None
    older = {k: first.cut.next.arguments[k] for k in ("reply_offset", "reply_set")}
    page = asyncio.run(_read(20_000, **older))
    assert page.discussion is not None
    assert (page.discussion.participants, page.discussion.participant_count) == ([], 50)
    assert page.range is not None and page.range.char_start == older["reply_offset"]


def test_a_turns_page_after_the_first_serves_no_participants() -> None:
    """A page of turns read by `turns_cursor` continues a read whose first page served the
    participants, as a page `cut.next` reads without a participant offset does; the first
    page and one that names the offset serve them from where the read stands."""
    people = [DiscussionParticipant(name=name) for name in _names(5)]
    output = KnowledgeGetOutput(
        found=True,
        source_uri=_MEETING,
        discussion=DiscussionDocument(
            kind="meeting", time_precision="turn", participants=people, participant_count=5
        ),
    )

    def held(**fields: Any) -> tuple[list[DiscussionParticipant], int]:
        asked = KnowledgeGetInput.model_validate({"org": "acme", **_ASKED, **fields})
        return document_reads._page_participants(output, asked)

    assert held() == (people, 0)
    assert held(include_turns=True) == (people, 0)
    assert held(include_turns=True, turns_cursor="c") == ([], 5)
    assert held(reply_offset=0) == (people, 0)  # names no position: a first page
    assert held(reply_offset=40) == ([], 5)
    assert held(reply_offset=0, reply_participant_offset=3) == (people[3:], 3)
    with pytest.raises(ValueError, match="reply_participant_offset continues a page"):
        held(reply_participant_offset=3)


def test_a_read_whose_fields_leave_out_the_discussion_holds_no_room_for_participants(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`fields` that leave `discussion` out send no participant: a page of a copied meeting
    of `MAX_PARTICIPANTS` participants is measured, paged and refused as a document's with
    none. Its text, which fits one page over MCP, is served whole with no cut, and a
    budget with room for a page of text but not the longest participant serves it too."""
    text = _meeting_text(100)
    _copied_document(monkeypatch, text, people=MAX_PARTICIPANTS)
    call = _claude_code(monkeypatch)
    try:
        page = call("loom_fetch", {**_ASKED, "fields": ["content"]})["structuredContent"]
    finally:
        mcp_tools._INSTRUCTED.clear()
    assert "discussion" not in page and "cut" not in page
    assert (_unfenced(page["content"]), page["complete"]) == (text, True)
    _long_named(monkeypatch, _meeting_text(400))
    try:
        page = call("loom_fetch", {**_ASKED, "fields": ["content"], "reply_chars": 4_000})
    finally:
        mcp_tools._INSTRUCTED.clear()
    sent = page["structuredContent"]
    assert not page.get("isError") and "discussion" not in sent
    assert "reply_participant_offset" not in sent["cut"]["next"]["arguments"]["arguments"]


def test_a_read_whose_fields_leave_out_the_content_holds_the_participants_that_fit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`fields` that leave `content` out serve the rest of the span as one page, which
    holds the participants left that fit: all 50 under 20,000, so no cut, and the read is
    complete."""
    _copied_document(monkeypatch, _meeting_text(1_500), people=50)
    page = asyncio.run(_read(20_000, fields=["discussion"]))
    assert page.discussion is not None
    assert [p.name for p in page.discussion.participants] == _names(50)
    assert (page.cut, page.complete) == (None, True)
    assert "content" not in page.model_dump(mode="json")


def test_a_read_of_the_discussion_alone_walks_the_most_participants_over_mcp(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`fields: ["discussion"]` over MCP at the default ceiling, of a copied meeting of
    `MAX_PARTICIPANTS` participants whose fenced names pass it: the first page covers the
    whole span with no text sent and as many participants as fit, with none of the room
    kept for text, and each page its `cut.next` reads holds the next of them from the
    span's end, a later page as `read_envelope.continues` tells it. Each participant is
    served once, in order, every page within the ceiling, and the last page alone is
    complete. Sent whole on one page, the reply was refused as the ceiling's."""
    text = _meeting_text(2_000)
    _copied_document(monkeypatch, text, people=MAX_PARTICIPANTS)
    asked = {**_ASKED, "fields": ["discussion"]}
    pages = _walk(_claude_code(monkeypatch), asked)
    sent = [page["structuredContent"] for page in pages]
    calls = [asked] + [s["cut"]["next"]["arguments"]["arguments"] for s in sent[:-1]]
    inputs = [KnowledgeGetInput.model_validate({"org": "acme", **call}) for call in calls]
    assert len(pages) > 1 and all("content" not in s for s in sent)
    assert all(_sent_size(page) <= settings.mcp_reply_max_chars for page in pages)
    assert [continues(i) for i in inputs] == [False] + [True] * (len(pages) - 1)
    assert all(i.reply_offset == len(text) and i.fields == ["discussion"] for i in inputs[1:])
    assert [p["name"] for p in _served(pages)[0]] == _names(MAX_PARTICIPANTS)
    assert all(s["discussion"]["participant_count"] == MAX_PARTICIPANTS for s in sent)
    assert [s["complete"] for s in sent] == [False] * (len(sent) - 1) + [True]


def _long_named(monkeypatch: pytest.MonkeyPatch, text: str) -> None:
    """A copied meeting of 12 participants whose names grow, outside ASCII, so the last is
    the longest and costs most as the reply is measured."""
    _copied_document(monkeypatch, text, people=12)
    named = DiscussionDocument(
        kind="meeting",
        time_precision="turn",
        participants=[DiscussionParticipant(name="Ana " + "é" * (17 * n)) for n in range(12)],
        participant_count=12,
    )

    async def discussion(*_args: object) -> tuple[DiscussionDocument, None]:
        return named.model_copy(deep=True), None

    monkeypatch.setattr(document_reads, "_discussion", discussion)


def test_a_page_that_sends_no_text_keeps_no_room_for_it(monkeypatch: pytest.MonkeyPatch) -> None:
    """A page whose `fields` leave `content` out fills the room the rest of the reply leaves
    with participants, 8 of 10 at 100 characters each in 850, and covers the rest of the
    span; a page that sends its text keeps a page of it (`PAGE_MIN_CHARS`) out of that
    room, so it holds 5. Served whole, the first page held all 10."""
    people = [DiscussionParticipant(name=name) for name in _names(10)]
    output = KnowledgeGetOutput(
        found=True,
        source_uri=_MEETING,
        discussion=DiscussionDocument(
            kind="meeting", time_precision="turn", participants=people, participant_count=10
        ),
    )
    monkeypatch.setattr(document_reads, "_without_text", lambda *_a, **_k: 1_000)
    monkeypatch.setattr(document_reads, "_participant_chars", lambda _o, sent, **_k: [100] * 10)
    budget = ReplyBudget(1_000 + PAGE_MARGIN_CHARS + 850, "call")  # room for eight
    asked = KnowledgeGetInput.model_validate({"org": "acme", **_ASKED})
    text = _meeting_text(100)
    req = fetch_page.PageRequest(0, len(text))

    def planned(keep: frozenset[str] | None) -> tuple[int, int]:
        output._projection = keep
        page, kept = document_reads._planned(text, req, budget, output, asked, people)
        return page.end, kept

    assert planned(frozenset({"discussion"})) == (len(text), 8)
    end, kept = planned(None)
    assert end < len(text) and kept == (850 - PAGE_MIN_CHARS) // 100 == 5


def test_a_budget_short_of_the_longest_participant_left_names_one_a_walk_ends_at(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A budget with room for the first participants but not the longest one left is
    refused before any page, as the call's, for the least budget with room for that one:
    a walk at it serves every participant once and joins to the text, each page within
    it. Refused for the first participant alone, a page of the first ones was served and
    the walk refused at the longest."""
    text = _meeting_text(120)
    _long_named(monkeypatch, text)
    call = _claude_code(monkeypatch)
    try:
        refused = call("loom_fetch", {**_ASKED, "reply_chars": 4_000})
    finally:
        mcp_tools._INSTRUCTED.clear()
    assert refused["isError"] is True
    error = refused["structuredContent"]
    assert (error["reason"], error["bound_by"]) == ("reply_budget_too_small", "call")
    least = error["min_reply_chars"]
    assert least > 4_000
    pages = _walk(call, {**_ASKED, "reply_chars": least})
    people = _check_walk(pages, 12, least)
    assert [p["name"] for p in people] == ["Ana " + "é" * (17 * n) for n in range(12)]
    assert _served(pages)[1] == text
