"""The platform-admin API for accounts and bots: each route runs the shared
action the host CLI runs, with the admin as its actor, and only a platform
admin reaches it, but for the bots listing, which an org admin reads for its own org,
each per-namespace field cut to the reader's org-wide view."""

from __future__ import annotations

from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from server.auth import machines, org_view
from server.auth.jwt import mint_token
from server.core import instances, request_work
from server.core.errors import BackendUnavailableError
from server.identity.app import account_admin, admin_account_routes, bot_view
from server.identity.store import bot_use
from server.operations.base import Role


@pytest.fixture
def calls(monkeypatch) -> list[tuple[str, Any]]:
    seen: list[tuple[str, Any]] = []

    async def adopt_plan(
        domain: str, org: str = "", skip: Any = (), *, admit: Any = None
    ) -> list[dict[str, Any]]:
        seen.append(("plan", (domain, list(skip))))
        if "typo@acme.io" in skip:
            raise ValueError("no unlinked account at acme.io has email typo@acme.io")
        return [{"email": "lee@acme.io", "org": "acme", "skip": ""}]

    async def adopt(plan: list[dict[str, Any]], *, by: str, keep_tokens: bool) -> int:
        seen.append(("adopt", by))
        return len(plan)

    async def unlink(
        email: str, org: str = "", *, by: str, admit: Any = None
    ) -> list[tuple[str, str]]:
        seen.append(("unlink", email))
        return [("acme", "lee")]

    async def password_link(
        email: str, org: str = "", *, by: str, admit: Any = None
    ) -> tuple[str, list[str]]:
        if email == "nobody@acme.io":
            raise ValueError("nobody@acme.io has no SSO account")
        return "the-code", ["u-lee-1"]

    async def create_bot(
        bot: machines.Machine,
        *,
        by: str,
        replace: bool,
        admitted: Any = None,
        may_name: Any = None,
        clear_flags: bool = False,
    ) -> None:
        seen.append(("create", bot["name"]))

    async def disable_bot(name: str, *, by: str, admit: Any = None) -> bool:
        seen.append(("disable", name))
        return True

    async def listed() -> list[dict[str, Any]]:
        return [
            {
                "name": "triage",
                "org": "acme",
                "active": 1,
                "ns_roles": [("triage", "writer")],
                "has_key": 1,
                "issuer": "",
                "audience": "",
                "claims": {},
                "agent_claim": "",
                "jwks_uri": "",
                "max_token_s": 3600,
                "max_agents": 1000,
                "max_access_token_s": 86400,
                "platform_admin": 0,
                "updated_by": "cli:root",
            }
        ]

    async def link_account(
        email: str, org: str, namespace: str, *, by: str, admit: Any = None
    ) -> tuple[str, list[str], bool]:
        seen.append(("link", (email, org, namespace)))
        if email == "taken@acme.io":
            raise ValueError("taken@acme.io is already acme/lee's; release that one first")
        return "lee@home.example", ["secret"], True

    for name, fake in [
        ("link_account", link_account),
        ("adopt_plan", adopt_plan),
        ("adopt", adopt),
        ("unlink", unlink),
        ("password_link", password_link),
        ("create_bot", create_bot),
        ("disable_bot", disable_bot),
    ]:
        monkeypatch.setattr(account_admin, name, fake)

    async def no_bot(name: str, *, active_only: bool = True) -> None:
        return None  # nothing saved under the name: `bots.create` moves no bot

    async def view_for(info: Any, org: str) -> None:
        return None  # nothing cut: these cases are about the routes' actions

    async def use_in_view(org: str, bots: Any, **_: Any) -> dict[str, Any]:
        return {}

    monkeypatch.setattr(machines, "listed", listed)
    monkeypatch.setattr(machines, "get", no_bot)
    monkeypatch.setattr(bot_view, "view_for", view_for)
    monkeypatch.setattr(bot_use, "use_in_view", use_in_view)
    from server.insights.app import admin_routes

    monkeypatch.setattr(type(admin_routes.settings), "auth_actually_required", lambda self: False)
    monkeypatch.setattr(admin_account_routes.oauth.settings, "oauth_issuer", "https://loom.example")
    return seen


def _client() -> TestClient:
    app = FastAPI()
    app.include_router(admin_account_routes.router)
    app.include_router(admin_account_routes.org_router)
    return TestClient(app)


def test_every_route_runs_the_shared_action(calls) -> None:
    c = _client()
    adopted = c.post("/v1/admin/sso.adopt", json={"domain": "acme.io", "apply": True}).json()
    assert adopted["linked"] == 1 and adopted["revokes_tokens"] is True
    assert c.post("/v1/admin/sso.unlink", json={"email": "lee@acme.io"}).json() == {
        "unlinked": [{"org": "acme", "namespace": "lee"}]
    }
    link = c.post("/v1/admin/sso.password_link", json={"email": "lee@acme.io"}).json()
    assert link["url"] == "https://loom.example/oauth/set-password?code=the-code"
    assert (
        c.post("/v1/admin/sso.password_link", json={"email": "nobody@acme.io"}).status_code == 422
    )
    made = c.post(
        "/v1/admin/bots.create",
        json={
            "name": "triage",
            "org": "acme",
            "namespace_roles": ["triage=writer"],
            "generate_key": True,
        },
    ).json()
    assert made["subject"] == "sa:triage" and "PRIVATE KEY" in made["private_key_pem"]
    assert c.post("/v1/admin/bots.list").json()["bots"][0]["namespace_roles"] == ["triage=writer"]
    assert c.post("/v1/admin/bots.disable", json={"name": "triage"}).json() == {"disabled": True}
    assert [name for name, _ in calls] == ["plan", "adopt", "unlink", "create", "disable"]


def test_a_public_client_is_answered_by_the_client_id_it_presents(calls) -> None:
    """Fails when `bots.create` answers a public client's bot name as its `client_id`: the
    client presents its URL, so an operator who copied the name would configure another."""
    url = "https://notes.example.com/oauth/client.json"
    body = {"name": "notes", "org": "acme", "namespace_roles": ["notes=writer"]}
    made = (
        _client()
        .post("/v1/admin/bots.create", json={**body, "public_client": True, "client_id_url": url})
        .json()
    )
    assert made["client_id"] == url and "private_key_pem" not in made
    assert calls == [("create", "notes")]


def test_a_bots_flags_are_registered_and_answered_as_the_listing_shows_them(
    calls, monkeypatch
) -> None:
    """Fails when `bots.create` drops a flag, answers it in another shape or wording than
    `bots.list` and `loom bot list`, or loses `clear_flags` on the way to the save."""
    from server.auth import bot_flags

    saved: list[tuple[machines.Machine, bool]] = []

    async def create_bot(bot: machines.Machine, *, clear_flags: bool, **_: Any) -> None:
        saved.append((bot, clear_flags))

    monkeypatch.setattr(account_admin, "create_bot", create_bot)
    c = _client()
    body = {"name": "granter", "org": "acme", "namespace_roles": ["a=admin"], "generate_key": True}
    made = c.post(
        "/v1/admin/bots.create",
        json={**body, "grants_only": True, "grants_only_max_role": "writer", "clear_flags": True},
    ).json()
    [(bot, cleared)] = saved
    flags = bot_flags.from_row(bot)
    assert flags == bot_flags.BotFlags(grants_only=True, grants_only_max_role=Role.WRITER)
    assert cleared is True
    assert made["label"] == "grants only (max writer)" == bot_flags.label(flags)
    assert made["flags"] == bot_flags.flags_out(flags, row=True)
    strict = c.post("/v1/admin/bots.create", json={**body, "acting_for": "strict"}).json()
    assert strict["label"] == "strict acting-for" and saved[-1][1] is False
    aud = c.post("/v1/admin/bots.create", json={**body, "require_audience": True}).json()
    assert aud["label"] == "requires an audience" and aud["flags"]["require_audience"] is True
    for wrong in (
        {"read_only": True, "grants_only": True},
        {"grants_only_max_role": "writer"},
        {"grants_only": True, "grants_only_max_role": "admin"},
        {"acting_for": "always"},
        {"require_audience": True, "platform_admin": True},
    ):
        assert c.post("/v1/admin/bots.create", json={**body, **wrong}).status_code == 422
    assert len(saved) == 3


def test_a_bot_dry_run_answers_what_its_labels_read_as_and_saves_nothing(
    calls, monkeypatch
) -> None:
    """Fails when `bots.create` with `dry_run` saves a bot, checks the fields a save
    needs, or answers its labels other than as the dry run counts them in the caller's
    view."""
    from server.auth.context import collections_where
    from server.auth.org_view import OrgWideView
    from server.knowledge.app import source_reads_as

    asked: list[tuple[str, list[str], dict[str, Any]]] = []
    rows = [{"label": "support-desk", "sources": []}]

    async def view_for(info: Any, org: str) -> OrgWideView:
        return OrgWideView(hidden=frozenset({"vault"}), readable=frozenset())

    async def preview(org: str, labels: list[str], **cut: Any) -> tuple[list[Any], bool]:
        asked.append((org, list(labels), cut))
        return rows, False

    monkeypatch.setattr(bot_view, "view_for", view_for)
    monkeypatch.setattr(source_reads_as, "preview", preview)
    c = _client()
    # No key, trust or role: a dry run saves nothing, so needs none of them.
    body = {
        "name": "desk",
        "org": "acme",
        "namespace_roles": [],
        "reads_as": ["support-desk"],
        "dry_run": True,
    }
    out = c.post("/v1/admin/bots.create", json=body).json()
    assert out == {
        "client_id": "desk",
        "dry_run": True,
        "reads_as": rows,
        "reads_as_complete": False,
    }
    scope, scope_params = collections_where([])
    cut = {"hidden": ["vault"], "scope": scope, "scope_params": scope_params}
    assert asked == [("acme", ["support-desk"], cut)]
    r = c.post("/v1/admin/bots.create", json={**body, "reads_as": ["Support"]})
    assert r.status_code == 422 and len(asked) == 1
    assert not calls


def test_a_dry_run_adopt_writes_nothing(calls) -> None:
    body = {"domain": "acme.io", "skip": ["ci-bot@acme.io"]}
    out = _client().post("/v1/admin/sso.adopt", json=body).json()
    assert out["applied"] is False and out["linked"] == 0
    assert calls == [("plan", ("acme.io", ["ci-bot@acme.io"]))]


def test_a_bot_without_a_key_or_trust_is_refused(calls) -> None:
    r = _client().post(
        "/v1/admin/bots.create", json={"name": "x", "org": "acme", "namespace_roles": ["a=writer"]}
    )
    assert r.status_code == 422 and not calls


def test_only_a_platform_admin_reaches_them(calls, monkeypatch) -> None:
    from server.insights.app import admin_routes

    monkeypatch.setattr(type(admin_routes.settings), "auth_actually_required", lambda self: True)
    writer = mint_token(subject="lee", org="acme", namespaces=["lee"], roles=["writer"])
    admin = mint_token(subject="ops", org="acme", namespaces=["*"], roles=["platform_admin"])
    c = _client()
    for token, status in [(writer, 403), (admin, 200)]:
        r = c.post("/v1/admin/bots.list", headers={"Authorization": f"Bearer {token}"})
        assert r.status_code == status
    r = c.post(
        "/v1/admin/bots.disable",
        json={"name": "triage"},
        headers={"Authorization": f"Bearer {admin}"},
    )
    assert r.status_code == 200 and calls[-1] == ("disable", "triage")


def test_a_bots_longest_token_reaches_it_and_its_listing(calls, monkeypatch) -> None:
    saved: list[machines.Machine] = []

    async def create_bot(
        bot: machines.Machine,
        *,
        by: str,
        replace: bool,
        admitted: Any = None,
        may_name: Any = None,
        clear_flags: bool = False,
    ) -> None:
        saved.append(bot)

    monkeypatch.setattr(account_admin, "create_bot", create_bot)
    c = _client()
    body = {"name": "fleet", "org": "acme", "namespace_roles": ["a=writer"], "generate_key": True}
    assert c.post("/v1/admin/bots.create", json=body).status_code == 200
    assert (
        c.post("/v1/admin/bots.create", json={**body, "max_access_token_s": 86400}).status_code
        == 200
    )
    assert [b["max_access_token_s"] for b in saved] == [3600, 86400]
    for wrong in (59, 86401):
        r = c.post("/v1/admin/bots.create", json={**body, "max_access_token_s": wrong})
        assert r.status_code == 422 and "max_access_token_s" in r.text
    assert len(saved) == 2
    listed = c.post("/v1/admin/bots.list").json()["bots"][0]
    assert listed["max_access_token_s"] == 86400


def test_generating_a_key_and_giving_one_is_refused(calls) -> None:
    r = _client().post(
        "/v1/admin/bots.create",
        json={
            "name": "x",
            "org": "acme",
            "namespace_roles": ["a=writer"],
            "generate_key": True,
            "public_key_pem": "-----BEGIN PUBLIC KEY-----",
        },
    )
    assert r.status_code == 422 and not calls


def test_a_late_failure_still_hands_back_the_generated_key(calls, monkeypatch) -> None:
    async def half_done(
        bot: Any, *, by: str, replace: bool, admitted: Any = None, **_: Any
    ) -> None:
        raise account_admin.SaveUnfinished(
            "t", RuntimeError("Keeper away after the save"), tokens_left=False
        )

    monkeypatch.setattr(account_admin, "create_bot", half_done)
    r = _client().post(
        "/v1/admin/bots.create",
        json={"name": "t", "org": "acme", "namespace_roles": ["t=writer"], "generate_key": True},
    )
    assert r.status_code == 200 and "PRIVATE KEY" in r.json()["private_key_pem"]
    warning = r.json()["warning"]
    assert "may be saved" in warning and "send this again with replace" in warning
    assert "old tokens" not in warning  # a new bot had none


def test_a_replace_whose_cutoff_waits_on_another_revocation_hands_back_its_key(
    monkeypatch,
) -> None:
    """The cutoff a replace takes after its save can find another revocation of the bot's
    subject running (`GRANT_BUSY`). The bot stands on the generated key by then, so the key
    comes back with the warning to send the request again, never lost to a 503."""
    from unittest.mock import AsyncMock

    from server.auth import revocation
    from server.core.errors import GrantBusyError
    from server.identity.store import namespaces
    from server.insights.app import admin_routes

    bots: dict[str, Any] = {
        "triage": {"name": "triage", "org": "acme", "ns_roles": [("triage", "writer")]}
    }

    async def get(name: str, *, active_only: bool = True) -> Any:
        return bots.get(name)

    async def save(
        m: machines.Machine, *, by: str, active: bool = True, replaces: str | None = None
    ) -> None:
        bots[m["name"]] = dict(m)

    async def busy(subject: str, **kw: Any) -> None:
        raise GrantBusyError("another revocation of this subject is running; retry shortly")

    monkeypatch.setattr(machines, "get", get)
    monkeypatch.setattr(machines, "save", save)
    monkeypatch.setattr(namespaces, "is_active", AsyncMock(return_value=True))
    monkeypatch.setattr(revocation, "revoked_outright", AsyncMock(return_value=False))
    monkeypatch.setattr(revocation, "cut_off", busy)
    monkeypatch.setattr(account_admin.audit, "emit", AsyncMock(return_value=""))
    monkeypatch.setattr(type(admin_routes.settings), "auth_actually_required", lambda self: False)
    body = {
        "name": "triage",
        "org": "acme",
        "namespace_roles": ["triage=viewer"],
        "generate_key": True,
        "replace": True,
    }
    r = _client().post("/v1/admin/bots.create", json=body)
    assert r.status_code == 200, r.text
    assert "PRIVATE KEY" in r.json()["private_key_pem"]
    assert "its old tokens not yet cut off" in r.json()["warning"]
    assert "send this again with replace" in r.json()["warning"]
    assert bots["triage"]["ns_roles"] == [("triage", "viewer")] and bots["triage"]["public_keys"]


def test_a_malformed_bot_is_refused_before_the_bot_of_its_name_is_read(calls, monkeypatch) -> None:
    """What a body may hold is public: a malformed one answers 422 before Loom reads which
    org holds a bot of that name, or checks the admin there."""

    async def get(name: str, **kw: Any) -> Any:
        raise AssertionError("the bot of the name was read")

    monkeypatch.setattr(machines, "get", get)
    body = {"name": "triage", "org": "acme", "namespace_roles": ["*=writer"], "generate_key": True}
    r = _client().post("/v1/admin/bots.create", json=body)
    assert r.status_code == 422 and not calls


@pytest.mark.parametrize("replace", [False, True])
@pytest.mark.parametrize("tokens_left", [False, True])
def test_a_failure_with_no_key_to_hand_back_says_to_send_it_with_replace(
    calls, monkeypatch, tokens_left: bool, replace: bool
) -> None:
    """With no key to hand back, a bot that may be saved is a 503 whose outcome is unknown,
    and it names the retry that finishes it. Sent again as it was, a create without
    `replace` that did save would find its own bot and answer 422, so only a replace is
    retryable as it was sent; neither names a wait. The failure itself is the operator's,
    in the log."""
    from server.core.errors import register_exception_handler

    async def down(bot: Any, *, by: str, replace: bool, admitted: Any = None, **_: Any) -> None:
        raise account_admin.SaveUnfinished(
            "t", RuntimeError("ClickHouse at ch-7.internal away"), tokens_left=tokens_left
        )

    monkeypatch.setattr(account_admin, "create_bot", down)
    pem = machines.generate_key()[1].decode()
    app = FastAPI()
    app.include_router(admin_account_routes.router)
    register_exception_handler(app)
    r = TestClient(app).post(
        "/v1/admin/bots.create",
        json={
            "name": "t",
            "org": "acme",
            "namespace_roles": ["t=writer"],
            "public_key_pem": pem,
            "replace": replace,
        },
    )
    assert r.status_code == 503, r.text
    detail = r.json()["detail"]
    assert detail["code"] == "BACKEND_UNAVAILABLE" and detail["outcome_unknown"] is True
    assert detail["retryable"] is replace and "retry_after_s" not in detail
    assert "retry-after" not in r.headers
    assert "may be saved" in detail["message"] and "send it again with replace" in detail["message"]
    assert ("old tokens" in detail["message"]) is tokens_left
    assert "ch-7.internal" not in r.text


def test_a_password_link_is_absolute_without_an_issuer_set(calls, monkeypatch) -> None:
    monkeypatch.setattr(admin_account_routes.oauth.settings, "oauth_issuer", "")
    monkeypatch.setattr(admin_account_routes.oauth.settings, "public_base_url", "")
    link = _client().post("/v1/admin/sso.password_link", json={"email": "lee@acme.io"}).json()
    assert link["url"] == "http://testserver/oauth/set-password?code=the-code"


def test_a_bot_moved_to_another_org_during_its_disable_answers_a_retry(monkeypatch) -> None:
    """A replace that moves the bot to another org after its org was admitted is a race the
    client retries: 503 GRANT_BUSY with its wait, not a 422 that says the input is wrong."""
    from unittest.mock import AsyncMock

    from server.auth import tenancy
    from server.core.errors import register_exception_handler
    from server.insights.app import admin_routes

    bot = {"name": "triage", "org": "acme", "active": 1}

    async def get(name: str, *, active_only: bool = True) -> dict[str, Any]:
        return dict(bot)

    async def admitted(org: str, auth: Any) -> None:
        bot["org"] = "beta"  # a replace saves it in another org before the bot's lock

    saved = AsyncMock()
    monkeypatch.setattr(machines, "get", get)
    monkeypatch.setattr(machines, "save", saved)
    monkeypatch.setattr(tenancy, "acted_for_and_held", admitted)
    monkeypatch.setattr(type(admin_routes.settings), "auth_actually_required", lambda self: False)
    app = FastAPI()
    app.include_router(admin_account_routes.router)
    register_exception_handler(app)
    r = TestClient(app).post("/v1/admin/bots.disable", json={"name": "triage"})
    assert r.status_code == 503, r.text
    assert r.json()["detail"]["code"] == "GRANT_BUSY"
    assert r.headers["retry-after"] == "1"
    assert saved.await_count == 0


def test_a_create_that_failed_before_its_save_hands_out_no_key(calls, monkeypatch) -> None:
    """Only an unfinished save keeps the key: anything else `create_bot` raises came before
    the bot was saved (its claim not had, a read that failed), so the key is worth nothing."""
    from server.auth.grant_claims import NotClaimed
    from server.core.errors import BackendUnavailableError, GrantBusyError

    for refusal in (
        GrantBusyError("another change to the bot t is running"),
        NotClaimed("x"),
        BackendUnavailableError("ClickHouse away"),
    ):

        async def not_had(
            bot: Any,
            *,
            by: str,
            replace: bool,
            admitted: Any = None,
            may_name: Any = None,
            clear_flags: bool = False,
            refusal: Exception = refusal,
        ) -> None:
            raise refusal

        monkeypatch.setattr(account_admin, "create_bot", not_had)
        with pytest.raises(type(refusal)):
            _client().post(
                "/v1/admin/bots.create",
                json={
                    "name": "t",
                    "org": "acme",
                    "namespace_roles": ["t=writer"],
                    "generate_key": True,
                },
            )


@pytest.mark.parametrize(
    "body",
    [
        {"domain": "acme.io", "skip": ["typo@acme.io"], "apply": True},  # matches nothing
        {"domain": "acme.io", "skips": ["ci-bot@acme.io"], "apply": True},  # a misspelled field
    ],
)
def test_an_adoption_whose_skip_cannot_hold_applies_nothing(calls, body: dict[str, Any]) -> None:
    r = _client().post("/v1/admin/sso.adopt", json=body)
    assert r.status_code == 422
    assert "adopt" not in [name for name, _ in calls]


def test_an_unlink_with_a_misspelled_org_is_refused(calls) -> None:
    # Dropped, `orgs` would leave org empty and unlink the email in every org.
    r = _client().post("/v1/admin/sso.unlink", json={"email": "lee@acme.io", "orgs": "acme"})
    assert r.status_code == 422
    assert calls == []


def test_a_link_points_one_account_at_the_providers_address(calls) -> None:
    c = _client()
    body = {"email": "lee@acme.io", "org": "acme", "namespace": "lee"}
    out = c.post("/v1/admin/sso.link", json=body).json()
    assert out == {
        "linked": {"org": "acme", "namespace": "lee"},
        "was": "lee@home.example",
        "carried_revoked": ["secret"],
        "elsewhere": True,
    }
    refused = c.post("/v1/admin/sso.link", json={**body, "email": "taken@acme.io"})
    assert refused.status_code == 422 and "release that one first" in refused.text


def test_a_link_stores_no_address_that_spells_a_subject_key(monkeypatch) -> None:
    """`sso.link` answers 422 for an address that spells an end user's revocation key
    and stores, links, indexes and audits nothing, over the real `link_account`."""
    from contextlib import asynccontextmanager
    from datetime import datetime

    from server.auth import identity_index
    from server.core import leases
    from server.identity.store import namespaces
    from server.insights.app import admin_routes

    wrote: list[tuple[str, str]] = []
    row = {"org": "acme", "namespace": "lee", "owner_email": "lee", "contact_email": ""}
    row |= {"active": True, "password_hash": "h", "updated_at": datetime(2026, 1, 1)}

    class _CH:
        async def query_one(self, *_a: Any, **_k: Any) -> None:
            return None  # no other account names the address

        async def query_all(self, *_a: Any, **_k: Any) -> list[dict[str, Any]]:
            return []  # no grant under the account's old address

        async def insert(self, table: str, rows: list[dict[str, Any]], *_a: Any) -> None:
            wrote.extend((table, r["contact_email"]) for r in rows)

    @asynccontextmanager
    async def held(*_a: Any, **_k: Any):
        yield True

    async def fetch_row(org: str, namespace: str) -> dict[str, Any]:
        return row

    async def linked(email: str) -> list[tuple[str, str]]:
        return []

    async def link(email: str, accounts: Any, by: str) -> None:
        wrote.append(("link", email))

    async def account_added(email: str, org: str, **_k: Any) -> None:
        wrote.append(("index", email))

    async def emit(event_type: str, **kw: Any) -> str:
        wrote.append((event_type, kw["subject"]["email"]))
        return ""

    monkeypatch.setattr(type(admin_routes.settings), "auth_actually_required", lambda self: False)
    monkeypatch.setattr(account_admin.settings, "oauth_login_provider", "oidc")
    monkeypatch.setattr(account_admin, "account_change", held)
    monkeypatch.setattr(leases, "holding", held)
    monkeypatch.setattr(namespaces, "fetch_row", fetch_row)
    monkeypatch.setattr("server.core.ch.get_client", lambda: _CH())
    monkeypatch.setattr(account_admin.sso_links, "linked", linked)
    monkeypatch.setattr(account_admin.sso_links, "link", link)
    monkeypatch.setattr(identity_index, "account_added", account_added)
    monkeypatch.setattr(account_admin.audit, "emit", emit)
    c = _client()
    body = {"email": "lee@acme.io", "org": "acme", "namespace": "lee"}
    # A plain address lands first: each recorder below sees a write when one is made.
    assert c.post("/v1/admin/sso.link", json=body).status_code == 200
    landed = [
        ("index", "lee@acme.io"),
        ("loom.namespaces", "lee@acme.io"),
        ("link", "lee@acme.io"),
        ("auth.sso_linked", "lee@acme.io"),
    ]
    assert sorted(wrote) == sorted(landed)
    for address in ("acme/user:u-1@acme.example", " Acme/User:u-1@acme.example "):
        refused = c.post("/v1/admin/sso.link", json={**body, "email": address})
        assert refused.status_code == 422, refused.text
        assert refused.json()["detail"] == {
            "code": "VALIDATION_FAILED",
            "message": "'acme/user:u-1@acme.example' is not an email address",
        }
    assert sorted(wrote) == sorted(landed)


# The calls that change how an account signs in: the link points the admin
# account `ops` at an address someone else holds at the provider.
_REBINDS = [
    ("/v1/admin/sso.link", {"email": "attacker@idp.example", "org": "acme", "namespace": "ops"}),
    ("/v1/admin/sso.password_link", {"email": "ops@acme.io"}),
    ("/v1/admin/sso.unlink", {"email": "ops@acme.io"}),
    ("/v1/admin/sso.adopt", {"domain": "acme.io", "apply": True}),
]


@pytest.mark.parametrize(
    ("subject", "service_account", "session", "status", "admin"),
    [
        ("sa:cp", True, {}, 403, True),  # a platform-admin bot's own token
        # A third-party client's session counts the role as writer: no admin route admits it.
        ("ops", False, {"session_id": "s-1", "first_party": False}, 403, False),
        ("ops", False, {"session_id": "s-1", "first_party": True}, 200, True),  # `loom login`
    ],
)
def test_only_a_person_rebinds_how_an_account_signs_in(
    calls, monkeypatch, subject: str, service_account: bool, session: Any, status: int, admin: bool
) -> None:
    """A token refused a lasting platform-admin bot must not link an admin's account
    to an address it holds either: signed in there as the admin, it would register one.
    `admin`: whether the admin gate passes the token at all."""
    from server.insights.app import admin_routes

    async def directory_orgs(**_: Any) -> list[str]:
        # Each is asked before an adoption that cuts tokens off is applied, and before a
        # platform-admin bot is registered.
        return ["acme"]

    monkeypatch.setattr(type(admin_routes.settings), "auth_actually_required", lambda self: True)
    monkeypatch.setattr(admin_routes.admin_repo, "directory_orgs", directory_orgs)
    token = mint_token(
        subject, "acme", ["*"], ["platform_admin"], is_service_account=service_account, **session
    )
    c, auth = _client(), {"Authorization": f"Bearer {token}"}
    bot = {"name": "cp", "org": "acme", "namespace_roles": [], "generate_key": True}
    for path, body in [*_REBINDS, ("/v1/admin/bots.create", {**bot, "platform_admin": True})]:
        r = c.post(path, json=body, headers=auth)
        assert r.status_code == status, r.text
        if status == 403:  # the same refusal as the bot's
            assert r.json()["detail"]["code"] == "AUTH_INSUFFICIENT"
    # Refused, nothing is linked, so the provider's address signs in as no one.
    expected = ["link", "unlink", "plan", "adopt", "create"] if status == 200 else []
    assert [name for name, _ in calls] == expected
    # Where the gate passes the token, a dry-run adoption, which writes nothing, answers.
    dry = c.post("/v1/admin/sso.adopt", json={"domain": "acme.io"}, headers=auth)
    assert dry.status_code == (200 if admin else 403), dry.text
    assert dry.json().get("applied") is (False if admin else None)


# ---- bots.list for org and platform admins ------------------------------------------

# Bots in o1 and o2. `r` is a restricted namespace of each org that no reader here holds a
# direct grant on, so every reader's view hides it.
_BOT_FLAGS = {
    "b1": {},
    "granter": {"grants_only": 1, "grants_only_max_role": "viewer"},
    "aud": {"require_audience": 1, "audience_groups": ["group:eng"]},
}
_LISTING = (
    ("aud", "o1", [("n", "viewer")]),
    ("b1", "o1", [("r", "viewer"), ("n", "viewer")]),
    ("granter", "o1", [("n", "admin")]),
    ("b2", "o2", [("r", "writer")]),
)


def _registered_bot(name: str, org: str, ns_roles: list[tuple[str, str]]) -> dict[str, Any]:
    return {
        "name": name,
        "org": org,
        "active": 1,
        "ns_roles": ns_roles,
        "has_key": 1,
        "issuer": "",
        "audience": "",
        "claims": {},
        "agent_claim": "",
        "jwks_uri": "",
        "max_token_s": 3600,
        "max_agents": 1000,
        "max_access_token_s": 3600,
        "platform_admin": 0,
        "updated_by": "cli:root",
        **_BOT_FLAGS.get(name, {}),
    }


@pytest.fixture
def listing(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Auth on, the `_LISTING` registry and every reader's view hiding `r`. `state` holds
    the orgs the acted-for decision is asked in (`asked`) and refuses (`refused`), and
    each use read (`use`: org, bots, hidden, readable collections)."""
    from server.auth import scim
    from server.auth.org_view import OrgWideView
    from server.insights.app import admin_routes

    state: dict[str, Any] = {"asked": [], "refused": set(), "use": [], "fleet": False}

    async def listed() -> list[dict[str, Any]]:
        return [_registered_bot(*bot) for bot in _LISTING]

    async def refuses(auth: Any, *, org: str | None = None) -> bool:
        state["asked"].append(org)
        return org in state["refused"]

    async def org_wide_view(auth: Any, org: str, **_: Any) -> OrgWideView:
        return OrgWideView(hidden=frozenset({"r"}), readable=frozenset())

    async def use_in_view(org: str, bots: Any, **cut: Any) -> dict[str, Any]:
        state["use"].append(
            (org, list(bots), cut["hidden"], cut["scope_params"].get("col_readable"))
        )
        return {bots[0]: {"requests": 2, "cost_usd": 0.5}}

    async def fleet_at_cached(migration: int) -> bool:
        return state["fleet"]

    monkeypatch.setattr(type(admin_routes.settings), "auth_actually_required", lambda self: True)
    monkeypatch.setattr(machines, "listed", listed)
    monkeypatch.setattr(instances, "fleet_at_cached", fleet_at_cached)
    monkeypatch.setattr(scim, "refuses_auth", refuses)
    monkeypatch.setattr(org_view, "org_wide_view", org_wide_view)
    monkeypatch.setattr(bot_use, "use_in_view", use_in_view)
    return state


def _list_bots(role: str, org: str = "o1", body: Any = None, **claims: Any) -> Any:
    from server.core.errors import register_exception_handler

    token = mint_token(subject="lee@example.com", org=org, namespaces=["*"], roles=[role], **claims)
    app = FastAPI()
    app.include_router(admin_account_routes.org_router)
    register_exception_handler(app)
    return TestClient(app).post(
        "/v1/admin/bots.list", json=body, headers={"Authorization": f"Bearer {token}"}
    )


def _bots(answer: Any) -> dict[str, dict[str, Any]]:
    assert answer.status_code == 200, answer.text
    return {b["name"]: b for b in answer.json()["bots"]}


def test_an_org_admin_lists_only_its_own_orgs_bots(listing) -> None:
    assert sorted(_bots(_list_bots("org_admin"))) == ["aud", "b1", "granter"]
    # Its own org alone is asked: no other org's decision can refuse, or fail, its read.
    assert set(listing["asked"]) <= {None, "o1"}
    assert [org for org, *_ in listing["use"]] == ["o1"]


def test_an_org_admin_naming_another_org_is_refused(listing) -> None:
    answer = _list_bots("org_admin", body={"org": "o2"})
    assert answer.status_code == 403, answer.text
    assert answer.json()["detail"]["code"] == "AUTH_INSUFFICIENT"
    assert listing["use"] == []


def test_a_platform_admin_lists_every_org_or_the_one_it_names(listing) -> None:
    assert sorted(_bots(_list_bots("platform_admin"))) == ["aud", "b1", "b2", "granter"]
    assert sorted(_bots(_list_bots("platform_admin", body={"org": "o2"}))) == ["b2"]


@pytest.mark.parametrize(
    ("role", "claims"),
    [
        ("viewer", {}),
        ("admin", {}),
        ("org_admin", {"ns_roles": {"n": "admin"}}),
    ],
)
def test_a_viewer_a_namespace_admin_and_a_scoped_token_are_refused(
    listing, role: str, claims: dict[str, Any]
) -> None:
    answer = _list_bots(role, **claims)
    assert answer.status_code == 403, answer.text
    assert answer.json()["detail"]["code"] == "AUTH_INSUFFICIENT"
    assert listing["use"] == []


def test_an_org_admin_refused_in_its_own_org_is_refused(listing) -> None:
    listing["refused"].add("o1")
    answer = _list_bots("org_admin")
    assert answer.status_code == 403, answer.text
    assert "bots" not in answer.json() and listing["use"] == []


def test_a_role_outside_the_view_is_left_out_for_an_org_admin_alone(listing) -> None:
    assert _bots(_list_bots("org_admin"))["b1"]["namespace_roles"] == ["n=viewer"]
    platform = _bots(_list_bots("platform_admin"))
    assert platform["b1"]["namespace_roles"] == ["r=viewer", "n=viewer"]
    assert platform["b2"]["namespace_roles"] == ["r=writer"]


def test_the_use_is_counted_in_the_view_of_every_reader(listing) -> None:
    org_admin = _bots(_list_bots("org_admin"))
    _bots(_list_bots("platform_admin"))
    # The org admin's read and the platform admin's two: each hides `r`.
    assert sorted((org, hidden, readable) for org, _, hidden, readable in listing["use"]) == [
        ("o1", ["r"], []),
        ("o1", ["r"], []),
        ("o2", ["r"], []),
    ]
    assert org_admin["aud"]["use"] == {"requests": 2, "cost_usd": 0.5}
    assert org_admin["b1"]["use"] == {"requests": 0, "cost_usd": 0.0}


def test_a_view_a_failed_read_cut_answers_503_never_a_partial_list(
    listing, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a view a failed read cut is listed as whole: a bot's roles, mappings and
    use on a namespace the reader reads would be left out with no mark. As for a view that
    cannot be told, the listing answers 503, a platform admin's of every org too when one
    org's view is cut. An org admin's view is cut by a failed sharing read
    (`sharing.readable` keeps only its own collection); a platform admin's reads no share
    and no repository gate, so only a restricted namespace's grant read cuts it."""
    from contextvars import ContextVar

    from server.auth import fail_closed
    from server.auth.org_view import OrgWideView

    async def cut_in_o2(auth: Any, org: str, **_: Any) -> OrgWideView:
        if org == "o2":
            fail_closed.note_unreadable()  # a read the view needs failed
        return OrgWideView(hidden=frozenset({"r"}), readable=frozenset())

    monkeypatch.setattr(request_work, "unreadable_read", ContextVar("unreadable", default=False))
    monkeypatch.setattr(org_view, "org_wide_view", cut_in_o2)
    named = _list_bots("platform_admin", body={"org": "o1"})
    assert sorted(_bots(named)) == ["aud", "b1", "granter"]
    for answer in (_list_bots("platform_admin"), _list_bots("org_admin", org="o2")):
        assert answer.status_code == 503, answer.text
        detail = answer.json()["detail"]
        assert detail["code"] == "BACKEND_UNAVAILABLE" and detail["retryable"] is True


def test_a_ledger_that_cannot_be_read_lists_the_bots_without_their_use(
    listing, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def unread(org: str, bots: Any, **_: Any) -> None:
        return None

    monkeypatch.setattr(bot_use, "use_in_view", unread)
    answer = _list_bots("org_admin")
    assert answer.json()["use_unread"] is True
    assert {b["use"] for b in _bots(answer).values()} == {None}


@pytest.mark.parametrize("role", ["org_admin", "platform_admin"])
def test_the_flags_are_the_registrys_in_the_one_wording(listing, role: str) -> None:
    from server.auth import bot_flags

    bots = _bots(_list_bots(role))
    granter = bot_flags.from_row(_registered_bot("granter", "o1", []))
    assert bots["granter"]["flags"] == bot_flags.flags_out(granter, row=True)
    assert bots["granter"]["label"] == bot_flags.label(granter) == "grants only (max viewer)"
    assert "requires an audience" in bots["aud"]["label"]
    assert bots["aud"]["audience_groups"] == ["group:eng"]


def test_the_answer_says_whether_every_replica_enforces_the_flags(listing) -> None:
    answer = _list_bots("org_admin").json()
    assert answer["bot_flags"] == "pending"
    assert answer["use_window_s"] == bot_use.WINDOW_S and answer["use_unread"] is False
    # The quota as set is bot-wide; no bot-wide use figure is listed beside it.
    assert all("quota_use" not in b and "quota" in b for b in answer["bots"])
    listing["fleet"] = True
    assert _list_bots("org_admin").json()["bot_flags"] == "enforced"


def _orgs(n: int) -> list[dict[str, Any]]:
    return [_registered_bot(f"bot-{i:02d}", f"org-{i:02d}", [("n", "viewer")]) for i in range(n)]


async def test_at_most_eight_orgs_are_read_at_once_each_with_its_own_view(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio

    from server.auth.context import collections_where
    from server.auth.org_view import OrgWideView
    from server.knowledge.app import source_reads_as

    flying = {"now": 0, "most": 0}
    seen: list[tuple[str, str, Any]] = []

    async def view_for(info: Any, org: str) -> OrgWideView:
        flying["now"] += 1
        flying["most"] = max(flying["most"], flying["now"])
        await asyncio.sleep(0.001)
        return OrgWideView(hidden=frozenset({f"hidden-{org}"}), readable=frozenset())

    async def mapped_sources(org: str, labels: Any, **cut: Any) -> Any:
        seen.append(("mapped", org, cut))
        return source_reads_as.NO_MAPPINGS

    async def use_in_view(org: str, bots: Any, **cut: Any) -> dict[str, Any]:
        seen.append(("use", org, cut))
        await asyncio.sleep(0.001)
        flying["now"] -= 1
        return {bots[0]: {"requests": int(org[-2:]), "cost_usd": 0.0}}

    async def listed() -> list[dict[str, Any]]:
        return _orgs(20)

    async def admitted(info: Any, orgs: Any) -> list[str]:
        return sorted(set(orgs))

    async def flags_state() -> str:
        return "enforced"

    from server.auth import bot_flags

    monkeypatch.setattr(machines, "listed", listed)
    monkeypatch.setattr(admin_account_routes, "admitted_orgs", admitted)
    monkeypatch.setattr(bot_view, "view_for", view_for)
    monkeypatch.setattr(source_reads_as, "mapped_sources", mapped_sources)
    monkeypatch.setattr(bot_use, "use_in_view", use_in_view)
    monkeypatch.setattr(bot_flags, "state", flags_state)
    body = admin_account_routes.BotsListInput()
    answer = await admin_account_routes.bots_list(body, None)
    assert flying["most"] == 8
    assert {(kind, org) for kind, org, _ in seen} == {
        (kind, f"org-{i:02d}") for kind in ("mapped", "use") for i in range(20)
    }
    # Both reads of an org keep to its one view, in the same words.
    scope, scope_params = collections_where([])
    assert all(
        cut == {"hidden": [f"hidden-{org}"], "scope": scope, "scope_params": scope_params}
        for _, org, cut in seen
    )
    monkeypatch.setattr(account_admin, "_ORG_READS_AT_ONCE", 1)
    flying["most"] = 0
    assert await admin_account_routes.bots_list(body, None) == answer
    assert flying["most"] == 1

    async def unreadable(info: Any, org: str) -> OrgWideView:
        if org == "org-13":
            raise BackendUnavailableError("the restricted namespaces of an org cannot be read yet")
        return await view_for(info, org)

    monkeypatch.setattr(bot_view, "view_for", unreadable)
    with pytest.raises(BackendUnavailableError):
        await admin_account_routes.bots_list(body, None)
    # The reads still running when the view failed have stopped: none outlives the request.
    assert asyncio.all_tasks() == {asyncio.current_task()}


def test_only_a_person_registers_a_bot_that_keeps_contexts_apart(calls, monkeypatch) -> None:
    """The flag narrows which reads label the bot's writes, so more readers read them: a
    bot's own token is refused it, as it is refused a platform-admin bot."""
    from server.insights.app import admin_routes

    monkeypatch.setattr(type(admin_routes.settings), "auth_actually_required", lambda self: True)
    token = mint_token("sa:cp", "acme", ["*"], ["platform_admin"], is_service_account=True)
    body = {"name": "helper", "org": "acme", "namespace_roles": [], "generate_key": True}
    r = _client().post(
        "/v1/admin/bots.create",
        json={**body, "isolates_contexts": True},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert r.status_code == 403, r.text
    assert r.json()["detail"]["code"] == "AUTH_INSUFFICIENT"
    assert "keeps contexts apart" in r.json()["detail"]["message"]
    assert calls == []
