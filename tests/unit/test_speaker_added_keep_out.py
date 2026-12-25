"""The keep-out entries a person erasure writes for the rows its requester added from the
identifier search: a namespace the preview searched gets its full entry with the address
of each kept synced document erased whole and the person's forms; one it did not search
gets a limited entry only where a kept row needs one, holding only those rows'
addresses; an erased memory or upload needs none.

The confirmation's hash and namespaces come from `speaker_added.plan`, as `prepare` takes
them, so the copy is checked against what a confirmation stores.

A defect these fail on: a limited entry that keeps every later item of the person out of
a namespace no preview searched, an address of a left-out or memory row in an entry, a
synced document erased with no form its content test can find, a row added after the
confirmation copied and erased, the copy and the confirmation hashing the rows apart, a
sync turn running where only a limited entry stands left unwaited by the step or the
census, one waited for where no entry was written, or a census that reads the added rows
again to find those namespaces."""

from __future__ import annotations

import json
from collections.abc import Sequence
from typing import Any

import pytest

from server.core.datetimes import naive_utc_now
from server.core.errors import PreconditionFailedError
from server.erasure.app import speaker_added, speaker_saga
from server.erasure.domain import added_rows as ar
from server.erasure.domain import keep_out, scopes
from server.erasure.domain import speaker_match as sm
from server.erasure.store import speaker_items
from server.knowledge.app import speaker_documents
from server.knowledge.app.removal_audit import address_sha256
from server.memory.app import id_namespace
from tests.unit import speaker_world as sw
from tests.unit.speaker_world import DEMO, EMAIL, ERASURE_ID, NS, ORG, PREVIEW_ID, SHIP, World

FORMS = keep_out.form_kinds(ORG, keep_out.Identifiers(emails=[EMAIL]), [])
SYNCED = "drive://acme/sheet"
MEMORY = "11111111-1111-4111-8111-111111111111"


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> World:
    w = World().install(monkeypatch)
    d = sw.meeting("zoom://acme/meetings/planning", [("Ana Ruiz", SHIP), ("Ben Ode", DEMO)])
    w.add(d)
    w.preview(d)
    record = speaker_added.PersonRecord(
        at=naive_utc_now(),
        digest="d",
        person=sm.HashedPerson(ORG, frozenset(), frozenset(), frozenset()),
        forms=FORMS,
        parts={NS: "p"},
    )
    kind, ns, key, value = record.item()
    w.item_store[(PREVIEW_ID, kind, ns, key)] = value

    async def nothing(org: str, ns: str, keys: Sequence[str]) -> dict[str, Any]:
        return {}  # every added row deleted since: the confirmation refuses none

    monkeypatch.setattr(speaker_documents, "derived_heads", nothing)
    monkeypatch.setattr(id_namespace, "heads_with_admission", nothing)
    return w


def _added(world: World, ns: str, key: str, label: str, *, synced: bool, kind: str) -> None:
    value = {"kind": kind, "label": label, "synced": synced, "searched": ns == NS}
    world.item_store[(PREVIEW_ID, speaker_items.PREVIEW_ADDED, ns, key)] = speaker_items.dumps(
        value
    )


async def _run(left_out: list[str]) -> speaker_saga.SpeakerRun:
    """The saga of the confirmation that leaves out `left_out`: its stored scope keeps
    the namespaces and the hash `speaker_added.plan` gives `prepare`."""
    scope = scopes.parse_speaker_scope(
        json.dumps({**sw.request(preview_id=PREVIEW_ID), "added_left_out": left_out})
    )
    plan = await speaker_added.plan(ORG, scope)
    stored = scopes.hash_speaker_scope(
        ORG,
        scope,
        preview_sha256="",
        narrowed={},
        decisions_reach="scope",
        added_namespaces=sorted(plan.namespaces),
        added_sha256=plan.kept_sha256,
    )
    return sw.run_of(stored)


def _entry(world: World, ns: str) -> dict[str, Any]:
    [kw] = [kw for (n, _id), kw in world.entries.items() if n == ns]
    return kw


async def test_entries_hold_only_the_addresses_of_rows_that_need_one(world: World) -> None:
    _added(world, NS, SYNCED, "erased_whole", synced=True, kind="document")
    _added(world, NS, "upload://eng/notes", "erased_whole", synced=False, kind="document")
    _added(world, "ops", "drive://ops/synced", "erased_whole", synced=True, kind="document")
    _added(world, "ops", "drive://ops/left", "erased_whole", synced=True, kind="document")
    _added(world, "ops", "zoom://ops/standup", "matched_item", synced=False, kind="document")
    _added(world, "ops", MEMORY, "erased_whole", synced=False, kind="memory")
    _added(world, "misc", "upload://misc/x", "erased_whole", synced=False, kind="document")
    _added(world, "hr", "drive://hr/kept", "not_erased_outside", synced=True, kind="document")
    run = await _run(["ops/drive://ops/left"])
    assert run.scope.added_namespaces == ("misc", "ops")
    await speaker_saga.step_suppress(run)
    assert sorted({n for n, _id in world.entries}) == [NS, "ops"]
    full = _entry(world, NS)
    assert (full["limited"], full["added"], full["units"]) == (
        False,
        {address_sha256(SYNCED)},
        set(),
    )
    assert full["forms"] == frozenset(FORMS)
    limited = _entry(world, "ops")
    assert limited["limited"] is True
    assert limited["added"] == {address_sha256("drive://ops/synced")}
    assert limited["units"] == {address_sha256("zoom://ops/standup")}
    assert limited["forms"] == frozenset(FORMS)


async def test_a_searched_namespace_with_no_kept_synced_document_stores_no_form(
    world: World,
) -> None:
    _added(world, NS, MEMORY, "erased_whole", synced=False, kind="memory")
    await speaker_saga.step_suppress(await _run([]))
    entry = _entry(world, NS)
    assert (entry["added"], entry["forms"], entry["units"], entry["limited"]) == (
        set(),
        (),
        set(),
        False,
    )


async def test_the_saga_copies_the_added_rows_before_the_first_marker(world: World) -> None:
    _added(world, "ops", "drive://ops/synced", "erased_whole", synced=True, kind="document")
    await speaker_saga.step_suppress(await _run([]))
    kinds = [k for k, _n, _key, _v in world.items]
    assert kinds.index(speaker_items.PREVIEW_ADDED) < kinds.index(speaker_items.PREVIEW_NAMESPACE)
    assert ar.token("ops", "drive://ops/synced") in {
        ar.token(n, key) for k, n, key, _v in world.items if k == speaker_items.PREVIEW_ADDED
    }


async def test_a_row_the_erasure_changes_added_after_the_confirmation_stops_the_saga(
    world: World,
) -> None:
    """A call with `preview_id` may add rows to the record after the confirmation: a row
    the erasure would change, which no confirmation covered, stops the saga before any
    entry or person row is written; a row it leaves changes nothing."""
    _added(world, "ops", "drive://ops/synced", "erased_whole", synced=True, kind="document")
    run = await _run([])
    _added(world, "hr", "drive://hr/kept", "not_erased_outside", synced=True, kind="document")
    _added(world, "ops", "upload://ops/later", "erased_whole", synced=False, kind="document")
    with pytest.raises(PreconditionFailedError) as e:
        await speaker_saga.step_suppress(run)
    assert e.value.extra["reason"] == "preview_stale"
    assert world.entries == {}
    assert speaker_items.PREVIEW_PERSON not in {k for k, _n, _key, _v in world.items}
    del world.item_store[(PREVIEW_ID, speaker_items.PREVIEW_ADDED, "ops", "upload://ops/later")]
    await speaker_saga.step_suppress(run)
    assert sorted({n for n, _id in world.entries}) == [NS, "ops"]


async def test_a_resume_keeps_the_first_copy_of_the_added_rows(world: World) -> None:
    _added(world, "ops", "drive://ops/synced", "erased_whole", synced=True, kind="document")
    run = await _run([])
    await speaker_saga.step_suppress(run)
    _added(world, "ops", "upload://ops/later", "erased_whole", synced=False, kind="document")
    await speaker_saga.step_suppress(run)
    copied = {
        key
        for (e, kind, _n, key) in world.item_store
        if (e, kind) == (ERASURE_ID, speaker_items.PREVIEW_ADDED)
    }
    assert copied == {"drive://ops/synced"}


async def test_the_saga_waits_for_the_sync_turns_where_it_writes_a_limited_entry(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A turn running in a namespace the preview did not search read its entries before
    the limited one existed: the step and the census wait for it as for the scope's own.
    A namespace where the erasure only erases an upload gets no entry, so no turn there
    is waited for. The census reads those namespaces from the run's detail, never the
    added rows again."""
    _added(world, "ops", "drive://ops/synced", "erased_whole", synced=True, kind="document")
    _added(world, "misc", "upload://misc/x", "erased_whole", synced=False, kind="document")
    lease = {"turn:ops:drive": ("worker-1", naive_utc_now())}
    asked: list[list[str]] = []
    waited: list[dict[str, Any]] = []

    async def running_turns(org: str, namespaces: Any) -> dict[str, Any]:
        asked.append(sorted(namespaces))
        return lease if "ops" in namespaces else {}

    async def wait_turns_end(running: Any, **kw: Any) -> None:
        waited.append(dict(running))

    async def no_residue(run: Any) -> dict[str, int]:
        return {}

    monkeypatch.setattr(speaker_documents, "running_turns", running_turns)
    monkeypatch.setattr(speaker_documents, "wait_turns_end", wait_turns_end)
    monkeypatch.setattr(speaker_saga, "speaker_residue", no_residue)
    monkeypatch.setattr(speaker_saga, "SETTLE_S", 0)
    run = await _run([])
    assert run.scope.added_namespaces == ("misc", "ops")
    await speaker_saga.step_suppress(run)

    async def reread(run: Any) -> Any:
        raise AssertionError("the census reads the limited namespaces from the detail")

    monkeypatch.setattr(speaker_added, "entry_parts", reread)
    assert await speaker_saga.step_verify(run, {}) == 0
    assert (asked, waited) == ([[NS, "ops"]] * 2, [lease] * 2)
