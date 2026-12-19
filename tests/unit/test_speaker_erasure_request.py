"""A speaker `erasure.request` before anything is written: `speaker_saga.prepare` checks the
preview's hash, each selected document's turns against the preview, and the namespace's
entry cap, and stores the scope hashed; the request form refuses what the saga could not
finish.

A defect these fail on: a hash of another selection accepted, a selected document whose
person's turns changed erased without a new preview, another speaker's reply refused, a
narrowed document left out of `narrowed`, the person's own email stored as requester, a
clear identifier in the stored scope or the audit row, and a request a lone surrogate or
a blank name makes unfinishable reaching the saga.
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from pydantic import ValidationError as ModelError

from server.core.errors import PreconditionFailedError, ValidationError
from server.erasure.api.erasure import ErasureRequestInput
from server.erasure.app import handlers, speaker_entries, speaker_saga
from server.erasure.domain import speaker_match as sm
from server.erasure.domain.person_hash import person_hash
from server.erasure.domain.scopes import parse_speaker_scope
from server.knowledge.app import speaker_documents
from tests.unit import speaker_world as sw
from tests.unit.speaker_world import DEMO, NS, ORG, SHIP, World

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


def _turns(d: Any, *labels: str) -> list[str]:
    return [
        sm.turn_sha256(t.speaker, sm.turn_body(d.text, t))
        for t in d.turn_map.turns
        if t.speaker in labels
    ]


def _body(
    selection: dict[str, list[str]],
    turns: dict[str, list[str]],
    *,
    requester: str = "ops@acme.com",
    names: tuple[str, ...] = (),
    sha: str | None = None,
) -> ErasureRequestInput:
    req = sw.request(names=names, selection={NS: selection})
    req["preview_turns"] = {NS: turns}
    return ErasureRequestInput(
        org=ORG,
        scope_type="speaker",
        scope_value=json.dumps(req),
        requester=requester,
        preview_sha256=sha or sm.preview_sha256({NS: selection}, {NS: turns}),
    )


async def test_the_scope_is_stored_hashed_and_the_persons_own_email_as_its_hash(
    world: World,
) -> None:
    d = sw.meeting(PLANNING, [("Ana Ruiz", SHIP), ("Ben Ode", DEMO)])
    world.add(d)
    body = _body({PLANNING: ["Ana Ruiz"]}, {PLANNING: _turns(d, "Ana Ruiz")}, requester=sw.EMAIL)
    out = await speaker_saga.prepare(body, decisions_reach="org")
    assert sw.EMAIL not in out.scope_value and "Ana Ruiz" not in out.scope_value
    scope = parse_speaker_scope(out.scope_value)
    assert scope.hashed and scope.decisions_reach == "org"
    assert out.requester == f"person:{person_hash(ORG, 'email', sw.EMAIL)}"
    assert out.preview_sha256 == ""


async def test_a_hash_of_another_selection_is_a_preview_mismatch(world: World) -> None:
    body = _body({PLANNING: ["Ana Ruiz"]}, {}, sha="0" * 64)
    with pytest.raises(ValidationError) as e:
        await speaker_saga.prepare(body, decisions_reach="scope")
    assert e.value.extra.get("reason") == "preview_mismatch"


async def test_a_stored_scope_is_refused(world: World) -> None:
    body = ErasureRequestInput(
        org=ORG,
        scope_type="speaker",
        scope_value=sw.stored(sw.request()),
        requester="ops",
        preview_sha256=sm.preview_sha256({}, {}),
    )
    with pytest.raises(ValidationError, match="not a stored one"):
        await speaker_saga.prepare(body, decisions_reach="scope")


async def test_a_namespace_at_its_cap_refuses_before_any_document_is_read(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.active_counts[NS] = speaker_saga.settings.erasure_keep_out_max_entries
    loads: list[Any] = []

    async def load(*a: Any) -> dict[str, Any]:
        loads.append(a)
        return {}

    monkeypatch.setattr(speaker_documents, "load_current", load)
    with pytest.raises(PreconditionFailedError) as e:
        await speaker_saga.prepare(_body({}, {}), decisions_reach="scope")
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
    await speaker_saga.prepare(_body({}, {}), decisions_reach="scope")


async def test_an_edited_turn_of_the_person_is_stale_and_names_the_document(
    world: World,
) -> None:
    d = sw.meeting(PLANNING, [("Ana Ruiz", SHIP), ("Ben Ode", DEMO)])
    preview_turns = _turns(d, "Ana Ruiz")
    world.add(sw.meeting(PLANNING, [("Ana Ruiz", SHIP + " later"), ("Ben Ode", DEMO)], revision=3))
    with pytest.raises(PreconditionFailedError) as e:
        await speaker_saga.prepare(
            _body({PLANNING: ["Ana Ruiz"]}, {PLANNING: preview_turns}), decisions_reach="scope"
        )
    assert e.value.extra.get("reason") == "preview_stale"
    assert e.value.extra.get("documents") == [{"namespace": NS, "source_uri": PLANNING}]


async def test_another_speakers_reply_and_the_persons_new_turn_are_accepted(
    world: World,
) -> None:
    d = sw.meeting(PLANNING, [("Ana Ruiz", SHIP), ("Ben Ode", DEMO)])
    preview_turns = _turns(d, "Ana Ruiz")
    later = [("Ana Ruiz", SHIP), ("Ben Ode", DEMO), ("Ben Ode", "Fine"), ("Ana Ruiz", "Thanks")]
    world.add(sw.meeting(PLANNING, later, revision=3))
    await speaker_saga.prepare(
        _body({PLANNING: ["Ana Ruiz"]}, {PLANNING: preview_turns}), decisions_reach="scope"
    )


async def test_a_document_deleted_since_is_accepted_and_one_with_no_row_is_stale(
    world: World,
) -> None:
    d = sw.meeting(PLANNING, [("Ana Ruiz", SHIP)])
    world.add(d, deleted=True)
    gone = sw.meeting(STANDUP, [("Ana Ruiz", DEMO)])
    selection = {PLANNING: ["Ana Ruiz"], STANDUP: ["Ana Ruiz"]}
    turns = {PLANNING: _turns(d, "Ana Ruiz"), STANDUP: _turns(gone, "Ana Ruiz")}
    with pytest.raises(PreconditionFailedError) as e:
        await speaker_saga.prepare(_body(selection, turns), decisions_reach="scope")
    assert e.value.extra.get("documents") == [{"namespace": NS, "source_uri": STANDUP}]


async def test_narrowed_holds_the_deselected_documents_and_the_ones_with_a_name_left_out(
    world: World,
) -> None:
    both = sw.meeting(
        PLANNING,
        [("Ana Ruiz", SHIP), ("Ana R.", "The budget goes to the board"), ("Ben Ode", DEMO)],
    )
    whole = sw.meeting(STANDUP, [("Ana Ruiz", SHIP), ("Ben Ode", DEMO)])
    world.add(both, whole)
    selection = {PLANNING: ["Ana Ruiz"], STANDUP: ["Ana Ruiz"], SKIPPED: []}
    turns = {PLANNING: _turns(both, "Ana Ruiz"), STANDUP: _turns(whole, "Ana Ruiz")}
    out = await speaker_saga.prepare(
        _body(selection, turns, names=("Ana Ruiz", "Ana R.")), decisions_reach="scope"
    )
    narrowed = parse_speaker_scope(out.scope_value).narrowed[NS]
    assert narrowed == {
        PLANNING: (person_hash(ORG, "name", "Ana Ruiz"),),
        SKIPPED: (),
    }


def test_the_audit_subject_counts_the_identifiers_and_holds_their_hashes_only() -> None:
    body = _body({}, {}, names=("Ana Ruiz",))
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


@pytest.mark.parametrize("where", ["titles", "preview_turns", "selection"])
def test_an_address_holding_a_lone_surrogate_is_refused_at_request_time(where: str) -> None:
    bad = "zoom://acme/\ud800"
    req = sw.request(selection={NS: {bad: ["Ana Ruiz"]}} if where == "selection" else None)
    if where == "titles":
        req["titles"] = {NS: {bad: "retitle"}}
    if where == "preview_turns":
        req["preview_turns"] = {NS: {bad: []}}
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
