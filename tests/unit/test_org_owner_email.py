"""Onboarding by mail (docs/architecture/cells.md, "Owner claims"): org.create and a reissue
that name an `owner_email` bind the owner claim to it, mail it there once and answer none.
The binding is read from the claim's hash, so the landing and both redeems admit a bound
claim only with its email, whatever made it. The org keeps the address, which a sign-up's
verified email sets too, and after that only an org admin of the org changes it
(`org.owner.set`): through the router from the org's own cell, or with no router in
ClickHouse's directory, whose tombstone blanks it. A real ClickHouse runs the create and
the redeem in tests/integration/test_org_owner_claims_ch.py."""

from __future__ import annotations

import asyncio
import dataclasses
from datetime import datetime
from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.auth import local_orgs, org_claims
from server.core.errors import (
    AuthInsufficientError,
    BackendUnavailableError,
    OrgExistsError,
    PreconditionFailedError,
    ValidationError,
)
from server.identity.api.models_org import OrgCreateInput, OrgUpdateInput
from server.identity.api.models_org_owner import OrgOwnerGetInput, OrgOwnerSetInput
from server.identity.app import mail, org_owner
from server.identity.app import orgs as handlers
from server.operations.base import Role
from tests.unit.principals import acting_as, principal
from tests.unit.test_configured_org_directory import _Tables, tables
from tests.unit.test_org_owner_claims import (
    ADMIN,
    _Accounts,
    _Cell,
    _client,
    _Directory,
    _Names,
    cell_writes,
    directory,
    identities,
    names,
    no_failed_counts,
    password_redeem,
)

__all__ = [  # fixtures
    "cell_writes",
    "directory",
    "identities",
    "names",
    "no_failed_counts",
    "password_redeem",
    "tables",
]


class _Mailer:
    """`mail.send_owner_claim`: each mail it was handed, and whether the server took it."""

    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []
        self.takes = True

    async def send(self, to: str, *, org: str, claim: str, url: str, expires_at: datetime) -> bool:
        self.sent.append({"to": to, "org": org, "claim": claim, "url": url, "until": expires_at})
        return self.takes


@pytest.fixture
def mailer(monkeypatch: pytest.MonkeyPatch) -> _Mailer:
    fake = _Mailer()
    monkeypatch.setattr(mail, "can_send", lambda: True)
    monkeypatch.setattr(mail, "send_owner_claim", fake.send)
    return fake


def _org_admin(org: str = "acme", **fields: Any) -> Any:
    auth = principal(
        Role.ORG_ADMIN, org=org, namespaces=("ann",), subject="ann", service_account=False
    )
    return dataclasses.replace(auth, **fields)


# -- org.create and the reissue ---------------------------------------------------------------


async def test_an_owner_email_create_mails_its_bound_claim_once_and_answers_none(
    directory: _Directory, mailer: _Mailer
) -> None:
    with acting_as(ADMIN):
        made = await handlers.handle_create(OrgCreateInput(name="acme", owner_email=" Ann@X.com"))
    assert made.owner_claim == "" and made.claim_url == "https://loom.example/org/claim"
    [sent] = mailer.sent
    assert (sent["to"], sent["org"], sent["url"]) == ("ann@x.com", "acme", made.claim_url)
    assert sent["until"].isoformat() == made.owner_claim_expires_at
    assert directory.rows["acme"]["owner_email"] == "ann@x.com"
    found = await directory.claimable("acme")
    assert found is not None and found.origin == "admin"
    assert found.bound_email(sent["claim"], "ann@x.com") == "ann@x.com"
    assert found.bound_email(sent["claim"]) is None
    assert found.bound_email(sent["claim"], "bob@x.com") is None


async def test_a_reissue_with_owner_email_binds_and_mails_its_claim_and_keeps_the_address(
    directory: _Directory, mailer: _Mailer
) -> None:
    with acting_as(ADMIN):
        made = await handlers.handle_create(OrgCreateInput(name="acme"))
        reissued = await handlers.handle_update(
            OrgUpdateInput(
                name="acme", version=1, reissue_owner_claim=True, owner_email="bob@x.com"
            )
        )
    assert made.owner_claim and reissued.owner_claim == ""
    assert reissued.owner_claim_version == 2
    [sent] = mailer.sent
    found = await directory.claimable("acme")
    assert found is not None and found.bound_email(sent["claim"], "bob@x.com") == "bob@x.com"
    assert not found.admits(sent["claim"]) and not found.admits(made.owner_claim)
    assert directory.rows["acme"]["owner_email"] == ""  # the reissue binds, the row keeps
    # An unbound claim admits with no email, and with any email posted beside it.
    with acting_as(ADMIN):
        again = await handlers.handle_update(
            OrgUpdateInput(name="acme", version=2, reissue_owner_claim=True)
        )
    found = await directory.claimable("acme")
    assert found is not None and again.owner_claim
    assert found.bound_email(again.owner_claim) == ""
    assert found.bound_email(again.owner_claim, "cy@x.com") == ""
    assert len(mailer.sent) == 1


async def test_an_owner_email_is_refused_before_any_write_without_mail_or_an_address(
    directory: _Directory, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(mail, "can_send", lambda: False)
    with acting_as(ADMIN):
        with pytest.raises(PreconditionFailedError, match="sends no mail") as refused:
            await handlers.handle_create(OrgCreateInput(name="acme", owner_email="ann@x.com"))
        assert refused.value.extra["reason"] == "no_mail"
        with pytest.raises(ValidationError, match="one plain email address"):
            await handlers.handle_create(OrgCreateInput(name="acme", owner_email="ann at x"))
        assert directory.rows == {}
        await handlers.handle_create(OrgCreateInput(name="acme"))
        with pytest.raises(ValidationError, match="goes with reissue_owner_claim"):
            await handlers.handle_update(
                OrgUpdateInput(name="acme", version=1, display_name="A", owner_email="a@x.com")
            )
        with pytest.raises(PreconditionFailedError, match="sends no mail"):
            await handlers.handle_update(
                OrgUpdateInput(
                    name="acme", version=1, reissue_owner_claim=True, owner_email="a@x.com"
                )
            )
    assert directory.rows["acme"]["owner_claim_version"] == 1


async def test_a_claim_mail_not_taken_answers_503_and_the_resent_create_mails_it_again(
    directory: _Directory, mailer: _Mailer
) -> None:
    mailer.takes = False
    with acting_as(ADMIN), pytest.raises(BackendUnavailableError, match="did not take"):
        await handlers.handle_create(OrgCreateInput(name="acme", owner_email="ann@x.com"))
    mailer.takes = True
    with acting_as(ADMIN):
        again = await handlers.handle_create(OrgCreateInput(name="acme", owner_email="ann@x.com"))
        # Another owner address is another request.
        with pytest.raises(OrgExistsError):
            await handlers.handle_create(OrgCreateInput(name="acme", owner_email="bob@x.com"))
    assert again.owner_claim == "" and len(mailer.sent) == 2
    assert mailer.sent[0]["claim"] == mailer.sent[1]["claim"]


def test_the_audit_rows_say_an_owner_address_was_named_and_leave_it_out() -> None:
    created = handlers.audit_subject(OrgCreateInput(name="acme", owner_email="ann@x.com"), {})
    assert created == {"name": "acme", "display_name": "", "owner_email": True}
    plain = handlers.audit_subject(OrgUpdateInput(name="acme", version=1, display_name="A"), {})
    assert plain["owner_email"] is False
    changing = OrgOwnerSetInput(org="acme", owner_email="ann@x.com")
    answer = {"org": "acme", "owner_email": "ann@x.com", "changed": True}
    assert org_owner.audit_subject(changing, answer) == {"org": "acme", "changed": True}


def test_the_request_hash_covers_the_owner_address_trimmed_and_lowercased() -> None:
    from server.core import org_names

    plain = org_names.request_hash("acme", "Acme", "admin")
    owned = org_names.request_hash("acme", "Acme", "admin", "", " Ann@x.com")
    assert owned != plain and owned == org_names.request_hash(
        "acme", "Acme", "admin", "", "ann@x.com"
    )
    # A nonce and an owner address never hash alike.
    assert org_names.request_hash("acme", "Acme", "admin", "ann@x.com") != owned


# -- the landing and the redeems --------------------------------------------------------------


async def _mailed_claim(email: str = "ann@x.com") -> str:
    _row, claim = await org_claims.create("acme", "Acme", "admin", "actor", email=email)
    return claim


def test_a_bound_claim_passes_the_landing_only_with_its_email(
    directory: _Directory, no_failed_counts: None
) -> None:
    claim = asyncio.run(_mailed_claim())
    client = _client()
    form = {"org": "acme", "claim": claim}
    assert client.post("/org/claim", data=form).status_code == 404
    assert client.post("/org/claim", data={**form, "email": "bob@x.com"}).status_code == 404
    page = client.post("/org/claim", data={**form, "email": "Ann@x.com"})
    assert page.status_code == 200 and 'name="email" value="Ann@x.com"' in page.text
    assert "claimed for Ann@x.com" in page.text and 'name="contact_email"' not in page.text


def test_a_password_redeem_of_a_bound_claim_needs_its_email_and_makes_it_the_contact(
    directory: _Directory, cell_writes: _Cell, no_failed_counts: None, password_redeem: None
) -> None:
    claim = asyncio.run(_mailed_claim())
    form = {
        "org": "acme",
        "claim": claim,
        "namespace": "ann",
        "password": "a long password 1",
        "contact_email": "other@x.com",
    }
    client = _client()
    assert client.post("/org/claim/redeem", data=form).status_code == 404
    assert cell_writes.accounts == [] and "/claimed" not in directory.calls
    page = client.post("/org/claim/redeem", data={**form, "email": "ann@x.com"})
    assert page.status_code == 200, page.text
    [account] = cell_writes.accounts
    assert (account["subject"], account["contact_email"]) == ("ann", "ann@x.com")
    assert cell_writes.admins == {("acme", "ann"): True}


async def test_an_idp_redeem_of_a_bound_claim_needs_its_email(
    directory: _Directory, cell_writes: _Cell, identities: _Accounts, names: _Names
) -> None:
    claim = await _mailed_claim()
    pending = {"org": "acme", "claim": claim, "claim_email": ""}
    assert (await org_claims.finish_oidc(pending, "ann@x.com", "")).status_code == 404
    pending["claim_email"] = "ann@x.com"
    assert (await org_claims.finish_oidc(pending, "bob@x.com", "")).status_code == 403
    assert cell_writes.accounts == []
    assert (await org_claims.finish_oidc(pending, "ANN@x.com", "")).status_code == 200


# -- the org's owner address ------------------------------------------------------------------


async def test_org_owner_set_changes_the_address_through_the_router_from_the_orgs_cell(
    directory: _Directory, mailer: _Mailer
) -> None:
    with acting_as(ADMIN):
        await handlers.handle_create(OrgCreateInput(name="acme", owner_email="ann@x.com"))
    with acting_as(_org_admin()):
        got = await org_owner.handle_get(OrgOwnerGetInput(org="acme"))
        assert got.owner_email == "ann@x.com"
        changed = await org_owner.handle_set(OrgOwnerSetInput(org="acme", owner_email=" New@X.com"))
    assert changed.owner_email == "new@x.com" == directory.rows["acme"]["owner_email"]
    assert changed.changed
    assert directory.calls[-1] == "/owner"
    assert directory.bodies[-1]["owner_email"] == "new@x.com"
    assert directory.bodies[-1]["actor"].endswith("ann")
    # On a cell the org is not placed on, nothing is sent: the change goes to its cell.
    directory.rows["acme"]["cell"] = "c2"
    with acting_as(_org_admin()), pytest.raises(PreconditionFailedError) as refused:
        await org_owner.handle_set(OrgOwnerSetInput(org="acme", owner_email="cy@x.com"))
    assert refused.value.extra["reason"] == "cell" and directory.calls[-1] == "/get"


@pytest.mark.parametrize(
    "caller",
    [
        "another org",
        "every org",
        "a platform admin of another org",
        "third-party session",
        "scoped",
    ],
)
async def test_only_an_org_admin_of_the_org_signed_in_itself_sets_its_owner_address(
    directory: _Directory, mailer: _Mailer, caller: str
) -> None:
    auth = {
        "another org": _org_admin(org="globex"),
        "every org": _org_admin(org="*"),
        "a platform admin of another org": principal(Role.PLATFORM_ADMIN, org="ops"),
        "third-party session": _org_admin(session_id="client-session"),
        "scoped": _org_admin(ns_roles=(("ann", "admin"),)),
    }[caller]
    with acting_as(ADMIN):
        await handlers.handle_create(OrgCreateInput(name="acme", owner_email="ann@x.com"))
    with acting_as(auth), pytest.raises(AuthInsufficientError):
        await org_owner.handle_set(OrgOwnerSetInput(org="acme", owner_email="evil@x.com"))
    assert directory.rows["acme"]["owner_email"] == "ann@x.com"
    assert "/owner" not in directory.calls


async def test_org_owner_set_refuses_an_address_that_is_not_one(
    directory: _Directory, mailer: _Mailer
) -> None:
    with acting_as(ADMIN):
        await handlers.handle_create(OrgCreateInput(name="acme"))
    with acting_as(_org_admin()), pytest.raises(ValidationError):
        await org_owner.handle_set(OrgOwnerSetInput(org="acme", owner_email="ann at x"))
    assert directory.rows["acme"]["owner_email"] == ""


# -- with no router: ClickHouse's directory ---------------------------------------------------


async def test_with_no_router_the_row_keeps_the_address_until_its_tombstone(
    tables: _Tables, mailer: _Mailer, monkeypatch: pytest.MonkeyPatch
) -> None:
    with acting_as(ADMIN):
        await handlers.handle_create(OrgCreateInput(name="acme", owner_email="ann@x.com"))
    [sent] = mailer.sent
    assert (await local_orgs.get("acme"))["owner_email"] == "ann@x.com"
    found = await local_orgs.claimable("acme")
    assert found is not None and found.bound_email(sent["claim"], "ann@x.com") == "ann@x.com"
    assert not found.admits(sent["claim"])
    with acting_as(_org_admin()):
        first = await org_owner.handle_set(OrgOwnerSetInput(org="acme", owner_email="new@x.com"))
        writes = len(tables.inserts[local_orgs.TABLE])
        # The address already set writes nothing.
        again = await org_owner.handle_set(OrgOwnerSetInput(org="acme", owner_email="NEW@x.com"))
        got = await org_owner.handle_get(OrgOwnerGetInput(org="acme"))
    assert first.changed and not again.changed
    assert got.owner_email == "new@x.com" and len(tables.inserts[local_orgs.TABLE]) == writes
    [(event, kw)] = [(e, kw) for e, kw in tables.audited if e == "org.owner_set"]
    assert "new@x.com" not in str(kw)
    # A sign-up stores its verified email as the owner address.
    monkeypatch.setattr(local_orgs, "in_use", AsyncMock(return_value=False))
    await org_claims.create("beta", "Beta", "self_service", "sign-up", email="Bo@x.com", nonce="n")
    assert (await local_orgs.get("beta"))["owner_email"] == "bo@x.com"
    # The deletion's tombstone keeps no address.
    acme = max(
        (r for r in tables.inserts[local_orgs.TABLE] if r["org"] == "acme"),
        key=lambda r: r["version"],
    )
    tables.inserts[local_orgs.TABLE].append(
        {**acme, "state": "deleting", "version": acme["version"] + 1}
    )
    assert (await local_orgs.mark_deleted("acme"))["owner_email"] == ""
