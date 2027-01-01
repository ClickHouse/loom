"""knowledge.source.worker_assign switching a held source between `namespace` and
`mirrored`: which way the plan goes, what a call that leaves `access` out keeps, the
fleet gate, the retirement each side queues and when, the `preview_sha256` a widening is
confirmed with, who a preview says reads the copies and loses reach, the decisions it
says move or retire and a narrowing splits, the moves a stored widening runs, and the
split a stored narrowing runs under its switch's change."""

from __future__ import annotations

import asyncio
import dataclasses
import json
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

import pydantic
import pytest

from server.auth import sharing
from server.core import request_work
from server.core.errors import LoomServerError
from server.identity.app import collection_readers, direct_roles
from server.knowledge.api.models_sources import (
    AFFECTED_DECISIONS_MAX,
    DecisionSwitchPreview,
    KnowledgeSourceWorkerAssignPreviewInput,
)
from server.knowledge.app import assigned_sources as assigned
from server.knowledge.app import mirrors, source_controls
from server.knowledge.app import sources as source_ops

# The function itself: the `world` fixture replaces the module's.
from server.knowledge.app.source_controls import (
    cancel_pending_retention as real_cancel_pending_retention,
)
from server.knowledge.app.source_narrowing import SPLIT_OWED
from server.knowledge.domain import source_controls as controls_domain
from server.knowledge.domain import sources as domain
from server.knowledge.domain.assigned_source import (
    decode_assigned_source,
    with_audience_admission,
    with_reads_as,
)
from server.knowledge.domain.audience_admission import Binding, Enrolment
from server.knowledge.domain.source_controls import ControlsUnreadable
from server.knowledge.domain.sources import KnowledgeSource
from server.knowledge.store import catalog as catalog_store
from server.knowledge.store import source_controls as controls_store
from server.knowledge.store.source_retirements import ACCESS_CHANGED
from server.memory.app import decision_moves, decision_narrowing
from server.observability import degradations
from server.operations.base import Role
from tests.unit.test_assigned_source import HOME, HOST, _as, _assign, _body, _Registry
from tests.unit.test_assigned_source import registry as registry  # the fixture

MIRROR = "acl-0123456789abcdef01234567"


@dataclass
class _World:
    """The namespace's live grants, those of the collections above it (`above`, nearest
    first) and the caller's role on each, the people they admit (`readers`), the decisions
    mined from the source's copies that people stand behind (`frozen`) and that nobody
    reviewed (`unreviewed`), the places their dry run read (`counted`), each widening's
    moves with whether the source's copies were in transit (`widened`) and the keys it
    leaves (`left`), whether the request may read a mirror (`marked`), each
    `decisions_left` noted, its mirror ('' for none), each full turn asked for and the
    state changes written with it (`asked_with`), each source whose pending retention
    change was cancelled, the stale copies
    `count_stale_lists` answers per source, and how many times the lineage's grants were
    read."""

    grants: list[tuple[str, str]] = field(
        default_factory=lambda: [("alice", "reader"), (HOST, "admin")]
    )
    above: dict[str, list[tuple[str, str]]] = field(default_factory=dict)
    roles: dict[str, Any] = field(default_factory=dict)
    readers: int = 2
    frozen: int = 0
    unreviewed: int = 0
    counted: list[tuple[str, str]] = field(default_factory=list)
    widened: list[tuple[str, str, str, str, bool]] = field(default_factory=list)
    grant_reads: int = 0
    left: dict[str, str] = field(default_factory=dict)
    marked: bool = True
    noted: list[tuple[str, str]] = field(default_factory=list)
    mirror: str = ""
    full: list[KnowledgeSource] = field(default_factory=list)
    asked_with: list[dict[str, str] | None] = field(default_factory=list)
    retention_cancelled: list[KnowledgeSource] = field(default_factory=list)
    stale: int = 0
    cutoffs: list[datetime] = field(default_factory=list)
    # The kept decisions a narrowing splits, each narrowing's call (collection, source
    # name, source id, change), and the decisions it leaves.
    affected: list[decision_narrowing.Affected] = field(default_factory=list)
    narrowed: list[tuple[str, str, str, str]] = field(default_factory=list)
    left: dict[str, str] = field(default_factory=dict)


KEPT = decision_narrowing.Affected("decision:storage", "storage retries", ("r1",), ("r2",), ())


@pytest.fixture
def world(registry: _Registry, monkeypatch: pytest.MonkeyPatch) -> _World:
    state = _World()

    async def grants(org: str, namespace: str) -> list[tuple[str, str]]:
        return sorted(state.grants if namespace == HOME else state.above[namespace])

    async def lineage(org: str, namespace: str) -> list[str]:
        return [namespace, *state.above]

    async def roles(auth: Any, org: str, namespaces: list[str]) -> dict[str, Any]:
        return {ns: state.roles.get(ns) for ns in namespaces}

    async def readers(org: str, namespace: str) -> collection_readers.Readers:
        return collection_readers.Readers(frozenset(), others=state.readers)

    async def grants_on(org: str, places: list[str]) -> list[collection_readers.Grant]:
        state.grant_reads += 1
        return [(ns, s, 10) for ns in places for s, _ in (await grants(org, ns))]

    async def readers_in(
        org: str, namespaces: list[str], *, grants_read: Any = None
    ) -> dict[str, collection_readers.Readers]:
        assert grants_read is not None  # the preview's one read of the lineage's grants
        return {ns: await readers(org, ns) for ns in namespaces}

    async def dry_run(
        org: str, namespace: str, source_name: str, *, source_id: str = ""
    ) -> decision_moves.MoveCounts:
        state.counted.append((namespace, source_id))
        return decision_moves.MoveCounts(move=state.frozen, retire=state.unreviewed)

    async def widen(
        org: str,
        *,
        mirror: str,
        collection: str,
        source_name: str,
        source_id: str,
        in_transit: bool,
    ) -> decision_moves.Widened:
        state.widened.append((mirror, collection, source_name, source_id, in_transit))
        return decision_moves.Widened(left=dict(state.left))

    def partial(op: str, reason: str, *_: Any) -> None:
        if reason == "decisions_left":
            state.noted.append((op, reason))

    async def full(src: KnowledgeSource, *, changes: dict[str, str] | None = None) -> None:
        state.full.append(src)
        state.asked_with.append(changes)

    async def live_mirror(org: str, namespace: str) -> str:
        return state.mirror

    async def cancel_pending_retention(src: KnowledgeSource) -> None:
        state.retention_cancelled.append(src)

    async def count_stale_lists(
        org: str, mirror: str, cutoffs: dict[str, datetime], **_: Any
    ) -> dict[str, int]:
        state.cutoffs.extend(cutoffs.values())
        return dict.fromkeys(cutoffs, state.stale)

    monkeypatch.setattr(direct_roles, "namespace_grants", grants)
    monkeypatch.setattr(collection_readers, "lineage", lineage)
    monkeypatch.setattr(collection_readers, "readers", readers)
    monkeypatch.setattr(collection_readers, "grants_on", grants_on)
    monkeypatch.setattr(collection_readers, "readers_in", readers_in)
    monkeypatch.setattr(sharing, "roles", roles)
    monkeypatch.setattr(decision_moves, "dry_run", dry_run)
    monkeypatch.setattr(decision_moves, "widen", widen)
    monkeypatch.setattr(request_work, "mark_mirrored", lambda: state.marked)
    monkeypatch.setattr(assigned.degradations, "partial", partial)
    monkeypatch.setattr(source_ops, "request_full_turn", full)
    monkeypatch.setattr(mirrors, "live_mirror", live_mirror)
    monkeypatch.setattr(source_controls, "cancel_pending_retention", cancel_pending_retention)
    monkeypatch.setattr(registry, "count_stale_lists", count_stale_lists, raising=False)

    async def preview(
        org: str, collection: str, source_name: str
    ) -> tuple[decision_moves.MoveCounts, list[decision_narrowing.Affected]]:
        return await dry_run(org, collection, source_name), list(state.affected)

    async def narrow(org: str, **kw: Any) -> decision_narrowing.Narrowed:
        state.narrowed.append(
            (kw["collection"], kw["source_name"], kw["source_id"], kw["change_id"])
        )
        return decision_narrowing.Narrowed(left=dict(state.left))

    monkeypatch.setattr(decision_narrowing, "preview", preview)
    monkeypatch.setattr(decision_narrowing, "narrow", narrow)
    return state


def _preview(**changes: Any) -> Any:
    """The preview of the assignment, on a request that may be marked as reading a mirror."""

    async def call() -> Any:
        request_work.begin()
        body = KnowledgeSourceWorkerAssignPreviewInput(**_body(**changes).model_dump())
        with _as(HOST):
            return await assigned.handle_knowledge_source_worker_assign_preview(body)

    return asyncio.run(call())


def _refused(**changes: Any) -> dict[str, Any]:
    with pytest.raises(LoomServerError) as refused:
        _assign(**changes)
    return {"status": refused.value.status_code, **refused.value.to_detail()}


def _mirrored(registry: _Registry, world: _World) -> KnowledgeSource:
    """A source assigned as mirrored whose copies live in the namespace's mirror."""
    world.mirror = MIRROR
    _assign(access="mirrored", permission_lag_bound_s=7200)
    registry.put(registry.rows["notes"].source_id, "page-1", "page-2")
    return registry.rows["notes"]


def test_a_narrowing_switches_at_once_and_retires_the_namespace_copies(
    registry: _Registry, world: _World
) -> None:
    """Fails when a namespace source sent `access: mirrored` is refused, is written
    without the retirement of its namespace copies queued under the namespace, asks for
    no full turn or one whose state write does not mark the split of its kept decisions
    owed under the entry's time, keeps a pending retention change it no longer takes, or
    is answered without `switch: narrow`."""
    _assign()
    held = registry.rows["notes"]
    registry.put(held.source_id, "page-1", "page-2")
    preview = _preview(access="mirrored")
    assert (preview.switch, preview.copies, preview.preview_sha256) == ("narrow", 2, "")
    out = _assign(access="mirrored")
    assert (out.changed, out.switch) == (True, "narrow")
    row = registry.rows["notes"]
    assert (row.access, row.source_id) == (domain.MIRRORED_ACCESS, held.source_id)
    entry = registry.queue[held.source_id]
    assert (entry.home, entry.reason) == (HOME, ACCESS_CHANGED)
    assert [src.source_id for src in world.full] == [held.source_id]
    assert world.asked_with == [{SPLIT_OWED: entry.queued_at}]
    assert world.retention_cancelled == [held]
    assert world.widened == []


def test_a_widening_needs_the_hash_of_its_preview(registry: _Registry, world: _World) -> None:
    """Fails when a mirrored source is widened without the preview's hash or with one a
    later grant changed, when the refusals write anything, when a confirm with the
    current hash does not switch it and queue the retirement of its mirror copies, or
    marks a split owed, or when the decisions mined from those copies are not moved after
    it, and only then."""
    held = _mirrored(registry, world)
    written = len(registry.written)
    refusal = _refused(access="namespace")
    assert (refusal["status"], refusal["code"], refusal["reason"]) == (
        409,
        "PRECONDITION_FAILED",
        "preview_required",
    )
    preview = _preview(access="namespace")
    assert (preview.switch, preview.copies, preview.readers) == ("widen", 2, 2)
    assert len(preview.preview_sha256) == 64
    world.grants.append(("bob", "reader"))
    refusal = _refused(access="namespace", preview_sha256=preview.preview_sha256)
    assert (refusal["code"], refusal["reason"]) == ("PRECONDITION_FAILED", "preview_changed")
    assert len(registry.written) == written and registry.queue == {}
    assert world.widened == []
    again = _preview(access="namespace")
    assert again.preview_sha256 != preview.preview_sha256
    out = _assign(access="namespace", preview_sha256=again.preview_sha256)
    assert (out.changed, out.switch) == (True, "widen")
    assert registry.rows["notes"].access == domain.NAMESPACE_ACCESS
    entry = registry.queue[held.source_id]
    assert (entry.home, entry.reason) == (MIRROR, ACCESS_CHANGED)
    assert world.asked_with == [None]
    assert world.retention_cancelled == []
    assert world.widened == [(MIRROR, HOME, "notes", held.source_id, True)]


def test_an_assignment_after_a_widening_moves_the_decisions_it_left(
    registry: _Registry, world: _World
) -> None:
    """Fails when a widening that leaves decisions in the mirror is not noted
    `decisions_left`, when a later assignment of the collection-wide source does not move
    them again, or when moves run for a namespace with no mirror or on a request that may
    not read one."""
    held = _mirrored(registry, world)
    world.left = {"decision:k1": "busy"}
    preview = _preview(access="namespace")
    _assign(access="namespace", preview_sha256=preview.preview_sha256)
    # By the source's id, which the switch keeps: the mirror's documents are its own by it.
    assert world.widened == [(MIRROR, HOME, "notes", held.source_id, True)]
    assert world.noted == [("knowledge.source.worker_assign", "decisions_left")]
    world.left = {}
    _assign()
    assert world.widened == [(MIRROR, HOME, "notes", held.source_id, True)] * 2
    assert len(world.noted) == 1
    world.marked = False
    _assign()
    world.marked, world.mirror = True, ""
    _assign()
    assert len(world.widened) == 2


def test_the_copies_are_in_transit_until_the_switch_has_sent_them(
    registry: _Registry, world: _World
) -> None:
    """Fails when a widening is told the source's copies have arrived in the namespace
    while the retirement of its mirror copies is queued, or while the full listing the
    switch asked for has not completed: a decision a person stands behind whose mirror
    copy went before its namespace copy came would be taken for one whose items left and
    named nowhere; or when it is told they are in transit once that listing completed."""
    held = _mirrored(registry, world)
    preview = _preview(access="namespace")
    _assign(access="namespace", preview_sha256=preview.preview_sha256)
    assert registry.queue[held.source_id].home == MIRROR
    registry.queue.clear()
    asked = {"requested_at": "2026-12-01T10:00:00+00:00", "full": True}
    for detail in (
        {**asked, "last_full_at": "2026-12-01T09:00:00+00:00"},
        # A full listing that ended short leaves none recorded.
        {"last_full_at": ""},
        {"last_full_at": "2026-12-01T11:00:00+00:00"},
    ):
        registry.states["notes"] = {"state_value": "", "detail": json.dumps(detail)}
        _assign()
    assert [w[4] for w in world.widened] == [True, True, True, False]


def test_a_widening_whose_mirror_cannot_be_read_for_its_moves_still_answers(
    registry: _Registry, world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a mirror read that fails once a widening is stored escapes as an error
    for a switch that was made, or is not noted `decisions_left` for the next assignment
    to move them."""
    held = _mirrored(registry, world)
    preview = _preview(access="namespace")
    read, written = mirrors.live_mirror, len(registry.written)

    async def unread(org: str, namespace: str) -> str:
        if len(registry.written) > written:  # once the switch is stored
            raise RuntimeError("the store did not answer")
        return await read(org, namespace)

    monkeypatch.setattr(mirrors, "live_mirror", unread)
    out = _assign(access="namespace", preview_sha256=preview.preview_sha256)
    assert (out.switch, out.changed) == ("widen", True)
    assert registry.queue[held.source_id].home == MIRROR
    assert world.widened == []
    assert world.noted == [("knowledge.source.worker_assign", "decisions_left")]


def test_a_widening_whose_switch_meets_unreadable_controls_queues_nothing(
    registry: _Registry, world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a confirmed widening that also sends `mine_decisions`, over controls
    this build cannot read, is refused after the retirement of the mirror's copies was
    queued or the full turn asked for: the refusal says that nothing was written."""
    held = _mirrored(registry, world)
    confirmed = _preview(access="namespace").preview_sha256
    written = len(registry.written)

    async def unreadable(src: KnowledgeSource) -> Any:
        raise ControlsUnreadable("a later build's value")

    monkeypatch.setattr(source_controls, "stored_controls", unreadable)
    refusal = _refused(access="namespace", mine_decisions=True, preview_sha256=confirmed)
    assert (refusal["status"], refusal["reason"]) == (409, "retention_unreadable")
    assert registry.rows["notes"] == held and registry.queue == {}
    assert len(registry.written) == written and world.full == []


def test_a_widening_reads_the_controls_of_its_switch_once_before_it_queues_the_retirement(
    registry: _Registry, world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a confirmed widening that also sends `mine_decisions` reads its source's
    controls again for the write, after the retirement of the mirror's copies is queued:
    a read that answers once and fails after then refuses the call with the retirement
    queued and the full turn asked for."""
    held = _mirrored(registry, world)
    confirmed = _preview(access="namespace").preview_sha256
    queued: list[bool] = []  # at each read of the controls: whether a retirement is queued
    written: list[controls_domain.Controls] = []

    async def once(src: KnowledgeSource) -> controls_domain.StoredControls:
        queued.append(bool(registry.queue))
        if len(queued) > 1:
            raise controls_domain.ControlsReadFailed("store down")
        return controls_domain.StoredControls(controls_domain.defaults(src.kind, src.source_id), "")

    async def write(src: KnowledgeSource, controls: controls_domain.Controls, **_: Any) -> None:
        written.append(controls)

    monkeypatch.setattr(source_controls, "stored_controls", once)
    monkeypatch.setattr(source_controls, "write_controls", write)
    out = _assign(access="namespace", mine_decisions=True, preview_sha256=confirmed)
    assert queued == [False]
    assert (out.changed, out.switch) == (True, "widen")
    assert held.source_id in registry.queue and len(world.full) == 1
    assert [json.loads(c.mining_json)["mine_decisions"] for c in written] == [True]


def test_a_narrowing_reads_the_controls_of_its_switch_before_it_queues_the_retirement(
    registry: _Registry, world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a narrowing that also sends `mine_decisions` reads its source's controls
    row for the switch after the retirement of the namespace copies is queued, or again
    for the write. The one read after the retirement is the cancel of a pending retention
    change, which the source takes no more; the switch stored is merged over the first."""
    _assign()
    held = registry.rows["notes"]
    queued: list[bool] = []  # at each read of the controls row: whether a retirement is queued
    inserted: list[dict[str, Any]] = []

    async def read_controls(org: str, namespace: str, names: Any, **_: Any) -> dict[str, Any]:
        queued.append(bool(registry.queue))
        return {}

    async def read_changes(org: str, namespace: str, names: Any, **_: Any) -> list[Any]:
        return []

    async def next_version(org: str, namespace: str, name: str = "", **_: Any) -> int:
        return 1

    async def insert_controls(rows: Any, **_: Any) -> None:
        inserted.extend(rows)

    monkeypatch.setattr(controls_store, "read_controls", read_controls)
    monkeypatch.setattr(controls_store, "read_changes", read_changes)
    monkeypatch.setattr(controls_store, "controls_next_version", next_version)
    monkeypatch.setattr(controls_store, "insert_controls", insert_controls)
    monkeypatch.setattr(source_controls, "cancel_pending_retention", real_cancel_pending_retention)
    out = _assign(access="mirrored", mine_decisions=True)
    assert queued == [False, True]
    assert (out.changed, out.switch) == (True, "narrow")
    assert held.source_id in registry.queue and len(world.full) == 1
    assert [json.loads(row["mining_json"])["mine_decisions"] for row in inserted] == [True]


@pytest.mark.parametrize("way", ["widen", "narrow"])
def test_a_switch_over_controls_that_do_not_decode_names_the_step_the_held_source_takes(
    registry: _Registry, world: _World, monkeypatch: pytest.MonkeyPatch, way: str
) -> None:
    """Fails when a switch that also sends `mine_decisions`, or its preview, over a
    controls row this build does not decode names the step of the access it asks for: a
    widening told to save retention, which the source refuses while it is mirrored, or a
    narrowing told to wait for a build though a retention save rewrites its row. Also when
    the refused call queues the retirement, asks for the full turn that marks a
    narrowing's split owed, or runs that split."""
    save, wait = "knowledge.source.set_retention", "once every Loom server runs the version"
    confirm: dict[str, Any] = {}
    if way == "widen":
        _mirrored(registry, world)
        to, step, other = "namespace", wait, save
        confirm = {"preview_sha256": _preview(access=to).preview_sha256}
    else:
        _assign()
        to, step, other = "mirrored", save, wait
    held = registry.rows["notes"]

    async def unreadable(src: KnowledgeSource) -> Any:
        raise ControlsUnreadable("a later build's value")

    monkeypatch.setattr(source_controls, "stored_controls", unreadable)
    with pytest.raises(LoomServerError) as previewed:
        _preview(access=to, mine_decisions=True)
    refusals = [
        previewed.value.to_detail(),
        _refused(access=to, mine_decisions=True, **confirm),
    ]
    for detail in refusals:
        assert detail["reason"] == "retention_unreadable"
        assert step in detail["message"] and other not in detail["message"]
    assert registry.rows["notes"] == held and registry.queue == {}
    assert world.full == [] and world.asked_with == [] and world.narrowed == []


def test_a_widening_that_turns_mining_on_under_bounded_terms_is_judged_as_the_source_it_leaves(
    registry: _Registry, world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a confirmed widening that also sends `mine_decisions: true`, or its
    preview, for a mirrored source whose worker declared terms that bound its copies is
    refused as the per-item source it held: the call leaves a namespace source, which is
    mined under a window, and the switch is stored."""
    held = _mirrored(registry, world)
    digest = decode_assigned_source(held)[0].profile_digest
    week = {"storage": "bounded", "bounded_days": 7}
    declared = {assigned.conformance.CONTRACT_KEY: {"digest": digest, "contract": {"terms": week}}}
    registry.states["notes"] = {"state_value": "", "detail": json.dumps(declared)}
    written: list[controls_domain.Controls] = []

    async def stored(src: KnowledgeSource) -> controls_domain.StoredControls:
        return controls_domain.StoredControls(controls_domain.defaults(src.kind, src.source_id), "")

    async def write(src: KnowledgeSource, controls: controls_domain.Controls, **_: Any) -> None:
        written.append(controls)

    monkeypatch.setattr(source_controls, "stored_controls", stored)
    monkeypatch.setattr(source_controls, "write_controls", write)
    # While the source stays mirrored, the window refuses the switch.
    assert _refused(mine_decisions=True)["message"] == assigned.mining.WINDOWED_NOT_MINED
    preview = _preview(access="namespace", mine_decisions=True)
    assert preview.switch == "widen"
    out = _assign(access="namespace", mine_decisions=True, preview_sha256=preview.preview_sha256)
    assert (out.changed, out.switch) == (True, "widen")
    assert registry.rows["notes"].access == domain.NAMESPACE_ACCESS
    assert [json.loads(c.mining_json)["mine_decisions"] for c in written] == [True]


def test_a_switch_sent_with_terms_that_lift_the_bound_is_judged_under_the_terms_it_leaves(
    registry: _Registry, world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a later call that sends `mine_decisions: true` with the terms that lift
    the bound a mirrored source's card puts on its copies, or its preview, is refused
    under the window the stored card gives: the call leaves a source no window bounds,
    so its preview accepts it and the switch is stored."""
    _mirrored(registry, world)
    week = json.dumps({"storage": "bounded", "bounded_days": 7})
    written: list[controls_domain.Controls] = []

    async def cards(org: str, keys: Any, **_: Any) -> dict[Any, Any]:
        return {tuple(k): {**catalog_store.CARD_DEFAULTS, "terms_override": week} for k in keys}

    async def stored(src: KnowledgeSource) -> controls_domain.StoredControls:
        return controls_domain.StoredControls(controls_domain.defaults(src.kind, src.source_id), "")

    async def write(src: KnowledgeSource, controls: controls_domain.Controls, **_: Any) -> None:
        written.append(controls)

    monkeypatch.setattr(catalog_store, "read_cards", cards)
    monkeypatch.setattr(source_controls, "stored_controls", stored)
    monkeypatch.setattr(source_controls, "write_controls", write)
    # Under the card's terms as stored, the window refuses the switch.
    assert _refused(mine_decisions=True)["message"] == assigned.mining.WINDOWED_NOT_MINED
    lifted = {"storage": "allowed"}
    assert _preview(mine_decisions=True, terms=lifted).changed is True
    assert _assign(mine_decisions=True, terms=lifted).changed is True
    assert [json.loads(c.mining_json)["mine_decisions"] for c in written] == [True]


def test_a_reassignment_keeps_the_reads_as_mapping_and_a_widening_drops_it(
    registry: _Registry, world: _World
) -> None:
    """Fails when a mirrored source re-sent with a changed item loses its `reads_as`
    mapping, or keeps it once widened to namespace access, where inspect would show it and
    a later narrowing would bring it back unasked."""
    mapping = {"desk": ("group:eng@example.com",)}
    registry.rows["notes"] = with_reads_as(_mirrored(registry, world), mapping)
    out = _assign(items=[{"id": "page-1"}])
    assert out.changed and registry.rows["notes"].reads_as == mapping
    preview = _preview(access="namespace")
    _assign(access="namespace", preview_sha256=preview.preview_sha256)
    widened = registry.rows["notes"]
    assert widened.access == domain.NAMESPACE_ACCESS and widened.reads_as == {}
    assert widened.worker_history is not None
    assert domain.READS_AS not in widened.worker_history.options_json


def test_a_reassignment_keeps_the_audience_admission_and_a_widening_drops_it(
    registry: _Registry, world: _World
) -> None:
    """Fails when a mirrored source re-sent with a changed item loses the bots enrolled on
    it, which its assignment never sends, or keeps them once widened to namespace access,
    where no copy is read per item and a later narrowing would bring them back unasked."""
    enrolled = (Enrolment("desk-bot", (Binding("group:eng", "", True, "ann@example.com"),)),)
    registry.rows["notes"] = with_audience_admission(_mirrored(registry, world), enrolled)
    out = _assign(items=[{"id": "page-1"}])
    kept = registry.rows["notes"]
    assert out.changed and kept.audience_admission == enrolled
    assert kept.worker_history is not None
    assert '"audience_admission"' in kept.worker_history.options_json
    preview = _preview(access="namespace")
    _assign(access="namespace", preview_sha256=preview.preview_sha256)
    widened = registry.rows["notes"]
    assert widened.access == domain.NAMESPACE_ACCESS and widened.audience_admission == ()
    assert widened.worker_history is not None
    assert '"audience_admission"' not in widened.worker_history.options_json


@pytest.mark.parametrize("sent", ["é" * 64, "AB" * 32, "ab" * 31])
def test_a_hash_that_is_not_64_lower_case_hex_digits_is_refused_as_invalid(sent: str) -> None:
    """Fails when a `preview_sha256` holding another character, a non-ASCII one included,
    or another length reaches the handler, whose constant-time compare raises on
    non-ASCII text, instead of being refused as invalid input (422)."""
    with pytest.raises(pydantic.ValidationError) as refused:
        _body(access="namespace", preview_sha256=sent)
    assert [error["loc"] for error in refused.value.errors()] == [("preview_sha256",)]


def test_the_hash_holds_while_only_the_counts_move(registry: _Registry, world: _World) -> None:
    """Fails when a copy stored or listed stale, or a decision mined or confirmed, between
    the preview and the confirm changes the hash, which would refuse a confirm for no
    change in who reads."""
    _mirrored(registry, world)
    first = _preview(access="namespace")
    registry.put(registry.rows["notes"].source_id, "page-3")
    world.stale = 3
    world.frozen, world.unreviewed = 1, 4
    second = _preview(access="namespace")
    assert (second.copies, second.access_stale) == (3, 3)
    assert second.decisions == DecisionSwitchPreview(move=1, retire=4)
    assert second.preview_sha256 == first.preview_sha256


def test_no_switch_without_access_or_for_a_bound_alone(registry: _Registry, world: _World) -> None:
    """Fails when a mirrored source re-sent without `access`, paused, or with a new bound
    switches, asks for a hash or queues a retirement."""
    _mirrored(registry, world)
    preview = _preview(paused=True)
    assert (preview.switch, preview.preview_sha256) == ("", "")
    assert preview.access_rule.reader_policy == "source_permission_checked"
    out = _assign(paused=True)
    assert (out.changed, out.switch) == (True, "")
    out = _assign(access="mirrored", permission_lag_bound_s=10_800)
    assert (out.changed, out.switch) == (True, "")
    row = registry.rows["notes"]
    assert row.access == domain.MIRRORED_ACCESS
    assert decode_assigned_source(row)[0].permission_lag_bound_s == 10_800
    assert registry.queue == {} and world.full == []


def _preview_refused(**changes: Any) -> dict[str, Any]:
    with pytest.raises(LoomServerError) as refused:
        _preview(**changes)
    return {"status": refused.value.status_code, **refused.value.to_detail()}


def test_a_widening_waits_for_every_process_to_read_one(registry: _Registry, world: _World) -> None:
    """Fails when a widening, or its preview, is taken while a process of the previous
    build runs (one that has not run the gate migration): that build fails the switch's
    retirement entry and offers a turn while the entry waits. Or when a call that
    switches nothing is held back by it, or a refusal writes anything."""
    held = _mirrored(registry, world)
    registry.fleet_behind = {domain.ACCESS_SWITCH_MIGRATION}
    written = len(registry.written)
    for refused in (
        _refused(access="namespace", preview_sha256="ab" * 32),
        _preview_refused(access="namespace"),
    ):
        assert (refused["status"], refused["code"]) == (503, "OVERLOADED")
        assert (refused["reason"], refused["retry_after_s"]) == ("rollout_incomplete", 30)
    assert registry.rows["notes"] == held and registry.queue == {}
    assert len(registry.written) == written and world.full == []
    assert (_assign(paused=True).changed, _preview(paused=True).switch) == (True, "")
    registry.fleet_behind = set()
    out = _assign(access="namespace", preview_sha256=_preview(access="namespace").preview_sha256)
    assert out.switch == "widen"


def test_a_narrowing_waits_for_every_process_to_read_one(
    registry: _Registry, world: _World
) -> None:
    """Fails when a narrowing, or its preview, is taken while a process of the previous
    build runs, which would keep serving the namespace copies it left to every reader."""
    _assign()
    registry.put(registry.rows["notes"].source_id, "page-1")
    registry.fleet_behind = {domain.ACCESS_SWITCH_MIGRATION}
    for refused in (_refused(access="mirrored"), _preview_refused(access="mirrored")):
        assert (refused["status"], refused["code"], refused["reason"]) == (
            503,
            "OVERLOADED",
            "rollout_incomplete",
        )
    assert registry.rows["notes"].access == domain.NAMESPACE_ACCESS and registry.queue == {}


def test_a_switch_waits_for_the_previous_one(registry: _Registry, world: _World) -> None:
    """Fails when a second switch is taken while the first one's copies are being
    retired."""
    _assign()
    registry.put(registry.rows["notes"].source_id, "page-1")
    _assign(access="mirrored")
    written = len(registry.written)
    world.mirror = MIRROR
    refusal = _refused(access="namespace", preview_sha256="ab" * 32)
    assert (refusal["status"], refusal["code"]) == (409, "SOURCE_RETIRING")
    assert len(registry.written) == written


def test_only_the_registrant_switches(registry: _Registry, world: _World) -> None:
    """Fails when another namespace admin's switch is written or its hash is taken."""
    held = _mirrored(registry, world)
    preview = _preview(access="namespace")
    with pytest.raises(LoomServerError) as refused:
        _assign("alice", access="namespace", preview_sha256=preview.preview_sha256)
    assert refused.value.to_detail()["code"] == "SOURCE_MANAGED_BY_REGISTRANT"
    assert registry.rows["notes"] == held and registry.queue == {}


def test_the_audit_names_the_switch_and_never_the_hash(registry: _Registry, world: _World) -> None:
    """Fails when the audit subject leaves the switch out or carries the hash."""
    _assign()
    body = _body(access="mirrored")
    out = _assign(access="mirrored")
    subject = assigned.worker_assign_audit_subject(body, out.model_dump())
    assert (subject["switch"], subject["preview_sha256_sent"]) == ("narrow", False)
    sent = _body(access="namespace", preview_sha256="cd" * 32)
    subject = assigned.worker_assign_audit_subject(sent, {**out.model_dump(), "switch": "widen"})
    assert subject["preview_sha256_sent"] is True
    assert "cd" * 32 not in repr(subject)


def test_a_narrowing_preview_names_who_loses_reach(registry: _Registry, world: _World) -> None:
    """Fails when a narrowing's preview leaves out a grant subject of the namespace or of
    a collection above it the caller sees, names one twice, counts readers other than the
    people the lineage's grants admit, counts other than the decisions mined from the
    namespace's copies that move or retire, or puts any of them in a hash."""
    _assign()
    registry.put(registry.rows["notes"].source_id, "page-1")
    world.above = {"col-parent": [("group:eng", "viewer"), ("alice", "viewer")]}
    world.roles = {"col-parent": Role.VIEWER}
    world.readers, world.frozen, world.unreviewed = 7, 3, 2
    preview = _preview(access="mirrored")
    assert preview.losing_reach == sorted({"alice", "group:eng", HOST})
    assert (preview.losing_reach_truncated, preview.readers) == (False, 7)
    assert (preview.decisions, world.counted) == (
        DecisionSwitchPreview(move=3, retire=2),
        [(HOME, "")],
    )
    assert preview.preview_sha256 == ""
    assert world.grant_reads == 1  # the lineage's grants, read once for both answers


def test_a_narrowing_lists_200_subjects_and_says_more_read(
    registry: _Registry, world: _World
) -> None:
    """Fails when a narrowing's preview lists more than 200 subjects, lists other than
    the first 200 by name, or does not say the list was cut."""
    _assign()
    world.grants = [(f"user:p{i:03d}", "viewer") for i in range(201)]
    preview = _preview(access="mirrored")
    assert preview.losing_reach == sorted(s for s, _ in world.grants)[:200]
    assert preview.losing_reach_truncated is True


def test_a_parent_the_caller_cannot_see_is_not_listed(registry: _Registry, world: _World) -> None:
    """Fails when the subjects of a collection above the namespace that the caller holds
    no role on are listed, when the list does not say someone more reads it, or when the
    readers count leaves them out."""
    _assign()
    world.above = {"col-parent": [("group:board", "viewer")]}
    world.readers = 9
    preview = _preview(access="mirrored")
    assert "group:board" not in preview.losing_reach
    assert (preview.losing_reach_truncated, preview.readers) == (True, 9)
    world.above = {"col-parent": [("alice", "viewer")]}
    assert _preview(access="mirrored").losing_reach_truncated is False


def test_a_widening_names_nobody_losing_reach(registry: _Registry, world: _World) -> None:
    """Fails when a widening's preview lists a subject losing reach, counts its readers
    other than through the lineage's grants, or counts decisions other than those mined
    from the mirror's copies."""
    held = _mirrored(registry, world)
    world.readers, world.frozen, world.unreviewed = 5, 1, 6
    preview = _preview(access="namespace")
    assert (preview.losing_reach, preview.losing_reach_truncated) == ([], False)
    assert preview.readers == 5
    assert (preview.decisions, world.counted) == (
        DecisionSwitchPreview(move=1, retire=6),
        [(MIRROR, held.source_id)],
    )


def test_a_narrowing_preview_lists_the_kept_decisions_it_splits_outside_the_hash(
    registry: _Registry, world: _World
) -> None:
    """Fails when a narrowing's preview reads the kept decisions apart from its counts,
    leaves out a kept decision whose versions move or its record ids, or answers a hash."""
    _assign()
    world.affected = [KEPT]
    world.frozen = 1
    preview = _preview(access="mirrored")
    assert preview.decisions is not None and preview.decisions.affected_total == 1
    assert (preview.decisions.move, world.counted) == (1, [(HOME, "")])
    [listed] = preview.decisions.affected
    assert (listed.memory_key, listed.moving, listed.staying, listed.rederive) == (
        "decision:storage",
        ["r1"],
        ["r2"],
        [],
    )
    assert preview.preview_sha256 == ""


def test_a_narrowing_preview_lists_at_most_its_wire_bound_and_counts_them_all(
    registry: _Registry, world: _World
) -> None:
    """Fails when a narrowing's preview lists more kept decisions than its answer holds,
    which fails the answer's validation, or counts only those it lists."""
    _assign()
    world.affected = [
        dataclasses.replace(KEPT, memory_key=f"decision:{n:03}")
        for n in range(AFFECTED_DECISIONS_MAX + 1)
    ]
    preview = _preview(access="mirrored")
    assert preview.decisions is not None
    assert preview.decisions.affected_total == AFFECTED_DECISIONS_MAX + 1
    listed = [a.memory_key for a in preview.decisions.affected]
    assert listed == [a.memory_key for a in world.affected[:AFFECTED_DECISIONS_MAX]]


@pytest.mark.parametrize(
    ("narrowed", "degraded"),
    [
        (decision_narrowing.Narrowed(), False),
        (decision_narrowing.Narrowed(left={"decision:storage": "busy"}), True),
        (decision_narrowing.Narrowed(left={"decision:storage": "edited"}), True),
        (decision_narrowing.Narrowed(waiting=True), True),
        (decision_narrowing.Narrowed(running=True), False),
        (None, True),
    ],
    ids=["none left", "busy", "edited", "waiting", "running", "raised"],
)
def test_a_narrowing_names_decisions_left_unless_another_run_splits_them(
    registry: _Registry,
    monkeypatch: pytest.MonkeyPatch,
    narrowed: decision_narrowing.Narrowed | None,
    degraded: bool,
) -> None:
    """Fails when a stored narrowing whose split left a decision, raised, or read none
    before every live server reads a scoped decision key, answers no `decisions_left`, or
    names one while another run of the source's split, which the retirement of its copies
    waits for, holds them; or when the run writes the source's sync state, whose owed
    mark the switch wrote with its entry."""
    _assign()
    queued_at = "2026-03-01T09:00:00+00:00"
    state = dict(registry.states["notes"])

    async def split(
        row: KnowledgeSource, queued_at: str, spent: Callable[[], bool]
    ) -> decision_narrowing.Narrowed:
        assert not spent()
        if narrowed is None:
            raise RuntimeError("the store refused")
        return narrowed

    monkeypatch.setattr(assigned.source_narrowing, "split_decisions", split)
    with degradations.scoped() as noted:
        asyncio.run(assigned._narrow_decisions(registry.rows["notes"], queued_at))
    assert any("decisions_left" in str(n) for n in noted) is degraded
    assert registry.states["notes"] == state


def test_a_narrowing_names_each_decision_left_for_a_person_with_why(
    registry: _Registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A decision a rerun cannot split stays readable to the whole namespace once the
    copies retire. Fails when the switch's note leaves out one the collection's own rows
    leave for a person, or its reason, or names one a rerun of the split takes again, or
    one left `refused` or `unrecorded`, which rows of the mirror decide."""
    _assign()
    left = {
        "decision:b": "refused",
        "decision:a": "edited",
        "decision:c": "busy",
        "decision:d": "edited",
        "decision:e": "unread",
        "decision:f": decision_narrowing.UNRECORDED,
    }

    async def split(
        row: KnowledgeSource, queued_at: str, spent: Callable[[], bool]
    ) -> decision_narrowing.Narrowed:
        return decision_narrowing.Narrowed(left=left)

    monkeypatch.setattr(assigned.source_narrowing, "split_decisions", split)
    with degradations.scoped() as noted:
        asyncio.run(assigned._narrow_decisions(registry.rows["notes"], "2026-03-01T09:00:00+00:00"))
    assert [str(n) for n in noted] == [
        "knowledge.source.worker_assign: decisions_left "
        "(edited: decision:a, decision:d; unread: decision:e)"
    ]


@pytest.mark.parametrize(
    ("unasked", "counted"), [(1, "1 document"), (2, "2 documents")], ids=["one", "several"]
)
def test_a_narrowing_that_leaves_nothing_counts_the_documents_an_ask_missed(
    registry: _Registry, monkeypatch: pytest.MonkeyPatch, unasked: int, counted: str
) -> None:
    """A document another source holds whose decision the switch's run retired, and that
    the run failed to ask to be mined again, keeps no edge any later run could find. Fails
    when a run that left no decision answers nothing about such documents, which its
    private work logs nowhere."""
    _assign()

    async def split(
        row: KnowledgeSource, queued_at: str, spent: Callable[[], bool]
    ) -> decision_narrowing.Narrowed:
        return decision_narrowing.Narrowed(retired=["decision:a"], unasked=unasked)

    monkeypatch.setattr(assigned.source_narrowing, "split_decisions", split)
    with degradations.scoped() as noted:
        asyncio.run(assigned._narrow_decisions(registry.rows["notes"], "2026-03-01T09:00:00+00:00"))
    assert [str(n) for n in noted] == [
        f"knowledge.source.worker_assign: documents_unasked ({counted})"
    ]


def test_a_full_turn_request_writes_its_changes_in_its_own_state_write(
    registry: _Registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the changes a full turn's request carries, a narrowing's owed split, are
    not written in the state write that stores the request, so a request could be stored
    without them, or when they replace the rest of the source's sync state."""
    _assign()
    before = json.loads(registry.states["notes"]["detail"])
    writes: list[dict[str, Any]] = []
    write = registry.write_state

    async def write_state(*args: Any, detail: dict[str, Any], **kw: Any) -> None:
        writes.append(dict(detail))
        await write(*args, detail=detail, **kw)

    async def no_turn(name: str) -> None:
        return None

    monkeypatch.setattr(registry, "write_state", write_state)
    monkeypatch.setattr(registry, "turn_holder", no_turn, raising=False)
    owed = {SPLIT_OWED: "2026-03-01T09:00:00+00:00"}
    asyncio.run(source_ops.request_full_turn(registry.rows["notes"], changes=owed))
    (written,) = writes
    assert written["full"] is True and written.items() >= {**before, **owed}.items()


@pytest.mark.parametrize("left", [{}, {"decision:storage": "busy"}])
def test_a_stored_narrowing_splits_the_kept_decisions_under_its_switchs_change(
    registry: _Registry, world: _World, left: dict[str, str]
) -> None:
    """Fails when a narrowing stored does not split the decisions mined from the
    namespace's copies, with the source's id, which names its copies in the mirror and so
    the item each moved decision is read through, under a change named by the source and
    the time its retirement entry was queued, which each retirement pass reads alike, or
    when a decision left refuses the switch."""
    _assign()
    held = registry.rows["notes"]
    world.left = left
    out = _assign(access="mirrored")
    assert out.switch == "narrow"
    entry = registry.queue[held.source_id]
    change = f"narrowed:{held.source_id}:{entry.queued_at}"
    assert world.narrowed == [(HOME, "notes", held.source_id, change)]
    assert registry.rows["notes"].access == domain.MIRRORED_ACCESS
    assert world.asked_with == [{SPLIT_OWED: entry.queued_at}]


def test_a_label_condition_that_could_not_verify_marks_a_widening_preview(
    registry: _Registry, world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the preview of a mirrored source's widening, which counts the decisions
    that move as private work on a request marked as reading the mirror, drops the mark of
    the label condition that count reads their records under when it rests on a gate read
    that could not verify (`decision_moves.dry_run`, through
    `records.kind_record_history`): the request counted as answered."""
    from tests.unit._unverified_label import unverified_label_condition

    _mirrored(registry, world)
    unverified, counted = unverified_label_condition(monkeypatch), decision_moves.dry_run

    async def dry_run(*args: Any, **kwargs: Any) -> decision_moves.MoveCounts:
        await unverified()
        return await counted(*args, **kwargs)

    monkeypatch.setattr(decision_moves, "dry_run", dry_run)

    async def call() -> tuple[Any, request_work.RequestWork]:
        bag = request_work.begin()
        body = KnowledgeSourceWorkerAssignPreviewInput(**_body(access="namespace").model_dump())
        with _as(HOST):
            return await assigned.handle_knowledge_source_worker_assign_preview(body), bag

    preview, bag = asyncio.run(call())
    assert preview.switch == "widen" and bag.answered_unverified
