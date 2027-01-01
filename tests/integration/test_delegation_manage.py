"""People list, revoke and renew their consents to bots, on the stores a server uses,
through the real routes in this process: the person lists the bot they approved and
revokes it, after which its token and its next exchange are refused; a stranger's revoke
answers as for an unknown id; a bot's token manages nothing; an org admin lists every
person's consents cut to the admin's own view; a renewal link from the exchange extends
the same consent past its old end without stranding the bot's refresh grant; and erasing
an admin who revoked a consent deletes every version of it."""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta
from typing import Any
from urllib.parse import parse_qs, urlsplit

import jwt as pyjwt
import pytest

from tests.integration._delegation import (
    CHALLENGE,
    RETURN,
    World,
    call_op,
    exchange,
    signed_in,
    ticket_of,
)
from tests.integration._delegation import world as world  # the fixture
from tests.integration.test_delegation_consent import _rows
from tests.integration.test_delegation_tokens import (
    _grant_ada,
    _keyed_bot,
    _search,
    _tokens,
)
from tests.integration.test_delegation_tokens import served as served

pytestmark = pytest.mark.asyncio


def _state(url: str) -> str:
    return str(parse_qs(urlsplit(url).query)["state"][0])


async def _list(w: World, bearer: str, **body: Any) -> Any:
    return await call_op(w, bearer, "delegation.list", {"org": w.org, "scope": "own", **body})


async def _revoke(w: World, bearer: str, consent_id: str) -> Any:
    return await call_op(w, bearer, "delegation.revoke", {"org": w.org, "consent_id": consent_id})


async def test_a_person_lists_the_bot_they_approved_and_revoking_it_ends_its_reads(
    world: World,
) -> None:
    from server.auth import revocation

    w = world
    bot = f"desk{uuid.uuid4().hex[:6]}x"
    key = await _keyed_bot(w, bot)
    await _grant_ada(w, w.ordinary)
    token, grant = await _tokens(w, bot, key)
    cid = pyjwt.decode(token, options={"verify_signature": False})["delegation_id"]
    session = w.session(w.ada)

    listed = await _list(w, session)
    assert listed.status_code == 200, listed.text[:400]
    [row] = [r for r in listed.json()["delegations"] if r["bot"] == bot]
    assert (row["consent_id"], row["person"], row["namespaces"]) == (cid, w.ada, [w.ordinary])
    assert row["renewable"] is False

    r = await _revoke(w, session, cid)
    assert r.status_code == 200, r.text[:400]
    assert (r.json()["revoked"], r.json()["effective_within_s"]) == (True, 30)
    await revocation.refresh()
    assert (await _search(w, token, w.ordinary)).status_code == 401
    again = await exchange(w, bot, key, grant)
    assert (again.status_code, again.json()["reason"]) == (400, "delegation_required")
    assert [x for x in (await _list(w, session)).json()["delegations"] if x["bot"] == bot] == []
    twice = await _revoke(w, session, cid)
    assert twice.status_code == 200 and twice.json()["revoked"] is False


async def test_delegation_revoke_out_of_reach_answers_as_missing(world: World) -> None:
    """A stranger's revoke of ada's consent answers as for an unknown id and revokes
    nothing; the bot's own tokens manage nothing."""
    w = world
    bot = f"desk{uuid.uuid4().hex[:6]}x"
    key = await _keyed_bot(w, bot)
    await _grant_ada(w, w.ordinary)
    token, _ = await _tokens(w, bot, key)
    cid = pyjwt.decode(token, options={"verify_signature": False})["delegation_id"]

    theirs = await _revoke(w, w.session(w.bob), cid)
    unknown = await _revoke(w, w.session(w.bob), uuid.uuid4().hex)
    assert theirs.status_code == unknown.status_code == 404, theirs.text[:300]
    assert theirs.json()["detail"]["code"] == unknown.json()["detail"]["code"]
    assert [r["revoked"] for r in await _rows(w, bot)] == [0]

    for refused in (await _list(w, token), await _revoke(w, token, cid)):
        assert refused.status_code == 403, refused.text[:300]
    assert (await _list(w, await w.bot_token(bot))).status_code == 403


async def test_delegation_list_out_of_reach_answers_as_missing(world: World) -> None:
    """Another person's listing never names ada's consent, and only an org admin lists
    every person's."""
    w = world
    bot = f"desk{uuid.uuid4().hex[:6]}x"
    key = await _keyed_bot(w, bot)
    await _grant_ada(w, w.ordinary)
    await _tokens(w, bot, key)
    theirs = await _list(w, w.session(w.bob))
    assert theirs.status_code == 200, theirs.text[:300]
    assert [r for r in theirs.json()["delegations"] if r["bot"] == bot] == []
    everyone = await _list(w, w.session(w.bob), scope="org", bot=bot)
    assert everyone.status_code == 403, everyone.text[:300]


async def test_a_renewal_link_extends_the_same_consent_and_the_grant_is_re_signed(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.auth import consent
    from server.settings import settings

    w = world
    monkeypatch.setattr(settings, "auth_delegation_max_days", 5)
    bot = f"desk{uuid.uuid4().hex[:6]}x"
    key = await _keyed_bot(w, bot)
    await _grant_ada(w, w.ordinary)
    await _grant_ada(w, w.restricted)
    token, grant = await _tokens(w, bot, key)
    cid = pyjwt.decode(token, options={"verify_signature": False})["delegation_id"]

    # The notice is at most half a consent's life: under a 12-day life it reaches 6 days,
    # and this consent of 5 is within it.
    monkeypatch.setattr(settings, "auth_delegation_max_days", 12)
    form = {"consent_code_challenge": CHALLENGE, "consent_return_url": RETURN}
    exchanged = await exchange(w, bot, key, grant, **form)
    assert exchanged.status_code == 200, exchanged.text[:400]
    link = exchanged.json()["renewal_link"]
    old_end = datetime.fromisoformat(exchanged.json()["consent_expires_at"])
    real_now = consent._now

    def past_the_old_end() -> datetime:
        return old_end + timedelta(hours=1)

    # The control: past its old end the consent no longer holds.
    monkeypatch.setattr(consent, "_now", past_the_old_end)
    lapsed = await exchange(w, bot, key, grant)
    assert (lapsed.status_code, lapsed.json()["reason"]) == (400, "delegation_required")
    monkeypatch.setattr(consent, "_now", real_now)
    # The renewal ends the consent later than the grant was signed for.
    monkeypatch.setattr(settings, "auth_delegation_max_days", 6)
    page = await signed_in(w, _state(link), w.ada)
    assert f"<b>{bot}</b>" in page.text
    assert w.ordinary in page.text and w.restricted in page.text
    decided = await w.client.post(
        f"{consent.PAGE_PATH}/decide", data={"ticket": ticket_of(page), "decision": "approve"}
    )
    assert decided.status_code == 303, decided.text[:400]
    assert parse_qs(urlsplit(decided.headers["location"]).query)["renewed"] == ["1"]
    versions = await _rows(w, bot)
    # A merge may have folded the consent's first version into the renewed one.
    assert {v["consent_id"] for v in versions} == {cid}

    after = await exchange(w, bot, key, grant)
    assert after.status_code == 200, after.text[:400]
    fresh = after.json()["refresh_token"]
    assert pyjwt.decode(fresh, options={"verify_signature": False})["cid"] == cid
    assert (await exchange(w, bot, key, fresh)).status_code == 200
    # Past the old end, the renewed consent's row decides: the bot is never refused.
    monkeypatch.setattr(consent, "_now", past_the_old_end)
    across = await exchange(w, bot, key, fresh)
    assert across.status_code == 200, across.text[:400]
    assert datetime.fromisoformat(across.json()["consent_expires_at"]) > past_the_old_end()


async def test_a_refused_exchange_answers_a_consent_link_for_the_same_person(
    world: World,
) -> None:
    from server.auth import consent

    w = world
    bot = f"desk{uuid.uuid4().hex[:6]}x"
    key = await _keyed_bot(w, bot)
    await _grant_ada(w, w.ordinary)
    token, grant = await _tokens(w, bot, key)
    cid = pyjwt.decode(token, options={"verify_signature": False})["delegation_id"]
    await consent.revoke(w.org, consent.ConsentKey(bot, w.ada, cid), by=w.ada, reason="test")
    form = {"consent_code_challenge": CHALLENGE, "consent_return_url": RETURN}
    r = await exchange(w, bot, key, grant, **form)
    assert (r.status_code, r.json()["reason"]) == (400, "delegation_required"), r.text[:400]
    page = await signed_in(w, _state(r.json()["consent_link"]), w.ada)
    assert page.status_code == 200 and 'name="ticket"' in page.text


async def test_an_org_admin_lists_every_persons_consent_cut_to_the_admins_view(
    world: World,
) -> None:
    """ada's consent names the ordinary and the restricted namespace; an org admin holding
    no grant on the restricted one lists it with the ordinary namespace alone and no last
    use, and filters by ada under another case of her address."""
    w = world
    bot = f"desk{uuid.uuid4().hex[:6]}x"
    key = await _keyed_bot(w, bot)
    await _grant_ada(w, w.ordinary)
    await _grant_ada(w, w.restricted)
    token, _ = await _tokens(w, bot, key)
    claims = pyjwt.decode(token, options={"verify_signature": False})
    assert set(claims["ns_roles"]) == {w.ordinary, w.restricted}
    admin = w.mint(org=w.org, namespaces=["*"], roles=["org_admin"], subject="lead@example.com")

    for body in ({"bot": bot}, {"bot": bot, "person": w.ada.upper()}):
        listed = await _list(w, admin, scope="org", **body)
        assert listed.status_code == 200, listed.text[:400]
        [row] = listed.json()["delegations"]
        assert (row["consent_id"], row["person"]) == (claims["delegation_id"], w.ada)
        assert row["namespaces"] == [w.ordinary] and row["last_used_at"] is None
    # ada's own listing, from a session that names the restricted namespace as her grant
    # there needs, names both, with the token just issued as its last use.
    session = w.mint(
        org=w.org,
        namespaces=[w.ordinary, w.restricted],
        roles=["writer"],
        subject=w.ada,
        is_service_account=False,
        session_id=f"s-{uuid.uuid4().hex[:8]}",
        first_party=True,
    )
    [own] = [r for r in (await _list(w, session)).json()["delegations"] if r["bot"] == bot]
    assert set(own["namespaces"]) == {w.ordinary, w.restricted} and own["last_used_at"]


async def test_erasing_an_admin_who_revoked_a_consent_deletes_every_version_of_it(
    world: World,
) -> None:
    """An org admin revokes ada's consent under a capitalised address; the user erasure of
    that admin, under the address as the directory folds it, finds the tombstone that
    names them as its census counts it and deletes it with the live version beneath."""
    from server.erasure.app import saga_steps
    from server.erasure.store.predicates import CONSENT_PERSON

    w = world
    bot = f"desk{uuid.uuid4().hex[:6]}x"
    key = await _keyed_bot(w, bot)
    await _grant_ada(w, w.ordinary)
    token, _ = await _tokens(w, bot, key)
    cid = pyjwt.decode(token, options={"verify_signature": False})["delegation_id"]
    lead = f"lead-{uuid.uuid4().hex[:6]}@example.com"
    admin = w.mint(
        org=w.org,
        namespaces=["*"],
        roles=["org_admin"],
        subject=lead.capitalize(),
        is_service_account=False,
    )
    r = await _revoke(w, admin, cid)
    assert (r.status_code, r.json()["revoked"]) == (200, True), r.text[:400]
    # The live version stays beneath the tombstone until a merge folds it away.
    assert [v["revoked"] for v in await _rows(w, bot)] in ([0, 1], [1])

    params = {
        "org": w.org,
        "spellings": await saga_steps.census_spellings(w.org, "user_id", lead),
    }

    async def counted() -> int:
        row = await w.ch.query_one(
            "SELECT count() AS n FROM loom.delegation_consents"
            f" WHERE org = {{org:String}} AND {CONSENT_PERSON}",
            params=params,
        )
        return int(row["n"])

    assert await counted() == 1  # the tombstone, as the census counts it
    assert await saga_steps._step_delete_consents_by_user(w.org, lead) in (1, 2)
    assert await _rows(w, bot) == [] and await counted() == 0
