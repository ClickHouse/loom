"""An org admin's group consent, on the stores a server uses, through the real routes in
this process: the bot exchanges a person assertion for a member of the group and reads as
them with no approval page; an unknown address, a person outside the group and a member
who opted out are refused alike; a member who leaves the group is refused at their next
request; a member's opt-out and the admin's revoke end the tokens issued; and the admin
ops answer as for a missing bot or consent to anyone without the reach."""

from __future__ import annotations

import time
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import jwt as pyjwt
import pytest

from tests.integration._delegation import World, key_proof, stored_now
from tests.integration._delegation import call_op as _op
from tests.integration._delegation import world as world  # the fixture
from tests.integration._resources import grant_rows, unique_org
from tests.integration.test_delegation_tokens import ISSUER, _grant_ada, _keyed_bot, _search
from tests.integration.test_delegation_tokens import served as served  # the fixture

pytestmark = pytest.mark.asyncio

JWT = "urn:ietf:params:oauth:token-type:jwt"


def _admin(w: World, org: str = "") -> str:
    """An org admin of the world's org (or `org`) on their own sign-in."""
    return str(
        w.mint(
            org=org or w.org,
            namespaces=["*"],
            roles=["org_admin"],
            subject=f"lead-{uuid.uuid4().hex[:6]}@example.com",
            is_service_account=False,
        )
    )


async def _group(w: World, members: list[str], group: str = "") -> str:
    """A group of the world's org holding `members`; its id."""
    from server.identity.app import scim_groups

    gid = group or f"team-{uuid.uuid4().hex[:6]}"
    row = scim_groups.group_row(w.org, gid, display_name=gid, external_id="", members=members)
    await scim_groups._write(row, event="scim.group_changed", actor="sa:test")
    return gid


def _until(days: int = 7) -> str:
    return (datetime.now(UTC) + timedelta(days=days)).isoformat()


async def _set(w: World, bearer: str, bot: str, group: str, **body: Any) -> Any:
    return await _op(
        w,
        bearer,
        "delegation.admin_consent.set",
        {"org": w.org, "bot": bot, "group": group, "expires_at": _until(), **body},
    )


async def _revoke_admin(w: World, bearer: str, bot: str, group: str, org: str = "") -> Any:
    return await _op(
        w,
        bearer,
        "delegation.admin_consent.revoke",
        {"org": org or w.org, "bot": bot, "group": group},
    )


def _person_assertion(bot: str, key: str, email: str) -> str:
    now = int(time.time())
    claims = {
        "iss": bot,
        "sub": email,
        "aud": f"{ISSUER}/oauth/token",
        "iat": now,
        "exp": now + 60,
        "jti": uuid.uuid4().hex,
    }
    return pyjwt.encode(claims, key, algorithm="ES256", headers={"typ": "loom-person+jwt"})


async def _member_exchange(w: World, bot: str, key: str, email: str, **extra: str) -> Any:
    form = {
        "grant_type": "urn:ietf:params:oauth:grant-type:token-exchange",
        "client_id": bot,
        "subject_token": _person_assertion(bot, key, email),
        "subject_token_type": JWT,
        "actor_token": key_proof(bot, key),
        "actor_token_type": JWT,
        **extra,
    }
    return await w.client.post("/oauth/token", data=form)


async def _consented(w: World) -> tuple[str, str, str, str]:
    """A keyed bot, a group holding ada, the admin's group consent for it and ada's grant
    on the ordinary namespace: (bot, key, group, consent id)."""
    bot = f"desk{uuid.uuid4().hex[:6]}x"
    key = await _keyed_bot(w, bot)
    group = await _group(w, [w.ada])
    await _grant_ada(w, w.ordinary)
    r = await _set(w, _admin(w), bot, group)
    assert r.status_code == 200, r.text[:400]
    assert r.json()["created"] is True
    return bot, key, group, str(r.json()["consent"]["consent_id"])


async def test_a_group_consent_lets_the_bot_read_as_a_member_with_no_approval_page(
    world: World,
) -> None:
    from server.auth import consent

    w = world
    bot, key, group, cid = await _consented(w)

    r = await _member_exchange(w, bot, key, w.ada.upper())
    assert r.status_code == 200, r.text[:400]
    token = str(r.json()["access_token"])
    assert "refresh_token" not in r.json()
    claims = pyjwt.decode(token, options={"verify_signature": False})
    assert (claims["sub"], claims["act"], claims["delegation_id"]) == (
        w.ada,
        {"sub": f"sa:{bot}"},
        cid,
    )
    assert claims["delegation_group"] == group
    assert claims["parents"] == [cid, consent.opt_out_id(w.org, bot, w.ada)]
    assert (await _search(w, token, w.ordinary)).status_code == 200
    # Never past the namespaces ada holds: the bot reads the restricted one, she does not.
    assert (await _search(w, token, w.restricted)).status_code != 200


async def test_an_unknown_address_a_non_member_and_an_opted_out_member_are_refused_alike(
    world: World,
) -> None:
    w = world
    bot, key, group, cid = await _consented(w)
    session = w.session(w.ada)
    opted = await _op(w, session, "delegation.revoke", {"org": w.org, "consent_id": cid})
    assert opted.status_code == 200, opted.text[:400]
    assert (opted.json()["revoked"], opted.json()["opted_out"]) == (False, True)

    answers = [
        await _member_exchange(w, bot, key, f"nobody-{uuid.uuid4().hex[:6]}@example.com"),
        await _member_exchange(w, bot, key, w.bob),
        await _member_exchange(w, bot, key, w.ada),
    ]
    assert {a.status_code for a in answers} == {400}
    assert len({a.text for a in answers}) == 1, [a.text for a in answers]
    assert answers[0].json()["reason"] == "delegation_required"
    # The group consent still covers everyone else in the group.
    listed = await _op(w, _admin(w), "delegation.admin_consent.list", {"org": w.org, "bot": bot})
    assert [c["consent_id"] for c in listed.json()["consents"]] == [cid]


async def test_a_member_who_leaves_the_group_is_refused_at_their_next_request(
    world: World,
) -> None:
    w = world
    bot, key, group, _ = await _consented(w)
    r = await _member_exchange(w, bot, key, w.ada)
    assert r.status_code == 200, r.text[:400]
    token = str(r.json()["access_token"])
    assert (await _search(w, token, w.ordinary)).status_code == 200

    await _group(w, [w.bob], group=group)
    gone = await _search(w, token, w.ordinary)
    assert gone.status_code == 401, gone.text[:300]
    again = await _member_exchange(w, bot, key, w.ada)
    assert (again.status_code, again.json()["reason"]) == (400, "delegation_required")


async def test_an_opt_out_and_the_admins_revoke_end_the_tokens_issued(world: World) -> None:
    from server.auth import revocation

    w = world
    bot, key, group, cid = await _consented(w)
    await _group(w, [w.ada, w.bob], group=group)
    ada = str((await _member_exchange(w, bot, key, w.ada)).json()["access_token"])

    opted = await _op(w, w.session(w.ada), "delegation.revoke", {"org": w.org, "consent_id": cid})
    assert opted.json()["opted_out"] is True, opted.text[:400]
    await revocation.refresh()
    assert (await _search(w, ada, w.ordinary)).status_code == 401
    own = await _op(w, w.session(w.ada), "delegation.list", {"org": w.org, "scope": "own"})
    [row] = [x for x in own.json()["delegations"] if x["bot"] == bot]
    assert (row["kind"], row["group"], row["opted_out"]) == ("admin_group", group, True)

    await _grant_bob(w)
    r = await _member_exchange(w, bot, key, w.bob)
    assert r.status_code == 200, r.text[:400]
    bob = str(r.json()["access_token"])
    ended = await _revoke_admin(w, _admin(w), bot, group)
    assert ended.status_code == 200 and ended.json()["revoked"] is True, ended.text[:400]
    await revocation.refresh()
    assert (await _search(w, bob, w.ordinary)).status_code == 401
    after = await _member_exchange(w, bot, key, w.bob)
    assert (after.status_code, after.json()["reason"]) == (400, "delegation_required")
    twice = await _revoke_admin(w, _admin(w), bot, group)
    assert twice.json()["revoked"] is False


async def _grant_bob(w: World) -> None:
    row = {
        "org": w.org,
        "namespace": w.ordinary,
        "subject": w.bob,
        "role": "writer",
        "granted_at": stored_now(),
        "granted_by": "owner@example.com",
        "revoked_at": None,
        "version": 1,
        "status": "active",
    }
    await grant_rows(w.ch, [row])


async def test_delegation_admin_consent_set_out_of_reach_answers_as_missing(
    world: World,
) -> None:
    """A person who is no org admin is refused; an org admin of another org naming a bot
    of this one is answered as for a bot that does not exist, and nothing is written."""
    w = world
    bot = f"desk{uuid.uuid4().hex[:6]}x"
    await _keyed_bot(w, bot)
    group = await _group(w, [w.ada])

    assert (await _set(w, w.session(w.bob), bot, group)).status_code == 403
    other = unique_org("delegation-other")
    elsewhere = _admin(w, other)
    theirs = await _set(w, elsewhere, bot, group, org=other)
    unknown = await _set(w, elsewhere, f"none{uuid.uuid4().hex[:6]}x", group, org=other)
    assert theirs.status_code == unknown.status_code == 404, theirs.text[:300]
    assert theirs.json()["detail"]["code"] == unknown.json()["detail"]["code"]
    listed = await _op(w, _admin(w), "delegation.admin_consent.list", {"org": w.org, "bot": bot})
    assert listed.json()["consents"] == []


async def test_delegation_admin_consent_revoke_out_of_reach_answers_as_missing(
    world: World,
) -> None:
    """A person who is no org admin is refused, and an org admin of another org ends
    nothing of this one: their revoke answers as for a consent that does not exist."""
    w = world
    bot, key, group, cid = await _consented(w)

    assert (await _revoke_admin(w, w.session(w.bob), bot, group)).status_code == 403
    other = unique_org("delegation-other")
    theirs = await _revoke_admin(w, _admin(w, other), bot, group, org=other)
    assert theirs.status_code == 200 and theirs.json()["revoked"] is False, theirs.text[:300]
    still = await _member_exchange(w, bot, key, w.ada)
    assert still.status_code == 200, still.text[:400]
    assert (
        pyjwt.decode(still.json()["access_token"], options={"verify_signature": False})[
            "delegation_id"
        ]
        == cid
    )


async def test_delegation_admin_consent_list_out_of_reach_answers_as_missing(
    world: World,
) -> None:
    """Only an org admin of the org lists its group consents: another org's admin lists
    none of them, and a person or the bot's own token is refused."""
    w = world
    bot, key, _, _ = await _consented(w)
    other = unique_org("delegation-other")
    theirs = await _op(w, _admin(w, other), "delegation.admin_consent.list", {"org": other})
    assert theirs.status_code == 200, theirs.text[:300]
    assert [c for c in theirs.json()["consents"] if c["bot"] == bot] == []
    for refused in (w.session(w.ada), await w.bot_token(bot)):
        r = await _op(w, refused, "delegation.admin_consent.list", {"org": w.org})
        assert r.status_code == 403, r.text[:300]
    token = (await _member_exchange(w, bot, key, w.ada)).json()["access_token"]
    r = await _op(w, token, "delegation.admin_consent.list", {"org": w.org})
    assert r.status_code == 403, r.text[:300]


async def test_a_group_consent_that_does_not_hold_the_caller_answers_as_an_unknown_id(
    world: World,
) -> None:
    """bob is in no group of the consent: his revoke of its id answers exactly as for an
    id of no consent, opts nobody out and leaves ada served."""
    w = world
    bot, key, group, cid = await _consented(w)
    session = w.session(w.bob)
    theirs = await _op(w, session, "delegation.revoke", {"org": w.org, "consent_id": cid})
    unknown = await _op(
        w, session, "delegation.revoke", {"org": w.org, "consent_id": uuid.uuid4().hex}
    )
    assert theirs.status_code == unknown.status_code == 404, theirs.text[:300]
    assert theirs.json()["detail"]["code"] == unknown.json()["detail"]["code"]
    own = await _op(w, session, "delegation.list", {"org": w.org, "scope": "own"})
    assert [r for r in own.json()["delegations"] if r["bot"] == bot] == []
    assert (await _member_exchange(w, bot, key, w.ada)).status_code == 200
