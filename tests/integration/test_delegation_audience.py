"""A consent bound to audiences, on the stores a server uses, through the real routes in
this process: the bot asks for a link that names them, the person approves on a page that
says who may see what the bot reads, and every token the bot redeems or exchanges is bound
to one of them, so its reads are answered for that audience and a read naming another is
refused. A consent of several needs the bot to name one; an audience it does not name is
refused and leaves the code unspent. Before the person consents, the bot's own read for
them under their audience says the consent is absent."""

from __future__ import annotations

import uuid
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import jwt as pyjwt
import pytest

from tests.integration.test_delegation_consent import (
    RETURN,
    World,
    _decide,
    _link_body,
    _op,
    _query,
    _signed_in,
)
from tests.integration.test_delegation_consent import world as world
from tests.integration.test_delegation_tokens import (
    VERIFIER,
    _approved_code,
    _assertion,
    _exchange,
    _grant_ada,
    _keyed_bot,
)
from tests.integration.test_delegation_tokens import served as served

pytestmark = pytest.mark.asyncio


async def _group(w: World, members: list[str]) -> str:
    """A group of the world's org named Engineering, with `members`; its id."""
    from server.core import pg, pg_groups
    from server.identity.app.scim_groups import group_row

    gid = f"eng{uuid.uuid4().hex[:6]}"
    row = group_row(w.org, gid, display_name="Engineering", external_id="", members=members)
    if pg.enabled():
        await pg_groups.write_group(row)
    else:
        insert = {"async_insert": 0, "wait_for_async_insert": 1}
        await w.ch.insert("loom.principal_groups", [row], settings=insert)
    return gid


async def _approved(w: World, bot: str, audiences: list[str]) -> str:
    """The code ada's approval of `bot`'s link for `audiences` sends back to it."""
    body = {**_link_body(w.ada), "audiences": audiences}
    r = await _op(w, w.bot_token(bot), "delegation.consent_link", body)
    assert r.status_code == 200, r.text[:400]
    assert r.json()["audiences"] == sorted(audiences)
    page = await _signed_in(w, parse_qs(urlsplit(r.json()["url"]).query)["state"][0], w.ada)
    assert "may also read" in page.text, page.text[:600]
    approved = await _decide(w, page, "approve")
    assert approved.status_code == 303, approved.text[:400]
    return _query(approved.headers["location"])["code"][0]


async def _redeem(w: World, bot: str, key: bytes, code: str, **extra: str) -> httpx.Response:
    form = {
        "grant_type": "authorization_code",
        "client_id": bot,
        "code": code,
        "redirect_uri": RETURN,
        "code_verifier": VERIFIER,
        "client_assertion_type": "urn:ietf:params:oauth:client-assertion-type:jwt-bearer",
        "client_assertion": _assertion(bot, key),
        **extra,
    }
    return await w.client.post("/oauth/token", data=form)


def _bound(answer: httpx.Response) -> str:
    assert answer.status_code == 200, answer.text[:400]
    claims = pyjwt.decode(answer.json()["access_token"], options={"verify_signature": False})
    assert claims["aud_principal"] == answer.json()["aud_principal"]
    return str(claims["aud_principal"])


def _refused(answer: httpx.Response) -> tuple[int, str, str]:
    body: dict[str, Any] = answer.json()
    assert "access_token" not in body, body
    return answer.status_code, str(body.get("error")), str(body.get("reason"))


async def test_a_token_of_a_consent_bound_to_a_group_reads_for_that_group_alone(
    world: World,
) -> None:
    """ada reads the ordinary namespace and the group reads no collection: the bound
    token's search of it answers as for a namespace that does not exist, with or without
    the group named, and naming another audience is refused 403 `audience_bound`."""
    w = world
    bot = f"desk{uuid.uuid4().hex[:6]}x"
    key = await _keyed_bot(w, bot)
    await _grant_ada(w, w.ordinary)
    group = f"group:{await _group(w, [w.ada])}"
    token_answer = await _redeem(w, bot, key, await _approved(w, bot, [group]))
    assert _bound(token_answer) == group
    token = token_answer.json()["access_token"]
    search = {"org": w.org, "namespace": w.ordinary, "query": "refund"}
    missing = await _op(w, token, "memory.search", {**search, "namespace": f"nope-{bot}"})
    for headers in ({}, {"X-Loom-Audience": group}):
        cut = await _op(w, token, "memory.search", search, **headers)
        assert cut.status_code == missing.status_code != 200, cut.text[:300]
        assert cut.json()["detail"]["code"] == missing.json()["detail"]["code"]
    other = await _op(w, token, "memory.search", search, **{"X-Loom-Audience": "everyone"})
    assert other.status_code == 403, other.text[:300]
    assert other.json()["detail"]["reason"] == "audience_bound"


async def test_a_consent_of_several_audiences_binds_the_one_the_bot_names(world: World) -> None:
    w = world
    bot = f"desk{uuid.uuid4().hex[:6]}x"
    key = await _keyed_bot(w, bot)
    await _grant_ada(w, w.ordinary)
    code = await _approved(w, bot, ["public", "everyone"])
    assert _refused(await _redeem(w, bot, key, code)) == (
        400,
        "invalid_request",
        "audience_ambiguous",
    )
    assert _refused(await _redeem(w, bot, key, code, aud_principal="group:nobody")) == (
        400,
        "invalid_target",
        "audience_not_permitted",
    )
    first = await _redeem(w, bot, key, code, aud_principal="Public")
    assert _bound(first) == "public"
    grant = first.json()["refresh_token"]
    assert _bound(await _exchange(w, bot, key, grant, aud_principal="everyone")) == "everyone"
    assert _refused(await _exchange(w, bot, key, grant))[2] == "audience_ambiguous"


async def test_a_consent_without_audiences_refuses_a_binding_and_reads_as_the_person(
    world: World,
) -> None:
    w = world
    bot = f"desk{uuid.uuid4().hex[:6]}x"
    key = await _keyed_bot(w, bot)
    await _grant_ada(w, w.ordinary)
    code = await _approved_code(w, bot)
    assert _refused(await _redeem(w, bot, key, code, aud_principal="everyone")) == (
        400,
        "invalid_target",
        "audience_not_permitted",
    )
    r = await _redeem(w, bot, key, code)
    assert r.status_code == 200 and "aud_principal" not in r.json(), r.text[:400]
    search = {"org": w.org, "namespace": w.ordinary, "query": "refund"}
    assert (await _op(w, r.json()["access_token"], "memory.search", search)).status_code == 200


async def _person(w: World) -> str:
    """A person of the world's org whose address the directory verifies (an account with
    no password, as one signed in through the org's identity provider), holding a grant
    on the ordinary namespace; their address."""
    from tests.integration._resources import grant_rows, register_rows
    from tests.integration.test_delegation_consent import _now

    email, now = f"cara-{uuid.uuid4().hex[:6]}@{w.ada.split('@')[1]}", _now()
    account = {
        "org": w.org,
        "namespace": f"home-{uuid.uuid4().hex[:6]}",
        "owner_email": email,
        "contact_email": email,
        "password_hash": "",
        "description": "",
        "tags": [],
        "active": True,
        "visibility": "private",
        "created_at": now,
        "updated_at": now,
    }
    await register_rows(w.ch, [account])
    grant = {
        "org": w.org,
        "namespace": w.ordinary,
        "subject": email,
        "role": "writer",
        "granted_at": now,
        "granted_by": "owner@example.com",
        "revoked_at": None,
        "version": 1,
        "status": "active",
    }
    await grant_rows(w.ch, [grant])
    return email


async def test_a_bots_own_read_for_a_person_who_has_not_consented_says_so(
    world: World,
) -> None:
    w = world
    search = {"org": w.org, "namespace": w.ordinary, "query": "refund"}
    person = f"user:{await _person(w)}"
    r = await _op(w, w.bot_token(), "memory.search", search, **{"X-Loom-Audience": person})
    assert r.status_code == 200, r.text[:300]
    assert r.json()["audience"] == person
    assert r.json()["coverage"]["delegation"] == "absent", r.json()["coverage"]
    plain = await _op(w, w.bot_token(), "memory.search", search)
    assert plain.status_code == 200, plain.text[:300]
    assert "delegation" not in (plain.json().get("coverage") or {})
