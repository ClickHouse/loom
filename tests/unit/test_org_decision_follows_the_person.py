"""In an org other than a token's own, a person is admitted through the account that holds their address.

On a cell that requires provisioning a token's names are names of the token's own org.
Another org admits the person only through an account of its own that holds, verified, an
address the person's own account holds verified, with every address of both provisioned;
an account there that only shares the name admits no one. Every entry point that asks
another org answers by that rule: the acted-for check, the op gate's order, the admin
routes' org checks, the listings, the every-org check and the registration of a
platform-admin bot. A sign-in that lands on a linked account carries that account's name
and org, so it is decided the same way. The decision is asked of another org in one
place, which the last case holds."""

from __future__ import annotations

import ast
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from server.auth import (
    authz,
    identity_index,
    jit,
    login,
    machines,
    oauth,
    revocation,
    scim,
    sso_links,
    tenancy,
)
from server.auth.jwt import AuthInfo, mint_token, verify_token
from server.core import cell, ch, leases
from server.core.paths import REPO_ROOT
from server.identity.app import account_admin
from server.identity.app import admin_account_routes as routes
from server.identity.store import namespaces
from server.insights.app import admin_routes
from server.observability import audit
from server.operations.base import Role
from server.settings import settings
from tests.unit.test_admin_listings_keep_to_admitted_orgs import _client, _directory
from tests.unit.test_platform_admin_bots import _REFUSED_BY_AN_ORG
from tests.unit.test_platform_admin_bots import made as made
from tests.unit.test_platform_admin_bots import registry as registry
from tests.unit.test_scim_people import People
from tests.unit.test_scim_people import people as people

_PAT = "pat@corp.test"
_QUINN = "quinn@corp.test"

# What `globex` holds under the name `q`, and whether it admits the token of `acme/q`,
# whose account holds the verified address `pat@corp.test`.
_THEIRS = pytest.mark.parametrize(
    ("theirs", "admitted"),
    [(_QUINN, False), (_PAT, True)],
    ids=["another person's address", "the person's address"],
)


@pytest.fixture
def two_orgs(people: People, monkeypatch: pytest.MonkeyPatch) -> People:
    """Auth on, on a cell that requires provisioning and holds `acme` and `globex`, the
    two orgs of the namespace directory."""

    async def held_orgs() -> list[str]:
        return ["acme", "globex"]

    monkeypatch.setattr(type(admin_routes.settings), "auth_actually_required", lambda self: True)
    _directory(monkeypatch, "acme", "globex")
    monkeypatch.setattr(cell, "gate_reason", lambda: "")
    monkeypatch.setattr(tenancy, "ensure_held", AsyncMock())
    # The cell's own list of its orgs, for a check that reads it beside the directory.
    monkeypatch.setattr(tenancy, "held_orgs", held_orgs, raising=False)
    return people


def _accounts(world: People, theirs: str) -> None:
    world.accounts.append(("acme", "q", _PAT, True))
    world.accounts.append(("globex", "q", theirs, True))
    for address in {_PAT, theirs}:
        world.provision(address)


def _signed_in(name: str = "q") -> str:
    """A person's own first-party session as a platform admin, of the account `acme/<name>`."""
    return mint_token(
        name,
        "acme",
        ["*"],
        ["platform_admin"],
        is_service_account=False,
        session_id="s-1",
        first_party=True,
    )


def _person() -> AuthInfo:
    return verify_token(_signed_in())


@_THEIRS
async def test_the_acted_for_check_decides_another_org_by_the_person(
    two_orgs: People, theirs: str, admitted: bool
) -> None:
    _accounts(two_orgs, theirs)
    info = _person()
    assert info.has_role(Role.PLATFORM_ADMIN)
    await authz.check_acted_for(info, "acme")
    if admitted:
        await authz.check_acted_for(info, "globex")
        return
    with pytest.raises(authz.ActedForRefused, match="revoked or deprovisioned"):
        await authz.check_acted_for(info, "globex")


@_THEIRS
async def test_the_op_gate_decides_another_org_by_the_person(
    two_orgs: People, theirs: str, admitted: bool
) -> None:
    """The gate's order for a platform-admin op in `globex`: the subject, the cell, the role."""
    _accounts(two_orgs, theirs)
    info = _person()
    if not admitted:
        with pytest.raises(authz.ActedForRefused):
            await tenancy.acted_for_and_held("globex", info)
        assert tenancy.ensure_held.await_count == 0  # type: ignore[attr-defined]
        return
    await tenancy.acted_for_and_held("globex", info)
    await authz.check_authorized(info, Role.PLATFORM_ADMIN, "globex")


@_THEIRS
async def test_the_admin_routes_decide_the_org_they_act_in_by_the_person(
    two_orgs: People, theirs: str, admitted: bool
) -> None:
    """`admit_org` for a body's org and `admits_found_row` for the org of a found row."""
    _accounts(two_orgs, theirs)
    info = _person()
    await admin_routes.admit_org(info, "acme", "link an account in")
    assert await admin_routes.admits_found_row(info, "acme")
    assert await admin_routes.admits_found_row(info, "globex") is admitted
    if admitted:
        await admin_routes.admit_org(info, "globex", "link an account in")
        return
    with pytest.raises(HTTPException) as refused:
        await admin_routes.admit_org(info, "globex", "link an account in")
    assert refused.value.status_code == 403
    assert refused.value.detail == {
        "code": "AUTH_INSUFFICIENT",
        "message": "cannot link an account in org 'globex': "
        "the subject this token acts for is refused there",
    }


@_THEIRS
async def test_the_listings_and_the_every_org_check_decide_each_org_by_the_person(
    two_orgs: People, theirs: str, admitted: bool
) -> None:
    _accounts(two_orgs, theirs)
    info = _person()
    orgs = await admin_routes.admitted_orgs(info, ["acme", "globex"])
    assert orgs == (["acme", "globex"] if admitted else ["acme"])
    assert await admin_routes.every_org_admits(info) is admitted


@_THEIRS
def test_a_platform_admin_bot_is_registered_only_where_each_org_admits_the_person(
    two_orgs: People,
    registry: dict[str, Any],
    made: dict[str, list[Any]],
    theirs: str,
    admitted: bool,
) -> None:
    _accounts(two_orgs, theirs)
    body = {"name": "ops-bot", "org": "acme", "namespace_roles": [], "platform_admin": True}
    answer = _client().post(
        "/v1/admin/bots.create",
        json={**body, "generate_key": True},
        headers={"Authorization": f"Bearer {_signed_in()}"},
    )
    if admitted:
        assert answer.status_code == 200, answer.text
        saved = registry["bots"]["ops-bot"]
        assert (saved["platform_admin"], saved["updated_by"]) == (True, "admin:q")
        return
    assert answer.status_code == 403, answer.text
    detail = answer.json()["detail"]
    assert (detail["code"], detail["message"]) == ("AUTH_INSUFFICIENT", _REFUSED_BY_AN_ORG)
    assert registry["bots"] == {} and registry["audits"] == []
    assert made == {"keys": [], "cut": []}


# ---- a sign-in that lands on a linked account ------------------------------------


@dataclass
class Directory(People):
    """`People` over account rows a link rewrites and a sign-in reads: an address is
    verified on a row with no password and on a linked one."""

    rows: dict[tuple[str, str], dict[str, Any]] = field(default_factory=dict)
    links: set[tuple[str, str, str]] = field(default_factory=set)  # (email, org, namespace)
    audits: list[tuple[str, str, str]] = field(default_factory=list)  # (event, org, actor)

    def account(self, org: str, name: str, email: str, *, password: bool = False) -> None:
        """The account `org/name`, owned by `name`, under `email`."""
        self.rows[(org, name)] = {
            "org": org,
            "namespace": name,
            "owner_email": name,
            "contact_email": email,
            "password_hash": "h" if password else "",
            "active": True,
            "updated_at": datetime(2000, 1, 1),
        }
        self.fold()

    def fold(self) -> None:
        self.accounts[:] = [
            (
                r["org"],
                r["owner_email"],
                r["contact_email"],
                not r["password_hash"]
                or (r["contact_email"], r["org"], r["namespace"]) in self.links,
            )
            for r in self.rows.values()
        ]

    async def query_one(self, sql: str, params: Any = None) -> Any:
        p = params or {}
        if "AS held" in sql:  # another account of the org holding the old address verified
            return None
        if "loom.namespaces" in sql and "email" in p:  # an account of any org naming it
            named = [r for r in self.rows.values() if r["contact_email"] == p["email"]]
            return {"org": named[0]["org"], "namespace": named[0]["namespace"]} if named else None
        return await super().query_one(sql, params)

    async def query_all(self, sql: str, params: Any = None) -> Any:
        p = params or {}
        if "loom.namespace_grants" in sql or "SELECT owner_email, contact_email" in sql:
            return []  # no grant under the old address, no other spelling of the owner
        if "ident" in p:  # the accounts a sign-in with the address reaches
            reached = [
                r
                for r in self.rows.values()
                if r["contact_email"] == p["ident"]
                and (
                    not r["password_hash"]
                    or (r["contact_email"], r["org"], r["namespace"]) in self.links
                )
            ]
            return sorted(reached, key=lambda r: (r["org"], r["namespace"]))
        return await super().query_all(sql, params)

    async def insert(self, table: str, rows: list[dict[str, Any]], *_a: Any) -> None:
        assert table == "loom.namespaces", table
        for row in rows:
            self.rows[(row["org"], row["namespace"])] = dict(row)
        self.fold()


@pytest.fixture
def directory(two_orgs: People, monkeypatch: pytest.MonkeyPatch) -> Directory:
    """The stores a link and a dashboard sign-in read and write, held in memory."""
    world = Directory()

    @asynccontextmanager
    async def held(*_a: Any, **_k: Any) -> Any:
        yield True

    async def fetch_row(org: str, namespace: str) -> dict[str, Any] | None:
        return world.rows.get((org, namespace))

    async def linked(email: str) -> list[tuple[str, str]]:
        return sorted((org, ns) for address, org, ns in world.links if address == email)

    async def link(email: str, accounts: Any, by: str, **_k: Any) -> None:
        world.links.update((email, org, ns) for org, ns in accounts)
        world.fold()

    async def unlink(email: str, accounts: Any, by: str) -> None:
        world.links.difference_update((email, org, ns) for org, ns in accounts)
        world.fold()

    async def emit(event: str, **kw: Any) -> str:
        world.audits.append((event, kw["org"], kw["actor"]))
        return ""

    for module in (ch, scim, machines, login, sso_links):
        monkeypatch.setattr(module, "get_client", lambda: world)
    monkeypatch.setattr(settings, "oauth_login_provider", "oidc")
    monkeypatch.setattr(account_admin, "account_change", held)
    monkeypatch.setattr(leases, "holding", held)
    monkeypatch.setattr(namespaces, "fetch_row", fetch_row)
    monkeypatch.setattr(sso_links, "linked", linked)
    monkeypatch.setattr(sso_links, "link", link)
    monkeypatch.setattr(sso_links, "unlink", unlink)
    monkeypatch.setattr(sso_links, "attest_domain", AsyncMock())
    monkeypatch.setattr(identity_index, "account_added", AsyncMock())
    monkeypatch.setattr(identity_index, "account_gone", AsyncMock())
    monkeypatch.setattr(jit, "finish_unfinished_account", AsyncMock())
    monkeypatch.setattr(revocation, "subjects_revoked", AsyncMock(return_value=[]))
    monkeypatch.setattr(audit, "emit", emit)
    return world


async def test_a_sign_in_on_a_linked_account_is_decided_by_that_accounts_address(
    directory: Directory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A platform admin of `acme` links the password account `acme/q` to a provisioned
    address, while `globex` holds the name `q` for another person. The sign-in of that
    address carries `(acme, q)` and `platform_admin`: `acme` admits it, the gate in
    `globex` refuses it, and it is no caller every org admits."""
    robin = "robin@corp.test"
    monkeypatch.setattr(settings, "platform_admins", f"{_PAT},{robin}")
    directory.account("acme", "pat", _PAT)
    directory.account("acme", "q", "old@home.test", password=True)
    directory.account("globex", "q", _QUINN)
    for address in (_PAT, _QUINN, robin):
        directory.provision(address)
    admin = verify_token(_signed_in("pat"))
    link = routes.LinkInput(email=robin, org="acme", namespace="q")
    assert (await routes.sso_link(link, admin))["linked"] == {"org": "acme", "namespace": "q"}
    assert ("acme", "q", robin, True) in directory.accounts

    pending = {"kind": "dashboard", "nonce": "n", "code_verifier": "v", "state": "s"}
    claims = {"email": robin, "email_verified": True}
    response = await oauth.finish_sign_in(pending, robin, claims, "upstream")
    assert response.status_code == 302, response.body
    info = verify_token(response.headers["location"].split("#token=")[1])
    assert (info.subject, info.org) == ("q", "acme")
    assert info.has_role(Role.PLATFORM_ADMIN)
    assert directory.audits == [
        ("auth.sso_linked", "acme", "admin:pat"),
        ("auth.sso_signin", "acme", "q"),
    ]

    assert not await scim.refuses_auth(info)
    assert await admin_routes.admitted_orgs(info, ["acme", "globex"]) == ["acme"]
    with pytest.raises(authz.ActedForRefused):
        await tenancy.acted_for_and_held("globex", info)
    assert await admin_routes.every_org_admits(info) is False


# ---- where the decision is asked --------------------------------------------------

# The functions that ask the decision for a token (`refuses_auth`): authentication, in
# the token's own org, and the one gate that asks the org a call names.
_ASKS_FOR_A_TOKEN = {
    ("server/auth/jwt.py", "authenticate_token"),
    ("server/auth/authz.py", "_check_provisioning"),
}
# The functions that ask it for a subject (`refuses_subject`) outside the decision's own
# modules: each asks the account's own org, with the address the caller verified.
_ASKS_FOR_A_SUBJECT = {
    ("server/auth/oauth.py", "_redirect_with_code"),
    ("server/auth/oauth.py", "_account_for"),
    ("server/auth/oauth.py", "_refused_sign_in"),
    ("server/auth/oauth.py", "issue_tokens"),
    ("server/auth/oauth.py", "_refresh_session"),
    ("server/auth/device.py", "device_approve"),
    ("server/auth/org_claims.py", "_redeem_for_email"),
    ("server/knowledge/app/connected_accounts.py", "_standing"),
}
_BUILDS_A_DECISION = {
    ("server/auth/scim_people.py", "refuses_subject"),
    ("server/cli/cell_scim.py", "_refuses_person"),
}
_OWN_MODULES = ("server/auth/scim.py", "server/auth/scim_people.py")


_ASKED = ("refuses_auth", "refuses_subject", "_Decision")


def _calls() -> dict[str, list[tuple[str, str, ast.Call]]]:
    """Every call of each name of `_ASKED` under `server/`: its file, its outermost
    function, the call."""
    found: dict[str, list[tuple[str, str, ast.Call]]] = {name: [] for name in _ASKED}

    def walk(node: ast.AST, outer: str, file: str) -> None:
        for child in ast.iter_child_nodes(node):
            inside = outer
            if not outer and isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef):
                inside = child.name
            if isinstance(child, ast.Call):
                callee = child.func
                called = getattr(callee, "attr", None) or getattr(callee, "id", None)
                if called in found:
                    found[called].append((file, inside, child))
            walk(child, inside, file)

    for path in sorted((REPO_ROOT / "server").rglob("*.py")):
        text = path.read_text(encoding="utf-8")
        if any(name in text for name in _ASKED):  # a file that names none calls none
            walk(ast.parse(text), "", path.relative_to(REPO_ROOT).as_posix())
    return found


def test_another_org_is_asked_about_a_token_in_one_place() -> None:
    """Fails when a new caller asks the decision of another org by a name: a call of
    `refuses_auth` outside authentication and the provisioning gate, a call of
    `refuses_subject` outside the listed own-org callers or one that passes a token's
    org, a decision built elsewhere, or `refuses_auth` not passing the token's org."""
    calls = _calls()
    assert {(f, fn) for f, fn, _ in calls["refuses_auth"]} == _ASKS_FOR_A_TOKEN
    subject_calls = calls["refuses_subject"]
    outside = [(f, fn, c) for f, fn, c in subject_calls if f not in _OWN_MODULES]
    assert {(f, fn) for f, fn, _ in outside} == _ASKS_FOR_A_SUBJECT
    assert not [(f, fn) for f, fn, c in outside if any(k.arg == "home" for k in c.keywords)]
    assert {(f, fn) for f, fn, _ in calls["_Decision"]} == _BUILDS_A_DECISION
    (passed,) = [c for f, fn, c in subject_calls if (f, fn) == (_OWN_MODULES[0], "refuses_auth")]
    home = {k.arg: ast.unparse(k.value) for k in passed.keywords}.get("home")
    assert home == "auth.org"
