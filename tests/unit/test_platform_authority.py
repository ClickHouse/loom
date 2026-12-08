"""One rule decides who wields `platform_admin`: an unscoped token of the principal
itself, minted outside a sign-in session or in Loom's own (the dashboard, `loom login`).
`AuthorizationClaims.has_role` applies it, so every check that admits the role, or a role
the role outranks, admits those tokens and refuses a third-party client's session, an
impersonated subject and a scoped or delegated token holding the role, which count it as
writer (`AuthorizationClaims.wielded_roles`; docs/architecture/security.md, who wields
platform_admin). A check that reads the token's own role instead of asking `has_role`
reads `wielded_roles` too."""

from __future__ import annotations

import inspect
from collections.abc import Awaitable, Callable
from dataclasses import replace
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from server.auth import authz, context, delegation, fail_closed, sharing, tenancy
from server.auth import directory as directory_module
from server.auth.jwt import AuthInfo
from server.code.app import coverage_watch, repo_admin, search_fanout
from server.code.domain.index import repos
from server.core.errors import AuthInsufficientError, IdentityIncompleteError
from server.core.grant_cache import GrantMap
from server.erasure.api.erasure import ErasureExportInput, ErasureRequestInput
from server.erasure.app import handlers as erasure
from server.identity.app import namespace as namespace_app
from server.identity.app import namespace_classification as classification
from server.insights.app import admin_routes
from server.knowledge.app import sources
from server.memory.api.models_search import MemorySearchInput
from server.memory.app import blacklist, procedure_evolve
from server.memory.app.search.request import _apply_top_k_ceiling
from server.operations.base import Role, grant_rank
from server.tasks.app import common as tasks_common
from server.tasks.app import trust, watch_routes
from server.tracker.app import registry_sources
from server.tracker.app import sources as tracker_sources
from tests.unit.code_fixtures import repo_config
from tests.unit.principals import acting_as, principal

HOME, OTHER = "home", "other"
CLOSED, RESTRICTED = "code-closed", "code-restricted"  # repositories no claim or grant opens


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
    # The gate refuses it at the four gate rows on its creator's live account and grants,
    # which top at admin, whatever role it holds (`_check_creator`, `_check_delegated`).
    # Its other rows read the token's role.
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


_ASSIGNED = SimpleNamespace(name="drive", registrant_subject="someone-else@example.com")
_SHARED = SimpleNamespace(
    kind="drive", credential_mode="shared", worker_history=None, org=HOME, namespace="team"
)

# Each check that admits `platform_admin`, asked for another org where it names one. The
# gate's repository reads are asked in the token's own org, where no org check refuses
# first; the restricted verdict, which checks no provisioning, in another org.
SITES: dict[str, Callable[[AuthInfo], Awaitable[bool | None]]] = {
    "has_role platform_admin": lambda a: _ok(a.has_role(Role.PLATFORM_ADMIN)),
    "has_role org_admin": lambda a: _ok(a.has_role(Role.ORG_ADMIN)),
    "may_act_in_org": lambda a: _ok(authz.may_act_in_org(a, OTHER)),
    "gate, op naming no namespace": lambda a: _passes(
        authz.check_authorized(a, Role.PLATFORM_ADMIN, OTHER, None)
    ),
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
    "collection gate": lambda a: _passes(sharing.check(a, Role.ADMIN, OTHER, "col-team")),
    "collection filter": _no_collection_filter,
    "erasure org-wide view": lambda a: _ok(erasure._org_wide_admin(a, OTHER)),
    "erasure of a mirror": lambda a: _ok(erasure._is_platform_admin(a)),
    "global blacklist pattern": lambda a: _admits_as(
        a, lambda: blacklist._require_scope_authority("global", "add")
    ),
    "repository self-service": lambda a: _ok(repo_admin._is_platform_admin(a)),
    "assigned source removal": lambda a: _admits_as(
        a, lambda: sources._require_registrant_or_operator(_ASSIGNED)
    ),
    "cell placement": lambda a: _ok(not tenancy.scoped_to(a, HOME)),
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
    assert auth.wielded_roles == (Role.WRITER,)
    assert auth.has_role(Role.WRITER) and not auth.has_role(Role.ADMIN)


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
        return _apply_top_k_ceiling(asked)[1]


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


@pytest.mark.parametrize("site", list(ROLE_READERS))
@pytest.mark.parametrize("token", list(HOLDS_ONLY))
async def test_a_check_reading_the_tokens_own_role_reads_writer(
    role_readers: None, site: str, token: str
) -> None:
    """A token only holding `platform_admin` gets what the same token minted with writer
    gets: a delegation ceiling of writer, the writer's `top_k` ceiling, no admin through
    the restricted gate's own-role factor and a writer's collection claim limit."""
    auth = HOLDS_ONLY[token]
    as_writer = replace(auth, roles=(Role.WRITER,))
    assert await ROLE_READERS[site](auth) == await ROLE_READERS[site](as_writer)


async def test_a_refusal_says_why_a_held_platform_admin_does_not_count(
    repository: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`/v1/whoami` lists the role as minted, so a refusal says why it counts as writer,
    beside a grant below the role too: its own sign-in would be admitted."""
    for auth in HOLDS_ONLY.values():
        assert authz.with_unwielded_note("refused.", auth) == f"refused. {authz.UNWIELDED_NOTE}"
    for auth in WIELDS.values():
        assert authz.with_unwielded_note("refused", auth) == "refused"
    # With auth off there is no token, so no role to explain.
    assert authz.with_unwielded_note("refused", None) == "refused"

    async def _grant(org: str, namespace: str, subject: str) -> Role | None:
        return Role.WRITER if namespace == "granted" else None

    async def _cap(auth: AuthInfo, org: str, namespace: str) -> int | None:
        return grant_rank("writer") if namespace == "personal" else None

    monkeypatch.setattr(authz, "_lookup_grant", _grant)
    monkeypatch.setattr(authz, "claim_cap", _cap)
    session = HOLDS_ONLY["third-party session"]
    gate = {  # the role refusal, the refusal of another org, a namespace it does not cover
        "role": (Role.PLATFORM_ADMIN, HOME, None, "role PLATFORM_ADMIN required"),
        "org": (Role.PLATFORM_ADMIN, OTHER, None, "token is for another org"),
        "namespace": (Role.VIEWER, HOME, "team", "(JWT namespaces + no grant)"),
        # a writer grant on a namespace the claim does not cover, and one that caps the claim
        "grant below the role": (
            Role.ADMIN,
            HOME,
            "granted",
            "through a grant, which does not allow ADMIN",
        ),
        "capped claim": (Role.ADMIN, HOME, "personal", "goes no further than the grant held there"),
    }
    for role, org, namespace, said in gate.values():
        with pytest.raises(PermissionError) as refused:
            await authz.check_authorized(session, role, org, namespace)
        assert said in str(refused.value)
        assert str(refused.value).count(authz.UNWIELDED_NOTE) == 1, str(refused.value)
        assert str(refused.value).endswith(f". {authz.UNWIELDED_NOTE}")
    # The note's remedy holds: the same principal's own sign-in passes where a grant caps
    # the claim below the role, and beside a grant below it.
    for case in ("capped claim", "grant below the role"):
        await authz.check_authorized(WIELDS["first-party session"], *gate[case][:3])
    # Platform reach gives no write on a repository, so a write's refusal there names only
    # the maintainers' grant; a read, which the role wielded admits, keeps the note.
    for role, noted in ((Role.VIEWER, True), (Role.WRITER, False)):
        with pytest.raises(PermissionError) as refused:
            await authz.check_authorized(session, role, HOME, CLOSED)
        assert "This is a repository namespace" in str(refused.value)
        assert (authz.UNWIELDED_NOTE in str(refused.value)) is noted, str(refused.value)


async def test_a_poster_refusal_says_why_only_where_the_wielded_role_writes(
    repository: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Write on the owner namespace admits a poster the inbox's list leaves out: the role
    wielded gives it on a standard namespace, never on a repository."""

    async def reads_only(org: str, namespace: str, *, write: bool, **_k: Any) -> bool:
        return not write

    monkeypatch.setattr(trust, "_in_scope", reads_only)
    writer = replace(WIELDS["password sign-in"], roles=(Role.WRITER,))
    for namespace, noted in (("team", True), (CLOSED, False)):
        inbox: Any = {"org": HOME, "owner_namespace": namespace, "inbox": "i", "posters": []}

        def post(a: AuthInfo, inbox: Any = inbox) -> Awaitable[None]:
            return trust._require_poster(inbox, a.subject, "-")

        for auth in HOLDS_ONLY.values():
            said = await _refusal(auth, post)
            assert said.endswith(f". {authz.UNWIELDED_NOTE}") is noted, (namespace, said)
        assert authz.UNWIELDED_NOTE not in await _refusal(writer, post)


async def test_the_restricted_gate_says_why_a_held_platform_admin_does_not_count(
    role_readers: None,
) -> None:
    """The restricted gate's one refusal names nothing about the namespace or why; the
    note reads the token alone, so it adds nothing about the namespace either."""
    grants = GrantMap(ranks={"personal": grant_rank("admin")})  # the grant factor passes
    refused_on_its_own_role = ("third-party session", "impersonated subject", "delegated token")
    writer = replace(WIELDS["password sign-in"], roles=(Role.WRITER,))
    for auth in (*(HOLDS_ONLY[t] for t in refused_on_its_own_role), writer):
        with pytest.raises(PermissionError) as refused:
            await authz._check_restricted(auth, Role.ADMIN, HOME, "personal", grants)
        assert str(refused.value).endswith(f". {authz.UNWIELDED_NOTE}") is (auth is not writer)


class _RestrictedRepository(_Restricted):
    """`_Restricted`, with RESTRICTED a configured repository."""

    def code_entry(self, org: str, namespace: str) -> object | None:
        return object() if namespace == RESTRICTED else None


async def test_the_restricted_gate_says_why_only_where_the_wielded_role_passes(
    role_readers: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A restricted namespace the claim does not name refuses a token wielding the role
    too, so its refusal gives no note; a restricted repository, which a wielding token
    reads on its own authority, does."""
    monkeypatch.setattr(directory_module, "_directory", _RestrictedRepository())
    for auth in HOLDS_ONLY.values():
        with pytest.raises(PermissionError) as unnamed:
            await authz._check_restricted(auth, Role.VIEWER, HOME, "hr")
        assert authz.UNWIELDED_NOTE not in str(unnamed.value)
        with pytest.raises(PermissionError) as repository_read:
            await authz._check_restricted(auth, Role.VIEWER, HOME, RESTRICTED)
        assert str(repository_read.value).endswith(f". {authz.UNWIELDED_NOTE}")
    with pytest.raises(PermissionError):
        await authz._check_restricted(WIELDS["password sign-in"], Role.VIEWER, HOME, "hr")
    # Refused on its own role, a token gets the note only where its direct grant then
    # admits: an admin grant on an admin check, not a writer grant, and never on a role
    # above admin, which no grant reaches.
    refused_on_its_own_role = ("third-party session", "impersonated subject", "delegated token")
    for grant, required, noted in (
        (Role.ADMIN, Role.ADMIN, True),
        (Role.WRITER, Role.ADMIN, False),
        (Role.ADMIN, Role.PLATFORM_ADMIN, False),
    ):
        monkeypatch.setattr(authz, "grant_role_for", AsyncMock(return_value=grant))
        for token in refused_on_its_own_role:
            with pytest.raises(PermissionError) as own_role:
                await authz._check_restricted(HOLDS_ONLY[token], required, HOME, "personal")
            assert str(own_role.value).endswith(f". {authz.UNWIELDED_NOTE}") is noted

    # The refusal stands whatever the grant says, so a grant read that fails only leaves
    # the note out and marks nothing unverified.
    async def unread_grant(*_a: Any) -> None:
        fail_closed.note_unreadable()

    monkeypatch.setattr(authz, "grant_role_for", unread_grant)
    with pytest.raises(PermissionError) as unread:
        await authz._check_restricted(
            HOLDS_ONLY["third-party session"], Role.ADMIN, HOME, "personal"
        )
    assert authz.UNWIELDED_NOTE not in str(unread.value)
    assert not getattr(unread.value, "unverified", False)
    # A restricted namespace's update answers as the gate does: on the own-role factor
    # with the note, on a namespace the claim does not name without it.
    monkeypatch.setattr(authz, "grant_role_for", AsyncMock(return_value=Role.ADMIN))
    for token in refused_on_its_own_role:
        auth = HOLDS_ONLY[token]
        for namespace, noted in (("personal", True), ("hr", False)):
            update = namespace_app.require_admin_of_existing(
                {"classification": "restricted"}, HOME, namespace, auth.subject, visibility=None
            )
            assert (await _refusal(auth, lambda a, u=update: u)).endswith(
                f". {authz.UNWIELDED_NOTE}"
            ) is noted


def _erasure(scope_type: str, scope_value: str) -> Awaitable[Any]:
    asked = ErasureRequestInput(
        org=HOME, scope_type=scope_type, scope_value=scope_value, requester="ops@example.com"
    )
    return erasure.handle_erasure_request(asked)


def _export(scope_type: str, scope_value: str) -> Awaitable[Any]:
    asked = ErasureExportInput(
        org=HOME, scope_type=scope_type, scope_value=scope_value, requester="ops@example.com"
    )
    return erasure.handle_erasure_export(asked)


# Each refusal outside the gate that turns on the role, made as the current principal.
NOTED: dict[str, Callable[[AuthInfo], Any]] = {
    "global blacklist pattern": lambda a: blacklist._require_scope_authority("global", "add"),
    "erasure of a mirror": lambda a: _erasure("namespace", "acl-" + "0" * 24),
    "erasure of a namespace list": lambda a: _erasure("namespace_list", '["team-a", "team-b"]'),
    "export of a user": lambda a: _export("user_id", "u-1"),
    "export of a namespace list": lambda a: _export("namespace_list", '["team-a", "team-b"]'),
    "collection gate": lambda a: sharing.check(a, Role.ADMIN, OTHER, "col-team"),
    "assigned source removal": lambda a: sources._require_registrant_or_operator(_ASSIGNED),
    "self-service repository rule": lambda a: repo_admin._require_platform_admin(),
    "standard namespace update": lambda a: namespace_app.require_admin_of_existing(
        {"classification": "standard"}, HOME, "team", a.subject, visibility=None
    ),
    "shared source sync": lambda a: sources._require_syncable(_SHARED),
    "inbox admin side": lambda a: tasks_common._require_admin_side(HOME, "team"),
    "inbox owner side": lambda a: tasks_common._require_owner_side(HOME, "team"),
    "coverage watch": lambda a: coverage_watch._authorize(HOME, "team", "inbox-1"),
    "code search fan-out": lambda a: search_fanout.authorize(HOME, ["personal", "team"]),
    "procedure fork": lambda a: procedure_evolve._assert_can_read_namespace(HOME, "team"),
    "git proxy identity": lambda a: repo_admin._require_git_proxy_admin(
        "proxy-1", repo_admin._NAMES_GIT_PROXY_IDENTITY
    ),
    "watch of another org": lambda a: watch_routes._resolve_key(OTHER, "", False, "", a),
    "admin route in another org": lambda a: admin_routes.admit_org(a, OTHER, "list bots"),
    "tracker source rotation": lambda a: tracker_sources._authority(HOME, "team-issues", "every"),
}


async def _refusal(auth: AuthInfo, check: Callable[[AuthInfo], Any]) -> str:
    with acting_as(auth):
        try:
            made = check(auth)
            if inspect.isawaitable(made):
                await made
        except PermissionError as refused:  # AuthInsufficientError included
            return str(getattr(refused, "message", refused))
        except HTTPException as refused:
            assert refused.status_code == 403
            return str(refused.detail["message"])
    raise AssertionError("admitted")


@pytest.mark.parametrize("site", list(NOTED))
async def test_a_refusal_off_the_gate_says_why_a_held_platform_admin_does_not_count(
    monkeypatch: pytest.MonkeyPatch, site: str
) -> None:
    from server.settings import settings

    monkeypatch.setattr(settings, "code_self_service_platform_admin_only", True)
    # No grant anywhere, read without failing: each refusal is the role's.
    monkeypatch.setattr(authz, "grant_role_for", AsyncMock(return_value=None))
    # One self-service tracker source, over a standard namespace.
    team_issues = SimpleNamespace(namespaces={"tracker-team": {}})
    monkeypatch.setattr(registry_sources, "refresh_db_sources", AsyncMock())
    monkeypatch.setattr(registry_sources, "find", lambda org, name: team_issues)
    monkeypatch.setattr("server.tracker.domain.sources.source_origin", lambda name: "db")
    for auth in HOLDS_ONLY.values():
        assert (await _refusal(auth, NOTED[site])).endswith(f". {authz.UNWIELDED_NOTE}")
    writer = replace(WIELDS["password sign-in"], roles=(Role.WRITER,))
    assert authz.UNWIELDED_NOTE not in await _refusal(writer, NOTED[site])
