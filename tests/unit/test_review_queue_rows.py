"""The rows decision.review_queue serves (`server.memory.app.review_queue`). These tests
fail when a quote's spans are not counted in its stored text, when a quote with no turn
loses its section window, when the turns around a quote come from another revision's
text or from a namespace the caller cannot read, when more than five other quotes are
served or their count is off, when a participant viewer is not offered confirm or is
refused in words that name another's email, when a sensitive decision offers a review
its row has no hash for or serves the words of its quotes or check flags, when a
marked-wrong row is kept after its mark is withdrawn or its head reopened, or offers no
reopen to its marker or a namespace admin, when a recorded decision is given an item,
when another meeting's title, link or source name reaches a caller who cannot read it,
when an item's title or topic is not masked by the values of a field class the request
does not read, or a turn is cut from a text that spells one, or when a decision past the
record limit takes its page with it."""

from __future__ import annotations

import json
from collections.abc import Iterator
from dataclasses import replace
from typing import Any

import pytest

from server.core.field_classes import EVERY, Declaration
from server.core.hashing import served_content_sha256
from server.core.paths import REPO_ROOT
from server.knowledge.domain.discussion import Participant, Turn, TurnMap
from server.memory.app import review_queue as rq
from server.memory.domain.decision_people import People, PeopleAddresses
from server.memory.domain.lineage import CheckFlag, Quote
from server.memory.domain.review_copy import OPEN_TO_REVIEW
from server.memory.domain.review_state import SENSITIVE
from server.memory.store import MemoryRow
from server.memory.store import review_queue as store
from server.memory.store.records import DecisionRecord
from tests.unit._field_class_world import (
    classed_world,
    parties_world,
    requests_with_another_party,
)
from tests.unit.test_review_queue import (
    ANA,
    CY,
    NOW,
    NS,
    TEXT,
    _facts,
    _list,
    _Queue,
    _quote,
    _record,
    _row,
    queued,
)

BEN_LINE = "Ben: We ship the export on Friday."
ANA_LINE = "Ana Ruiz: The customer demo is on Monday."


@pytest.fixture
def queue(monkeypatch: pytest.MonkeyPatch) -> Iterator[_Queue]:
    yield from queued(monkeypatch)


def _turn(turn_id: int, speaker: str, start: int, end: int) -> Turn:
    return Turn(
        turn_id=turn_id,
        speaker=speaker,
        speaker_ref=-1,
        offset_start_ms=None,
        offset_end_ms=None,
        said_at=None,
        char_start=start,
        char_end=end,
        permalink="",
        asr_confidence=None,
        recording_file=1,
    )


def _map(low: tuple[tuple[int, int, float, int], ...] = ()) -> TurnMap:
    ana_at = TEXT.index(ANA_LINE)
    return TurnMap(
        kind="meeting",
        item_type="meeting_transcript",
        item_time=None,
        time_precision="turn",
        recording_start=None,
        recording_link="",
        topic="Export launch",
        participants=(Participant("Ana Ruiz", ANA, "z1"),),
        turns=(
            _turn(1, "Ben", 0, len(BEN_LINE)),
            _turn(2, "Ana Ruiz", ana_at, ana_at + len(ANA_LINE)),
        ),
        low_confidence=low,
        confidence_available=True,
        recording_files=1,
    )


def _ana_quote() -> Quote:
    at = TEXT.index(ANA_LINE)
    return _quote(
        ANA_LINE, turn_id=2, speaker="Ana Ruiz", char_start=at, char_end=at + len(ANA_LINE)
    )


async def test_a_quotes_spans_count_from_its_first_character(queue: _Queue) -> None:
    flag = CheckFlag("name", "Monday", "quote", 0, 28, 34, None, None, "Sunday")
    row = queue.add(1, quotes=(_ana_quote(),), check_flags=(flag,))
    ana_at = TEXT.index(ANA_LINE)
    low = ((ana_at + 10, ana_at + 18, 0.41, 760_500), (0, 3, 0.2, 754_000))
    queue.maps[(NS, "zoom://m1", 2)] = _map(low)
    queue.texts[(NS, "zoom://m1", 2)] = TEXT
    (served,) = (await _list()).rows
    assert served.memory_id == str(row.memory_id)
    quote = served.quote
    assert quote is not None and quote.check_spans == [(28, 34)]
    assert [(s.char_start, s.char_end, s.offset_ms) for s in quote.low_confidence_spans] == [
        (10, 18, 760_500)
    ]
    assert (quote.turn_before, quote.turn_after) == (BEN_LINE, "")


async def test_the_turns_around_the_quote_come_from_its_own_revision(queue: _Queue) -> None:
    queue.add(1)
    queue.maps[(NS, "zoom://m1", 2)] = _map()
    out = await _list()  # revised past the map's revision: no text at 2
    quote = out.rows[0].quote
    assert quote is not None and (quote.turn_before, quote.turn_after) == ("", "")
    assert quote.text == BEN_LINE
    queue.texts[(NS, "zoom://m1", 2)] = TEXT
    quote = (await _list()).rows[0].quote
    assert quote is not None and quote.turn_after == ANA_LINE


async def test_a_quote_without_a_turn_map_serves_no_context(queue: _Queue) -> None:
    queue.add(1, quotes=(_quote(turn_id=None, char_start=None, char_end=None),))
    quote = (await _list()).rows[0].quote
    assert quote is not None
    assert (quote.turn_before, quote.turn_after, quote.low_confidence_spans) == ("", "", [])


async def test_a_quote_without_a_turn_is_placed_by_its_section_window(queue: _Queue) -> None:
    unturned = _quote(turn_id=None, offset_start_ms=None, offset_end_ms=None, said_at=None)
    queue.add(1, section="10:00–15:00: Export launch", quotes=(unturned,))
    quote = (await _list()).rows[0].quote
    assert quote is not None
    assert (quote.time_precision, quote.section_window) == ("section", "10:00–15:00")
    assert (quote.offset_text, quote.turn_before, quote.turn_after) == ("", "", "")


async def test_spans_count_in_the_stored_quote_across_a_collapsed_blank_line(
    queue: _Queue,
) -> None:
    """A stored quote collapses each whitespace run of its document range to one space
    (`lineage.cut_quote`), so a span after a blank line sits that many characters earlier
    in its text than in the document."""
    start, end = 0, TEXT.index(" The customer")
    stored = " ".join(TEXT[start:end].split())  # "Ben: ... Friday. Ana Ruiz:"
    queue.add(1, quotes=(_quote(stored, char_start=start, char_end=end),))
    friday = TEXT.index("Friday")
    ana = TEXT.index("Ana Ruiz")
    low = ((friday, friday + 6, 0.3, 1), (ana, ana + 3, 0.4, 2))
    queue.maps[(NS, "zoom://m1", 2)] = _map(low)
    queue.texts[(NS, "zoom://m1", 2)] = TEXT
    quote = (await _list()).rows[0].quote
    assert quote is not None and quote.text == stored
    spans = [(s.char_start, s.char_end) for s in quote.low_confidence_spans]
    assert [stored[a:b] for a, b in spans] == ["Friday", "Ana"]
    # Revised past the map's revision: the range cannot be read again, so no span is
    # placed rather than one placed on other words.
    del queue.texts[(NS, "zoom://m1", 2)]
    quote = (await _list()).rows[0].quote
    assert quote is not None and quote.low_confidence_spans == []


async def test_a_long_turn_is_cut_to_the_context_length(queue: _Queue) -> None:
    long = "Ana Ruiz: " + "word " * 100
    text = f"{BEN_LINE}\n\n{long}\n"
    queue.add(1)
    queue.maps[(NS, "zoom://m1", 2)] = replace(
        _map(), turns=(_turn(1, "Ben", 0, len(BEN_LINE)), _turn(2, "Ana Ruiz", 36, len(text)))
    )
    queue.texts[(NS, "zoom://m1", 2)] = text
    quote = (await _list()).rows[0].quote
    assert quote is not None and len(quote.turn_after) == rq.CONTEXT_CHARS
    assert quote.turn_after.startswith("Ana Ruiz: word word") and quote.turn_after.endswith("…")


async def test_the_other_quotes_are_counted_and_served_only_when_asked(queue: _Queue) -> None:
    others = tuple(_quote(f"Point {i}.", turn_id=None) for i in range(7))
    queue.add(1, quotes=(_quote(), *others))
    queue.add(2, quotes=(_quote(), *others[:2]))
    queue.add(3)
    out = await _list()
    assert [r.more_quotes_count for r in out.rows] == [5, 2, 0]
    assert [r.more_quotes for r in out.rows] == [[], [], []]
    out = await _list(include_quotes=True)
    assert [len(r.more_quotes) for r in out.rows] == [5, 2, 0]
    assert [q.text for q in out.rows[0].more_quotes] == [f"Point {i}." for i in range(5)]


async def test_a_participant_viewer_is_offered_confirm_and_another_is_told_why(
    queue: _Queue,
) -> None:
    queue.add(1, caller_item=True)
    queue.add(2)
    queue.facts[(NS, "zoom://m2")] = _facts("zoom://m2", "dan@acme.com")
    mine, other = (await _list()).rows
    assert (mine.review_actions, mine.caller_participant, mine.caller_review) == (
        ["confirm"],
        True,
        "",
    )
    # A viewer who took part is sent to someone who can edit; one who did not is told why.
    fixing = {"correct": "writer_required", "reject": "writer_required"}
    assert mine.review_refusals == fixing
    assert "You attended this meeting" in mine.review_refusal_text["reject"]
    assert other.review_refusals == {"confirm": "not_participant", **fixing}
    said = other.review_refusal_text["confirm"]
    assert ANA in said and "dan@acme.com" not in said, said
    assert "You attended" not in other.review_refusal_text["reject"]


async def test_a_confirm_at_an_earlier_text_leaves_the_row_waiting_with_its_review(
    queue: _Queue,
) -> None:
    row = queue.add(1, caller_item=True)
    queue.records.append(_record(str(row.memory_id), "confirm", f"human:{ANA}", 1, "0" * 64))
    (served,) = (await _list()).rows
    assert served.confirmation.stale_review and served.caller_review == "confirm"
    assert served.review_actions == ["confirm", "withdraw"]


async def test_the_statement_parts_come_from_the_writers_decision_record(
    queue: _Queue, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a row's statement or people fields are not its writer's record's, its
    persons' addresses are not the page's one lookup, within what the request's budget
    leaves and not cut at the use guidance's bound, or a high decision's row serves its
    outcome, scenario, hash, people or their addresses."""
    pages: list[list[People]] = []
    left = rq.GUIDANCE_TIMEOUT_S + 1.0

    async def served_addresses(
        org: str, people: list[People], *, timeout_s: float | None
    ) -> list[PeopleAddresses]:
        assert timeout_s == left
        pages.append(list(people))
        return [PeopleAddresses(owner="entity:person/ben") for _ in people]

    monkeypatch.setattr(rq, "served_addresses", served_addresses)
    monkeypatch.setattr(rq, "request_time_left_s", lambda op: left)
    row = queue.add(1)
    record = {
        "outcome": "ship Friday",
        "category": "release",
        "scenario": "export",
        "decision_maker": "Ana Ruiz",
        "decision_maker_basis": "asserted",
        "owner": "Ben Ode",
        "owner_basis": "stated",
        "owner_ref": json.dumps({"name": "Ben Ode", "keys": ["kb"], "group": ""}),
        "due": "2031-04-02",
        "due_basis": "asserted",
    }
    queue.decisions.append(
        DecisionRecord(
            memory_key=row.memory_key,
            record_json=json.dumps(record),
            created_at=NOW,
            proposed=False,
            record_id="rec-1",
            identity=(row.agent, row.user_id, row.session_id),
        )
    )
    (served,) = (await _list()).rows
    assert (served.outcome, served.category, served.scenario) == (
        "ship Friday",
        "release",
        "export",
    )
    people = ("decision_maker", "decision_maker_basis", "owner", "owner_basis", "due", "due_basis")
    assert served.model_dump(include=set(people), mode="json") == {
        name: record[name] for name in people
    }
    assert (served.owner_address, served.decision_maker_address) == ("entity:person/ben", None)
    (page,) = pages
    assert [p.owner.keys for p in page if p.owner is not None] == [("kb",)]
    high = row.model_copy(update={"sensitivity": "high"})
    queue.heads[str(row.memory_id)] = high
    (served,) = (await _list()).rows
    assert (served.outcome, served.scenario, served.content_sha256) == ("", "", "")
    assert (served.category, served.sensitivity) == ("release", "high")
    dumped = served.model_dump(mode="json")
    assert dumped["decision_maker"] == "" and not set(people[1:]) & dumped.keys()
    assert "owner_address" not in dumped and pages[-1] == []
    assert not [w for w in ("Ana Ruiz", "Ben Ode", "2031-04-02") if w in served.model_dump_json()]


async def test_a_mined_decision_s_quote_and_meeting_are_fenced_whatever_its_class(
    queue: _Queue,
) -> None:
    """A meeting decision is mined as `derived`, so its row names no class, yet its quote,
    the turns around it and the meeting's title and topic are the transcript's words: the
    MCP fence wraps them whatever the row's class, and leaves the decision's own text,
    which the extractor wrote, as it is. A decision whose row was copied from outside Loom
    names that class, so its outcome and scenario are fenced too."""
    from server.memory.domain.prompt_fence import fence_untrusted

    nonce = "0123abcd"
    row = queue.add(1).model_copy(update={"source_class": "derived"})
    queue.heads[str(row.memory_id)] = row
    queue.maps[(NS, "zoom://m1", 2)] = _map()
    queue.texts[(NS, "zoom://m1", 2)] = TEXT
    queue.decisions.append(
        DecisionRecord(
            memory_key=row.memory_key,
            record_json='{"outcome": "ship Friday", "category": "release", "scenario": "export"}',
            created_at=NOW,
            proposed=False,
            record_id="rec-1",
            identity=(row.agent, row.user_id, row.session_id),
        )
    )
    (served,) = (await _list()).rows
    assert served.source_class == ""
    fenced, _ = fence_untrusted({"rows": [served.model_dump(mode="json")]}, nonce)
    (got,) = fenced["rows"]
    assert (got["outcome"], got["scenario"]) == ("ship Friday", "export")
    for held, field in (("quote", "text"), ("quote", "turn_after"), ("item", "title")):
        assert got[held][field].startswith(f"<<data {field} {nonce}>>"), (held, field)
    assert got["item"]["topic"].startswith(f"<<data topic {nonce}>>")
    queue.heads[str(row.memory_id)] = row.model_copy(update={"source_class": "external"})
    (served,) = (await _list()).rows
    assert served.source_class == "external"
    fenced, _ = fence_untrusted({"rows": [served.model_dump(mode="json")]}, nonce)
    for field in ("outcome", "scenario"):
        assert fenced["rows"][0][field].startswith(f"<<data {field} {nonce}>>")


@pytest.mark.parametrize("stored", ["", "mirrored"])
async def test_a_decision_whose_row_names_no_class_is_served_as_copied(
    queue: _Queue, stored: str
) -> None:
    """A queued decision whose row stores no class, or one Loom does not know, names
    `imported`, as every other read of such a row does (`provenance.fenced_class`), so the
    MCP fence wraps its outcome and scenario. Fails when the row names no class and its
    text is served as written."""
    from server.memory.domain.prompt_fence import fence_untrusted

    nonce = "0123abcd"
    row = queue.add(1).model_copy(update={"source_class": stored})
    queue.heads[str(row.memory_id)] = row
    queue.decisions.append(
        DecisionRecord(
            memory_key=row.memory_key,
            record_json='{"outcome": "ship Friday", "category": "release", "scenario": "export"}',
            created_at=NOW,
            proposed=False,
            record_id="rec-1",
            identity=(row.agent, row.user_id, row.session_id),
        )
    )
    (served,) = (await _list()).rows
    assert served.source_class == "imported"
    fenced, _ = fence_untrusted({"rows": [served.model_dump(mode="json")]}, nonce)
    for field in ("outcome", "scenario"):
        assert fenced["rows"][0][field].startswith(f"<<data {field} {nonce}>>")


@pytest.mark.parametrize(
    ("stored", "named"),
    [
        ("imported", "imported"),
        ("external", "external"),
        ("mirrored", "imported"),
        ("asserted", ""),
        ("", ""),
    ],
)
async def test_a_queued_decision_is_read_by_its_record_s_class_as_well_as_its_row_s(
    queue: _Queue, stored: str, named: str
) -> None:
    """A queued decision's outcome and scenario are its writer's record's text, so its row
    names the copied class that record stores as well as its live row's: a record a copy
    wrote, or one of a class Loom does not know, is fenced under a row written in Loom,
    and a record that stores no class is read by the row alone. Fails when a copied
    record under a row written in Loom names no class."""
    from server.memory.domain.prompt_fence import fence_untrusted

    nonce = "0123abcd"
    row = queue.add(1).model_copy(update={"source_class": "asserted"})
    queue.heads[str(row.memory_id)] = row
    queue.decisions.append(
        DecisionRecord(
            memory_key=row.memory_key,
            record_json='{"outcome": "ship Friday", "category": "release", "scenario": "export"}',
            created_at=NOW,
            proposed=False,
            record_id="rec-1",
            identity=(row.agent, row.user_id, row.session_id),
            source_class=stored,
        )
    )
    (served,) = (await _list()).rows
    assert served.source_class == named
    fenced, _ = fence_untrusted({"rows": [served.model_dump(mode="json")]}, nonce)
    for field, text in (("outcome", "ship Friday"), ("scenario", "export")):
        got = fenced["rows"][0][field]
        assert got.startswith(f"<<data {field} {nonce}>>") if named else got == text, field


def _writers_record(row: MemoryRow, stored: str) -> DecisionRecord:
    """The active decision record of `row`'s writer at its key, which stores the class
    `stored`."""
    return DecisionRecord(
        memory_key=row.memory_key,
        record_json='{"outcome": "ship Friday", "category": "release", "scenario": "export"}',
        created_at=NOW,
        proposed=False,
        record_id="rec-1",
        identity=(row.agent, row.user_id, row.session_id),
        source_class=stored,
    )


@pytest.mark.parametrize(
    ("stored", "named"),
    [
        ("imported", "imported"),
        ("external", "external"),
        ("", "imported"),
        ("mirrored", "imported"),
    ],
)
async def test_a_copied_row_under_a_record_written_in_loom_names_the_row_s_class(
    queue: _Queue, stored: str, named: str
) -> None:
    """A record that stores a class of Loom's own does not clear its row's class: a queued
    decision whose row was copied, or stores no class or one Loom does not know, names
    the copied class that row is read by, so the MCP fence wraps its outcome and scenario.
    Fails when the record's class is served in place of the row's."""
    from server.memory.domain.prompt_fence import fence_untrusted

    nonce = "0123abcd"
    row = queue.add(1).model_copy(update={"source_class": stored})
    queue.heads[str(row.memory_id)] = row
    queue.decisions.append(_writers_record(row, "asserted"))
    (served,) = (await _list()).rows
    assert served.source_class == named
    fenced, _ = fence_untrusted({"rows": [served.model_dump(mode="json")]}, nonce)
    for field in ("outcome", "scenario"):
        assert fenced["rows"][0][field].startswith(f"<<data {field} {nonce}>>"), field


@pytest.mark.parametrize(
    ("row_class", "record_class", "named", "alone"),
    [
        ("imported", "asserted", "imported", "imported"),
        ("external", "asserted", "external", "external"),
        ("", "asserted", "imported", "imported"),
        ("asserted", "imported", "imported", ""),
        ("asserted", "external", "external", ""),
        ("asserted", "mirrored", "imported", ""),
        ("external", "imported", "imported", "external"),
        ("asserted", "", "", ""),
        ("asserted", "asserted", "", ""),
    ],
)
async def test_a_marked_decision_names_its_class_as_a_waiting_one_does(
    queue: _Queue, row_class: str, record_class: str, named: str, alone: str
) -> None:
    """The marked_wrong view serves its head's statement as the outcome and its record's
    scenario while the record stands, so its row names the copied class of the head and
    of the record (`named`), as a waiting row does, and the head's alone once the record
    is gone (`alone`). Fails when the marked view names the head's class only, or the
    record's only."""
    from server.memory.domain.prompt_fence import fence_untrusted

    nonce = "0123abcd"
    mid, _ = _marked(queue, 1)
    head = queue.heads[mid].model_copy(update={"source_class": row_class})
    queue.heads[mid] = head
    queue.decisions.append(_writers_record(head, record_class))
    (served,) = (await _list(marked_wrong=True)).rows
    assert served.source_class == named
    assert (served.outcome, served.scenario) == ("Decided Ship item 1 on Friday.", "export")
    fenced, _ = fence_untrusted({"rows": [served.model_dump(mode="json")]}, nonce)
    for field, text in (("outcome", served.outcome), ("scenario", "export")):
        got = fenced["rows"][0][field]
        assert got.startswith(f"<<data {field} {nonce}>>") if named else got == text, field
    queue.decisions.clear()
    (served,) = (await _list(marked_wrong=True)).rows
    assert (served.source_class, served.scenario) == (alone, "")


async def test_a_sensitive_decision_offers_no_review_that_needs_its_hash(queue: _Queue) -> None:
    row = queue.add(1, caller_item=True)
    queue.writer = True
    sha = served_content_sha256(row.value)
    queue.records.append(_record(str(row.memory_id), "confirm", f"human:{ANA}", 1, "0" * 64))
    queue.heads[str(row.memory_id)] = row.model_copy(update={"sensitivity": "high"})
    (served,) = (await _list()).rows
    assert served.content_sha256 == "" and sha not in served.model_dump_json()
    # The withdraw names no hash; every review that does is sent to the decision's own read.
    assert served.review_actions == ["withdraw"]
    held = dict.fromkeys(("confirm", "correct", "reject"), SENSITIVE)
    assert served.review_refusals == held
    assert served.review_refusal_text == dict.fromkeys(held, OPEN_TO_REVIEW)


async def test_a_sensitive_decision_serves_who_said_its_quote_and_none_of_its_words(
    queue: _Queue,
) -> None:
    flag = CheckFlag("name", "Monday", "quote", 0, 28, 34, None, None, "Sunday")
    row = queue.add(1, quotes=(_ana_quote(), _quote("Point 1.")), check_flags=(flag,))
    ana_at = TEXT.index(ANA_LINE)
    queue.maps[(NS, "zoom://m1", 2)] = _map(((ana_at + 10, ana_at + 18, 0.41, 760_500),))
    queue.texts[(NS, "zoom://m1", 2)] = TEXT
    (plain,) = (await _list(include_quotes=True)).rows
    queue.heads[str(row.memory_id)] = row.model_copy(update={"sensitivity": "high"})
    queue.calls.clear()
    (served,) = (await _list(include_quotes=True)).rows
    assert plain.quote is not None and served.quote is not None
    kept = ("speaker", "turn_id", "said_at", "offset_text", "link", "link_kind")
    assert served.quote.model_dump(include=set(kept)) == plain.quote.model_dump(include=set(kept))
    assert served.quote.text == served.quote.turn_before == served.quote.turn_after == ""
    assert served.quote.check_spans == served.quote.low_confidence_spans == []
    assert served.check_flags == served.more_quotes == [] and served.more_quotes_count == 0
    served_json = served.model_dump_json()
    assert not [w for w in (ANA_LINE, BEN_LINE, "Point 1.", "Monday") if w in served_json]
    # Turns it would not serve are not read.
    assert not [c for c in queue.calls if c.startswith(("turn_maps", "turn_texts"))]


def _marked(queue: _Queue, n: int, *, sec: float = 1, **edge: object) -> tuple[str, str]:
    """A meeting decision marked wrong by Cy `sec` seconds into the hour: its id and the
    reject's review id."""
    row = queue.add(n, **edge)
    queue.keys.pop()
    mid = str(row.memory_id)
    queue.heads[mid] = row.model_copy(update={"status": "rejected"})
    sha = served_content_sha256(row.value)
    rec = _record(mid, "reject", f"human:{CY}", sec, sha, reason="never decided")
    queue.records.append(rec)
    queue.marks.append(store.MarkedKey(mid, rec.at))
    return mid, rec.review_id


async def test_a_standing_mark_lists_with_its_marker(queue: _Queue) -> None:
    first, _ = _marked(queue, 1, sec=1)
    second, _ = _marked(queue, 2, sec=2)
    out = await _list(marked_wrong=True)
    assert [r.memory_id for r in out.rows] == [second, first]
    mark = out.rows[0].confirmation.marked_wrong
    assert mark is not None and mark.actor == f"human:{CY}"
    assert out.rows[0].outcome == "Decided Ship item 2 on Friday."  # the head's statement
    assert "withdraw" not in out.rows[0].review_actions  # Cy's mark, and Ana administers nothing


async def test_the_marker_and_a_namespace_admin_may_reopen_a_marked_decision(
    queue: _Queue,
) -> None:
    _marked(queue, 1)
    queue.records[-1] = replace(queue.records[-1], actor=f"human:{ANA}")
    (mine,) = (await _list(marked_wrong=True)).rows
    assert "withdraw" in mine.review_actions and mine.caller_review == "reject"
    queue.records[-1] = replace(queue.records[-1], actor=f"human:{CY}")
    queue.admin = True
    (admins,) = (await _list(marked_wrong=True)).rows
    assert "withdraw" in admins.review_actions and admins.caller_review == ""


async def test_a_withdrawn_mark_or_a_reopened_head_is_dropped(queue: _Queue) -> None:
    withdrawn, review_id = _marked(queue, 1, sec=1)
    reopened, _ = _marked(queue, 2, sec=2)
    kept, _ = _marked(queue, 3, sec=3)
    queue.records.append(_record(withdrawn, "withdraw", f"human:{CY}", 9, "", withdraws=review_id))
    queue.heads[reopened] = queue.heads[reopened].model_copy(update={"status": "active"})
    out = await _list(marked_wrong=True)
    assert [r.memory_id for r in out.rows] == [kept]


async def test_a_recorded_decision_marked_wrong_has_no_item(queue: _Queue) -> None:
    row = _row(5, agent="planner", source_resource_id="", actor=f"human:{ANA}")
    mid = str(row.memory_id)
    queue.heads[mid] = row.model_copy(update={"status": "rejected"})
    rec = _record(mid, "reject", f"human:{CY}", 1, served_content_sha256(row.value))
    queue.records.append(rec)
    queue.marks.append(store.MarkedKey(mid, rec.at))
    (served,) = (await _list(marked_wrong=True)).rows
    assert (served.origin, served.item.title, served.item.source_uri) == ("recorded", "", "")
    assert served.quote is None and served.item.item_time is None


async def test_the_origin_filter_applies_to_the_marked_rows(queue: _Queue) -> None:
    _marked(queue, 1)
    assert (await _list(marked_wrong=True, origin="chat")).rows == []
    assert len((await _list(marked_wrong=True, origin="meeting")).rows) == 1


async def test_another_namespaces_meeting_serves_its_facts_only_to_its_readers(
    queue: _Queue,
) -> None:
    queue.add(1, caller_item=True, doc_namespace="x")
    queue.maps[("x", "zoom://m1", 2)] = _map()
    queue.texts[("x", "zoom://m1", 2)] = TEXT
    (row,) = (await _list()).rows
    assert (row.item.title, row.item.topic, row.item.link) == ("", "", "")
    assert row.quote is not None and row.quote.link == "" and row.quote.turn_after == ""
    assert row.quote.text == BEN_LINE and row.quote.speaker == "Ben"
    assert "facts x" in queue.calls  # the emails decide the participant, never served
    assert row.caller_participant is True and row.review_actions == ["confirm"]
    assert not [c for c in queue.calls if c.startswith(("turn_maps x", "turn_texts x"))]
    # Nor does a refusal's sentence name the source the item withholds.
    assert row.review_refusal_text["reject"].startswith("You attended this meeting, but")

    queue.readable.add("x")
    queue.calls.clear()
    (row,) = (await _list()).rows
    assert (row.item.title, row.item.link) == ("Weekly planning", "https://zoom.us/rec/share/x")
    assert row.quote is not None and row.quote.turn_after == ANA_LINE
    assert "turn_maps x" in queue.calls and "turn_texts x" in queue.calls
    assert row.review_refusal_text["reject"].startswith("You attended this meeting in zoom")


HIDDEN_LINE = "Ben: ACME-7 signs on Tuesday."
CLASSED_TEXT = f"{BEN_LINE}\n\n{ANA_LINE}\n\n{HIDDEN_LINE}\n"


def _classed() -> list[Declaration]:
    return [Declaration(NS, "customer", "customer_id", "facet:plans/customer")]


async def test_a_queue_items_title_and_topic_mask_the_values_of_a_class_the_request_does_not_read(
    queue: _Queue, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A row's item names its document by the title and the topic masked under that
    document, counted under the surface `search`, and nothing else of the row moves. A
    request that reads the class is answered the stored ones, with no values read."""
    classed = classed_world(monkeypatch, _classed())
    classed.value("zoom://m1", "ACME-7", ns=NS)
    queue.add(1)
    queue.facts[(NS, "zoom://m1")] = _facts(
        "zoom://m1", title="Call with ACME-7", topic="ACME-7 renewal"
    )
    (masked,) = (await _list()).rows
    assert (masked.item.title, masked.item.topic) == ("Call with masked", "masked renewal")
    assert classed.counted == [("customer_id", "search", 2)]
    assert [items for items, _, _ in classed.reads] == [[(NS, "zoom://m1")]]
    classed.held[NS] = EVERY
    (whole,) = (await _list()).rows
    assert (whole.item.title, whole.item.topic) == ("Call with ACME-7", "ACME-7 renewal")
    named = {"item": {"title", "topic"}}
    assert whole.model_dump(exclude=named) == masked.model_dump(exclude=named)
    assert len(classed.reads) == len(classed.counted) == 1


async def test_a_quote_of_a_text_that_spells_a_hidden_value_is_served_without_its_turns(
    queue: _Queue, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A quote of a revision whose text spells a value of a class the request does not
    read is served as one whose text cannot be read: with its own words, no turn before
    or after it and no low-confidence span placed by that text. A quote of another
    revision keeps its turns, and a request that reads the class is served both."""
    classed = classed_world(monkeypatch, _classed())
    classed.value("zoom://m1", "ACME-7", ns=NS)
    ana_at, hidden_at = CLASSED_TEXT.index(ANA_LINE), CLASSED_TEXT.index(HIDDEN_LINE)
    end, monday = CLASSED_TEXT.index(" ACME-7"), CLASSED_TEXT.index("Monday")
    stored = " ".join(CLASSED_TEXT[ana_at:end].split())  # "Ana Ruiz: ... Monday. Ben:"
    cut = _quote(stored, turn_id=2, speaker="Ana Ruiz", char_start=ana_at, char_end=end)
    queue.add(1, quotes=(cut,))
    queue.add(2)
    queue.maps[(NS, "zoom://m1", 2)] = replace(
        _map(((monday, monday + 6, 0.3, 1),)),
        turns=(*_map().turns, _turn(3, "Ben", hidden_at, hidden_at + len(HIDDEN_LINE))),
    )
    queue.texts[(NS, "zoom://m1", 2)] = CLASSED_TEXT
    queue.maps[(NS, "zoom://m2", 2)] = _map()
    queue.texts[(NS, "zoom://m2", 2)] = TEXT

    first, second = (r.quote for r in (await _list()).rows)
    assert first is not None and second is not None
    assert (first.text, first.turn_before, first.turn_after) == (stored, "", "")
    assert first.low_confidence_spans == []
    assert classed.counted == []  # no text or turn line of a revision left out is served
    # One values read for the facts of the cited documents, one for the quoted revisions.
    both = [(NS, "zoom://m1"), (NS, "zoom://m2")]
    assert [items for items, _, _ in classed.reads] == [both, both]
    assert (second.turn_before, second.turn_after) == ("", ANA_LINE)

    classed.held[NS] = EVERY
    first, second = (r.quote for r in (await _list()).rows)
    assert first is not None and second is not None
    assert (first.turn_before, first.turn_after) == (BEN_LINE, HIDDEN_LINE)
    spans = [(s.char_start, s.char_end) for s in first.low_confidence_spans]
    assert [stored[a:b] for a, b in spans] == ["Monday"]
    assert (second.turn_before, second.turn_after) == ("", ANA_LINE)
    assert len(classed.reads) == 2 and classed.counted == []


@pytest.mark.parametrize(
    ("value", "speaker", "said", "line"),
    [
        ("ACME 7", "Ben", "Ben: ACME\n7 signs on Tuesday.", "Ben: ACME 7 signs on Tuesday."),
        ("ACME North", "ACME North", "We sign on Tuesday.", "ACME North: We sign on Tuesday."),
    ],
    ids=["a_turn_s_whitespace", "a_speaker_s_label"],
)
async def test_a_quote_whose_turn_line_spells_a_hidden_value_is_served_without_its_turns(
    queue: _Queue, monkeypatch: pytest.MonkeyPatch, value: str, speaker: str, said: str, line: str
) -> None:
    """A quoted revision is kept by the line each of its turns is served as: its text with
    each whitespace run collapsed to one space, after its speaker's label. Where a line
    spells a value of a class the request does not read, the quote is served as one whose
    text cannot be read: with its own words, no turn before or after it and no
    low-confidence span placed by that text, and nothing is counted. A request that reads
    the class is served both turns. Fails when the stored text alone decides which
    revisions are kept."""
    classed = classed_world(monkeypatch, _classed())
    classed.value("zoom://m1", value, ns=NS)
    text = f"{BEN_LINE}\n\n{ANA_LINE}\n\n{said}\n"
    assert value not in text and value in line
    ana_at, said_at, monday = text.index(ANA_LINE), text.index(said), text.index("Monday")
    end = said_at + said.index(" ")
    stored = " ".join(text[ana_at:end].split())  # Ana's turn and the first word after it
    cut = _quote(stored, turn_id=2, speaker="Ana Ruiz", char_start=ana_at, char_end=end)
    queue.add(1, quotes=(cut,))
    queue.maps[(NS, "zoom://m1", 2)] = replace(
        _map(((monday, monday + 6, 0.3, 1),)),
        turns=(*_map().turns, _turn(3, speaker, said_at, said_at + len(said))),
    )
    queue.texts[(NS, "zoom://m1", 2)] = text

    quote = (await _list()).rows[0].quote
    assert quote is not None
    assert (quote.text, quote.turn_before, quote.turn_after) == (stored, "", "")
    assert quote.low_confidence_spans == []
    assert classed.counted == []
    # One values read for the facts of the cited document, one for the quoted revision.
    assert [items for items, _, _ in classed.reads] == [[(NS, "zoom://m1")]] * 2

    classed.held[NS] = EVERY
    quote = (await _list()).rows[0].quote
    assert quote is not None
    assert (quote.turn_before, quote.turn_after) == (BEN_LINE, line)
    spans = [(s.char_start, s.char_end) for s in quote.low_confidence_spans]
    assert [stored[a:b] for a, b in spans] == ["Monday"]
    assert len(classed.reads) == 2 and classed.counted == []


async def test_a_queue_whose_field_classes_cannot_be_read_serves_no_title_and_no_turn(
    queue: _Queue, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Declarations that cannot be read withhold the facts of a row's document and the
    turns around its quote, as reads of them that fail do: the row is served with its
    quote's own words, and `degraded` names `decision_trust: item_facts_unread` and
    `decision_trust: turn_context_unread`, each with the reason
    `field_classes_unavailable`."""
    from server.knowledge.app import field_masking

    async def unread(org: str) -> Any:
        raise field_masking.FieldClassesUnavailable()

    monkeypatch.setattr(field_masking, "org_classes", unread)
    queue.add(1)
    queue.maps[(NS, "zoom://m1", 2)] = _map()
    queue.texts[(NS, "zoom://m1", 2)] = TEXT
    out = await _list()
    (row,) = out.rows
    assert (row.item.title, row.item.topic, row.item.link) == ("", "", "")
    assert row.quote is not None and row.quote.text == BEN_LINE
    assert (row.quote.turn_before, row.quote.turn_after) == ("", "")
    assert sorted(out.degraded) == [
        "decision_trust: item_facts_unread (field_classes_unavailable)",
        "decision_trust: turn_context_unread (field_classes_unavailable)",
    ]


async def test_a_queue_read_through_another_party_masks_its_items(
    queue: _Queue, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The classes a request reads are those every party of it reads: a row's item is
    served with its title and topic masked to an admin of the namespace whose read is
    narrowed to an audience or runs through a bot or a trusted caller, and to an agent of
    a bot, where that party's grant lists no class. The same person alone reads the
    stored ones, with no values read."""
    from server.auth import reach
    from server.knowledge.store import field_classes as values_store
    from tests.unit.principals import acting_as, principal

    parties_world(monkeypatch, _classed())
    reads: list[list[tuple[str, str]]] = []

    async def item_values(org: str, items: Any, pairs: Any, *, limit: int, **_: Any) -> list[Any]:
        reads.append(list(items))
        return [values_store.ItemValue(NS, "zoom://m1", "customer", "ACME-7", "keyword")]

    monkeypatch.setattr(values_store, "item_values", item_values)
    queue.add(1)
    queue.facts[(NS, "zoom://m1")] = _facts(
        "zoom://m1", title="Call with ACME-7", topic="ACME-7 renewal"
    )

    async def served(auth: Any, bound: Any) -> tuple[str, str]:
        with acting_as(auth), reach.bound(bound, metered=False):
            (row,) = (await _list()).rows
        return row.item.title, row.item.topic

    requests = await requests_with_another_party(
        monkeypatch, "decision.review_queue", org="o", namespace=NS
    )
    assert len(requests) == 5
    for auth, bound in requests:
        assert await served(auth, bound) == ("Call with masked", "masked renewal"), auth
    assert reads == [[(NS, "zoom://m1")]] * 5
    alone = principal("admin", org="o", namespaces=(NS,), subject="u1", service_account=False)
    assert await served(alone, reach.for_token(alone, "o")) == (
        "Call with ACME-7",
        "ACME-7 renewal",
    )
    assert len(reads) == 5


async def test_a_decision_past_the_record_limit_is_dropped_alone(queue: _Queue) -> None:
    over, kept = queue.add(1), queue.add(2)
    queue.over_cap.add(str(over.memory_id))
    out = await _list()
    assert [r.memory_id for r in out.rows] == [str(kept.memory_id)]
    assert "decision_trust: review_records_over_cap" in out.degraded


def test_the_handler_reads_no_store_of_another_plane() -> None:
    source = (REPO_ROOT / "server/memory/app/review_queue.py").read_text()
    assert "server.knowledge.store" not in source
