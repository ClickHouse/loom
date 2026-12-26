"""A person erasure's confirmation of the rows its requester added from the identifier
search, before anything is written: the preview's hash covers the record's added rows, a
row the erasure changes refuses `preview_stale` only when a line the preview showed is
no longer in its current text (a reply or an edit elsewhere, a row deleted since, or a
repository's document refuses nothing), and a row the confirming caller is not shown
refuses unnamed; a namespace the preview did not search that needs an entry counts
toward `erasure_keep_out_max_entries`, a kept row there is erased only for a confirming
caller who may erase it, and the confirmation waits for every replica to run
`speaker.added`.

A defect these fail on: an added row erased without the hash covering it, a stale line
accepted, a row the confirming caller is not shown accepted or named, a reply refused, a
leave-out of no recorded row accepted, a full namespace taking one more entry, an org
admin's preview confirmed by a caller who does not reach its rows, a grant that could not
be read refused as a stale preview or as a caller who may not erase, or a build before the
step resuming the saga."""

from __future__ import annotations

import json
from collections.abc import Sequence
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from server.auth import authz, machines
from server.core import label_scope
from server.core.datetimes import naive_utc_now
from server.core.errors import (
    AuthInsufficientError,
    BackendUnavailableError,
    OverloadedError,
    PreconditionFailedError,
    ValidationError,
)
from server.erasure.api.erasure import ErasureRequestInput
from server.erasure.app import speaker_added, speaker_entries, speaker_saga
from server.erasure.domain import added_rows as ar
from server.erasure.domain import keep_out
from server.erasure.domain import speaker_match as sm
from server.erasure.domain.scopes import (
    PERSON_ADDED_MIGRATION,
    PERSON_DECISION_MIGRATION,
    parse_speaker_scope,
)
from server.erasure.store import speaker_items
from server.knowledge.app import speaker_documents
from server.memory.app import id_namespace
from server.operations.base import Role
from tests.unit import speaker_world as sw
from tests.unit.speaker_world import DEMO, EMAIL, NS, ORG, PREVIEW_ID, SHIP, World

ROOT = Path(__file__).resolve().parents[2]
PLANNING = "zoom://acme/meetings/planning"
SHEET = "drive://acme/sheet"
FORMS = keep_out.form_kinds(ORG, keep_out.Identifiers(emails=[EMAIL]), [])
LINE = f"owner: {EMAIL}"
# A document carrying a removal (labels.md): a caller who does not hold it is not served it.
REMOVED, REMOVAL = "drive://ops/removed", "finance#0:default_label"


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> World:
    w = World().install(monkeypatch)
    w.texts: dict[tuple[str, str], str] = {}  # type: ignore[attr-defined]
    w.fleet: list[int] = []  # type: ignore[attr-defined]  # each migration the gate asked
    w.admin_of: set[str] | None = None  # type: ignore[attr-defined]  # None: every one

    async def active_count(org: str, ns: str) -> int:
        return w.active_counts.get(ns, 0)

    async def derived_heads(org: str, ns: str, uris: Sequence[str]) -> dict[str, Any]:
        texts = w.texts  # type: ignore[attr-defined]
        return {
            u: SimpleNamespace(
                namespace=ns,
                content=texts[(ns, u)],
                revision=2,
                tags=[],
                hidden_json="",
                hidden_visible=[],
                reach_removed=[REMOVAL] if u == REMOVED else [],
            )
            for u in uris
            if (ns, u) in texts
        }

    async def heads_with_admission(org: str, ns: str, ids: Sequence[str]) -> dict[str, Any]:
        return {}

    async def fleet_at(ch: Any, migration: int) -> bool:
        w.fleet.append(migration)  # type: ignore[attr-defined]
        return True

    reach = authz.row_reach

    async def row_reach(org: str, ns: str, role: Role = Role.VIEWER) -> bool | None:
        admin_of = w.admin_of  # type: ignore[attr-defined]
        if role == Role.ADMIN and admin_of is not None and ns not in admin_of:
            return False
        return await reach(org, ns, role)

    monkeypatch.setattr(speaker_entries, "active_count", active_count)
    monkeypatch.setattr(speaker_documents, "derived_heads", derived_heads)
    monkeypatch.setattr(id_namespace, "heads_with_admission", heads_with_admission)
    monkeypatch.setattr(machines, "fleet_at", fleet_at)
    monkeypatch.setattr(speaker_added.ch, "get_client", lambda: None)
    monkeypatch.setattr(authz, "row_reach", row_reach)
    _person(w)
    return w


def _person(world: World) -> None:
    record = speaker_added.PersonRecord(
        at=naive_utc_now(),
        digest="d",
        person=sm.HashedPerson(ORG, frozenset(), frozenset(), frozenset()),
        forms=FORMS,
        parts={NS: "p"},
    )
    kind, ns, key, value = record.item()
    world.item_store[(PREVIEW_ID, kind, ns, key)] = value


def _added(
    world: World,
    ns: str,
    key: str,
    *,
    label: ar.Label = "erased_whole",
    lines: Sequence[str] = (LINE,),
    synced: bool = False,
    kind: str = "document",
    reach_removed: Sequence[str] = (),
) -> None:
    value = {
        "kind": kind,
        "label": label,
        "revision": 2,
        "line_sha256": sorted(ar.line_sha256(ORG, line) for line in lines),
        "synced": synced,
        "held": False,
        "repo_file": label == "head_kept",
        "searched": ns == NS,
        "reach_removed": list(reach_removed),
    }
    world.item_store[(PREVIEW_ID, speaker_items.PREVIEW_ADDED, ns, key)] = speaker_items.dumps(
        value
    )


def _scope(left_out: Sequence[str] = ()) -> Any:
    req = {**sw.request(preview_id=PREVIEW_ID), "added_left_out": list(left_out)}
    return parse_speaker_scope(json.dumps(req))


def _texts(world: World) -> dict[tuple[str, str], str]:
    return world.texts  # type: ignore[attr-defined,no-any-return]


async def test_a_reply_or_an_edit_elsewhere_never_refuses(world: World) -> None:
    _added(world, NS, SHEET)
    _texts(world)[(NS, SHEET)] = f"budget\n{LINE}\nreply: thanks, noted"
    assert (await speaker_added.plan(ORG, _scope())).stale == []


async def test_a_rewritten_matched_line_refuses_naming_the_row(world: World) -> None:
    _added(world, NS, SHEET)
    _added(world, NS, "zoom://acme/standup", label="matched_item")
    _texts(world)[(NS, SHEET)] = "budget\nowner: someone else"
    _texts(world)[(NS, "zoom://acme/standup")] = "owner: someone else"
    plan = await speaker_added.plan(ORG, _scope())
    assert plan.stale == [
        {"namespace": NS, "key": SHEET},
        {"namespace": NS, "key": "zoom://acme/standup"},
    ]


async def test_a_deleted_row_a_repository_change_or_a_left_out_row_refuses_nothing(
    world: World,
) -> None:
    _added(world, NS, "drive://acme/gone")
    _added(world, NS, "repo-doc:r1:README.md", label="head_kept")
    _added(world, NS, "drive://acme/left")
    _texts(world)[(NS, "repo-doc:r1:README.md")] = "rewritten"
    _texts(world)[(NS, "drive://acme/left")] = "rewritten"
    plan = await speaker_added.plan(ORG, _scope([f"{NS}/drive://acme/left"]))
    assert (plan.stale, plan.withheld, plan.kept) == ([], 0, 2)


async def test_a_leave_out_of_no_recorded_row_is_a_mismatch(world: World) -> None:
    _added(world, NS, SHEET)
    with pytest.raises(ValidationError) as e:
        await speaker_added.plan(ORG, _scope([f"{NS}/drive://acme/never"]))
    assert e.value.extra["reason"] == "preview_mismatch"


async def test_only_a_kept_row_that_needs_one_asks_for_an_entry_where_not_searched(
    world: World,
) -> None:
    _added(world, "ops", "drive://ops/synced", synced=True)
    _added(world, "ops", "upload://ops/notes")
    _added(world, "ops", "11111111-1111-4111-8111-111111111111", kind="memory")
    _added(world, "hr", "drive://hr/plan", label="matched_item")
    _added(world, "fin", "drive://fin/kept", label="not_erased_outside", synced=True)
    for key in ("drive://ops/synced", "upload://ops/notes", "drive://hr/plan"):
        _texts(world)[("hr" if "hr" in key else "ops", key)] = LINE
    plan = await speaker_added.plan(ORG, _scope())
    assert plan.namespaces == {"ops", "hr"}
    assert plan.entries == {"ops", "hr"}
    plan = await speaker_added.plan(ORG, _scope(["ops/drive://ops/synced"]))
    assert plan.namespaces == {"ops", "hr"} and plan.entries == {"hr"}


def _ns_part(world: World) -> str:
    selection: dict[str, list[str]] = {}
    turns: dict[str, list[str]] = {}
    for (pid, kind, n, uri), value in world.item_store.items():
        if (pid, kind, n) != (PREVIEW_ID, speaker_items.PREVIEW_DOC, NS):
            continue
        doc = json.loads(value)
        selection[uri] = list(doc["matched"])
        turns[uri] = [t["hash"] for t in doc["turns"]]
    return sm.preview_namespace_sha256(selection, turns)


def _body(sha: str) -> ErasureRequestInput:
    return ErasureRequestInput(
        org=ORG,
        scope_type="speaker",
        scope_value=json.dumps(sw.request(preview_id=PREVIEW_ID)),
        requester="ops@acme.com",
        preview_sha256=sha,
    )


async def _sha(world: World) -> str:
    part, _total = await speaker_added.added_part(ORG, PREVIEW_ID)
    return sm.preview_sha256({NS: _ns_part(world), ar.ADDED_PART: part or ""})


@pytest.fixture
def previewed(world: World) -> World:
    d = sw.meeting(PLANNING, [("Ana Ruiz", SHIP), ("Ben Ode", DEMO)])
    world.add(d)
    world.preview(d)
    _added(world, "ops", "drive://ops/synced", synced=True)
    _texts(world)[("ops", "drive://ops/synced")] = LINE
    return world


async def test_the_hash_covers_the_added_rows_and_the_scope_names_their_namespaces(
    previewed: World,
) -> None:
    without = sm.preview_sha256({NS: _ns_part(previewed)})
    with pytest.raises(ValidationError) as e:
        await speaker_saga.prepare(_body(without), decisions_reach="org")
    assert e.value.extra["reason"] == "preview_mismatch"
    previewed.fleet.clear()  # type: ignore[attr-defined]
    out = await speaker_saga.prepare(_body(await _sha(previewed)), decisions_reach="org")
    stored = parse_speaker_scope(out.scope_value)
    assert stored.added_namespaces == ("ops",)
    # The rows it changes, hashed as `speaker.suppress` checks its copy of them.
    kept = (await speaker_added.plan(ORG, _scope())).kept_sha256
    assert stored.added_sha256 == kept and len(kept) == 64
    # The added rows' gate, then the one every person erasure's confirmation asks.
    assert previewed.fleet == [PERSON_ADDED_MIGRATION, PERSON_DECISION_MIGRATION]  # type: ignore[attr-defined]


async def test_an_unsearched_namespace_at_the_limit_refuses_naming_it(previewed: World) -> None:
    previewed.active_counts["ops"] = 10_000
    with pytest.raises(PreconditionFailedError) as e:
        await speaker_saga.prepare(_body(await _sha(previewed)), decisions_reach="org")
    assert (e.value.extra["reason"], e.value.extra["namespace"]) == ("suppressions_full", "ops")


async def test_a_stale_added_row_refuses_with_the_row_named(previewed: World) -> None:
    _texts(previewed)[("ops", "drive://ops/synced")] = "owner: someone else"
    with pytest.raises(PreconditionFailedError) as e:
        await speaker_saga.prepare(_body(await _sha(previewed)), decisions_reach="org")
    assert e.value.extra["reason"] == "preview_stale"
    assert e.value.extra["added_rows"] == [{"namespace": "ops", "key": "drive://ops/synced"}]


async def test_a_kept_row_the_confirming_caller_is_not_shown_refuses_unnamed(
    previewed: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A kept row the confirming caller's listing leaves out, here one carrying a removal
    the caller does not hold, refuses the confirmation without being named, changed or
    not: a confirmation erases no row its caller cannot see. One deleted since is judged
    by the removals the record kept; one the erasure leaves refuses nothing."""

    async def unheld(org: str, targets: tuple[str, ...] | None) -> label_scope.LabelScope:
        return label_scope.LabelScope(targets=targets, unheld={"ops": (REMOVAL,)})

    async def withheld() -> int:
        plan = await speaker_added.plan(ORG, _scope())
        assert plan.stale == []
        return plan.withheld

    # Recorded before its head carried the removal: the head read now withholds it.
    _added(previewed, "ops", REMOVED)
    _texts(previewed)[("ops", REMOVED)] = LINE
    monkeypatch.setattr(label_scope, "_loader", unheld)
    assert await withheld() == 1
    with pytest.raises(PreconditionFailedError) as e:
        await speaker_saga.prepare(_body(await _sha(previewed)), decisions_reach="org")
    assert (e.value.extra["reason"], e.value.extra["added_rows"]) == ("preview_stale", [])
    assert REMOVED not in str(e.value) + json.dumps(e.value.extra)
    _texts(previewed)[("ops", REMOVED)] = "owner: someone else"
    assert await withheld() == 1
    # Deleted since, its recorded removal unheld; and the same row left by the erasure.
    del _texts(previewed)[("ops", REMOVED)]
    _added(previewed, "ops", REMOVED, reach_removed=[REMOVAL])
    assert await withheld() == 1
    _added(previewed, "ops", REMOVED, label="not_erased_outside", reach_removed=[REMOVAL])
    assert await withheld() == 0
    # A caller who holds the removal is told which row changed.
    _added(previewed, "ops", REMOVED, reach_removed=[REMOVAL])
    _texts(previewed)[("ops", REMOVED)] = "owner: someone else"
    monkeypatch.setattr(label_scope, "_loader", None)
    plan = await speaker_added.plan(ORG, _scope())
    assert (plan.stale, plan.withheld) == ([{"namespace": "ops", "key": REMOVED}], 0)


async def test_a_grant_that_could_not_be_read_refuses_retryably_not_as_stale(
    previewed: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A kept row whose namespace's grant could not be read refuses with a retryable 503,
    nothing stored: previewing again would not help, as `preview_stale` would say."""

    async def row_reach(org: str, ns: str, role: Any = None) -> bool | None:
        return None if ns == "ops" else True

    monkeypatch.setattr(authz, "row_reach", row_reach)
    with pytest.raises(BackendUnavailableError) as e:
        await speaker_saga.prepare(_body(await _sha(previewed)), decisions_reach="org")
    assert (e.value.extra["reason"], e.value.extra["retryable"]) == ("grants_unread", True)


def test_the_gate_is_the_comment_only_migration_of_its_number() -> None:
    [path] = (ROOT / "schemas" / "migrations").glob(f"{PERSON_ADDED_MIGRATION}_*.sql")
    assert path.name == f"{PERSON_ADDED_MIGRATION}_person_added_rows_gate.sql"
    lines = [ln.strip() for ln in path.read_text().splitlines() if ln.strip()]
    assert all(ln.startswith("--") for ln in lines)


async def test_a_confirmation_keeping_an_added_row_waits_for_the_rollout(
    previewed: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fleet_at(ch: Any, migration: int) -> bool:
        return False

    monkeypatch.setattr(machines, "fleet_at", fleet_at)
    with pytest.raises(OverloadedError) as e:
        await speaker_saga.prepare(_body(await _sha(previewed)), decisions_reach="org")
    assert e.value.extra == {"retry_after_s": 30, "reason": "rollout_incomplete"}


async def test_the_rollout_gate_asks_only_for_a_kept_or_left_out_added_row(
    world: World,
) -> None:
    asked = world.fleet  # type: ignore[attr-defined]
    await speaker_added.require_rollout(0, ())
    assert asked == []
    await speaker_added.require_rollout(1, ())
    # A leave-out alone is a stored key a build before the step cannot read.
    await speaker_added.require_rollout(0, ["ops/drive://ops/synced"])
    assert asked == [PERSON_ADDED_MIGRATION, PERSON_ADDED_MIGRATION]


async def test_a_caller_who_may_not_erase_an_unsearched_row_is_refused_unnamed(
    previewed: World,
) -> None:
    sha = await _sha(previewed)
    # A namespace admin's confirmation never writes past the namespaces searched.
    with pytest.raises(AuthInsufficientError) as e:
        await speaker_saga.prepare(_body(sha), decisions_reach="scope")
    assert "ops" not in str(e.value)
    # Nor does an org-wide admin's in a namespace it does not administer now.
    previewed.admin_of = {NS}  # type: ignore[attr-defined]
    with pytest.raises(AuthInsufficientError):
        await speaker_saga.prepare(_body(sha), decisions_reach="org")
    previewed.admin_of = {NS, "ops"}  # type: ignore[attr-defined]
    out = await speaker_saga.prepare(_body(sha), decisions_reach="org")
    assert parse_speaker_scope(out.scope_value).added_namespaces == ("ops",)


async def test_an_unread_grant_to_erase_an_unsearched_row_refuses_retryably(
    previewed: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Whether the confirming caller administers a namespace the preview did not search
    could not be read: a retryable 503 with nothing stored, never the 403 of a caller who
    does not administer it."""
    reach = authz.row_reach

    async def row_reach(org: str, ns: str, role: Role = Role.VIEWER) -> bool | None:
        return None if (ns, role) == ("ops", Role.ADMIN) else await reach(org, ns, role)

    monkeypatch.setattr(authz, "row_reach", row_reach)
    with pytest.raises(BackendUnavailableError) as e:
        await speaker_saga.prepare(_body(await _sha(previewed)), decisions_reach="org")
    assert (e.value.extra["reason"], e.value.extra["retryable"]) == ("grants_unread", True)


async def test_a_left_out_unsearched_row_asks_nothing_of_the_caller(previewed: World) -> None:
    previewed.admin_of = {NS}  # type: ignore[attr-defined]
    left = {**sw.request(preview_id=PREVIEW_ID), "added_left_out": ["ops/drive://ops/synced"]}
    body = _body(await _sha(previewed)).model_copy(update={"scope_value": json.dumps(left)})
    out = await speaker_saga.prepare(body, decisions_reach="scope")
    assert parse_speaker_scope(out.scope_value).added_namespaces == ()
    assert "added_sha256" not in json.loads(out.scope_value)  # it changes no added row
