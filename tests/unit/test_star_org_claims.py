"""A token's claim reaches its own org only (docs/architecture/security.md, operators and
tenant content): its `namespaces`, `ns_write` and `ns_roles` name namespaces of its own org
(`AuthorizationClaims.claims_org`), and a token of org `*` claims no org's. It spans orgs
only as a wielded platform admin or as a trusted caller acting for a subject
(`authz._spans_orgs`), which then holds that subject's grants alone. A delegated child is
minted in its parent's own org, and `loom mint-token` mints `--org '*'` only with
`--platform-admin`.

The census at the end fails on a new comparison of a token's org with `*`: each one either
reads `claims_org` or `_spans_orgs` instead, or is listed with why it never counts a `*`
claim as a claim on an org."""

from __future__ import annotations

import argparse
import ast
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi import HTTPException

from server.auth import authz, context, delegation
from server.auth import directory as directory_module
from server.auth.jwt import AuthInfo
from server.cli import access
from server.core import grant_cache
from server.core.grant_cache import GrantMap
from server.operations.base import Role, grant_rank
from tests.unit.principals import acting_as

ORG, OTHER, NS = "acme", "ops", "shop"
ROOT = Path(__file__).resolve().parents[2]


def _token(org: str, *roles: Role, **fields: Any) -> AuthInfo:
    fields.setdefault("namespaces", ("*",))
    return AuthInfo(
        subject=fields.pop("subject", "sa:fleet"),
        org=org,
        roles=roles or (Role.WRITER,),
        is_service_account=True,
        **fields,
    )


STAR = _token("*", namespaces=("*",), write_namespaces=("*",), ns_roles=())
SCOPED_STAR = _token("*", ns_roles=((NS, "admin"),))
OWN = _token(ORG, write_namespaces=("*",))


@pytest.mark.parametrize(
    ("auth", "org", "claims"),
    [
        (OWN, ORG, True),
        (OWN, OTHER, False),
        (STAR, ORG, False),
        (STAR, "*", False),
    ],
)
def test_a_claim_names_namespaces_of_the_tokens_own_org_alone(
    auth: AuthInfo, org: str, claims: bool
) -> None:
    assert auth.claims_org(org) is claims
    assert auth.can_access(org, NS) is claims
    assert auth.can_write(org, NS) is claims
    assert context.named_claims(_token(auth.org, namespaces=(NS,)), org) == ([NS] if claims else [])


def test_a_star_tokens_namespace_roles_count_in_no_org() -> None:
    assert SCOPED_STAR.effective_role(ORG, NS) is None
    assert _token(ORG, ns_roles=((NS, "admin"),)).effective_role(ORG, NS) is Role.ADMIN


@pytest.mark.parametrize(
    ("auth", "spans"),
    [
        (STAR, False),
        (SCOPED_STAR, False),
        (_token(ORG), False),
        (_token("*", Role.PLATFORM_ADMIN), True),
        (_token(ORG, Role.PLATFORM_ADMIN), True),
        (_token("*", impersonated_by="gateway", subject="bob@example.com"), True),
        # a platform admin acting for a subject wields nothing
        (_token("*", Role.PLATFORM_ADMIN, ns_roles=((NS, "admin"),)), False),
    ],
)
def test_a_token_spans_orgs_only_as_a_platform_admin_or_a_trusted_caller(
    auth: AuthInfo, spans: bool
) -> None:
    assert authz._spans_orgs(auth) is spans
    assert authz.may_act_in_org(auth, OTHER) is spans


@pytest.fixture
def grants_of(monkeypatch: pytest.MonkeyPatch) -> Iterator[dict[tuple[str, str], dict[str, str]]]:
    """The grants each (org, subject) holds, to the cached maps and the gate's own read;
    nothing is restricted."""
    held: dict[tuple[str, str], dict[str, str]] = {}

    async def grant_map(org: str, subject: str) -> GrantMap:
        return GrantMap(ranks={ns: grant_rank(r) for ns, r in held.get((org, subject), {}).items()})

    class _Open:
        """No namespace is restricted, a branch or a repository."""

        async def is_restricted(self, org: str, namespace: str) -> bool:
            return False

        async def trunk_of(self, org: str, namespace: str) -> str:
            return ""

        def code_entry(self, org: str, namespace: str) -> None:
            return None

    async def lookup_grant(org: str, namespace: str, subject: str) -> Role | None:
        role = held.get((org, subject), {}).get(namespace)
        return None if role is None else Role[role.upper()]

    monkeypatch.setattr(grant_cache, "grant_map", grant_map)
    monkeypatch.setattr(authz, "_lookup_grant", lookup_grant)
    monkeypatch.setattr(directory_module, "_directory", _Open())
    yield held


async def _admits(auth: AuthInfo, role: Role, org: str, namespace: str) -> bool:
    try:
        await authz.check_authorized(auth, role, org, namespace)
    except (PermissionError, HTTPException):
        return False
    return True


async def test_a_star_token_reaches_no_namespace_its_claim_names(
    grants_of: dict[tuple[str, str], dict[str, str]],
) -> None:
    """Fails when a `*` claim admits a token in an org, as it did when `*` matched every
    org: the same claim on a token of the org admits it."""
    assert not await _admits(STAR, Role.VIEWER, ORG, NS)
    assert await _admits(_token(ORG), Role.WRITER, ORG, NS)


async def test_a_trusted_caller_acting_for_a_subject_holds_that_subjects_grants_alone(
    grants_of: dict[tuple[str, str], dict[str, str]],
) -> None:
    """A `*` token a trusted caller uses for `bob` names every namespace in its claim:
    the claim counts nowhere, so in acme bob's grant is what admits it, at its role."""
    acting = _token("*", Role.ADMIN, subject="bob@example.com", impersonated_by="gateway")
    assert not await _admits(acting, Role.VIEWER, ORG, NS)
    grants_of[(ORG, "bob@example.com")] = {NS: "viewer"}
    assert await _admits(acting, Role.VIEWER, ORG, NS)
    assert not await _admits(acting, Role.WRITER, ORG, NS)


async def test_a_trusted_callers_namespace_roles_of_every_org_admit_nothing(
    grants_of: dict[tuple[str, str], dict[str, str]],
) -> None:
    """Its `ns_roles` name no org's namespaces either: a scoped `*` token is refused even
    where the subject it acts for holds a grant."""
    grants_of[(ORG, "bob@example.com")] = {NS: "admin"}
    scoped = _token(
        "*",
        subject="bob@example.com",
        impersonated_by="gateway",
        ns_roles=((NS, "admin"),),
    )
    assert not await _admits(scoped, Role.VIEWER, ORG, NS)


def test_a_child_is_minted_in_its_parents_own_org() -> None:
    assert delegation._child_org(OWN, ORG) == ORG
    for parent, org in ((OWN, OTHER), (STAR, ORG), (STAR, "*")):
        with pytest.raises(HTTPException) as refused:
            delegation._child_org(parent, org)
        assert refused.value.status_code == 403


@pytest.mark.parametrize(
    ("argv", "refusal"),
    [
        (["--roles", "writer"], "--org '*' mints only --platform-admin"),
        (["--roles", "viewer", "--namespaces", "*"], "--org '*' mints only --platform-admin"),
        (["--roles", "org_admin"], "--org '*' mints only --platform-admin"),
    ],
)
def test_mint_token_refuses_a_tenant_role_for_every_org(
    capsys: pytest.CaptureFixture[str], argv: list[str], refusal: str
) -> None:
    """Refused before the keyring is read: no server would admit the token anywhere."""
    parser = argparse.ArgumentParser()
    access._add_mint_token_parser(parser.add_subparsers())
    args = parser.parse_args(["mint-token", "--subject", "sa:fleet", "--org", "*", *argv])
    assert access._cmd_mint_token(args) == 2
    assert refusal in capsys.readouterr().err
    assert access._star_org_refusal("acme") is None


def test_an_org_admin_of_every_org_administers_none() -> None:
    with acting_as(_token("*", Role.ORG_ADMIN)) as auth:
        assert auth is not None
        assert "administers no org" in authz._not_org_admin_of(auth, ORG)


@pytest.mark.parametrize(
    ("auth", "refusal"),
    [
        (_token("*", Role.PLATFORM_ADMIN), "the default namespace is refused"),
        (_token(OTHER), "token of org 'ops' cannot act in org 'acme'"),
    ],
    ids=["platform admin of *", "token of another org"],
)
async def test_a_refused_default_is_said_to_whoever_may_act_in_the_org(
    monkeypatch: pytest.MonkeyPatch, auth: AuthInfo, refusal: str
) -> None:
    """A call naming no namespace whose default was refused: a token that may act in the
    org (`may_act_in_org`) gets the default's refusal, any other that it cannot act there."""
    from server.auth import tenancy
    from server.code.app import member_writes
    from server.core.errors import IdentityIncompleteError
    from server.operations.registry import OPERATIONS_BY_NAME
    from server.transport import gates

    async def _noop(*_a: Any, **_k: Any) -> None:
        return None

    async def incomplete(*_a: Any, **_k: Any) -> None:
        raise IdentityIncompleteError("name a namespace")

    async def held(_org: str) -> bool:
        return False

    monkeypatch.setattr(authz, "check_acted_for", _noop)
    monkeypatch.setattr(tenancy, "acted_for_and_held", _noop)
    monkeypatch.setattr(tenancy, "is_held", held)
    monkeypatch.setattr(member_writes, "authorize_op", incomplete)
    monkeypatch.setattr(
        gates, "gate_default_refused", lambda: PermissionError("the default namespace is refused")
    )
    op = OPERATIONS_BY_NAME["memory.search"]
    target = gates.Target(org=ORG, namespace=None, named_namespace=None, register_namespace=None)
    with pytest.raises(PermissionError, match=refusal):
        await gates.authorize(op, auth, target, transport="http")


# ---- the census -------------------------------------------------------------------------------

# Each comparison of a token's org with `*` under server/, by file and enclosing function,
# and why it never counts a `*` claim as one on an org. Anything else reads
# `AuthorizationClaims.claims_org` or `authz._spans_orgs`.
STAR_ORG_COMPARISONS: dict[str, str] = {
    "server/assistant/app/routes.py::chat_completions": (
        "files the answer's ledger row under '-' for a `*` token: no row names the org `*`"
    ),
    "server/assistant/app/runtime.py::refuse_org_wide": "refuses a `*` token the assistant",
    "server/auth/authz.py::_spans_orgs": "the rule itself: a trusted caller's `*` token",
    "server/auth/ceiling_access.py::ceiling_access": "answers nothing for a `*` token",
    "server/auth/context.py::caller_org": (
        "the org a call that names none runs in; a `*` claim still names nothing there"
    ),
    "server/auth/jwt.py::claims_org": "the rule itself",
    "server/auth/jwt.py::authenticate_token": (
        "an org host accepts a `*` token, which claims nothing there (`claims_org`); the "
        "fallback org of an end user's issuer"
    ),
    "server/auth/reader_identity.py::live_accounts_subject": (
        "a `*` token reads no person's connected accounts"
    ),
    "server/auth/reader_identity.py::signed_in_subject": "a `*` token signs in no person",
    "server/auth/scim_people.py::account_emails": "the account's own org, not a token's",
    "server/auth/sessions.py::is_primary_session": "a `*` token is no person's sign-in",
    "server/auth/source_registration.py::_revocations": (
        "an org admin's revocation key, which a `*` token never holds"
    ),
    "server/cli/access.py::_saves_to": "refuses `--saves-to` for `*`",
    "server/identity/app/me_callers.py::_verified_caller": (
        "the sign-up org a `*` caller is filed under; its claim names nothing there"
    ),
    "server/identity/app/members_in.py::_own_org": "no own org for a `*` token",
    "server/knowledge/app/mcp_worker_routes.py::__post_init__": (
        "a source worker profile names one org"
    ),
    "server/transport/gates.py::_trust_group": "no trust domain's bucket for a `*` token",
    "server/transport/tenancy_gate.py::acting_org": (
        "the sign-up org for the self-service routes; a `*` claim names nothing there"
    ),
}


def _is_star(node: ast.expr) -> bool:
    if isinstance(node, ast.Constant):
        return node.value == "*"
    if isinstance(node, (ast.Tuple, ast.List, ast.Set)):
        return any(_is_star(e) for e in node.elts)
    return False


def _is_org(node: ast.expr) -> bool:
    """A token's org as the code spells it: `<x>.org`, or `getattr(<x>, "org", ...)`."""
    if isinstance(node, ast.Attribute):
        return node.attr == "org"
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "getattr"
        and len(node.args) >= 2
        and isinstance(node.args[1], ast.Constant)
        and node.args[1].value == "org"
    )


def _star_org_comparisons() -> dict[str, list[int]]:
    found: dict[str, list[int]] = {}
    for path in sorted((ROOT / "server").rglob("*.py")):
        text = path.read_text(encoding="utf-8")
        if '"*"' not in text and "'*'" not in text:
            continue
        tree = ast.parse(text)
        rel = path.relative_to(ROOT).as_posix()

        def visit(node: ast.AST, where: str, rel: str = rel) -> None:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                where = node.name
            if isinstance(node, ast.Compare):
                sides = [node.left, *node.comparators]
                if any(_is_star(s) for s in sides) and any(_is_org(s) for s in sides):
                    found.setdefault(f"{rel}::{where}", []).append(node.lineno)
            for child in ast.iter_child_nodes(node):
                visit(child, where)

        visit(tree, "<module>")
    return found


def test_every_comparison_of_a_tokens_org_with_star_is_listed() -> None:
    """Fails on a new `<token>.org == "*"` (or `in (..., "*")`) under server/: a check
    that counts a `*` token's claim in an org. Read `claims_org` for a claim, or
    `authz._spans_orgs` for a token that acts across orgs, or list the comparison above
    with why it never counts the claim. Fails too on a listed one that is gone."""
    found = _star_org_comparisons()
    unlisted = {k: v for k, v in found.items() if k not in STAR_ORG_COMPARISONS}
    assert not unlisted, f"a token's org compared with '*' (file::function: lines): {unlisted}"
    gone = sorted(set(STAR_ORG_COMPARISONS) - set(found))
    assert not gone, f"listed comparisons no longer found, remove them: {gone}"
