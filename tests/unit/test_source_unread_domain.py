"""What a full listing did not read, as pure logic: the sample draws round robin across the
reasons within its bound, each part apart, so private entries never take a shared row's
place; a part is truncated when an address it noted is not stored; a repeated (reason,
address) counts once; a chat channel entry's reason; a platform admin's merge of the two
parts; and a stored summary reads back as it was written."""

from __future__ import annotations

import json
import re
from pathlib import Path

from server.knowledge.domain.source_unread import (
    PERSON_LINES_MAX,
    REASONS,
    UNREAD_SAMPLE_MAX,
    Entry,
    Part,
    PersonLine,
    Summary,
    Tally,
    channel_reason,
    lined_entries,
    merged,
    person_lines,
    sample,
)

ROOT = Path(__file__).resolve().parents[2]


def _entries(reason: str, n: int, *, private: bool = False) -> list[Entry]:
    return [
        Entry(reason, f"https://docs.example.com/{reason}/{i}", item_private=private)
        for i in range(n)
    ]  # type: ignore[arg-type]


def test_the_sample_draws_round_robin_across_reasons_in_order_up_to_its_bound() -> None:
    t = Tally()
    for e in [*_entries("too_large", 400), *_entries("excluded", 400)]:
        t.note(e)
    drawn = sample(t.per_reason)
    assert len(drawn) == UNREAD_SAMPLE_MAX
    # `excluded` leads REASONS, so it is drawn first in each round, and neither crowds out.
    assert [e.reason for e in drawn[:4]] == ["excluded", "too_large", "excluded", "too_large"]
    assert sum(e.reason == "excluded" for e in drawn) == UNREAD_SAMPLE_MAX // 2
    # No reason passed its own bound, yet the sample left 300 addresses out.
    assert not t.cut and t.part(stored=len(drawn)).truncated
    assert sample({"over_budget": _entries("over_budget", 3)}, limit=10) == _entries(
        "over_budget", 3
    )


def test_a_reason_the_order_does_not_know_is_drawn_after_the_known_ones() -> None:
    drawn = sample({"later": [Entry("later", "a")], "over_budget": [Entry("over_budget", "b")]})  # type: ignore[arg-type]
    assert [e.reason for e in drawn] == ["over_budget", "later"]


def test_private_entries_leave_the_shared_sample_and_its_truncation_unchanged() -> None:
    shared, private = Tally(), Tally()
    for e in _entries("excluded", 10):
        shared.note(e)

    def recorded() -> tuple[list[Entry], Part]:
        drawn = sample(shared.per_reason)
        return drawn, shared.part(stored=len(drawn))

    before = recorded()
    for e in _entries("excluded", 600, private=True):
        private.note(e)
    assert recorded() == before
    assert not shared.cut and not before[1].truncated
    assert private.cut and len(sample(private.per_reason)) == UNREAD_SAMPLE_MAX
    assert private.counts["excluded"] == 600


def test_a_repeated_reason_and_address_counts_once_and_an_address_less_one_every_time() -> None:
    t = Tally()
    for _ in range(3):
        t.note(Entry("excluded", "https://docs.example.com/a", rule_id="r_1"))
    t.note(Entry("too_large", "https://docs.example.com/a"))
    t.note(Entry("excluded", ""))
    t.note(Entry("excluded", ""))
    assert t.counts == {"excluded": 3, "too_large": 1}
    assert [e.address for e in t.per_reason["excluded"]] == ["https://docs.example.com/a"]


def test_counts_with_no_address_never_truncate_the_sample() -> None:
    t = Tally()
    t.add({"too_large": 4, "over_cap": 0})
    assert t.part() == Part(counts={"too_large": 4})


def test_a_part_is_truncated_when_an_address_it_sampled_is_not_stored() -> None:
    t = Tally()
    for e in _entries("excluded", 3):
        t.note(e)
    assert not t.part(stored=3).truncated and t.part(stored=3).stored_rows == 3
    assert t.part(stored=0).truncated  # no row kept, as for a private part with no mirror


def test_holds_count_a_document_once_under_excluded_and_once_on_each_entry() -> None:
    t = Tally()
    t.hold("sx_a", "https://docs.example.com/1")
    t.hold("sx_a", "https://docs.example.com/1")  # held twice in one listing
    t.hold("sx_b", "https://docs.example.com/1")  # held by a second entry
    t.hold("sx_a", "https://docs.example.com/2")
    assert t.counts == {"excluded": 2}
    assert t.held == {"sx_a": 2, "sx_b": 1}
    assert t.per_reason == {} and not t.cut  # a hold is never sampled


def test_lines_keep_the_entries_with_the_most_holds_dated_oldest_first() -> None:
    held = {f"sx_{i:04}": i + 1 for i in range(PERSON_LINES_MAX + 5)}
    lined = lined_entries(held)
    assert len(lined) == PERSON_LINES_MAX
    assert "sx_0000" not in lined  # the fewest holds lose their line
    dated = {"sx_0204": "2026-02-01T00:00:00+00:00", "sx_0201": ""}
    dated["sx_0202"] = "2026-01-01T00:00:00+00:00"
    lines = Tally().part(person=person_lines(held, dated)).person
    assert [line.entry_id for line in lines] == ["sx_0202", "sx_0204", "sx_0201"]
    assert lines[-1] == PersonLine("sx_0201", "", 202)  # a date that could not be read last


def test_a_chat_channel_entrys_reason() -> None:
    assert channel_reason({"status": "not_in_channel", "follow": "pending_notice"}) == "not_member"
    assert channel_reason({"status": "channel_external"}) == "shared_channel"
    assert channel_reason({"status": "ok", "follow": "pending_notice"}) == "pending_notice"
    assert channel_reason({"status": "ok", "follow": "follow_capped"}) == "over_cap"
    assert channel_reason({"status": "ok", "follow": "reading"}) is None
    assert channel_reason({"status": "channel_private"}) is None


def test_a_platform_admins_merge_leaves_an_uncounted_reason_out_and_sums_the_rest() -> None:
    shared = Part(counts={"excluded": 2, "acl_stale": 3}, stored_rows=2)
    private = Part(counts={"excluded": 1}, uncounted=("acl_stale",), truncated=True)
    both = merged(shared, private)
    assert both.counts == {"excluded": 3} and both.uncounted == ("acl_stale",)
    assert both.truncated and both.stored_rows == 2
    assert all(n >= 0 for n in both.counts.values())


def test_a_summary_reads_back_as_it_was_stored_and_anything_else_as_none() -> None:
    summary = Summary(
        "p1",
        "2026-01-02T03:04:05+00:00",
        Part(
            counts={"excluded": 2},
            person=(PersonLine("sx_a", "2026-01-01T00:00:00+00:00", 2),),
            stored_rows=2,
        ),
        Part(counts={"acl_stale": 4}, uncounted=("over_budget",), truncated=True),
    )
    assert Summary.of(json.loads(json.dumps(summary.stored()))) == summary
    assert Summary.of(None) is None and Summary.of({"at": "x"}) is None
    odd = Summary.of(
        {
            "listing_id": "p",
            "shared": {"counts": {"x": -1, "y": True, "z": 2}, "stored_rows": -3},
        }
    )
    assert odd is not None and odd.shared == Part(counts={"z": 2}) and odd.private == Part()


def test_every_reason_is_one_the_table_comment_names() -> None:
    ddl = (ROOT / "schemas/migrations/434_knowledge_source_unread.sql").read_text()
    named = re.findall(r"--.*", ddl.split("`reason`")[0].split("`session_id`")[1])
    assert set(REASONS) == {w for line in named for w in re.findall(r"[a-z_]+", line)}
    assert REASONS[0] == "excluded" and len(REASONS) == len(set(REASONS))
