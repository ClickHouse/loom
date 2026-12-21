"""`knowledge.get` with `machine_authored="exclude"`: the turns bots or agents wrote are
cut from a chat's text through the hidden-passage cut (`provenance.without_ranges`), the
map read once and shared with `discussion`, and a document with no map to cut by is
served without its text when a machine wrote it."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from typing import Any

import pytest

from server.knowledge.app import discussion_hits, document_reads
from server.knowledge.domain import provenance
from server.knowledge.domain.discussion import Turn, TurnMap
from server.knowledge.domain.hidden_text import Served, ServedPassage
from server.knowledge.store.documents import DocumentRow

# Stored text: four parts of five characters, each with its separator.
STORED = "AAAA|BBBB|CCCC|DDDD"
WHEN = datetime(2031, 3, 4, 10, 0, tzinfo=UTC)


def _passage(start: int, end: int) -> ServedPassage:
    return ServedPassage("sha", "hidden", "[hidden]", "body", start, end, excluded=False)


def _served(text: str = STORED, *, passages=(), cuts=()) -> Served:
    return Served(text, len(cuts), tuple(passages), stale=False, cuts=tuple(cuts))


def test_a_range_is_cut_from_text_with_no_cut_yet() -> None:
    got = provenance.without_ranges(_served(), [(5, 10)])
    assert (got.text, got.cuts) == ("AAAA|CCCC|DDDD", ((5, 10),))


def test_ranges_before_and_after_are_cut() -> None:
    got = provenance.without_ranges(_served(), [(0, 5), (15, 19)])
    assert (got.text, got.cuts) == ("BBBB|CCCC|", ((0, 5), (15, 19)))


def test_a_range_past_a_hidden_cut_moves_onto_the_served_text() -> None:
    # "AAAA|" is hidden: the served text starts at "BBBB", and "DDDD" is a passage in it.
    served = _served("BBBB|CCCC|DDDD", passages=[_passage(10, 14)], cuts=[(0, 5)])
    got = provenance.without_ranges(served, [(10, 15)])
    assert got.text == "BBBB|DDDD"
    assert [(p.start, p.end) for p in got.passages] == [(5, 9)]  # re-offset past the cut
    assert got.cuts == ((0, 5), (10, 15))  # both, in the stored text's offsets


def test_a_range_inside_a_hidden_cut_cuts_nothing_more() -> None:
    served = _served("BBBB|CCCC|DDDD", cuts=[(0, 5)])
    got = provenance.without_ranges(served, [(1, 3)])
    assert (got.text, got.cuts) == ("BBBB|CCCC|DDDD", ((0, 5),))


def test_a_passage_inside_a_range_is_dropped() -> None:
    served = _served(passages=[_passage(10, 14), _passage(15, 19)])
    got = provenance.without_ranges(served, [(10, 15)])
    assert [(p.start, p.end) for p in got.passages] == [(10, 14)]
    assert got.text == "AAAA|BBBB|DDDD"


def _turn(n: int, start: int, end: int, kind: str) -> Turn:
    return Turn(n, f"S{n}", -1, None, None, WHEN, start, end, "", None, 0, kind)  # type: ignore[arg-type]


LINES = ("Ana: hi", "Bot: refunds take five days", "Ben: thanks")
CHAT = "\n\n".join(LINES)
TURNS = tuple(
    _turn(n, CHAT.index(line), CHAT.index(line) + len(line), "bot" if n == 2 else "person")
    for n, line in enumerate(LINES, 1)
)


def _map() -> TurnMap:
    return TurnMap(
        kind="chat",
        item_type="slack_thread",
        item_time=WHEN,
        time_precision="turn",
        recording_start=None,
        recording_link="",
        topic="",
        participants=(),
        turns=TURNS,
        low_confidence=(),
        confidence_available=False,
        recording_files=0,
    )


def _row(content: str, author_kind: str, metadata: dict[str, Any]) -> DocumentRow:
    return DocumentRow(
        org="acme",
        namespace="team",
        source_uri="slack://acme/C0123ABCD/1",
        doc_id="00000000-0000-4000-8000-000000000001",
        content=content,
        version=1,
        revision=1,
        ingested_at=WHEN,
        author_kind=author_kind,
        metadata=json.dumps(metadata),
    )


def _cut(row: DocumentRow, maps: list[Any]) -> tuple[Any, Any]:
    """`_without_machine_text` over `row`'s output, the turn map read answering each of
    `maps` in turn (an exception raises), and the read it hands on."""

    async def turn_map_of(org: str, row: DocumentRow, *, with_turns: bool) -> TurnMap | None:
        assert with_turns  # the cut needs each turn's author
        got = maps.pop(0)
        if isinstance(got, Exception):
            raise got
        return got

    async def run() -> tuple[Any, Any]:
        output = document_reads._get_output(row, row.source_uri, paged=True)
        read = await document_reads._without_machine_text("acme", output, row)
        return output, read

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(discussion_hits, "turn_map_of", turn_map_of)
        return asyncio.run(run())


def test_a_chat_s_bot_turns_are_cut_and_counted() -> None:
    output, read = _cut(_row(CHAT, "person", {"source_kind": "slack"}), [_map()])
    assert "refunds" not in output.content and "Ana: hi" in output.content
    assert output.content.endswith("Ben: thanks")
    assert output.machine_omitted == 1 and output.body_total == len(output.content)
    assert read is not None and read.done() and read.result() == _map()


def test_the_map_is_read_once_for_the_cut_and_the_discussion() -> None:
    row = _row(CHAT, "person", {"source_kind": "slack"})
    maps: list[Any] = [_map()]
    output, read = _cut(row, maps)
    got = asyncio.run(
        discussion_hits.document_discussion("acme", row, include_turns=False, read=read)
    )
    assert got is not None and got.kind == "chat" and maps == []


@pytest.mark.parametrize("found", [None, RuntimeError("map unread")])
def test_a_chat_with_no_map_falls_back_to_the_document_s_kind(found: Any) -> None:
    output, read = _cut(_row(CHAT, "bot", {"source_kind": "slack"}), [found])
    assert output.content == "" and output.machine_omitted == 1
    assert read is not None  # `_discussion` answers a failed read: the get degrades


def test_a_chat_people_wrote_with_no_map_is_served_whole() -> None:
    output, _ = _cut(_row(CHAT, "person", {"source_kind": "slack"}), [None])
    assert output.content == CHAT and output.machine_omitted == 0


def test_a_document_a_machine_wrote_is_served_without_its_text() -> None:
    output, read = _cut(_row("release notes", "agent", {}), [])
    assert (output.content, output.machine_omitted, read) == ("", 1, None)


def test_a_person_s_document_is_left_whole() -> None:
    output, read = _cut(_row("release notes", "person", {}), [])
    assert (output.content, output.machine_omitted, read) == ("release notes", 0, None)
