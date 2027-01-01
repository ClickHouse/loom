"""A speaker `erasure.request` before anything is written: `speaker_saga.prepare` reads the
preview record, checks the preview's hash against it with the request's edits applied,
each selected document's turns against the record, and the namespace's entry cap, and
stores the scope hashed; the request form refuses what the saga could not finish.

A defect these fail on: a hash of another selection accepted, a request with no record
(an earlier release's, or one more than 89 days old) accepted, an edit of a document the
preview did not list accepted, a selected document whose person's turns changed erased
without a new preview, another speaker's reply refused, a narrowed document left out of
`narrowed`, the person's own email, or a member id of theirs only the preview found,
stored or audited as requester, a clear identifier in the stored scope or the audit row,
a chat member id the preview found by the person's stored identity left out of the
scope or the audit row, and a request a lone surrogate or a blank name makes
unfinishable reaching the saga.
"""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError as ModelError

from server.auth import bearer
from server.auth.jwt import AuthInfo
from server.core.errors import BackendUnavailableError, PreconditionFailedError, ValidationError
from server.core.listed_names import quoted_name
from server.erasure.api.erasure import ErasureRequestInput
from server.erasure.app import handlers, speaker_entries, speaker_saga
from server.erasure.domain import speaker_match as sm
from server.erasure.domain.person_hash import person_hash
from server.erasure.domain.scopes import MAX_IDENTIFIERS, parse_speaker_scope
from server.erasure.store import ledger as erasure_ledger
from server.erasure.store import speaker_items
from server.knowledge.app import speaker_documents
from server.knowledge.app.speaker_documents import LoadedDoc
from server.knowledge.domain.discussion import Participant
from server.observability.event_args import bounded_error
from server.operations.base import Role
from server.settings import settings
from server.transport import gates, http
from tests.unit import speaker_world as sw
from tests.unit.speaker_world import DEMO, NS, ORG, PREVIEW_ID, SHIP, World

TRACKER_UID = "a0000001-aaaa-4aaa-8aaa-000000000001"  # a tracker user id

PLANNING = "zoom://acme/meetings/planning"
STANDUP = "zoom://acme/meetings/standup"
SKIPPED = "zoom://acme/meetings/skipped"


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> World:
    w = World().install(monkeypatch)

    async def active_count(org: str, ns: str) -> int:
        return w.active_counts.get(ns, 0)

    monkeypatch.setattr(speaker_entries, "active_count", active_count)
    return w


def _sha(world: World, edits: dict[str, list[str]], ns: str = NS) -> str:
    """The preview's hash of the record `world` holds for `ns`, `edits` applied."""
    selection: dict[str, list[str]] = {}
    turns: dict[str, list[str]] = {}
    for (pid, kind, n, uri), value in world.item_store.items():
        if (pid, kind, n) != (PREVIEW_ID, speaker_items.PREVIEW_DOC, ns):
            continue
        doc = json.loads(value)
        names = list(doc["matched"])
        if uri in edits:
            names = sorted({sm.label_hash(ORG, x) for x in edits[uri]} & set(names))
        selection[uri] = names
        if names:
            turns[uri] = [t["hash"] for t in doc["turns"]]
    return sm.preview_sha256({ns: sm.preview_namespace_sha256(selection, turns)})


def _body(
    world: World,
    edits: dict[str, list[str]] | None = None,
    *,
    requester: str = "ops@acme.com",
    names: tuple[str, ...] = (),
    sha: str | None = None,
    preview_id: str = PREVIEW_ID,
) -> ErasureRequestInput:
    edits = edits or {}
    req = sw.request(names=names, selection={NS: edits}, preview_id=preview_id)
    return ErasureRequestInput(
        org=ORG,
        scope_type="speaker",
        scope_value=json.dumps(req),
        requester=requester,
        preview_sha256=sha or _sha(world, edits),
    )


async def test_the_scope_is_stored_hashed_and_the_persons_own_email_as_its_hash(
    world: World,
) -> None:
    d = sw.meeting(PLANNING, [("Ana Ruiz", SHIP), ("Ben Ode", DEMO)])
    world.add(d)
    world.preview(d)
    out = await speaker_saga.prepare(_body(world, requester=sw.EMAIL), decisions_reach="org")
    assert sw.EMAIL not in out.scope_value and "Ana Ruiz" not in out.scope_value
    scope = parse_speaker_scope(out.scope_value)
    assert scope.hashed and scope.decisions_reach == "org"
    assert scope.preview_id == PREVIEW_ID and not any(scope.selection.values())
    assert out.requester == f"person:{person_hash(ORG, 'email', sw.EMAIL)}"
    assert out.preview_sha256 == ""


async def test_a_hash_of_another_selection_is_a_preview_mismatch(world: World) -> None:
    d = sw.meeting(PLANNING, [("Ana Ruiz", SHIP)])
    world.add(d)
    world.preview(d)
    for body in (
        _body(world, sha="0" * 64),
        # The hash of every name selected, sent with the document left out.
        _body(world, {PLANNING: []}, sha=_sha(world, {})),
    ):
        with pytest.raises(ValidationError) as e:
            await speaker_saga.prepare(body, decisions_reach="scope")
        assert e.value.extra.get("reason") == "preview_mismatch"


async def test_an_edit_of_a_document_the_preview_did_not_list_is_a_preview_mismatch(
    world: World,
) -> None:
    world.preview()
    with pytest.raises(ValidationError) as e:
        await speaker_saga.prepare(_body(world, {SKIPPED: []}), decisions_reach="scope")
    assert e.value.extra.get("reason") == "preview_mismatch"


async def test_a_record_missing_one_namespace_is_a_preview_mismatch(world: World) -> None:
    world.preview()
    req = sw.request(namespaces=(NS, "ops"), preview_id=PREVIEW_ID)
    body = ErasureRequestInput(
        org=ORG,
        scope_type="speaker",
        scope_value=json.dumps(req),
        requester="ops",
        preview_sha256=_sha(world, {}),
    )
    with pytest.raises(ValidationError) as e:
        await speaker_saga.prepare(body, decisions_reach="scope")
    assert e.value.extra.get("reason") == "preview_mismatch"


async def test_with_no_record_the_preview_is_stale_naming_the_edits_with_names(
    world: World,
) -> None:
    """A record past its TTL, or a preview an earlier build took."""
    edits = {PLANNING: ["Ana Ruiz"], STANDUP: []}
    with pytest.raises(PreconditionFailedError) as e:
        await speaker_saga.prepare(_body(world, edits, sha="0" * 64), decisions_reach="scope")
    assert e.value.extra.get("reason") == "preview_stale"
    assert e.value.extra.get("documents") == [{"namespace": NS, "source_uri": PLANNING}]


# Fails when a confirmation trusts a record its saga may not copy before the TTL ends it.
async def test_a_record_too_close_to_its_ttl_is_stale(world: World) -> None:
    d = sw.meeting(PLANNING, [("Ana Ruiz", SHIP)])
    world.add(d)
    world.preview(d, age=speaker_items.PREVIEW_CONFIRMABLE)
    with pytest.raises(PreconditionFailedError) as e:
        await speaker_saga.prepare(_body(world), decisions_reach="scope")
    assert e.value.extra.get("reason") == "preview_stale"


# Fails when a confirmation reads a namespace's record again to judge the turns.
async def test_each_namespaces_record_is_read_once(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    d = sw.meeting(PLANNING, [("Ana Ruiz", SHIP)])
    world.add(d)
    world.preview(d)
    read = speaker_items.read_preview
    reads: list[str] = []

    async def read_once(org: str, preview_id: str, ns: str, **kw: Any) -> Any:
        reads.append(ns)
        return await read(org, preview_id, ns, **kw)

    monkeypatch.setattr(speaker_items, "read_preview", read_once)
    await speaker_saga.prepare(_body(world), decisions_reach="scope")
    assert reads == [NS]


async def test_an_earlier_releases_request_is_stale_naming_every_selected_document(
    world: World,
) -> None:
    world.preview(sw.meeting(PLANNING, [("Ana Ruiz", SHIP)]))
    selection = {PLANNING: ["Ana Ruiz"], STANDUP: ["Ana Ruiz"], SKIPPED: []}
    body = _body(world, selection, sha="0" * 64, preview_id="")
    with pytest.raises(PreconditionFailedError) as e:
        await speaker_saga.prepare(body, decisions_reach="scope")
    assert e.value.extra.get("reason") == "preview_stale"
    # A preview from the same client builds the same request: the message names the way out.
    assert "Reload the dashboard, or upgrade the Loom CLI or SDK" in e.value.message
    assert e.value.extra.get("documents") == [
        {"namespace": NS, "source_uri": PLANNING},
        {"namespace": NS, "source_uri": STANDUP},
    ]


async def test_an_earlier_releases_turn_hashes_are_not_read(world: World) -> None:
    d = sw.meeting(PLANNING, [("Ana Ruiz", SHIP)])
    world.add(d)
    world.preview(d)
    body = _body(world)
    req = json.loads(body.scope_value)
    req["preview_turns"] = {NS: {PLANNING: ["0" * 64]}}
    with_turns = body.model_copy(update={"scope_value": json.dumps(req)})
    out = await speaker_saga.prepare(with_turns, decisions_reach="scope")
    assert (
        out.scope_value == (await speaker_saga.prepare(body, decisions_reach="scope")).scope_value
    )


async def test_a_stored_scope_is_refused(world: World) -> None:
    body = ErasureRequestInput(
        org=ORG,
        scope_type="speaker",
        scope_value=sw.stored(sw.request(preview_id=PREVIEW_ID)),
        requester="ops",
        preview_sha256="0" * 64,
    )
    with pytest.raises(ValidationError, match="not a stored one"):
        await speaker_saga.prepare(body, decisions_reach="scope")


async def test_a_namespace_at_its_cap_refuses_before_any_document_is_read(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.active_counts[NS] = speaker_saga.settings.erasure_keep_out_max_entries
    d = sw.meeting(PLANNING, [("Ana Ruiz", SHIP)])
    world.add(d)
    world.preview(d)
    read = speaker_documents.load_current
    loads: list[Any] = []

    async def load(*a: Any) -> Any:
        loads.append(a)
        return await read(*a)

    monkeypatch.setattr(speaker_documents, "load_current", load)
    with pytest.raises(PreconditionFailedError) as e:
        await speaker_saga.prepare(_body(world), decisions_reach="scope")
    assert e.value.extra.get("reason") == "suppressions_full"
    # The refusal names the namespace and the setting an admin raises.
    assert e.value.extra.get("namespace") == NS
    assert e.value.extra.get("setting") == "erasure_keep_out_max_entries"
    assert "erasure_keep_out_max_entries" in e.value.message
    assert loads == []
    # Raised one above the namespace's entries, the same request is prepared.
    monkeypatch.setattr(
        speaker_saga.settings, "erasure_keep_out_max_entries", world.active_counts[NS] + 1
    )
    await speaker_saga.prepare(_body(world), decisions_reach="scope")
    assert loads


@pytest.mark.parametrize(
    ("name", "kept_start"),
    [
        ("team", "'…' already keeps"),
        ("team' corp", "'…' already keeps"),
        ("team\ncorp", "'…' already keeps"),
        ("team" * 600, "(name not shown) already keeps"),
    ],
    ids=["plain", "quote-mark", "line-feed", "past-the-bound"],
)
async def test_the_refusal_at_the_cap_names_the_namespace_as_a_quoted_name(
    world: World, name: str, kept_start: str
) -> None:
    """Fails when the refusal of a namespace at its cap starts with the namespace's name
    outside `quoted_name`: the name is whole between quotes with its escapes, or
    `(name not shown)`, so the message is one line and the error text of the request's
    ledger row (`bounded_error`) holds no part of the name. `detail.namespace` is the
    name as sent."""
    world.active_counts[name] = speaker_saga.settings.erasure_keep_out_max_entries
    body = ErasureRequestInput(
        org=ORG,
        scope_type="speaker",
        scope_value=json.dumps(sw.request(namespaces=[name], preview_id=PREVIEW_ID)),
        requester="ops@acme.com",
        preview_sha256="0" * 64,
    )
    with pytest.raises(PreconditionFailedError) as e:
        await speaker_saga.prepare(body, decisions_reach="scope")
    assert e.value.extra.get("reason") == "suppressions_full"
    assert e.value.extra.get("namespace") == name
    assert e.value.message.startswith(quoted_name(name) + " already keeps")
    assert "\n" not in e.value.message
    kept = bounded_error(e.value)[1]
    assert kept.startswith(kept_start) and "corp" not in kept


async def test_an_edited_turn_of_the_person_is_stale_and_names_the_document(
    world: World,
) -> None:
    world.preview(sw.meeting(PLANNING, [("Ana Ruiz", SHIP), ("Ben Ode", DEMO)]))
    world.add(sw.meeting(PLANNING, [("Ana Ruiz", SHIP + " later"), ("Ben Ode", DEMO)], revision=3))
    with pytest.raises(PreconditionFailedError) as e:
        await speaker_saga.prepare(_body(world), decisions_reach="scope")
    assert e.value.extra.get("reason") == "preview_stale"
    assert e.value.extra.get("documents") == [{"namespace": NS, "source_uri": PLANNING}]


async def test_another_speakers_reply_and_the_persons_new_turn_are_accepted(
    world: World,
) -> None:
    world.preview(sw.meeting(PLANNING, [("Ana Ruiz", SHIP), ("Ben Ode", DEMO)]))
    later = [("Ana Ruiz", SHIP), ("Ben Ode", DEMO), ("Ben Ode", "Fine"), ("Ana Ruiz", "Thanks")]
    world.add(sw.meeting(PLANNING, later, revision=3))
    await speaker_saga.prepare(_body(world), decisions_reach="scope")


async def test_a_document_deleted_or_purged_since_is_accepted(world: World) -> None:
    """Fails when a source's removal of the person's passage refuses the confirmation:
    the passage is gone, whether a deleted head still holds it or no row does."""
    d = sw.meeting(PLANNING, [("Ana Ruiz", SHIP)])
    gone = sw.meeting(STANDUP, [("Ana Ruiz", DEMO)])
    world.preview(d, gone)
    world.add(d, deleted=True)
    await speaker_saga.prepare(_body(world), decisions_reach="scope")


async def test_narrowed_holds_the_deselected_documents_and_the_ones_with_a_name_left_out(
    world: World,
) -> None:
    both = sw.meeting(
        PLANNING,
        [("Ana Ruiz", SHIP), ("Ana R.", "The budget goes to the board"), ("Ben Ode", DEMO)],
    )
    whole = sw.meeting(STANDUP, [("Ana Ruiz", SHIP), ("Ben Ode", DEMO)])
    skipped = sw.meeting(SKIPPED, [("Ana Ruiz", DEMO)])
    world.add(both, whole)
    names = ("Ana Ruiz", "Ana R.")
    edits = {PLANNING: ["Ana Ruiz"], SKIPPED: []}
    world.preview(both, whole, skipped, names=names, selected=edits)
    out = await speaker_saga.prepare(_body(world, edits, names=names), decisions_reach="scope")
    narrowed = parse_speaker_scope(out.scope_value).narrowed[NS]
    assert narrowed == {
        PLANNING: (person_hash(ORG, "name", "Ana Ruiz"),),
        SKIPPED: (),
    }


def _slack_thread(uri: str) -> LoadedDoc:
    """A Slack thread where member U07 speaks as Ana Ruiz with no email stored."""
    d = sw.meeting(
        uri, [("Ana Ruiz", SHIP), ("Ben Ode", DEMO)], (Participant("Ana Ruiz", "", "U07"), sw.BEN)
    )
    turn_map = replace(d.turn_map, kind="chat", item_type="slack_thread")
    return replace(d, turn_map=turn_map, item_type="slack_thread")


def _tracker_issue(uri: str) -> LoadedDoc:
    """A tracker issue the user TRACKER_UID opened as Ana Ruiz with no email stored."""
    ana = Participant("Ana Ruiz", "", TRACKER_UID, store_kind="linear")
    ben = Participant("Ben Ode", "", "b0000002-bbbb-4bbb-8bbb-000000000002", store_kind="linear")
    d = sw.meeting(uri, [("Ana Ruiz", SHIP), ("Ben Ode", DEMO)], (ana, ben))
    turn_map = replace(d.turn_map, kind="chat", item_type="issue_thread")
    return replace(d, turn_map=turn_map, item_type="issue_thread")


def _sent(
    world: World, slack_ids: tuple[str, ...] = (), upstream_ids: tuple[str, ...] = ()
) -> ErasureRequestInput:
    req = sw.request(slack_ids=slack_ids, upstream_ids=upstream_ids, preview_id=PREVIEW_ID)
    return ErasureRequestInput(
        org=ORG,
        scope_type="speaker",
        scope_value=json.dumps(req),
        requester="ops@acme.com",
        preview_sha256=_sha(world, {}),
    )


async def test_a_member_id_found_by_identity_joins_the_scope_the_request_names_without(
    world: World,
) -> None:
    """Fails when a confirmation judges the thread without the id the preview found by the
    person's stored identity (its turns would read as changed), or stores the scope
    without it, so the erasure would leave the thread's turns in place."""
    d = _slack_thread(PLANNING)
    world.add(d)
    world.preview(d, identified=["U07"])
    out = await speaker_saga.prepare(_body(world), decisions_reach="scope")
    scope = parse_speaker_scope(out.scope_value)
    assert scope.slack_user_ids == (person_hash(ORG, "slack_id", "U07"),)
    assert "U07" not in out.scope_value


async def test_a_requester_who_is_a_member_id_the_preview_found_is_stored_as_its_hash(
    world: World,
) -> None:
    """Fails when the requester is compared with the ids the request names alone: the
    person's own member id, which only the preview found, would be stored and audited in
    clear beside a scope that holds it as a hash."""
    d = _slack_thread(PLANNING)
    world.add(d)
    world.preview(d, identified=["U07"])
    body = _body(world, requester="U07")
    out = await speaker_saga.prepare(body, decisions_reach="scope")
    stored = f"person:{person_hash(ORG, 'slack_id', 'U07')}"
    assert out.requester == stored
    assert speaker_saga.request_audit_subject(body, None)["requester"] == stored


async def test_the_audit_row_names_the_member_ids_the_preview_found_by_identity(
    world: World,
) -> None:
    """Fails when the audit row counts and hashes the request's ids alone: a search of the
    audit rows by the member's hash would miss the erasure whose stored scope holds it."""
    d = _slack_thread(PLANNING)
    world.add(d)
    world.preview(d, identified=["U07"])
    body = _body(world)
    await speaker_saga.prepare(body, decisions_reach="scope")
    subject = speaker_saga.request_audit_subject(body, None)
    found = person_hash(ORG, "slack_id", "U07")
    assert subject["person_sha256"] == sorted([person_hash(ORG, "email", sw.EMAIL), found])
    assert json.loads(subject["scope"])["identifiers"]["slack_user_ids"] == 1
    assert "U07" not in json.dumps(subject)


def test_the_audit_row_an_http_call_writes_names_a_member_id_the_preview_found(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the handler or a gate hands `prepare` a copy of the request the audit row
    is built from: `prepare` leaves the found ids on the object it is given, so the row the
    call writes would name fewer member ids than the scope the ledger stores."""
    d = _slack_thread(PLANNING)
    world.add(d)
    world.preview(d, identified=["U07"])
    stored: list[ErasureRequestInput] = []
    rows: list[dict[str, Any]] = []

    async def _scope(*_a: Any) -> str:
        return "scope"

    async def _none(*_a: Any, **_k: Any) -> None:
        return None

    async def _run(input: ErasureRequestInput, **_k: Any) -> str:
        stored.append(input)
        return sw.ERASURE_ID

    async def _audit(**kw: Any) -> None:
        rows.append(kw)

    async def _admit(_op: Any, _response: Any, call: Any, _payload: Any) -> gates.Target:
        call.identity.update(org=ORG, namespace="-")  # as `http._authorize` fills them
        return gates.Target(org=ORG, namespace="", named_namespace="", register_namespace="")

    principal = AuthInfo(
        subject="ops", org=ORG, namespaces=(NS,), roles=(Role.ADMIN,), is_service_account=False
    )
    monkeypatch.setattr(settings, "auth_required", True)
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)
    monkeypatch.setattr(bearer, "authenticate_token", AsyncMock(return_value=principal))
    monkeypatch.setattr(http, "_authorize", _admit)
    monkeypatch.setattr(http, "_rate_limit", lambda *a, **k: None)
    monkeypatch.setattr(http, "_emit_event", lambda *a, **k: None)
    monkeypatch.setattr(speaker_saga, "authorize", _scope)
    monkeypatch.setattr(handlers, "run_erasure_detached", _run)
    monkeypatch.setattr(erasure_ledger, "fetch_request_status", _none)
    monkeypatch.setattr("server.transport._common.emit_op_audit", _audit)
    monkeypatch.setattr("server.transport._common.emit_budget_violation", _none)
    app = FastAPI()
    app.include_router(http.build_router())
    body = _body(world).model_dump(mode="json", exclude_defaults=True)
    r = TestClient(app).post(
        "/v1/erasure.request", json=body, headers={"Authorization": "Bearer t"}
    )
    assert r.status_code == 200, r.text
    found = person_hash(ORG, "slack_id", "U07")
    assert found in parse_speaker_scope(stored[0].scope_value).slack_user_ids
    assert [row["subject"]["person_sha256"] for row in rows] == [
        sorted([person_hash(ORG, "email", sw.EMAIL), found])
    ]


async def test_a_started_erasure_answers_its_id_when_its_row_cannot_be_read(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a failed read of the request time, once the saga runs, loses its id."""
    world.preview()
    monkeypatch.setattr(speaker_saga, "authorize", AsyncMock(return_value="scope"))
    monkeypatch.setattr(handlers, "run_erasure_detached", AsyncMock(return_value=sw.ERASURE_ID))
    down = AsyncMock(side_effect=BackendUnavailableError("ClickHouse is down"))
    monkeypatch.setattr(erasure_ledger, "fetch_request_status", down)
    before = datetime.now(UTC)
    out = await handlers.handle_erasure_request(_body(world))
    assert (out.erasure_id, out.status, out.steps) == (sw.ERASURE_ID, "in_progress", [])
    assert before <= out.requested_at <= datetime.now(UTC)
    down.assert_awaited_once()


async def test_another_namespaces_found_ids_are_not_read(world: World) -> None:
    world.preview()
    world.preview(ns="ops", identified=["U07"])
    out = await speaker_saga.prepare(_body(world), decisions_reach="scope")
    assert parse_speaker_scope(out.scope_value).slack_user_ids == ()


async def test_member_ids_sent_and_found_past_what_one_erasure_takes_are_refused(
    world: World,
) -> None:
    found = [f"U{i:02d}" for i in range(MAX_IDENTIFIERS)]
    world.preview(identified=found)
    # An id both sent and found counts once.
    out = await speaker_saga.prepare(_sent(world, ("U00",)), decisions_reach="scope")
    assert len(parse_speaker_scope(out.scope_value).slack_user_ids) == MAX_IDENTIFIERS
    with pytest.raises(ValidationError, match=f"more than {MAX_IDENTIFIERS}"):
        await speaker_saga.prepare(_sent(world, ("U99",)), decisions_reach="scope")


async def test_a_user_id_found_by_identity_joins_the_scope_and_the_audit_row(
    world: World,
) -> None:
    """Fails when a confirmation adds only the member ids its preview found: the issue
    would read as changed for want of its author's id, or the stored scope and its keep-out
    entry would not hold that id, so the erasure would leave the author's turns and a
    later sync would store them again; or when the audit row leaves the id out."""
    d = _tracker_issue(PLANNING)
    world.add(d)
    world.preview(d, identified_uids=[f"linear:{TRACKER_UID}"])
    body = _body(world)
    out = await speaker_saga.prepare(body, decisions_reach="scope")
    found = person_hash(ORG, "uid", f"linear:{TRACKER_UID}")
    scope = parse_speaker_scope(out.scope_value)
    assert (scope.upstream_ids, scope.slack_user_ids) == ((found,), ())
    assert TRACKER_UID not in out.scope_value
    subject = speaker_saga.request_audit_subject(body, None)
    assert subject["person_sha256"] == sorted([person_hash(ORG, "email", sw.EMAIL), found])
    assert json.loads(subject["scope"])["identifiers"]["upstream_ids"] == 1


async def test_upstream_ids_sent_and_found_past_what_one_erasure_takes_are_refused(
    world: World,
) -> None:
    found = [f"linear:a0000001-aaaa-4aaa-8aaa-{i:012d}" for i in range(MAX_IDENTIFIERS)]
    world.preview(identified_uids=found)
    # An id both sent and found counts once.
    out = await speaker_saga.prepare(
        _sent(world, upstream_ids=(found[0],)), decisions_reach="scope"
    )
    assert len(parse_speaker_scope(out.scope_value).upstream_ids) == MAX_IDENTIFIERS
    with pytest.raises(ValidationError, match=f"upstream ids sent .* more than {MAX_IDENTIFIERS}"):
        await speaker_saga.prepare(
            _sent(world, upstream_ids=("github:octo",)), decisions_reach="scope"
        )


async def test_a_record_too_old_to_confirm_adds_no_found_id_and_reads_as_stale(
    world: World,
) -> None:
    """Fails when the ids of a record past what a confirmation takes still join the
    request: it would be refused for its member ids rather than sent back to preview."""
    found = [f"U{i:02d}" for i in range(MAX_IDENTIFIERS)]
    world.preview(identified=found, age=speaker_items.PREVIEW_CONFIRMABLE)
    with pytest.raises(PreconditionFailedError) as e:
        await speaker_saga.prepare(_sent(world, ("U99",)), decisions_reach="scope")
    assert e.value.extra.get("reason") == "preview_stale"


def test_the_audit_subject_counts_the_identifiers_and_holds_their_hashes_only() -> None:
    body = _body(World(), names=("Ana Ruiz",), sha="0" * 64)
    subject = speaker_saga.request_audit_subject(body, None)
    assert json.loads(subject["scope"])["identifiers"] == {
        "emails": 1,
        "slack_user_ids": 0,
        "speaker_names": 1,
    }
    assert subject["person_sha256"] == [person_hash(ORG, "email", sw.EMAIL)]
    assert sw.EMAIL not in json.dumps(subject) and "Ana Ruiz" not in json.dumps(subject)


def test_the_audit_subject_counts_two_spellings_of_one_identifier_once() -> None:
    """As the stored scope, erasure.status and erasure.list do: they count distinct hashes."""
    req = sw.request(emails=("Ana@acme.com", sw.EMAIL), names=("Ana Ruiz", "ana  ruiz"))
    body = ErasureRequestInput(
        org=ORG,
        scope_type="speaker",
        scope_value=json.dumps(req),
        requester="ops",
        preview_sha256="0" * 64,
    )
    subject = speaker_saga.request_audit_subject(body, None)
    assert json.loads(subject["scope"])["identifiers"] == {
        "emails": 1,
        "slack_user_ids": 0,
        "speaker_names": 1,
    }
    assert subject["person_sha256"] == [person_hash(ORG, "email", sw.EMAIL)]


@pytest.mark.parametrize("where", ["titles", "selection"])
def test_an_address_holding_a_lone_surrogate_is_refused_at_request_time(where: str) -> None:
    bad = "zoom://acme/\ud800"
    req = sw.request(selection={NS: {bad: ["Ana Ruiz"]}} if where == "selection" else None)
    if where == "titles":
        req["titles"] = {NS: {bad: "retitle"}}
    body = ErasureRequestInput(
        org=ORG,
        scope_type="speaker",
        scope_value=json.dumps(req),
        requester="ops",
        preview_sha256="0" * 64,
    )
    with pytest.raises(ValidationError, match="lone surrogate"):
        handlers._require_encodable_names(body)


@pytest.mark.parametrize(
    "req",
    [
        {"namespaces": [NS], "identifiers": {"speaker_names": ["  "]}},
        {
            "namespaces": [NS],
            "identifiers": {"emails": [sw.EMAIL]},
            "selection": {NS: {PLANNING: [" "]}},
        },
    ],
    ids=["blank_name", "blank_selected_name"],
)
def test_a_name_that_normalizes_to_blank_is_refused(req: dict[str, Any]) -> None:
    with pytest.raises(ModelError, match="blank"):
        ErasureRequestInput(
            org=ORG,
            scope_type="speaker",
            scope_value=json.dumps(req),
            requester="ops",
            preview_sha256="0" * 64,
        )


async def test_the_person_keys_the_preview_recorded_are_stored_in_the_scope(world: World) -> None:
    """The keys are read from the record's one namespace-less row and stored sorted, and
    no saga item holds them."""
    d = sw.meeting(PLANNING, [("Ana Ruiz", SHIP)])
    world.add(d)
    world.preview(d, person_keys=["k2", "k1"])
    out = await speaker_saga.prepare(_body(world), decisions_reach="scope")
    assert parse_speaker_scope(out.scope_value).person_keys == ("k1", "k2")
    assert not [k for k in world.item_store if k[0] != PREVIEW_ID]


async def test_a_record_whose_upstream_ids_name_no_record_stores_no_key(world: World) -> None:
    d = sw.meeting(PLANNING, [("Ana Ruiz", SHIP)])
    world.add(d)
    world.preview(d, person_keys=[])
    out = await speaker_saga.prepare(_body(world), decisions_reach="scope")
    assert json.loads(out.scope_value)["person_keys"] == []
    assert parse_speaker_scope(out.scope_value).person_keys == ()


@pytest.mark.parametrize("fleet_ready", [True, False])
async def test_a_record_without_person_keys_is_refused_stale_before_the_rollout_wait(
    world: World, fleet_ready: bool
) -> None:
    """An earlier build's preview wrote no person-keys row, and the upstream ids' keys can
    no longer be computed: the request is refused as a gone record is, before any wait for
    the fleet, and writes nothing."""
    d = sw.meeting(PLANNING, [("Ana Ruiz", SHIP)])
    world.add(d)
    world.preview(d, person_keys=None)
    if not fleet_ready:
        world.fleet_runs = 0
    with pytest.raises(PreconditionFailedError) as e:
        await speaker_saga.prepare(_body(world), decisions_reach="scope")
    assert e.value.extra.get("reason") == "preview_stale"
    assert e.value.message == speaker_saga._RECORD_GONE
    assert world.calls == [] and world.entries == {}
