"""`public` is the public principal, kept for writes: no grant is written under it but a
public grant on a shared collection, no Loom token carries it, and no sign-up or
registration gives a new account that handle. A row under `public` is the public
principal's, never the grant of an older account whose handle is `public`."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any

import pytest
from fastapi import HTTPException

from server.auth import aliases
from server.auth.jwt import mint_token
from server.core import principals
from server.core.errors import ValidationError
from server.identity.api.models import (
    NamespaceJoinInput,
    NamespaceJoinOutput,
    NamespaceRegisterInput,
)
from server.identity.api.models_grants import (
    GrantsApproveInput,
    GrantsApproveOutput,
    GrantsCreateInput,
)
from server.identity.app import grants, invites
from server.identity.app import namespace as registry
from server.identity.domain.grants import GrantState
from server.identity.store import grants as grants_repo
from tests.unit.join_fake import JoinCH, directory_row, wire_join

# An account made before `public` was reserved: its login handle is `public` and its
# verified contact is this address.
_ADDRESS = "x@example.com"
_ACCOUNT = {"owner_email": "public", "contact_email": _ADDRESS, "alias": 0}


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
def directory(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """The directory holds one active account whose handle is `public` and whose verified
    contact is `_ADDRESS`; the grant rows inserted are collected."""
    inserted: list[dict[str, Any]] = []

    async def rows(org: str, subject: str, ch: Any, **_: Any) -> list[dict[str, Any]]:
        return [dict(_ACCOUNT)] if subject.lower() in ("public", _ADDRESS) else []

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
    """Wires `namespace.join` as `_ADDRESS` on `team`, a memory namespace joined by a
    policy, where their older account's handle `public` holds their one row there; the
    fake's `inserted` collects the rows the join writes."""

    def wire(policy: str, row: GrantState) -> JoinCH:
        async def tie(org: str, subject: str, **_: Any) -> tuple[list[str], bool]:
            return [_ADDRESS, "public"], False

        async def find(org: str, namespace: str, subject: str) -> GrantState | None:
            return row if subject == "public" else None

        ch = wire_join(monkeypatch, directory_row(kind="memory", join_policy=policy))
        monkeypatch.setattr(registry, "resolve_subject", lambda *_a, **_k: _ADDRESS)
        monkeypatch.setattr(aliases, "verified_tie", tie)
        monkeypatch.setattr(grants_repo, "find_any_grant", find)
        return ch

    return wire


async def _join(role: str) -> NamespaceJoinOutput:
    from server.identity.app.namespace_membership import handle_namespace_join

    return await handle_namespace_join(NamespaceJoinInput(org="acme", namespace="team", role=role))


def _row(role: str, status: str = "active") -> GrantState:
    return GrantState(
        role=role, granted_by="ops", status=status, pending_role=None, pending_since=None
    )


@pytest.mark.parametrize(
    ("policy", "row", "role"),
    [
        ("open", _row("writer", "pending"), "viewer"),  # the request becomes a grant
        ("approval", _row("viewer"), "writer"),  # a request for more joins the grant
    ],
    ids=["viewer_over_a_request", "request_over_a_grant"],
)
async def test_a_join_writes_no_row_under_it(
    over_public: Callable[[str, GrantState], JoinCH], policy: str, row: GrantState, role: str
) -> None:
    """Fails when a person whose older account holds a row under the handle `public` joins
    over it: a row a later build would read as the public principal, and a request no
    admin could approve."""
    ch = over_public(policy, row)
    with pytest.raises(ValidationError) as e:
        await _join(role)
    _refused(e)
    assert ch.inserted == []


async def test_a_join_that_writes_nothing_is_answered_over_it(
    over_public: Callable[[str, GrantState], JoinCH],
) -> None:
    """Fails when a join at or below the role the row under `public` holds, which writes
    nothing, is refused rather than answered with that role."""
    ch = over_public("open", _row("writer"))
    joined = await _join("viewer")
    assert (joined.joined, joined.role) == (False, "writer")
    assert ch.inserted == []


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
