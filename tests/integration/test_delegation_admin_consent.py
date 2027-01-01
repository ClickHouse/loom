"""An org admin's group consent, on the stores a server uses, through the real routes in
this process: the bot exchanges a person assertion for a member of the group and reads as
them with no approval page; an unknown address, a person outside the group and a member
who opted out are refused alike; a member who leaves the group is refused at their next
request; a member's opt-out and the admin's revoke end the tokens issued, and a personal
consent still serves a member who opted out; a member's own approval bound to an audience
ends the group's tokens and exchanges for them alone, and once they revoke that consent
the exchange still issues them no group token while the revocation holds; the audit rows
hold ids alone; each admin answer is cut to the admin's view; erasing the admin who
revoked a consent, or the member who opted out, deletes their rows; and the admin ops
answer as for a missing bot or consent to anyone without the reach, and setting and
revoking one are not served on MCP."""

from __future__ import annotations

import json
import time
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import jwt as pyjwt
import pytest
import pytest_asyncio

from server.core.ch import sequential_reads
from tests.integration._delegation import (
    CHALLENGE,
    RETURN,
    World,
    exchange,
    key_proof,
    stored_now,
)
from tests.integration._delegation import call_op as _op
from tests.integration._delegation import world as unlinked_world  # noqa: F401 — the fixture
from tests.integration._resources import grant_rows, unique_org
from tests.integration.test_delegation_consent import _rows
from tests.integration.test_delegation_tokens import (
    ISSUER,
    _grant_ada,
    _keyed_bot,
    _operator,
    _search,
    _tokens,
)
from tests.integration.test_delegation_tokens import served as served  # the fixture

pytestmark = pytest.mark.asyncio

JWT = "urn:ietf:params:oauth:token-type:jwt"


@pytest_asyncio.fixture
async def world(unlinked_world: World) -> World:  # noqa: F811 — the fixture imported above
    """`_delegation.world`, with each person's address linked to their home account as an
    SSO sign-in links it: the exchange finds the person a person assertion names by that
    address (`login.resolve_identity_for_email`), which never reaches a password account
    no link names."""
    from server.auth import sso_links

    w = unlinked_world
    for person in (w.ada, w.bob):
        await sso_links.link(person, [(w.org, w.homes[person])], "test")
    return w


def _admin(w: World, org: str = "", subject: str = "") -> str:
    """An org admin of the world's org (or `org`) on their own sign-in, as `subject`."""
    return str(
        w.mint(
            org=org or w.org,
            namespaces=["*"],
            roles=["org_admin"],
            subject=subject or f"lead-{uuid.uuid4().hex[:6]}@example.com",
            is_service_account=False,
        )
    )


def _as_missing(r: httpx.Response, consent_id: str) -> str:
    """A 404's detail without its request id, the consent id it names read as `<id>`."""
    detail = {k: v for k, v in r.json()["detail"].items() if k != "request_id"}
    return json.dumps(detail, sort_keys=True).replace(consent_id, "<id>")


async def _group(w: World, members: list[str], group: str = "", org: str = "") -> str:
    """A group of the world's org (or `org`) holding `members`; its id."""
    from server.identity.app import scim_groups

    gid = group or f"team-{uuid.uuid4().hex[:6]}"
    held = org or w.org
    row = scim_groups.group_row(held, gid, display_name=gid, external_id="", members=members)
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


async def _consented(w: World, admin: str = "") -> tuple[str, str, str, str]:
    """A keyed bot, a group holding ada, the group consent an org admin (`admin`'s token,
    or a new one) set for it and ada's grant on the ordinary namespace: (bot, key, group,
    consent id)."""
    bot = f"desk{uuid.uuid4().hex[:6]}x"
    key = await _keyed_bot(w, bot)
    group = await _group(w, [w.ada])
    await _grant_ada(w, w.ordinary)
    r = await _set(w, admin or _admin(w), bot, group)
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
    of this one, with a group of their own org (the group is checked first), is answered
    as for a bot that does not exist, and nothing is written."""
    w = world
    bot = f"desk{uuid.uuid4().hex[:6]}x"
    await _keyed_bot(w, bot)
    group = await _group(w, [w.ada])

    assert (await _set(w, w.session(w.bob), bot, group)).status_code == 403
    other = unique_org("delegation-other")
    elsewhere = _admin(w, other)
    theirs_group = await _group(w, ["kim@example.com"], org=other)
    theirs = await _set(w, elsewhere, bot, theirs_group, org=other)
    unknown = await _set(w, elsewhere, f"none{uuid.uuid4().hex[:6]}x", theirs_group, org=other)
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
    none of them, and a person or the bot's own token is refused. The bot's token holds a
    role per namespace and the op names none, so the gate answers it 400
    IDENTITY_INCOMPLETE before any role check."""
    w = world
    bot, key, _, _ = await _consented(w)
    other = unique_org("delegation-other")
    theirs = await _op(w, _admin(w, other), "delegation.admin_consent.list", {"org": other})
    assert theirs.status_code == 200, theirs.text[:300]
    assert [c for c in theirs.json()["consents"] if c["bot"] == bot] == []
    r = await _op(w, w.session(w.ada), "delegation.admin_consent.list", {"org": w.org})
    assert r.status_code == 403, r.text[:300]
    r = await _op(w, await w.bot_token(bot), "delegation.admin_consent.list", {"org": w.org})
    assert r.status_code == 400, r.text[:300]
    assert r.json()["detail"]["code"] == "IDENTITY_INCOMPLETE", r.text[:300]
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
    other = uuid.uuid4().hex
    theirs = await _op(w, session, "delegation.revoke", {"org": w.org, "consent_id": cid})
    unknown = await _op(w, session, "delegation.revoke", {"org": w.org, "consent_id": other})
    # A namespace admin of a namespace the consent names is no person it holds, and no org
    # admin: the same answer.
    keeper = w.mint(
        org=w.org,
        namespaces=[w.ordinary],
        roles=["admin"],
        subject=f"keeper-{uuid.uuid4().hex[:6]}@example.com",
        is_service_account=False,
        session_id=f"s-{uuid.uuid4().hex[:8]}",
        first_party=True,
    )
    kept = await _op(w, keeper, "delegation.revoke", {"org": w.org, "consent_id": cid})
    assert theirs.status_code == unknown.status_code == kept.status_code == 404, theirs.text[:300]
    assert _as_missing(theirs, cid) == _as_missing(unknown, other) == _as_missing(kept, cid)
    own = await _op(w, session, "delegation.list", {"org": w.org, "scope": "own"})
    assert [r for r in own.json()["delegations"] if r["bot"] == bot] == []
    assert (await _member_exchange(w, bot, key, w.ada)).status_code == 200


async def test_a_personal_consent_still_serves_a_member_who_opted_out_of_the_group(
    world: World,
) -> None:
    """ada approved the bot herself and is in its group consent's group: her opt-out ends
    the group's tokens and exchanges, never her own consent's."""
    from server.auth import revocation

    w = world
    bot, key, _, cid = await _consented(w)
    _, grant = await _tokens(w, bot, key)
    opted = await _op(w, w.session(w.ada), "delegation.revoke", {"org": w.org, "consent_id": cid})
    assert opted.json()["opted_out"] is True, opted.text[:400]
    await revocation.refresh()

    own = await exchange(w, bot, key, grant)
    assert own.status_code == 200, own.text[:400]
    token = str(own.json()["access_token"])
    assert "delegation_group" not in pyjwt.decode(token, options={"verify_signature": False})
    assert (await _search(w, token, w.ordinary)).status_code == 200
    member = await _member_exchange(w, bot, key, w.ada)
    assert (member.status_code, member.json()["reason"]) == (400, "delegation_required")


async def test_a_members_own_approval_bound_to_an_audience_ends_the_groups_reads_for_them(
    world: World,
) -> None:
    """ada and bob are in the group a group consent of the bot covers. Once ada approves the
    bot herself for the group's audience alone, the group token issued for her before is
    refused, and a person assertion for her answers as one for an address that names
    nobody, with a link asking for that audience when the bot sends the consent fields;
    bob is still read for through the group. `consent.binding_consent` runs on ClickHouse
    here, for the subject ada's address resolves to."""
    from server.auth import consent, revocation
    from tests.integration.test_delegation_audience import _approved

    w = world
    bot, key, group, _ = await _consented(w)
    await _group(w, [w.ada, w.bob], group=group)
    await _grant_bob(w)
    before = await _member_exchange(w, bot, key, w.ada)
    assert before.status_code == 200, before.text[:400]
    token = str(before.json()["access_token"])
    assert (await _search(w, token, w.ordinary)).status_code == 200

    await _approved(w, bot, [f"group:{group}"])
    await revocation.refresh()
    assert (await _search(w, token, w.ordinary)).status_code == 401
    bound = await _member_exchange(w, bot, key, w.ada)
    unknown = await _member_exchange(w, bot, key, f"nobody-{uuid.uuid4().hex[:6]}@example.com")
    assert (bound.status_code, bound.json()["reason"]) == (400, "delegation_required")
    assert "access_token" not in bound.json() and bound.text == unknown.text
    fields = {"consent_code_challenge": CHALLENGE, "consent_return_url": RETURN}
    linked = await _member_exchange(w, bot, key, w.ada, **fields)
    state = parse_qs(urlsplit(linked.json()["consent_link"]).query)["state"][0]
    assert consent.read_link(state, now=datetime.now(UTC)).audiences == (f"group:{group}",)
    bob = await _member_exchange(w, bot, key, w.bob)
    assert bob.status_code == 200, bob.text[:400]


async def test_a_member_who_revokes_a_consent_bound_to_an_audience_gets_no_group_token_yet(
    world: World,
) -> None:
    """ada approves the bot for the group's audience alone, then revokes that consent: no
    consent of hers binds audiences any more (`consent.binding_consent`), but her opt-out
    id stays revoked until about 21 minutes after the approval. A person assertion for her
    answers as one for an address that names nobody, rather than issue a group token that
    every request would refuse; bob is still read for through the group."""
    from server.auth import consent, revocation
    from tests.integration.test_delegation_audience import _approved

    w = world
    bot, key, group, _ = await _consented(w)
    await _group(w, [w.ada, w.bob], group=group)
    await _grant_bob(w)
    await _approved(w, bot, [f"group:{group}"])
    own = await consent.binding_consent(w.org, bot, [w.ada])
    assert own is not None and own.audiences == (f"group:{group}",), own
    body = {"org": w.org, "consent_id": own.consent_id}
    revoked = await _op(w, w.session(w.ada), "delegation.revoke", body)
    assert revoked.status_code == 200 and revoked.json()["revoked"] is True, revoked.text[:400]
    assert await consent.binding_consent(w.org, bot, [w.ada]) is None
    await revocation.refresh()
    assert revocation.is_revoked(consent.opt_out_id(w.org, bot, w.ada))
    refused = await _member_exchange(w, bot, key, w.ada)
    unknown = await _member_exchange(w, bot, key, f"nobody-{uuid.uuid4().hex[:6]}@example.com")
    assert refused.status_code == 400, refused.text[:400]
    assert refused.json()["reason"] == "delegation_required" and refused.text == unknown.text
    bob = await _member_exchange(w, bot, key, w.bob)
    assert bob.status_code == 200, bob.text[:400]


async def test_the_audit_rows_of_a_group_consent_hold_ids_and_no_address(world: World) -> None:
    """The set, a member's opt-out and the revoke are each audited, naming the bot, the
    group and the ids, never a person's address."""
    w = world
    bot, _, group, cid = await _consented(w)
    opted = await _op(w, w.session(w.ada), "delegation.revoke", {"org": w.org, "consent_id": cid})
    assert opted.json()["opted_out"] is True, opted.text[:400]
    assert (await _revoke_admin(w, _admin(w), bot, group)).json()["revoked"] is True
    events = (
        "auth.delegation_admin_consent_set",
        "auth.delegation_opted_out",
        "auth.delegation_admin_consent_revoked",
    )
    with sequential_reads():
        rows = await w.ch.query_all(
            "SELECT event_type, subject FROM loom.audit_log"
            " WHERE org = {org:String} AND event_type IN {events:Array(String)}",
            params={"org": w.org, "events": list(events)},
        )
    subjects = {str(r["event_type"]): json.loads(r["subject"]) for r in rows}
    assert set(subjects) == set(events), rows
    assert all(s["bot"] == bot and s["consent_id"] == cid for s in subjects.values())
    assert subjects["auth.delegation_admin_consent_set"]["group"] == group
    assert all("@" not in str(r["subject"]) for r in rows), rows


async def test_with_delegation_off_a_group_consent_is_revoked_and_none_is_set(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Turning delegation off stops new group consents and leaves the admin able to end
    the ones that stand."""
    from server.settings import settings

    w = world
    bot, _, group, _ = await _consented(w)
    monkeypatch.setattr(settings, "auth_delegation_enabled", False)
    refused = await _set(w, _admin(w), bot, group)
    assert refused.status_code == 403, refused.text[:300]
    assert refused.json()["detail"]["reason"] == "delegation_disabled"
    ended = await _revoke_admin(w, _admin(w), bot, group)
    assert (ended.status_code, ended.json()["revoked"]) == (200, True), ended.text[:300]


async def test_an_admin_answer_names_only_the_namespaces_the_admins_view_reaches(
    world: World,
) -> None:
    """The bot reads the ordinary and the restricted namespace, and the org admin holds no
    grant on the restricted one: its group consent lists with the ordinary namespace
    alone, and a consent of a bot that reads the restricted namespace alone is not
    listed."""
    w = world
    bot, _, group, cid = await _consented(w)
    admin = _admin(w)
    listed = await _op(w, admin, "delegation.admin_consent.list", {"org": w.org, "bot": bot})
    assert [(c["consent_id"], c["namespaces"]) for c in listed.json()["consents"]] == [
        (cid, [w.ordinary])
    ]

    hidden = f"vault{uuid.uuid4().hex[:6]}x"
    body = {
        "name": hidden,
        "org": w.org,
        "namespace_roles": [f"{w.restricted}=viewer"],
        "generate_key": True,
        "delegation": "consented",
        "redirect_uris": [RETURN],
    }
    made = await w.client.post(
        "/v1/admin/bots.create", json=body, headers={"Authorization": f"Bearer {_operator(w)}"}
    )
    assert made.status_code == 200, made.text[:400]
    r = await _set(w, admin, hidden, group)
    assert r.status_code == 200 and r.json()["consent"]["namespaces"] == [], r.text[:400]
    unseen = await _op(w, admin, "delegation.admin_consent.list", {"org": w.org, "bot": hidden})
    assert unseen.status_code == 200 and unseen.json()["consents"] == [], unseen.text[:400]


async def test_erasing_the_revoking_admin_and_the_opted_out_member_deletes_their_rows(
    world: World,
) -> None:
    """Admin A sets the consent, ada opts out and admin B revokes it. Erasing B deletes
    every version of the consent, which never comes back, and leaves ada's opt-out;
    erasing ada deletes the opt-out, and nothing of the bot is left."""
    from server.auth import consent
    from server.erasure.app import saga_steps

    w = world
    revoker = f"lead-{uuid.uuid4().hex[:6]}@example.com"
    bot, key, group, cid = await _consented(w)
    opted = await _op(w, w.session(w.ada), "delegation.revoke", {"org": w.org, "consent_id": cid})
    assert opted.json()["opted_out"] is True, opted.text[:400]
    ended = await _revoke_admin(w, _admin(w, subject=revoker), bot, group)
    assert ended.json()["revoked"] is True, ended.text[:400]
    # A background merge can have dropped the consent's first version by now.
    rows = await _rows(w, bot)
    opt_out = consent.opt_out_id(w.org, bot, w.ada)
    assert {r["consent_id"]: r["revoked"] for r in rows} == {cid: 1, opt_out: 0}, rows

    deleted = await saga_steps._step_delete_consents_by_user(w.org, revoker)
    assert 1 <= deleted < len(rows), rows
    [left] = await _rows(w, bot)
    assert (left["consent_id"], left["person_id"]) == (opt_out, w.ada)
    listed = await _op(w, _admin(w), "delegation.admin_consent.list", {"org": w.org, "bot": bot})
    assert listed.json()["consents"] == []
    assert await saga_steps._step_delete_consents_by_user(w.org, w.ada) == 1
    assert await _rows(w, bot) == []
    again = await _member_exchange(w, bot, key, w.ada)
    assert (again.status_code, again.json()["reason"]) == (400, "delegation_required")


@pytest.mark.parametrize(
    ("op", "arguments"),
    [
        (
            "delegation.admin_consent.set",
            {"bot": "desk", "group": "support-team", "expires_at": "2030-01-01T00:00:00Z"},
        ),
        ("delegation.admin_consent.revoke", {"bot": "desk", "group": "support-team"}),
    ],
)
async def test_on_mcp_a_group_consent_change_is_hidden_and_says_where_an_admin_makes_it(
    control_plane_url: str, mint_test_token: Any, op: str, arguments: dict[str, Any]
) -> None:
    from server.transport.mcp_op import _TELL_THE_USER, PERSON_DECISION, hidden_refusal

    org = unique_org("delegation-mcp")
    token = mint_test_token(
        org=org,
        namespaces=["*"],
        roles=["org_admin"],
        subject="lead@example.com",
        is_service_account=False,
        session_id="s-1",
        first_party=True,
    )
    headers = {
        "Authorization": f"Bearer {token}",
        "Mcp-Session-Id": uuid.uuid4().hex,
        "Accept": "application/json, text/event-stream",
    }

    async def mcp(client: httpx.AsyncClient, method: str, params: dict[str, Any]) -> Any:
        r = await client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
            headers=headers,
        )
        assert r.status_code == 200, r.text[:400]
        return r.json()["result"]

    async with httpx.AsyncClient(base_url=control_plane_url, timeout=60.0) as client:
        listed = await mcp(client, "tools/list", {})
        assert f"loom_{op.replace('.', '_')}" not in {t["name"] for t in listed["tools"]}
        refused = await mcp(
            client,
            "tools/call",
            {"name": "loom_op", "arguments": {"op": op, "arguments": {"org": org, **arguments}}},
        )
    assert refused.get("isError") is True, refused
    body = refused["structuredContent"]
    expected = hidden_refusal(op, None)
    assert expected is not None and body["code"] == "OP_NOT_ON_MCP", body
    assert body["instead"] == expected["instead"], body
    assert body["instead"].startswith(f"{PERSON_DECISION}: "), body
    assert body["instead"].endswith(f". {_TELL_THE_USER}"), body
    assert "Users → Bots" in body["instead"] and "loom call" in body["instead"], body
    assert "delegation." not in body["instead"], body
