"""A private note is saved only by a call a transport addressed to the person's own namespace:
who it is for, what the tag that marks it is worth, and what a refusal says."""

from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path
from typing import Any

import pytest
from loom import Agent
from loom._not_applied import check_applied
from loom.errors import NotAppliedError, PrivateNotKept

from server.auth import reach as audience
from server.auth import service_accounts
from server.auth.authz import Role
from server.auth.context import set_current_auth
from server.auth.jwt import AuthInfo
from server.auth.personal_namespace import AbsorbUnlanded, PersonalNamespaceBusy
from server.core import request_work
from server.core.errors import (
    BackendUnavailableError,
    KeyInUseError,
    LoomServerError,
    OverloadedError,
    PrivateUnavailableError,
)
from server.memory.api.models_crud import MemorySetInput
from server.memory.app import private_echo, private_notes, write
from server.memory.domain.trust import fold_principal, subject_of
from server.operations.toolsets import op_toolsets
from server.settings import settings
from server.transport.mcp_tools import without_private

ORG, TEAM, HOME, ANN = "acme", "payments", "personal-ann", "ann@acme.test"


def _save(**more: Any) -> MemorySetInput:
    at = {"org": ORG, "namespace": HOME, "agent": "helper", "memory_key": "k", "value": "v"}
    return MemorySetInput(**{**at, "private": True, **more})


def _held(monkeypatch: pytest.MonkeyPatch, *rows: dict[str, Any]) -> None:
    async def heads(*_: Any, **__: Any) -> list[dict[str, Any]]:
        return list(rows)

    monkeypatch.setattr(private_notes.store, "heads", heads)


def _addressed(monkeypatch: pytest.MonkeyPatch, session: str = "") -> None:
    to = private_notes.Addressed(HOME, TEAM, ANN, ORG, session)
    monkeypatch.setattr(private_notes, "addressed", lambda: to)


def test_private_without_address_is_refused() -> None:
    """A worker or an in-process caller passed no transport, so nothing says whose note it
    is: refused before any read, in whatever namespace it names."""
    with pytest.raises(PrivateUnavailableError) as refused:
        asyncio.run(write._handle_memory_set(_save(namespace=TEAM)))
    assert refused.value.extra["why"] == "not_addressed"


@pytest.mark.parametrize(
    ("actor", "kind", "person"),
    [
        (f"human:{ANN}", "", ANN),
        ("process:sa:ann-hook", service_accounts.PERSONAL_AGENT_KIND, ANN),
        # Ann made it, and it writes as itself: her notes are not its session's.
        ("process:sa:release-bot", "service_account", ""),
        ("process:sa:gone", "", ""),
        ("process:extraction-worker", "", ""),
        ("", "", ""),
    ],
)
def test_the_person_behind_a_stored_row(
    monkeypatch: pytest.MonkeyPatch, actor: str, kind: str, person: str
) -> None:
    """A token revoked since the row was written still names its person."""

    async def row(org: str, subject: str, *, ch: Any = None) -> dict[str, Any] | None:
        made = {"created_by": ANN, "inherit_creator_grants": True, "revoked_at": "yesterday"}
        return {**made, "kind": kind} if kind else None

    async def none_like(org: str, folded: str) -> list[str]:
        return []

    monkeypatch.setattr(service_accounts, "_creator_row", row)
    monkeypatch.setattr(service_accounts, "_subjects_like", none_like)
    assert asyncio.run(private_echo.person_of(ORG, subject_of(actor))) == person
    if kind:  # whoever asks what the account may do gets no revoked one
        subject = actor.removeprefix("process:")
        assert asyncio.run(service_accounts.read_sa_creator(ORG, subject)) is None


@pytest.mark.parametrize("token", ["sa:Ann's Laptop-1a2b3c", "sa:Γιώργος-1a2b3c"])
def test_a_runs_actor_names_its_token_in_any_case(
    monkeypatch: pytest.MonkeyPatch, token: str
) -> None:
    async def row(org: str, subject: str, *, ch: Any = None) -> dict[str, Any] | None:
        made = {"created_by": ANN, "kind": service_accounts.PERSONAL_AGENT_KIND, "revoked_at": None}
        return made if subject == token else None

    async def like(org: str, folded: str) -> list[str]:
        return ["sa:Ωmega-000000", token]

    monkeypatch.setattr(service_accounts, "_creator_row", row)
    monkeypatch.setattr(service_accounts, "_subjects_like", like)
    subject = subject_of(fold_principal(f"process:{token}"))
    assert subject != token and asyncio.run(private_echo.person_of(ORG, subject)) == ANN


def test_an_unread_registry_is_an_unread_note(monkeypatch: pytest.MonkeyPatch) -> None:
    async def down(*_: Any, **__: Any) -> None:
        raise OSError("no route")

    monkeypatch.setattr(service_accounts, "_creator_row", down)
    with pytest.raises(private_echo.PrivateNotesUnread):
        asyncio.run(private_echo.person_of(ORG, "sa:ann-hook"))


def test_an_address_of_another_namespace_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    _addressed(monkeypatch)
    with pytest.raises(PrivateUnavailableError):
        asyncio.run(private_notes.as_note(_save(namespace=TEAM)))


@pytest.mark.parametrize("why", sorted(private_notes._REFUSED))
def test_every_refusal_starts_and_ends_as_ruled(why: str) -> None:
    said = private_notes.refusal(why, home=HOME, team=TEAM, key="k")
    assert said.startswith("Not saved. ") and "{" not in said
    assert said.endswith("Do not save it to the team instead; tell the user.")


def test_the_dashboard_drops_the_step_meant_for_an_agent() -> None:
    """The Add memory dialog shows a refusal less its last sentence, which it finds by its text."""
    dialog = Path(__file__).resolve().parents[2] / "frontend/src/flows/AddMemoryDialog.tsx"
    step = re.search(r'const FOR_AGENTS = "(.+)";', dialog.read_text(encoding="utf-8"))
    assert step and private_notes.refusal("busy").endswith(f"second.{step[1]}")


@pytest.mark.parametrize(
    ("raised", "answered", "wait", "said"),
    [
        (PersonalNamespaceBusy("personal-ann"), OverloadedError, 1, "busy"),
        (AbsorbUnlanded(ORG), BackendUnavailableError, 60, "absorb"),
    ],
)
def test_a_home_not_made_yet_says_why(
    monkeypatch: pytest.MonkeyPatch,
    raised: Exception,
    answered: type[LoomServerError],
    wait: int,
    said: str,
) -> None:
    """Another request making the namespace clears in a second; an absorb that brings the
    org may take hours."""

    async def no_home(*_: Any, **__: Any) -> None:
        return None

    async def provision(*_: Any) -> None:
        raise raised

    monkeypatch.setattr(private_notes, "home_of", no_home)
    monkeypatch.setattr(private_notes, "ensure_personal_namespace", provision)
    monkeypatch.setattr(private_notes, "get_client", lambda: None)
    with pytest.raises(answered) as refused:
        asyncio.run(private_notes._home_or_new(ORG, ANN))
    detail = refused.value.to_detail()
    assert (refused.value.status_code, detail["retry_after_s"]) == (503, wait)
    assert detail["message"] == private_notes.refusal(said)


class _Claims:
    """The ClickHouse client of `absorbs_here.unlanded`'s read: an absorb begun here and not
    landed that brings `orgs`."""

    def __init__(self, *orgs: str) -> None:
        self.rows = [{"move_id": "absorb:d2:x", "orgs": json.dumps(orgs), "source": ""}]
        self.reads = 0

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[dict[str, Any]]:
        assert "loom.move_partitions" in sql
        self.reads += 1
        return self.rows


@pytest.mark.parametrize(("home", "local"), [(None, True), (None, False), (HOME, True)])
def test_whoami_tells_a_person_with_no_home_of_the_absorb_their_first_note_waits_for(
    monkeypatch: pytest.MonkeyPatch, home: str | None, local: bool
) -> None:
    """Fails when whoami answers available while the first private save, which makes the
    home, answers 503 for an absorb begun here that brings the org (`_home_or_new`). Read only
    under the ClickHouse authority with no router, where a pass deletes the org's rows, and
    only for a person with no home."""
    from server.core import org_admins

    async def yes(*_: Any) -> bool:
        return True

    async def home_of(*_: Any, **__: Any) -> str | None:
        return home

    claims = _Claims(ORG)
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda _self: True)
    monkeypatch.setattr(private_notes, "ready", yes)
    monkeypatch.setattr(private_notes, "home_of", home_of)
    monkeypatch.setattr(private_notes, "get_client", lambda: claims)
    monkeypatch.setattr(org_admins, "local", lambda: local)
    ann = AuthInfo(
        subject=ANN, org=ORG, namespaces=["*"], roles=[Role.WRITER], is_service_account=False
    )
    got = asyncio.run(private_notes.availability(ann, ORG))
    if home is None and local:
        assert got == {"available": False, "why": "absorb", "fix": private_notes._REFUSED["absorb"]}
        assert claims.reads == 1
    else:
        assert got == {"available": True, "why": "", "fix": ""} and claims.reads == 0
    claims.rows = [{**claims.rows[0], "orgs": '["beta"]'}]
    assert asyncio.run(private_notes.availability(ann, ORG))["available"]


@pytest.mark.parametrize("op", ["memory.set", "memory.pin"])
@pytest.mark.parametrize("namespace", [None, "", "-", "*", 7, "@me"])
def test_a_save_that_names_no_team_is_not_addressed(
    monkeypatch: pytest.MonkeyPatch, namespace: Any, op: str
) -> None:
    """Its arguments stay as sent, for validation to refuse, and its rows name no namespace."""
    monkeypatch.setattr(private_notes, "PERSONAL_ALIAS", "@me")
    sent = {"org": ORG, "namespace": namespace, "private": "true"}
    arguments = dict(sent)
    request_work.begin()
    asyncio.run(private_notes.address(op, arguments, None))
    assert private_notes.addressed() is None and arguments == sent
    assert request_work.filed_in() == (ORG, "-")


def test_another_call_is_left_as_it_is(monkeypatch: pytest.MonkeyPatch) -> None:
    arguments = {"org": ORG, "namespace": TEAM, "private": False}
    request_work.begin()
    asyncio.run(private_notes.address("memory.set", arguments, None))
    asyncio.run(private_notes.address("memory.pin", arguments, None))
    asyncio.run(private_notes.address("memory.get", {**arguments, "private": True}, None))
    assert request_work.filed_in() is None and arguments["namespace"] == TEAM


def test_a_callers_private_tag_is_dropped(monkeypatch: pytest.MonkeyPatch) -> None:
    """Of a plain save every one goes; a private save holds the tag of its own team only."""
    from server.memory.app.set_commit import as_said

    sent = ["topic", "private-to:audit"]
    assert as_said(_save(tags=sent, private=False), "").tags == ["topic"]
    _addressed(monkeypatch)
    _held(monkeypatch)
    note, _ = asyncio.run(private_notes.as_note(_save(tags=sent)))
    assert note.tags == ["topic", f"private-to:{TEAM}"]


def test_a_note_for_this_session_keeps_the_session_it_named(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _addressed(monkeypatch, session="S1")
    _held(monkeypatch)
    note, _ = asyncio.run(private_notes.as_note(_save(only_for="session")))
    assert note.tags == ["scope:session", "lineage:s1", f"private-to:{TEAM}"]
    assert (note.session_id, note.only_for, note.private) == ("-", "", False)


def test_a_key_the_home_holds_for_something_else(monkeypatch: pytest.MonkeyPatch) -> None:
    """The note's own row is revised under the agent that wrote it, a newer row of another
    kind beside it or not; without one the key is taken."""
    plain = {"agent": "other", "tags": ["topic"]}
    note = {"agent": "writer", "tags": [f"private-to:{TEAM}"]}
    _addressed(monkeypatch)
    _held(monkeypatch, plain, note)
    saved, _ = asyncio.run(private_notes.as_note(_save()))
    assert saved.agent == "writer"
    _held(monkeypatch, plain, {"agent": "writer", "tags": ["private-to:audit"]})
    with pytest.raises(KeyInUseError, match="already holds `k` for something else"):
        asyncio.run(private_notes.as_note(_save()))


def _person(monkeypatch: pytest.MonkeyPatch, **claims: Any) -> None:
    async def yes(*_: Any) -> bool:
        return True

    async def home_of(*_: Any, **__: Any) -> str:
        return HOME

    monkeypatch.setattr(settings, "auth_required", True)
    monkeypatch.setattr(private_notes, "ready", yes)
    monkeypatch.setattr(private_notes, "home_of", home_of)
    namespaces = claims.pop("namespaces", ["*"])
    set_current_auth(
        AuthInfo(subject=ANN, org=ORG, namespaces=namespaces, roles=[Role.WRITER], **claims)
    )


def test_reach_is_none_for_everyone_the_notes_are_not_for(monkeypatch: pytest.MonkeyPatch) -> None:
    def reach(team: str = TEAM) -> private_notes.PrivateReach | None:
        return asyncio.run(private_notes.reach(ORG, team))

    try:
        _person(monkeypatch, is_service_account=False)
        assert reach() == private_notes.PrivateReach(HOME, TEAM, ANN, ORG)
        assert reach(HOME) is None  # the home is no team
        everyone = audience.Reach(org=ORG, person=ANN, audience=audience.Audience("everyone"))
        with audience.bound(everyone):
            assert reach() is None
        _person(monkeypatch, is_service_account=False, namespaces=[TEAM])
        assert reach() is None  # the token does not reach the home
        _person(monkeypatch, is_service_account=True)
        assert reach() is None
    finally:
        set_current_auth(None)


def test_no_tool_listing_carries_the_move() -> None:
    """It is called by name or through `loom_op`: a listed tool costs every session tokens."""
    assert op_toolsets(private_notes.MOVE_TO_TEAM) == []


@pytest.mark.parametrize("op", ["memory.set", "memory.pin"])
def test_the_sdk_tells_where_a_note_that_was_not_kept_private_is(op: str) -> None:
    """A server without the field stores the text for every reader of the team."""
    asked = {"namespace": TEAM, "memory_key": "k", "value": "v", "private": True}
    stored = {"namespace": TEAM, "version": 1}
    for answer in (stored, {**stored, "ignored_args": ["private"]}):
        with pytest.raises(PrivateNotKept) as failed:
            check_applied(op, asked, answer)
        assert repr(TEAM) in str(failed.value) and "'k'" in str(failed.value)
        assert failed.value.stored and failed.value.answer == answer
    check_applied(op, asked, {"namespace": HOME, "private": True})
    check_applied(op, {**asked, "private": False}, stored)
    tried = {**asked, "dry_run": True}
    with pytest.raises(NotAppliedError) as unknown:
        check_applied(op, tried, {"dry_run": True, "ignored_args": ["private"]})
    assert not isinstance(unknown.value, PrivateNotKept)


@pytest.mark.parametrize("method", ["set", "pin"])
def test_the_sdks_typed_saves_send_private_when_asked(
    monkeypatch: pytest.MonkeyPatch, method: str
) -> None:
    sent: list[tuple[str, Any]] = []

    async def post(path: str, payload: dict[str, Any], **_: Any) -> dict[str, Any]:
        sent.append((path, payload.get("private")))
        return {"namespace": HOME, "private": True}

    agent = Agent(org=ORG, namespace=TEAM, agent="a", api_key="x")
    monkeypatch.setattr(agent.transport, "post", post)
    save = getattr(agent.memory, method)

    async def saves() -> None:
        await save("k", "v", private=True)
        await save("k", "v")

    asyncio.run(saves())
    assert sent == [(f"/v1/memory.{method}", True), (f"/v1/memory.{method}", None)]


def test_a_listing_without_the_field_leaves_the_served_one_whole() -> None:
    schema = {"type": "object", "properties": {"private": {}, "value": {}}, "required": ["value"]}
    tool = {"name": "memory_set", "inputSchema": schema}
    assert list(without_private(tool)["inputSchema"]["properties"]) == ["value"]
    assert "private" in tool["inputSchema"]["properties"]
