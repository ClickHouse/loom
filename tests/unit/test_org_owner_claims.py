"""Owner claims and self-service org sign-up (docs/architecture/cells.md, "Owner claims" and
"Self-service sign-up"): the claim org.create answers and its replay, the landing that
writes nothing, the redeem that spends the claim at the router before any cell write, the
identity each sign-in method gives the owner, the org_admin role at sign-in and refresh,
and the sign-up's link, limits and mailbox key. The router's statements run against a real
Postgres in tests/integration/test_org_directory_pg.py."""

from __future__ import annotations

import asyncio
import hashlib
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from server.auth import attempts, login, org_claims, tenancy
from server.core import cell, org_admins, org_names, pg
from server.core.errors import (
    NotFoundError,
    OrgExistsError,
    OwnerClaimSpentError,
    PreconditionFailedError,
)
from server.identity.api import ops_org
from server.identity.api.models_org import OrgCreateInput, OrgListInput, OrgUpdateInput
from server.identity.app import mail, org_signup
from server.identity.app import orgs as handlers
from server.operations.base import Role
from server.settings import settings
from tests.unit.principals import acting_as, principal

ADMIN = principal(Role.PLATFORM_ADMIN)


class _Directory:
    """The router's org directory routes for the first cell, eu-1, on dicts, and the cell's
    synced copy of each row."""

    def __init__(self) -> None:
        self.rows: dict[str, dict[str, Any]] = {}
        self.calls: list[str] = []
        self.now = datetime.now(UTC)

    def _answer(self, row: dict[str, Any]) -> dict[str, Any]:
        out = dict(row)
        for k in ("owner_claim_expires_at", "claimed_at"):
            out[k] = row[k].isoformat() if row[k] else None
        for k in ("request_hash", "owner_claim_sha256"):
            out[k] = row[k].hex() if row[k] else None
        return out

    async def ask(self, org: str, what: str, method: str, path: str, **kw: Any) -> dict[str, Any]:
        route = path.rsplit("/orgs", 1)[1]
        self.calls.append(route)
        body = kw.get("json") or {}
        if route == "/create":
            return self._create(body)
        if route == "/get":
            row = self.rows.get(kw["params"]["name"])
            if row is None:
                raise NotFoundError("no org")
            return self._answer(row)
        if route == "/update":
            return self._update(body)
        if route == "/claimed":
            return self._claimed(body)
        if route == "":
            return {"orgs": [], "params": kw["params"]}
        raise AssertionError(route)

    def _create(self, body: dict[str, Any]) -> dict[str, Any]:
        digest = org_names.request_hash(
            body["name"], body["display_name"], body["origin"], body["nonce"]
        )
        row = self.rows.get(body["name"])
        if row is not None:
            if row["request_hash"] != digest:
                raise OrgExistsError("exists", body["name"])
            return self._answer(row)
        self.rows[body["name"]] = row = {
            "org": body["name"],
            "state": "active",
            "display_name": body["display_name"],
            "legacy_name": False,
            "origin": body["origin"],
            "version": 1,
            "cell": "eu-1",
            "created_at": self.now.isoformat(),
            "updated_at": self.now.isoformat(),
            "request_hash": digest,
            "owner_claim_sha256": bytes.fromhex(body["owner_claim_sha256"]),
            "owner_claim_expires_at": self.now + timedelta(seconds=body["owner_claim_ttl_s"]),
            "owner_claim_version": 1,
            "claimed_at": None,
        }
        return self._answer(row)

    def _update(self, body: dict[str, Any]) -> dict[str, Any]:
        row = self.rows[body["name"]]
        if row["version"] != body["version"]:
            raise PreconditionFailedError("stale", reason="version")
        if "owner_claim_sha256" in body:
            assert body["owner_claim_version"] == row["owner_claim_version"] + 1
            row["owner_claim_sha256"] = bytes.fromhex(body["owner_claim_sha256"])
            row["owner_claim_version"] = body["owner_claim_version"]
            row["owner_claim_expires_at"] = self.now + timedelta(hours=1)
            row["claimed_at"] = None
        if "display_name" in body:
            row["display_name"] = body["display_name"]
        row["version"] += 1
        return self._answer(row)

    def _claimed(self, body: dict[str, Any]) -> dict[str, Any]:
        row = self.rows[body["org"]]
        live = (
            row["claimed_at"] is None
            and row["owner_claim_version"] == body["owner_claim_version"]
            and row["owner_claim_sha256"] == bytes.fromhex(body["owner_claim_sha256"])
            and row["owner_claim_expires_at"] > datetime.now(UTC)
        )
        if not live:
            raise OwnerClaimSpentError("spent, expired or reissued")
        row.update(claimed_at=self.now, owner_claim_sha256=None, owner_claim_expires_at=None)
        row["version"] += 1
        return self._answer(row)

    async def claimable(self, org: str) -> org_admins.Claimable | None:
        """The cell's copy, as the sync worker applied it."""
        row = self.rows.get(org)
        if row is None:
            return None
        return org_admins.Claimable(
            org=org,
            display_name=row["display_name"],
            origin=row["origin"],
            claim_hash=row["owner_claim_sha256"],
            expires_at=row["owner_claim_expires_at"],
            claim_version=row["owner_claim_version"],
            claimed_at=row["claimed_at"],
            now=datetime.now(UTC),
        )


class _Cell:
    """The cell's writes: org admin rows and provisioned accounts."""

    def __init__(self) -> None:
        self.admins: dict[tuple[str, str], bool] = {}
        self.accounts: list[dict[str, Any]] = []
        self.fail_account = False

    async def grant(self, org: str, subject: str) -> None:
        self.admins[(org, subject)] = True

    async def revoke(self, org: str, subject: str) -> bool:
        held = self.admins.get((org, subject), False)
        self.admins[(org, subject)] = False
        return held

    async def is_admin(self, org: str, subject: str) -> bool:
        return self.admins.get((org, subject), False)

    async def provision(self, **kw: Any) -> None:
        if self.fail_account:
            raise RuntimeError("ClickHouse is away")
        self.accounts.append(kw)


@pytest.fixture
def directory(monkeypatch: pytest.MonkeyPatch) -> _Directory:
    fake = _Directory()
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)
    monkeypatch.setattr(settings, "cell", "eu-1")
    monkeypatch.setattr(settings, "public_base_url", "https://loom.example")
    monkeypatch.setattr(settings, "jwt_secret", "s" * 40)
    monkeypatch.setattr(cell, "is_first", lambda: True)
    monkeypatch.setattr(tenancy, "ask_router", fake.ask)
    monkeypatch.setattr(org_admins, "claimable", fake.claimable)

    async def _held(org: str, principal: Any) -> None:
        return None

    monkeypatch.setattr(tenancy, "ensure_held", _held)
    return fake


@pytest.fixture
def cell_writes(monkeypatch: pytest.MonkeyPatch) -> _Cell:
    from server.auth import self_signup
    from server.observability import audit

    fake = _Cell()
    for name in ("grant", "revoke", "is_admin"):
        monkeypatch.setattr(org_admins, name, getattr(fake, name))
    monkeypatch.setattr(self_signup, "provision_account", fake.provision)

    async def _emit(*_a: Any, **_k: Any) -> str:
        return ""

    monkeypatch.setattr(audit, "emit", _emit)
    return fake


# -- the claim org.create answers -------------------------------------------------------------


def test_org_create_and_update_keep_their_answers_out_of_every_diagnostic() -> None:
    declared = {op.name: op for op in ops_org.OPERATIONS}
    assert declared["org.create"].retains_no_payload
    assert declared["org.update"].retains_no_payload


async def test_a_create_answers_a_claim_and_its_replay_the_same_one(directory: _Directory) -> None:
    with acting_as(ADMIN):
        made = await handlers.handle_create(OrgCreateInput(name="acme", display_name="Acme"))
        again = await handlers.handle_create(OrgCreateInput(name="acme", display_name="Acme"))
    assert made.owner_claim and again.owner_claim == made.owner_claim
    assert made.claim_url == "https://loom.example/org/claim"
    # The directory holds only a hash of the claim, which covers no email.
    row = directory.rows["acme"]
    assert row["owner_claim_sha256"] == org_admins.stored_hash(made.owner_claim, "acme")
    assert made.owner_claim not in str(row)


async def test_a_replay_answers_no_claim_once_claimed_or_expired(directory: _Directory) -> None:
    with acting_as(ADMIN):
        await handlers.handle_create(OrgCreateInput(name="acme"))
        directory.rows["acme"]["owner_claim_expires_at"] = datetime.now(UTC) - timedelta(1)
        assert (await handlers.handle_create(OrgCreateInput(name="acme"))).owner_claim == ""
        directory.rows["acme"].update(
            claimed_at=datetime.now(UTC), owner_claim_expires_at=datetime.now(UTC) + timedelta(1)
        )
        assert (await handlers.handle_create(OrgCreateInput(name="acme"))).owner_claim == ""


async def test_a_replay_after_a_root_secret_rotation_reissues_the_claim(
    directory: _Directory, monkeypatch: pytest.MonkeyPatch
) -> None:
    with acting_as(ADMIN):
        old = (await handlers.handle_create(OrgCreateInput(name="acme"))).owner_claim
        monkeypatch.setattr(settings, "jwt_secret", "t" * 40)
        new = await handlers.handle_create(OrgCreateInput(name="acme"))
    assert new.owner_claim and new.owner_claim != old
    assert new.owner_claim_version == 2
    found = await directory.claimable("acme")
    assert found is not None and found.admits(new.owner_claim)
    assert not found.admits(old)


async def test_an_org_with_no_claim_gets_one_only_by_reissue(directory: _Directory) -> None:
    with acting_as(ADMIN):
        await handlers.handle_create(OrgCreateInput(name="acme"))
        # As an org created before owner claims: claim version 0, no hash.
        directory.rows["acme"].update(
            owner_claim_version=0, owner_claim_sha256=None, owner_claim_expires_at=None
        )
        assert (await handlers.handle_create(OrgCreateInput(name="acme"))).owner_claim == ""
        version = directory.rows["acme"]["version"]
        reissued = await handlers.handle_update(
            OrgUpdateInput(name="acme", version=version, reissue_owner_claim=True)
        )
    assert reissued.owner_claim and reissued.owner_claim_version == 1
    found = await directory.claimable("acme")
    assert found is not None and found.admits(reissued.owner_claim)


async def test_an_update_makes_exactly_one_change(directory: _Directory) -> None:
    from server.core.errors import ValidationError

    with acting_as(ADMIN), pytest.raises(ValidationError, match="one change"):
        await handlers.handle_update(
            OrgUpdateInput(name="acme", version=1, display_name="A", reissue_owner_claim=True)
        )


async def test_unclaimed_before_is_sent_as_a_time_with_its_zone(directory: _Directory) -> None:
    from server.core.errors import ValidationError

    at = "2026-01-02T03:04:05+00:00"
    with acting_as(ADMIN):
        await handlers.handle_list(OrgListInput(unclaimed_before=at))
        with pytest.raises(ValidationError):
            await handlers.handle_list(OrgListInput(unclaimed_before="2026-01-02T03:04:05"))
    assert directory.calls == [""]


# -- the landing ------------------------------------------------------------------------------


def _client() -> TestClient:
    app = FastAPI()
    org_claims.attach(app)
    org_signup.attach(app)
    return TestClient(app)


@pytest.fixture
def no_failed_counts(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _blocked(self: Any, key: str) -> bool:
        return False

    async def _record(self: Any, key: str) -> None:
        return None

    monkeypatch.setattr(attempts.Attempts, "blocked", _blocked)
    monkeypatch.setattr(attempts.Attempts, "record", _record)


async def _made(directory: _Directory, **claim_for: str) -> str:
    origin = "self_service" if claim_for else "admin"
    _row, claim = await org_claims.create("acme", "Acme", origin, "actor", **claim_for)
    return claim


def test_the_landing_checks_the_claim_and_writes_nothing(
    directory: _Directory, no_failed_counts: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    claim = asyncio.run(_made(directory))

    async def _no_write(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("the landing writes nothing")

    monkeypatch.setattr(pg, "execute", _no_write)
    monkeypatch.setattr(pg, "fetchval", _no_write)
    client = _client()
    page = client.post("/org/claim", data={"org": "acme", "claim": claim})
    assert page.status_code == 200 and "Acme" in page.text
    assert "frame-ancestors 'none'" in page.headers["content-security-policy"]
    assert "set-cookie" not in page.headers
    assert client.post("/org/claim", data={"org": "acme", "claim": "0" * 64}).status_code == 404
    # A claim is posted, never put in a link.
    assert client.get("/org/claim", params={"claim": claim}).status_code == 400
    assert client.get("/org/claim").status_code == 200


def test_a_self_service_claim_admits_only_the_email_it_was_made_for(
    directory: _Directory, no_failed_counts: None
) -> None:
    claim = asyncio.run(_made(directory, email="Ann@x.com", nonce="n1"))
    client = _client()
    form = {"org": "acme", "claim": claim}
    assert client.post("/org/claim", data={**form, "email": "ann@x.com"}).status_code == 200
    assert client.post("/org/claim", data={**form, "email": "bob@x.com"}).status_code == 404


async def test_a_claim_for_an_org_another_cell_holds_spends_nothing(
    directory: _Directory, cell_writes: _Cell, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.core.errors import WrongCellError

    claim = await _made(directory)
    found = await directory.claimable("acme")

    async def _elsewhere(org: str, principal: Any) -> None:
        raise WrongCellError(org, cell="us-1")

    monkeypatch.setattr(tenancy, "ensure_held", _elsewhere)
    page = await org_claims._redeem(found, claim, "", "ann", "ann@x.com", "h")  # type: ignore[arg-type]
    assert page.status_code == 409
    assert "/claimed" not in directory.calls
    assert cell_writes.admins == {} and cell_writes.accounts == []


# -- the redeem -------------------------------------------------------------------------------


def _password_form(claim: str, namespace: str = "ann") -> dict[str, str]:
    return {
        "org": "acme",
        "claim": claim,
        "namespace": namespace,
        "password": "a long password 1",
        "contact_email": "ann@x.com",
    }


@pytest.fixture
def password_redeem(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.auth import self_signup

    monkeypatch.setattr(settings, "oauth_login_provider", "password")

    async def _free(*_a: Any, **_k: Any) -> Any:
        return None

    async def _absent(*_a: Any, **_k: Any) -> bool:
        return False

    async def _hash(password: str) -> str:
        return "argon2:" + hashlib.sha256(password.encode()).hexdigest()

    monkeypatch.setattr(self_signup, "refuse_empowered", _free)
    monkeypatch.setattr(org_claims, "_account_exists", _absent)
    monkeypatch.setattr("server.auth.passwords.hash_password_off_loop", _hash)
    monkeypatch.setattr("server.core.ch.get_client", lambda: None)


def test_a_password_redeem_spends_the_claim_first_and_makes_an_org_admin(
    directory: _Directory, cell_writes: _Cell, no_failed_counts: None, password_redeem: None
) -> None:
    claim = asyncio.run(_made(directory))
    page = _client().post("/org/claim/redeem", data=_password_form(claim))
    assert page.status_code == 200, page.text
    assert directory.calls[-1] == "/claimed"
    assert cell_writes.admins == {("acme", "ann"): True}
    [account] = cell_writes.accounts
    assert (account["org"], account["subject"], account["contact_email"]) == (
        "acme",
        "ann",
        "ann@x.com",
    )
    assert account["password_hash"].startswith("argon2:")
    # Spent: a second redeem is refused and writes nothing.
    again = _client().post("/org/claim/redeem", data=_password_form(claim, "bob"))
    assert again.status_code == 404
    assert len(cell_writes.accounts) == 1 and ("acme", "bob") not in cell_writes.admins


async def test_two_concurrent_redeems_of_one_claim_make_one_org_admin(
    directory: _Directory, cell_writes: _Cell
) -> None:
    claim = await _made(directory)
    found = await directory.claimable("acme")
    assert found is not None
    pages = await asyncio.gather(
        org_claims._redeem(found, claim, "", "ann", "ann@x.com", "h"),
        org_claims._redeem(found, claim, "", "bob", "bob@x.com", "h"),
    )
    assert sorted(p.status_code for p in pages) == [200, 409]
    assert len([k for k, live in cell_writes.admins.items() if live]) == 1
    assert len(cell_writes.accounts) == 1


async def test_a_spent_claim_at_the_router_writes_nothing_on_the_cell(
    directory: _Directory, cell_writes: _Cell
) -> None:
    claim = await _made(directory)
    found = await directory.claimable("acme")
    directory.rows["acme"]["owner_claim_version"] = 2  # reissued since the landing read
    page = await org_claims._redeem(found, claim, "", "ann", "ann@x.com", "h")  # type: ignore[arg-type]
    assert page.status_code == 409
    assert cell_writes.admins == {} and cell_writes.accounts == []


async def test_an_account_write_failing_after_the_spend_answers_503_naming_reissue(
    directory: _Directory, cell_writes: _Cell
) -> None:
    claim = await _made(directory)
    found = await directory.claimable("acme")
    cell_writes.fail_account = True
    page = await org_claims._redeem(found, claim, "", "ann", "ann@x.com", "h")  # type: ignore[arg-type]
    assert page.status_code == 503 and b"reissue" in page.body
    assert cell_writes.accounts == []
    # The reissued claim's redeem under the same name makes the account.
    version = directory.rows["acme"]["version"]
    _row, again = await org_claims.reissue("acme", version, "actor")
    cell_writes.fail_account = False
    found = await directory.claimable("acme")
    page = await org_claims._redeem(found, again, "", "ann", "ann@x.com", "h")  # type: ignore[arg-type]
    assert page.status_code == 200 and cell_writes.accounts[0]["subject"] == "ann"


def test_a_password_redeem_under_sso_answers_password_login_sso(
    directory: _Directory,
    cell_writes: _Cell,
    no_failed_counts: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "oauth_login_provider", "oidc")
    claim = asyncio.run(_made(directory))
    page = _client().post("/org/claim/redeem", data=_password_form(claim))
    assert page.status_code == 404 and page.json()["detail"]["code"] == "PASSWORD_LOGIN_SSO"
    assert "/claimed" not in directory.calls and cell_writes.accounts == []


@pytest.fixture
def identities(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    from server.auth import oidc, sso_links

    known: dict[str, Any] = {}

    async def _resolve(email: str) -> Any:
        return known.get(email)

    async def _reaching(email: str) -> list[Any]:
        return []

    async def _revoke(token: str) -> None:
        return None

    monkeypatch.setattr(login, "resolve_identity_for_email", _resolve)
    monkeypatch.setattr(sso_links, "reaching", _reaching)
    monkeypatch.setattr(oidc, "revoke", _revoke)
    return known


async def test_an_idp_redeem_refuses_an_email_with_an_account_and_spends_nothing(
    directory: _Directory, cell_writes: _Cell, identities: dict[str, Any]
) -> None:
    claim = await _made(directory)
    identities["admin@x.com"] = ("u-admin", "dev", ["u-admin"], ["platform_admin"])
    pending = {"org": "acme", "claim": claim, "claim_email": ""}
    page = await org_claims.finish_oidc(pending, "admin@x.com", "")
    assert page.status_code == 409 and b"already has a Loom account" in page.body
    assert "/claimed" not in directory.calls and cell_writes.accounts == []
    # A new email gets one SSO account in the claimed org, and its org admin row.
    page = await org_claims.finish_oidc(pending, "Owner@x.com", "")
    assert page.status_code == 200
    [account] = cell_writes.accounts
    assert account["org"] == "acme" and account["contact_email"] == "owner@x.com"
    assert account["password_hash"] == "" and account["subject"].startswith("u-owner-")
    assert cell_writes.admins == {("acme", account["subject"]): True}


async def test_an_idp_redeem_of_a_self_service_claim_needs_its_email(
    directory: _Directory, cell_writes: _Cell, identities: dict[str, Any]
) -> None:
    claim = await _made(directory, email="ann@x.com", nonce="n1")
    pending = {"org": "acme", "claim": claim, "claim_email": "ann@x.com"}
    page = await org_claims.finish_oidc(pending, "bob@x.com", "")
    assert page.status_code == 403 and cell_writes.accounts == []
    assert (await org_claims.finish_oidc(pending, "ANN@x.com", "")).status_code == 200


# -- the role at sign-in and refresh ----------------------------------------------------------


async def test_an_org_admin_row_gives_org_admin_until_it_is_revoked(
    directory: _Directory, cell_writes: _Cell, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _widen(subject: str, org: str, namespaces: list[str]) -> list[str]:
        return namespaces

    monkeypatch.setattr(login, "widen_with_restricted_grants", _widen)
    await cell_writes.grant("acme", "ann")
    signed_in = await login._with_restricted_grants(("ann", "acme", ["ann"], ["writer"]))
    assert signed_in[3] == ["org_admin"]
    # A platform admin keeps platform_admin.
    kept = await login._with_restricted_grants(("ann", "acme", ["ann"], ["platform_admin"]))
    assert kept[3] == ["platform_admin"]

    class _CH:
        async def query_one(self, *_a: Any, **_k: Any) -> dict[str, Any]:
            return {"accounts": 1, "verified_email": ""}

    monkeypatch.setattr(login, "get_client", lambda: _CH())
    assert await login.refreshed_roles("ann", "acme", ["org_admin"]) == ["org_admin"]
    first = await login._with_restricted_grants(("ann", "acme", ["ann"], ["writer"]))
    with acting_as(ADMIN):
        await handlers.handle_create(OrgCreateInput(name="acme"))
        await handlers.handle_update(OrgUpdateInput(name="acme", version=1, remove_org_admin="ann"))
    assert first[3] == ["org_admin"]
    assert await login.refreshed_roles("ann", "acme", ["org_admin"]) == ["writer"]
    # A refresh never promotes.
    await cell_writes.grant("acme", "ann")
    assert await login.refreshed_roles("ann", "acme", ["writer"]) == ["writer"]


async def test_a_reissued_claim_on_a_claimed_org_adds_a_second_org_admin(
    directory: _Directory, cell_writes: _Cell
) -> None:
    claim = await _made(directory)
    found = await directory.claimable("acme")
    await org_claims._redeem(found, claim, "", "ann", "ann@x.com", "h")  # type: ignore[arg-type]
    _row, again = await org_claims.reissue("acme", directory.rows["acme"]["version"], "actor")
    found = await directory.claimable("acme")
    await org_claims._redeem(found, again, "", "bob", "bob@x.com", "h")  # type: ignore[arg-type]
    assert cell_writes.admins == {("acme", "ann"): True, ("acme", "bob"): True}


async def test_remove_org_admin_for_an_org_on_another_cell_names_that_cell(
    directory: _Directory, cell_writes: _Cell
) -> None:
    with acting_as(ADMIN):
        await handlers.handle_create(OrgCreateInput(name="acme"))
        directory.rows["acme"]["cell"] = "eu-2"
        with pytest.raises(PreconditionFailedError, match="eu-2"):
            await handlers.handle_update(
                OrgUpdateInput(name="acme", version=1, remove_org_admin="ann")
            )


# -- self-service sign-up ---------------------------------------------------------------------


def test_the_sign_up_settings_default_off_and_boot_needs_a_router(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert type(settings).model_fields["self_signup_new_org"].default is False
    monkeypatch.setattr(settings, "self_signup_new_org", True)
    monkeypatch.setattr(settings, "cell", "")
    assert "LOOM_SELF_SIGNUP_NEW_ORG" in cell.settings_problem()


def test_an_sso_deployment_with_org_sign_up_on_passes_the_bind_check(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "oauth_login_provider", "oidc")
    monkeypatch.setattr(settings, "self_signup", "off")
    monkeypatch.setattr(settings, "self_signup_new_org", True)
    assert not settings.signup_open_without_trust_network()
    monkeypatch.setattr(settings, "oauth_login_provider", "password")
    monkeypatch.setattr(settings, "self_signup", "open")
    monkeypatch.setattr(settings, "identity_provider", "")
    assert settings.signup_open_without_trust_network()


def test_the_mailbox_key_folds_tags_case_and_ignored_dots() -> None:
    key = org_signup.mailbox_key
    assert key("Ann+1@x.com") == key("ann+2@X.com") == "ann@x.com"
    assert key("A.n.n+work@googlemail.com") == key("ann@gmail.com") == "ann@gmail.com"
    assert key("a.nn@x.com") != key("ann@x.com")  # x.com does not ignore dots
    # A fact about those providers, pinned.
    assert org_signup.DOT_BLIND_DOMAINS == {"gmail.com": "gmail.com", "googlemail.com": "gmail.com"}


def test_an_attempt_key_is_stored_only_as_an_hmac(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "jwt_secret", "s" * 40)
    digest = attempts._digest("ann@x.com")
    assert "ann" not in digest and digest != hashlib.sha256(b"ann@x.com").hexdigest()


def test_the_request_hash_covers_name_display_name_origin_and_nonce_not_the_email() -> None:
    one = org_names.request_hash("acme", "Acme", "self_service", "n1")
    assert one != org_names.request_hash("acme", "Acme", "self_service", "n2")
    # The admin create's hash is unchanged by the optional fourth field.
    assert org_names.request_hash("acme", "Acme", "admin") == org_names.request_hash(
        "acme", "Acme", "admin", ""
    )


class _Attempts:
    """loom.auth_attempts on a list: every limit's counts, the windows ignored."""

    def __init__(self) -> None:
        self.rows: list[tuple[str, str]] = []

    async def counts(self, gates: list[Any], *, released: bool) -> list[int]:
        windows = {g.window_s for g, _ in gates}
        if len(windows) != 1:
            raise ValueError("limits counted together share one window")
        return [self.rows.count((g.kind, attempts._digest(k))) for g, k in gates]

    async def insert(self, kinds_keys: list[tuple[str, str]], _at: Any) -> None:
        self.rows += [(kind, attempts._digest(key)) for kind, key in kinds_keys]

    def of(self, kind: str) -> int:
        return sum(1 for k, _ in self.rows if k == kind)


@pytest.fixture
def signup(
    directory: _Directory, monkeypatch: pytest.MonkeyPatch
) -> tuple[_Attempts, list[str], list[int]]:
    from server.observability import metrics

    counted = _Attempts()
    monkeypatch.setattr(attempts, "_counts", counted.counts)
    monkeypatch.setattr(attempts, "_insert", counted.insert)
    monkeypatch.setattr(attempts, "_at", lambda: None)
    monkeypatch.setattr(attempts, "_known_over", attempts.TtlCache(1.0, name="t", maxsize=10))
    monkeypatch.setattr(settings, "self_signup_new_org", True)
    monkeypatch.setattr(settings, "self_signup", "off")
    monkeypatch.setattr(settings, "oauth_login_provider", "password")
    monkeypatch.setattr(settings, "smtp_url", "smtp://mail.example")
    monkeypatch.setattr(settings, "mail_from", "loom@example.com")
    sent: list[str] = []

    async def _send(to: str, *, org: str, url: str) -> bool:
        sent.append(url)
        return True

    monkeypatch.setattr(mail, "send_org_signup", _send)
    created: list[int] = []
    monkeypatch.setattr(metrics, "record_org_signup", lambda: created.append(1))
    real_ask = directory.ask

    async def _ask(org: str, what: str, method: str, path: str, **kw: Any) -> dict[str, Any]:
        if path.endswith("/placement"):
            return {"cell": "eu-1" if kw["params"]["org"] in directory.rows else None}
        return await real_ask(org, what, method, path, **kw)

    monkeypatch.setattr(tenancy, "ask_router", _ask)
    return counted, sent, created


def _token(url: str) -> str:
    return url.split("token=", 1)[1]


def test_with_org_sign_up_off_its_routes_answer_404(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "self_signup_new_org", False)
    client = _client()
    body = {"org": "acme", "email": "ann@x.com"}
    assert client.post("/v1/auth/org-signup", json=body).json()["detail"]["code"] == (
        "ORG_SIGNUP_DISABLED"
    )
    assert client.get("/org/signup/verify?token=x").status_code == 404


def test_without_mail_a_sign_up_answers_503(signup: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "smtp_url", "")
    r = _client().post("/v1/auth/org-signup", json={"org": "acme", "email": "ann@x.com"})
    assert r.status_code == 503 and r.json()["detail"]["code"] == "MAIL_UNAVAILABLE"


def test_a_verified_link_creates_the_org_once_and_its_replay_counts_nothing(
    directory: _Directory, signup: Any
) -> None:
    counted, sent, created = signup
    client = _client()
    r = client.post("/v1/auth/org-signup", json={"org": "acme", "email": "Ann@x.com"})
    assert r.status_code == 202 and directory.rows == {}  # nothing before the link's POST
    token = _token(sent[0])
    assert client.get("/org/signup/verify", params={"token": token}).status_code == 200
    assert directory.rows == {}  # the GET writes nothing
    first = client.post("/org/signup/verify", data={"token": token})
    assert first.status_code == 200 and directory.rows["acme"]["origin"] == "self_service"
    counts = list(counted.rows)
    second = client.post("/org/signup/verify", data={"token": token})
    claim = first.text.split("<code>")[1].split("</code>")[0]
    assert claim in second.text and counted.rows == counts and created == [1]
    # No directory column holds the email or a hash of it.
    row = directory.rows["acme"]
    assert "ann" not in str(row).lower()
    assert hashlib.sha256(b"ann@x.com").digest() not in row.values()
    found = asyncio.run(directory.claimable("acme"))
    assert found is not None and found.admits(claim, "ann@x.com")


def test_a_second_link_for_one_name_answers_org_exists(directory: _Directory, signup: Any) -> None:
    _counted, sent, _created = signup
    client = _client()
    for email in ("ann@x.com", "bob@y.com"):
        client.post("/v1/auth/org-signup", json={"org": "acme", "email": email})
    assert client.post("/org/signup/verify", data={"token": _token(sent[0])}).status_code == 200
    assert client.post("/org/signup/verify", data={"token": _token(sent[1])}).status_code == 409
    # A name already placed is refused before any mail.
    r = client.post("/v1/auth/org-signup", json={"org": "acme", "email": "cy@z.com"})
    assert r.json()["detail"]["code"] == "ORG_EXISTS" and len(sent) == 2


def test_the_sixth_org_for_one_mailbox_answers_429_and_leaves_the_link_usable(
    directory: _Directory, signup: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    counted, _sent, _created = signup
    client = _client()
    for n in range(5):
        token = org_signup.link_token(f"org-{n}", f"org-{n}", f"ann+{n}@x.com")
        assert client.post("/org/signup/verify", data={"token": token}).status_code == 200
    token = org_signup.link_token("org-5", "org-5", "a.n.n+5@x.com".replace(".", "", 2))
    assert client.post("/org/signup/verify", data={"token": token}).status_code == 429
    assert "org-5" not in directory.rows
    # Refused at the first count: nothing recorded under the daily limits for it.
    assert counted.of("signup.org.identity") == 5
    monkeypatch.setattr(settings, "self_signup_orgs_per_identity", 0)
    assert client.post("/org/signup/verify", data={"token": token}).status_code == 200


def test_the_domain_limit_skips_shared_mail_domains(
    directory: _Directory, signup: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "self_signup_orgs_per_domain", 2)
    client = _client()
    for n, domain in enumerate(["corp.com", "corp.com", "corp.com"]):
        token = org_signup.link_token(f"c-{n}", f"c-{n}", f"p{n}@{domain}")
        status = client.post("/org/signup/verify", data={"token": token}).status_code
        assert status == (200 if n < 2 else 429)
    for n in range(3):
        token = org_signup.link_token(f"g-{n}", f"g-{n}", f"p{n}@gmail.com")
        assert client.post("/org/signup/verify", data={"token": token}).status_code == 200


def test_under_sso_a_verified_link_for_an_email_with_an_account_creates_no_org(
    directory: _Directory, signup: Any, identities: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "oauth_login_provider", "oidc")
    identities["ann@x.com"] = ("u-ann", "dev", ["u-ann"], ["writer"])
    token = org_signup.link_token("acme", "acme", "ann@x.com")
    page = _client().post("/org/signup/verify", data={"token": token})
    assert page.status_code == 409 and directory.rows == {}


def test_a_link_with_a_bad_mac_or_past_its_expiry_creates_nothing(
    directory: _Directory, signup: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    token = org_signup.link_token("acme", "acme", "ann@x.com")
    body, _, mac = token.partition(".")
    client = _client()
    assert (
        client.post("/org/signup/verify", data={"token": f"{body}.{mac[::-1]}"}).status_code == 400
    )
    monkeypatch.setattr(org_signup.time, "time", lambda: 10**12)
    assert client.post("/org/signup/verify", data={"token": token}).status_code == 400
    assert directory.rows == {}
