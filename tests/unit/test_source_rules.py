"""A source's exclusion rules: a typed value parsed into the keys the sync and governance
compare (and every refusal), the occurrence window across daylight-saving changes, a
Slack thread link into its thread's key, a stored row decoded only when its keys are the
value's, a rule matched against what an item says of itself, and the profile rows of the
rules table, which no reader takes for a rule."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from server.core.errors import BadConfigError
from server.knowledge.app.source_rules import decoded
from server.knowledge.domain import source_rules as sr
from server.knowledge.domain.discussion import ItemMeta, speaker_key
from server.knowledge.domain.source_profile import PROFILE_RULE_KINDS
from server.knowledge.domain.source_rules import (
    Rule,
    RuleSet,
    RulesUnreadable,
    TurnHeader,
    decode_rule,
    default_stored_item_meta,
    occurrence_window,
    parse_rule,
    thread_value,
)
from server.knowledge.domain.sources import KnowledgeSource
from server.knowledge.store import source_rules as store
from tests.unit.ch_fake import RecordingCH

ROOT = Path(__file__).resolve().parents[2]
NOW = datetime(2026, 12, 13, 13, 0, tzinfo=UTC)


def _rule(source_kind: str, kind: str, value: dict[str, str], rule_id: str = "r_1") -> Rule:
    k, stored, keys = parse_rule(source_kind, kind, value, "")
    return Rule(rule_id, k, stored, keys, "", "", NOW)


def _meta(**over: Any) -> ItemMeta:
    fields: dict[str, Any] = {
        "item_id": "i1",
        "address": "https://x/i1",
        "item_type": "meeting_transcript",
        "item_time": NOW,
        "title": "",
    }
    return ItemMeta(**(fields | over))


def test_the_migration_constant_names_the_tables_file() -> None:
    names = [p.name for p in (ROOT / "schemas/migrations").glob("*_knowledge_source_rules.sql")]
    assert names == [f"{sr.SOURCE_RULES_MIGRATION:03d}_knowledge_source_rules.sql"]


# ---- parse_rule ----


def test_each_kind_parses_into_its_keys() -> None:
    assert parse_rule("gdrive", "title_contains", {"text": " Salary "}, "") == (
        "title_contains",
        {"text": "Salary"},
        ("t:salary",),
    )
    _, _, keys = parse_rule("recording", "participant", {"email": "Ana@Acme.com"}, "")
    assert keys == (speaker_key("email", "Ana@Acme.com"),)
    _, _, keys = parse_rule("recording", "participant", {"speaker_name": "Ben  Ito"}, "")
    assert keys == (speaker_key("name", "Ben  Ito"),)
    assert parse_rule("recording", "meeting", {"meeting_id": "845 1234 5678"}, "") == (
        "meeting",
        {"meeting_id": "84512345678"},
        ("m:84512345678",),
    )
    _, stored, keys = parse_rule(
        "recording",
        "occurrence",
        {"meeting_id": "84512345678", "date": "2026-12-20", "timezone": "America/Los_Angeles"},
        "",
    )
    assert stored["timezone"] == "America/Los_Angeles"
    assert keys == ("o:84512345678:2026-12-20T08:00:00Z:2026-12-21T08:00:00Z",)
    assert parse_rule("notion", "document", {"address": "https://n/p1"}, "")[2] == (
        "a:https://n/p1",
    )


@pytest.mark.parametrize(
    ("source_kind", "kind", "value", "note", "reason"),
    [
        ("web", "title_contains", {"text": "abc"}, "", "kind_not_ready"),
        ("slack", "meeting", {"meeting_id": "12345678901"}, "", "rule_kind"),
        ("notion", "participant", {"email": "a@b.c"}, "", "rule_kind"),
        ("recording", "thread", {"permalink": "x"}, "", "rule_kind"),
        ("recording", "nope", {"text": "abc"}, "", "rule_kind"),
        ("gdrive", "title_contains", {"text": "abc"}, "x" * 201, "note_long"),
        ("gdrive", "title_contains", {"text": "ab"}, "", "title_short"),
        ("gdrive", "title_contains", {"text": "a" * 65}, "", "title_long"),
        ("gdrive", "title_contains", {"text": ""}, "", "value"),
        ("gdrive", "title_contains", {"title": "abc"}, "", "value"),
        ("recording", "participant", {"email": "a@b.c", "speaker_name": "Ana"}, "", "value"),
        ("recording", "participant", {"email": "not-an-email"}, "", "value"),
        ("recording", "meeting", {"meeting_id": "12345"}, "", "meeting_id"),
        (
            "recording",
            "occurrence",
            {"meeting_id": "123456789", "date": "2026-12-20"},
            "",
            "timezone_required",
        ),
        (
            "recording",
            "occurrence",
            {"meeting_id": "123456789", "date": "20/12/2026", "timezone": "UTC"},
            "",
            "date",
        ),
        (
            "recording",
            "occurrence",
            {"meeting_id": "123456789", "date": "2026-02-30", "timezone": "UTC"},
            "",
            "date",
        ),
        (
            "recording",
            "occurrence",
            {"meeting_id": "123456789", "date": "2026-12-20", "timezone": "Mars/Base"},
            "",
            "timezone",
        ),
    ],
)
def test_every_refusal_names_its_reason(
    source_kind: str, kind: str, value: dict[str, str], note: str, reason: str
) -> None:
    with pytest.raises(BadConfigError) as e:
        parse_rule(source_kind, kind, value, note)
    assert e.value.to_detail()["reason"] == reason


def test_titles_compare_through_the_one_normalizer() -> None:
    rule = _rule("gdrive", "title_contains", {"text": "Strasse"})
    rules = RuleSet((rule,), kind="gdrive")
    assert rules.excludes(_meta(item_type="other_document", title="Hauptstraße 4")) == "r_1"
    brackets = _rule("gdrive", "title_contains", {"text": "[privileged]"})
    full_width = _meta(item_type="other_document", title="Board ［privileged］")
    assert RuleSet((brackets,), kind="gdrive").excludes(full_width) == "r_1"


# ---- occurrence_window ----


def test_an_occurrence_window_is_the_local_day_in_utc() -> None:
    start, end = occurrence_window("2026-12-20", "America/Los_Angeles")
    assert (start, end) == (
        datetime(2026, 12, 20, 8, tzinfo=UTC),
        datetime(2026, 12, 21, 8, tzinfo=UTC),
    )
    # The 18:00 instance in Los Angeles is inside its day.
    assert start <= datetime(2026, 12, 21, 2, tzinfo=UTC) < end


def test_an_occurrence_window_spans_23_or_25_hours_across_a_dst_change() -> None:
    spring = occurrence_window("2026-03-29", "Europe/Berlin")
    autumn = occurrence_window("2026-10-25", "Europe/Berlin")
    assert spring[1] - spring[0] == timedelta(hours=23)
    assert autumn[1] - autumn[0] == timedelta(hours=25)


# ---- thread_value ----


@pytest.mark.parametrize(
    ("value", "key"),
    [
        (
            {"permalink": "https://acme.slack.com/archives/C0123ABCD/p1701234567123456"},
            ("C0123ABCD", "1701234567.123456"),
        ),
        (
            {
                "permalink": "https://acme.slack.com/archives/C0123ABCD/p1701239999000100"
                "?thread_ts=1701234567.123456&cid=C0123ABCD"
            },
            ("C0123ABCD", "1701234567.123456"),
        ),
        (
            {"permalink": "https://acme.enterprise.slack.com/archives/C0123ABCD/p1701234567123456"},
            ("C0123ABCD", "1701234567.123456"),
        ),
        (
            {"channel_id": "c0123abcd", "thread_ts": "1701234567.123456"},
            ("C0123ABCD", "1701234567.123456"),
        ),
    ],
)
def test_a_thread_link_or_typed_form_names_its_thread(
    value: dict[str, str], key: tuple[str, str]
) -> None:
    assert thread_value(value) == {"channel_id": key[0], "thread_ts": key[1]}


@pytest.mark.parametrize(
    ("value", "reason"),
    [
        ({"permalink": "https://acme.slack.com/archives/G0123ABCD/p1701234567123456"}, "permalink"),
        ({"permalink": "https://acme.slack.com/archives/D0123ABCD/p1701234567123456"}, "permalink"),
        ({"permalink": "https://acme.slack.com/archives/C0123ABCD"}, "permalink"),
        ({"permalink": "https://example.com/archives/C0123ABCD/p1701234567123456"}, "permalink"),
        ({"channel_id": "C0123ABCD", "thread_ts": "1701234567"}, "value"),
    ],
)
def test_a_link_that_names_no_public_thread_is_refused(value: dict[str, str], reason: str) -> None:
    with pytest.raises(BadConfigError) as e:
        thread_value(value)
    assert e.value.to_detail()["reason"] == reason


# ---- decode_rule ----


def _row(kind: str, value: dict[str, str], keys: list[str], **over: Any) -> dict[str, Any]:
    return {
        "rule_id": "r_4",
        "kind": kind,
        "value": json.dumps(value),
        "match_keys": keys,
        "note": "",
        "created_by": "human:ana@acme.com",
        "created_at": NOW.replace(tzinfo=None),
        **over,
    }


def test_a_stored_row_decodes_when_its_keys_are_its_values() -> None:
    rule = decode_rule(
        _row("title_contains", {"text": "Salary"}, ["t:salary"]), source_kind="gdrive"
    )
    assert (rule.rule_id, rule.match_keys, rule.created_at) == ("r_4", ("t:salary",), NOW)


_OCCURRENCE = {"meeting_id": "84512345678", "date": "2026-12-20", "timezone": "Europe/Berlin"}


def test_an_occurrence_row_decodes_whatever_window_its_key_holds() -> None:
    """The key's window comes from the time-zone database, which an update can move; the
    rule still reads, under this build's keys, and matches on its value."""
    shifted = "o:84512345678:2026-12-19T22:00:00Z:2026-12-20T22:00:00Z"
    rule = decode_rule(_row("occurrence", _OCCURRENCE, [shifted]), source_kind="recording")
    assert rule.match_keys == ("o:84512345678:2026-12-19T23:00:00Z:2026-12-20T23:00:00Z",)
    ruleset = RuleSet((rule,), kind="recording")
    at = datetime(2026, 12, 20, 22, 30, tzinfo=UTC)  # 23:30 in Berlin, past the key's window
    assert ruleset.excludes(_meta(meeting_id="84512345678", starts_at=at)) == "r_4"


@pytest.mark.parametrize(
    "row",
    [
        _row("title_contains", {"text": "Salary"}, ["t:other"]),  # keys not the value's
        _row("occurrence", _OCCURRENCE, ["o:84599999999:x:y"]),  # another meeting's key
        _row("occurrence", _OCCURRENCE, ["o:84512345678:x:y", "m:84512345678"]),  # two keys
        _row("future_kind", {"x": "y"}, ["x:y"]),  # a kind this build does not read
        {**_row("title_contains", {"text": "Salary"}, ["t:salary"]), "value": "not json"},
        _row("title_contains", {"text": "Salary"}, ["t:salary"], created_at="yesterday"),
        {"rule_id": "r_4"},
    ],
)
def test_a_row_this_build_cannot_read_is_unreadable_never_no_rule(row: dict[str, Any]) -> None:
    with pytest.raises(RulesUnreadable):
        decode_rule(row, source_kind="recording")


# ---- profile rows ----

SID = "11111111-2222-4333-8444-555555555555"
DECKS = KnowledgeSource(org="o", namespace="n", name="decks", kind="gdrive", source_id=SID)


def _stored(rule_id: str, kind: str, value: dict[str, str], keys: list[str], v: int) -> Any:
    return _row(kind, value, keys, rule_id=rule_id, source_id=SID, version=v)


def test_decoded_skips_profile_rows() -> None:
    """A profile row is neither a rule nor unreadable, and adds no version a caller
    compares."""
    rows = [_stored("r_1", "title_contains", {"text": "Salary"}, ["t:salary"], 10)]
    rows += [
        _stored(f"p_{kind}_a", kind, {"pattern": "ACME-[0-9]+"}, [], 20 + n)
        for n, kind in enumerate(PROFILE_RULE_KINDS)
    ]
    rules, bad = decoded(DECKS, rows)
    assert [r.rule_id for r in rules.rules] == ["r_1"]
    assert rules.versions == (("r_1", 10),)
    assert bad == []


def test_decoded_still_refuses_an_unknown_kind() -> None:
    rows = [
        _stored("r_1", "title_contains", {"text": "Salary"}, ["t:salary"], 10),
        _stored("r_2", "future_kind", {"x": "y"}, ["x:y"], 11),
    ]
    rules, bad = decoded(DECKS, rows)
    assert [r.rule_id for r in rules.rules] == ["r_1"]
    assert bad == ["r_2"]


@pytest.mark.source_controls  # the real statements, not the unit stubs
async def test_every_exclusion_reader_skips_profile_kinds() -> None:
    """The filter is in the statement, so profile rows use up no read limit; the read
    that blanks a removed source's rows takes them too."""
    ch = RecordingCH(strict=False)
    await store.read_active("o", "n", ["decks"], ch=ch)
    await store.active_rule_ids("o", [("n", "decks")], ch=ch)
    await store.rules_version("o", "n", "decks", ch=ch)
    await store.ruled_sources(ch=ch)
    await store.read_active("o", "n", ["decks"], with_profile=True, ch=ch)
    *readers, blanking = ch.calls
    for call in readers:
        assert "kind NOT IN {profile_kinds:Array(String)}" in call.sql, call.sql
        assert call.params["profile_kinds"] == list(PROFILE_RULE_KINDS)
    assert "profile_kinds" not in blanking.sql and "profile_kinds" not in blanking.params


# ---- matching ----


def test_the_first_rule_by_number_excludes() -> None:
    a = _rule("gdrive", "title_contains", {"text": "salary"}, "r_2")
    b = _rule("gdrive", "title_contains", {"text": "review"}, "r_5")
    meta = _meta(item_type="other_document", title="Salary review")
    assert RuleSet((a, b), kind="gdrive").excludes(meta) == "r_2"


def test_a_recording_title_rule_reads_the_topic_alone() -> None:
    rule = _rule("recording", "title_contains", {"text": "1:1"})
    rules = RuleSet((rule,), kind="recording")
    listed = _meta(title="Meeting 123456789 2026-11-04 11:15 UTC")
    assert rules.match(rule, listed) is None
    assert rules.why_unchecked(rule, listed) == "no_topic"
    assert rules.match(rule, _meta(title=listed.title, topic="Board sync")) is None
    assert rules.why_unchecked(rule, _meta(topic="Board sync")) == ""
    hit = rules.match(rule, _meta(title=listed.title, topic="Weekly 1:1"))
    assert hit is not None and hit.field == "topic"
    for text in ("utc", "meeting", "2026-11-04", "23456"):
        r = _rule("recording", "title_contains", {"text": text})
        assert (
            RuleSet((r,), kind="recording").match(r, _meta(title=listed.title, topic="Board sync"))
            is None
        )
    retitled = _meta(title="Meeting · 2026-11-04 11:15 UTC")
    assert rules.match(rule, retitled) is None and rules.why_unchecked(rule, retitled) == "no_topic"
    # A Drive title rule reads the title.
    drive = _rule("gdrive", "title_contains", {"text": "1:1"})
    hit = RuleSet((drive,), kind="gdrive").match(drive, _meta(title="Weekly 1:1"))
    assert hit is not None and hit.field == "title"


def test_a_participant_rule_needs_participant_data_of_its_identifier() -> None:
    email = _rule("recording", "participant", {"email": "ana@acme.com"})
    rules = RuleSet((email,), kind="recording")
    assert rules.why_unchecked(email, _meta()) == "no_participant_data"
    known = _meta(participants_known=True, participant_names=("Ana",))
    assert rules.why_unchecked(email, known) == "no_participant_emails"
    with_email = _meta(participants_known=True, participant_emails=("ANA@acme.com",))
    hit = rules.match(email, with_email)
    assert hit is not None and hit.field == "participant"
    # An other_document is never unchecked: it has no participants to read.
    assert rules.unchecked(_meta(item_type="other_document")) == ()


def test_a_channel_day_is_judged_by_item_rules_only() -> None:
    person = _rule("recording", "participant", {"email": "ana@acme.com"})
    title = _rule("gdrive", "title_contains", {"text": "general"}, "r_2")
    document = _rule("gdrive", "document", {"address": "slack://T1/C1/2026-12-01"}, "r_3")
    day = _meta(
        item_type="slack_channel_day",
        address="slack://T1/C1/2026-12-01",
        title="#general 2026-12-01",
        participants_known=True,
        participant_emails=("ana@acme.com",),
        item_rules_only=True,
    )
    rules = RuleSet((person, title, document))
    assert rules.match(person, day) is None and rules.match(title, day) is None
    assert rules.unchecked(day) == ()
    assert rules.excludes(day) == "r_3"
    whole = _meta(
        item_type="slack_thread", participants_known=True, participant_emails=("ana@acme.com",)
    )
    assert rules.match(person, whole) is not None


def test_participant_keys_are_speaker_keys() -> None:
    for field, ident, kind in (
        ("email", "Ana@Acme.com", "email"),
        ("slack_user_id", "U0ABC", "slack_id"),
        ("speaker_name", "Ben Ito", "name"),
    ):
        _, _, keys = parse_rule("recording", "participant", {field: ident}, "")
        assert keys == (speaker_key(kind, ident),)  # type: ignore[arg-type]
        assert keys[0].startswith(f"{kind}:")


# ---- stored items as their rules read them ----


def test_a_stored_item_reads_its_topic_and_participants_from_the_turn_map_header() -> None:
    header = TurnHeader(
        topic="Weekly 1:1",
        participant_emails=("ana@acme.com",),
        speaker_keys=("email:ben@acme.com", "slack_id:u0abc", "name:carla"),
    )
    md = {
        "source_item_type": "meeting_transcript",
        "topic": "ignored",
        "source_meeting_id": "84512345678",
        "ingested_format": "transcript",
        "source_modified_at": NOW.isoformat(),
    }
    meta = default_stored_item_meta(uri="zoom://u1", title="t", metadata=md, header=header)
    assert meta.topic == "Weekly 1:1" and meta.meeting_id == "84512345678"
    assert meta.participant_emails == ("ana@acme.com", "ben@acme.com")
    assert (meta.participant_slack_ids, meta.participant_names) == (("u0abc",), ("carla",))
    assert meta.participants_known and meta.starts_at == NOW
    bare = default_stored_item_meta(
        uri="zoom://u2",
        title="Meeting 84512345678 2026-11-04 11:15 UTC",
        metadata={"source_item_type": "meeting_transcript", "topic": "ignored"},
        header=None,
    )
    assert bare.topic == "" and not bare.participants_known
    assert bare.meeting_id == "84512345678"
    assert (
        default_stored_item_meta(uri="u", title="Notes", metadata={}, header=None).meeting_id == ""
    )


def test_each_rule_row_is_its_tables_columns() -> None:
    """FINAL serves a rule's newest row whole: a column a builder leaves out lands its
    DEFAULT over the stored value (the added row, the removed row, and a note rewrite's
    row, which carries the version it is written at)."""
    from server.knowledge.domain.sources import KnowledgeSource
    from server.knowledge.store import source_rules as store
    from tests.unit.schema_ddl import column_names

    sid = "11111111-2222-4333-8444-555555555555"
    src = KnowledgeSource(org="o", namespace="n", name="calls", kind="recording", source_id=sid)
    rule = Rule("r_1", "title_contains", {"text": "Salary"}, ("t:salary",), "", "", NOW)
    added = store.rule_row(src, rule, actor="ana", version=1)
    removed = store.removed_row(
        src, "r_1", "title_contains", created_by="ana", created_at=NOW, actor="ana", version=2
    )
    rewritten = {**store._stored("o", "n", {**added, "created_at": NOW}), "version": 3}
    schema = set(column_names("knowledge_source_rules", materialized=False))
    for row in (added, removed, rewritten):
        assert set(row) == schema, set(row) ^ schema
