"""A source's controls and changes as stored, and the pure rules over them: what a row
decodes to and what this build refuses to read, the partial update, the preview hash and
its buckets, which items a change deletes, the blocked reasons a turn or a pass leaves,
and the governance row a writer's delta leaves."""

from __future__ import annotations

import hashlib
import json
import re
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from server.core.errors import BadConfigError
from server.knowledge.domain import source_controls as sc
from server.knowledge.domain.source_controls import (
    Controls,
    ControlsUnreadable,
    Item,
    RetentionRequest,
    StateDelta,
    StoredControls,
)
from server.knowledge.domain.sources import WORKER_KIND

SID = "11111111-2222-4333-8444-555555555555"
NOW = datetime(2026, 12, 13, 13, 2, tzinfo=UTC)


def _row(**over: Any) -> dict[str, Any]:
    return {
        "source_id": SID,
        "retention_days": 30,
        "retention_scope": "",
        "follow_store": 0,
        "recording_links": 0,
        "optout_reaction": "",
        "secret_policy": "",
        "secret_allow_patterns": [],
        "exclude_authors": ["answer_app"],
        "bot_threads_exclude": 0,
        "bot_threads_keep_channels": [],
        "bot_threads_keep_authors": [],
        "bot_threads_keep_channel_prefixes": [],
        "backfill_days": None,
        "disclosure": "",
        "version": 7,
        **over,
    }


def _change(**over: Any) -> dict[str, Any]:
    at = datetime(2026, 12, 13, 14, 0)
    return {
        "change_id": "pc_31",
        "source_id": SID,
        "cause": "retention",
        "rule_id": "",
        "state": "pending",
        "deletes_at": at,
        "documents": 214,
        "by_type": json.dumps({"meeting_transcript": 214}),
        "previous": json.dumps({"retention_days": 90, "retention_scope": "all"}),
        "next": json.dumps({"retention_days": 30, "retention_scope": "all"}),
        "confirmed_by": "ana",
        "created_at": at - timedelta(hours=1),
        "changed_at": at - timedelta(hours=1),
        **over,
    }


class TestDecodeControls:
    def test_a_row_of_another_source_id_answers_the_defaults(self) -> None:
        got = sc.decode_controls(_row(source_id="other"), kind="gdrive", source_id=SID)
        assert got == StoredControls(Controls(SID, 0, "discussions"), "")

    def test_a_stored_row_decodes_with_its_scope_resolved_by_kind(self) -> None:
        got = sc.decode_controls(_row(), kind="gdrive", source_id=SID)
        assert (got.controls.retention_days, got.controls.retention_scope) == (30, "discussions")
        assert (got.raw_scope, got.version) == ("", 7)
        assert (
            sc.decode_controls(_row(), kind="recording", source_id=SID).controls.retention_scope
            == "all"
        )

    @pytest.mark.parametrize(
        ("kind", "over"),
        [
            ("gdrive", {"retention_days": 36501}),
            ("gdrive", {"retention_scope": "weekly"}),
            ("gdrive", {"follow_store": 1}),
            ("recording", {"follow_store": 2}),
            ("recording", {"optout_reaction": "x" * 101}),
            ("slack", {"optout_reaction": "x" * 101}),
            ("gdrive", {"retention_days": 0, "optout_reaction": "no_entry"}),
            ("gdrive", {"retention_days": "thirty"}),
            ("gdrive", {"secret_policy": "shred"}),
            ("gdrive", {"secret_allow_patterns": "acme-.*"}),
            ("gdrive", {"secret_allow_patterns": ["x" * 201]}),
            ("gdrive", {"secret_allow_patterns": ["a"] * 51}),
            ("gdrive", {"disclosure": "everyone"}),
        ],
    )
    def test_a_value_this_build_does_not_write_is_unreadable(
        self, kind: str, over: dict[str, Any]
    ) -> None:
        with pytest.raises(ControlsUnreadable):
            sc.decode_controls(_row(**over), kind=kind, source_id=SID)

    def test_a_secret_policy_and_its_allow_patterns_decode(self) -> None:
        row = _row(secret_policy="hold", secret_allow_patterns=["acme-\\d+"])
        got = sc.decode_controls(row, kind="gdrive", source_id=SID).controls
        assert (got.secret_policy, got.secret_allow_patterns) == ("hold", ("acme-\\d+",))

    def test_github_decodes_its_retention(self) -> None:
        row = _row(retention_days=365, retention_scope="all")
        got = sc.decode_controls(row, kind="github", source_id=SID).controls
        assert (got.retention_days, got.retention_scope) == (365, "all")

    # Fails when a stored `off` reads as the default, or the default as anything but the
    # declassify role.
    def test_a_disclosure_option_decodes(self) -> None:
        stored = sc.decode_controls(_row(), kind="gdrive", source_id=SID).controls
        assert (stored.disclosure, stored.discloses) == ("declassify_role", True)
        off = sc.decode_controls(_row(disclosure="off"), kind="gdrive", source_id=SID).controls
        assert (off.disclosure, off.discloses) == ("off", False)

    # Fails when a row of another source, or a value this build does not write, allows
    # disclosure by mistake.
    def test_disclosure_of_reads_the_sources_own_row(self) -> None:
        assert sc.disclosure_of(None, SID) == "declassify_role"
        assert sc.disclosure_of(_row(disclosure="off"), SID) == "off"
        assert sc.disclosure_of(_row(disclosure="off", source_id="other"), SID) == (
            "declassify_role"
        )
        assert sc.disclosure_of(_row(disclosure="everyone"), SID) == "off"

    # Fails when a value this build does not write reads as an option the source stores,
    # `off` included: a read would answer it as the source's choice.
    def test_stored_disclosure_tells_an_unwritten_value_from_a_stored_off(self) -> None:
        assert sc.stored_disclosure(None, SID) == "declassify_role"
        assert sc.stored_disclosure(_row(), SID) == "declassify_role"
        assert sc.stored_disclosure(_row(disclosure="off"), SID) == "off"
        assert sc.stored_disclosure(_row(disclosure="off", source_id="other"), SID) == (
            "declassify_role"
        )
        assert sc.stored_disclosure(_row(disclosure="everyone"), SID) is None

    def test_slack_decodes_its_retention_and_its_reaction(self) -> None:
        assert "slack" in sc.RETENTION_KINDS and sc.REACTION_KINDS == {"slack"}
        row = _row(retention_days=30, optout_reaction="no_entry_sign")
        got = sc.decode_controls(row, kind="slack", source_id=SID).controls
        assert (got.retention_days, got.optout_reaction) == (30, "no_entry_sign")


class TestMerge:
    def test_an_omitted_field_keeps_its_value(self) -> None:
        stored = StoredControls(Controls(SID, 30, "all"), "all")
        assert (
            sc.merge("gdrive", stored, RetentionRequest(retention_days=60)).retention_scope == "all"
        )
        assert (
            sc.merge(
                "gdrive", stored, RetentionRequest(retention_scope="discussions")
            ).retention_days
            == 30
        )
        assert sc.merge("gdrive", stored, RetentionRequest(retention_days=0)).retention_days == 0

    def test_notion_needs_all_named_once(self) -> None:
        blank = StoredControls(sc.defaults("notion", SID), "")
        with pytest.raises(BadConfigError) as e:
            sc.merge("notion", blank, RetentionRequest(retention_days=30))
        assert e.value.extra["reason"] == "scope_required"
        named = StoredControls(Controls(SID, 0, "all"), "all")
        assert sc.merge("notion", named, RetentionRequest(retention_days=30)).retention_days == 30
        sent = sc.merge("linear", blank, RetentionRequest(retention_days=30, retention_scope="all"))
        assert sent.retention_days == 30

    def test_github_needs_all_named_once(self) -> None:
        """An issue is no meeting transcript: retention there names every document."""
        blank = StoredControls(sc.defaults("github", SID), "")
        with pytest.raises(BadConfigError) as e:
            sc.merge("github", blank, RetentionRequest(retention_days=365))
        assert e.value.extra["reason"] == "scope_required"
        sent = sc.merge(
            "github", blank, RetentionRequest(retention_days=365, retention_scope="all")
        )
        assert (sent.retention_days, sent.retention_scope) == (365, "all")

    def test_out_of_range_days_are_refused(self) -> None:
        blank = StoredControls(sc.defaults("gdrive", SID), "")
        with pytest.raises(BadConfigError) as e:
            sc.merge("gdrive", blank, RetentionRequest(retention_days=36501))
        assert e.value.extra["reason"] == "out_of_range"


class TestBackfillWindow:
    ADDED = datetime(2026, 6, 1, tzinfo=UTC)

    def test_an_assigned_sources_window_decodes_and_null_reads_every_item(self) -> None:
        """Fails when a stored window is lost on the read, NULL reads as 0, a row without
        the column reads as every item, or a source of another kind decodes one."""
        got = sc.decode_controls(
            _row(retention_days=0, backfill_days=365), kind="mcp", source_id=SID
        )
        assert got.controls.backfill_days == 365 and got.controls.retention_scope == "all"
        assert sc.decode_controls(_row(), kind="mcp", source_id=SID).controls.backfill_days is None
        without = {k: v for k, v in _row().items() if k != "backfill_days"}
        with pytest.raises(ControlsUnreadable):
            sc.decode_controls(without, kind="mcp", source_id=SID)
        assert (
            sc.decode_controls(
                _row(backfill_days=0), kind="mcp", source_id=SID
            ).controls.backfill_days
            == 0
        )
        for over in ({"backfill_days": 36501}, {"backfill_days": -1}, {"backfill_days": "a"}):
            with pytest.raises(ControlsUnreadable):
                sc.decode_controls(_row(**over), kind="mcp", source_id=SID)
        with pytest.raises(ControlsUnreadable):
            sc.decode_controls(_row(backfill_days=30), kind="gdrive", source_id=SID)

    def test_an_assigned_source_takes_retention(self) -> None:
        """Fails when retention on an assigned source reads as unreadable, which blocks it."""
        assert WORKER_KIND in sc.RETENTION_KINDS
        got = sc.decode_controls(_row(retention_days=90), kind="mcp", source_id=SID).controls
        assert got.retention_days == 90

    def test_the_window_counts_back_from_the_sources_creation(self) -> None:
        """Fails when 0 reads items from before the source was added, which Slack's 0 never
        does, or a window counts from anything but the creation."""

        def floor(days: int | None) -> datetime | None:
            return Controls(SID, backfill_days=days).item_floor(self.ADDED)

        assert floor(None) is None
        assert floor(0) == self.ADDED
        assert floor(30) == self.ADDED - timedelta(days=30)
        # Slack's floor from the same anchor and days: the two meanings of 0 and 30 agree.
        from server.knowledge.domain import slack

        for days in (0, 30):
            assert floor(days) == slack.read_floor(self.ADDED.isoformat(), days)

    def test_the_upload_floor_is_the_later_of_retention_and_the_window(self) -> None:
        now = datetime(2026, 12, 1, tzinfo=UTC)
        assert Controls(SID).upload_floor(self.ADDED, now) is None
        assert Controls(SID, 30).upload_floor(self.ADDED, now) == sc.retention_cutoff(30, now)
        assert Controls(SID, backfill_days=10).upload_floor(
            self.ADDED, now
        ) == self.ADDED - timedelta(days=10)
        both = Controls(SID, 365, backfill_days=10)
        assert both.upload_floor(self.ADDED, now) == self.ADDED - timedelta(days=10)
        assert Controls(SID, 30, backfill_days=365).upload_floor(
            self.ADDED, now
        ) == sc.retention_cutoff(30, now)

    def test_an_item_is_past_retention_or_before_the_window_by_its_own_floor(self) -> None:
        """Fails when an item time inside retention counts as past it, one before the
        cut-off does not, or the window's floor is not the one that counts back from the
        source's creation; a source with neither keeps nothing out."""
        now = datetime(2026, 12, 1, tzinfo=UTC)
        old = self.ADDED - timedelta(days=100)
        window = Controls(SID, backfill_days=30)
        assert window.before_window(old, self.ADDED)
        assert not window.before_window(self.ADDED - timedelta(days=29), self.ADDED)
        assert not window.past_retention(old, now)
        retention = Controls(SID, 30)
        assert retention.past_retention(now - timedelta(days=31), now)
        assert not retention.past_retention(now - timedelta(days=29), now)
        assert not retention.before_window(old, self.ADDED)
        assert not Controls(SID).past_retention(old, now)
        assert not Controls(SID).before_window(old, self.ADDED)

    def test_a_save_keeps_the_window_sends_one_or_clears_it(self) -> None:
        """Fails when a retention change drops the window, `backfill_all` keeps it, or a sent
        window does not replace it."""
        stored = StoredControls(Controls(SID, 0, "all", backfill_days=365), "")
        assert sc.merge("mcp", stored, RetentionRequest(retention_days=30)).backfill_days == 365
        assert sc.merge("mcp", stored, RetentionRequest(backfill_days=0)).backfill_days == 0
        assert sc.merge("mcp", stored, RetentionRequest(backfill_all=True)).backfill_days is None
        kept = sc.merge("mcp", stored, RetentionRequest(backfill_days=730))
        assert (kept.retention_days, kept.backfill_days) == (0, 730)

    def test_an_applied_change_keeps_the_window(self) -> None:
        """Fails when a retention change applied after its hour drops the window saved
        beside it."""
        now = StoredControls(Controls(SID, 90, "all", backfill_days=0), "", 3)
        got = sc.applied(now, sc.decode_change(_change()))
        assert (got.retention_days, got.backfill_days) == (30, 0)


class TestChanges:
    def test_a_change_row_decodes_with_every_item_type(self) -> None:
        got = sc.decode_change(_change())
        assert got.by_type == {
            "meeting_transcript": 214,
            "slack_thread": 0,
            "slack_channel_day": 0,
            "other_document": 0,
            "pr_description": 0,
        }
        assert got.deletes_at.tzinfo is not None and got.wire_cause(admin=False) == "retention"
        rule = sc.decode_change(_change(cause="rule", rule_id="r_14"))
        assert (rule.wire_cause(admin=True), rule.wire_cause(admin=False)) == ("rule:r_14", "rule")

    @pytest.mark.parametrize(
        "over",
        [
            {"cause": "mystery"},
            {"state": "waiting"},
            {"by_type": json.dumps({"podcast": 1})},
            {"by_type": json.dumps({"meeting_transcript": True})},
            {"previous": "[]"},
            {"next": json.dumps({"retention_days": -1})},
            {"next": json.dumps({"retention_scope": "weekly"})},
            {"deletes_at": "tomorrow"},
        ],
    )
    def test_a_row_this_build_cannot_read_is_unreadable(self, over: dict[str, Any]) -> None:
        with pytest.raises(ControlsUnreadable):
            sc.decode_change(_change(**over))

    def test_acting_rows_of_another_source_are_ignored(self) -> None:
        rows = [_change(), _change(source_id="other", cause="mystery")]
        assert [c.change_id for c in sc.decode_acting(rows, SID)] == ["pc_31"]

    def test_a_change_applies_only_the_fields_it_sets(self) -> None:
        now = StoredControls(Controls(SID, 90, "all", recording_links=True), "all", 3)
        got = sc.applied(
            now, sc.decode_change(_change(next=json.dumps({"retention_days": 30, "unknown": 1})))
        )
        assert (got.retention_days, got.recording_links) == (30, True)

    def test_what_a_cancel_keeps_in_words(self) -> None:
        assert (
            sc.restored_sentence(sc.decode_change(_change())) == "Retention goes back to 90 days."
        )
        none = sc.decode_change(_change(previous=json.dumps({"retention_days": 0})))
        assert sc.restored_sentence(none) == "Retention goes back to none."
        check = sc.decode_change(_change(cause="store_check"))
        assert sc.restored_sentence(check) == "Loom keeps transcripts Zoom deleted, as before."


class TestPreview:
    def test_buckets_are_five_minutes_and_live_for_an_hour(self) -> None:
        assert sc.bucket_of(NOW) == datetime(2026, 12, 13, 13, 0, tzinfo=UTC)
        buckets = sc.live_buckets(NOW)
        assert buckets[0] == sc.bucket_of(NOW) and len(buckets) == 12
        assert all(b + sc.PREVIEW_TTL > NOW for b in buckets)
        assert buckets[-1] + sc.PREVIEW_TTL - sc.PREVIEW_BUCKET <= NOW

    def test_the_hash_reads_the_addresses_as_a_set(self) -> None:
        values = {"retention_days": 30, "retention_scope": "all"}
        a = sc.preview_sha256(values, NOW, ["b", "a", "a"])
        assert a == sc.preview_sha256(values, NOW, ["a", "b"])
        assert len(a) == 64
        assert a != sc.preview_sha256(values, NOW, ["a"])
        assert a != sc.preview_sha256({**values, "retention_days": 31}, NOW, ["a", "b"])
        assert a != sc.preview_sha256(values, NOW + sc.PREVIEW_BUCKET, ["a", "b"])

    @pytest.mark.parametrize("n", [0, 1, 2, 2001])
    def test_the_hash_is_its_head_then_the_sorted_addresses_line_ended(self, n: int) -> None:
        """Fails when a statement that hashes the head and the addresses itself no longer
        gives the hash a preview stored."""
        values = {"op": "archive_undo", "job_id": "ai_" + "a" * 24}
        uris = [f"chat://acme/C1/{i:05d}" for i in range(n)]
        whole = sc.digest_head(values, NOW) + b"".join(u.encode() + b"\n" for u in uris)
        assert (
            sc.preview_sha256(values, NOW, uris)
            == hashlib.sha256(whole if uris else whole + b"\n").hexdigest()
        )
        assert sc.digest_head(values, NOW) == (
            b'loom-source-preview:v1\n{"job_id":"ai_aaaaaaaaaaaaaaaaaaaaaaaa","op":"archive_undo"}\n'
            + b"2026-12-13T13:02:00.000Z\n"
        )

    def test_a_change_deletes_only_what_it_newly_passes(self) -> None:
        none, thirty, sixty = Controls(SID), Controls(SID, 30, "discussions"), Controls(SID, 60)
        old = Item("a", NOW - timedelta(days=40), "meeting_transcript")
        older = Item("b", NOW - timedelta(days=70), "other_document")
        young = Item("c", NOW - timedelta(days=20), "meeting_transcript")
        undated = Item("d", None, "meeting_transcript")
        doc = Item("e", NOW - timedelta(days=40), "other_document")
        items = [doc, young, old, older, undated]
        assert [i.uri for i in sc.would_delete(items, "gdrive", none, thirty, NOW)] == ["a"]
        assert [i.uri for i in sc.would_delete(items, "gdrive", none, sixty, NOW)] == ["b"]
        # Already past the old retention: not counted again.
        assert sc.would_delete(items, "gdrive", sixty, Controls(SID, 61), NOW) == []
        assert (
            sc.by_type_of(["meeting_transcript", "meeting_transcript", "x"])["meeting_transcript"]
            == 2
        )


class TestBlocked:
    def test_checked_reasons_leave_and_found_ones_join(self) -> None:
        stored = ["holds_unreadable", "unknown"]
        assert sc.merge_blocked(stored, checked=["holds_unreadable"], found=[]) == []
        got = sc.merge_blocked(stored, checked=[], found=["retention_unreadable"])
        assert got == ["retention_unreadable", "holds_unreadable"]
        assert sc.merge_blocked("not a list", checked=[], found=[]) == []


class TestStateDelta:
    def test_unsettled_ids_add_and_drop_in_order(self) -> None:
        row = sc.apply_state_delta(None, "", SID, StateDelta(add_unsettled=("pc_1", "pc_2")))
        row = sc.apply_state_delta(
            row, SID, SID, StateDelta(add_unsettled=("pc_3",), drop_unsettled=("pc_1",))
        )
        assert sc.unsettled_of(row) == ["pc_2", "pc_3"]

    def test_a_row_of_another_source_keeps_only_its_unsettled_ids(self) -> None:
        stored = {"counts": {"retention_pending": 4}, "unsettled": ["pc_1"], "pass_at": "x"}
        row = sc.apply_state_delta(stored, "other", SID, StateDelta())
        assert row == {"v": 1, "unsettled": ["pc_1"]}
        reset = sc.apply_state_delta(stored, SID, SID, StateDelta(reset=True))
        assert reset == {"v": 1, "unsettled": ["pc_1"]}

    def test_counts_read_zero_when_absent_or_not_counts(self) -> None:
        row = sc.apply_state_delta(None, "", SID, StateDelta(counts={"retention_pending": 3}))
        assert sc.counts_of(row) == {
            "retention_pending": 3,
            "retention_pending_held": 0,
            "retention_unknown_time": 0,
            "store_deleted_held": 0,
        }
        assert sc.counts_of({"counts": {"retention_pending": True}})["retention_pending"] == 0

    def test_a_delta_replaces_the_counts_it_gives_and_keeps_the_others(self) -> None:
        """A recount of retention after a controls change leaves the store deletions a
        pass held as they were."""
        row = sc.apply_state_delta(
            None, "", SID, StateDelta(counts={"retention_pending": 3, "store_deleted_held": 4})
        )
        row = sc.apply_state_delta(row, SID, SID, StateDelta(counts={"retention_pending": 1}))
        assert sc.counts_of(row)["retention_pending"] == 1
        assert sc.counts_of(row)["store_deleted_held"] == 4
        row = sc.apply_state_delta(row, SID, SID, StateDelta(counts={"store_deleted_held": 0}))
        assert sc.counts_of(row)["store_deleted_held"] == 0

    def test_where_the_retention_leg_stopped_holds_for_its_controls_version(self) -> None:
        after = (NOW, "https://a/1")
        row = sc.apply_state_delta(
            None, "", SID, StateDelta(retention_after=sc.after_value(after, 7))
        )
        assert sc.retention_after_of(row, 7) == after
        assert sc.retention_after_of(row, 8) is None
        cleared = sc.apply_state_delta(row, SID, SID, StateDelta(retention_after={}))
        assert sc.retention_after_of(cleared, 7) is None

    def test_an_owed_purge_keeps_its_highest_revision_until_a_purge_covers_it(self) -> None:
        """Fails when a settled purge of an older revision drops a newer one still owed,
        when another writer's delta (a change id, the counts) loses the owed purges, or
        when an entry that does not read stays to make the source due at every pass."""
        a, b = "slack://T1/C1/1.0", "slack://T1/C1/2.0"
        row = sc.apply_state_delta(None, "", SID, StateDelta(owed_add={a: 2, b: 3}))
        row = sc.apply_state_delta(row, SID, SID, StateDelta(owed_add={a: 4, b: 1}))
        assert sc.purge_owed(row) == {a: 4, b: 3}
        row = sc.apply_state_delta(row, SID, SID, StateDelta(add_unsettled=("pc_1",)))
        row = sc.apply_state_delta(row, SID, SID, StateDelta(owed_drop={a: 2, b: 3}))
        assert sc.purge_owed(row) == {a: 4} and row["unsettled"] == ["pc_1"]
        row = sc.apply_state_delta(row, SID, SID, StateDelta(owed_drop={a: 4}))
        assert "purge_owed" not in row
        odd = {"purge_owed": {a: "2", b: True, "": 3, "slack://T1/C1/3.0": 0}}
        assert sc.purge_owed(odd) == {}
        assert "purge_owed" not in sc.apply_state_delta(odd, SID, SID, StateDelta())

    def test_one_id_is_no_sequence_of_ids(self) -> None:
        with pytest.raises(TypeError):
            StateDelta(add_unsettled="pc_1")  # type: ignore[arg-type]

    def test_a_cursor_delta_keeps_the_stored_cursors_it_does_not_name(self) -> None:
        stored = {"sweep_cursor": {"r_1": "a", "r_2": "b"}, "unsettled": ["pc_1"]}
        delta = StateDelta(cursor_set={"r_3": "c"}, cursor_drop=("r_1",))
        row = sc.apply_state_delta(stored, SID, SID, delta)
        assert row["sweep_cursor"] == {"r_2": "b", "r_3": "c"}
        assert row["unsettled"] == ["pc_1"]


class TestTimesAndBounds:
    def test_the_fleet_gate_names_the_migration_that_creates_the_tables(self) -> None:
        """Fails when a renumbered migration leaves the gate waiting on another file."""
        migrations = Path(__file__).resolve().parents[2] / "schemas" / "migrations"
        creates = re.compile(r"CREATE TABLE IF NOT EXISTS loom\.knowledge_source_controls\b")
        files = [f.name for f in sorted(migrations.glob("*.sql")) if creates.search(f.read_text())]
        assert files == [f"{sc.SOURCE_CONTROLS_MIGRATION:03d}_knowledge_source_controls.sql"]

    def test_each_retention_gate_names_its_file(self) -> None:
        """Fails when a renumbered migration leaves a kind's retention gate waiting on
        another file."""
        migrations = Path(__file__).resolve().parents[2] / "schemas" / "migrations"
        assert sc.RETENTION_GATES == {"github": sc.GITHUB_RETENTION_MIGRATION}
        named = f"{sc.GITHUB_RETENTION_MIGRATION:03d}_github_retention_gate.sql"
        assert (migrations / named).is_file()

    def test_the_window_gate_names_the_migration_that_adds_the_column(self) -> None:
        """Fails when a renumbered migration leaves the window's gate waiting on another
        file."""
        migrations = Path(__file__).resolve().parents[2] / "schemas" / "migrations"
        adds = re.compile(
            r"ALTER TABLE loom\.knowledge_source_controls\s+ADD COLUMN IF NOT EXISTS `backfill_days`"
        )
        files = [f.name for f in sorted(migrations.glob("*.sql")) if adds.search(f.read_text())]
        assert files == [f"{sc.SOURCE_BACKFILL_MIGRATION:03d}_source_controls_backfill.sql"]

    def test_one_instant_compares_equal_however_it_was_read(self) -> None:
        aware = datetime(2026, 11, 4, 11, 15, 0, 456789, tzinfo=UTC)
        naive = aware.replace(tzinfo=None)
        offset = aware.astimezone(timezone(timedelta(hours=2)))
        assert sc.utc_instant(aware) == sc.utc_instant(naive) == sc.utc_instant(offset)
        assert sc.utc_instant(naive).tzinfo is UTC
        assert sc.utc_instant(aware).microsecond == 456000  # a DateTime64(3) column's precision

    def test_each_stored_row_is_its_tables_columns(self) -> None:
        """FINAL serves a key's newest row whole: a column a builder leaves out lands its
        DEFAULT over the stored value. A kept item takes `recorded_at` and `version` from
        the DDL."""
        from server.knowledge.domain.sources import KnowledgeSource
        from server.knowledge.store import source_controls as store
        from tests.unit.schema_ddl import column_names

        src = KnowledgeSource(org="o", namespace="n", name="notes", kind="gdrive", source_id=SID)
        rows = {
            "knowledge_source_controls": store.controls_row(
                src, Controls(SID, 30, "all"), "all", actor="ana", version=1
            ),
            "knowledge_source_changes": store.change_row(
                src, sc.decode_change(_change()), version=1
            ),
            "knowledge_source_kept_items": store.kept_item_row(src, "item-1", NOW, "retention"),
        }
        filled = {"knowledge_source_kept_items": {"recorded_at", "version"}}
        for table, row in rows.items():
            schema = set(column_names(table, materialized=False)) - filled.get(table, set())
            assert set(row) == schema, (table, set(row) ^ schema)

    def test_a_change_row_read_back_naive_is_aware_and_compares_with_now(self) -> None:
        row = _change(deletes_at=datetime(2026, 12, 13, 14, 2))  # as a driver may answer
        change = sc.decode_change(row)
        assert change.deletes_at == datetime(2026, 12, 13, 14, 2, tzinfo=UTC)
        assert change.deletes_at > NOW

    def test_the_change_window_outlives_the_settle_age_by_a_day(self) -> None:
        from server.knowledge.app import source_governance

        assert sc.CHANGES_WINDOW >= source_governance.SETTLE_AFTER + timedelta(days=1)


@pytest.mark.parametrize(
    ("kind", "days", "gated"),
    [("github", 365, True), ("github", 0, False), ("gdrive", 30, False)],
)
def test_retention_on_a_gated_kind_waits_for_the_fleet(
    monkeypatch: pytest.MonkeyPatch, kind: str, days: int, gated: bool
) -> None:
    """Fails when retention on a `github` source is written while a replica that reads
    the row as unreadable still runs: that replica would block the source's turns."""
    import asyncio

    from server.auth import machines
    from server.core.errors import OverloadedError
    from server.knowledge.app import source_controls

    seen: list[int] = []
    behind = {sc.GITHUB_RETENTION_MIGRATION}

    async def fleet_at(ch: Any, migration: int) -> bool:
        seen.append(migration)
        return migration not in behind

    monkeypatch.setattr(machines, "fleet_at", fleet_at)
    monkeypatch.setattr("server.core.ch.get_client", lambda: None)
    controls = sc.SOURCE_CONTROLS_MIGRATION
    if gated:
        with pytest.raises(OverloadedError):
            asyncio.run(source_controls.require_controls_fleet(kind, days))
        assert seen == [controls, sc.GITHUB_RETENTION_MIGRATION]
        behind.clear()
        seen.clear()
    asyncio.run(source_controls.require_controls_fleet(kind, days))
    assert seen == ([controls, sc.GITHUB_RETENTION_MIGRATION] if gated else [controls])
