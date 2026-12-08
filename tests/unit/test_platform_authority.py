"""One rule decides who wields `platform_admin`: an unscoped token of the principal
itself, minted outside a sign-in session or in Loom's own (the dashboard, `loom login`).
`AuthorizationClaims.has_role` applies it, so every check that admits the role, or a role
the role outranks, admits those tokens and refuses a third-party client's session, an
impersonated subject and a scoped or delegated token holding the role, which count it as
writer (docs/architecture/security.md, the gate)."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from types import SimpleNamespace
from typing import Any

import pytest

from server.auth import authz, context, sharing, tenancy
from server.auth.jwt import AuthInfo
from server.code.app import repo_admin
from server.code.domain.index import repos
from server.core.errors import AuthInsufficientError, IdentityIncompleteError
from server.erasure.app import handlers as erasure
from server.knowledge.app import sources
from server.memory.app import blacklist
from server.operations.base import Role
from tests.unit.code_fixtures import repo_config
from tests.unit.principals import acting_as, principal

HOME, OTHER = "home", "other"
REPOSITORY = "code-private"


def _person(**fields: Any) -> AuthInfo:
    # A sign-in's claim names only the person's own namespaces.
    return principal(
        Role.PLATFORM_ADMIN, org=HOME, namespaces=("personal",), service_account=False, **fields
    )


WIELDS = {
    "operator token": principal(Role.PLATFORM_ADMIN, org=HOME, namespaces=("*",), subject="sa:ops"),
    "password sign-in": _person(),
    "first-party session": _person(session_id="family-1", first_party=True),
}
HOLDS_ONLY = {
    "third-party session": _person(session_id="family-1"),
    "impersonated subject": _person(impersonated_by="sa:gateway"),
    "scoped token": _person(ns_roles=(("personal", "admin"),)),
    "delegated token": _person(creator="ops@example.com", parents=("parent-token",)),
}


async def _passes(check: Awaitable[Any]) -> bool:
    try:
        await check
    except (PermissionError, AuthInsufficientError, IdentityIncompleteError):
        return False
    return True


async def _admits_as(auth: AuthInfo, check: Callable[[], None]) -> bool:
    with acting_as(auth):
        try:
            check()
        except AuthInsufficientError:
            return False
    return True


async def _bool_as(auth: AuthInfo, check: Callable[[], Any]) -> bool:
    with acting_as(auth):
        return bool(check())


async def _no_collection_filter(auth: AuthInfo) -> bool:
    with acting_as(auth):
        return await context.collection_clause(OTHER) == ("", {})


async def _ok(value: Any) -> Any:
    return value


_ASSIGNED = SimpleNamespace(name="drive", registrant_subject="someone-else@example.com")

# Each check that admits `platform_admin`, asked for another org where it names one.
SITES: dict[str, Callable[[AuthInfo], Awaitable[bool]]] = {
    "has_role platform_admin": lambda a: _ok(a.has_role(Role.PLATFORM_ADMIN)),
    "has_role org_admin": lambda a: _ok(a.has_role(Role.ORG_ADMIN)),
    "may_act_in_org": lambda a: _ok(authz.may_act_in_org(a, OTHER)),
    "gate, op naming no namespace": lambda a: _passes(
        authz.check_authorized(a, Role.PLATFORM_ADMIN, OTHER, None)
    ),
    "gate, org-admin op in its own org": lambda a: _passes(
        authz.check_authorized(a, Role.ORG_ADMIN, HOME, None)
    ),
    "gate, repository read": lambda a: _passes(
        authz.check_authorized(a, Role.VIEWER, OTHER, REPOSITORY)
    ),
    "org-wide rollup": lambda a: _ok(context.reads_every_namespace(a, OTHER)),
    "collection gate": lambda a: _passes(sharing.check(a, Role.ADMIN, OTHER, "col-team")),
    "collection filter": _no_collection_filter,
    "erasure org-wide view": lambda a: _ok(erasure._org_wide_admin(a, OTHER)),
    "erasure of a mirror": lambda a: _ok(erasure._is_flat_platform_admin(a)),
    "global blacklist pattern": lambda a: _admits_as(
        a, lambda: blacklist._require_scope_authority("global", "add")
    ),
    "repository self-service": lambda a: _bool_as(a, repo_admin._is_platform_admin),
    "assigned source removal": lambda a: _admits_as(
        a, lambda: sources._require_registrant_or_operator(_ASSIGNED)
    ),
    "cell placement": lambda a: _ok(not tenancy.scoped_to(a, HOME)),
}


@pytest.fixture
def repository(monkeypatch: pytest.MonkeyPatch) -> None:
    entry = repo_config(org=OTHER, namespace=REPOSITORY, repo="example/private", org_readable=False)
    monkeypatch.setattr(
        repos, "config_entry", lambda org, ns: entry if (org, ns) == (OTHER, REPOSITORY) else None
    )
    monkeypatch.setattr(repos, "configured_repos", lambda: [entry])


@pytest.mark.parametrize("site", list(SITES))
@pytest.mark.parametrize("token", list(WIELDS))
async def test_a_token_wielding_the_role_passes_every_check(
    repository: None, site: str, token: str
) -> None:
    assert await SITES[site](WIELDS[token])


@pytest.mark.parametrize("site", list(SITES))
@pytest.mark.parametrize("token", list(HOLDS_ONLY))
async def test_a_token_only_holding_the_role_passes_none(
    repository: None, site: str, token: str
) -> None:
    assert not await SITES[site](HOLDS_ONLY[token])


@pytest.mark.parametrize("token", list(HOLDS_ONLY))
def test_a_role_held_without_authority_counts_as_writer(token: str) -> None:
    auth = HOLDS_ONLY[token]
    assert auth.roles == (Role.PLATFORM_ADMIN,)  # the claim as minted
    assert auth.held_roles == (Role.WRITER,)
    assert auth.has_role(Role.WRITER) and not auth.has_role(Role.ADMIN)


async def test_a_third_party_session_keeps_its_claim_at_writer() -> None:
    """The person's own namespaces stay theirs to read and write; admin there comes from
    the owner's grant, as for any other person's session."""
    session = HOLDS_ONLY["third-party session"]
    await authz.check_authorized(session, Role.WRITER, HOME, "personal")
    assert not await _passes(authz.check_authorized(session, Role.ADMIN, HOME, "personal"))
