"""One rule decides who wields `platform_admin`: an unscoped token of the principal itself,
minted outside a sign-in session or in Loom's own (the dashboard, `loom login`).
`AuthorizationClaims.has_role` applies it, and only where a check asks for platform_admin
itself: the role is the deployment's operations role and reaches no namespace, collection,
repository or org-level role, wielded or not. A token that holds it without wielding it
counts as its other roles; a check that reads the token's own role reads `tenant_roles`
(docs/architecture/security.md, operators and tenant content). Only a refused platform
check, and a refusal of another org, say why a held platform_admin does not count."""

from __future__ import annotations

import ast
from collections.abc import Awaitable, Callable
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.auth import authz, context, delegation, sharing, tenancy
from server.auth import directory as directory_module
from server.auth.jwt import AuthInfo
from server.code.app import repo_admin
from server.code.domain.index import repos
from server.core.errors import AuthInsufficientError, IdentityIncompleteError
from server.core.grant_cache import GrantMap
from server.identity.app import namespace_classification as classification
from server.knowledge.app import sources
from server.memory.api.models_search import MemorySearchInput
from server.memory.app import blacklist
from server.memory.app.search.request import _apply_top_k_ceiling
from server.operations.base import Role, grant_rank
from tests.unit.code_fixtures import repo_config
from tests.unit.principals import acting_as, principal

HOME, OTHER = "home", "other"
CLOSED, RESTRICTED = "code-closed", "code-restricted"  # repositories no claim or grant opens


def _person(**fields: Any) -> AuthInfo:
    # A sign-in carries the person's member role beside the operations role, and its claim
    # names only the person's own namespaces.
    return principal(
        Role.WRITER,
        Role.PLATFORM_ADMIN,
        org=HOME,
        namespaces=("personal",),
        service_account=False,
        **fields,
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


async def _no_collection_filter(auth: AuthInfo) -> bool:
    with acting_as(auth):
        return await context.collection_clause(OTHER) == ("", {})


async def _ok(value: Any) -> Any:
    return value


_ASSIGNED = SimpleNamespace(name="drive", registrant_subject="someone-else@example.com", org=OTHER)

# Each platform check: a token wielding the role passes, one only holding it does not.
PLATFORM_SITES: dict[str, Callable[[AuthInfo], Awaitable[bool | None]]] = {
    "has_role platform_admin": lambda a: _ok(a.has_role(Role.PLATFORM_ADMIN)),
    "may_act_in_org": lambda a: _ok(authz.may_act_in_org(a, OTHER)),
    "gate, platform op in another org": lambda a: _passes(
        authz.check_authorized(a, Role.PLATFORM_ADMIN, OTHER, None)
    ),
    "erasure status of a mirror": lambda a: _ok(authz.is_platform_admin(a)),
    "global blacklist pattern": lambda a: _admits_as(
        a, lambda: blacklist._require_scope_authority("global", "add")
    ),
    "repository self-service": lambda a: _ok(repo_admin._is_platform_admin(a)),
    "cell placement": lambda a: _ok(not tenancy.scoped_to(a, HOME)),
}

# Each tenant check the role once passed: no token passes on platform_admin, wielded or not.
# The gate's repository reads are asked in the token's own org, where no org check refuses
# first; the restricted verdict, which checks no provisioning, in another org.
TENANT_SITES: dict[str, Callable[[AuthInfo], Awaitable[bool | None]]] = {
    "has_role admin": lambda a: _ok(a.has_role(Role.ADMIN)),
    "has_role org_admin": lambda a: _ok(a.has_role(Role.ORG_ADMIN)),
    "gate, org-admin op in its own org": lambda a: _passes(
        authz.check_authorized(a, Role.ORG_ADMIN, HOME, None)
    ),
    "gate, closed repository read": lambda a: _passes(
        authz.check_authorized(a, Role.VIEWER, HOME, CLOSED)
    ),
    "gate, restricted repository read": lambda a: _passes(
        authz.check_authorized(a, Role.VIEWER, HOME, RESTRICTED)
    ),
    "restricted verdict, another org's repository": lambda a: authz.restricted_verdict(
        a, Role.VIEWER, OTHER, RESTRICTED
    ),
    "org-wide rollup": lambda a: _ok(context.reads_every_namespace(a, OTHER)),
    "org admin of another org": lambda a: _ok(authz.org_admin_of(a, OTHER)),
    "collection gate": lambda a: _passes(sharing.check(a, Role.ADMIN, OTHER, "col-team")),
    "collection filter": _no_collection_filter,
    "erasure org-wide view": lambda a: _ok(authz.org_reach(a, OTHER)),
    "assigned source removal": lambda a: _admits_as(
        a, lambda: sources._require_registrant_or_org_admin(_ASSIGNED)
    ),
}


@pytest.fixture
def repository(monkeypatch: pytest.MonkeyPatch) -> None:
    def entry(org: str, namespace: str, classification: str = "standard") -> Any:
        return repo_config(
            org=org,
            namespace=namespace,
            repo=f"example/{namespace}",
            classification=classification,
            org_readable=False,
        )

    entries = {
        (HOME, CLOSED): entry(HOME, CLOSED),
        (HOME, RESTRICTED): entry(HOME, RESTRICTED, "restricted"),
        (OTHER, RESTRICTED): entry(OTHER, RESTRICTED, "restricted"),
    }
    monkeypatch.setattr(repos, "config_entry", lambda org, ns: entries.get((org, ns)))
    monkeypatch.setattr(repos, "configured_repos", lambda: list(entries.values()))
    monkeypatch.setattr(classification, "restricted_set", AsyncMock(return_value=frozenset()))
    monkeypatch.setitem(classification._closed, HOME, frozenset())  # no row's rule is closed


@pytest.mark.parametrize("site", list(PLATFORM_SITES))
@pytest.mark.parametrize("token", list(WIELDS))
async def test_a_token_wielding_the_role_passes_every_platform_check(
    repository: None, site: str, token: str
) -> None:
    assert await PLATFORM_SITES[site](WIELDS[token])


@pytest.mark.parametrize("site", list(PLATFORM_SITES))
@pytest.mark.parametrize("token", list(HOLDS_ONLY))
async def test_a_token_only_holding_the_role_passes_no_platform_check(
    repository: None, site: str, token: str
) -> None:
    assert not await PLATFORM_SITES[site](HOLDS_ONLY[token])


@pytest.mark.parametrize("site", list(TENANT_SITES))
@pytest.mark.parametrize("token", [*WIELDS, *HOLDS_ONLY])
async def test_no_tenant_check_counts_the_role(repository: None, site: str, token: str) -> None:
    """Fails when platform_admin, wielded or held, reaches a namespace, a repository, a
    collection or an org-level role again."""
    auth = {**WIELDS, **HOLDS_ONLY}[token]
    assert not await TENANT_SITES[site](auth)


@pytest.mark.parametrize("token", list(HOLDS_ONLY))
def test_a_role_held_without_authority_counts_as_nothing(token: str) -> None:
    auth = HOLDS_ONLY[token]
    assert auth.roles == (Role.WRITER, Role.PLATFORM_ADMIN)  # the claim as minted
    assert auth.wielded_roles == auth.tenant_roles == (Role.WRITER,)
    assert auth.has_role(Role.WRITER) and not auth.has_role(Role.ADMIN)
    bare = replace(auth, roles=(Role.PLATFORM_ADMIN,))
    assert bare.wielded_roles == () and not bare.has_role(Role.VIEWER)


@pytest.mark.parametrize("token", list(WIELDS))
def test_a_wielded_role_counts_only_for_itself(token: str) -> None:
    auth = WIELDS[token]
    assert Role.PLATFORM_ADMIN in auth.wielded_roles
    assert Role.PLATFORM_ADMIN not in auth.tenant_roles
    assert not auth.has_role(Role.ADMIN)


async def test_a_third_party_session_keeps_its_claim_at_writer() -> None:
    """The person's own namespaces stay theirs to read and write; admin there comes from
    the owner's grant, as for any other person's session."""
    session = HOLDS_ONLY["third-party session"]
    await authz.check_authorized(session, Role.WRITER, HOME, "personal")
    assert not await _passes(authz.check_authorized(session, Role.ADMIN, HOME, "personal"))


class _Restricted:
    """Classifies the person's own namespace restricted."""

    async def is_restricted(self, org: str, namespace: str) -> bool:
        return namespace == "personal"


async def _top_k_ceiling(auth: AuthInfo) -> int:
    asked = MemorySearchInput(org=HOME, namespace="personal", agent="*", query="q", top_k=500)
    with acting_as(auth):
        return (await _apply_top_k_ceiling(asked))[1]


async def _restricted_admin(auth: AuthInfo) -> bool:
    grants = GrantMap(ranks={"personal": grant_rank("admin")})  # the grant factor passes
    return await _passes(authz._check_restricted(auth, Role.ADMIN, HOME, "personal", grants))


# Each check that reads the token's own role rather than asking `has_role`, asked on the
# namespace the token's claim names.
ROLE_READERS: dict[str, Callable[[AuthInfo], Awaitable[Any]]] = {
    "delegation ceiling": lambda a: _ok(delegation.ceiling_role(a, HOME, "personal")),
    "search top_k ceiling": _top_k_ceiling,
    "restricted own-role factor": _restricted_admin,
    "collection claim limit": lambda a: _ok(sharing._claim_ceiling(a, HOME, "personal")),
}


@pytest.fixture
def role_readers(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.settings import settings

    monkeypatch.setattr(directory_module, "_directory", _Restricted())
    monkeypatch.setattr(settings, "restricted_serve", True)
    monkeypatch.setattr(settings, "memory_search_top_k_ceiling_viewer", 10)
    monkeypatch.setattr(settings, "memory_search_top_k_ceiling_writer", 30)

    async def creator_role(org: str, namespace: str, creator: str) -> Role:
        return Role.ADMIN  # a creator who caps nothing: the token's own role decides

    monkeypatch.setattr(delegation, "creator_role", creator_role)


@pytest.mark.parametrize("site", list(ROLE_READERS))
@pytest.mark.parametrize("token", [*WIELDS, *HOLDS_ONLY])
async def test_a_check_reading_the_tokens_own_role_reads_the_member_role(
    role_readers: None, site: str, token: str
) -> None:
    """A token holding `platform_admin`, wielded or not, gets what the same token minted
    without it gets: a delegation ceiling, `top_k` ceiling, restricted own-role factor and
    collection claim limit of its member role."""
    auth = {**WIELDS, **HOLDS_ONLY}[token]
    without = replace(auth, roles=tuple(r for r in auth.roles if r is not Role.PLATFORM_ADMIN))
    assert await ROLE_READERS[site](auth) == await ROLE_READERS[site](without)


async def _refusal(check: Awaitable[Any]) -> str:
    with pytest.raises((PermissionError, AuthInsufficientError)) as refused:
        await check
    return str(refused.value)


async def test_a_refused_platform_check_says_why_a_held_role_does_not_count(
    repository: None,
) -> None:
    """`/v1/whoami` lists the role as minted, so a platform check and a refusal of another
    org say why it does not count, once, at the end."""
    session = HOLDS_ONLY["third-party session"]
    for org in (HOME, OTHER):
        said = await _refusal(authz.check_authorized(session, Role.PLATFORM_ADMIN, org, None))
        assert said.count(authz.UNWIELDED_NOTE) == 1 and said.endswith(authz.UNWIELDED_NOTE)
    said = await _refusal(authz.check_authorized(session, Role.VIEWER, OTHER, "team"))
    assert "token is for another org" in said and said.endswith(authz.UNWIELDED_NOTE)
    with acting_as(session):
        with pytest.raises(AuthInsufficientError) as refused:
            authz.require_platform_admin("a platform admin's op")
    assert str(refused.value).endswith(authz.UNWIELDED_NOTE)
    # The same principal's own sign-in passes the platform check.
    await authz.check_authorized(WIELDS["first-party session"], Role.PLATFORM_ADMIN, OTHER, None)


async def test_a_tenant_refusal_carries_no_note(
    repository: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The operations role would admit none of these wielded, so no refusal of a tenant
    check names it: a namespace the claim does not cover, a role above the claim, an org
    admin check, a repository and a collection."""

    async def _grant(org: str, namespace: str, subject: str) -> Role | None:
        return None

    monkeypatch.setattr(authz, "_lookup_grant", _grant)
    for auth in (HOLDS_ONLY["third-party session"], WIELDS["operator token"]):
        for role, namespace in (
            (Role.VIEWER, "team"),
            (Role.ADMIN, "personal"),
            (Role.ORG_ADMIN, None),
            (Role.VIEWER, CLOSED),
        ):
            said = await _refusal(authz.check_authorized(auth, role, HOME, namespace))
            assert authz.UNWIELDED_NOTE not in said, (role, namespace, said)
        assert authz.UNWIELDED_NOTE not in await _refusal(
            sharing.check(auth, Role.ADMIN, HOME, "col-team")
        )
    assert authz.unwielded_note("refused.", True, None) == f"refused. {authz.UNWIELDED_NOTE}"
    assert authz.unwielded_note("refused.", False, None) == "refused."


# Every refusal that may carry the note: a platform check, or a refusal of another org.
NOTE_SITES = {
    ("server/auth/authz.py", "require_platform_admin"),
    ("server/auth/authz.py", "_check_provisioning"),  # another org
    ("server/auth/authz.py", "_check_token"),  # the gate's platform_admin check
    ("server/auth/tenancy.py", "refused_because"),  # another org
    ("server/code/app/repo_admin.py", "_require_platform_admin"),
    ("server/code/app/repo_admin.py", "_require_git_proxy_admin"),
    ("server/code/app/repo_admin.py", "_require_reach_admin"),
    ("server/insights/app/admin_routes.py", "_verified_admin"),
    ("server/insights/app/admin_routes.py", "refuse_foreign_org"),  # another org
    ("server/memory/app/blacklist.py", "_require_scope_authority"),  # a global pattern
    ("server/transport/mcp_auth.py", "_screen_tool_call"),  # another org
}


def _note_callers() -> set[tuple[str, str]]:
    root = Path(__file__).resolve().parents[2]
    found: set[tuple[str, str]] = set()
    for path in sorted((root / "server").rglob("*.py")):
        source = path.read_text()
        if "unwielded_note" not in source:
            continue
        relative = path.relative_to(root).as_posix()

        def walk(node: ast.AST, scope: str, relative: str = relative) -> None:
            for child in ast.iter_child_nodes(node):
                inner = scope
                if isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef):
                    inner = child.name
                if isinstance(child, ast.Call):
                    func = child.func
                    name = func.attr if isinstance(func, ast.Attribute) else ""
                    name = name or (func.id if isinstance(func, ast.Name) else "")
                    if name == "unwielded_note":
                        found.add((relative, scope))
                walk(child, inner)

        walk(ast.parse(source), "")
    return found


def test_only_platform_checks_and_other_org_refusals_carry_the_note() -> None:
    """Fails on a new `unwielded_note` call: a tenant check never says why a held
    platform_admin does not count, as the role wielded would not admit it either. A new
    platform check is added here."""
    assert _note_callers() == NOTE_SITES
