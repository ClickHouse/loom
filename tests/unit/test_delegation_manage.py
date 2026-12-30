"""People list and revoke the bots that read as them (`delegation.list`,
`delegation.revoke`): who may call each, the cut of every row to the caller's view, and
the answer that never tells a consent the caller may not reach from a missing one."""

from __future__ import annotations

import asyncio
import base64
import json
import math
from contextvars import ContextVar
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from server.auth import aliases, authz, consent, fail_closed, machines, org_view, sharing
from server.auth import context as auth_context
from server.auth.jwt import AuthInfo
from server.auth.org_view import OrgWideView
from server.core import admission, ch, request_work
from server.core.admission import PayloadTooLargeError
from server.core.ch_params import FIELD_BYTES
from server.core.errors import (
    AuthInsufficientError,
    BackendUnavailableError,
    CursorInvalidError,
    NotFoundError,
    OverloadedError,
    ValidationError,
)
from server.identity.api.models_delegation import DelegationListInput, DelegationRevokeInput
from server.identity.app import delegation as h
from server.settings import settings
from tests.unit.principals import acting_as

CID = "a" * 32
# The consent store's read, which the `world` fixture replaces.
LISTING = consent.listing
# The org-wide view's read, which the `world` fixture replaces.
ORG_WIDE_VIEW = org_view.org_wide_view
# The org-wide admin check, which the `world` fixture replaces.
ORG_WIDE_ADMIN = authz.org_wide_admin
# A subject, which no rule bounds, of four `FIELD_BYTES` in characters past the BMP (four
# UTF-8 bytes each).
LONG_SUBJECT = "\U0001f5dd" * FIELD_BYTES


def _person(subject: str = "ada@example.com", **over: Any) -> AuthInfo:
    fields: dict[str, Any] = {
        "subject": subject,
        "org": "acme",
        "namespaces": ("support",),
        "roles": (authz.Role.VIEWER,),
        "is_service_account": False,
        "session_id": "sess-1",
        **over,
    }
    return AuthInfo(**fields)


def _consent(**over: Any) -> consent.Consent:
    now = datetime.now(UTC)
    fields: dict[str, Any] = {
        "org": "acme",
        "bot": "helpdesk",
        "person": "ada@example.com",
        "consent_id": CID,
        "roles": (("support", "viewer"), ("secret", "viewer")),
        "granted_at": now - timedelta(days=1),
        "expires_at": now + timedelta(days=60),
        "revoked": False,
        **over,
    }
    return consent.Consent(**fields)


class World:
    """The consents, the caller's view, the directory and what each read was asked."""

    def __init__(self) -> None:
        self.consents = [_consent()]
        self.view: OrgWideView | None = OrgWideView(hidden=frozenset({"secret"}), readable=None)
        self.listed: list[dict[str, Any]] = []
        self.used: dict[str, datetime] | None = {CID: datetime(2026, 12, 20, tzinfo=UTC)}
        self.used_asked: list[list[str]] = []
        self.more = False
        self.org_admin = False
        self.reach: dict[str, bool | None] = {}
        self.revoked: list[tuple[str, str, str]] = []
        self.directory_fails = False
        self.unverified = 0
        self.coverage: dict[str, consent.Coverage] = {}
        self.covering_asked: list[tuple[str, list[str], str]] = []
        self.groups_fail = False
        self.opted: list[tuple[str, str, str]] = []
        self.fleet = True


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> World:
    w = World()

    async def listing(org: str, **kw: Any) -> tuple[list[consent.Consent], bool]:
        w.listed.append({"org": org, **kw})
        return list(w.consents), w.more

    async def last_used(org: str, ids: list[str]) -> dict[str, datetime] | None:
        w.used_asked.append(list(ids))
        return None if w.used is None else {k: v for k, v in w.used.items() if k in ids}

    async def view(auth: AuthInfo, org: str, **_: Any) -> OrgWideView | None:
        return w.view

    async def canonical(org: str, subject: str, **_: Any) -> str:
        if w.directory_fails:
            raise RuntimeError("directory away")
        return subject.lower()

    async def tied(org: str, subject: str, **_: Any) -> list[str]:
        return ["user:ada"] if subject == "ada@example.com" else []

    async def by_id(
        org: str, consent_id: str, *, kinds: tuple[str, ...] = (consent.PERSON,)
    ) -> consent.Consent | None:
        return next(
            (
                c
                for c in w.consents
                if (c.org, c.consent_id) == (org, consent_id) and c.kind in kinds
            ),
            None,
        )

    async def covering(
        org: str, subject: str, spellings: list[str], *, bot: str = ""
    ) -> dict[str, consent.Coverage]:
        w.covering_asked.append((subject, list(spellings), bot))
        if w.groups_fail:
            raise BackendUnavailableError("the person's groups cannot be read; retry")
        return {b: c for b, c in w.coverage.items() if bot in ("", b)}

    async def opt_out(org: str, bot: str, person: str, *, admin_consent_id: str) -> bool:
        w.opted.append((bot, person, admin_consent_id))
        return len(w.opted) == 1

    async def revoke(org: str, key: consent.ConsentKey, *, by: str, reason: str) -> bool:
        w.revoked.append((key.consent_id, by, reason))
        return True

    async def row_reach(org: str, ns: str, role: Any) -> bool | None:
        return w.reach.get(ns, False)

    async def require_fleet(ch: Any, migration: int) -> None:
        assert migration == consent.ADMIN_CONSENT_MIGRATION
        if not w.fleet:
            raise OverloadedError(
                machines.ROLLOUT_INCOMPLETE, retry_after_s=30, reason="rollout_incomplete"
            )

    monkeypatch.setattr(settings, "auth_required", True)
    monkeypatch.setattr(machines, "require_fleet", require_fleet)
    monkeypatch.setattr(consent, "listing", listing)
    monkeypatch.setattr(consent, "last_used", last_used)
    monkeypatch.setattr(consent, "by_id", by_id)
    monkeypatch.setattr(consent, "revoke", revoke)
    monkeypatch.setattr(consent, "covering", covering)
    monkeypatch.setattr(consent, "opt_out", opt_out)
    monkeypatch.setattr(org_view, "org_wide_view", view)
    monkeypatch.setattr(aliases, "canonical_subject", canonical)
    monkeypatch.setattr(aliases, "aliases_of", tied)
    monkeypatch.setattr(authz, "org_wide_admin", lambda auth, org: w.org_admin)
    monkeypatch.setattr(authz, "row_reach", row_reach)
    monkeypatch.setattr(
        fail_closed, "note_answered_unverified", lambda: setattr(w, "unverified", w.unverified + 1)
    )
    return w


@pytest.fixture
def failing_shares(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    """The real org-wide view, hiding nothing by name, over the real sharing read, whose
    collection tree read fails with no outage; a fail-closed flag of the test's own."""

    async def nothing_hidden(*_: Any) -> list[str]:
        return []

    async def tree(org: str) -> Any:
        raise RuntimeError("collection tree unreadable")

    monkeypatch.setattr(request_work, "unreadable_read", ContextVar("unreadable", default=False))
    monkeypatch.setattr(org_view, "org_wide_view", ORG_WIDE_VIEW)
    monkeypatch.setattr(auth_context, "restricted_namespaces_hidden_from", nothing_hidden)
    monkeypatch.setattr(auth_context, "repositories_hidden", nothing_hidden)
    monkeypatch.setattr(sharing, "tree", tree)


async def _no_shares(auth: AuthInfo, org: str) -> list[str]:
    """A sharing read that answered: the caller reads no shared collection."""
    return []


async def _list(auth: AuthInfo | None, **kw: Any) -> Any:
    with acting_as(auth):
        return await h.handle_delegation_list(DelegationListInput(org="acme", **kw))


async def _revoke(auth: AuthInfo | None, consent_id: str = CID) -> Any:
    with acting_as(auth):
        return await h.handle_delegation_revoke(
            DelegationRevokeInput(org="acme", consent_id=consent_id)
        )


# -- the listing ------------------------------------------------------------------------------


async def test_a_person_lists_their_consents_cut_to_their_view(world: World) -> None:
    out = await _list(_person())
    [asked] = world.listed
    assert asked["persons"] == ["ada@example.com", "user:ada"]
    assert asked["bot"] == "" and asked["after"] == ("", "", "")
    assert asked["view"] is world.view and asked["limit"] == 50
    [row] = out.delegations
    assert row.namespaces == ["support"]  # `secret` is hidden from the caller
    # A row cut to the view answers no last use: its tokens may serve reads it hides.
    assert row.last_used_at is None and world.used_asked == [[]]
    assert (row.bot, row.person, row.renewable) == ("helpdesk", "ada@example.com", False)
    assert out.next_cursor == "" and out.last_use_unread is False


async def test_an_uncut_row_answers_its_last_use_and_whether_renewal_is_due(
    world: World,
) -> None:
    world.view = OrgWideView(hidden=frozenset(), readable=None)
    world.consents = [_consent(expires_at=datetime.now(UTC) + timedelta(days=2))]
    [row] = (await _list(_person())).delegations
    assert row.last_used_at == datetime(2026, 12, 20, tzinfo=UTC)
    assert row.renewable is True and world.used_asked == [[CID]]
    world.used = None
    out = await _list(_person())
    assert out.last_use_unread is True and out.delegations[0].last_used_at is None


async def test_each_audience_is_listed_in_the_consent_pages_words_read_once_a_page(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked: list[list[str]] = []

    async def group_names(org: str, ids: list[str]) -> dict[str, str]:
        asked.append(list(ids))
        return {"eng": "Engineering", "g7": ""}

    monkeypatch.setattr(sharing, "group_names", group_names)
    world.consents = [
        _consent(audiences=("everyone", "group:eng", "group:gone")),
        _consent(consent_id="b" * 32, audiences=("group:eng", "group:g7", "public")),
    ]
    first, second = (await _list(_person())).delegations
    assert first.audiences == ["everyone", "group:eng", "group:gone"]
    assert first.audience_names == [
        "everyone in the org",
        "group Engineering",
        "a group no longer in the org",
    ]
    # A group with no display name is named in words too, never by its id.
    assert second.audience_names == [
        "group Engineering",
        "a group with no name",
        "anyone outside the org",
    ]
    assert asked == [["eng", "g7", "gone"]]
    world.consents = [_consent(audiences=("everyone",))]
    assert (await _list(_person())).delegations[0].audience_names == ["everyone in the org"]
    assert len(asked) == 1  # no group, no read


async def test_the_last_uses_and_the_group_names_are_read_together(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    names_read = asyncio.Event()

    async def last_used(org: str, ids: list[str]) -> dict[str, datetime]:
        # Read one after the other, the names' read would start only once this one ended.
        await asyncio.wait_for(names_read.wait(), timeout=5)
        return {}

    async def group_names(org: str, ids: list[str]) -> dict[str, str]:
        names_read.set()
        return {"eng": "Engineering"}

    monkeypatch.setattr(consent, "last_used", last_used)
    monkeypatch.setattr(sharing, "group_names", group_names)
    world.consents = [_consent(audiences=("group:eng",))]
    [row] = (await _list(_person())).delegations
    assert row.audience_names == ["group Engineering"]


@pytest.mark.parametrize(
    "failure", [RuntimeError("store away"), BackendUnavailableError("groups away")]
)
async def test_unreadable_groups_still_list_each_consent_naming_its_groups_unread(
    world: World, monkeypatch: pytest.MonkeyPatch, failure: Exception
) -> None:
    async def away(org: str, ids: list[str]) -> dict[str, str]:
        raise failure

    monkeypatch.setattr(sharing, "group_names", away)
    world.consents = [_consent(audiences=("everyone", "group:eng"))]
    [row] = (await _list(_person())).delegations
    assert row.consent_id == CID and row.audiences == ["everyone", "group:eng"]
    assert row.audience_names == ["everyone in the org", consent.UNREAD_GROUP]


async def test_the_next_page_starts_after_the_last_rows_key(world: World) -> None:
    world.more = True
    out = await _list(_person(), limit=1)
    assert world.listed[0]["limit"] == 1 and out.next_cursor
    await _list(_person(), cursor=out.next_cursor)
    assert world.listed[1]["after"] == ("helpdesk", "ada@example.com", CID)
    with pytest.raises(CursorInvalidError) as bad:
        await _list(_person(), cursor=base64.urlsafe_b64encode(b'{"a":1}').decode())
    assert bad.value.extra["field"] == "cursor"
    with pytest.raises(CursorInvalidError):
        await _list(_person(), cursor="not base64 at all!")


@pytest.mark.parametrize(
    "auth",
    [
        _person("sa:ci", is_service_account=True),
        _person(session_id=""),  # a personal token, no sign-in session
        _person(act="sa:helpdesk", reads_as_creator=True, creator="ada@example.com"),
    ],
    ids=["service-account", "no-session", "delegation-token"],
)
async def test_only_a_persons_own_sign_in_lists_their_consents(
    world: World, auth: AuthInfo
) -> None:
    with pytest.raises(AuthInsufficientError):
        await _list(auth)
    assert world.listed == []


async def test_a_third_party_clients_session_of_the_person_lists_their_consents(
    world: World,
) -> None:
    """An MCP client the person signed in to lists them, as the ops' MCP surface needs; only
    a token that reads as the person is refused."""
    out = await _list(_person(first_party=False))
    assert [r.consent_id for r in out.delegations] == [CID]


@pytest.mark.parametrize(
    ("auth", "scope"),
    [
        (_person(org="other"), "own"),
        (_person("sa:ci", is_service_account=True), "own"),
        (_person(), "org"),  # no org admin
    ],
    ids=["own-other-org", "own-no-person", "org-no-admin"],
)
async def test_a_caller_refused_on_scope_never_has_its_cursor_parsed(
    world: World, monkeypatch: pytest.MonkeyPatch, auth: AuthInfo, scope: str
) -> None:
    """Fails when the cursor is reserved and parsed before the scope checks: a caller they
    refuse answers 403 whatever its cursor, a malformed one too, and nothing parses it."""
    parsed: list[bytes] = []
    monkeypatch.setattr(admission, "parse_json", parsed.append)
    malformed = base64.urlsafe_b64encode(b"[" * 100_000).decode()
    with pytest.raises(AuthInsufficientError):
        await _list(auth, scope=scope, cursor=malformed)
    assert parsed == [] and world.listed == []


async def test_the_own_scope_takes_no_filter_and_no_other_org(world: World) -> None:
    with pytest.raises(ValidationError):
        await _list(_person(), bot="helpdesk")
    with pytest.raises(AuthInsufficientError):
        await _list(_person(org="other"))
    assert world.listed == []


async def test_an_org_admin_lists_every_persons_consents_by_bot_or_person(world: World) -> None:
    with pytest.raises(AuthInsufficientError, match="org admin"):
        await _list(_person(), scope="org")
    world.org_admin = True
    await _list(_person("admin@example.com"), scope="org", bot="helpdesk")
    assert world.listed[0]["persons"] is None and world.listed[0]["bot"] == "helpdesk"
    await _list(_person("admin@example.com"), scope="org", person=" ADA@Example.com ")
    assert world.listed[1]["persons"] == ["ada@example.com", "user:ada"]


async def test_an_unreadable_directory_or_view_refuses_and_never_lists_less(
    world: World,
) -> None:
    world.directory_fails = True
    with pytest.raises(BackendUnavailableError):
        await _list(_person())
    world.directory_fails = False
    world.view = None
    with pytest.raises(BackendUnavailableError):
        await _list(_person())
    assert world.listed == []


@pytest.mark.parametrize("scope", ["own", "org"])
async def test_a_view_a_failed_sharing_read_cut_refuses_and_never_lists_less(
    world: World, monkeypatch: pytest.MonkeyPatch, failing_shares: None, scope: str
) -> None:
    """Fails when a sharing read that is no outage, which cuts the view to the caller's own
    collection and notes the failure, is listed as whole: every consent naming only shared
    collections would drop out, and the person would not see a bot that reads as them. A
    failure another check noted earlier in the request refuses nothing and stays noted."""
    world.org_admin = True
    world.consents = [_consent(roles=(("col-team", "viewer"),))]
    fail_closed.note_unreadable()  # another check's read, earlier in the request
    with monkeypatch.context() as m:  # the shares read, and none found: a whole view
        m.setattr(sharing, "readable", _no_shares)
        await _list(_person(), scope=scope)
    assert len(world.listed) == 1 and fail_closed.unreadable()
    fail_closed.reset()
    with pytest.raises(BackendUnavailableError):
        await _list(_person(), scope=scope)
    assert len(world.listed) == len(world.used_asked) == 1


async def test_a_view_read_that_raises_keeps_a_failure_noted_before_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when an outage the view's read raises, which its caller answers as 503, drops a
    failure another check noted earlier in the request, or leaves one noted with none
    before it."""

    async def outage(auth: AuthInfo, org: str, **_: Any) -> OrgWideView | None:
        raise BackendUnavailableError("the grant store is away")

    monkeypatch.setattr(request_work, "unreadable_read", ContextVar("unreadable", default=False))
    monkeypatch.setattr(org_view, "org_wide_view", outage)
    with pytest.raises(BackendUnavailableError):
        await org_view.org_wide_view_read(_person(), "acme")
    assert not fail_closed.unreadable()
    fail_closed.note_unreadable()  # another check's read, earlier in the request
    with pytest.raises(BackendUnavailableError):
        await org_view.org_wide_view_read(_person(), "acme")
    assert fail_closed.unreadable()


# -- the revoke -------------------------------------------------------------------------------


async def test_a_person_revokes_their_consent_and_learns_when_it_takes_effect(
    world: World,
) -> None:
    out = await _revoke(_person())
    assert world.revoked == [(CID, "ada@example.com", "delegation_revoked")]
    assert out.revoked is True and out.consent_id == CID
    assert out.effective_within_s == math.ceil(settings.jwt_revocation_cache_ttl_seconds)
    assert h.revoke_audit_subject(
        DelegationRevokeInput(org="acme", consent_id=CID), out.model_dump()
    ) == {"consent_id": CID, "revoked": True}


async def test_a_consent_revoked_already_answers_so_and_writes_nothing(world: World) -> None:
    world.consents = [_consent(revoked=True)]
    out = await _revoke(_person())
    assert out.revoked is False and world.revoked == []


async def test_a_stranger_gets_the_answer_of_a_missing_consent(world: World) -> None:
    stranger = _person("bob@example.com")
    with pytest.raises(NotFoundError) as theirs:
        await _revoke(stranger)
    with pytest.raises(NotFoundError) as missing:
        await _revoke(stranger, consent_id="b" * 32)
    assert str(theirs.value).replace(CID, "") == str(missing.value).replace("b" * 32, "")
    assert world.revoked == [] and world.unverified == 0


async def test_an_org_admin_revokes_only_a_consent_their_view_reaches(world: World) -> None:
    world.org_admin = True
    world.consents = [_consent(roles=(("secret", "viewer"),))]
    with pytest.raises(NotFoundError):
        await _revoke(_person("admin@example.com"))
    world.consents = [_consent()]
    await _revoke(_person("admin@example.com"))
    assert world.revoked == [(CID, "admin@example.com", "delegation_revoked")]


async def test_a_namespace_admin_revokes_a_consent_naming_their_namespace(world: World) -> None:
    world.reach = {"support": True}
    await _revoke(_person("lead@example.com"))
    assert [by for _, by, _ in world.revoked] == ["lead@example.com"]


async def test_a_check_that_could_not_be_read_refuses_as_missing_and_says_so(
    world: World,
) -> None:
    world.reach = {"support": None}
    with pytest.raises(NotFoundError):
        await _revoke(_person("lead@example.com"))
    assert world.unverified == 1 and world.revoked == []


async def test_an_unreadable_directory_with_no_other_check_passing_says_so(
    world: World,
) -> None:
    world.directory_fails = True
    with pytest.raises(NotFoundError):
        await _revoke(_person("ada@example.com"))
    assert world.unverified == 1 and world.revoked == []


async def test_an_org_admin_whose_view_could_not_be_told_is_refused_and_says_so(
    world: World,
) -> None:
    world.org_admin = True
    world.view = None
    with pytest.raises(NotFoundError):
        await _revoke(_person("admin@example.com"))
    assert world.unverified == 1 and world.revoked == []


async def test_an_org_admin_whose_shared_collections_could_not_be_read_is_refused_and_says_so(
    world: World, monkeypatch: pytest.MonkeyPatch, failing_shares: None
) -> None:
    """Fails when a sharing read that is no outage, which cuts the view to the caller's own
    collection and notes the failure, is taken as a view that answered: the consent's
    collection then looks out of reach, and a namespace check that reads confirms nothing
    about the view, so the refusal must be the server's. A failure another check noted
    earlier in the request neither marks this refusal nor is forgotten."""
    world.org_admin = True
    world.consents = [_consent(roles=(("col-team", "viewer"),))]
    admin = _person("admin@example.com")
    fail_closed.note_unreadable()  # another check's read, earlier in the request
    with monkeypatch.context() as m:  # the shares read, and none found: a confirmed refusal
        m.setattr(sharing, "readable", _no_shares)
        with pytest.raises(NotFoundError):
            await _revoke(admin)
    assert world.unverified == 0 and fail_closed.unreadable()
    fail_closed.reset()
    with pytest.raises(NotFoundError):
        await _revoke(admin)
    assert world.unverified == 1 and world.revoked == []


async def test_a_bot_never_revokes_the_consent_it_reads_under(world: World) -> None:
    token = _person(act="sa:helpdesk", reads_as_creator=True, creator="ada@example.com")
    with pytest.raises(AuthInsufficientError):
        await _revoke(token)
    assert world.revoked == []


# -- group consents --------------------------------------------------------------------------

GROUP_CID = "9" * 32


def _covered(*, opted_out: bool = False, **over: Any) -> consent.Coverage:
    group = _consent(
        consent_id=GROUP_CID,
        person="",
        kind=consent.ADMIN_GROUP,
        group="support-team",
        granted_by="lead@example.com",
        **over,
    )
    return consent.Coverage(
        consent=None if opted_out else group, opted_out=opted_out, covering=(group,)
    )


async def test_a_persons_first_page_lists_the_group_consents_that_hold_them(
    world: World,
) -> None:
    world.coverage = {"helpdesk": _covered()}
    out = await _list(_person())
    assert world.covering_asked == [("ada@example.com", ["ada@example.com", "user:ada"], "")]
    own, group = out.delegations
    assert own.kind == "person" and own.consent_id == CID
    assert (group.consent_id, group.kind, group.group, group.opted_out) == (
        GROUP_CID,
        "admin_group",
        "support-team",
        False,
    )
    assert group.person == "ada@example.com" and group.namespaces == ["support"]
    assert group.renewable is False and group.last_used_at is None


async def test_an_opt_out_is_listed_and_a_consent_the_view_hides_is_not(world: World) -> None:
    world.coverage = {"helpdesk": _covered(opted_out=True)}
    [_, group] = (await _list(_person())).delegations
    assert group.opted_out is True
    world.coverage = {"helpdesk": _covered(roles=(("secret", "viewer"),))}
    assert [r.kind for r in (await _list(_person())).delegations] == ["person"]


async def test_a_later_page_and_an_org_listing_read_no_groups(world: World) -> None:
    world.more = True
    out = await _list(_person(), limit=1)
    await _list(_person(), cursor=out.next_cursor)
    world.org_admin = True
    await _list(_person(), scope="org")
    assert len(world.covering_asked) == 1


async def test_groups_that_cannot_be_read_refuse_the_listing(world: World) -> None:
    world.groups_fail = True
    with pytest.raises(BackendUnavailableError):
        await _list(_person())


async def test_a_member_revoking_a_group_consent_opts_out_of_its_bot(world: World) -> None:
    world.consents.append(_covered().covering[0])
    world.coverage = {"helpdesk": _covered()}
    out = await _revoke(_person(), GROUP_CID)
    assert (out.consent_id, out.revoked, out.opted_out) == (GROUP_CID, False, True)
    assert world.opted == [("helpdesk", "ada@example.com", GROUP_CID)] and world.revoked == []
    assert world.covering_asked[-1][2] == "helpdesk"
    # Again: the answer holds, and nothing new is written.
    assert (await _revoke(_person(), GROUP_CID)).opted_out is True
    assert h.revoke_audit_subject(
        DelegationRevokeInput(org="acme", consent_id=GROUP_CID), out.model_dump()
    ) == {"consent_id": GROUP_CID, "revoked": False, "opted_out": True}


async def test_until_every_replica_runs_the_kinds_migration_an_opt_out_answers_503(
    world: World,
) -> None:
    """Fails when an opt-out is written while a replica a release behind still serves:
    that replica reads the opt-out's row as a person's live consent."""
    world.fleet = False
    world.consents.append(_covered().covering[0])
    world.coverage = {"helpdesk": _covered()}
    with pytest.raises(OverloadedError) as e:
        await _revoke(_person(), GROUP_CID)
    assert e.value.extra["reason"] == "rollout_incomplete" and world.opted == []


async def test_a_group_consent_that_does_not_hold_the_caller_answers_as_missing(
    world: World,
) -> None:
    world.consents.append(_covered().covering[0])
    with pytest.raises(NotFoundError):
        await _revoke(_person("bob@example.com"), GROUP_CID)
    world.org_admin = True
    with pytest.raises(ValidationError) as admin:
        await _revoke(_person("lead@example.com"), GROUP_CID)
    assert admin.value.extra["reason"] == "use_admin_consent_revoke"
    assert world.opted == [] and world.revoked == []


async def test_an_operator_from_another_org_is_no_member_whose_consents_it_ends(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an operator's sign-in in acme is taken for acme's member who shares its
    handle, or ends a consent there in that member's name. As every platform admin is, it
    is acme's org-wide admin (the real `org_wide_admin`): it revokes the member's consent
    as `platform:<subject>`, the `by` of the tombstone, the token revocation and the audit
    row, and opts the member out of no group consent. In its own org it is the person."""
    monkeypatch.setattr(authz, "org_wide_admin", ORG_WIDE_ADMIN)
    operator = _person(
        org="ops", namespaces=("*",), roles=(authz.Role.PLATFORM_ADMIN,), first_party=True
    )
    world.consents.append(_covered().covering[0])
    world.coverage = {"helpdesk": _covered()}
    with pytest.raises(ValidationError) as group:
        await _revoke(operator, GROUP_CID)
    assert group.value.extra["reason"] == "use_admin_consent_revoke"
    await _revoke(operator)
    assert world.revoked == [(CID, "platform:ada@example.com", "delegation_revoked")]
    assert world.opted == [] and world.covering_asked == []
    await _revoke(replace(operator, org="acme"))
    assert world.revoked[1:] == [(CID, "ada@example.com", "delegation_revoked")]


async def test_a_group_consent_whose_hold_cannot_be_read_answers_as_missing_and_says_so(
    world: World,
) -> None:
    """Fails when a read that cannot tell whether a group consent holds the caller answers
    a stranger 503: an unknown id answers 404 with no read, so a stranger could tell a
    group consent's id apart while the directory or the groups are away."""
    world.consents.append(_covered().covering[0])
    stranger = _person("bob@example.com")
    with pytest.raises(NotFoundError) as missing:
        await _revoke(stranger, consent_id="b" * 32)
    for away in ("groups_fail", "directory_fails"):
        setattr(world, away, True)
        with pytest.raises(NotFoundError) as theirs:
            await _revoke(stranger, GROUP_CID)
        setattr(world, away, False)
        assert str(theirs.value).replace(GROUP_CID, "") == str(missing.value).replace("b" * 32, "")
    assert world.unverified == 2
    # An org admin it may hold retries, and opts out once it reads.
    world.org_admin = True
    world.groups_fail = True
    with pytest.raises(BackendUnavailableError):
        await _revoke(_person("lead@example.com"), GROUP_CID)
    assert world.unverified == 2 and world.opted == [] and world.revoked == []


def test_a_cursor_is_the_rows_key_and_nothing_else() -> None:
    assert json.loads(base64.urlsafe_b64decode(h._cursor("b", "p", CID))) == ["b", "p", CID]


def test_the_cursor_of_a_subject_of_any_length_is_taken_back() -> None:
    """Fails when a `next_cursor` the op answers is longer than its own input admits: no
    rule bounds a subject, so the cursor of a consent holds one of any length."""
    c = replace(_consent(), bot="b" * 63, person=LONG_SUBJECT)
    cursor = h._cursor(c.bot, c.person, c.consent_id)
    assert len(cursor) > 4096
    assert DelegationListInput(org="acme", cursor=cursor).cursor == cursor
    assert h._after(cursor, 3) == (c.bot, c.person, CID)


@pytest.mark.parametrize(
    "cursor",
    [base64.urlsafe_b64encode(b"[" * 100_000).decode(), "W10\ud800"],
    ids=["nested-past-the-parsers-limit", "lone-surrogate"],
)
async def test_text_that_is_no_cursor_is_refused_by_its_field(world: World, cursor: str) -> None:
    """Fails when JSON nested past the recursion limit raises RecursionError, a 500, or
    when text UTF-8 cannot encode, which a field with no length bound takes, raises past the
    cursor's decoding: either is refused as no cursor, and nothing is read."""
    with pytest.raises(ValidationError) as bad:
        await _list(_person(), cursor=cursor)
    assert bad.value.extra["field"] == "cursor" and world.listed == []


async def test_a_cursors_json_is_reserved_beside_the_body_before_it_is_parsed(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The body's reservation counts no value inside the cursor's base64, so the cursor's
    JSON is reserved on top of it first: a pool that cannot hold both refuses with 413, and
    nothing parses the cursor."""
    body = b"[" + b"[]," * 10_000 + b"[]]"
    held = SimpleNamespace(reserved=1_000, asked=[])

    def reserve(total: int) -> None:
        held.asked.append(total)
        raise PayloadTooLargeError(total, 0)

    held.reserve = reserve
    parsed: list[bytes] = []
    monkeypatch.setattr(admission, "current", lambda: held)
    monkeypatch.setattr(admission, "parse_json", parsed.append)
    with pytest.raises(PayloadTooLargeError):
        await _list(_person(), cursor=base64.urlsafe_b64encode(body).decode())
    assert held.asked == [1_000 + admission.json_reservation(body)]
    assert parsed == [] and world.listed == []


async def test_a_key_longer_than_a_form_field_bounds_the_next_page_in_parts(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the consent read binds a key element past one ClickHouse form field
    whole, which ClickHouse refuses: each element is bound by `ch_params.text`, a short one
    as before and a longer one in parts that concat joins back."""
    seen: dict[str, Any] = {}

    class _CH:
        async def query_all(self, sql: str, params: dict[str, Any], **_: Any) -> list[Any]:
            seen.update(sql=sql, params=params)
            return []

    monkeypatch.setattr(consent, "listing", LISTING)
    monkeypatch.setattr(ch, "get_client", lambda: _CH())
    world.org_admin = True
    c = replace(_consent(), person=LONG_SUBJECT)
    out = await _list(_person(), scope="org", cursor=h._cursor(c.bot, c.person, c.consent_id))
    assert out.delegations == []
    params = seen["params"]
    parts = [name for name in params if name.startswith("c1_")]
    assert len(parts) >= 4 and "".join(params[name] for name in parts) == c.person
    assert all(len(params[name].encode()) <= FIELD_BYTES for name in parts)
    assert (params["c0"], params["c2"]) == (c.bot, CID) and "c1" not in params
    terms = ", ".join(f"{{{name}:String}}" for name in parts)
    assert f"> tuple({{c0:String}}, concat({terms}), {{c2:String}})" in seen["sql"]


def test_a_cursor_of_the_other_listing_is_refused_as_both_refuse_one() -> None:
    """Fails when the two listings of consents answer one malformed cursor with two
    codes: a person's page and an org admin's page refuse alike."""
    for cursor, width in ((h._cursor("b", CID), 3), (h._cursor("b", "p", CID), 2)):
        with pytest.raises(CursorInvalidError):
            h._after(cursor, width)
