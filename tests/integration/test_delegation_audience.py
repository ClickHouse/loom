"""A consent bound to audiences, on the stores a server uses, through the real routes in
this process: the bot asks for a link that names them, the person approves on a page that
says who may see what the bot reads, and every token the bot redeems or exchanges is bound
to one of them, so its reads are answered for that audience and a read naming another is
refused. A consent of several needs the bot to name one; an audience it does not name is
refused and leaves the code unspent. A person who approves a consent bound to a group ends
the group-consent tokens the bot held for them, and is answered as a person no group
consent covers. Before the person consents, the bot's own read for them under their
audience says the consent is absent."""

from __future__ import annotations

import json
import uuid
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import jwt as pyjwt
import pytest

from tests.integration._delegation import (
    RETURN,
    VERIFIER,
    World,
    add_grant,
    add_namespace,
    call_op,
    decide,
    key_proof,
    link_body,
    returned_query,
    signed_in,
    stored_now,
)
from tests.integration._delegation import world as world  # the fixture
from tests.integration.test_delegation_admin_consent import _consented, _member_exchange
from tests.integration.test_delegation_tokens import (
    _exchange,
    _grant_ada,
    _keyed_bot,
    _operator,
)
from tests.integration.test_delegation_tokens import served as served  # the fixture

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
    body = {**link_body(w.ada), "audiences": audiences}
    r = await call_op(w, await w.bot_token(bot), "delegation.consent_link", body)
    assert r.status_code == 200, r.text[:400]
    assert r.json()["audiences"] == sorted(audiences)
    page = await signed_in(w, parse_qs(urlsplit(r.json()["url"]).query)["state"][0], w.ada)
    assert ("may also read" in page.text) == bool(audiences), page.text[:600]
    approved = await decide(w, page, "approve")
    assert approved.status_code == 303, approved.text[:400]
    return returned_query(approved.headers["location"])["code"][0]


async def _redeem(w: World, bot: str, key: str, code: str, **extra: str) -> httpx.Response:
    form = {
        "grant_type": "authorization_code",
        "client_id": bot,
        "code": code,
        "redirect_uri": RETURN,
        "code_verifier": VERIFIER,
        "client_assertion_type": "urn:ietf:params:oauth:client-assertion-type:jwt-bearer",
        "client_assertion": key_proof(bot, key),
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


async def _shared_with(w: World, group: str) -> tuple[str, str, str, dict[str, str]]:
    """ada reads the ordinary namespace and a collection she makes, granted to `group`;
    a bot that reads as people with their consent holds both. The bot's name, its key, the
    collection, and the word each namespace's memory holds."""
    await _grant_ada(w, w.ordinary)
    creator = w.session(w.ada)
    col = f"col-{uuid.uuid4().hex[:6]}"
    made = await call_op(w, creator, "collection.create", {"org": w.org, "namespace": col})
    assert made.status_code == 200, made.text[:300]
    bot, key, _ = await _reading_bot(w, [w.ordinary, col], require_audience=False)
    for grantee in (group, f"sa:{bot}"):
        grant = {"org": w.org, "namespace": col, "subject": grantee, "role": "viewer"}
        granted = await call_op(w, creator, "grants.create", grant)
        assert granted.status_code == 200, granted.text[:300]
    words = {w.ordinary: _word(), col: _word()}
    for ns, word in words.items():
        await _remember(w, ns, word, writer="" if ns == w.ordinary else creator)
    return bot, key, col, words


async def test_a_token_of_a_consent_bound_to_a_group_reads_for_that_group_alone(
    world: World,
) -> None:
    """ada reads the ordinary namespace and the group's collection. The bound token's read
    of the collection, with no audience named, is answered for the group and says so; its
    read of the ordinary namespace, which the group does not read, answers as for a
    namespace that does not exist, with or without the group named; and naming another
    audience, ada herself included, is refused 403 `audience_bound`."""
    w = world
    group = f"group:{await _group(w, [w.ada])}"
    bot, key, col, words = await _shared_with(w, group)
    token_answer = await _redeem(w, bot, key, await _approved(w, bot, [group]))
    assert _bound(token_answer) == group
    token = token_answer.json()["access_token"]
    read = await call_op(w, token, "memory.search", _search(col, w, namespace_scope="this"))
    assert _served(read, words) == {col} and read.json()["audience"] == group, read.text[:400]
    for headers in ({}, {"X-Loom-Audience": group}):
        await _as_missing(w, token, w.ordinary, words[w.ordinary], headers)
    for other in ("everyone", f"user:{w.ada}"):
        refused = await call_op(
            w, token, "memory.search", _search(col, w), **{"X-Loom-Audience": other}
        )
        assert refused.status_code == 403, (other, refused.text[:300])
        assert refused.json()["detail"]["reason"] == "audience_bound"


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


async def test_a_consent_bound_to_a_group_ends_and_refuses_the_persons_group_consent_tokens(
    world: World,
) -> None:
    """A group consent's token for ada is refused once she approves a consent of her own
    bound to the group, at the revocation list's refresh rather than at its expiry. The
    store's binding consent for her (`consent.binding_consent`) is that consent, and the
    person-assertion exchange answers her, byte for byte, as it answers bob, whom no group
    consent covers. Her own consent's code redeems a token bound to the group, which
    the revocation leaves standing."""
    from server.auth import consent, revocation

    w = world
    bot, key, group, _ = await _consented(w)
    search = {"org": w.org, "namespace": w.ordinary, "query": "refund"}
    held = await _member_exchange(w, bot, key, w.ada)
    assert held.status_code == 200 and "aud_principal" not in held.json(), held.text[:400]
    token = str(held.json()["access_token"])
    assert (await call_op(w, token, "memory.search", search)).status_code == 200

    code = await _approved(w, bot, [f"group:{group}"])
    found = await consent.binding_consent(w.org, bot, [w.ada])
    assert found is not None and found.audiences == (f"group:{group}",), found
    await revocation.refresh()
    assert revocation.is_revoked(consent.opt_out_id(w.org, bot, w.ada))
    ended = await call_op(w, token, "memory.search", search)
    assert ended.status_code == 401, ended.text[:300]
    bound, uncovered = [await _member_exchange(w, bot, key, email) for email in (w.ada, w.bob)]
    assert _refused(bound) == (400, "invalid_grant", "delegation_required")
    assert bound.content == uncovered.content, (bound.text, uncovered.text)
    own = await _redeem(w, bot, key, code)
    assert _bound(own) == f"group:{group}"
    # Her own consent's token names no opt-out id among its parents: the revocation spares it.
    bearer = {"Authorization": f"Bearer {own.json()['access_token']}"}
    assert (await w.client.get("/v1/whoami", headers=bearer)).status_code == 200


async def test_a_consent_without_audiences_refuses_a_binding_and_reads_as_the_person(
    world: World,
) -> None:
    """A consent that names no audience refuses a token bound to one. Its token reads as
    ada, the ordinary namespace and the group's collection alike; under the group's
    audience it reads the collection, answered for the group, and the ordinary namespace
    answers as for a namespace that does not exist."""
    w = world
    group = f"group:{await _group(w, [w.ada])}"
    bot, key, col, words = await _shared_with(w, group)
    code = await _approved(w, bot, [])
    assert _refused(await _redeem(w, bot, key, code, aud_principal="everyone")) == (
        400,
        "invalid_target",
        "audience_not_permitted",
    )
    r = await _redeem(w, bot, key, code)
    assert r.status_code == 200 and "aud_principal" not in r.json(), r.text[:400]
    token = r.json()["access_token"]
    for ns in words:
        plain = await call_op(w, token, "memory.search", _search(ns, w, namespace_scope="this"))
        assert _served(plain, words) == {ns}, plain.text[:400]
    narrowed = {"X-Loom-Audience": group}
    read = await call_op(
        w, token, "memory.search", _search(col, w, namespace_scope="this"), **narrowed
    )
    assert _served(read, words) == {col} and read.json()["audience"] == group, read.text[:400]
    await _as_missing(w, token, w.ordinary, words[w.ordinary], narrowed)


async def _person(w: World) -> str:
    """A person of the world's org whose address the directory verifies (an account with
    no password, as one signed in through the org's identity provider), holding a grant
    on the ordinary namespace; their address."""
    from tests.integration._resources import register_rows

    email, now = f"cara-{uuid.uuid4().hex[:6]}@{w.ada.split('@')[1]}", stored_now()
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
    await add_grant(w.ch, w.org, w.ordinary, email, "writer")
    return email


async def test_a_bots_own_read_for_a_person_who_has_not_consented_says_so(
    world: World,
) -> None:
    w = world
    search = {"org": w.org, "namespace": w.ordinary, "query": "refund"}
    person = f"user:{await _person(w)}"
    r = await call_op(
        w, await w.bot_token(), "memory.search", search, **{"X-Loom-Audience": person}
    )
    assert r.status_code == 200, r.text[:300]
    assert r.json()["audience"] == person
    assert r.json()["coverage"]["delegation"] == "absent", r.json()["coverage"]
    plain = await call_op(w, await w.bot_token(), "memory.search", search)
    assert plain.status_code == 200, plain.text[:300]
    assert "delegation" not in (plain.json().get("coverage") or {})


# -- reads for a person before and after their consent --------------------------------------

# The words every memory of these cases holds beside its own.
PHRASE = "quarterly renewal plan"


def _word() -> str:
    return f"zqdel{uuid.uuid4().hex[:10]}"


async def _remember(w: World, namespace: str, word: str, *, writer: str = "", **fields: Any) -> str:
    """A memory in `namespace` holding `word` and the phrase, written by `writer` (a writer
    token of the org by default); its id."""
    token = writer or w.mint(org=w.org, namespaces=[namespace], roles=["writer"])
    body = {
        "org": w.org,
        "namespace": namespace,
        "agent": "a",
        "memory_key": f"note-{word}",
        "value": f"{word} {PHRASE}",
        **fields,
    }
    r = await call_op(w, token, "memory.set", body)
    assert r.status_code == 200, r.text[:400]
    return str(r.json()["memory_id"])


async def _namespaces(w: World, count: int) -> list[str]:
    """`count` ordinary namespaces of the world's org that no one holds a grant on."""
    names = [f"kb{n}-{uuid.uuid4().hex[:6]}" for n in range(count)]
    for ns in names:
        await add_namespace(w.ch, w.org, ns, classification="standard")
    return names


async def _reading_bot(
    w: World, namespaces: list[str], *, require_audience: bool = True
) -> tuple[str, str, str]:
    """A bot of the world's org that reads as people with their consent, viewer on
    `namespaces`, and unless `require_audience` is false must name an audience on every
    content read: its name, its key and a token of its own."""
    from server.auth.jwt import mint_token

    name = f"desk{uuid.uuid4().hex[:6]}x"
    body = {
        "name": name,
        "org": w.org,
        "namespace_roles": [f"{ns}=viewer" for ns in namespaces],
        "generate_key": True,
        "delegation": "consented",
        "redirect_uris": [RETURN],
        "require_audience": require_audience,
    }
    r = await w.client.post(
        "/v1/admin/bots.create", json=body, headers={"Authorization": f"Bearer {_operator(w)}"}
    )
    assert r.status_code == 200, r.text[:400]
    token = mint_token(
        subject=f"sa:{name}",
        org=w.org,
        namespaces=namespaces,
        roles=["viewer"],
        ttl_seconds=600,
        bot_flags={"require_audience": True} if require_audience else None,
    )
    w.keys[name] = str(r.json()["private_key_pem"])
    return name, w.keys[name], token


def _served(answer: httpx.Response, words: dict[str, str]) -> set[str]:
    """The namespaces whose word the answer holds."""
    assert answer.status_code == 200, answer.text[:400]
    return {ns for ns, word in words.items() if word in answer.text}


async def _as_missing(
    w: World, token: str, namespace: str, word: str, headers: dict[str, str]
) -> None:
    """A search of `namespace` with `token` answers as one of a namespace that does not
    exist, and holds nothing of `word`."""
    answers = [
        await call_op(w, token, "memory.search", _search(ns, w, namespace_scope="this"), **headers)
        for ns in (namespace, f"nope-{uuid.uuid4().hex[:6]}")
    ]
    cut, missing = answers
    assert cut.status_code == missing.status_code != 200, cut.text[:300]
    assert cut.json()["detail"]["code"] == missing.json()["detail"]["code"]
    assert word not in cut.text


def _without_request_id(answer: httpx.Response) -> dict[str, Any]:
    body: dict[str, Any] = answer.json()
    return {k: v for k, v in body.items() if k != "request_id"}


def _search(namespace: str, w: World, **over: Any) -> dict[str, Any]:
    return {
        "org": w.org,
        "namespace": namespace,
        "namespace_scope": "all_mine",
        "agent": "a",
        "query": PHRASE,
        "top_k": 20,
        "coverage": "full",
        **over,
    }


async def test_a_bot_reads_for_a_person_under_their_audience_until_they_consent(
    world: World,
) -> None:
    """The bot holds A, K and N; the person holds A, K and D, and has a row of their own in
    A and a mirrored copy in A's mirror listed for them alone. Its own read for them names
    their audience or is refused `audience_required`, and serves A and K: nothing of N,
    which it counts withheld without naming it, nothing of D, which it does not hold, and
    neither the person's own row nor their mirrored copy; the coverage says no consent is
    behind it. Once they approve, its delegation token reads as them, their own row and
    their mirrored copy included, and the coverage says nothing of a consent."""
    from server.knowledge.domain.access_list import AccessList
    from tests.integration import _mirrored_copy

    w = world
    person = await _person(w)  # a writer on the ordinary namespace, A
    a = w.ordinary
    k, n, d = await _namespaces(w, 3)
    for ns in (k, d):
        await add_grant(w.ch, w.org, ns, person, "writer")
    words = {ns: _word() for ns in (a, k, n, d)}
    for ns, word in words.items():
        await _remember(w, ns, word)
    own = _word()
    await _remember(w, a, own, user_id="cara-user")  # a row of one user
    mirrored = _word()
    copy = await _mirrored_copy.install(
        w.org, a, f"{mirrored} minutes of the harbour board", AccessList(owner=person)
    )
    bot, key, token = await _reading_bot(w, [a, k, n])
    audience = {"X-Loom-Audience": f"user:{person}"}

    async def mirror_read(bearer: str) -> dict[str, Any]:
        get = {"org": w.org, "namespace": a, "source_uri": copy.public_uri}
        r = await call_op(w, bearer, "knowledge.get", get, **audience)
        assert r.status_code == 200, r.text[:300]
        return dict(r.json())

    bare = await call_op(w, token, "memory.search", _search(a, w))
    assert bare.status_code == 400, bare.text[:300]
    assert bare.json()["detail"]["reason"] == "audience_required"

    before = await call_op(w, token, "memory.search", _search(a, w), **audience)
    assert _served(before, words) == {a, k} and own not in before.text, before.text[:600]
    coverage = before.json()["coverage"]
    assert coverage["delegation"] == "absent", coverage
    assert coverage["withheld"].get("audience") == 1, coverage
    assert n not in json.dumps(coverage)
    # D, which the person holds and the bot does not, answers as a namespace that does
    # not exist: an audience only narrows.
    await _as_missing(w, token, d, words[d], audience)
    # A read for the person serves nothing of their mirror.
    unseen = await mirror_read(token)
    assert unseen["found"] is False and mirrored not in json.dumps(unseen), unseen

    link = await call_op(w, token, "delegation.consent_link", link_body(person))
    assert link.status_code == 200, link.text[:400]
    state = parse_qs(urlsplit(link.json()["url"]).query)["state"][0]
    approved = await call_op(
        w, w.session(person), "delegation.grant", {"org": w.org, "state": state}
    )
    assert approved.status_code == 200, approved.text[:400]
    code = returned_query(approved.json()["redirect_url"])["code"][0]
    redeemed = await _redeem(w, bot, key, code)
    assert redeemed.status_code == 200 and "aud_principal" not in redeemed.json(), redeemed.text
    delegated = redeemed.json()["access_token"]

    # The person reads A, with their own row, and K, not N; their audience narrows
    # nothing for a token that reads as them.
    served: dict[str, set[str]] = {}
    for ns in (a, k):
        after = await call_op(
            w, delegated, "memory.search", _search(ns, w, namespace_scope="this"), **audience
        )
        assert "delegation" not in after.json()["coverage"], after.json()["coverage"]
        served[ns] = _served(after, words)
        assert (own in after.text) == (ns == a), after.text[:600]
    assert served == {a: {a}, k: {k}}
    await _as_missing(w, delegated, n, words[n], audience)
    seen = await mirror_read(delegated)
    assert seen["found"] is True and mirrored in json.dumps(seen), seen


async def test_a_bots_own_read_for_a_person_answers_what_only_the_bot_reads_as_missing(
    world: World,
) -> None:
    """The bot reads A, which the person holds too, and B, which no person holds. Under the
    person's audience, a read of B's row by its id answers as for a row that does not
    exist, and a search across the bot's namespaces counts that row withheld and serves
    nothing of it."""
    w = world
    person = await _person(w)  # a writer on the ordinary namespace, A
    a = w.ordinary
    [b] = await _namespaces(w, 1)
    words = {a: _word(), b: _word()}
    ids = {ns: await _remember(w, ns, word) for ns, word in words.items()}
    _, _, token = await _reading_bot(w, [a, b])
    audience = {"X-Loom-Audience": f"user:{person}"}

    async def by_id(memory_id: str) -> httpx.Response:
        return await call_op(
            w, token, "memory.get_by_id", {"org": w.org, "memory_id": memory_id}, **audience
        )

    seen = await by_id(ids[a])
    assert seen.status_code == 200 and words[a] in seen.text, seen.text[:300]
    cut, unknown = await by_id(ids[b]), await by_id(str(uuid.uuid4()))
    assert cut.status_code == unknown.status_code, cut.text[:300]
    assert _without_request_id(cut) == _without_request_id(unknown), cut.text[:600]
    assert cut.json()["found"] is False and words[b] not in cut.text and b not in cut.text

    found = await call_op(w, token, "memory.search", _search(a, w), **audience)
    assert _served(found, words) == {a}, found.text[:600]
    coverage = found.json()["coverage"]
    assert coverage["withheld"].get("audience") == 1, coverage
    assert b not in json.dumps(found.json())


async def test_a_bot_reads_under_a_conversations_group_or_everyone_only_what_it_reads(
    world: World,
) -> None:
    """The person is a member of R, and bob of H. The bot holds A and three collections,
    granted to R, to H and to everyone. Under `group:R` it reads the collections granted to
    R and to everyone, under `everyone` the one granted to everyone alone: A, an ordinary
    namespace no group reads, and the others answer as namespaces that do not exist."""
    w = world
    person = await _person(w)
    groups = {"r": f"group:{await _group(w, [person])}", "h": f"group:{await _group(w, [w.bob])}"}
    creator = w.session(w.ada)
    tag = uuid.uuid4().hex[:6]
    cols = {groups["r"]: f"col-r-{tag}", groups["h"]: f"col-h-{tag}", "everyone": f"col-e-{tag}"}
    a = w.ordinary
    for col in cols.values():
        made = await call_op(w, creator, "collection.create", {"org": w.org, "namespace": col})
        assert made.status_code == 200, made.text[:300]
    bot, _, token = await _reading_bot(w, [a, *cols.values()])
    for subject, col in cols.items():
        for grantee in (subject, f"sa:{bot}"):
            grant = {"org": w.org, "namespace": col, "subject": grantee, "role": "viewer"}
            granted = await call_op(w, creator, "grants.create", grant)
            assert granted.status_code == 200, granted.text[:300]
    words = {ns: _word() for ns in (a, *cols.values())}
    for ns, word in words.items():
        await _remember(w, ns, word, writer="" if ns == a else creator)

    readable = {groups["r"]: {cols[groups["r"]], cols["everyone"]}, "everyone": {cols["everyone"]}}
    for audience, reads in readable.items():
        headers = {"X-Loom-Audience": audience}
        for ns, word in words.items():
            if ns in reads:
                read = await call_op(
                    w, token, "memory.search", _search(ns, w, namespace_scope="this"), **headers
                )
                assert _served(read, words) == {ns}, (audience, read.text[:400])
                assert (
                    read.json()["audience"] == audience
                    and "delegation" not in read.json()["coverage"]
                )
            else:
                await _as_missing(w, token, ns, word, headers)
