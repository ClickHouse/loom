"""A delegation token is served only where every call is gated by its grants, so its
consent and its bot's roles bound it: the op endpoint over HTTP and MCP, downloads,
uploads, the chat route and the task-watch stream, and `/v1/whoami` describes it. Every
other bearer route refuses it 403 `delegation_route` before its handler runs
(`bearer.verify_bearer_header`'s `serves_delegation`).

On the op endpoint, an op that answers from the person's own account tells of their
grants and requests only on the namespaces the token's role map names:
`namespace.list_mine`, `grants.pending_for_me`, `namespace.browse` and `code.repos`.

A defect these fail on: a bot listing or revoking the person's tokens, reading their
sharing summary or aliases, or changing their default namespace with a delegation token,
or learning of the person's memberships and the requests they decide outside the consent."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from starlette.testclient import TestClient

from server.auth import authz, bearer, consent
from server.auth.jwt import AuthInfo, mint_token, verify_token
from server.identity.app import me_routes
from server.identity.domain.grants import PendingGrant
from server.operations.base import grant_rank
from server.settings import settings
from tests.unit.delegation_tokens import delegation_token


def _token() -> str:
    """Ada's delegation token for the help desk bot, whose role in `support` is admin, so
    only the route's refusal stops it."""
    return delegation_token(ns_roles={"support": "admin"})


@pytest.fixture
def refusals(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Delegation on, its bot and person active; the refusal reasons counted."""
    counted: list[str] = []

    async def bot_ended(name: str) -> bool:
        return False

    async def account_active(org: str, person: str) -> bool:
        return True

    def record(error: Any, **_: Any) -> None:
        counted.append(getattr(error, "reason", "invalid"))

    monkeypatch.setattr(settings, "auth_delegation_enabled", True)
    monkeypatch.setattr(settings, "auth_required", True)
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)
    monkeypatch.setattr(authz, "bot_ended", bot_ended)
    monkeypatch.setattr(consent, "creator_account_active", account_active)
    monkeypatch.setattr(bearer, "record_auth_refusal", record)
    return counted


@pytest.mark.parametrize(
    ("method", "path", "body"),
    [
        ("GET", "/v1/me/service_accounts", None),
        ("POST", "/v1/me/service_accounts.revoke", {"name": "deploy-bot"}),
        ("GET", "/v1/me/sharing-summary", None),
        ("GET", "/v1/me/aliases", None),
        ("POST", "/v1/me/set-default-namespace", {"namespace": "support"}),
    ],
)
def test_a_caller_route_refuses_a_delegation_token_before_its_handler(
    refusals: list[str], method: str, path: str, body: dict[str, str] | None
) -> None:
    app = FastAPI()
    me_routes.attach(app)
    headers = {"Authorization": f"Bearer {_token()}"}
    r = TestClient(app).request(method, path, json=body, headers=headers)
    assert r.status_code == 403, r.text
    assert r.json()["detail"] == {
        "code": "AUTH_INSUFFICIENT",
        "message": bearer.NOT_FOR_DELEGATION,
        "reason": "delegation_route",
    }
    assert refusals == ["delegation_route"]


async def test_a_route_that_bounds_every_call_serves_it(refusals: list[str]) -> None:
    served = await bearer.verify_bearer_header(f"Bearer {_token()}", serves_delegation=True)
    assert served is not None and (served.subject, served.act) == ("ada", "sa:helpdesk")
    own = mint_token("ada", "acme", ["support"], ["viewer"], is_service_account=False)
    assert (await bearer.verify_bearer_header(f"Bearer {own}")) is not None
    assert refusals == []


def test_only_the_routes_that_gate_every_call_by_grant_serve_it() -> None:
    """The routes the delegation page names; a route added here gates each call by the
    token's grants, and the page and the refusal's message name it."""
    server = Path(__file__).resolve().parents[2] / "server"
    serving = {
        str(p.relative_to(server))
        for p in server.rglob("*.py")
        if "serves_delegation=True" in p.read_text(encoding="utf-8")
    }
    assert serving == {
        "transport/http.py",
        "knowledge/app/download_routes.py",
        "knowledge/app/upload_routes.py",
        "assistant/app/routes.py",
        "tasks/app/watch_routes.py",
    }


def _grant(namespace: str, role: str) -> dict[str, Any]:
    return {
        "namespace": namespace,
        "role": role,
        "status": "active",
        "pending_role": None,
        "pending_since": None,
        "joined_at": datetime(2026, 9, 18),
        "visibility": "private",
        "kind": "memory",
        "description": "",
        "is_new": 0,
    }


def _as_bot(monkeypatch: pytest.MonkeyPatch, ns_roles: dict[str, str]) -> AuthInfo:
    """Ada's delegation token with `ns_roles` as the current caller, her spellings her own."""
    import server.auth.aliases as aliases
    import server.auth.context as context
    import server.identity.app.grants as grants

    async def _aliases(org: str, subject: str, *, ch: Any = None) -> list[str]:
        return [subject]

    auth = verify_token(delegation_token(ns_roles=ns_roles))
    monkeypatch.setattr(aliases, "subject_aliases", _aliases)
    for module in (context, grants):
        monkeypatch.setattr(module, "current_auth", lambda: auth)
    return auth


async def test_the_membership_list_names_only_the_namespaces_of_the_consent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ada is admin of `billing` and may complete the registration of `billing-notes`,
    both outside the consent: the list a bot reads as her names `support` alone, so it
    learns nothing of the others, as a read there answers."""
    import server.identity.app.namespace as registry
    import server.identity.app.namespace_membership as membership
    from server.identity.api.models import NamespaceListMineInput

    owned = {**_grant("billing-notes", ""), "owned": 1}
    held = [_grant("support", "viewer"), _grant("billing", "admin"), owned]

    async def _completes(org: str, rows: dict[str, Any], caller: str) -> set[str]:
        return set(rows)

    class _CH:
        async def query_all(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
            return [dict(g) for g in held]

        async def query_one(self, sql: str, params: Any = None) -> dict[str, Any] | None:
            return None

    _as_bot(monkeypatch, {"support": "viewer"})
    monkeypatch.setattr(registry, "resolve_subject", lambda _org, s=None: s or "ada")
    monkeypatch.setattr(registry, "owners_complete", _completes)
    monkeypatch.setattr(membership, "get_client", lambda: _CH())
    out = await membership.handle_namespace_list_mine(
        NamespaceListMineInput(org="acme", subject="ada")
    )
    assert [r.namespace for r in out.rows] == ["support"]
    assert out.completes_registration == []


async def test_the_approvals_list_names_only_the_requests_the_token_decides(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ada administers all three namespaces; the token is admin only in `support`, so the
    requests on `wiki` (viewer) and `billing` (outside the consent) are not read, and a
    token admin nowhere reads none. The gate `grants.approve` checks admits the token as
    `support`'s admin, so its request is listed."""
    from server.auth import delegation
    from server.core import grant_cache
    from server.identity.api.models_grants import GrantsPendingForMeInput
    from server.identity.app import grants
    from server.identity.store import grants as grants_repo

    async def _active(org: str, person: str) -> bool:
        return True

    async def _ada_administers(org: str, subject: str) -> grant_cache.GrantMap:
        held = ("support", "wiki", "billing") if subject == "ada" else ()
        return grant_cache.GrantMap(ranks=dict.fromkeys(held, grant_rank("admin")))

    monkeypatch.setattr(delegation, "creator_account_active", _active)
    monkeypatch.setattr(grant_cache, "_read", _ada_administers)

    def _request(namespace: str) -> PendingGrant:
        at = datetime(2026, 9, 18)
        return PendingGrant.from_row(
            {
                "namespace": namespace,
                "kind": "memory",
                "subject": "carol",
                "role": "writer",
                "status": "pending",
                "pending_role": None,
                "pending_since": at,
                "granted_at": at,
                "has_admin": True,
            }
        )

    read: list[list[str] | None] = []

    async def _pending(
        org: str,
        subjects: list[str],
        *,
        claim: Any,
        within: list[str] | None = None,
        after: Any = None,
        limit: int = 500,
    ) -> tuple[list[PendingGrant], None]:
        read.append(within)
        held = ("support", "wiki", "billing")
        return [_request(ns) for ns in held if within is None or ns in within], None

    _as_bot(monkeypatch, {"support": "admin", "wiki": "viewer"})
    monkeypatch.setattr(grants_repo, "pending_to_decide", _pending)
    out = await grants.handle_grants_pending_for_me(GrantsPendingForMeInput(org="acme"))
    assert [r.namespace for r in out.rows] == ["support"]
    assert read == [["support"]]
    _as_bot(monkeypatch, {"wiki": "viewer"})
    out = await grants.handle_grants_pending_for_me(GrantsPendingForMeInput(org="acme"))
    assert out.rows == [] and read == [["support"]]


def _directory_row(namespace: str, visibility: str, join_policy: str) -> dict[str, Any]:
    return {
        "namespace": namespace,
        "description": "",
        "kind": "memory",
        "owner_email": "",
        "member_count": 2,
        "requires_approval": False,
        "created_at": datetime(2026, 9, 18),
        "visibility": visibility,
        "join_policy": join_policy,
    }


async def test_the_directory_tells_no_standing_outside_the_consent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ada is a member of the closed `billing` and asked to join the public `wiki`, both
    outside the consent: the directory the bot browses, closed rows included, leaves
    `billing` out and shows `wiki` as to a stranger, and `support` as Ada's."""
    import server.identity.app.namespace as registry
    from server.auth.directory import directory
    from server.identity.api.models import NamespaceBrowseInput
    from server.identity.store import namespace_guides

    rows = [
        _directory_row("support", "public", "open"),
        _directory_row("billing", "private", "closed"),
        _directory_row("wiki", "public", "approval"),
    ]

    async def _standing(org: str, subject: str) -> dict[str, tuple[str, str]]:
        held = {"support": ("member", "viewer"), "billing": ("member", "admin")}
        return held | {"wiki": ("pending", "")}

    async def _browse(f: Any) -> list[dict[str, Any]]:
        shown = f.closed_shown
        return [
            r
            for r in rows
            if r["join_policy"] != "closed" or shown is None or r["namespace"] in shown
        ]

    async def _nothing(*_a: Any) -> dict[str, Any]:
        return {}

    _as_bot(monkeypatch, {"support": "viewer"})
    monkeypatch.setattr(registry, "_my_standing", _standing)
    monkeypatch.setattr(registry, "_clickhouse_browse", _browse)
    monkeypatch.setattr(registry, "_restricted_names", _nothing)
    monkeypatch.setattr(namespace_guides, "summaries", _nothing)
    monkeypatch.setattr(directory(), "restricted_code_namespaces", lambda org: set())
    out = await registry.handle_namespace_browse(
        NamespaceBrowseInput(org="acme", include_closed=True)
    )
    assert {r.namespace: (r.my_status, r.my_role) for r in out.rows} == {
        "support": ("member", "viewer"),
        "wiki": ("none", ""),
    }


async def test_the_repository_listing_tells_no_standing_outside_the_consent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ada is a member of the closed repository `code-billing` and asked to join
    `code-ops`, both outside the consent: the listing the bot reads hides `code-billing`
    and lists `code-ops` request-only as to a stranger, with no standing or role of hers."""
    import server.code.domain.index.repos as index_repos
    import server.core.ch as ch
    from server.code.app import repos
    from server.identity.app import namespace_classification
    from tests.unit.code_fixtures import repo_config

    policies = {"code-support": "open", "code-billing": "closed", "code-ops": "approval"}
    held = {
        "code-support": ("active", "viewer"),
        "code-billing": ("active", "admin"),
        "code-ops": ("pending", "writer"),
    }
    entries = {ns: repo_config(org="acme", namespace=ns, repo=f"acme/{ns}") for ns in policies}

    async def _policies(_ch: Any, keys: Any) -> list[dict[str, Any]]:
        return [
            {
                "org": "acme",
                "namespace": ns,
                "visibility": "private",
                "requires_approval": 0,
                "kind": "code",
                "join_policy": policy,
                "classification": "standard",
            }
            for ns, policy in policies.items()
        ]

    async def _maintained(_ch: Any, keys: Any) -> set[tuple[str, str]]:
        return set(keys)

    async def _grants(_ch: Any, subs: Any, keys: Any) -> list[dict[str, Any]]:
        return [
            {"org": "acme", "namespace": ns, "status": status, "role": role, "spelling": "ada"}
            for ns, (status, role) in held.items()
        ]

    async def _refused(*_a: Any, **_k: Any) -> None:
        raise PermissionError("no grant")

    auth = _as_bot(monkeypatch, {"code-support": "viewer"})
    monkeypatch.setattr(ch, "get_client", lambda: object())
    monkeypatch.setattr(index_repos, "configured_repos", lambda: list(entries.values()))
    monkeypatch.setattr(namespace_classification, "is_restricted_cached", lambda o, n: False)
    monkeypatch.setattr(repos, "_policy_rows", _policies)
    monkeypatch.setattr(repos, "_maintained_entries", _maintained)
    monkeypatch.setattr(repos, "_keyed_grants", _grants)
    state = await repos._repo_directory_state(auth)
    support = ("acme", "code-support")
    assert state.standing == state.own_standing == {support: "member"}
    assert state.roles == state.own_roles == {support: "viewer"}
    monkeypatch.setattr(authz, "check_authorized", _refused)
    assert await repos._listing_gate(auth, entries["code-billing"], state) is None
    assert await repos._listing_gate(auth, entries["code-ops"], state) is False
    assert repos._my_status(auth, state, ("acme", "code-ops")) == "none"
