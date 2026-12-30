"""Who reaches `/v1/admin/*`. Deployment-wide endpoints need PLATFORM_ADMIN; the org-scoped
ones (token.mint, namespace.adopt, claim_release) need ORG_ADMIN pinned to the caller's own
org, which PLATFORM_ADMIN is not. A per-namespace admin, flat or scoped, never passes, and
neither does a scoped token or a third-party client's session holding PLATFORM_ADMIN, which
does not wield it, as `/v1/whoami`'s `wielded_roles` says, nor a trusted caller's call
acting for another subject; Loom's own sign-in session passes. Every route of the two admin
routers and of the model-setup router (`/v1/admin/models`) is iterated, so a new one there
cannot be missed; `/v1/admin/claim_release` checks inside its handler and has its own tests
below."""

from __future__ import annotations

from typing import Any

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from starlette.requests import Request

import server.auth.revocation as rev
from server.auth import authz
from server.auth import routes as auth_routes
from server.auth.jwt import mint_token
from server.insights.app import admin_routes as admin
from server.insights.app import provider_routes
from server.operations.base import Role
from server.settings import settings

ORG_SCOPED = {"/v1/admin/requests.alerts", "/v1/admin/token.mint", "/v1/admin/namespace.adopt"}


def _request(headers: dict[str, str]) -> Request:
    """A request with these headers, routed to no endpoint, so no gate reads a settings body."""
    raw = [(name.lower().encode(), value.encode()) for name, value in headers.items()]
    return Request({"type": "http", "method": "POST", "path": "/", "headers": raw})


CALLERS: dict[str, dict[str, Any]] = {
    "viewer": {"roles": ["viewer"]},
    "writer": {"roles": ["writer"]},
    "namespace-admin": {"roles": ["admin"]},
    "scoped-admin": {"roles": [], "ns_roles": {"n": "admin"}},
    "scoped-platform-admin": {"roles": ["platform_admin"], "ns_roles": {"n": "admin"}},
    "org-admin": {"roles": ["org_admin"]},
    "platform-admin": {"roles": ["platform_admin"]},
    "platform-admin-session": {
        "roles": ["platform_admin"],
        "session_id": "s-1",
        "first_party": True,
    },
    "third-party-session": {"roles": ["platform_admin"], "session_id": "s-1"},
}
WIELDS_PLATFORM_ADMIN = {"platform-admin", "platform-admin-session"}
HOLDS_IT_UNWIELDED = {"scoped-platform-admin", "third-party-session"}


def _token(caller: str, org: str = "acme") -> str:
    return mint_token(
        subject=f"{caller}@x", org=org, namespaces=["n"], ttl_seconds=60, **CALLERS[caller]
    )


def _routes() -> list[tuple[str, APIRoute]]:
    return [
        (r.path, r)
        for router in (admin.admin_router, admin.org_admin_router, provider_routes.provider_router)
        for r in router.routes
        if isinstance(r, APIRoute)
    ]


def test_the_org_scoped_set_is_exactly_the_org_admin_router() -> None:
    assert {r.path for r in admin.org_admin_router.routes} == ORG_SCOPED
    assert not {r.path for r in admin.admin_router.routes} & ORG_SCOPED


@pytest.mark.parametrize(("path", "route"), _routes(), ids=[p for p, _ in _routes()])
@pytest.mark.parametrize("caller", list(CALLERS))
@pytest.mark.asyncio
async def test_every_admin_route_admits_only_its_authority(
    monkeypatch: pytest.MonkeyPatch, path: str, route: APIRoute, caller: str
) -> None:
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)
    gates = [d.dependency for d in route.dependencies]
    if path.startswith("/v1/admin/models"):
        expected = provider_routes.require_model_operator
    elif path in ORG_SCOPED:
        expected = admin.require_org_admin
    else:
        expected = admin.require_admin
    assert gates == [expected]
    request = _request({"Authorization": f"Bearer {_token(caller)}"})
    if path in ORG_SCOPED:
        allowed = caller == "org-admin"
    else:
        allowed = caller in WIELDS_PLATFORM_ADMIN
    if allowed:
        admitted = await gates[0](request)
        # require_model_operator answers None once it admits
        assert admitted is not None or expected is provider_routes.require_model_operator
        return
    with pytest.raises(HTTPException) as err:
        await gates[0](request)
    assert err.value.status_code == 403
    # The role as minted shows in /v1/whoami, so a platform check's refusal says why it does
    # not count; an org admin's check is not one.
    held_only = authz.UNWIELDED_NOTE in str(err.value.detail)
    assert held_only == (caller in HOLDS_IT_UNWIELDED and path not in ORG_SCOPED)


@pytest.mark.parametrize(
    ("path", "body"),
    [
        ("/v1/admin/requests.alerts", {"org": "globex"}),
        ("/v1/admin/token.mint", {"name": "s", "org": "globex", "namespaces": ["n"]}),
        ("/v1/admin/namespace.adopt", {"org": "globex", "namespace": "n", "new_admin": "eve"}),
        ("/v1/admin/claim_release", {"org": "globex", "namespace": "n"}),
    ],
)
@pytest.mark.parametrize("roles", [["org_admin"], ["org_admin", "platform_admin"]])
def test_an_org_admin_of_another_org_is_refused(
    monkeypatch: pytest.MonkeyPatch, path: str, body: dict[str, Any], roles: list[str]
) -> None:
    """An org admin's route acts in its own org, and platform_admin beside org_admin crosses
    into no other org there (`admit_org` with `platform` false)."""
    from server.identity.app import claim_release

    def no_client() -> object:
        raise AssertionError("refused before any read or write")

    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)
    monkeypatch.setattr("server.core.ch.get_client", no_client)
    app = FastAPI()
    app.include_router(admin.org_admin_router)
    app.include_router(claim_release.router)
    token = mint_token(subject="ann@x", org="acme", namespaces=["n"], ttl_seconds=60, roles=roles)
    r = TestClient(app).post(path, json=body, headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 403, r.text
    assert r.json()["detail"]["code"] == "AUTH_INSUFFICIENT"
    assert authz.UNWIELDED_NOTE not in r.text


def test_an_org_admins_third_party_session_adopts_no_namespace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Adoption makes a namespace's admin, so it takes an org admin's own token
    (`authz.org_reach`): its third-party client's session passes the router's role gate and
    is refused before any read or write."""

    def no_client() -> object:
        raise AssertionError("refused before any read or write")

    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)
    monkeypatch.setattr("server.core.ch.get_client", no_client)
    app = FastAPI()
    app.include_router(admin.org_admin_router)
    session = mint_token(
        subject="ann@x", org="acme", namespaces=["n"], roles=["org_admin"], session_id="s-1"
    )
    r = TestClient(app).post(
        "/v1/admin/namespace.adopt",
        json={"org": "acme", "namespace": "n", "new_admin": "eve"},
        headers={"Authorization": f"Bearer {session}"},
    )
    assert r.status_code == 403, r.text
    assert "signed in itself" in r.json()["detail"]["message"]


@pytest.mark.parametrize("caller", ["namespace-admin", "scoped-admin", "third-party-session"])
def test_claim_release_admits_no_namespace_admin(
    monkeypatch: pytest.MonkeyPatch, caller: str
) -> None:
    from server.identity.app import claim_release

    def no_client() -> object:
        raise AssertionError("refused before any read or write")

    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)
    monkeypatch.setattr("server.core.ch.get_client", no_client)
    app = FastAPI()
    app.include_router(claim_release.router)
    r = TestClient(app).post(
        "/v1/admin/claim_release",
        json={"org": "acme", "namespace": "n"},
        headers={"Authorization": f"Bearer {_token(caller)}"},
    )
    assert r.status_code == 403, r.text


@pytest.mark.parametrize("caller", list(CALLERS))
def test_whoami_lists_platform_admin_as_wielded_for_the_callers_the_gate_admits(
    monkeypatch: pytest.MonkeyPatch, caller: str
) -> None:
    """The dashboard offers a platform page on `/v1/whoami`'s `wielded_roles`, which names
    PLATFORM_ADMIN for exactly the callers `require_admin` admits above."""
    monkeypatch.setattr(rev, "_loaded", True)
    app = FastAPI()
    auth_routes.attach(app)
    body = (
        TestClient(app)
        .get("/v1/whoami", headers={"Authorization": f"Bearer {_token(caller)}"})
        .json()
    )
    assert body["roles"] == [r.upper() for r in CALLERS[caller]["roles"]]
    assert ("PLATFORM_ADMIN" in body["wielded_roles"]) == (caller in WIELDS_PLATFORM_ADMIN)


@pytest.mark.parametrize(
    "caller", ["viewer", "writer", "org-admin", "platform-admin", "platform-admin-session"]
)
@pytest.mark.parametrize("gate", [admin.require_admin, admin.require_org_admin])
@pytest.mark.asyncio
async def test_a_call_acting_for_a_subject_passes_no_admin_gate(
    monkeypatch: pytest.MonkeyPatch, caller: str, gate: Any
) -> None:
    """Fails when the gate judges the bearer rather than the identity the op transports
    run the call as (`gateway.effective_auth`): acting for a subject, a trusted caller's
    call passes no admin gate, whatever its own token holds. The refusal names the header
    and no role, since the call's role is not why it is refused."""
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)
    monkeypatch.setattr(settings, "trusted_callers", f"{caller}@x")
    headers = {"Authorization": f"Bearer {_token(caller)}", "X-Loom-On-Behalf-Of": "alice"}
    with pytest.raises(HTTPException) as err:
        await gate(_request(headers))
    assert err.value.status_code == 403
    message = err.value.detail["message"]
    assert "serves no call sent with X-Loom-On-Behalf-Of" in message, message
    # No role in either spelling; "admin" alone is the endpoint's kind, not a role.
    roles = {r.name for r in Role} | {r.name.lower() for r in Role if r is not Role.ADMIN}
    assert [r for r in roles if r in message] == [], message


@pytest.mark.asyncio
async def test_the_admin_gate_ignores_the_header_of_a_bearer_no_one_trusts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A bearer outside `LOOM_TRUSTED_CALLERS` acts for nobody, as on the op endpoint: the
    gate admits its own platform admin token and the handlers see it unchanged."""
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)
    monkeypatch.setattr(settings, "trusted_callers", "gateway")
    token = _token("platform-admin")
    request = _request({"Authorization": f"Bearer {token}", "X-Loom-On-Behalf-Of": "alice"})
    admitted = await admin.require_admin(request)
    assert admitted is not None
    assert (admitted.subject, admitted.impersonated_by) == ("platform-admin@x", "")


@pytest.mark.asyncio
async def test_the_admin_gate_refuses_a_header_no_trusted_caller_may_send(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A grant principal is never acted for: 403, as on a call."""
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)
    monkeypatch.setattr(settings, "trusted_callers", "platform-admin@x")
    token = _token("platform-admin")
    request = _request({"Authorization": f"Bearer {token}", "X-Loom-On-Behalf-Of": "group:staff"})
    with pytest.raises(HTTPException) as err:
        await admin.require_admin(request)
    assert err.value.status_code == 403
    assert "a trusted caller acts for a Loom subject" in err.value.detail["message"]


@pytest.mark.parametrize(
    ("path", "body"),
    [
        ("/v1/admin/namespace.adopt", {"org": "acme", "namespace": "n", "new_admin": "eve"}),
        (
            "/v1/admin/bots.create",
            {"name": "b", "org": "acme", "namespace_roles": [], "dry_run": True},
        ),
    ],
)
def test_an_admin_route_serves_no_call_acting_for_a_subject(
    monkeypatch: pytest.MonkeyPatch, path: str, body: dict[str, Any]
) -> None:
    """Fails when a platform admin's call acting for a subject reaches the handler, which
    would act and record it as the caller itself: it is refused before any read, write or
    audit row."""
    from server.identity.app import admin_account_routes
    from server.observability import audit

    def no_client() -> object:
        raise AssertionError("refused before any read or write")

    async def no_audit(*_args: object, **_kwargs: object) -> str:
        raise AssertionError("refused before any audit row")

    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)
    monkeypatch.setattr(settings, "trusted_callers", "platform-admin@x")
    monkeypatch.setattr("server.core.ch.get_client", no_client)
    monkeypatch.setattr(audit, "emit", no_audit)
    app = FastAPI()
    app.include_router(admin.org_admin_router)
    app.include_router(admin_account_routes.router)
    token = _token("platform-admin")
    headers = {"Authorization": f"Bearer {token}", "X-Loom-On-Behalf-Of": "alice"}
    r = TestClient(app).post(path, json=body, headers=headers)
    assert r.status_code == 403, r.text
    assert r.json()["detail"]["code"] == "AUTH_INSUFFICIENT"


def test_auth_off_leaves_the_gates_open(monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio

    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: False)
    request = _request({})
    assert asyncio.run(admin.require_admin(request)) is None
    assert asyncio.run(admin.require_org_admin(request)) is None


def test_request_alerts_never_cross_an_admins_org_or_read_scope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.auth import context
    from server.observability.store import request_health

    seen = []

    async def scope(org):
        assert context.current_auth().org == org
        return context.OrgScopeFilter(True, " AND namespace = {ns:String}", {"ns": "same"})

    async def read(org, where, params):
        seen.append((org, where, params))
        return (
            [
                dict(
                    alert_namespace="same",
                    requests=20,
                    faults=6,
                    ok=14,
                    over_budget=0,
                    failing=True,
                    slow=False,
                )
            ]
            if org == "a"
            else []
        )

    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)
    monkeypatch.setattr(context, "resolve_org_scope", scope)
    monkeypatch.setattr(request_health, "org_alerts", read)
    app = FastAPI()
    app.include_router(admin.org_admin_router)
    c = TestClient(app)

    def poll(signed, requested, *, role="org_admin", machine=False, **claims):
        token = mint_token(
            subject="owner",
            org=signed,
            roles=[role],
            namespaces=["*"],
            is_service_account=machine,
            ttl_seconds=60,
            **claims,
        )
        return c.post(
            "/v1/admin/requests.alerts",
            json={"org": requested},
            headers={"Authorization": f"Bearer {token}"},
        )

    a = poll("a", "a")
    assert a.status_code == 200, a.text
    assert a.headers["cache-control"] == "private, no-store"
    assert a.json()["org"] == "a"
    assert a.json()["alerts"][0]["alert_namespace"] == "same"
    assert poll("b", "b").json() == {"org": "b", "alerts": [], "truncated": False}
    assert poll("b", "a").status_code == 403
    assert poll("b", "a", role="platform_admin").status_code == 403
    assert poll("*", "*", role="platform_admin").status_code == 403
    assert poll("a", "a", role="viewer").status_code == 403
    assert poll("a", "a", machine=True).status_code == 403
    assert poll("a", "a", read_scope="own_user").status_code == 403
    assert poll("a", "a", session_id="third-party").status_code == 403
    assert seen == [(org, " AND namespace = {ns:String}", {"ns": "same"}) for org in ("a", "b")]
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: False)
    assert c.post("/v1/admin/requests.alerts", json={"org": "a"}).status_code == 403
