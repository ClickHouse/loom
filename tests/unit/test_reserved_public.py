"""`public` is the public principal, kept for writes: no grant is written under it but a
public grant on a shared collection, no Loom token carries it, and no sign-up or
registration gives a new account that handle. A row under `public` is the public
principal's, never the grant of an older account whose handle is `public`."""

from __future__ import annotations

import re
import time
from collections.abc import Awaitable, Callable, Iterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast

import pytest
from fastapi import HTTPException, Request

from server.auth import (
    aliases,
    authz,
    delegation,
    fail_closed,
    field_access,
    personal_namespace,
    reach,
    revocation,
    scim,
    service_accounts,
)
from server.auth.jwt import AuthInfo, mint_token
from server.auth.reader_identity import ReaderIdentity
from server.code.app.index import maintainers
from server.core import grant_cache, org_admins, pg, principals
from server.core.errors import ValidationError
from server.core.field_classes import EVERY, Held
from server.identity.api.models import (
    NamespaceCancelRequestInput,
    NamespaceJoinInput,
    NamespaceJoinOutput,
    NamespaceLeaveInput,
    NamespaceListMineInput,
    NamespaceRegisterInput,
)
from server.identity.api.models_grants import (
    GrantsApproveInput,
    GrantsApproveOutput,
    GrantsCreateInput,
    GrantsPendingForMeInput,
)
from server.identity.app import (
    caller_home,
    grants,
    invites,
    me_callers,
    me_routes,
    me_service_accounts,
    token_grants,
)
from server.identity.app import namespace as registry
from server.identity.app import namespace_membership as ns
from server.identity.app.direct_roles import direct_roles
from server.identity.app.namespace_autoregister import AUTO_REGISTER_TAG
from server.identity.domain.grants import GrantState
from server.identity.store import grants as grants_repo
from server.knowledge.app import access_explain
from server.knowledge.app import connected_accounts as connections
from server.memory.app import copy_rule_standing
from server.operations.base import Role, grant_rank, rank_role
from server.settings import settings
from server.tracker.app import sources as tracker_sources
from tests.unit.join_fake import JoinCH, directory_row, wire_join

# An account made before `public` was reserved: its login handle is `public` and its
# verified contact is this address.
_ADDRESS = "x@example.com"
_ACCOUNT = {"owner_email": "public", "contact_email": _ADDRESS, "alias": 0}
# A second verified contact of that account, and another account, which keeps `public` as
# its contact.
_SECOND = "y@example.com"
_OTHER = {"owner_email": "lee", "contact_email": "public", "alias": 0}


class _Past(Exception):
    """The call got past the check under test."""


def _refused(e: pytest.ExceptionInfo[ValidationError]) -> None:
    assert e.value.to_detail().get("reason") == "public_reserved", e.value.to_detail()


@pytest.mark.parametrize("subject", ["public", "Public", "acme/public", "acme/PUBLIC"])
def test_public_is_a_reserved_subject_in_any_case(subject: str) -> None:
    assert principals.is_reserved_subject(subject)
    assert not principals.is_principal(subject)
    assert not principals.is_reserved_subject("publicity")


def test_no_loom_token_carries_it_as_its_subject() -> None:
    """Fails when a token is minted for `public`, which `everyone` is refused as."""
    for subject in ("everyone", "public", "Public"):
        with pytest.raises(ValueError, match="reserved subject public"):
            mint_token(subject, "acme", ["team"], ["viewer"])
    assert principals.subject_refusal("public") == principals.RESERVED_SUBJECT


def test_no_token_made_from_one_it_carried_is_served() -> None:
    """Fails when a token delegated from an account named `public` before the upgrade
    keeps verifying: the admin grant of a namespace it registers goes to its creator, so it
    would be written under `public`."""
    from server.auth.jwt import TokenError, verify_token

    for creator in ("public", "Public"):
        child = mint_token("sa:helper", "acme", ["team"], ["writer"], creator=creator)
        with pytest.raises(TokenError, match="claim 'creator'.*reserved subject public"):
            verify_token(child)
    kept = mint_token("sa:helper", "acme", ["team"], ["writer"], creator="ann")
    assert verify_token(kept).creator == "ann"


@pytest.mark.parametrize("namespace", ["col-launch", "team"])
@pytest.mark.parametrize("subject", ["public", " Public "])
def test_no_grant_names_it(namespace: str, subject: str) -> None:
    with pytest.raises(ValidationError) as e:
        grants.enforce_principal_target(namespace, subject)
    _refused(e)


def test_a_public_grant_names_it_on_a_shared_collection_only() -> None:
    grants.enforce_principal_target("col-launch", "public", public_grant=True)
    for namespace in ("team", "col-me-alice"):
        with pytest.raises(ValidationError, match="shared collections only"):
            grants.enforce_principal_target(namespace, "public", public_grant=True)


def test_a_store_of_a_grant_to_it_writes_no_row(monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio

    seen: list[dict[str, Any]] = []

    async def _no_ceiling(*_: Any) -> None:
        return None

    async def _no_write(*_: Any, **__: Any) -> Any:
        pytest.fail("a grant to public reached its write")

    monkeypatch.setattr(grants, "_enforce_code_ceiling", _no_ceiling)
    monkeypatch.setattr(grants, "_create_grant", _no_write)
    grant = GrantsCreateInput(org="acme", namespace="col-launch", subject="public", role="viewer")
    with pytest.raises(ValidationError) as e:
        asyncio.run(grants.store_grant(grant))
    _refused(e)

    # A caller that writes a public grant passes its flag to the principal check.
    def spy(namespace: str, subject: str, *, public_grant: bool = False) -> None:
        seen.append({"subject": subject, "public_grant": public_grant})

    async def past(*_: Any) -> None:
        raise _Past

    monkeypatch.setattr(grants, "enforce_principal_target", spy)
    monkeypatch.setattr(grants, "refuse_new_name", past)
    with pytest.raises(_Past):
        asyncio.run(grants.store_grant(grant, public_grant=True))
    assert seen == [{"subject": "public", "public_grant": True}]


@pytest.mark.parametrize("to", ["public", " Public "])
def test_no_invitation_names_it(to: str) -> None:
    """Fails when an invitation to `public` is refused without the reason every other
    write under it answers."""
    with pytest.raises(ValidationError) as e:
        invites._person(to)
    _refused(e)


async def test_a_request_under_it_is_rejected_but_never_approved(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a pending request under `public` cannot be rejected, though a reject
    writes no grant, or when one is approved into a grant."""
    decided: list[str] = []

    @asynccontextmanager
    async def held(*_: Any) -> Any:
        yield

    async def decide(input: GrantsApproveInput) -> GrantsApproveOutput:
        decided.append(input.decision)
        return GrantsApproveOutput(
            subject=input.subject,
            namespace=input.namespace,
            decision=input.decision,
            decided_at=datetime.now(UTC).replace(tzinfo=None),
        )

    monkeypatch.setattr(grants, "grant_change", held)
    monkeypatch.setattr(grants, "_decide_request", decide)
    request = GrantsApproveInput(org="acme", namespace="team", subject="public")
    with pytest.raises(ValidationError) as e:
        await grants.handle_grants_approve(request)
    _refused(e)
    await grants.handle_grants_approve(request.model_copy(update={"decision": "reject"}))
    assert decided == ["reject"]


def test_an_older_account_named_public_stays_revocable_by_it() -> None:
    """Fails when an admin can no longer revoke the subject of an account an older build
    gave the handle `public`, whose tokens a replica of that build still serves."""
    for subject in ("public", " Public"):
        assert principals.revocation_refusal(subject) is None
    assert principals.revocation_refusal("everyone") is not None


def test_no_admin_row_under_it_is_copied_to_another_branch() -> None:
    """Fails when the maintainers' sync copies an older account's admin row under `public`
    to a repository's other branches: a grant written under the reserved subject."""
    from server.code.app.index import maintainers

    now = datetime.now(UTC).replace(tzinfo=None)
    rows = [
        maintainers._row("acme", "code-main", subject, granted_by="ops", now=now, expires_at=None)
        for subject in ("public", "alice")
    ]
    branches = ["code-main", "code-next"]
    planned = maintainers._plan_mirrors("acme", rows, branches, ["code-next"], branches)
    assert [(r["namespace"], r["subject"]) for r in planned] == [("code-next", "alice")]


def test_no_sign_up_takes_it_as_a_name() -> None:
    from server.auth.self_signup import claimable_namespace

    with pytest.raises(HTTPException) as e:
        claimable_namespace("public")
    assert e.value.status_code == 422
    assert e.value.detail["reason"] == "public_reserved"  # type: ignore[index]
    assert claimable_namespace("publicity") == "publicity"


@pytest.fixture
def register(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """`namespace.register` up to its owner check, over one stored row or none."""
    state: dict[str, Any] = {"existing": None}

    @asynccontextmanager
    async def held(*_: Any) -> Any:
        yield

    async def fetch_row(*_: Any, **__: Any) -> dict[str, Any] | None:
        return state["existing"]

    async def nothing(*_: Any, **__: Any) -> None:
        return None

    async def past(*_: Any, **__: Any) -> None:
        raise _Past

    monkeypatch.setattr(registry, "get_client", lambda: object())
    monkeypatch.setattr(registry, "resolve_subject", lambda *_: "admin")
    monkeypatch.setattr(registry, "account_change", held)
    monkeypatch.setattr(registry.namespaces_repo, "fetch_row", fetch_row)
    monkeypatch.setattr(registry, "refuse_taken_name", nothing)
    monkeypatch.setattr(registry, "require_admin_of_existing", nothing)
    monkeypatch.setattr(registry, "gate_row", nothing)
    monkeypatch.setattr(registry.attribution_settings, "plan", past)
    return state


@pytest.mark.parametrize("owner", ["public", "PUBLIC"])
async def test_no_new_account_is_owned_by_it(register: dict[str, Any], owner: str) -> None:
    with pytest.raises(ValidationError) as e:
        await registry.handle_namespace_register(
            NamespaceRegisterInput(org="acme", namespace="launch", owner_email=owner)
        )
    _refused(e)


async def test_an_account_it_owns_already_keeps_its_settings(register: dict[str, Any]) -> None:
    """Fails when an account an older build gave the handle `public` can no longer update
    its own settings while it sends its stored owner back."""
    register["existing"] = {"owner_email": "public", "active": True}
    with pytest.raises(_Past):
        await registry.handle_namespace_register(
            NamespaceRegisterInput(org="acme", namespace="launch", owner_email="public")
        )


@pytest.fixture
def accounts() -> list[dict[str, Any]]:
    """The directory's active accounts, each with a verified contact: the one whose handle
    is `public` and whose contact is `_ADDRESS`. A test adds the others its state holds."""
    return [dict(_ACCOUNT)]


@pytest.fixture
def directory(
    accounts: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> list[dict[str, Any]]:
    """The directory holds `accounts`, tied to a subject as the statement ties them, by
    handle or by contact; the grant rows inserted are collected."""
    inserted: list[dict[str, Any]] = []

    async def rows(org: str, subject: str, ch: Any, **_: Any) -> list[dict[str, Any]]:
        named = subject.lower()
        return [dict(a) for a in accounts if named in (a["owner_email"], a["contact_email"])]

    async def insert(batch: list[dict[str, Any]], **_: Any) -> None:
        inserted.extend(batch)

    async def no_admins(*_: Any, **__: Any) -> int:
        return 0

    aliases._CACHE.clear()
    monkeypatch.setattr(aliases, "_rows_in_clickhouse", rows)
    monkeypatch.setattr("server.core.ch.get_client", lambda: object())
    monkeypatch.setattr(grants_repo, "insert_rows", insert)
    monkeypatch.setattr(grants_repo, "count_active_admins", no_admins)
    yield inserted
    aliases._CACHE.clear()


async def test_a_grant_to_the_email_of_an_account_named_public_writes_no_row(
    directory: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a grant to a person's email is written under their older handle
    `public`, a row a later build would read as the public principal."""

    async def no_write(*_: Any, **__: Any) -> Any:
        pytest.fail("a grant stored under public reached its write")

    monkeypatch.setattr(grants, "_write_or_lower", no_write)
    grant = GrantsCreateInput(org="acme", namespace="team", subject=_ADDRESS, role="writer")
    with pytest.raises(ValidationError) as e:
        await grants._create_grant(grant, None)
    _refused(e)
    assert directory == []


async def test_no_namespace_is_adopted_by_it(directory: list[dict[str, Any]]) -> None:
    """Fails when an adoption by `public` is not refused as a reserved subject, or its
    refusal points to anything but naming a person: the public grant's dry run pair has
    nothing to do with an adoption."""
    for admin in ("public", " Public"):
        with pytest.raises(ValidationError) as e:
            await grants.adopt_namespace("acme", "team", admin, actor="ops")
        _refused(e)
        assert str(e.value) == (
            "public is a reserved subject: name the person who adopts the namespace"
        )
    assert directory == []


async def test_a_revoke_of_the_account_named_public_leaves_the_public_rows(
    directory: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a revoke of a person whose older handle is `public` takes the public
    principal's rows, which every caller reads by. The account keeps its tie to its
    verified email."""
    live = {"subject": "public", "role": "writer", "status": "active", "revoked_at": None}

    async def stored(org: str, namespace: str, spellings: list[str], **_: Any) -> list[str]:
        return [s for s in spellings if s == "public"]

    async def find(org: str, namespace: str, subject: str) -> dict[str, Any] | None:
        return live if subject == "public" else None

    monkeypatch.setattr(grants_repo, "stored_spellings", stored)
    monkeypatch.setattr(grants_repo, "find_any_grant", find)
    found, unheld = await grants._live_grant_rows("acme", "team", _ADDRESS)
    assert found == [] and unheld is False
    assert "public" in await aliases.subject_aliases("acme", _ADDRESS)
    assert "public" in await aliases.spellings("acme", _ADDRESS)


@pytest.fixture
def over_public(monkeypatch: pytest.MonkeyPatch) -> Callable[[str, GrantState], JoinCH]:
    """Wires `namespace.join`, `namespace.leave` and `namespace.cancel_request` as
    `_ADDRESS` on `team`, a memory namespace joined by a policy, where the one row is
    stored under `public`, their older account's handle; the fake's `inserted` collects
    the rows written."""

    def wire(policy: str, row: GrantState) -> JoinCH:
        async def tie(org: str, subject: str, **_: Any) -> tuple[list[str], bool]:
            return [_ADDRESS, "public"], False

        async def find(org: str, namespace: str, subject: str) -> GrantState | None:
            return row if subject == "public" else None

        async def quiet(*_: Any, **__: Any) -> None:
            return None

        ch = wire_join(monkeypatch, directory_row(kind="memory", join_policy=policy))
        monkeypatch.setattr(registry, "resolve_subject", lambda *_a, **_k: _ADDRESS)
        monkeypatch.setattr(aliases, "verified_tie", tie)
        monkeypatch.setattr(grants_repo, "find_any_grant", find)
        monkeypatch.setattr(grants_repo, "find_active_grant", find)
        monkeypatch.setattr(grants, "audit_stored_row", quiet)
        monkeypatch.setattr(ns, "tell_admins", quiet)
        return ch

    return wire


async def _join(role: str) -> NamespaceJoinOutput:
    return await ns.handle_namespace_join(
        NamespaceJoinInput(org="acme", namespace="team", role=role)
    )


def _row(role: str, status: str = "active") -> GrantState:
    return GrantState(
        role=role, granted_by="ops", status=status, pending_role=None, pending_since=None
    )


@pytest.mark.parametrize(
    ("policy", "row", "role", "written"),
    [
        ("open", _row("writer", "pending"), "viewer", "active"),
        ("open", _row("writer"), "viewer", "active"),
        ("approval", _row("viewer"), "writer", "pending"),
    ],
    ids=["beside_a_request", "beside_a_higher_grant", "a_request_beside_a_grant"],
)
async def test_a_join_counts_and_writes_no_row_under_it(
    over_public: Callable[[str, GrantState], JoinCH],
    policy: str,
    row: GrantState,
    role: str,
    written: str,
) -> None:
    """Fails when a join by a person whose older account's handle is `public` counts the
    row under it as theirs, is answered with its role, which the gate admits them at
    nowhere, or writes over it: the row is the public principal's, and the join writes the
    person's own under the spelling they signed in by."""
    ch = over_public(policy, row)
    joined = await _join(role)
    assert (joined.joined, joined.role, joined.status) == (written == "active", role, written)
    assert [(r["subject"], r["role"], r["status"], r["pending_role"]) for r in ch.inserted] == [
        (_ADDRESS, role, written, None)
    ]


async def test_a_join_as_it_writes_no_row(
    over_public: Callable[[str, GrantState], JoinCH], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a join as `public`, a subject only a server with sign-in off takes from
    a request, writes a grant under the reserved subject."""
    ch = over_public("open", _row("writer", "pending"))
    monkeypatch.setattr(registry, "resolve_subject", lambda *_a, **_k: "public")
    with pytest.raises(ValidationError) as e:
        await _join("viewer")
    _refused(e)
    assert ch.inserted == []


async def test_a_leave_takes_no_row_under_it(
    over_public: Callable[[str, GrantState], JoinCH],
) -> None:
    """Fails when a leave by a person whose older account's handle is `public` revokes the
    row under it: the public principal's grant, which every caller reads by."""
    ch = over_public("open", _row("viewer"))
    left = await ns.handle_namespace_leave(NamespaceLeaveInput(org="acme", namespace="team"))
    assert (left.left, ch.inserted) == (False, [])


async def test_a_cancelled_request_takes_no_row_under_it(
    over_public: Callable[[str, GrantState], JoinCH],
) -> None:
    """Fails when that person's `namespace.cancel_request` withdraws a request stored under
    `public`, a row that is not theirs."""
    ch = over_public("approval", _row("writer", "pending"))
    done = await ns.handle_namespace_cancel_request(
        NamespaceCancelRequestInput(org="acme", namespace="team")
    )
    assert (done.cancelled, ch.inserted) == (False, [])


async def test_a_row_under_it_is_no_standing_of_its_person(
    over_public: Callable[[str, GrantState], JoinCH],
) -> None:
    """Fails when the row under `public` counts as a grant or request of that person on
    the namespace, which confirms a closed or restricted name to them
    (`namespace_membership.kept_from`)."""
    over_public("open", _row("viewer"))
    assert await ns.holds_live_row("acme", "team", _ADDRESS) is False


@pytest.mark.parametrize("subject", ["public", " Public"])
async def test_a_revoke_of_public_takes_the_public_rows_alone(
    directory: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch, subject: str
) -> None:
    """Fails when a revoke of the public principal follows the directory's tie to the
    person whose older handle is `public` and takes that person's rows too."""
    live = {
        spelling: {"subject": spelling, "role": "viewer", "status": "active", "revoked_at": None}
        for spelling in ("public", _ADDRESS)
    }

    async def stored(org: str, namespace: str, spellings: list[str], **_: Any) -> list[str]:
        return [s for s in live if s in {x.lower() for x in spellings}]

    async def find(org: str, namespace: str, subject: str) -> dict[str, Any] | None:
        return live.get(subject)

    monkeypatch.setattr(grants_repo, "stored_spellings", stored)
    monkeypatch.setattr(grants_repo, "find_any_grant", find)
    found, unheld = await grants._live_grant_rows("acme", "team", subject)
    assert found == [("public", live["public"])] and unheld is False
    found, _ = await grants._live_grant_rows("acme", "team", _ADDRESS)
    assert found == [(_ADDRESS, live[_ADDRESS])]


def test_the_spellings_that_hold_a_subjects_grants_leave_it_to_the_public_principal() -> None:
    """Fails when `public` counts among the spellings whose grant rows are a person's, or
    a person's email among the public principal's: the directory ties the two both ways
    for an account made before the name was reserved. Fails also when the public
    principal's rows are read under the spelling a request gave, its padding included,
    and not under the subject `public` they are stored under."""
    assert aliases.grant_spellings(_ADDRESS, [_ADDRESS, "public", " Public "]) == [_ADDRESS]
    assert aliases.grant_spellings("ann", ["ann", "Ann@x.io"]) == ["ann", "Ann@x.io"]
    for principal in ("public", " Public"):
        assert aliases.grant_spellings(principal, [principal, _ADDRESS]) == ["public"]


def test_an_account_under_it_holds_the_rows_under_its_other_spellings_alone() -> None:
    """Fails when a reader keyed by an account, which the public principal never is,
    counts a row under `public` for the account stored under that handle: its rows are
    those under its other spellings, and none when it has no other."""
    assert aliases.account_grant_spellings(["public", _ADDRESS]) == [_ADDRESS]
    assert aliases.account_grant_spellings([" Public "]) == []
    assert aliases.account_grant_spellings(["ann", "Ann@x.io"]) == ["ann", "Ann@x.io"]


class _Reads:
    """A ClickHouse client that keeps what each statement binds and reads no row."""

    def __init__(self) -> None:
        self.bound: list[dict[str, Any]] = []

    async def query_one(self, sql: str, params: dict[str, Any] | None = None, **_: Any) -> None:
        self.bound.append(params or {})

    async def query_all(
        self, sql: str, params: dict[str, Any] | None = None, **_: Any
    ) -> list[dict[str, Any]]:
        self.bound.append(params or {})
        return []

    def took(self, name: str) -> list[Any]:
        """What each statement that binds `name` bound to it."""
        return [p[name] for p in self.bound if name in p]


@pytest.fixture
def reads(directory: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch) -> Iterator[_Reads]:
    """The client the grant statements go to on a server with sign-in on, where every
    route's caller is `_ADDRESS`, whom the `directory` ties to the handle `public`, the
    service account `sa:helper` inherits from them, and nobody holds an org admin row."""
    ch = _Reads()

    async def caller(*_: Any, **__: Any) -> tuple[str, str]:
        return _ADDRESS, "acme"

    async def token(*_: Any, **__: Any) -> AuthInfo:
        return AuthInfo(
            subject=_ADDRESS,
            org="acme",
            namespaces=("*",),
            roles=(Role.WRITER,),
            is_service_account=False,
        )

    async def creator(org: str, subject: str, **_: Any) -> str | None:
        return _ADDRESS if subject == "sa:helper" else None

    async def provisioned(*_: Any, **__: Any) -> None:
        return None

    async def no_org_admin(*_: Any, **__: Any) -> bool:
        return False

    for module in ("server.core.ch", registry.__name__, ns.__name__):
        monkeypatch.setattr(f"{module}.get_client", lambda: ch)
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)
    monkeypatch.setattr(registry, "resolve_subject", lambda *_a, **_k: _ADDRESS)
    monkeypatch.setattr(me_callers, "whole_namespace_caller", caller)
    monkeypatch.setattr(me_callers, "require_authed_caller", caller)
    monkeypatch.setattr(me_callers, "require_authed_info", token)
    monkeypatch.setattr(service_accounts, "inheriting_creator", creator)
    monkeypatch.setattr(service_accounts, "read_inheriting_creator", creator)
    monkeypatch.setattr(personal_namespace, "ensure_personal_namespace", provisioned)
    monkeypatch.setattr(org_admins, "is_admin", no_org_admin)
    yield ch
    personal_namespace._seen.clear()
    delegation._account_active.clear()


_Read = Callable[[_Reads], Awaitable[Any]]
# The account under the handle `public`, as an access explanation resolves the person.
_PERSON = access_explain._Person(
    "public", ReaderIdentity("public", frozenset({_ADDRESS}), frozenset())
)
# The readers of a subject's grants this file drives, each with the parameter its
# statement matches a grant row's subject against: those keyed by the caller, `_ADDRESS`,
# or by a token that inherits from them, then those keyed by the account's handle,
# `public`. A reader that is not listed here is not checked.
_GRANT_READS: dict[str, tuple[_Read, str]] = {
    "personal_namespace": (
        lambda ch: personal_namespace.ensure_personal_namespace_cached(
            org="acme", subject=_ADDRESS, is_service_account=False
        ),
        "subs",
    ),
    "directory_standing": (lambda ch: registry._my_standing("acme", _ADDRESS), "subjects"),
    "admin_of": (lambda ch: me_callers.caller_admin_of("acme", "team", _ADDRESS), "subs"),
    "role_on": (lambda ch: me_callers.caller_role_on("acme", "team", _ADDRESS), "subs"),
    "sharing_summary": (lambda ch: me_routes.me_sharing_summary(cast(Request, None)), "subs"),
    "own_admin": (lambda ch: maintainers.holds_own_admin(ch, "acme", "team", _ADDRESS), "subs"),
    "tracker_sources": (
        lambda ch: tracker_sources._caller_grants("acme", _ADDRESS, ["team"]),
        "subs",
    ),
    "list_mine": (
        lambda ch: ns.handle_namespace_list_mine(NamespaceListMineInput(org="acme")),
        "subs",
    ),
    "taken_up": (lambda ch: ns._grant_state(ch, "acme", _ADDRESS), "subs"),
    "inherited_list": (lambda ch: ns._inherited_rows(ch, "acme", "sa:helper", set()), "subs"),
    "invitation_maker": (lambda ch: invites._maker_admin("acme", "team", "public"), "subs"),
    "source_owner": (lambda ch: connections.owner_writes("acme", "team", "public"), "subs"),
    "explained_person": (
        lambda ch: access_explain._granted("acme", "team", _PERSON, direct=True),
        "subs",
    ),
    "person_audience": (
        lambda ch: field_access._audience("acme", "team", reach.Audience("user", "public")),
        "subs",
    ),
}


@pytest.mark.parametrize("reader", sorted(_GRANT_READS))
async def test_no_grant_statement_of_its_person_matches_a_row_under_it(
    reads: _Reads, reader: str
) -> None:
    """Fails when a statement that reads the grants of a person whose older account's
    handle is `public`, of a token that inherits from them, or of that account named by
    its handle, matches the subject `public`: the row under it is the public principal's,
    which the gate counts for no person."""
    read, name = _GRANT_READS[reader]
    await read(reads)
    assert {tuple(bound) for bound in reads.took(name)} == {(_ADDRESS,)}


async def test_the_tokens_listed_to_its_person_are_theirs_and_no_namespace_it_administers(
    reads: _Reads,
) -> None:
    """Fails when the token list of that person names a namespace as theirs to administer
    through the row under `public`, or leaves out a token they made under that handle."""
    await me_service_accounts.me_service_accounts_list(cast(Request, None))
    assert reads.bound[-1] == {"org": "acme", "subs": [_ADDRESS, "public"], "admins": [_ADDRESS]}


def _matched(sql: str, column: str, params: dict[str, Any]) -> list[str]:
    """The list a statement matches `lower(column)` against."""
    found = re.search(rf"lower\({column}\) IN \{{(\w+):Array\(String\)\}}", sql)
    assert found is not None, sql
    return list(params[found.group(1)])


class _Deactivated:
    """A ClickHouse client over an org whose one account, the one under the handle
    `public`, is deactivated and whose one grant row is the public principal's live viewer
    grant: `query_one` answers a standing statement from the lists it matches an owner and
    a grant's subject against, and `query_all` reads no active account."""

    owned, live = 1, 1

    async def query_one(self, sql: str, params: dict[str, Any], **_: Any) -> dict[str, int]:
        owned = self.owned * int("public" in _matched(sql, "owner_email", params))
        held = int("public" in _matched(sql, "subject", params))
        return {
            "owned": owned,
            "owned_live": 0,
            "granted": held,
            "granted_live": held * self.live,
            "best_rank": held * self.live,
        }

    async def query_all(self, sql: str, params: dict[str, Any], **_: Any) -> list[dict[str, Any]]:
        return []


class _Released(_Deactivated):
    """`_Deactivated` once the account is released: no row names `public` as its owner,
    and the one grant row under `public` is ended."""

    owned, live = 0, 0


@pytest.fixture
def untied(reads: _Reads, monkeypatch: pytest.MonkeyPatch) -> None:
    """The `reads` world once the account under the handle `public` is not active: the
    directory, which ties active accounts, ties that handle to no other spelling."""

    async def no_account(org: str, subject: str, ch: Any, **_: Any) -> list[dict[str, Any]]:
        return []

    monkeypatch.setattr(aliases, "_rows_in_clickhouse", no_account)


async def test_a_creators_standing_counts_its_account_and_no_row_under_it(
    reads: _Reads, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the standing a delegated token's gate reads of its creator counts the
    public principal's grant as the highest the creator holds, or leaves the account under
    the handle `public` out of the creator's."""
    monkeypatch.setattr("server.core.ch.get_client", _Deactivated)
    account = await delegation._creator_account("acme", _ADDRESS)
    assert (account.active, account.best_grant) == (False, None)


@pytest.mark.parametrize("org", [_Deactivated, _Released], ids=["a_live_row", "ended_rows"])
async def test_a_creator_under_its_handle_holds_no_standing_through_a_row_under_it(
    untied: None, monkeypatch: pytest.MonkeyPatch, org: type[_Deactivated]
) -> None:
    """Fails when the standing of a creator named by the handle `public`, the canonical
    subject of that account, counts the public principal's live grant as the creator's
    best, or reads the creator, its account released and the rows under `public` ended, as
    a subject with neither an account nor a grant, which is active."""
    monkeypatch.setattr("server.core.ch.get_client", org)
    account = await delegation._creator_account("acme", "public")
    assert (account.active, account.best_grant) == (False, None)


@pytest.mark.parametrize("org", [_Deactivated, _Released], ids=["a_live_row", "ended_rows"])
async def test_an_owner_is_not_in_standing_through_a_row_under_it(
    untied: None, monkeypatch: pytest.MonkeyPatch, org: type[_Deactivated]
) -> None:
    """Fails when a connected account's owner stored under the handle `public`, the
    canonical subject every caller passes for that account, stays in standing through the
    public principal's live grant once its account is deactivated, or, its account
    released and the rows under `public` ended, as a subject with neither an account nor
    a grant."""

    async def admitted(subject: str, **_: Any) -> bool:
        return False

    async def no_cutoffs(spellings: list[str], **_: Any) -> dict[str, int | None]:
        return {}

    # The account's standing alone decides: the reader resolves the handle to itself, and
    # nothing else refuses the owner.
    monkeypatch.setattr("server.core.ch.get_client", org)
    monkeypatch.setattr(connections.scim, "refuses_subject", admitted)
    monkeypatch.setattr(connections.revocation, "cutoffs", no_cutoffs)
    with pytest.raises(connections.OwnerUnavailable):
        await connections._standing("acme", "public", 0)


async def test_under_postgres_a_standing_matches_its_grants_against_the_holders(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a standing statement on the Postgres heads matches a grant's subject
    against the list it matches an account's owner against, which keeps `public`."""
    asked: list[tuple[str, tuple[Any, ...]]] = []

    async def tied(org: str, subject: str, **_: Any) -> list[str]:
        return [_ADDRESS, "public"]

    async def fetch_rows(sql: str, *args: Any) -> list[dict[str, Any]]:
        asked.append((sql, args))
        return []

    monkeypatch.setattr(aliases, "subject_aliases", tied)
    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "fetch_rows", fetch_rows)
    delegation._account_active.clear()
    try:
        await delegation._creator_account("acme", _ADDRESS)
    finally:
        delegation._account_active.clear()
    await connections.store.account_active("acme", [_ADDRESS, "public"], [_ADDRESS])
    for sql, args in asked:
        # Each half probes its index once per spelling of its own list.
        owners, grants_read = sql.split("CROSS JOIN (")
        assert "owner_email" in owners and "$2::text[]" in owners and "$3" not in owners
        assert "lower(subject) = s.spelling" in grants_read
        assert "$3::text[]" in grants_read and "$2" not in grants_read
        assert args == ("acme", [_ADDRESS, "public"], [_ADDRESS])
    assert len(asked) == 2


async def test_a_direct_role_of_its_person_is_not_read_from_a_row_under_it(
    directory: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the public principal's grant is answered as the direct role of that
    person."""

    async def active_on(org: str, namespace: str, **_: Any) -> list[dict[str, Any]]:
        return [{"subject": "public", "role": "admin"}]

    monkeypatch.setattr(grants_repo, "active_on", active_on)
    assert await direct_roles("acme", "team", [_ADDRESS]) == {_ADDRESS: None}


@pytest.mark.parametrize(("tied", "role"), [(True, Role.VIEWER), (False, None)])
async def test_a_direct_role_of_the_account_under_its_handle_is_its_own_grant(
    directory: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch, tied: bool, role: Role | None
) -> None:
    """Fails when the public principal's grant is answered as the direct role of the
    account stored under the handle `public`, the subject a steward of that account is
    kept under: its role is the grant under its verified email, and none with no account
    tied to the handle."""

    async def active_on(org: str, namespace: str, **_: Any) -> list[dict[str, Any]]:
        return [{"subject": "public", "role": "admin"}, {"subject": _ADDRESS, "role": "viewer"}]

    async def no_account(org: str, subject: str, ch: Any, **_: Any) -> list[dict[str, Any]]:
        return []

    monkeypatch.setattr(grants_repo, "active_on", active_on)
    if not tied:
        monkeypatch.setattr(aliases, "_rows_in_clickhouse", no_account)
    assert await direct_roles("acme", "team", ["public"]) == {"public": role}


async def test_a_row_under_it_is_another_holders_to_its_person(
    reads: _Reads, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when that person completes, without admin, the registration of a namespace
    the public principal holds a grant on: nobody else may hold one there."""

    async def held_by_others(
        org: str, namespaces: list[str], subjects: list[str], **_: Any
    ) -> set[str]:
        # The one live grant there is the public principal's.
        return set() if "public" in subjects else set(namespaces)

    monkeypatch.setattr(grants_repo, "held_by_others", held_by_others)
    row = {"tags": [AUTO_REGISTER_TAG], "owner_email": _ADDRESS}
    assert await registry.owners_complete("acme", {"team": row}, _ADDRESS) == set()


async def test_the_requests_its_person_decides_are_read_under_their_own_spellings(
    directory: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the requests that person may decide are read as for an admin of the
    namespaces the public principal holds a grant on, or leave out a request under
    `public` as their own."""
    auth = AuthInfo(
        subject=_ADDRESS,
        org="acme",
        namespaces=("*",),
        roles=(Role.ADMIN,),
        is_service_account=False,
    )
    read: list[list[str]] = []

    async def decidable(auth: AuthInfo, org: str, subjects: list[str], **_: Any) -> list[Any]:
        read.append(subjects)
        return []

    monkeypatch.setattr(grants, "current_auth", lambda: auth)
    monkeypatch.setattr(grants, "_decidable", decidable)
    await grants.handle_grants_pending_for_me(GrantsPendingForMeInput(org="acme"))
    assert read == [[_ADDRESS]]


async def test_a_row_under_it_keeps_no_grant_of_its_persons_tokens(
    reads: _Reads, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the revoke of an address no verified account holds keeps the grants of
    the tokens that person made, as for an account that still holds an active grant of
    its own there, because the public principal holds one."""
    revoked = "old@example.com"
    creators: list[list[str]] = []

    async def reached(org: str, subject: str, **_: Any) -> list[str]:
        return [revoked, _ADDRESS]

    async def stored(org: str, namespace: str, spellings: list[str], **_: Any) -> list[str]:
        return [s for s in spellings if s == "public"]

    async def tokens_of(org: str, made_by: list[str], **_: Any) -> list[str]:
        creators.append(made_by)
        return []

    monkeypatch.setattr(aliases, "spellings", reached)
    monkeypatch.setattr(grants_repo, "stored_spellings", stored)
    monkeypatch.setattr(token_grants, "_unrevoked_tokens_of", tokens_of)
    await token_grants.cascade_revoke_to_created_tokens("acme", "team", revoked, unheld=True)
    assert creators == [[revoked, _ADDRESS]]


async def test_a_row_under_it_keeps_no_grant_of_the_tokens_made_under_its_handle(
    reads: _Reads, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the revoke of an address only an unverified account under the handle
    `public` names keeps the grants of the tokens made under that handle, as for an
    account that still holds an active grant of its own there, because the public
    principal holds one."""
    creators: list[list[str]] = []

    async def unverified(
        org: str, subject: str, ch: Any, *, verified: bool, **_: Any
    ) -> list[dict[str, Any]]:
        return [] if verified else [dict(_ACCOUNT)]

    async def stored(org: str, namespace: str, spellings: list[str], **_: Any) -> list[str]:
        return [s for s in spellings if s == "public"]

    async def tokens_of(org: str, made_by: list[str], **_: Any) -> list[str]:
        creators.append(made_by)
        return []

    monkeypatch.setattr(aliases, "_rows_in_clickhouse", unverified)
    monkeypatch.setattr(grants_repo, "stored_spellings", stored)
    monkeypatch.setattr(token_grants, "_unrevoked_tokens_of", tokens_of)
    await token_grants.cascade_revoke_to_created_tokens("acme", "team", _ADDRESS, unheld=True)
    assert creators == [[_ADDRESS, "public"]]


async def test_the_grants_that_rank_a_default_namespace_leave_out_a_row_under_it(
    reads: _Reads,
) -> None:
    """Fails when the grants that rank that person's default namespace, or that of a
    token inheriting from them, include the public principal's."""
    assert await caller_home._ranked_subjects(None, "acme", _ADDRESS) == [_ADDRESS]
    assert await caller_home._ranked_subjects(None, "acme", "sa:helper") == ["sa:helper", _ADDRESS]


async def test_a_join_of_an_inheriting_token_reads_no_row_under_its_creators_handle(
    reads: _Reads, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the role a join answers an inheriting service account with is read from
    the row under `public`, for a creator whose older account's handle it is."""
    read: list[list[str]] = []

    async def role(org: str, namespace: str, spellings: list[str]) -> Role | None:
        read.append(spellings)
        return None

    monkeypatch.setattr(authz, "read_grant_role", role)
    asked = NamespaceJoinInput(org="acme", namespace="team", role="viewer")
    assert await ns._inherited_role(asked, "sa:helper") is None
    assert read == [[_ADDRESS]]


@pytest.fixture
def made_under_public(
    directory: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> Iterator[None]:
    """The row of the service account `sa:helper` says it inherits from its creator,
    stored as `public`: the account under that handle made it before the name was
    reserved."""

    async def row(org: str, sa_subject: str, **_: Any) -> dict[str, Any]:
        return {
            "created_by": "public",
            "inherit_creator_grants": 1,
            "kind": "",
            "revoked_at": None,
        }

    service_accounts._creators.clear()
    monkeypatch.setattr(service_accounts, "_creator_row", row)
    yield
    service_accounts._creators.clear()


async def test_a_token_made_under_its_handle_reads_through_no_row_under_it(
    made_under_public: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a service account whose row names the handle `public` as its creator
    reads through the public principal's grants as that creator's: at the gate's grant
    read, in the role a join answers it with, in its namespace list or in the grants that
    rank its default namespace."""
    asked: list[str] = []
    read: list[list[str]] = []
    ch = _Reads()

    async def role_for(org: str, namespace: str, subject: str) -> Role | None:
        asked.append(subject)
        return None

    async def role(org: str, namespace: str, spellings: list[str]) -> Role | None:
        read.append(spellings)
        return None

    monkeypatch.setattr(authz, "grant_role_for", role_for)
    monkeypatch.setattr(authz, "read_grant_role", role)
    assert await service_accounts.inheriting_creator("acme", "sa:helper") is None
    assert await authz._lookup_grant("acme", "team", "sa:helper") is None
    assert asked == ["sa:helper"]
    join = NamespaceJoinInput(org="acme", namespace="team", role="viewer")
    assert await ns._inherited_role(join, "sa:helper") is None
    assert await ns._inherited_rows(ch, "acme", "sa:helper", set()) == []
    assert (read, ch.bound) == ([], [])
    assert await caller_home._ranked_subjects(None, "acme", "sa:helper") == ["sa:helper"]


async def test_an_account_named_by_its_handle_is_read_under_its_other_spellings(
    directory: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a reader keyed by an account asks the gate about the handle `public`,
    which the gate reads as the public principal, or reads the directory for any other
    account, which the gate ties itself."""
    assert await aliases.account_grant_subjects("acme", "public") == [_ADDRESS]
    assert await aliases.account_grant_subjects("acme", "public", tied=["public"]) == []

    async def unread(*_: Any, **__: Any) -> list[Any]:
        pytest.fail("the directory was read for an account the gate ties itself")

    monkeypatch.setattr(aliases, "subject_aliases", unread)
    monkeypatch.setattr(aliases, "_rows", unread)
    for account in ("ann", _ADDRESS, "sa:helper"):
        assert await aliases.account_grant_subjects("acme", account) == [account]
    tied = ["public", _ADDRESS, "x-alias@example.com"]
    assert await aliases.account_grant_subjects("acme", "public", tied=tied) == tied[1:]


async def test_the_account_under_the_handle_is_read_by_the_addresses_of_its_own_rows(
    accounts: list[dict[str, Any]], directory: list[dict[str, Any]]
) -> None:
    """Fails when the spellings of the account stored under the handle `public` hold the
    handle of another account, one that keeps `public` as its stored address: the
    directory ties the name to both, and the account's spellings are the handle and the
    addresses of its own rows. Fails also when any other handle is read otherwise than
    the directory ties it."""
    accounts.append(dict(_OTHER))
    for fresh in (False, True):
        tied = await aliases.account_spellings("acme", "public", fresh=fresh)
        assert tied == ["public", _ADDRESS]
        assert await aliases.account_spellings("acme", "lee", fresh=fresh) == ["lee", "public"]
        assert await aliases.account_spellings("acme", _ADDRESS, fresh=fresh) == [
            _ADDRESS,
            "public",
        ]
    assert await aliases.account_grant_subjects("acme", "public") == [_ADDRESS]
    accounts.append({"owner_email": "public", "contact_email": _SECOND, "alias": 0})
    assert await aliases.account_spellings("acme", "public") == ["public", _ADDRESS, _SECOND]
    assert await aliases.account_grant_subjects("acme", "public") == [_ADDRESS, _SECOND]


async def test_an_unread_directory_leaves_the_account_under_the_handle_no_address(
    directory: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a failed read of the rows of the account stored under the handle
    `public` is taken for an account with an address, goes unnoted, or, for a reader that
    asks past the cache, does not raise."""

    async def down(*_: Any, **__: Any) -> list[dict[str, Any]]:
        raise OSError("the directory is down")

    monkeypatch.setattr(aliases, "_rows_in_clickhouse", down)
    fail_closed.reset()
    assert await aliases.account_spellings("acme", "public") == ["public"]
    assert fail_closed.unreadable()
    assert await aliases.account_grant_subjects("acme", "public") == []
    with pytest.raises(OSError):
        await aliases.account_spellings("acme", "public", fresh=True)


# The grant rows of the `granted` world, (namespace, stored subject) to (role, field
# classes). `team`, `notes` and `vault` hold the public principal's row alone; the others
# hold one under the verified email of the account stored under the handle `public`.
_ROWS: dict[tuple[str, str], tuple[str, tuple[str, ...]]] = {
    ("team", "public"): ("admin", ()),
    ("notes", "public"): ("viewer", ("pay",)),
    ("vault", "public"): ("admin", ()),
    ("docs", _ADDRESS): ("admin", ()),
    ("wiki", _ADDRESS): ("viewer", ("pay",)),
    ("safe", _ADDRESS): ("viewer", ()),
}
_RESTRICTED = frozenset({"vault", "safe"})


class _Namespaces:
    """A directory of plain namespaces, those of `_RESTRICTED` restricted: none is a
    repository or a branch, and no repository's audience names a principal."""

    async def is_restricted(self, org: str, namespace: str) -> bool:
        return namespace in _RESTRICTED

    def code_entry(self, org: str, namespace: str) -> None:
        return None

    async def is_repository(self, org: str, namespace: str, **_: bool) -> bool:
        return False

    async def trunk_of(self, org: str, namespace: str) -> str:
        return ""

    def inheriting_branches(self, org: str, trunks: Any) -> dict[str, tuple[str, ...]]:
        return {}

    async def audience_granted(self, org: str, grants: Any) -> frozenset[str]:
        return frozenset()


@pytest.fixture
def granted(reads: _Reads, monkeypatch: pytest.MonkeyPatch) -> None:
    """The `reads` world over the grant rows `_ROWS`. The gate's uncached read answers the
    highest role under the spellings it is given, and its cached map counts a subject's
    rows as `grant_cache._read` does: those under the spellings the directory ties to it,
    a row under `public` for the public principal alone."""

    async def role(org: str, namespace: str, spellings: list[str]) -> Role | None:
        under = aliases.lowered(spellings)
        ranks = [grant_rank(r) for (n, s), (r, _) in _ROWS.items() if n == namespace and s in under]
        return rank_role(max(ranks, default=0))

    async def read(org: str, subject: str) -> grant_cache.GrantMap:
        own = principals.is_public(subject)
        tied = [subject] if own else await aliases.subject_aliases(org, subject)
        ranks: dict[str, int] = {}
        classes: dict[str, frozenset[str]] = {}
        for (namespace, under), (granted_role, listed) in _ROWS.items():
            if under not in aliases.lowered(tied):
                continue
            admits = own or under != "public"
            ranks[namespace] = max(ranks.get(namespace, 0), grant_rank(granted_role) * admits)
            if admits and listed:
                classes[namespace] = frozenset(listed)
        return grant_cache.GrantMap(ranks=ranks, held=tuple(tied), classes=classes)

    namespaces = _Namespaces()
    monkeypatch.setattr(authz, "read_grant_role", role)
    monkeypatch.setattr(grant_cache, "_read", read)
    monkeypatch.setattr("server.auth.directory.directory", lambda: namespaces)
    for module in (authz, access_explain, copy_rule_standing):
        monkeypatch.setattr(module, "directory", lambda: namespaces)


async def test_an_invitation_stands_on_its_makers_own_grants_and_no_row_under_it(
    granted: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a link made by the account stored under the handle `public` stands on
    the public principal's admin grant, or does not stand on the admin grant under the
    account's verified email."""

    async def active(org: str, creator: str) -> bool:
        return True

    monkeypatch.setattr(invites, "creator_account_active", active)
    assert await invites._maker_admin("acme", "team", "public") is None
    assert await invites._maker_admin("acme", "docs", "public") == "grant"
    assert await invites._maker_admin("acme", "wiki", "public") is None


async def test_a_sources_owner_writes_on_its_own_grants_and_no_row_under_it(
    granted: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a source whose owner is stored under the handle `public` is copied or
    read live on the public principal's grant, or stops although the owner's verified
    email holds a writer grant."""

    async def active(src: Any) -> bool:
        return True

    monkeypatch.setattr(connections, "_worker_owner_active", active)
    for namespace, writes in (("team", False), ("docs", True), ("wiki", False)):
        src = SimpleNamespace(org="acme", namespace=namespace, owner_subject="public")
        assert await connections.owner_writes("acme", namespace, "public") is writes
        assert await connections.team_owner_standing(cast(Any, src)) is writes


async def test_a_copy_rule_stands_on_its_owners_own_grants_and_no_row_under_it(
    granted: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a copy rule whose owner is stored under the handle `public` runs on the
    public principal's grants, or is stopped although the owner's verified email reads the
    source and writes the destination."""

    async def no_cutoffs(subjects: list[str], **_: Any) -> dict[str, int | None]:
        return {}

    async def admitted(*_: Any, **__: Any) -> bool:
        return False

    async def quiet(*_: Any, **__: Any) -> None:
        return None

    monkeypatch.setattr(revocation, "cutoffs", no_cutoffs)
    monkeypatch.setattr(scim, "refuses_auth", admitted)
    monkeypatch.setattr("server.auth.tenancy.ensure_held", quiet)
    at = datetime(2031, 5, 7, 12)
    standing = copy_rule_standing.standing
    assert await standing("acme", "public", "team", "team", at) == "owner_lost_access"
    assert await standing("acme", "public", "wiki", "docs", at) == "ok"
    assert await standing("acme", "public", "wiki", "wiki", at) == "owner_lost_access"


@pytest.mark.parametrize(
    ("namespace", "code"),
    [("team", None), ("docs", "namespace_grant"), ("vault", None), ("safe", "namespace_grant")],
)
async def test_an_explanation_reads_the_persons_own_grants_and_no_row_under_it(
    granted: None, monkeypatch: pytest.MonkeyPatch, namespace: str, code: str | None
) -> None:
    """Fails when an access explanation for the person whose account is stored under the
    handle `public` counts the public principal's grant as theirs, or misses the grant
    under their verified email, on a plain namespace or a restricted one."""

    async def no_admin(org: str, subject: str) -> bool:
        return False

    monkeypatch.setattr(access_explain, "_org_admin", no_admin)
    monkeypatch.setattr(settings, "restricted_serve", True)
    assert await access_explain._admitted("acme", namespace, _PERSON) == code


@pytest.mark.parametrize(
    ("namespace", "code"),
    [("team", "namespace_grant"), ("docs", None), ("vault", "namespace_grant"), ("safe", None)],
)
async def test_an_explanation_of_the_public_principal_reads_the_rows_under_it(
    granted: None, monkeypatch: pytest.MonkeyPatch, namespace: str, code: str | None
) -> None:
    """Fails when an access explanation for `public`, named where no account with a
    verified email is stored under that handle, reads anything but the public principal's
    own rows."""

    async def no_admin(org: str, subject: str) -> bool:
        return False

    monkeypatch.setattr(access_explain, "_org_admin", no_admin)
    monkeypatch.setattr(settings, "restricted_serve", True)
    principal = access_explain._Person("public", ReaderIdentity("public", frozenset(), frozenset()))
    assert await access_explain._admitted("acme", namespace, principal) == code


async def test_a_person_audience_reaches_the_persons_own_grants_and_no_row_under_it(
    granted: None,
) -> None:
    """Fails when the reach of a person audience whose account is stored under the handle
    `public` holds the namespaces the public principal is granted, or leaves out those
    granted to the person's verified email."""
    assert await reach._person_reach("acme", "public") == {"docs", "wiki", "safe"}


async def test_a_person_audience_reads_the_persons_own_classes_and_no_row_under_it(
    granted: None,
) -> None:
    """Fails when a read narrowed to a person audience whose account is stored under the
    handle `public` shows the field classes of the public principal's grants, every class
    where that grant is admin, or masks the classes the person's verified email holds."""
    audience = reach.Audience("user", "public")
    assert await field_access._audience("acme", "team", audience) == Held(False)
    assert await field_access._audience("acme", "notes", audience) == Held(False)
    assert await field_access._audience("acme", "docs", audience) == EVERY
    assert await field_access._audience("acme", "wiki", audience) == Held(False, frozenset({"pay"}))


async def test_a_sources_owner_writes_past_a_tie_cached_for_its_verified_email(
    granted: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the uncached check of a source's owner stored under the handle `public`
    reads its verified email's grants through a tie this process cached while another
    address was the account's: the writer grant under that address is not the owner's."""
    departed = "departed@example.com"
    monkeypatch.setitem(_ROWS, ("lab", departed), ("writer", ()))
    aliases._CACHE.put(("acme", _ADDRESS), (_ADDRESS, departed), started=time.monotonic())
    assert await aliases.subject_aliases("acme", _ADDRESS) == [_ADDRESS, departed]
    assert await connections.owner_writes("acme", "lab", "public") is False


@pytest.fixture
def standing_readers(granted: None, monkeypatch: pytest.MonkeyPatch) -> None:
    """The `granted` world where nothing but its grants decides a reader of the account
    stored under the handle `public`: the account is active, is no org admin, and no
    revocation, provisioning state or cell refuses it."""

    async def yes(*_: Any, **__: Any) -> bool:
        return True

    async def no(*_: Any, **__: Any) -> bool:
        return False

    async def no_cutoffs(subjects: list[str], **_: Any) -> dict[str, int | None]:
        return {}

    async def quiet(*_: Any, **__: Any) -> None:
        return None

    monkeypatch.setattr(invites, "creator_account_active", yes)
    monkeypatch.setattr(connections, "_worker_owner_active", yes)
    monkeypatch.setattr(access_explain, "_org_admin", no)
    monkeypatch.setattr(settings, "restricted_serve", True)
    monkeypatch.setattr(revocation, "cutoffs", no_cutoffs)
    monkeypatch.setattr(scim, "refuses_auth", no)
    monkeypatch.setattr("server.auth.tenancy.ensure_held", quiet)


@pytest.fixture
def two_addresses(
    accounts: list[dict[str, Any]], standing_readers: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The account stored under the handle `public` holds a second verified address,
    `_SECOND`: its one grant on `lab` is under that address, and on `wiki` each address
    holds a viewer grant that lists a class of its own."""
    accounts.append({"owner_email": "public", "contact_email": _SECOND, "alias": 0})
    monkeypatch.setitem(_ROWS, ("lab", _SECOND), ("admin", ()))
    monkeypatch.setitem(_ROWS, ("wiki", _SECOND), ("viewer", ("health",)))


async def test_a_role_of_the_account_under_the_handle_is_the_highest_under_its_addresses(
    two_addresses: None,
) -> None:
    """Fails when the role of the account stored under the handle `public` is read under
    its first verified address alone: the grant is under its second."""
    assert await authz.account_grant_role("acme", "lab", "public") == Role.ADMIN
    assert await authz.account_grant_role("acme", "lab", "public", direct=True) == Role.ADMIN
    assert await authz.account_grant_role("acme", "wiki", "public") == Role.VIEWER
    assert await authz.account_grant_role("acme", "team", "public") is None


async def test_a_copy_rule_stands_on_the_grants_under_each_address_of_its_owner(
    two_addresses: None,
) -> None:
    """Fails when the standing of a copy rule whose owner is stored under the handle
    `public` judges the owner's first verified address alone: the second reads the source
    and writes the destination."""
    at = datetime(2031, 5, 7, 12)
    assert await copy_rule_standing.standing("acme", "public", "lab", "lab", at) == "ok"
    # The source under one address, the destination under the other.
    assert await copy_rule_standing.standing("acme", "public", "docs", "lab", at) == "ok"
    assert await copy_rule_standing.standing("acme", "public", "lab", "team", at) == (
        "owner_lost_access"
    )


async def test_a_person_audience_reads_the_classes_under_each_address_of_the_person(
    two_addresses: None,
) -> None:
    """Fails when a read narrowed to a person audience whose account is stored under the
    handle `public` shows the classes of the person's first verified address alone: every
    class where the second holds admin, else the classes either lists."""
    audience = reach.Audience("user", "public")
    assert await field_access._audience("acme", "lab", audience) == EVERY
    assert await field_access._audience("acme", "wiki", audience) == Held(
        False, frozenset({"pay", "health"})
    )


async def test_a_person_audience_reaches_the_grants_under_each_address_of_the_person(
    two_addresses: None,
) -> None:
    """Fails when the reach of a person audience whose account is stored under the handle
    `public` holds the namespaces granted to the person's first verified address alone."""
    assert await reach._person_reach("acme", "public") == {"docs", "wiki", "safe", "lab"}


async def test_no_reader_of_the_account_under_the_handle_counts_another_accounts_grant(
    accounts: list[dict[str, Any]], standing_readers: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a reader keyed by the account stored under the handle `public` counts
    the grant of another account, one that keeps `public` as its stored address: that
    account's handle is no spelling of this one."""
    accounts.append(dict(_OTHER))
    monkeypatch.setitem(_ROWS, ("lab", "lee"), ("admin", ("pay",)))
    src = SimpleNamespace(org="acme", namespace="lab", owner_subject="public")
    audience = reach.Audience("user", "public")
    at = datetime(2031, 5, 7, 12)
    assert await invites._maker_admin("acme", "lab", "public") is None
    assert await connections.owner_writes("acme", "lab", "public") is False
    assert await connections.team_owner_standing(cast(Any, src)) is False
    assert await copy_rule_standing.standing("acme", "public", "lab", "lab", at) == (
        "owner_lost_access"
    )
    assert await access_explain._admitted("acme", "lab", _PERSON) is None
    assert await reach._person_reach("acme", "public") == {"docs", "wiki", "safe"}
    assert await field_access._audience("acme", "lab", audience) == Held(False)
    # The other account's own grant is read under its own handle.
    assert await authz.account_grant_role("acme", "lab", "lee") == Role.ADMIN


class _Counted:
    """A ClickHouse client that keeps the lists each standing statement matches an owner
    and a grant's subject against, and counts one live account with no grant."""

    def __init__(self) -> None:
        self.matched: list[tuple[list[str], list[str]]] = []

    async def query_one(self, sql: str, params: dict[str, Any], **_: Any) -> dict[str, int]:
        owners = _matched(sql, "owner_email", params)
        self.matched.append((owners, _matched(sql, "subject", params)))
        return {"owned": 1, "owned_live": 1, "granted": 0, "granted_live": 0, "best_rank": 0}

    async def query_all(self, sql: str, params: dict[str, Any], **_: Any) -> list[dict[str, Any]]:
        return []


async def test_the_standing_of_the_account_under_the_handle_counts_its_own_rows_alone(
    accounts: list[dict[str, Any]], reads: _Reads, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the standing of a creator or of a connected account's owner stored
    under the handle `public` matches an account's owner, a grant's subject or a
    revocation against the handle of another account, one that keeps `public` as its
    stored address."""
    accounts.append(dict(_OTHER))
    ch = _Counted()
    asked: list[list[str]] = []

    async def resolved(org: str, subject: str) -> ReaderIdentity:
        return ReaderIdentity(subject, frozenset({_ADDRESS}), frozenset())

    async def admitted(subject: str, **_: Any) -> bool:
        return False

    async def no_cutoffs(spellings: list[str], **_: Any) -> dict[str, int | None]:
        asked.append(list(spellings))
        return {}

    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    monkeypatch.setattr(connections, "resolve_reader", resolved)
    monkeypatch.setattr(connections.scim, "refuses_subject", admitted)
    monkeypatch.setattr(connections.revocation, "cutoffs", no_cutoffs)
    delegation._account_active.clear()
    await delegation._creator_account("acme", "public")
    await connections._standing("acme", "public", 0)
    assert ch.matched == [(["public", _ADDRESS], [_ADDRESS])] * 2
    assert asked == [["public", _ADDRESS]]


async def test_a_direct_role_of_the_account_under_the_handle_is_no_other_accounts_grant(
    accounts: list[dict[str, Any]], directory: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the direct role of the account stored under the handle `public` is the
    grant of another account, one that keeps `public` as its stored address."""
    accounts.append(dict(_OTHER))

    async def active_on(org: str, namespace: str, **_: Any) -> list[dict[str, Any]]:
        return [{"subject": "lee", "role": "admin"}, {"subject": _ADDRESS, "role": "viewer"}]

    monkeypatch.setattr(grants_repo, "active_on", active_on)
    held = await direct_roles("acme", "team", ["public", "lee"])
    assert held == {"public": Role.VIEWER, "lee": Role.ADMIN}


async def test_another_accounts_grant_keeps_no_grant_of_the_tokens_made_under_the_handle(
    accounts: list[dict[str, Any]], reads: _Reads, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the revoke of an address no verified account holds keeps the grants of
    the tokens made under the handle `public`, as for an account that still holds an
    active grant of its own there, because another account, one that keeps `public` as its
    stored address, holds one."""
    revoked = "old@example.com"
    creators: list[list[str]] = []

    async def reached(org: str, subject: str, **_: Any) -> list[str]:
        return [revoked, "public"]

    async def stored(org: str, namespace: str, spellings: list[str], **_: Any) -> list[str]:
        return [s for s in spellings if s == "lee"]

    async def tokens_of(org: str, made_by: list[str], **_: Any) -> list[str]:
        creators.append(made_by)
        return []

    accounts.append(dict(_OTHER))
    monkeypatch.setattr(aliases, "spellings", reached)
    monkeypatch.setattr(grants_repo, "stored_spellings", stored)
    monkeypatch.setattr(token_grants, "_unrevoked_tokens_of", tokens_of)
    await token_grants.cascade_revoke_to_created_tokens("acme", "team", revoked, unheld=True)
    assert creators == [[revoked, "public"]]
