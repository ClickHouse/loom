"""A cell's side of the router's email-to-org index (server/auth/identity_index.py) and
what `oidc_jit_org_mode=personal` changes in JIT provisioning: a platform sign-in
provisions only in the org it names, and only on an admission."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.auth import identity_index, jit, login, oidc, self_signup, tenancy
from server.core import org_admins, org_names
from server.core.errors import BackendUnavailableError
from server.observability import metrics
from server.settings import settings
from tests.unit.claims_fake import memory_claims


@pytest.fixture
def router(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, dict[str, Any]]]:
    """A cell with a router, which answers every identity route and records it."""
    monkeypatch.setattr(settings, "cell", "eu-1")
    monkeypatch.setattr(identity_index.cell_router, "unset", lambda: [])
    posted: list[tuple[str, dict[str, Any]]] = []

    async def ask(org: str, what: str, method: str, path: str, **kw: Any) -> dict[str, Any]:
        posted.append((path.rsplit("/", 1)[1], kw["json"]))
        return {"admission": "", "orgs": []}

    monkeypatch.setattr(tenancy, "ask_router", ask)
    return posted


def _router_away(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        tenancy, "ask_router", AsyncMock(side_effect=BackendUnavailableError("away"))
    )


async def test_off_a_cell_with_a_router_nothing_is_posted(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "cell", "")
    monkeypatch.setattr(tenancy, "ask_router", AsyncMock(side_effect=AssertionError))
    await identity_index.account_added("a@x.com", "acme", role="member", verified=True)
    await identity_index.invited("a@x.com", "acme")
    await identity_index.removed("a@x.com", "acme")
    await identity_index.account_gone("a@x.com", "acme")
    async with identity_index.bounded():  # adds no bound either
        pass


async def test_an_account_add_posts_its_row(router: list[tuple[str, dict[str, Any]]]) -> None:
    await identity_index.account_added("a@x.com", "acme", role="owner", verified=True)
    assert router == [
        ("add", {"rows": [{"email": "a@x.com", "org": "acme", "role": "owner", "verified": True}]})
    ]
    await identity_index.account_added("", "acme", role="member", verified=False)
    assert len(router) == 1  # an agent's row names no email


@pytest.mark.usefixtures("router")
async def test_under_fixed_a_failed_post_is_counted_and_left_to_the_reconcile(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    skipped = []
    monkeypatch.setattr(metrics, "record_identity_index_skip", lambda: skipped.append(1))
    _router_away(monkeypatch)
    await identity_index.account_added("a@x.com", "acme", role="member", verified=True)
    await identity_index.invited("a@x.com", "acme")
    await identity_index.removed("a@x.com", "acme")
    assert skipped == [1, 1, 1]


@pytest.mark.usefixtures("router")
async def test_under_personal_a_failed_account_add_fails_the_write(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "oidc_jit_org_mode", "personal")
    _router_away(monkeypatch)
    with pytest.raises(BackendUnavailableError):
        await identity_index.account_added("a@x.com", "acme", role="member", verified=True)
    # A grant's or a removal's post follows a write already stored: best effort still.
    await identity_index.invited("a@x.com", "acme")
    await identity_index.removed("a@x.com", "acme")


async def test_an_account_gone_keeps_the_row_another_account_still_names(
    monkeypatch: pytest.MonkeyPatch, router: list[tuple[str, dict[str, Any]]]
) -> None:
    named = {"still": True}

    async def still(org: str, email: str) -> bool:
        return named["still"]

    monkeypatch.setattr(identity_index, "named", still)
    await identity_index.account_gone("a@x.com", "acme")
    assert router == []
    named["still"] = False
    await identity_index.account_gone("a@x.com", "acme")
    assert router == [("remove", {"email": "a@x.com", "org": "acme"})]


async def test_an_unlink_lowers_the_row_while_an_account_names_the_email(
    monkeypatch: pytest.MonkeyPatch, router: list[tuple[str, dict[str, Any]]]
) -> None:
    monkeypatch.setattr(identity_index, "named", AsyncMock(return_value=True))
    await identity_index.unlinked("a@x.com", "acme")
    row = {"email": "a@x.com", "org": "acme", "role": "member", "verified": False}
    assert router == [("remove", {"email": "a@x.com", "org": "acme"}), ("add", {"rows": [row]})]


# ── boot and names ────────────────────────────────────────────────────────
def test_personal_needs_a_router_the_registry_and_the_identity_provider(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "oidc_jit_org_mode", "personal")
    monkeypatch.setattr(settings, "cell", "")
    monkeypatch.setattr(settings, "cell_router_url", "")
    monkeypatch.setattr(settings, "org_registry_required", False)
    monkeypatch.setattr(settings, "oauth_login_provider", "password")
    with pytest.raises(RuntimeError, match="LOOM_CELL, LOOM_CELL_ROUTER_URL"):
        oidc.validate_config()
    monkeypatch.setattr(settings, "oidc_jit_org_mode", "fixed")
    oidc.validate_config()


def test_no_chosen_name_takes_the_personal_prefix() -> None:
    assert "prefix of personal orgs" in org_names.chosen_refusal("u-team", frozenset())
    assert org_names.chosen_refusal("team-u", frozenset()) == ""
    # A name placed before the rule keeps its org host.
    assert org_names.refusal("u-team", frozenset()) == ""


# ── JIT under `personal` ──────────────────────────────────────────────────
@pytest.fixture
def personal_jit(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """`personal`, the deployment IdP's JIT off (it is not read), no account of the email,
    and every name free. `seen` records the account written, the admin rows granted and
    revoked, and the index rows removed."""
    memory_claims(monkeypatch)
    monkeypatch.setattr(settings, "oidc_jit_org_mode", "personal")
    monkeypatch.setattr(settings, "oidc_jit_provision", False)
    monkeypatch.setattr(settings, "oidc_jit_email_domains", "example.org")  # not read here
    seen: dict[str, Any] = {"account": {}, "granted": [], "revoked": [], "removed": []}

    async def provision(**kw: Any) -> None:
        seen["account"] = kw

    async def resolve(email: str, **kw: Any) -> login.Identity | None:
        seen["resolved_in"] = kw.get("platform_org")
        return ("bob", kw.get("platform_org", ""), ["bob"], ["writer"]) if seen["account"] else None

    async def grant(org: str, subject: str) -> None:
        seen["granted"].append((org, subject))

    async def revoke(org: str, subject: str) -> None:
        seen["revoked"].append((org, subject))

    async def removed(email: str, org: str) -> None:
        seen["removed"].append((email, org))

    monkeypatch.setattr(self_signup, "provision_account", provision)
    monkeypatch.setattr(login, "resolve_identity_for_email", resolve)
    monkeypatch.setattr(jit, "accounts_naming", AsyncMock(return_value=[]))
    monkeypatch.setattr(jit, "registry_row", AsyncMock(return_value=None))
    monkeypatch.setattr(org_admins, "is_admin", AsyncMock(return_value=False))
    monkeypatch.setattr(org_admins, "grant", grant)
    monkeypatch.setattr(org_admins, "revoke", revoke)
    monkeypatch.setattr(tenancy, "ensure_held", AsyncMock())
    monkeypatch.setattr(identity_index, "removed", removed)
    return seen


def _admits(monkeypatch: pytest.MonkeyPatch, *, owner: bool, held: bool, granted: bool) -> None:
    """The router's `check` answers owner or not; the org holds an account or not; a live
    grant of the org is stored under the email or not."""
    monkeypatch.setattr(identity_index, "owner_admitted", AsyncMock(return_value=owner))

    class Client:
        async def query_one(self, sql: str, params: dict[str, Any]) -> dict[str, int] | None:
            found = granted if "namespace_grants" in sql else held
            return {"x": 1} if found else None

    monkeypatch.setattr(jit, "get_client", Client)


async def test_a_personal_orgs_owner_gets_its_first_account_and_admin_row(
    monkeypatch: pytest.MonkeyPatch, personal_jit: dict[str, Any]
) -> None:
    _admits(monkeypatch, owner=True, held=False, granted=False)
    out = await jit.jit_provision_for_email("Bob@Acme.com", platform_org="u-abcdefghijkl")
    account = personal_jit["account"]
    assert out is not None and out[1] == "u-abcdefghijkl"
    assert account["org"] == "u-abcdefghijkl" and account["index_role"] == "owner"
    assert account["contact_email"] == "bob@acme.com" and account["tags"] == [jit.JIT_TAG]
    assert personal_jit["granted"] == [("u-abcdefghijkl", account["namespace"])]
    assert personal_jit["resolved_in"] == "u-abcdefghijkl"


async def test_an_invitation_admits_a_member_with_no_admin_row(
    monkeypatch: pytest.MonkeyPatch, personal_jit: dict[str, Any]
) -> None:
    _admits(monkeypatch, owner=True, held=True, granted=True)  # the org holds an account
    assert await jit.jit_provision_for_email("bob@acme.com", platform_org="acme") is not None
    assert personal_jit["account"]["index_role"] == "member"
    assert personal_jit["granted"] == []


async def test_a_member_row_alone_admits_nobody_and_its_row_is_removed(
    monkeypatch: pytest.MonkeyPatch, personal_jit: dict[str, Any]
) -> None:
    _admits(monkeypatch, owner=False, held=True, granted=False)
    assert await jit.jit_provision_for_email("bob@acme.com", platform_org="acme") is None
    assert personal_jit["account"] == {}
    assert personal_jit["removed"] == [("bob@acme.com", "acme")]


async def test_an_owners_failed_account_write_revokes_its_admin_row(
    monkeypatch: pytest.MonkeyPatch, personal_jit: dict[str, Any]
) -> None:
    _admits(monkeypatch, owner=True, held=False, granted=False)
    monkeypatch.setattr(
        self_signup, "provision_account", AsyncMock(side_effect=BackendUnavailableError("x"))
    )
    with pytest.raises(login.SignInUnavailable):
        await jit.jit_provision_for_email("bob@acme.com", platform_org="u-abcdefghijkl")
    assert personal_jit["revoked"] == personal_jit["granted"] != []


async def test_under_personal_nothing_is_placed_in_the_jit_org(
    monkeypatch: pytest.MonkeyPatch, personal_jit: dict[str, Any]
) -> None:
    monkeypatch.setattr(settings, "oidc_jit_provision", True)
    monkeypatch.setattr(settings, "oidc_jit_org", "acme")
    assert await jit.jit_provision_for_email("bob@acme.com") is None
    assert personal_jit["account"] == {}
    await jit.finish_unfinished_account("bob@acme.com")  # reads nothing either
    jit.accounts_naming.assert_not_awaited()  # type: ignore[attr-defined]
