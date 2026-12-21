"""People list, revoke and renew their consents to bots, on the stores a server uses,
through the real routes in this process: the person lists the bot they approved and
revokes it, after which its token and its next exchange are refused; a stranger's revoke
answers as for an unknown id; a bot's token manages nothing; and a renewal link from the
exchange extends the same consent without stranding the bot's refresh grant."""

from __future__ import annotations

import uuid
from typing import Any
from urllib.parse import parse_qs, urlsplit

import jwt as pyjwt
import pytest

from tests.integration._delegation import (
    CHALLENGE,
    RETURN,
    World,
    call_op,
    signed_in,
    ticket_of,
)
from tests.integration._delegation import world as world  # the fixture
from tests.integration.test_delegation_consent import _rows
from tests.integration.test_delegation_tokens import (
    _exchange,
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
    again = await _exchange(w, bot, key, grant)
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
    token, grant = await _tokens(w, bot, key)
    cid = pyjwt.decode(token, options={"verify_signature": False})["delegation_id"]

    form = {"consent_code_challenge": CHALLENGE, "consent_return_url": RETURN}
    exchanged = await _exchange(w, bot, key, grant, **form)
    assert exchanged.status_code == 200, exchanged.text[:400]
    link = exchanged.json()["renewal_link"]
    # The renewal ends the consent later than the grant was signed for.
    monkeypatch.setattr(settings, "auth_delegation_max_days", 6)
    page = await signed_in(w, _state(link), w.ada)
    assert f"<b>{bot}</b>" in page.text and w.ordinary in page.text
    decided = await w.client.post(
        f"{consent.PAGE_PATH}/decide", data={"ticket": ticket_of(page), "decision": "approve"}
    )
    assert decided.status_code == 303, decided.text[:400]
    assert parse_qs(urlsplit(decided.headers["location"]).query)["renewed"] == ["1"]
    versions = await _rows(w, bot)
    assert [v["consent_id"] for v in versions] == [cid, cid]

    after = await _exchange(w, bot, key, grant)
    assert after.status_code == 200, after.text[:400]
    fresh = after.json()["refresh_token"]
    assert pyjwt.decode(fresh, options={"verify_signature": False})["cid"] == cid
    assert (await _exchange(w, bot, key, fresh)).status_code == 200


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
    r = await _exchange(w, bot, key, grant, **form)
    assert (r.status_code, r.json()["reason"]) == (400, "delegation_required"), r.text[:400]
    page = await signed_in(w, _state(r.json()["consent_link"]), w.ada)
    assert page.status_code == 200 and 'name="ticket"' in page.text
