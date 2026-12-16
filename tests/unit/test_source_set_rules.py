"""knowledge.source.set_rules against in-memory stores: a dry run counts, samples and
hashes and writes nothing; a rule that deletes needs the source's name and a live hash,
then opens an hour's pending change (a `document` rule deletes at once, deferred under a
hold); a removal needs the name and brings back what the rule kept out; a cancel removes
the rule and deletes nothing; and a rule written between the plan and the lease refuses
the confirm."""

from __future__ import annotations

import asyncio
import json
from datetime import timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from server.auth import machines
from server.core import ch
from server.core.errors import (
    BadConfigError,
    NotFoundError,
    OverloadedError,
    PreconditionFailedError,
    RuleUncheckableError,
    ValidationError,
)
from server.knowledge.api.models_sources import KnowledgeSourceSetRulesInput
from server.knowledge.app import document_removals, source_controls, source_rules
from server.knowledge.app import source_set_rules as op
from server.knowledge.app import sources as source_ops
from server.knowledge.domain.legal_holds import HeldSet
from server.knowledge.domain.sources import KnowledgeSource
from server.memory.app import decision_lineage
from tests.unit.source_governance_fake import NOW, ORG, GovWorld

ADMIN = "human:ana@acme.com"
NAME = "board-calls"


@pytest.fixture
def w(monkeypatch: pytest.MonkeyPatch) -> GovWorld:
    world = GovWorld().install(monkeypatch)
    world.fleet = True  # type: ignore[attr-defined]
    world.addresses = {}  # type: ignore[attr-defined]  # value -> resolved address
    world.candidates_of = []  # type: ignore[attr-defined]
    world.scopes = {"meeting:read:list_past_participants:admin"}  # type: ignore[attr-defined]

    async def source_or_404(org: str, ns: str, name: str) -> KnowledgeSource:
        world._log("source", name)
        found = next((s for s in world.sources if (s.namespace, s.name) == (ns, name)), None)
        if found is None:
            raise NotFoundError("no source", reason="source_not_found")
        return found

    async def fleet_at(client: Any, migration: int) -> bool:
        return bool(world.fleet)  # type: ignore[attr-defined]

    async def removal_effects(org: str, ns: str, uris: list[str]) -> dict[str, tuple[int, int]]:
        world._log("removal effects")
        return {u: (1, 0) for u in uris}

    async def record_candidates(org: str, ns: str, uris: list[str], **kw: Any) -> None:
        world.candidates_of.append((kw["change_id"], list(uris)))  # type: ignore[attr-defined]

    async def addresses_in(org: str, ns: str, values: Any) -> dict[str, str | None]:
        world._log("document addresses")
        return {v: world.addresses.get(v, v if v in world.docs else None) for v in values}  # type: ignore[attr-defined]

    async def zoom_token(credential: str) -> Any:
        return SimpleNamespace(scopes=set(world.scopes))  # type: ignore[attr-defined]

    async def namespace_retention(org: str, ns: str) -> tuple[int, str]:
        return 0, ""

    for target, name, fn in [
        (source_ops, "_source_or_404", source_or_404),
        (source_ops, "document_addresses_in", addresses_in),
        (source_ops, "credential_of", lambda src, **_: "zoom-credential"),
        (machines, "fleet_at", fleet_at),
        (ch, "get_client", lambda: None),
        (decision_lineage, "removal_effects", removal_effects),
        (document_removals, "record_candidates", record_candidates),
        (source_rules, "zoom_token", zoom_token),
        (source_controls, "namespace_retention", namespace_retention),
        (source_controls, "writer_actor", lambda: ADMIN),
        (op, "writer_actor", lambda: ADMIN),
        (op, "utc_now", lambda: world.now),
    ]:
        monkeypatch.setattr(target, name, fn)
    return world


def call(**kw: Any) -> Any:
    body = KnowledgeSourceSetRulesInput(org=ORG, namespace="legal", name=NAME, **kw)
    return asyncio.run(op.handle_knowledge_source_set_rules(body))


def _title(text: str) -> dict[str, Any]:
    return {"kind": "title_contains", "value": {"text": text}}


def _drive(w: GovWorld) -> KnowledgeSource:
    src = w.source(NAME, kind="gdrive")
    for n, title in enumerate(["Salary review 2026", "Salary bands", "Roadmap"]):
        w.doc(src, f"https://drive/{n}", 3, item_type="other_document", title=title)
    return src


def _confirm(**kw: Any) -> Any:
    digest = call(dry_run=True, **kw).would_delete.preview_sha256
    return call(confirm=NAME, preview_sha256=digest, **kw)


def _written(w: GovWorld) -> int:
    return sum(s.startswith("insert") for s, _ in w.sent)


# ---- dry run ----


def test_a_dry_run_counts_samples_and_hashes_and_writes_nothing(w: GovWorld) -> None:
    _drive(w)
    out = call(add=[_title("salary")], dry_run=True)
    (preview,) = out.previews
    assert (preview.index, preview.kind, preview.matches) == (0, "title_contains", 2)
    assert [s.title for s in preview.sample] == ["Salary review 2026", "Salary bands"]
    assert preview.sample[0].matched_field == "title"
    assert preview.warnings == ["over_half"]  # 2 of 3 stored documents
    would = out.would_delete
    assert would.documents == 2 and len(would.preview_sha256) == 64
    assert would.decisions_deleted == 2 and not would.restorable
    assert not out.changed and _written(w) == 0 and w.rules == []


def test_a_preview_samples_at_most_twenty_matches(w: GovWorld) -> None:
    src = w.source(NAME, kind="gdrive")
    for n in range(21):
        w.doc(src, f"https://drive/{n:02}", 3, item_type="other_document", title=f"Salary {n}")
    (preview,) = call(add=[_title("salary")], dry_run=True).previews
    assert preview.matches == 21 and len(preview.sample) == 20


def test_a_speaker_name_rule_warns_that_it_matches_anyone_with_the_name(w: GovWorld) -> None:
    _drive(w)
    rule = {"kind": "participant", "value": {"speaker_name": "Ben"}}
    (preview,) = call(add=[rule], dry_run=True).previews
    assert "name_only" in preview.warnings and preview.matches == 0


def test_a_transcript_with_no_participant_data_is_unchecked(w: GovWorld) -> None:
    src = w.source(NAME, kind="gdrive")
    w.doc(src, "https://drive/t1", 3, title="Weekly sync transcript")
    rule = {"kind": "participant", "value": {"email": "ana@acme.com"}}
    out = call(add=[rule], dry_run=True)
    (preview,) = out.previews
    assert preview.matches == 0
    assert (preview.unchecked.count, preview.unchecked.reason) == (1, "no_participant_data")
    assert out.would_delete is None  # nothing to delete: no hash, no confirm


def test_a_recording_title_rule_matches_the_topic_of_the_turn_map_header(w: GovWorld) -> None:
    from server.knowledge.domain.source_rules import TurnHeader

    src = w.source(NAME)
    w.doc(
        src,
        "zoom://a",
        3,
        title="Meeting 123456789 2026-11-04 11:15 UTC",
        metadata={"topic": "Weekly 1:1"},
    )
    w.doc(src, "zoom://b", 3, title="Meeting 223456789 2026-11-04 11:15 UTC")
    w.headers["zoom://b"] = TurnHeader("Weekly 1:1", (), ())
    (preview,) = call(add=[_title("1:1")], dry_run=True).previews
    # Metadata's `topic` is never read; the header's is.
    assert preview.matches == 1 and preview.sample[0].matched_field == "topic"
    assert preview.unchecked.count == 1 and preview.unchecked.reason == "no_topic"


# ---- refusals ----


def test_a_slack_source_takes_no_rule_yet(w: GovWorld) -> None:
    w.source(NAME, kind="slack")
    with pytest.raises(BadConfigError) as e:
        call(add=[_title("salary")], dry_run=True)
    assert e.value.to_detail()["reason"] == "kind_not_ready"


def test_a_short_title_names_its_entry(w: GovWorld) -> None:
    _drive(w)
    with pytest.raises(BadConfigError) as e:
        call(add=[_title("salary"), _title("ab")], dry_run=True)
    detail = e.value.to_detail()
    assert (detail["reason"], detail["index"]) == ("title_short", 1)
    assert e.value.message.startswith("add[1]: ")


def test_the_hundred_and_first_rule_is_refused(w: GovWorld) -> None:
    src = _drive(w)
    for n in range(100):
        w.rule(src, "title_contains", {"text": f"topic {n:03}"})
    with pytest.raises(BadConfigError) as e:
        call(add=[_title("salary")], dry_run=True)
    assert e.value.to_detail()["reason"] == "rule_limit"


def test_a_zoom_participant_rule_needs_the_participants_scope(w: GovWorld) -> None:
    w.source(NAME)
    w.scopes = set()  # type: ignore[attr-defined]
    rule = {"kind": "participant", "value": {"email": "ana@acme.com"}}
    with pytest.raises(RuleUncheckableError) as e:
        call(add=[rule], dry_run=True)
    assert e.value.to_detail()["code"] == "RULE_UNCHECKABLE"
    assert e.value.to_detail()["missing_scope"] in e.value.message


def test_an_unknown_rule_id_is_not_found(w: GovWorld) -> None:
    _drive(w)
    with pytest.raises(NotFoundError) as e:
        call(remove=["r_9"], dry_run=True)
    assert e.value.to_detail()["reason"] == "rule_not_found"


def test_a_write_waits_for_every_replica_to_read_rules(w: GovWorld) -> None:
    _drive(w)
    w.fleet = False  # type: ignore[attr-defined]
    with pytest.raises(OverloadedError) as e:
        call(add=[_title("roadmap")])
    assert e.value.to_detail().get("retry_after_s") == 30
    assert call(add=[_title("roadmap")], dry_run=True).previews[0].matches == 1


# ---- confirm ----


def test_a_deleting_rule_without_its_name_answers_the_counts(w: GovWorld) -> None:
    _drive(w)
    with pytest.raises(ValidationError) as e:
        call(add=[_title("salary")])
    assert e.value.extra["code"] == "CONFIRM_REQUIRED"
    assert e.value.extra["would_delete"]["documents"] == 2
    with pytest.raises(PreconditionFailedError) as stale:
        call(add=[_title("salary")], confirm=NAME)  # the name, but no hash
    assert stale.value.extra["reason"] == "preview_stale"
    assert w.rules == [] and _written(w) == 0


def test_a_confirmed_rule_is_saved_and_its_matches_wait_an_hour(w: GovWorld) -> None:
    _drive(w)
    out = _confirm(add=[_title("salary")])
    assert out.changed and [p.rule_id for p in out.previews] == ["r_1"]
    (change,) = out.pending_changes
    assert (change.id, change.documents) == ("pc_1", 2)
    assert change.deletes_at == NOW + timedelta(hours=1)
    assert w.candidates_of == [("pc_1", ["https://drive/0", "https://drive/1"])]  # type: ignore[attr-defined]
    assert [r.rule_id for r in out.rules] == ["r_1"] and out.rules[0].pending_change == "pc_1"
    assert w.removed() == []  # nothing deleted before the hour


def test_a_rule_with_no_match_saves_without_a_confirm(w: GovWorld) -> None:
    _drive(w)
    out = call(add=[_title("budget")])
    assert out.changed and out.pending_changes == [] and out.previews[0].rule_id == "r_1"
    again = call(add=[_title("Budget")])  # the same rule: nothing written
    assert not again.changed and again.previews[0].rule_id == "r_1"


def test_a_hash_from_before_a_new_match_is_stale(w: GovWorld) -> None:
    src = _drive(w)
    digest = call(add=[_title("salary")], dry_run=True).would_delete.preview_sha256
    w.doc(src, "https://drive/9", 1, item_type="other_document", title="Salary memo")
    with pytest.raises(PreconditionFailedError) as e:
        call(add=[_title("salary")], confirm=NAME, preview_sha256=digest)
    assert e.value.extra["would_delete"]["documents"] == 3 and w.rules == []


def test_a_rule_written_between_the_plan_and_the_lease_refuses_the_confirm(w: GovWorld) -> None:
    src = _drive(w)
    digest = call(add=[_title("salary")], dry_run=True).would_delete.preview_sha256

    def after_plan() -> None:  # the second read, the one under the lease, sees a new rule
        w.before["read rules"] = lambda: w.rule(src, "title_contains", {"text": "roadmap"})

    w.before["read rules"] = after_plan
    with pytest.raises(PreconditionFailedError) as e:
        call(add=[_title("salary")], confirm=NAME, preview_sha256=digest)
    assert e.value.extra["reason"] == "preview_stale"
    assert [r["rule_id"] for r in w.rules] == ["r_1"]  # only the concurrent writer's
    assert w.count("insert changes") == 0


def test_a_document_rule_deletes_at_once_and_opens_no_change(w: GovWorld) -> None:
    _drive(w)
    w.addresses["https://drive.google.com/file/d/2/view"] = "https://drive/2"  # type: ignore[attr-defined]
    doc = {"kind": "document", "value": {"address": "https://drive.google.com/file/d/2/view"}}
    dry = call(add=[doc], dry_run=True)
    assert dry.would_delete.documents == 1 and w.count("stored items") == 0
    out = call(add=[doc], confirm=NAME, preview_sha256=dry.would_delete.preview_sha256)
    assert out.pending_changes == [] and out.would_delete.documents == 1
    (removal,) = w.removals
    assert (removal["uris"], removal["cause"], removal["rule_id"]) == (
        ["https://drive/2"],
        "rule",
        "r_1",
    )
    assert out.rules[0].value == {"address": "https://drive/2"}  # the address, not the link
    assert w.detail(w.sources[0])["swept_rules"] == ["r_1"]


def test_a_held_document_is_saved_and_its_deletion_waits_for_the_hold(w: GovWorld) -> None:
    _drive(w)
    w.held["legal"] = HeldSet({}, {"https://drive/2": (7,)})
    doc = {"kind": "document", "value": {"address": "https://drive/2"}}
    dry = call(add=[doc], dry_run=True)
    assert (dry.would_delete.documents, dry.would_delete.documents_on_hold) == (0, 1)
    out = call(add=[doc], confirm=NAME, preview_sha256=dry.would_delete.preview_sha256)
    assert out.changed and w.deferred == {"https://drive/2"}
    assert w.live(w.sources[0]) == ["https://drive/0", "https://drive/1", "https://drive/2"]


def test_an_address_no_stored_document_has_is_refused_before_any_lease(w: GovWorld) -> None:
    _drive(w)
    doc = {"kind": "document", "value": {"address": "https://drive.google.com/file/d/X/view"}}
    with pytest.raises(BadConfigError) as e:
        call(add=[_title("salary"), doc], dry_run=True)
    assert (e.value.to_detail()["reason"], e.value.to_detail()["index"]) == ("unknown_document", 1)


def test_a_transcript_document_rule_offers_its_meeting_series(w: GovWorld) -> None:
    src = w.source(NAME)
    w.doc(src, "zoom://a", 3, metadata={"source_meeting_id": "84512345678"})
    w.doc(src, "zoom://b", 3, title="Meeting 84512345679 2026-11-04 11:15 UTC")
    for address, meeting in (("zoom://a", "84512345678"), ("zoom://b", "84512345679")):
        doc = {"kind": "document", "value": {"address": address}}
        assert call(add=[doc], dry_run=True).previews[0].meeting_id == meeting


# ---- removal ----


def test_removing_a_rule_needs_the_name_and_brings_back_what_it_kept_out(w: GovWorld) -> None:
    src = _drive(w)
    rule_id = w.rule(src, "title_contains", {"text": "salary"})
    kept = {f"f{n}": "2026-12-01T00:00:00Z" for n in range(3)}
    w.sync[(ORG, "legal", NAME)] = {"kept_out": {rule_id: kept}}
    with pytest.raises(ValidationError) as e:
        call(remove=[rule_id])
    assert e.value.extra["code"] == "CONFIRM_REQUIRED" and _written(w) == 0
    dry = call(remove=[rule_id], dry_run=True)
    assert (dry.returns_now, dry.returns_now_exact) == (3, True)
    out = call(remove=[rule_id], confirm=NAME)
    assert out.rules == [] and out.removed == "The rule \"Title contains 'salary'\" is removed."
    assert w.rules[-1]["state"] == "removed" and w.rules[-1]["value"] == "{}"
    assert w.sync[(ORG, "legal", NAME)].get("full") is True  # what it kept out comes back


def test_returns_now_is_a_lower_bound_when_the_rules_ids_were_cut(w: GovWorld) -> None:
    src = _drive(w)
    rule_id = w.rule(src, "title_contains", {"text": "salary"})
    kept = {f"f{n}": "2026-12-01T00:00:00Z" for n in range(500)}
    w.sync[(ORG, "legal", NAME)] = {"kept_out": {rule_id: kept}, "kept_cut": [rule_id]}
    dry = call(remove=[rule_id], dry_run=True)
    assert (dry.returns_now, dry.returns_now_exact) == (500, False)


def test_an_unreadable_rule_is_removed_only_when_named_with_the_name(w: GovWorld) -> None:
    src = _drive(w)
    w.rule(src, "title_contains", {"text": "salary"})
    w.rules[-1]["kind"] = "future_kind"  # a kind this build does not read
    w.sync[(ORG, "legal", NAME)] = {"blocked": ["exclusion_rules_unreadable"]}
    out = call(add=[_title("budget")])
    assert out.rules[0].kind == "unreadable"
    assert w.sync[(ORG, "legal", NAME)]["blocked"] == ["exclusion_rules_unreadable"]
    out = call(remove=["r_1"], confirm=NAME)
    assert [r.rule_id for r in out.rules] == ["r_2"]
    assert (
        "blocked" not in w.sync[(ORG, "legal", NAME)] or not w.sync[(ORG, "legal", NAME)]["blocked"]
    )
    assert "add it again" in out.removed


# ---- cancel ----


def test_a_cancel_removes_the_rule_and_deletes_nothing(w: GovWorld) -> None:
    src = _drive(w)
    w.change(src, "pc_1", due_in=timedelta(minutes=50))  # a retention change, pending
    out = _confirm(add=[_title("salary")])
    (change,) = out.pending_changes
    assert change.id == "pc_2"
    cancelled = call(cancel_pending="pc_2")
    assert cancelled.rules == [] and w.change_state("pc_2") == "cancelled"
    assert w.change_state("pc_1") == "pending" and w.removed() == []
    assert "pc_2" in w.cancelled
    with pytest.raises(ValidationError) as e:
        call(cancel_pending="pc_1")
    assert e.value.to_detail()["reason"] == "retention_change"
    assert "knowledge.source.set_retention" in e.value.message
    with pytest.raises(NotFoundError) as missing:
        call(cancel_pending="pc_99")
    assert missing.value.to_detail()["reason"] == "change_not_found"


# ---- audit ----


def test_the_audit_subject_names_ids_kinds_and_counts_only(w: GovWorld) -> None:
    _drive(w)
    body = KnowledgeSourceSetRulesInput(
        org=ORG, namespace="legal", name=NAME, add=[_title("salary")], dry_run=True
    )
    dry = asyncio.run(op.handle_knowledge_source_set_rules(body))
    subject = op.set_rules_audit_subject(body, dry.model_dump(mode="json"))
    assert (subject["action"], subject["dry_run"], subject["matches"]) == ("preview", True, 2)
    assert subject["added"] == [{"index": 0, "rule_id": "", "kind": "title_contains"}]
    assert "salary" not in json.dumps(subject)
    confirm = body.model_copy(
        update={
            "dry_run": False,
            "confirm": NAME,
            "preview_sha256": dry.would_delete.preview_sha256,
        }
    )
    out = asyncio.run(op.handle_knowledge_source_set_rules(confirm))
    subject = op.set_rules_audit_subject(confirm, out.model_dump(mode="json"))
    assert (subject["action"], subject["dry_run"], subject["change_ids"]) == (
        "add",
        False,
        ["pc_1"],
    )
    assert subject["added"][0]["rule_id"] == "r_1"
