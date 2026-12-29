"""A consented bot's tokens on the stores a server uses, through the real routes in this
process: the person approves on the page, the bot redeems the code with a proof of its key
for a token that reads as the person and a refresh grant, and exchanges the grant for the
next token. The token reaches a namespace the person approved and holds a grant on, at the
lower of the role approved and the bot's, and answers every other as missing: one past
the bot's roles, another person's own, another org's, a repository the person may not
read; `/v1/whoami` and the request ledger name the bot and the consent, and `loom whoami`
with the token prints whoami's answer. It reads the person's mirrored copy, which neither
the bot's own token nor a trusted caller acting for the person reads, and the observed
copies the person's own fresh listing admits, which neither reads either and none of the
three is told to connect to. Revoking the consent, disabling the bot, deactivating the
person over SCIM or turning delegation off ends it on the next request, and the next
exchange is refused; another bot cannot exchange the person's grant. These run in this
process, which turns delegation on: the suite's server keeps it off."""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import jwt as pyjwt
import pytest
import pytest_asyncio

from server.core.ch import sequential_reads, set_query_tag
from tests.integration import _in_process
from tests.integration._delegation import (
    FRONT_DOOR,
    ORIGIN,
    RETURN,
    World,
    add_namespace,
    approved_code,
    call_op,
    exchange,
    redeem,
    stored_now,
)
from tests.integration._delegation import world as world  # the fixture
from tests.integration._resources import grant_rows, register_rows, unique_org

pytestmark = pytest.mark.asyncio

ISSUER = ORIGIN


@pytest_asyncio.fixture
async def served(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[tuple[Any, httpx.AsyncClient]]:
    """The consent tests' server, with `/v1/whoami`, MCP, the org admins' bot listing, a
    fixed issuer, so a key's client assertion names this token endpoint, `FRONT_DOOR` a
    trusted caller, and the outermost middleware the server's op routes run under, which
    commits what a read of a mirrored copy defers before its answer."""
    from server.auth import oauth, revocation, routes
    from server.auth.context import set_current_auth
    from server.core.request_tail import RequestTailMiddleware
    from server.identity.app.admin_account_routes import org_router
    from server.identity.app.admin_account_routes import router as admin_router
    from server.settings import settings
    from server.transport import http as http_transport
    from server.transport import mcp as mcp_transport
    from server.transport.request_scope import HTTPApplication

    monkeypatch.setattr(settings, "auth_required", True)
    monkeypatch.setattr(settings, "identity_provider", "")
    monkeypatch.setattr(settings, "oauth_login_provider", "password")
    monkeypatch.setattr(settings, "oauth_issuer", ISSUER)
    monkeypatch.setattr(settings, "auth_delegation_enabled", True)
    monkeypatch.setattr(settings, "trusted_callers", FRONT_DOOR)
    set_query_tag("test.delegation_tokens")
    async with _in_process.stores() as ch:
        await revocation.refresh()
        app = HTTPApplication()
        app.include_router(http_transport.build_router())
        app.include_router(admin_router)
        app.include_router(org_router)
        mcp_transport.attach(app)
        routes.attach(app)
        oauth.attach(app)
        app.add_middleware(RequestTailMiddleware)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url=ISSUER, timeout=60.0) as client:
            yield ch, client
    set_current_auth(None)


def _operator(w: World) -> str:
    return str(
        w.mint(
            org="*",
            namespaces=["*"],
            roles=["platform_admin"],
            subject="operator@example.com",
            is_service_account=False,
        )
    )


async def _keyed_bot(w: World, name: str, *also: str) -> str:
    """A consented bot of the world's org, viewer on the ordinary and the restricted
    namespace and on `also`; its private key, which `w.keys` holds too."""
    body = {
        "name": name,
        "org": w.org,
        "namespace_roles": [f"{ns}=viewer" for ns in (w.ordinary, w.restricted, *also)],
        "generate_key": True,
        "delegation": "consented",
        "redirect_uris": [RETURN],
    }
    r = await w.client.post(
        "/v1/admin/bots.create", json=body, headers={"Authorization": f"Bearer {_operator(w)}"}
    )
    assert r.status_code == 200, r.text[:400]
    w.keys[name] = str(r.json()["private_key_pem"])
    return w.keys[name]


async def _grant_ada(w: World, ns: str, *, org: str = "", revoked: bool = False) -> None:
    """Grant ada writer on `ns`, or with `revoked` revoke her grant there at a later
    version, and drop the grants this process keeps."""
    from server.core import grant_cache

    now = stored_now()
    row = {
        "org": org or w.org,
        "namespace": ns,
        "subject": w.ada,
        "role": "writer",
        "granted_at": now,
        "granted_by": "owner@example.com",
        "revoked_at": now if revoked else None,
        "version": 2 if revoked else 1,
        "status": "active",
    }
    await grant_rows(w.ch, [row])
    grant_cache.clear()


async def _search(w: World, token: str, ns: str, *, org: str = "") -> httpx.Response:
    body = {"org": org or w.org, "namespace": ns, "query": "refund"}
    return await call_op(w, token, "memory.search", body)


async def _tokens(w: World, bot: str, key: str) -> tuple[str, str]:
    r = await redeem(w, bot, key, await approved_code(w, bot))
    assert r.status_code == 200, r.text[:400]
    return str(r.json()["access_token"]), str(r.json()["refresh_token"])


async def _ledger(w: World, op: str) -> list[tuple[str, str]]:
    """(subject, impersonated_by) of the org's ledger rows of `op` that succeeded, once
    one has landed or 30 s have passed: this process queues a row after its answer."""
    from server.observability import events

    deadline = time.monotonic() + 30
    while True:
        await events.get_emitter().flush_now()
        with sequential_reads():
            rows = await w.ch.query_all(
                "SELECT subject, impersonated_by FROM loom.agent_events"
                " WHERE org = {org:String} AND operation = {op:String} AND success = 1",
                params={"org": w.org, "op": op},
            )
        if rows or time.monotonic() > deadline:
            return [(str(r["subject"]), str(r["impersonated_by"])) for r in rows]
        await asyncio.sleep(0.5)


async def test_a_consented_bot_reads_as_the_person_within_its_roles(world: World) -> None:
    w = world
    bot = f"desk{uuid.uuid4().hex[:6]}x"
    key = await _keyed_bot(w, bot)
    await _grant_ada(w, w.ordinary)
    code = await approved_code(w, bot)
    r = await redeem(w, bot, key, code)
    assert r.status_code == 200, r.text[:400]
    token, grant = r.json()["access_token"], r.json()["refresh_token"]
    claims = pyjwt.decode(token, options={"verify_signature": False})
    assert (claims["sub"], claims["act"]) == (w.ada, {"sub": f"sa:{bot}"})
    # ada can read the ordinary namespace alone: the page offered nothing else.
    assert claims["ns_roles"] == {w.ordinary: "viewer"}

    who = await w.client.get("/v1/whoami", headers={"Authorization": f"Bearer {token}"})
    body = who.json()
    assert (body["subject"], body["act"], body["acting_for_mode"]) == (
        w.ada,
        f"sa:{bot}",
        "delegated",
    ), body
    assert body["delegation_id"] == claims["delegation_id"] and body["impersonated_by"] == ""

    assert (await _search(w, token, w.ordinary)).status_code == 200
    # The ledger names the person as the caller and the bot as the party acting for them.
    assert await _ledger(w, "memory.search") == [(w.ada, f"sa:{bot}")]
    restricted, missing = (
        await _search(w, token, w.restricted),
        await _search(w, token, f"nope-{uuid.uuid4().hex[:6]}"),
    )
    assert restricted.status_code == missing.status_code != 200, restricted.text[:300]
    assert restricted.json()["detail"]["code"] == missing.json()["detail"]["code"]

    nxt = await exchange(w, bot, key, grant)
    assert nxt.status_code == 200, nxt.text[:400]
    exchanged = pyjwt.decode(nxt.json()["access_token"], options={"verify_signature": False})
    assert exchanged["delegation_id"] == claims["delegation_id"]
    spent = await redeem(w, bot, key, code)
    assert (spent.status_code, spent.json()["error"]) == (400, "invalid_grant")


async def test_loom_whoami_prints_the_delegation_tokens_whoami_answer(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    """Fails when `loom whoami` with a consented bot's token prints other than
    `/v1/whoami`'s answer for it after the credential and server it asked, or the answer
    names another acting party or mode than the bot and `delegated`. The command runs in a
    thread, and this loop answers its request through the routes above."""
    from loom import cli
    from loom._address import server_shown

    w = world
    bot = f"desk{uuid.uuid4().hex[:6]}x"
    token, _ = await _tokens(w, bot, await _keyed_bot(w, bot))
    who = await w.client.get("/v1/whoami", headers={"Authorization": f"Bearer {token}"})
    loop = asyncio.get_running_loop()

    def answer(request: httpx.Request) -> httpx.Response:
        sent = w.client.get(request.url.path, headers=request.headers)
        r = asyncio.run_coroutine_threadsafe(sent, loop).result(timeout=60)
        return httpx.Response(r.status_code, json=r.json())

    real = httpx.Client

    def client(*args: Any, **kw: Any) -> httpx.Client:
        kw["transport"] = httpx.MockTransport(answer)
        return real(*args, **kw)

    for name in ("LOOM_PROFILE", "LOOM_CLIENT_ID", "LOOM_API_KEY_FILE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("LOOM_API_KEY", token)
    monkeypatch.setenv("LOOM_BASE_URL", ISSUER)
    monkeypatch.setattr("loom.credentials.CREDENTIALS_FILE", tmp_path / "credentials")
    monkeypatch.setattr("loom.transport.TOKEN_FILE", tmp_path / "token")
    monkeypatch.setattr("loom.credentials.httpx.Client", client)
    capsys.readouterr()
    assert await asyncio.to_thread(cli.main, ["whoami"], "loom") == 0
    printed = json.loads(capsys.readouterr().out)
    assert printed == {"credential": "LOOM_API_KEY", "server": server_shown(ISSUER), **who.json()}
    assert (printed["act"], printed["acting_for_mode"]) == (f"sa:{bot}", "delegated")


async def test_a_namespace_the_person_holds_no_grant_on_answers_as_missing(
    world: World,
) -> None:
    """The consent names the ordinary namespace and the bot is viewer there, but ada's
    grant on it is revoked since she approved: the token reads it as a namespace that does
    not exist."""
    w = world
    bot = f"desk{uuid.uuid4().hex[:6]}x"
    token, _ = await _tokens(w, bot, await _keyed_bot(w, bot))
    await _grant_ada(w, w.ordinary, revoked=True)
    refused = await _search(w, token, w.ordinary)
    missing = await _search(w, token, f"nope-{uuid.uuid4().hex[:6]}")
    assert refused.status_code == missing.status_code != 200, refused.text[:300]
    assert refused.json()["detail"]["code"] == missing.json()["detail"]["code"]


async def test_a_delegation_token_reads_nothing_past_the_bots_roles_or_the_persons_org(
    world: World,
) -> None:
    """Each answers as a namespace that does not exist, on `memory.search` and
    `search.query`: a namespace ada holds a grant on that is none of the bot's roles;
    bob's own namespace, which the bot holds a role on and ada holds no grant on; and, in
    another org, a namespace of the ordinary one's name that ada holds a grant on."""
    w = world
    tag = uuid.uuid4().hex[:6]
    beyond, bobs, other_org = f"beyond-{tag}", f"personal-bob-{tag}", unique_org("delegation-b")
    await add_namespace(w.ch, w.org, beyond, classification="standard")
    now = stored_now()
    own = {
        "org": w.org,
        "namespace": bobs,
        "owner_email": w.bob,
        "description": "",
        "active": True,
        "visibility": "private",
        "created_at": now,
        "updated_at": now,
    }
    await register_rows(w.ch, [own])
    await add_namespace(w.ch, other_org, w.ordinary, classification="standard")
    for org, ns in ((w.org, w.ordinary), (w.org, beyond), (other_org, w.ordinary)):
        await _grant_ada(w, ns, org=org)
    bot = f"desk{uuid.uuid4().hex[:6]}x"
    token, _ = await _tokens(w, bot, await _keyed_bot(w, bot, bobs))
    assert (await _search(w, token, w.ordinary)).status_code == 200

    missing = f"nope-{tag}"
    for org, ns in ((w.org, beyond), (w.org, bobs), (other_org, w.ordinary)):
        for op in ("memory.search", "search.query"):

            async def read(namespace: str, op: str = op, org: str = org) -> httpx.Response:
                body = {"org": org, "namespace": namespace, "query": "refund", "top_k": 10}
                return await call_op(w, token, op, body)

            refused, gone = await read(ns), await read(missing)
            assert refused.status_code == gone.status_code != 200, (org, ns, op, refused.text)
            assert refused.json()["detail"]["code"] == gone.json()["detail"]["code"], (ns, op)


async def test_the_persons_mirrored_copy_is_served_to_the_delegation_token_alone(
    world: World,
) -> None:
    """A mirrored copy whose access list admits ada: the delegation token is served it,
    as ada's own reads are, and neither the bot's own token nor a trusted caller acting for
    ada, strictly or by attribution, is: each reads mirrors as nobody."""
    from server.auth.jwt import mint_token
    from server.knowledge.domain.access_list import AccessList
    from tests.integration import _mirrored_copy

    w = world
    await _grant_ada(w, w.ordinary)
    nonce = f"zq{uuid.uuid4().hex[:12]}"
    copy = await _mirrored_copy.install(
        w.org, w.ordinary, f"{nonce} minutes of the harbour board", AccessList(owner=w.ada)
    )
    bot = f"desk{uuid.uuid4().hex[:6]}x"
    token, _ = await _tokens(w, bot, await _keyed_bot(w, bot))
    get = {"org": w.org, "namespace": w.ordinary, "source_uri": copy.public_uri}

    async def fetched(bearer: str, **headers: str) -> dict[str, Any]:
        r = await call_op(w, bearer, "knowledge.get", get, **headers)
        assert r.status_code == 200, r.text[:300]
        return dict(r.json())

    served = await fetched(token)
    assert served["found"] is True and nonce in json.dumps(served), served

    def front_door(flags: dict[str, str] | None) -> str:
        return mint_token(
            subject=FRONT_DOOR,
            org=w.org,
            namespaces=[w.ordinary],
            roles=[],
            ns_roles={w.ordinary: "viewer"},
            ttl_seconds=600,
            bot_flags=flags,
        )

    for name, bearer, headers in (
        ("the bot's own token", await w.bot_token(bot), {}),
        ("strict acting-for", front_door({"acting_for": "strict"}), {"X-Loom-On-Behalf-Of": w.ada}),
        ("attribution acting-for", front_door(None), {"X-Loom-On-Behalf-Of": w.ada}),
    ):
        answer = await fetched(bearer, **headers)
        assert answer["found"] is False and nonce not in json.dumps(answer), (name, answer)


async def test_the_persons_observed_copies_are_read_as_her_own_listing_admits(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An observed source with one copy whose presenter set names ada and one whose set
    names bob alone. Before ada presents, her own session is told to connect to it and no
    bot call is. Once she presents with a fresh complete listing, the delegation token
    finds and reads her copy and not bob's, and neither the bot's own token nor a trusted
    caller acting for ada finds, reads or is answered with either through `search.query`,
    `knowledge.get` or `assistant.ask`."""
    from server.auth.jwt import mint_token
    from tests.integration import _observed_copy
    from tests.integration._resources import mirrored_sources_on

    mirrored_sources_on(monkeypatch)
    w = world
    await _grant_ada(w, w.ordinary)
    nonce = f"zq{uuid.uuid4().hex[:12]}"
    hers = await _observed_copy.install(
        w.org, w.ordinary, f"{nonce} minutes of the harbour board", [w.ada]
    )
    bobs = await _observed_copy.add_copy(hers, f"{nonce} agenda of the harbour board", [w.bob])
    copies = {hers.public_uri, bobs.public_uri}
    at = {"org": w.org, "namespace": w.ordinary}
    bot = f"desk{uuid.uuid4().hex[:6]}x"
    token, _ = await _tokens(w, bot, await _keyed_bot(w, bot))

    def front_door(flags: dict[str, str] | None) -> str:
        return mint_token(
            subject=FRONT_DOOR,
            org=w.org,
            namespaces=[w.ordinary],
            roles=[],
            ns_roles={w.ordinary: "viewer"},
            ttl_seconds=600,
            bot_flags=flags,
        )

    bots = {
        "the bot's own token": (await w.bot_token(bot), {}),
        "strict acting-for": (front_door({"acting_for": "strict"}), {"X-Loom-On-Behalf-Of": w.ada}),
        "attribution acting-for": (front_door(None), {"X-Loom-On-Behalf-Of": w.ada}),
    }

    async def searched(bearer: str, **headers: str) -> dict[str, Any]:
        body = {**at, "query": nonce, "search_mode": "lexical", "coverage": "full"}
        r = await call_op(w, bearer, "knowledge.search", body, **headers)
        assert r.status_code == 200, r.text[:300]
        return dict(r.json())

    async def found(bearer: str, **headers: str) -> set[str]:
        """The copies `search.query` finds and `knowledge.get` reads for `bearer`."""
        body = {**at, "query": nonce, "sections": ["knowledge"], "min_similarity": 0}
        r = await call_op(w, bearer, "search.query", body, **headers)
        assert r.status_code == 200, r.text[:300]
        hits = {h["source_uri"] for h in r.json()["knowledge"]["results"]} & copies
        for uri in sorted(copies):
            got = await call_op(w, bearer, "knowledge.get", {**at, "source_uri": uri}, **headers)
            assert got.status_code in (200, 404), got.text[:300]
            if got.status_code == 200 and got.json().get("found") is True:
                hits.add(uri)
        return hits

    told = await searched(w.session(w.ada))
    assert [n["name"] for n in told["coverage"]["connect_to_read"]] == [_observed_copy.NAME]
    for name, (bearer, headers) in {"the delegation token": (token, {}), **bots}.items():
        answer = await searched(bearer, **headers)
        assert not answer["coverage"].get("connect_to_read"), (name, answer["coverage"])

    await _observed_copy.present(hers, w.ada)
    assert await found(token) == {hers.public_uri}
    for name, (bearer, headers) in bots.items():
        assert await found(bearer, **headers) == set(), name
        ask = {**at, "question": "What do the minutes of the harbour board say?"}
        asked = await call_op(w, bearer, "assistant.ask", ask, **headers)
        assert asked.status_code < 500 or "not_configured" in asked.text, (name, asked.text[:300])
        leaked = [
            s for s in (nonce, hers.public_uri, bobs.public_uri, hers.mirror) if s in asked.text
        ]
        assert not leaked, (name, leaked)


async def _deactivate_over_scim(email: str, monkeypatch: pytest.MonkeyPatch) -> str:
    """Deactivate `email` as an identity provider's PATCH does (`scim.update`); the SCIM
    user's id."""
    from server.auth import account_lifecycle, revocation, scim
    from server.knowledge.app.connected_accounts import stop_subjects

    async def no_wait(cutoff: Any) -> None:
        return None

    monkeypatch.setattr(revocation, "wait_out", no_wait)
    # A direct call needs the downstream cleanup the HTTP root binds.
    monkeypatch.setattr(account_lifecycle, "_stopper", stop_subjects)
    user = await scim.create(email, email, active=True, emails=[])
    await scim.update(user["id"], active=False)
    return str(user["id"])


async def _forget_scim_user(w: World, uid: str, email: str) -> None:
    """Remove the SCIM user and its revocations: neither names the org the run purges."""
    from server.auth import pg_revocation
    from server.auth.revocation import SCIM_PREFIX
    from server.core import governance_journal, pg

    with governance_journal.ungoverned("the test's own SCIM user removed"):
        if pg.enabled():
            await pg.execute("DELETE FROM loom.scim_users WHERE id = $1", uid)
            await pg.execute(
                "DELETE FROM loom.revoked_tokens WHERE kind = $1 AND key = $2",
                *pg_revocation.split(SCIM_PREFIX + email),
            )
            return
        await w.ch.execute(
            "ALTER TABLE loom.scim_users DELETE WHERE id = {id:String} SETTINGS mutations_sync = 2",
            params={"id": uid},
        )
        await w.ch.execute(
            "ALTER TABLE loom.revoked_tokens DELETE WHERE jti = {jti:String} "
            "SETTINGS mutations_sync = 2",
            params={"jti": SCIM_PREFIX + email},
        )


@pytest.mark.parametrize("ending", ["revoke", "disable", "scim", "setting"])
async def test_an_ended_consent_bot_person_or_setting_refuses_the_next_request_and_exchange(
    world: World, monkeypatch: pytest.MonkeyPatch, ending: str
) -> None:
    from server.auth import consent, revocation
    from server.settings import settings

    w = world
    bot = f"desk{uuid.uuid4().hex[:6]}x"
    key = await _keyed_bot(w, bot)
    await _grant_ada(w, w.ordinary)
    token, grant = await _tokens(w, bot, key)
    assert (await _search(w, token, w.ordinary)).status_code == 200
    scim_user = ""
    try:
        if ending == "revoke":
            cid = pyjwt.decode(token, options={"verify_signature": False})["delegation_id"]
            await consent.revoke(
                w.org, consent.ConsentKey(bot, w.ada, cid), by=w.ada, reason="test"
            )
        elif ending == "disable":
            r = await w.client.post(
                "/v1/admin/bots.disable",
                json={"name": bot},
                headers={"Authorization": f"Bearer {_operator(w)}"},
            )
            assert r.status_code == 200, r.text[:300]
        elif ending == "scim":
            scim_user = await _deactivate_over_scim(w.ada, monkeypatch)
        else:
            monkeypatch.setattr(settings, "auth_delegation_enabled", False)
        # Within the revocation poll and the cached person checks, polled.
        deadline = time.monotonic() + 35
        while True:
            await revocation.refresh()
            r = await _search(w, token, w.ordinary)
            if r.status_code != 200 or time.monotonic() > deadline:
                break
            await asyncio.sleep(1)
        assert r.status_code == 401, r.text[:300]
        # A disable's cutoff may fall in the token's own second: the bot's row refuses it
        # then. A SCIM deactivation revokes the person, or provisioning refuses them, which
        # the wire names `invalid`.
        reasons = {
            "revoke": {"delegation_required"},
            "disable": {"revoked", "delegation_inactive"},
            "scim": {"revoked", "invalid"},
            "setting": {"delegation_inactive"},
        }
        assert r.json()["detail"]["reason"] in reasons[ending], r.text[:300]
        again = await exchange(w, bot, key, grant)
        assert again.status_code in (400, 401) and "access_token" not in again.json(), again.text
    finally:
        if scim_user:
            await _forget_scim_user(w, scim_user, w.ada)


async def test_another_bot_cannot_exchange_the_persons_refresh_grant(world: World) -> None:
    w = world
    bot, other = f"desk{uuid.uuid4().hex[:6]}x", f"desk{uuid.uuid4().hex[:6]}y"
    _, grant = await _tokens(w, bot, await _keyed_bot(w, bot))
    r = await exchange(w, other, await _keyed_bot(w, other), grant)
    assert (r.status_code, r.json()["error"]) == (400, "invalid_grant"), r.text[:300]
    assert "access_token" not in r.json()


async def test_a_delegation_token_reads_a_repository_only_within_the_persons_reach(
    served: tuple[Any, httpx.AsyncClient], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The bot rule a strict bot's call keeps, for a delegation token whose bot is viewer
    on each repository below: an org-readable repository is read with no grant; a standard
    one the person has not joined, and a restricted one they hold no direct grant on,
    answer as missing, with no hint about joining; a direct grant admits the restricted
    one; and an org-readable one answers as missing once neither its entry nor
    `LOOM_CODE_ORG_READABLE` makes it so. The gate runs on the deployment's grant store,
    with the repositories as the deployment's entries."""
    from server.auth.authz import check_authorized
    from server.auth.jwt import mint_token, verify_token
    from server.operations.base import Role
    from server.settings import settings

    ch, _ = served
    org, tag = unique_org("delegation-code"), uuid.uuid4().hex[:6]
    readable, standard, restricted = (f"code-{kind}-{tag}" for kind in ("a", "b", "s"))
    granted, ungranted = f"pat-{tag}@example.com", f"lee-{tag}@example.com"

    def entries(org_readable: bool) -> str:
        reach = (
            (readable, {"org_readable": org_readable}),
            (standard, {}),
            (restricted, {"classification": "restricted"}),
        )
        return json.dumps(
            [{"org": org, "namespace": ns, "repo": f"example/{ns}", **e} for ns, e in reach]
        )

    monkeypatch.setattr(settings, "code_self_service_enabled", False)
    monkeypatch.setattr(settings, "code_org_readable", False)
    monkeypatch.setattr(settings, "code_repos_json", entries(True))
    repositories = (readable, standard, restricted)

    def reading_as(person: str) -> Any:
        consent_id, now = uuid.uuid4().hex, int(time.time())
        return verify_token(
            mint_token(
                person,
                org,
                list(repositories),
                [],
                ns_roles=dict.fromkeys(repositories, "viewer"),
                ttl_seconds=300,
                is_service_account=False,
                issued_at=now,
                parents=[consent_id],
                parent_subjects=[f"sa:desk-{tag}"],
                parent_iats=[now],
                creator=person,
                reads_as_creator=True,
                ceiling_bound=True,
                act=f"sa:desk-{tag}",
                delegation_id=consent_id,
            )
        )

    async def refusal(person: str, namespace: str) -> str | None:
        """The gate's refusal of the token's read for `person`, the namespace's name
        blanked; None when it is admitted."""
        try:
            await check_authorized(reading_as(person), Role.VIEWER, org, namespace)
        except PermissionError as e:
            return str(e).replace(namespace, "<ns>")
        return None

    direct = {
        "org": org,
        "namespace": restricted,
        "subject": granted,
        "role": "viewer",
        "granted_at": stored_now(),
        "granted_by": "ops",
        "revoked_at": None,
        "version": 1,
        "status": "active",
    }
    await grant_rows(ch, [direct])
    gone = await refusal(ungranted, f"code-nope-{tag}")
    assert gone is not None and "join" not in gone.lower(), gone
    assert await refusal(ungranted, readable) is None
    assert await refusal(ungranted, standard) == gone
    assert await refusal(ungranted, restricted) == gone
    assert await refusal(granted, restricted) is None
    monkeypatch.setattr(settings, "code_repos_json", entries(False))
    assert await refusal(ungranted, readable) == gone
