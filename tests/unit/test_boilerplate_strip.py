"""Boilerplate strip rules: what a heading or a pattern removes from an item's text, how
offsets of the original land on the stripped text, the rules a stored item names, when a
changed rule needs the upstream text again, and the text and metadata a sync write
stores. A defect these fail on: two lines joined where a span was cut, a span across
lines cut only up to its newline, a heading rule that leaves its subsections, a lone
surrogate failing a pattern, a hidden passage or a turn left on text that moved, a rule
that removed nothing named or one whose match merged into another's left out, a changed
rule read as the one that stripped an item, a write that stores the boilerplate in its
text or description, a reconversion compared with the text before its strip, a long
strip held on the event loop, and an unreadable profile logged at every write."""

from __future__ import annotations

import asyncio
import json
import threading
import time
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest

from server.core.caller_regex import compile_caller_regex
from server.knowledge.app import source_profile, source_sync
from server.knowledge.domain import machine_blocks
from server.knowledge.domain import source_profile as profiles
from server.knowledge.domain.discussion import Participant, Turn, TurnMap
from server.knowledge.domain.hidden_text import HiddenMarks, HiddenSpan
from server.knowledge.domain.machine_blocks import remapper, strip
from server.knowledge.domain.source_profile import BoilerplateRule, SourceProfile, StoredProfile
from server.knowledge.domain.sources import SYNC_WORKER_ACTOR
from server.memory.domain.provenance import pipeline_actor
from tests.unit.code_fixtures import untraced
from tests.unit.loop_lag import worst_lag
from tests.unit.test_knowledge_source_sync import DOCS, REV1, _file, _stored, _World
from tests.unit.test_knowledge_source_sync import world as world  # the fixture

FOOTER = BoilerplateRule(id="footer", heading="Sent  From the TRACKER")
UNSUB = BoilerplateRule(id="unsub", pattern=r"\[unsubscribe\]\([^)]*\)")
TEXT = (
    "# Bug\n\n"
    "The parser drops a row. [unsubscribe](https://lists.example.com/u) Fixed now.\n\n"
    "## Sent from the tracker\n\n"
    "Reply above this line.\n"
)


def _strip(text: str, *rules: BoilerplateRule) -> machine_blocks.Stripped:
    compiled = {r.id: compile_caller_regex(r.pattern) for r in rules if r.pattern}
    return strip(text, rules, compiled)


def test_a_heading_rule_removes_its_section_with_the_heading_in_any_case_and_spacing() -> None:
    cut = _strip(TEXT, FOOTER)
    assert cut.text == (
        "# Bug\n\nThe parser drops a row. [unsubscribe](https://lists.example.com/u) Fixed now.\n\n"
    )
    assert cut.stripped_by == (profiles.strip_entry(FOOTER),)


def test_a_heading_rule_removes_the_deeper_sections_under_it_and_no_more() -> None:
    text = (
        "# Bug\n\nBody.\n\n"
        "## Sent from the tracker\n\nFooter.\n\n### Settings\n\nManage.\n\n"
        "## Steps\n\nKept.\n"
    )
    assert _strip(text, FOOTER).text == "# Bug\n\nBody.\n\n## Steps\n\nKept.\n"


def test_a_pattern_reads_a_lone_surrogate_as_one_character() -> None:
    cut = _strip("a\ud800b [unsubscribe](x) c", UNSUB)
    assert cut.text == "a\ud800b  c" and cut.removed == ((4, 20, "unsub"),)


def test_a_pattern_rule_removes_each_match_and_keeps_the_line() -> None:
    cut = _strip(TEXT, FOOTER, UNSUB)
    assert cut.text == "# Bug\n\nThe parser drops a row.  Fixed now.\n\n"
    assert cut.stripped_by == (profiles.strip_entry(FOOTER), profiles.strip_entry(UNSUB))


def test_a_span_that_would_join_two_lines_keeps_a_newline() -> None:
    rule = BoilerplateRule(id="sig", pattern=r"--\n[^\n]*\n")
    assert _strip("thanks --\nAda\nbye", rule).text == "thanks \nbye"


def test_a_span_across_lines_that_starts_and_ends_mid_line_keeps_one_newline_and_no_more() -> None:
    rule = BoilerplateRule(id="foot", pattern=r"FOOT1\nFOOT2")
    cut = _strip("keep A FOOT1\nFOOT2 keep B", rule)
    assert cut.text == "keep A \n keep B"
    assert cut.removed == ((7, 12, "foot"), (13, 18, "foot"))
    assert cut.stripped_by == (profiles.strip_entry(rule),)
    at = remapper(cut.removed)
    assert [at(o) for o in (7, 12, 13, 18)] == [7, 7, 8, 8]


def test_a_match_that_is_only_the_newline_joining_two_lines_removes_nothing_and_is_not_named() -> (
    None
):
    rule = BoilerplateRule(id="nl", pattern=r"\n")
    cut = _strip("a\nb", rule)
    assert (cut.text, cut.removed, cut.stripped_by) == ("a\nb", (), ())


def test_a_rule_whose_match_merged_into_another_rules_span_is_named() -> None:
    wide = BoilerplateRule(id="wide", pattern=r"\[footer[^\]]*\]")
    inner = BoilerplateRule(id="inner", pattern=r"note")
    cut = _strip("a [footer note] b", wide, inner)
    assert cut.text == "a  b" and cut.removed == ((2, 15, "wide"),)
    assert cut.stripped_by == (profiles.strip_entry(wide), profiles.strip_entry(inner))


def test_a_rule_that_removes_nothing_is_not_named() -> None:
    cut = _strip("# Bug\n\nNo footer.\n", FOOTER, UNSUB)
    assert (cut.text, cut.removed, cut.stripped_by) == ("# Bug\n\nNo footer.\n", (), ())


def test_matches_past_the_bound_are_counted_and_kept() -> None:
    n = machine_blocks.STRIP_MATCHES_MAX
    cut = _strip("x." * (n + 3), BoilerplateRule(id="dot", pattern=r"\."))
    assert cut.text == "x" * n + "x.x.x."
    assert cut.capped == 3


def test_an_offset_lands_past_the_removed_spans_or_at_the_start_of_one() -> None:
    at = remapper(((2, 5, "a"), (8, 10, "b")))
    assert [at(o) for o in (0, 2, 3, 5, 6, 8, 9, 10, 12)] == [
        0,
        2,
        2,
        2,
        3,
        5,
        5,
        5,
        7,
    ]


def test_hidden_passages_and_turns_move_onto_the_stripped_text() -> None:
    text = "aaaa[boiler]bbbb[boiler]cccc"
    rule = BoilerplateRule(id="b", pattern=r"\[boiler\]")
    cut = _strip(text, rule)
    assert cut.text == "aaaabbbbcccc"
    marks = HiddenMarks((HiddenSpan("x", "vanish", "p1", 12, 16),), True)
    moved = machine_blocks.remap_marks(marks, cut.removed, cut.text)
    assert moved is not None and [(s.start, s.end) for s in moved.spans] == [(4, 8)]
    assert moved.spans[0].passage_sha256 != "x"  # hashed again over the kept text
    people = (Participant("Ada", "ada@example.com", "U1"),)
    turns = (
        Turn(1, "Ada", 0, None, None, None, 0, 4, "", None),
        Turn(2, "Ada", 0, None, None, None, 4, 12, "", None),  # boilerplate alone
        Turn(3, "Ada", 0, None, None, None, 12, 28, "", None),
    )
    tm = TurnMap(
        "chat", "issue_thread", datetime(2026, 1, 1, tzinfo=UTC), "turn", None, "", "", people,
        turns, ((16, 24, 0.2, -1),), True,
    )  # fmt: skip
    after = machine_blocks.remap_turns(tm, cut.removed)
    assert after is not None
    assert [(t.turn_id, t.char_start, t.char_end) for t in after.turns] == [(1, 0, 4), (2, 4, 12)]
    assert after.low_confidence == ()  # its words were all boilerplate


# ---- the rules a stored item names ----


def _p(*rules: BoilerplateRule, **keys: Any) -> SourceProfile:
    return SourceProfile.model_validate({"boilerplate": [r.model_dump() for r in rules], **keys})


def test_a_changed_or_removed_rule_needs_the_upstream_text_and_an_added_one_does_not() -> None:
    def refetch(by: list[str], *rules: BoilerplateRule) -> bool:
        return profiles.needs_refetch(by, profiles.strip_entries(_p(*rules)))

    by = [profiles.strip_entry(FOOTER)]
    assert not refetch(by, FOOTER)
    assert not refetch(by, FOOTER, UNSUB)  # it strips more of the stored text
    assert refetch(by, UNSUB)
    assert refetch(by, BoilerplateRule(id="footer", heading="Sent from the tracker app"))
    assert not refetch([])


def test_the_strip_digest_follows_the_strip_rules_alone() -> None:
    assert profiles.boilerplate_digest(_p()) == ""
    one = profiles.boilerplate_digest(_p(FOOTER))
    assert one and one == profiles.boilerplate_digest(_p(FOOTER, link_edges=False))
    assert one != profiles.boilerplate_digest(_p(FOOTER, UNSUB))
    block = {
        "id": "v",
        "version": 1,
        "marker": "v",
        "format": "kv",
        "fields": {"k": {"type": "keyword"}},
    }
    assert one == profiles.boilerplate_digest(_p(FOOTER, blocks=[block]))
    blocks_class = [profiles.BLOCKS_CLASS]
    assert profiles.class_digests(_p(FOOTER), blocks_class)[profiles.BLOCKS_CLASS]
    assert profiles.class_digests(_p(), blocks_class) == {profiles.BLOCKS_CLASS: ""}


def test_strip_rules_are_stored_one_row_each_in_order() -> None:
    p = _p(UNSUB, FOOTER)
    rows = [
        {"kind": kind, "rule_id": rule_id, "value": value, "version": 1}
        for kind, rule_id, value in profiles.encode(p, 1, extra={})
    ]
    assert {r["rule_id"] for r in rows if r["kind"] == "boilerplate"} == {
        "p_boilerplate_unsub",
        "p_boilerplate_footer",
    }
    assert profiles.decode(rows[::-1]).profile == p


# ---- a sync write ----


def _profile(monkeypatch: pytest.MonkeyPatch, p: SourceProfile) -> None:
    async def read(src: Any) -> StoredProfile:
        return StoredProfile(p, 1)

    monkeypatch.setattr(source_profile, "read", read)


def test_a_sync_write_stores_the_text_without_its_boilerplate_and_names_the_rules(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    chose = BoilerplateRule(id="chose", pattern=" the planner")
    _profile(monkeypatch, _p(chose, FOOTER))
    world.files = [_file("doc1", DOCS, REV1)]
    asyncio.run(source_sync.run_sync())
    ((written, _),) = world.upserts
    assert written.content == "# Design\n\nWe chose."
    assert written.description == "We chose."  # taken from the stripped text
    assert written.metadata[profiles.STRIPPED_BY_KEY] == [profiles.strip_entry(chose)]
    assert written.metadata[profiles.STRIP_PROFILE_KEY] == profiles.boilerplate_digest(
        _p(chose, FOOTER)
    )


def test_a_sync_write_under_no_strip_rule_records_no_strip(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _profile(monkeypatch, _p())
    world.files = [_file("doc1", DOCS, REV1)]
    asyncio.run(source_sync.run_sync())
    ((written, _),) = world.upserts
    assert written.content == "# Design\n\nWe chose the planner."
    assert profiles.STRIPPED_BY_KEY not in written.metadata


def test_an_unreadable_profile_strips_nothing_and_is_logged_once(
    world: _World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    async def read(src: Any) -> StoredProfile:
        raise profiles.ProfileUnreadable("p_boilerplate_x", "ValueError")

    monkeypatch.setattr(source_profile, "read", read)
    with caplog.at_level("WARNING", logger=source_profile.log.name):
        assert asyncio.run(source_profile.strip_for(world.sources[0])) is None
        assert asyncio.run(source_profile.strip_text(world.sources[0], "text")) == "text"
    assert [r.getMessage() for r in caplog.records if "unread" in r.getMessage()] == [
        f"source profile unread, nothing stripped: source={world.sources[0].source_id} "
        "row=p_boilerplate_x"
    ]


def test_a_given_description_is_stripped_by_the_same_rules(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _profile(monkeypatch, _p(UNSUB))
    f = _file("chat1", DOCS, REV1)
    uri = source_sync.source_uri_of(f)
    with pipeline_actor(SYNC_WORKER_ACTOR):
        written = asyncio.run(
            source_sync.write_document(
                world.sources[0],
                f,
                uri,
                "Ada: the parser drops a row. [unsubscribe](https://lists.example.com/u)",
                ingested_format="markdown",
                description="Ada: the parser drops a row. [unsubscribe](https://lists.example.com/u)",
            )
        )
    assert written
    ((request, _),) = world.upserts
    assert request.description == request.content == "Ada: the parser drops a row. "


def test_a_reconversion_compares_the_text_as_its_write_would_store_it(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A copy stored with a picture's bytes in a code sample, under a strip rule: its
    export, stripped, is the stored text, so it is not written again, and it is not
    fetched again at its revision."""
    _profile(monkeypatch, _p(BoilerplateRule(id="sent", pattern=r"\n-- sent from the tracker")))
    sample = "# Export\n\n```md\n[image1]: <data:image/png;base64,AAAA>\n```\n"
    world.files = [_file("doc1", DOCS, REV1)]
    world.file_answers["doc1"] = httpx.Response(200, text=f"{sample}\n-- sent from the tracker")
    _stored(world, "doc1", DOCS, sample)
    asyncio.run(source_sync.run_sync(full=True))
    assert world.upserts == []
    detail = json.loads(world.states["decks"]["detail"])
    assert detail["pictures_checked"] == {"doc1": REV1}
    exports = len([r for r in world.requests if r.url.path.endswith("/export")])
    asyncio.run(source_sync.run_sync(full=True))
    assert len([r for r in world.requests if r.url.path.endswith("/export")]) == exports


async def test_a_mebibyte_strip_runs_in_a_worker_thread_while_the_loop_ticks(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _profile(monkeypatch, _p(FOOTER, UNSUB))
    ran_on: list[int] = []
    took: list[float] = []
    real = machine_blocks.strip

    def spy(*a: Any) -> machine_blocks.Stripped:
        ran_on.append(threading.get_ident())
        start = time.perf_counter()
        try:
            return real(*a)
        finally:
            took.append(time.perf_counter() - start)

    monkeypatch.setattr(machine_blocks, "strip", spy)
    text = (TEXT * ((1 << 20) // len(TEXT) + 1))[: 1 << 20]
    with untraced():
        got, lag = await worst_lag(source_profile.strip_text(world.sources[0], text))
    assert ran_on and ran_on[0] != threading.get_ident()
    assert "Reply above" not in got
    # matches past the bound stay
    assert got.count("[unsub") == text.count("[unsub") - machine_blocks.STRIP_MATCHES_MAX
    # A strip on the loop would stall it as long as the strip took: a loaded machine slows both.
    assert lag < max(0.05, max(took) / 2), f"the loop stalled {lag * 1000:.0f} ms"
