"""`namespace.register`'s owner on the deployment's store, through the real HTTP router in
this process on a server that requires a token: an account's verified email is written as
its login handle, so `admin.users` lists the person once; an email a person's tokens carry,
with a grant or a row under it, is written as stored; an owner who is nobody in the org
answers 422 `owner_unknown`, writes no row and leaves `admin.users` as it was; a stored
owner no account holds, sent back with a settings change, is kept. The file runs under each
memory authority; the handler's other branches are
`tests/unit/test_namespace_register_owner.py`'s."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest

from server.core.ch import get_client
from tests.integration import _in_process
from tests.integration._resources import register_rows, unique_org

pytestmark = pytest.mark.asyncio


async def _post(client: httpx.AsyncClient, bearer: str, op: str, body: dict[str, Any]) -> Any:
    return await client.post(
        f"/v1/{op}", json=body, headers={"Authorization": f"Bearer {bearer}"}, timeout=60.0
    )


async def _row(org: str, namespace: str, owner: str, email: str = "") -> None:
    """An active registry row: with `email`, an SSO account's, whose email is verified."""
    now = datetime.now(UTC).replace(tzinfo=None, microsecond=0)
    row = {
        "org": org,
        "namespace": namespace,
        "owner_email": owner,
        "contact_email": email,
        "password_hash": "",
        "description": "",
        "tags": [],
        "active": True,
        "visibility": "private",
        "created_at": now,
        "updated_at": now,
    }
    await register_rows(get_client(), [row])


async def _org(mint: Any) -> tuple[str, str, str]:
    """An org holding lee's account; the org, lee's email and an org admin's token."""
    org, domain = unique_org("register-owner"), f"{uuid.uuid4().hex[:8]}.example.com"
    await _row(org, "home-lee", "lee", f"lee@{domain}")
    admin = mint(org=org, namespaces=["*"], roles=["org_admin"], subject="ops")
    return org, f"lee@{domain}", admin


async def _owner(client: httpx.AsyncClient, admin: str, org: str, namespace: str) -> Any:
    got = await _post(client, admin, "namespace.get", {"org": org, "namespace": namespace})
    assert got.status_code == 200, got.text
    return got.json()["owner_email"] if got.json()["found"] else None


async def _users(client: httpx.AsyncClient, admin: str, org: str) -> list[str]:
    body = {"org": org, "include_service_accounts": True}
    listed = await _post(client, admin, "admin.users", body)
    assert listed.status_code == 200, listed.text
    return sorted(u["subject"] for u in listed.json()["users"])


async def test_an_accounts_email_is_written_as_its_login_handle(
    monkeypatch: pytest.MonkeyPatch, mint_test_token: Any
) -> None:
    """Fails when the email is written as sent, which `admin.users` then lists as a user
    beside lee."""
    async with _in_process.served(monkeypatch) as client:
        org, email, admin = await _org(mint_test_token)
        sent = {"org": org, "namespace": "team", "owner_email": email.upper()}
        registered = await _post(client, admin, "namespace.register", sent)
        assert registered.status_code == 200, registered.text
        assert await _owner(client, admin, org, "team") == "lee"
        assert await _users(client, admin, org) == ["lee", "ops"]


@pytest.mark.parametrize("held", ["grant", "namespace"])
async def test_an_email_subject_with_a_grant_or_a_namespace_is_written_as_stored(
    monkeypatch: pytest.MonkeyPatch, mint_test_token: Any, held: str
) -> None:
    """bob's tokens carry his email (a gateway's, an issuer's or a minted one), so no
    account verifies it. Fails when he, already listed in `admin.users`, cannot be named
    owner."""
    async with _in_process.served(monkeypatch) as client:
        org, email, admin = await _org(mint_test_token)
        bob = "bob@" + email.split("@")[1]
        if held == "grant":
            grant = {"org": org, "namespace": "home-lee", "subject": bob, "role": "viewer"}
            granted = await _post(client, admin, "grants.create", grant)
            assert granted.status_code == 200, granted.text
        else:
            await _row(org, "home-bob", bob)
        assert bob in await _users(client, admin, org)
        sent = {"org": org, "namespace": "team", "owner_email": bob.upper()}
        registered = await _post(client, admin, "namespace.register", sent)
        assert registered.status_code == 200, registered.text
        assert await _owner(client, admin, org, "team") == bob
        assert await _users(client, admin, org) == sorted([bob, "lee", "ops"])


@pytest.mark.parametrize("owner", ["nobody@example.com", "nobody"])
async def test_an_owner_who_is_nobody_in_the_org_is_refused_and_writes_nothing(
    monkeypatch: pytest.MonkeyPatch, mint_test_token: Any, owner: str
) -> None:
    """Fails when the call writes a row whose owner `admin.users` lists as a user nobody
    signs in as."""
    async with _in_process.served(monkeypatch) as client:
        org, _, admin = await _org(mint_test_token)
        before = await _users(client, admin, org)
        sent = {"org": org, "namespace": "team", "owner_email": owner}
        refused = await _post(client, admin, "namespace.register", sent)
        assert refused.status_code == 422, refused.text
        detail = refused.json()["detail"]
        assert (detail["reason"], detail["field"]) == ("owner_unknown", "owner_email"), detail
        assert await _owner(client, admin, org, "team") is None
        assert await _users(client, admin, org) == before == ["lee"]


async def test_a_stored_owner_sent_back_with_a_settings_change_is_kept(
    monkeypatch: pytest.MonkeyPatch, mint_test_token: Any
) -> None:
    """Fails when a row whose owner no account holds can no longer change a setting."""
    async with _in_process.served(monkeypatch) as client:
        org, _, admin = await _org(mint_test_token)
        await _row(org, "team", "old@example.com")
        sent = {"org": org, "namespace": "team", "owner_email": "old@example.com"}
        changed = await _post(client, admin, "namespace.register", {**sent, "description": "x"})
        assert changed.status_code == 200, changed.text
        assert await _owner(client, admin, org, "team") == "old@example.com"
