"""The sync gate a served source's turn opens before it lists: an item past the source's
retention is kept out before any fetch, a Drive export recognized once is skipped while
its time is unchanged, an unreadable retention, hold or speaker suppression state blocks
the turn before any listing, and the ids kept out stay within their bounds."""

from __future__ import annotations

import dataclasses
import json
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from server.erasure.app import speaker_entries
from server.knowledge.app import source_gate
from server.knowledge.app.source_gate import PER_REASON, TOTAL, Blocked, Gate, _iso
from server.knowledge.domain.discussion import ItemMeta
from server.knowledge.domain.legal_holds import HeldSet, HoldsUnreadable
from server.knowledge.domain.source_controls import Controls, ControlsUnreadable
from server.knowledge.domain.source_rules import Rule, RuleSet, RulesUnreadable, parse_rule
from server.knowledge.domain.sources import MIRRORED_ACCESS, KnowledgeSource

NOW = datetime(2026, 12, 13, 13, 0, tzinfo=UTC)
SID = "11111111-2222-4333-8444-555555555555"


def _src(kind: str = "recording") -> KnowledgeSource:
    return KnowledgeSource(
        org="acme", namespace="legal", name="board-calls", kind=kind, source_id=SID
    )


def _gate(kind: str = "recording", days: int = 30, scope: str = "all", **over: Any) -> Gate:
    fields: dict[str, Any] = {"kept_before": {}, "known": {}, **over}
    return Gate(_src(kind), Controls(SID, days, scope), HeldSet({}, {}), NOW, **fields)


@pytest.fixture(autouse=True)
def readable_rules(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The source's rule rows and their version, as the store answers them; `fail` makes
    both reads raise. Each read is logged in `sent`."""
    world: dict[str, Any] = {"rules": [], "version": 0, "fail": False, "sent": []}

    async def rules_version(src: KnowledgeSource) -> int:
        world["sent"].append("version")
        if world["fail"]:
            raise RulesUnreadable("down")
        return int(world["version"])

    async def rules_of(src: KnowledgeSource) -> RuleSet:
        world["sent"].append("rules")
        if world["fail"]:
            raise RulesUnreadable("down")
        return RuleSet(tuple(world["rules"]), kind=src.kind)

    monkeypatch.setattr(source_gate.source_rules, "rules_version", rules_version)
    monkeypatch.setattr(source_gate.source_rules, "rules_of", rules_of)
    return world


def _rule(rule_id: str, kind: str, value: dict[str, str], source_kind: str = "recording") -> Rule:
    rule_kind, stored, keys = parse_rule(source_kind, kind, value, "")
    return Rule(rule_id, rule_kind, stored, keys, "", "", NOW)


def _ruled(kind: str, *rules: Rule, **over: Any) -> Gate:
    return _gate(kind, days=0, rules=RuleSet(rules, kind=kind), **over)


def _meta(item_id: str, days_old: float | None, item_type: str = "meeting_transcript") -> ItemMeta:
    at = None if days_old is None else NOW - timedelta(days=days_old)
    return ItemMeta(
        item_id=item_id, address=f"https://x/{item_id}", item_type=item_type, item_time=at, title=""
    )


class TestCheck:
    def test_a_recording_past_retention_is_kept_out_and_a_younger_one_fetched(self) -> None:
        gate = _gate()
        assert gate.check(_meta("old", 31)) == "retention"
        assert gate.check(_meta("young", 29)) == ""
        assert gate.check(_meta("undated", None)) == ""
        assert _gate(days=0).check(_meta("old", 31)) == ""

    def test_a_drive_file_is_judged_by_its_scope(self) -> None:
        discussions = _gate("gdrive", scope="discussions")
        # A PDF under `discussions` is fetched; a Google Doc's type is known only later.
        assert discussions.check(_meta("pdf", 31, "other_document")) == ""
        assert discussions.check(_meta("doc", 31, "")) == ""
        assert _gate("gdrive", scope="all").check(_meta("pdf", 31, "other_document")) == "retention"

    def test_a_recognized_export_is_skipped_while_its_time_is_unchanged(self) -> None:
        at = NOW - timedelta(days=40)
        # A kept row's time comes back naive from the column; the listing's is aware.
        gate = _gate(
            "gdrive", scope="discussions", known={"doc": (at.replace(tzinfo=None), "retention")}
        )
        gate.known = {"doc": (at, "retention")}
        same = ItemMeta(
            item_id="doc", address="https://x/doc", item_type="", item_time=at, title=""
        )
        assert gate.check(same) == "retention"
        moved = ItemMeta(
            item_id="doc",
            address="https://x/doc",
            item_type="",
            item_time=at + timedelta(milliseconds=1),
            title="",
        )
        assert gate.check(moved) == ""

    def test_remember_records_a_kept_item_once_and_keeps_it_out(self) -> None:
        gate = _gate("gdrive", scope="discussions")
        meta = _meta("doc", 40, "meeting_transcript")
        gate.remember("retention", meta)
        assert len(gate.known_new) == 1 and gate.known_new[0]["item_id"] == "doc"
        assert gate.check(
            ItemMeta(item_id="doc", address="", item_type="", item_time=meta.item_time, title="")
        )
        assert list(gate.kept_now["retention"]) == ["doc"]


class TestKindState:
    def test_ids_past_the_per_reason_bound_name_the_reason_cut(self) -> None:
        gate = _gate()
        for n in range(PER_REASON + 1):
            gate.kept("retention", _meta(f"i{n}", 40))
        state = gate.kind_state(whole=True)
        assert len(state["kept_out"]["retention"]) == PER_REASON
        assert state["kept_cut"] == ["retention"]

    def test_a_whole_listing_drops_ids_no_longer_listed_and_clears_the_cut(self) -> None:
        stored = {"retention": {"gone": "2026-01-01T00:00:00Z", "kept": "2026-01-02T00:00:00Z"}}
        gate = _gate(kept_before=stored, cut_before=("retention",))
        gate.kept("retention", _meta("kept", 40))
        whole = gate.kind_state(whole=True)
        assert list(whole["kept_out"]["retention"]) == ["kept"] and whole["kept_cut"] == []
        part = gate.kind_state(whole=False)
        assert set(part["kept_out"]["retention"]) == {"gone", "kept"}
        assert part["kept_cut"] == ["retention"]

    def test_rule_keys_are_written_only_when_there_is_something_to_keep_or_clear(self) -> None:
        assert set(_gate().kind_state(whole=True)) == {"kept_out", "kept_cut"}
        title = _rule("r_1", "title_contains", {"text": "salary"})
        gate = _ruled("recording", title, stale_before={"zoom://gone": "r_9"})
        state = gate.kind_state(whole=True)
        # r_9 is no longer a rule: its stale entry is cleared, not kept.
        assert state["rule_stale"] == {} and state["kept_unchecked"] == {}

    def test_a_reason_no_longer_in_force_is_dropped(self) -> None:
        gate = _gate(days=0, kept_before={"retention": {"a": ""}})
        assert gate.kind_state(whole=False) == {"kept_out": {}, "kept_cut": []}

    def test_the_total_bound_holds(self) -> None:
        assert TOTAL >= PER_REASON


class TestRules:
    def test_an_occurrence_rule_keeps_out_that_instance_only(self) -> None:
        rule = _rule(
            "r_3",
            "occurrence",
            {"meeting_id": "84512345678", "date": "2026-12-20", "timezone": "America/Los_Angeles"},
        )
        gate = _ruled("recording", rule)
        starts = datetime(2026, 12, 21, 2, 0, tzinfo=UTC)  # 18:00 in Los Angeles
        meta = ItemMeta(
            item_id="u1",
            address="https://x/u1",
            item_type="meeting_transcript",
            item_time=starts,
            title="",
            meeting_id="84512345678",
            starts_at=starts,
        )
        assert gate.check(meta) == "r_3"
        next_day = datetime(2026, 12, 22, 2, 0, tzinfo=UTC)
        other = dataclasses.replace(meta, item_id="u2", starts_at=next_day)
        assert gate.check(other) == ""

    @pytest.mark.parametrize("kind", ["gdrive", "notion", "linear"])
    def test_a_title_rule_keeps_out_a_listed_document(self, kind: str) -> None:
        gate = _ruled(kind, _rule("r_1", "title_contains", {"text": "[privileged]"}, kind))
        meta = ItemMeta(
            item_id="d1",
            address="https://x/d1",
            item_type="other_document",
            item_time=NOW,
            title="Board prep [privileged]",
        )
        assert gate.check(meta) == "r_1"
        gate.kept("r_1", meta)
        assert gate.kind_state(whole=True)["kept_out"]["r_1"] == {"d1": _iso(NOW)}

    def test_a_recording_title_rule_reads_the_topic_alone(self) -> None:
        gate = _ruled("recording", _rule("r_1", "title_contains", {"text": "1:1"}))
        listed = ItemMeta(
            item_id="u1",
            address="https://x/u1",
            item_type="meeting_transcript",
            item_time=NOW,
            title="Meeting 123456789 2026-11-04 11:15 UTC",
        )
        # The listing has no topic: nothing counted until describe answers.
        assert gate.check(listed, final=False) == "" and gate.unchecked_now == {}
        assert gate.check(dataclasses.replace(listed, topic="Board sync")) == ""
        assert gate.check(dataclasses.replace(listed, topic="Weekly 1:1")) == "r_1"
        no_topic = dataclasses.replace(listed, item_id="u2")
        assert gate.check(no_topic) == "" and gate.unchecked_now == {"r_1": 1}

    def test_an_item_without_participant_data_is_written_and_counted_once(self) -> None:
        gate = _ruled("recording", _rule("r_2", "participant", {"email": "ana@acme.com"}))
        meta = ItemMeta(
            item_id="u1",
            address="https://x/u1",
            item_type="meeting_transcript",
            item_time=NOW,
            title="",
            topic="Board sync",
            participants_known=False,
        )
        assert gate.check(meta) == "" and gate.check(meta) == ""
        assert gate.unchecked_now == {"r_2": 1}
        assert gate.kind_state(whole=True)["kept_unchecked"] == {"r_2": 1}

    def test_a_stale_copy_is_recorded_for_governance(self) -> None:
        gate = _ruled("gdrive", _rule("r_1", "title_contains", {"text": "salary"}, "gdrive"))
        meta = _meta("d1", 1, "other_document")
        gate.kept("r_1", meta, prior={"source_uri": "https://x/d1-old", "source_revision": "1"})
        assert gate.kind_state(whole=True)["rule_stale"] == {"https://x/d1-old": "r_1"}

    @pytest.mark.asyncio
    async def test_recheck_reads_the_rules_only_when_their_version_moved(
        self, readable_rules: dict[str, Any]
    ) -> None:
        gate = _ruled("gdrive", rules_version=4)
        meta = ItemMeta(
            item_id="d1",
            address="https://x/d1",
            item_type="other_document",
            item_time=NOW,
            title="Salary review",
        )
        readable_rules["version"] = 4
        assert await gate.recheck(meta) == "" and readable_rules["sent"] == ["version"]
        readable_rules["rules"] = [_rule("r_1", "title_contains", {"text": "salary"}, "gdrive")]
        readable_rules["version"] = 5
        assert await gate.recheck(meta) == "r_1"
        assert readable_rules["sent"] == ["version", "version", "rules"]
        readable_rules["fail"] = True
        with pytest.raises(RulesUnreadable):
            await gate.recheck(meta)


class TestMeta:
    def test_listing_meta_by_kind(self) -> None:
        f = {"id": "f1", "name": "Weekly", "modifiedTime": "2026-11-04T11:15:00Z"}
        rec = source_gate.meta_of(_src("recording"), f, "https://x/f1")
        assert (rec.item_type, rec.title, rec.item_time) == (
            "meeting_transcript",
            "Weekly",
            datetime(2026, 11, 4, 11, 15, tzinfo=UTC),
        )
        doc = source_gate.meta_of(
            _src("gdrive"), {**f, "mimeType": "application/vnd.google-apps.document"}, "u"
        )
        assert doc.item_type == ""
        assert source_gate.meta_of(_src("notion"), {"id": "p"}, "u").title == ""
        assert source_gate.meta_of(_src("notion"), {"id": "p"}, "u").item_type == "other_document"


class TestOpen:
    @pytest.mark.asyncio
    async def test_unreadable_retention_and_holds_block_with_both_reasons(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async def unreadable_controls(src: KnowledgeSource) -> Controls:
            raise ControlsUnreadable("no")

        async def unreadable_holds(org: str, ns: str) -> HeldSet:
            raise HoldsUnreadable("no")

        monkeypatch.setattr(source_gate.source_controls, "controls_for_turn", unreadable_controls)
        monkeypatch.setattr(source_gate.legal_holds, "held_set", unreadable_holds)
        with pytest.raises(Blocked) as e:
            await source_gate.open_gate(_src(), {})
        assert e.value.found == ("retention_unreadable", "holds_unreadable")
        assert e.value.reason == "retention_unreadable"

    @pytest.mark.asyncio
    async def test_unreadable_rules_block_the_turn(
        self, monkeypatch: pytest.MonkeyPatch, readable_rules: dict[str, Any]
    ) -> None:
        async def controls(src: KnowledgeSource) -> Controls:
            return Controls(SID, 0, "all")

        async def holds(org: str, ns: str) -> HeldSet:
            return HeldSet({}, {})

        monkeypatch.setattr(source_gate.source_controls, "controls_for_turn", controls)
        monkeypatch.setattr(source_gate.legal_holds, "held_set", holds)
        readable_rules["fail"] = True
        with pytest.raises(Blocked) as e:
            await source_gate.open_gate(_src(), {})
        assert e.value.found == ("exclusion_rules_unreadable",)
        assert "exclusion_rules_unreadable" in e.value.checked

    @pytest.mark.asyncio
    async def test_unreadable_speaker_suppressions_block_the_turn(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A turn that cannot read the erased people of its namespace writes nothing: it
        would store their turns again."""

        async def controls(src: KnowledgeSource) -> Controls:
            return Controls(SID, 0, "all")

        async def holds(org: str, ns: str) -> HeldSet:
            return HeldSet({}, {})

        async def unreadable(org: str, ns: str) -> Any:
            raise RuntimeError("store down")

        monkeypatch.setattr(source_gate.source_controls, "controls_for_turn", controls)
        monkeypatch.setattr(source_gate.legal_holds, "held_set", holds)
        monkeypatch.setattr(speaker_entries, "active_entries", unreadable)
        with pytest.raises(Blocked) as e:
            await source_gate.open_gate(_src(), {})
        assert e.value.found == ("suppression_unreadable",)
        assert e.value.reason == "suppression_unreadable"
        assert "suppression_unreadable" in e.value.checked

    @pytest.mark.asyncio
    async def test_an_open_gate_carries_the_namespaces_suppressor(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async def controls(src: KnowledgeSource) -> Controls:
            return Controls(SID, 0, "all")

        async def holds(org: str, ns: str) -> HeldSet:
            return HeldSet({}, {})

        monkeypatch.setattr(source_gate.source_controls, "controls_for_turn", controls)
        monkeypatch.setattr(source_gate.legal_holds, "held_set", holds)
        gate = await source_gate.open_gate(_src(), {"state_value": "s", "detail": "{}"})
        assert gate.suppressor is not None and gate.suppressor.entries == ()
        assert "suppression_unreadable" in gate.checked

    @pytest.mark.asyncio
    async def test_a_mirrored_sources_gate_reads_the_held_set_of_its_mirror(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A mirrored source's documents live in its mirror, whose held set keeps the
        namespace's source targets and none of its document or repository targets."""
        read: list[str] = []

        async def controls(src: KnowledgeSource) -> Controls:
            return Controls(SID, 0, "all")

        async def holds(org: str, ns: str) -> HeldSet:
            read.append(ns)
            return HeldSet({}, {})

        monkeypatch.setattr(source_gate.source_controls, "controls_for_turn", controls)
        monkeypatch.setattr(source_gate.legal_holds, "held_set", holds)
        mirror = "acl-" + "c3" * 12
        mirrored = dataclasses.replace(_src(), access=MIRRORED_ACCESS, mirror=mirror)
        await source_gate.open_gate(mirrored, {"state_value": "s", "detail": "{}"})
        await source_gate.open_gate(_src(), {"state_value": "s", "detail": "{}"})
        assert read == [mirror, "legal"]

    @pytest.mark.asyncio
    async def test_a_recording_title_rule_reads_kept_items_of_the_last_listing_window(
        self, monkeypatch: pytest.MonkeyPatch, readable_rules: dict[str, Any]
    ) -> None:
        since: list[Any] = []

        async def controls(src: KnowledgeSource) -> Controls:
            return Controls(SID, 0, "all")

        async def holds(org: str, ns: str) -> HeldSet:
            return HeldSet({}, {})

        async def kept(org: str, ns: str, name: str, source_id: str, **kw: Any) -> dict[str, Any]:
            since.append(kw.get("since"))
            return {}

        monkeypatch.setattr(source_gate.source_controls, "controls_for_turn", controls)
        monkeypatch.setattr(source_gate.legal_holds, "held_set", holds)
        monkeypatch.setattr(source_gate.store, "read_kept_items", kept)
        monkeypatch.setattr(source_gate, "utc_now", lambda: NOW)
        await source_gate.open_gate(_src(), {"state_value": "s", "detail": "{}"})
        assert since == []  # no rule: nothing read
        readable_rules["rules"] = [_rule("r_1", "title_contains", {"text": "1:1"})]
        gate = await source_gate.open_gate(_src(), {"state_value": "s", "detail": "{}"})
        assert since == [NOW - timedelta(days=30)] and gate.rules is not None

    @pytest.mark.asyncio
    async def test_kept_items_are_read_only_for_a_drive_full_listing_under_discussions(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        reads: list[str] = []

        async def controls(src: KnowledgeSource) -> Controls:
            return Controls(SID, 30, "discussions")

        async def holds(org: str, ns: str) -> HeldSet:
            return HeldSet({}, {})

        async def kept(org: str, ns: str, name: str, source_id: str, **_: Any) -> dict[str, Any]:
            reads.append(name)
            return {}

        monkeypatch.setattr(source_gate.source_controls, "controls_for_turn", controls)
        monkeypatch.setattr(source_gate.legal_holds, "held_set", holds)
        monkeypatch.setattr(source_gate.store, "read_kept_items", kept)
        full = {"state_value": "", "detail": json.dumps({})}
        await source_gate.open_gate(_src("gdrive"), full)
        assert reads == ["board-calls"]
        await source_gate.open_gate(_src("recording"), full)
        assert reads == ["board-calls"]

    @pytest.mark.asyncio
    async def test_a_failed_kept_items_read_is_no_block(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async def controls(src: KnowledgeSource) -> Controls:
            return Controls(SID, 30, "discussions")

        async def holds(org: str, ns: str) -> HeldSet:
            return HeldSet({}, {})

        async def broken(*a: Any) -> dict[str, Any]:
            raise RuntimeError("store down")

        monkeypatch.setattr(source_gate.source_controls, "controls_for_turn", controls)
        monkeypatch.setattr(source_gate.legal_holds, "held_set", holds)
        monkeypatch.setattr(source_gate.store, "read_kept_items", broken)
        gate = await source_gate.open_gate(_src("gdrive"), {"state_value": "", "detail": "{}"})
        assert gate.known == {}
