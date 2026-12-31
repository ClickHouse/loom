"""The release evaluators of a deferred removal. Cause `retention`: a record is removed
while the source's retention still says so on the document's head, cancelled once it
does not, and kept while the controls or the head cannot be read. Cause `store_deleted`
of a recording source: removed while the source follows the store, for a check an
applied `store_check` change confirmed, or when the head is gone; cancelled otherwise. The release leg finds
it by the source's kind without importing governance at load time."""

from __future__ import annotations

import ast
import dataclasses
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from server.core import ch
from server.knowledge.app import document_state, hold_release, source_controls, source_governance
from server.knowledge.app.document_state import HeadFacts
from server.knowledge.domain.removals import Removal
from server.knowledge.domain.source_controls import Controls, ControlsUnreadable
from server.knowledge.domain.sources import KnowledgeSource

NOW = datetime(2026, 12, 13, 13, 0, tzinfo=UTC)
SID = "11111111-2222-4333-8444-555555555555"
URI = "https://zoom.us/rec/1"
ROOT = Path(__file__).resolve().parents[2]


def _src(kind: str = "recording", **over: Any) -> KnowledgeSource:
    return KnowledgeSource(
        org="acme", namespace="legal", name="board-calls", kind=kind, source_id=SID, **over
    )


def _removal() -> Removal:
    return Removal(
        removal_id="r1",
        kind="privacy",
        cause="retention",
        state="deferred",
        source_name="board-calls",
        item_type="meeting_transcript",
        item_time=NOW - timedelta(days=31),
        hold_ids=(3,),
        pass_id="p1",
        source_uri=URI,
    )


def _head(
    days_old: float = 31,
    *,
    deleted: bool = False,
    tags: tuple[str, ...] = ("source:board-calls",),
    item_type: str = "meeting_transcript",
) -> HeadFacts:
    at = (NOW - timedelta(days=days_old)).isoformat()
    md = {"source_modified_at": at, "source_item_type": item_type}
    return HeadFacts(1, deleted, None, "-", "d1", 1, md, tags)


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    state: dict[str, Any] = {"controls": Controls(SID, 30, "all"), "head": _head()}

    async def controls_of(src: KnowledgeSource) -> Controls:
        c = state["controls"]
        if isinstance(c, Exception):
            raise c
        return c

    async def head_facts(org: str, namespace: str, keys: Any) -> dict[str, HeadFacts]:
        h = state["head"]
        if isinstance(h, Exception):
            raise h
        return {} if h is None else {URI: h}

    monkeypatch.setattr(source_controls, "controls_of", controls_of)
    monkeypatch.setattr(document_state, "head_facts", head_facts)
    monkeypatch.setattr(source_governance, "utc_now", lambda: NOW)
    return state


async def _verdict(src: KnowledgeSource | None) -> str:
    return (await source_governance.retention_verdicts(src, [_removal()]))["r1"]


async def test_no_source_or_an_inactive_one_cancels(world: dict[str, Any]) -> None:
    assert await _verdict(None) == "cancel"
    assert await _verdict(_src(active=False)) == "cancel"


async def test_unreadable_controls_keep_the_record(world: dict[str, Any]) -> None:
    world["controls"] = ControlsUnreadable("bad row")
    assert await _verdict(_src()) == "keep"


async def test_no_retention_cancels(world: dict[str, Any]) -> None:
    world["controls"] = Controls(SID, 0, "all")
    assert await _verdict(_src()) == "cancel"


async def test_a_deleted_head_is_removed(world: dict[str, Any]) -> None:
    world["head"] = _head(deleted=True)
    assert await _verdict(_src()) == "remove"


async def test_an_untagged_head_cancels(world: dict[str, Any]) -> None:
    world["head"] = _head(tags=("source:other",))
    assert await _verdict(_src()) == "cancel"


async def test_a_head_past_retention_in_scope_is_removed(world: dict[str, Any]) -> None:
    assert await _verdict(_src()) == "remove"


async def test_a_head_whose_time_moved_inside_retention_cancels(world: dict[str, Any]) -> None:
    world["head"] = _head(days_old=2)
    assert await _verdict(_src()) == "cancel"


async def test_a_drive_file_out_of_the_discussions_scope_cancels(world: dict[str, Any]) -> None:
    world["controls"] = Controls(SID, 30, "discussions")
    world["head"] = _head(item_type="other_document")
    assert await _verdict(_src("gdrive")) == "cancel"


async def test_an_assigned_sources_released_record_is_judged_and_a_mirrored_one_cancels(
    world: dict[str, Any],
) -> None:
    """Fails when a copy a worker reported gone past retention, deferred by a hold, is not
    removed once the hold ends, or a mirrored source's record, which takes no retention,
    is."""
    worker = {"credential_mode": "worker", "worker_subject": "sa:fleet:scout"}
    world["head"] = _head(item_type="other_document")
    assert await _verdict(_src("mcp", **worker)) == "remove"
    assert await _verdict(_src("mcp", access="mirrored", **worker)) == "cancel"


async def test_a_failed_head_read_keeps_the_record(world: dict[str, Any]) -> None:
    world["head"] = RuntimeError("down")
    assert await _verdict(_src()) == "keep"


def test_the_release_leg_finds_the_retention_evaluator_by_kind() -> None:
    assert "server.knowledge.app.source_governance" in hold_release.EVALUATOR_MODULES
    hold_release.load_evaluators()
    found = hold_release.evaluator_for(_src(), "retention")
    assert found is source_governance.retention_verdicts


# ---- ("recording", "store_deleted") ----


def _store_removal(change_id: str = "sc_1") -> Removal:
    return Removal(
        removal_id="r1",
        kind="privacy",
        cause="store_deleted",
        state="deferred",
        source_name="board-calls",
        item_type="meeting_transcript",
        item_time=NOW - timedelta(days=90),
        hold_ids=(3,),
        pass_id="p1",
        source_uri=URI,
        change_id=change_id,
    )


def _applied_check_row(check_id: str, source_id: str = SID) -> dict[str, Any]:
    from server.knowledge.domain.source_controls import Change, by_type_of
    from server.knowledge.store.source_controls import change_row

    change = Change(
        change_id="pc_7",
        source_id=source_id,
        cause="store_check",
        rule_id="",
        state="applied",
        deletes_at=NOW - timedelta(days=1),
        documents=1,
        by_type=by_type_of(["meeting_transcript"]),
        previous={"follow_store": False},
        next={"follow_store": True, "check_id": check_id},
        confirmed_by="human:ana@acme.com",
        created_at=NOW - timedelta(days=1, hours=1),
        changed_at=NOW - timedelta(days=1),
    )
    return change_row(_src(), change, version=1)


@pytest.fixture
def store_world(world: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    from server.knowledge.store import source_controls as store_controls

    world["controls"] = Controls(SID, 0, "all")
    world["changes"] = []

    async def read_changes(org: str, ns: str, names: Any, **kw: Any) -> list[dict[str, Any]]:
        assert kw["states"] == ("applied",)
        found = world["changes"]
        if isinstance(found, Exception):
            raise found
        return list(found)

    monkeypatch.setattr(store_controls, "read_changes", read_changes)
    return world


async def _store_verdict(src: KnowledgeSource | None, change_id: str = "sc_1") -> str:
    out = await source_governance.store_deleted_verdicts(src, [_store_removal(change_id)])
    return out["r1"]


async def test_a_store_deletion_is_removed_while_the_source_follows(
    store_world: dict[str, Any],
) -> None:
    store_world["controls"] = Controls(SID, 0, "all", follow_store=True)
    assert await _store_verdict(_src()) == "remove"


async def test_a_store_deletion_a_confirmed_check_found_is_removed(
    store_world: dict[str, Any],
) -> None:
    store_world["changes"] = [_applied_check_row("sc_1")]
    assert await _store_verdict(_src()) == "remove"
    assert await _store_verdict(_src(), "sc_other") == "cancel"
    store_world["changes"] = [_applied_check_row("sc_1", source_id="0" * 8 + SID[8:])]
    assert await _store_verdict(_src()) == "cancel"  # another registration's change


async def test_a_store_deletion_whose_head_is_gone_is_removed(
    store_world: dict[str, Any],
) -> None:
    store_world["head"] = None
    assert await _store_verdict(_src(), "sc_other") == "remove"


async def test_a_store_deletion_waits_while_the_state_does_not_read(
    store_world: dict[str, Any],
) -> None:
    store_world["controls"] = ControlsUnreadable("bad row")
    assert await _store_verdict(_src()) == "keep"
    store_world["controls"] = Controls(SID, 0, "all")
    store_world["changes"] = RuntimeError("down")
    assert await _store_verdict(_src()) == "keep"


async def test_a_store_deletion_of_a_gone_source_cancels(store_world: dict[str, Any]) -> None:
    assert await _store_verdict(None) == "cancel"
    assert await _store_verdict(_src(active=False)) == "cancel"


def test_the_release_leg_finds_the_store_evaluator_for_recording_sources_only() -> None:
    hold_release.load_evaluators()
    found = hold_release.evaluator_for(_src(), "store_deleted")
    assert found is source_governance.store_deleted_verdicts
    assert hold_release.evaluator_for(_src("gdrive"), "store_deleted") is None


def _module_imports(path: Path) -> set[str]:
    names: set[str] = set()
    for node in ast.parse(path.read_text()).body:
        if isinstance(node, ast.Import):
            names |= {a.name for a in node.names}
        elif isinstance(node, ast.ImportFrom) and node.module:
            names |= {f"{node.module}.{a.name}" for a in node.names} | {node.module}
    return names


def test_hold_release_does_not_import_governance_at_load() -> None:
    names = _module_imports(ROOT / "server/knowledge/app/hold_release.py")
    assert not any("source_governance" in n for n in names)


# ---- cause `rule` ----


def _rule_removal(rule_id: str = "r_14") -> Removal:
    return dataclasses.replace(_removal(), cause="rule", rule_id=rule_id)


@pytest.fixture
def ruled(monkeypatch: pytest.MonkeyPatch, world: dict[str, Any]) -> dict[str, Any]:
    from server.knowledge.app import source_rules
    from server.knowledge.domain.source_rules import Rule, RuleSet, RulesUnreadable, parse_rule

    kind, value, keys = parse_rule("recording", "title_contains", {"text": "salary"}, "")
    world["rules"] = RuleSet((Rule("r_14", kind, value, keys, "", "", NOW),))

    async def rules_of(src: KnowledgeSource) -> RuleSet:
        r = world["rules"]
        if r is None:
            raise RulesUnreadable("down")
        return r

    monkeypatch.setattr(source_rules, "rules_of", rules_of)
    return world


async def _rule_verdict(src: KnowledgeSource | None, rule_id: str = "r_14") -> str:
    return (await source_governance.rule_verdicts(src, [_rule_removal(rule_id)]))["r1"]


async def test_a_rule_still_active_removes_its_deferred_record(ruled: dict[str, Any]) -> None:
    assert await _rule_verdict(_src()) == "remove"


async def test_a_removed_rule_cancels_its_deferred_record(ruled: dict[str, Any]) -> None:
    assert await _rule_verdict(_src(), "r_9") == "cancel"


async def test_a_failed_copies_read_keeps_a_record_whose_rule_is_gone(
    ruled: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.knowledge.store import source_governance as gov_store

    async def down(*_: Any, **__: Any) -> dict[str, Any]:
        raise RuntimeError("down")

    monkeypatch.setattr(gov_store, "stored_copies", down)
    assert await _rule_verdict(_src(), "r_9") == "keep"


async def test_unreadable_rules_keep_the_record(ruled: dict[str, Any]) -> None:
    ruled["rules"] = None
    assert await _rule_verdict(_src()) == "keep"


async def test_an_inactive_source_cancels_a_rule_record(ruled: dict[str, Any]) -> None:
    assert await _rule_verdict(None) == "cancel"


async def test_a_deleted_head_marks_a_rule_record_removed(ruled: dict[str, Any]) -> None:
    ruled["head"] = _head(deleted=True)
    assert await _rule_verdict(_src()) == "remove"


def test_the_release_leg_finds_the_rule_evaluator() -> None:
    hold_release.load_evaluators()
    assert hold_release.evaluator_for(_src(), "rule") is source_governance.rule_verdicts


# ---- cause rolling_expired


ATTESTED = {"at": "2026-11-01T00:00:00+00:00", "sha256": "0" * 64}


def _drive_head(days_old: float | None, *, deleted: bool = False, tag: str = "drive") -> HeadFacts:
    md = {} if days_old is None else {"derived_at": (NOW - timedelta(days=days_old)).isoformat()}
    return HeadFacts(1, deleted, None, "-", "d1", 1, md, (f"source:{tag}",))


async def _rolling_verdict(
    monkeypatch: pytest.MonkeyPatch, src: KnowledgeSource | None, head: Any
) -> str:
    from server.knowledge.app import rolling_release

    async def head_facts(org: str, namespace: str, keys: Any) -> dict[str, HeadFacts]:
        return {} if head is None else {URI: head}

    monkeypatch.setattr(document_state, "head_facts", head_facts)
    monkeypatch.setattr(rolling_release, "utc_now", lambda: NOW)
    removal = dataclasses.replace(_removal(), cause="rolling_expired", source_name="drive")
    return (await rolling_release.rolling_expired(src, [removal]))["r1"]


def _drive(**over: Any) -> KnowledgeSource:
    return dataclasses.replace(_src("gdrive"), name="drive", **over)


@pytest.mark.parametrize(
    ("src", "head", "verdict"),
    [
        # A source gone, removed or no longer rolling derives nothing again.
        (None, _drive_head(27), "remove"),
        # A record in a mirror resolves to no source: removed even where a mirror turn
        # derived the copy again since, which its next listing fetches again.
        (None, _drive_head(1), "remove"),
        (_drive(active=False), _drive_head(1), "remove"),
        (_src("notion"), _drive_head(1), "remove"),
        # Attested with no window: the source keeps its copies.
        (_drive(kind_options={"terms_attestation": ATTESTED}), None, "cancel"),
        (_drive(), None, "remove"),
        (_drive(), _drive_head(30, deleted=True), "remove"),
        (_drive(), _drive_head(1, tag="other"), "cancel"),
        # Derived again within its age since the hold kept it, or still past it.
        (_drive(), _drive_head(1), "cancel"),
        (_drive(), _drive_head(27), "remove"),
        (_drive(kind_options={"rolling_days": 7}), _drive_head(6), "remove"),
        # A copy from before the source began rolling names no derivation.
        (_drive(), _drive_head(None), "remove"),
    ],
)
async def test_a_released_rolling_record_goes_while_its_copy_is_past_its_age(
    monkeypatch: pytest.MonkeyPatch, src: KnowledgeSource | None, head: Any, verdict: str
) -> None:
    assert await _rolling_verdict(monkeypatch, src, head) == verdict


WEEK = {"storage": "bounded", "bounded_days": 7}  # an expire age of 6 days


@pytest.mark.parametrize(
    ("terms", "head", "verdict"),
    [
        # Written again by the worker within its window while the hold stood.
        (WEEK, _drive_head(1, tag="threads"), "cancel"),
        (WEEK, _drive_head(6.5, tag="threads"), "remove"),
        (WEEK, _drive_head(1, tag="other"), "cancel"),
        # Terms that bound no copy since: the source keeps its copies.
        ({"storage": "allowed"}, _drive_head(27, tag="threads"), "cancel"),
        # Terms unread: no verdict, so the release leg keeps the records (`_judge`).
        (RuntimeError("cards unread"), _drive_head(27, tag="threads"), None),
    ],
)
async def test_a_released_worker_fed_record_follows_the_window_its_terms_set(
    monkeypatch: pytest.MonkeyPatch, terms: Any, head: HeadFacts, verdict: str | None
) -> None:
    """Fails when a held copy of a source a worker feeds, whose kind is no rolling one, is
    removed on release though the worker wrote it again within the window its terms in
    force set, or though those terms bound its copies no more, when unread terms answer a
    verdict rather than raise, or when those terms are read from a replica that may lag
    behind the card's write."""
    from server.knowledge.app import source_windows
    from tests.unit.test_rolling_sweep import _fed

    async def read_cards(org: str, keys: Any, **_: Any) -> dict[Any, Any]:
        assert ch.sequential_reads_active()
        if isinstance(terms, Exception):
            raise terms
        return {tuple(k): {"terms_override": json.dumps(terms)} for k in keys}

    async def read_states_across(keys: Any, **_: Any) -> dict[Any, Any]:
        assert ch.sequential_reads_active()
        return {}

    monkeypatch.setattr(source_windows.catalog_store, "read_cards", read_cards)
    monkeypatch.setattr(source_windows.store, "read_states_across", read_states_across)
    if verdict is None:
        with pytest.raises(RuntimeError, match="cards unread"):
            await _rolling_verdict(monkeypatch, _fed(), head)
        return
    assert await _rolling_verdict(monkeypatch, _fed(), head) == verdict


def test_the_release_leg_finds_the_rolling_evaluator_for_any_source() -> None:
    from server.knowledge.app import rolling_release

    assert "server.knowledge.app.rolling_release" in hold_release.EVALUATOR_MODULES
    hold_release.load_evaluators()
    # A record in a mirror has no source of its namespace: the evaluator still answers.
    assert hold_release.evaluator_for(None, "rolling_expired") is rolling_release.rolling_expired
    assert (
        hold_release.evaluator_for(_drive(), "rolling_expired") is rolling_release.rolling_expired
    )


CREATED = NOW - timedelta(days=60)
WRITTEN = NOW - timedelta(days=2)  # when the purge recorded the held copy


async def _revoked_verdict(
    monkeypatch: pytest.MonkeyPatch, src: KnowledgeSource | None, detail: Any
) -> str:
    """The Drive evaluator's verdict on a held copy its revocation purge recorded, the
    source's sync state reading `detail`."""
    import json

    from server.knowledge.app import rolling_release
    from server.knowledge.store import sources as sources_store

    async def read_states(org: str, ns: str, names: Any) -> dict[str, dict[str, str]]:
        return {n: {"state_value": "", "detail": json.dumps(detail)} for n in names}

    monkeypatch.setattr(sources_store, "read_states", read_states)
    removal = dataclasses.replace(
        _removal(), cause="credential_revoked", source_name="drive", changed_at=WRITTEN
    )
    return (await rolling_release.drive_revoked(src, [removal]))["r1"]


def _ok(at: datetime, **more: Any) -> dict[str, Any]:
    return {"last_ok_at": at.isoformat(), **more}


@pytest.mark.parametrize(
    ("src", "detail", "verdict"),
    [
        # Removed or stopped: the terms' duty to delete outlives the row; with no row,
        # judged as every kind's.
        (None, _ok(NOW), "remove"),
        (_drive(active=False, created_at=CREATED), _ok(NOW), "remove"),
        # Its token passes again and a turn ended ok since: its copies are its own.
        (_drive(created_at=CREATED), _ok(NOW - timedelta(hours=1)), "cancel"),
        # Still refused, though an earlier turn ended ok.
        (_drive(created_at=CREATED), _ok(NOW, revoked_since=WRITTEN.isoformat()), "remove"),
        # No turn ended ok since the record.
        (_drive(created_at=CREATED), _ok(WRITTEN - timedelta(hours=1)), "remove"),
        (_drive(created_at=CREATED), {}, "remove"),
        # A later registration of the name: the copies were another's.
        (_drive(created_at=NOW - timedelta(days=1)), _ok(NOW), "remove"),
        # A connected source runs no token clock: judged as every kind's, never active
        # again once its account stopped.
        (_drive(created_at=CREATED, credential_mode="connected"), _ok(NOW), "remove"),
    ],
)
async def test_a_released_revoked_drive_copy_goes_unless_its_token_passes_again(
    monkeypatch: pytest.MonkeyPatch, src: KnowledgeSource | None, detail: Any, verdict: str
) -> None:
    assert await _revoked_verdict(monkeypatch, src, detail) == verdict


@pytest.mark.parametrize("cause", ["rolling_expired", "credential_revoked"])
async def test_an_unread_head_or_sync_state_keeps_the_records_and_notes_the_failure(
    monkeypatch: pytest.MonkeyPatch, cause: str
) -> None:
    """Fails when a rolling evaluator answers for a read it could not make, which hides
    the failure from the pass's note that brings the next pass sooner, or when the release
    leg does not keep the records it could not judge."""
    from server.knowledge.store import sources as sources_store
    from server.workers import pass_context

    async def down(*args: Any, **kw: Any) -> Any:
        raise RuntimeError("down")

    # Loaded before the reads are patched, so no module it first imports binds a double.
    hold_release.load_evaluators()
    noted: list[str] = []
    monkeypatch.setattr(document_state, "head_facts", down)
    monkeypatch.setattr(sources_store, "read_states", down)
    monkeypatch.setattr(pass_context, "note_failure", lambda e, what="": noted.append(what))
    removal = dataclasses.replace(_removal(), cause=cause, source_name="drive", changed_at=WRITTEN)
    judged = await hold_release._judge(
        _drive(created_at=CREATED), cause, [removal], hold_release.LegResult()
    )
    assert judged == {"keep": [removal]} and noted == [f"release evaluator {cause}"]


def test_the_release_leg_finds_the_drive_revoked_evaluator_and_removes_a_removed_source_s() -> None:
    from server.knowledge.app import revocation_purge, rolling_release

    hold_release.load_evaluators()
    found = hold_release.evaluator_for(_drive(), "credential_revoked")
    assert found is rolling_release.drive_revoked
    assert (
        hold_release.evaluator_for(None, "credential_revoked") is revocation_purge.revoked_verdicts
    )
    # A removed source's copies go on release, whatever its kind.
    assert hold_release.evaluator_for(_drive(), "source_removed") is hold_release._remove_all
