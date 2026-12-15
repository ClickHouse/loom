"""Who the outside-grant rule counts as inside, read on ClickHouse
(server/identity/app/org_rule_readers.py, server/identity/store/grants.py).

The rule: a live account or service account of the org is inside; a live platform_admin
service account that wields the role is inside; a principal that can no longer
authenticate is ignored; a live principal of another org isolates; a subject nobody
holds stays outside. Each case shows the attack and the legitimate case beside it, so
the rule neither fails open nor refuses the org's own people.

An account is a row an account writer made (a login: `contact_email` or `password_hash`).
A namespace registered for an owner is not one, whatever `owner_email` its caller wrote.
The creator of a code index is read from its registration, not from the grant they hold.
"""

from __future__ import annotations

import time
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from server.core.repo_base import _default_client
from server.identity.app import org_rule_readers
from server.identity.store import grants as grants_repo
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio

NS = "code-widgets"
CREATOR = "maker@acme.test"
INSIDER = "alice@acme.test"
OUTSIDER = "bob@other.test"
# The registration, and a grant dated before and after it.
BORN = datetime(2026, 12, 1, 12, 0, 0)
BEFORE = BORN - timedelta(seconds=1)
AFTER = BORN + timedelta(minutes=5)


class Org:
    def __init__(self, name: str) -> None:
        self.name = name
        self.other = f"{name}-other"


@pytest.fixture
async def org(ch_client: Any, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Org]:
    client = _default_client()
    await client.connect()  # type: ignore[attr-defined]
    monkeypatch.setattr("server.core.ch.get_client", lambda: client)
    name = unique_org("grant-dir")
    world = Org(name)
    try:
        yield world
    finally:
        for table in (
            "loom.namespaces",
            "loom.service_accounts",
            "loom.namespace_grants",
            "loom.code_repos",
        ):
            for o in (world.name, world.other):
                await client.execute(
                    f"ALTER TABLE {table} DELETE WHERE org = {{o:String}}", params={"o": o}
                )
        org_rule_readers.drop(None)


def _now() -> datetime:
    return datetime.now(UTC).replace(microsecond=0, tzinfo=None)


async def account(
    o: str, owner: str, *, active: bool = True, login: bool = True, namespace: str | None = None
) -> None:
    """A person's account row, or (`login` false) a namespace registered for `owner`: no
    login, which is all a caller of `namespace.register` can write."""
    now = _now()
    await _default_client().insert(
        "loom.namespaces",
        [
            {
                "org": o,
                "namespace": namespace or owner.split("@", 1)[0],
                "owner_email": owner,
                "contact_email": owner if login else "",
                "password_hash": "",
                "active": active,
                "created_at": now,
                "updated_at": now,
                "released_aliases": [],
            }
        ],
    )


async def service_account(o: str, subject: str, **fields: Any) -> None:
    await _default_client().insert(
        "loom.service_accounts",
        [
            {
                "org": o,
                "name": subject.split(":", 1)[1],
                "sa_subject": subject,
                "created_by": INSIDER,
                "created_at": _now(),
                "version": time.time_ns(),
                **fields,
            }
        ],
    )


async def grant(
    o: str, subject: str, *, role: str = "admin", by: str = INSIDER, at: datetime = AFTER
) -> None:
    await grants_repo.insert_row(
        {
            "org": o,
            "namespace": NS,
            "subject": subject,
            "role": role,
            "status": "active",
            "granted_at": at,
            "granted_by": by,
            "revoked_at": None,
            "version": time.time_ns(),
        }
    )


async def registered(o: str, *, by: str = CREATOR, kind: str = "page") -> None:
    await _default_client().insert(
        "loom.code_repos",
        [
            {
                "org": o,
                "namespace": NS,
                "repo": "acme/widgets",
                "git_remote": "https://git.example/acme/widgets.git",
                "git_branch": "main",
                "row_kind": kind,
                "created_by": by,
                "created_at": BORN,
                "updated_at": BORN,
                "version": time.time_ns(),
            }
        ],
    )


async def outside(o: str) -> bool:
    return await org_rule_readers.outside_grant(o, NS)


# --- a grant someone gave themselves --------------------------------------------------


async def test_the_creators_own_grant_is_not_outside_though_the_directory_cannot_place_them(
    org: Org,
) -> None:
    await registered(org.name)
    await grant(org.name, CREATOR, by=CREATOR, at=BEFORE)
    assert await grants_repo.org_principals(org.name, [CREATOR]) == set()
    assert not await outside(org.name)


@pytest.mark.parametrize("outsider", ["live-account", "never-existed"])
async def test_an_outsider_an_insider_made_admin_stays_outside_after_granting_themselves(
    org: Org, outsider: str
) -> None:
    """An insider makes O an admin and the branch isolates; O grants `admin` to
    themselves, which stamps `granted_by` with O. The grant is not the creator's, so it
    still isolates."""
    subject = OUTSIDER
    if outsider == "live-account":
        await account(org.other, OUTSIDER)
    if outsider == "never-existed":
        subject = "ghost@nowhere.test"
    await registered(org.name)
    await grant(org.name, CREATOR, by=CREATOR, at=BEFORE)
    await grant(org.name, subject, by=INSIDER, at=AFTER)
    assert await outside(org.name)
    await grant(org.name, subject, by=subject, at=AFTER + timedelta(seconds=30))
    assert await outside(org.name)


async def test_an_outsider_who_takes_the_creator_slot_with_a_set_access_still_isolates(
    org: Org,
) -> None:
    """An outsider admin whose grant is dated after the registration holds no creator
    exemption, whoever the row records (`set_access` keeps the registration's creator)."""
    await account(org.other, OUTSIDER)
    await registered(org.name, by=OUTSIDER)
    await grant(org.name, OUTSIDER, by=OUTSIDER, at=AFTER)
    assert await outside(org.name)


async def test_a_creator_grant_with_no_registration_behind_it_is_judged_by_the_directory(
    org: Org,
) -> None:
    """An operator's entry, or a maintainer's access row, names no creator."""
    await grant(org.name, CREATOR, by=CREATOR, at=BEFORE)
    assert await outside(org.name)
    await registered(org.name, kind="access")
    assert await outside(org.name)


async def test_the_creator_grant_beside_a_placed_insider_and_an_outsider(org: Org) -> None:
    """The creator is exempt, a placed insider is inside, and the outsider alone isolates:
    removing the outsider's grant returns the branch."""
    await account(org.name, INSIDER)
    await registered(org.name)
    await grant(org.name, CREATOR, by=CREATOR, at=BEFORE)
    await grant(org.name, INSIDER, role="writer")
    assert not await outside(org.name)
    await grant(org.name, OUTSIDER, role="viewer")
    assert await outside(org.name)


# --- owner_email is whatever the registering caller wrote -----------------------------


async def test_a_namespace_registered_for_an_outsiders_email_does_not_place_them_inside(
    org: Org,
) -> None:
    await account(org.other, OUTSIDER)
    await account(org.name, OUTSIDER, login=False, namespace="planted")
    await grant(org.name, OUTSIDER, role="viewer")
    assert await grants_repo.org_principals(org.name, [OUTSIDER]) == set()
    assert await outside(org.name)


async def test_a_namespace_registered_for_a_subject_nobody_holds_does_not_place_it_inside(
    org: Org,
) -> None:
    await account(org.name, "ghost@nowhere.test", login=False, namespace="planted")
    await grant(org.name, "ghost@nowhere.test", role="viewer")
    assert await outside(org.name)


async def test_an_account_of_the_org_is_inside_by_login_or_by_password(org: Org) -> None:
    now = _now()
    await account(org.name, INSIDER)
    await _default_client().insert(
        "loom.namespaces",
        [
            {
                "org": org.name,
                "namespace": "carol",
                "owner_email": "carol",
                "contact_email": "",
                "password_hash": "$argon2id$stub",
                "active": True,
                "created_at": now,
                "updated_at": now,
                "released_aliases": [],
            }
        ],
    )
    assert await grants_repo.org_principals(org.name, [INSIDER, "Carol"]) == {INSIDER, "carol"}
    await grant(org.name, INSIDER, role="viewer")
    await grant(org.name, "carol", role="viewer")
    assert not await outside(org.name)


# --- a retired principal is read from its own state -----------------------------------


async def test_a_soft_deleted_namespace_does_not_retire_a_principal_that_can_still_sign_in(
    org: Org,
) -> None:
    """An external subject owns only a soft-deleted namespace here: that row says nothing
    about whether they authenticate, so their grant still isolates."""
    await account(org.name, OUTSIDER, active=False, login=False, namespace="gone")
    await grant(org.name, OUTSIDER, role="viewer")
    assert await outside(org.name)


async def test_a_deactivated_account_is_retired_and_its_grant_is_ignored(org: Org) -> None:
    await account(org.name, INSIDER)
    await account(org.other, "carol@other.test", active=False)
    await grant(org.name, INSIDER, role="viewer")
    await grant(org.name, "carol@other.test", role="viewer")
    assert not await outside(org.name)


async def test_one_live_account_anywhere_keeps_a_deactivated_one_outside(org: Org) -> None:
    """Deactivated here and live in another org: the person can still sign in there."""
    await account(org.name, "erin@other.test", active=False)
    await account(org.other, "erin@other.test")
    await grant(org.name, "erin@other.test", role="viewer")
    assert await outside(org.name)


async def test_a_revoked_or_expired_service_account_is_ignored_and_a_live_one_of_another_org_is_not(
    org: Org,
) -> None:
    past = _now() - timedelta(hours=1)
    await service_account(org.name, "sa:acme-revoked", revoked_at=past)
    await service_account(org.other, "sa:other-lapsed", expires_at=past)
    for subject in ("sa:acme-revoked", "sa:other-lapsed"):
        await grant(org.name, subject, role="viewer")
    assert not await outside(org.name)
    await service_account(org.other, "sa:other-live")
    await grant(org.name, "sa:other-live", role="viewer")
    assert await outside(org.name)


# --- platform_admin counts only where the token wields it -----------------------------


async def test_a_scoped_or_derived_platform_admin_service_account_of_another_org_is_outside(
    org: Org,
) -> None:
    """The org rule admits `platform_admin` only on a token whose principal wields it: an
    unscoped one made from no other token (`AuthorizationClaims.wielded_roles`)."""
    await service_account(org.other, "sa:ops-root", roles=["platform_admin"])
    await grant(org.name, "sa:ops-root", role="viewer")
    assert not await outside(org.name)
    await service_account(
        org.other, "sa:ops-scoped", roles=["platform_admin"], ns_roles='{"code-x": "viewer"}'
    )
    await grant(org.name, "sa:ops-scoped", role="viewer")
    assert await outside(org.name)


async def test_a_platform_admin_service_account_made_from_another_token_is_outside(
    org: Org,
) -> None:
    await service_account(
        org.other, "sa:ops-child", roles=["platform_admin"], lineage=["sa:ops-root"]
    )
    await grant(org.name, "sa:ops-child", role="viewer")
    assert await outside(org.name)


# --- an SSO account holds its email as the contact, not as the handle -----------------


async def sso_account(o: str, handle: str, email: str, *, password_hash: str = "") -> None:
    """The row `jit.py` writes: a derived login handle in `owner_email`, the email in
    `contact_email`, no password."""
    now = _now()
    await _default_client().insert(
        "loom.namespaces",
        [
            {
                "org": o,
                "namespace": handle,
                "owner_email": handle,
                "contact_email": email,
                "password_hash": password_hash,
                "active": True,
                "created_at": now,
                "updated_at": now,
                "released_aliases": [],
            }
        ],
    )


async def test_an_sso_insider_granted_under_their_email_is_inside(org: Org) -> None:
    await sso_account(org.name, "alice-sso", INSIDER)
    assert await grants_repo.org_principals(org.name, [INSIDER]) == {INSIDER}
    await grant(org.name, INSIDER, role="viewer")
    assert not await outside(org.name)


async def test_an_unverified_contact_email_of_a_password_account_places_nobody(org: Org) -> None:
    await sso_account(org.name, "mallory", OUTSIDER, password_hash="$argon2id$stub")
    assert await grants_repo.org_principals(org.name, [OUTSIDER]) == set()
    await grant(org.name, OUTSIDER, role="viewer")
    assert await outside(org.name)


# --- a verified email of another org's account --------------------------------


async def test_a_live_password_account_of_another_org_linked_there_is_not_retired(
    org: Org,
) -> None:
    """The email of an account of this org that was deactivated is also the verified
    contact of a live password account of another org, linked to SSO in that org. The
    link is read in the account's own org, so the live account keeps the subject from
    being read as retired (and its grant as nobody's)."""
    now = _now()
    erin = "erin@other.test"
    await account(org.name, erin, active=False)
    await _default_client().insert(
        "loom.namespaces",
        [
            {
                "org": org.other,
                "namespace": "erin-b",
                "owner_email": "erin-b",
                "contact_email": erin,
                "password_hash": "$argon2id$stub",
                "active": True,
                "created_at": now,
                "updated_at": now,
                "released_aliases": [],
            }
        ],
    )
    await _default_client().insert(
        "loom.sso_links",
        [
            {
                "email": erin,
                "org": org.other,
                "namespace": "erin-b",
                "linked": 1,
                "linked_by": "self",
                "linked_at": now,
                "version": time.time_ns(),
            }
        ],
    )
    try:
        assert await grants_repo.org_principals(org.name, [erin]) == set()
        await grant(org.name, erin, role="viewer")
        assert await outside(org.name)
    finally:
        await _default_client().execute(
            "ALTER TABLE loom.sso_links DELETE WHERE org = {o:String}", params={"o": org.other}
        )
