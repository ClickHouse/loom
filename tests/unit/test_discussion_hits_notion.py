"""A hit in a page store's page: a page holding a meeting's notes is a meeting, so a hit in
its transcript names the speaker; a hit in any other page names no one, though the page
has a map of its blocks' authors."""

from __future__ import annotations

from typing import Any

from server.knowledge.domain.discussion import Participant
from tests.unit.test_discussion_hits import _attach, _hit, _map, _row, _turn
from tests.unit.test_discussion_hits import stored as stored  # the fixture

MEETING_PAGE = "https://pages.example.com/Weekly-sync-11111111"
PLAIN_PAGE = "https://pages.example.com/Runbook-22222222"
SECTION = {"offset_start_ms": None, "offset_end_ms": None, "said_at": None, "recording_file": 0}
ANA = Participant("", "", "a0000001-aaaa-4aaa-8aaa-000000000001", store_kind="notion")


def _page_map(item_type: str) -> Any:
    turns = [
        _turn(1, "", start=0, end=40, speaker_ref=0, author_kind="person", **SECTION),
        _turn(2, "Summary", start=60, end=100, author_kind="agent", **SECTION),
        _turn(3, "Ana", start=120, end=160, author_kind="person", **SECTION),
        _turn(4, "Bo", start=162, end=200, author_kind="person", **SECTION),
    ]
    return _map(
        turns,
        item_type=item_type,
        time_precision="section",
        recording_start=None,
        recording_files=0,
        participants=(ANA,),
    )


def test_a_hit_in_a_meeting_page_s_transcript_names_its_speaker(stored: dict[str, Any]) -> None:
    meta = {"source_kind": "notion", "source_item_type": "meeting_transcript"}
    stored["rows"][("team", MEETING_PAGE)] = _row("team", MEETING_PAGE, meta, title="Weekly")
    stored["maps"][("team", MEETING_PAGE, 2)] = _page_map("meeting_transcript")
    hit = _hit(125, 30, uri=MEETING_PAGE)
    hit._discussion_kind = None  # read from the page's row
    _attach([hit])
    d = hit.discussion
    assert d is not None and d.kind == "meeting" and d.time_precision == "section"
    assert d.speakers == ["Ana"] and [t.turn_id for t in d.turns] == [3]
    assert d.offset_text == ""


def test_a_hit_in_a_page_that_is_no_meeting_names_no_one(stored: dict[str, Any]) -> None:
    meta = {"source_kind": "notion", "source_item_type": "other_document"}
    stored["rows"][("team", PLAIN_PAGE)] = _row("team", PLAIN_PAGE, meta, title="Runbook")
    stored["maps"][("team", PLAIN_PAGE, 2)] = _page_map("other_document")
    hit = _hit(125, 30, uri=PLAIN_PAGE)
    hit._discussion_kind = None
    _attach([hit])
    assert hit.discussion is None
    # The page's map is never read for a hit.
    assert stored["map_reads"] == [[]]
