"""A headless bot's three ways into one org's mirrored documents, through the real routes in
this process: a person's own session, the bot's own token, whose identity label a
namespace administrator maps on each source, and the bot's delegation token for that
person. Fetch, search and listing agree for each caller: the bot's own token reads the
copies whose lists name a principal its label maps to, and never a copy whose list names
only the person; its delegation token reads exactly what the person reads, within the
bot's roles; no answer of either names a namespace outside the bot's roles; and every
token the bot holds introspects to roles within them. An assistant answer reads under a
token minted from its caller's, and that token reads what its caller reads. What a model
answers each caller is compared by `bench/bot_parity_replay.py`, on request only."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
import pytest_asyncio

from server.core import instances
from server.core.ch import set_query_tag
from server.knowledge.domain.access_list import AccessList, to_json
from tests.integration import _in_process, _mirrored_copy
from tests.integration._delegation import (
    FRONT_DOOR,
    RETURN,
    World,
    add_grant,
    add_namespace,
    approved_code,
    call_op,
    redeem,
    stored_now,
)
from tests.integration._delegation import world as world  # the fixture
from tests.integration._resources import register_rows
from tests.integration.test_delegation_tokens import (
    ISSUER,
    _grant_ada,
    _operator,
)

pytestmark = pytest.mark.asyncio

SERVICE = "svc-desk@example.com"
GROUP = "support-team@example.com"
LABEL = "svc"


@pytest_asyncio.fixture
async def served(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[tuple[Any, httpx.AsyncClient]]:
    """The delegation tokens' server, its operations behind the request tail a mirrored
    read needs, on a fleet this process alone stands for."""
    from server.auth import oauth, revocation, routes
    from server.auth.context import set_current_auth
    from server.identity.app.admin_account_routes import router as admin_router
    from server.settings import settings
    from server.transport import http as http_transport
    from server.transport.request_scope import HTTPApplication

    async def every_replica_current(ch: Any, migration: int) -> bool | None:
        return True  # this process sends no heartbeat

    monkeypatch.setattr(settings, "auth_required", True)
    monkeypatch.setattr(settings, "identity_provider", "")
    monkeypatch.setattr(settings, "oauth_login_provider", "password")
    monkeypatch.setattr(settings, "oauth_issuer", ISSUER)
    monkeypatch.setattr(settings, "auth_delegation_enabled", True)
    monkeypatch.setattr(settings, "trusted_callers", FRONT_DOOR)
    monkeypatch.setattr(instances, "fleet_state", every_replica_current)
    set_query_tag("test.headless_bot_parity")
    async with _in_process.stores() as ch:
        await revocation.refresh()
        app = HTTPApplication()
        http_transport.attach(app)
        app.include_router(admin_router)
        routes.attach(app)
        oauth.attach(app)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url=ISSUER, timeout=60.0) as client:
            yield ch, client
    set_current_auth(None)


@dataclass
class Parity:
    """The delegation world's org, with the person ada (a verified email, a grant on the
    ordinary namespace); a bot `bot` that declares LABEL, reads both of the world's
    namespaces as a viewer (with the direct grant the restricted one asks of it) and
    reads as people who consent; and `outside`, a namespace it holds no role on. Each of
    the three namespaces holds a mirrored source `drive` that maps LABEL to SERVICE and
    GROUP, whose copies are named by a word in their address, title and text: `words`
    holds the words of each namespace's copies."""

    w: World
    bot: str
    key: str
    outside: str
    words: dict[str, dict[str, str]] = field(default_factory=dict)

    @property
    def ceiling(self) -> dict[str, str]:
        return {self.w.ordinary: "viewer", self.w.restricted: "viewer"}


async def _source(w: World, namespace: str, copies: dict[str, AccessList]) -> dict[str, str]:
    """A mirrored source `drive` of `namespace` with a current listing and one copy per
    entry of `copies`, its list the entry's; a current members row of GROUP that lists
    ada. The words, by copy kind."""
    from server.core.naming import new_mirror_name
    from server.knowledge.domain.sources import KnowledgeSource
    from server.knowledge.store import mirrors, sources

    source, mirror = str(uuid.uuid4()), new_mirror_name()
    now = datetime.now(UTC).replace(microsecond=0)
    await sources.insert_source(
        KnowledgeSource(
            org=w.org,
            namespace=namespace,
            name="drive",
            kind="gdrive",
            source_id=source,
            created_at=now,
            items=[{"type": "folder", "id": "shared-folder"}],
            access="mirrored",
            active=True,
        )
    )
    await mirrors.add_mirror(w.org, namespace, mirror)
    await mirrors.record_listing(w.org, mirror, source, "drive", now)
    words = {kind: f"{kind}{uuid.uuid4().hex[:10]}" for kind in copies}
    for kind, access in copies.items():
        word = words[kind]
        await _mirrored_copy.document(
            w.org,
            mirror,
            f"gdrive:{word}#{source}",
            f"{word} holds the desk's notes on refunds.",
            title=f"{word} notes",
            access_json=to_json(access),
            tags=("source-id:" + source,),
        )
    members = {
        "org": w.org,
        "namespace": mirror,
        "source_id": source,
        "group": GROUP,
        "name": "Support team",
        "members": [w.ada],
        "read_at": datetime.now(UTC),
        "deleted": False,
        "version": int(datetime.now(UTC).timestamp() * 1_000_000),
    }
    await w.ch.insert("loom.knowledge_group_members", [members])
    return words


@pytest_asyncio.fixture
async def parity(world: World) -> Parity:
    w = world
    bot = f"desk{uuid.uuid4().hex[:6]}x"
    body = {
        "name": bot,
        "org": w.org,
        "namespace_roles": [f"{w.ordinary}=viewer", f"{w.restricted}=viewer"],
        "generate_key": True,
        "delegation": "consented",
        "redirect_uris": [RETURN],
        "reads_as": [LABEL],
    }
    made = await call_op(w, _operator(w), "admin/bots.create", body)
    assert made.status_code == 200, made.text[:400]
    p = Parity(w, bot, str(made.json()["private_key_pem"]), f"plans-{bot}")
    w.keys[bot] = p.key  # the consent page's link is asked for with the bot's own token
    await add_namespace(w.ch, w.org, p.outside, classification="standard")
    await _grant_ada(w, w.ordinary)
    # A restricted namespace admits a bot only on a direct grant to its own subject.
    await add_grant(w.ch, w.org, w.restricted, f"sa:{bot}", "viewer")
    # ada's verified email, which her copies' lists name.
    verified = {
        "org": w.org,
        "namespace": f"person-{bot}",
        "owner_email": w.ada,
        "contact_email": w.ada,
        "password_hash": "",
        "description": "",
        "active": True,
        "visibility": "private",
        "created_at": stored_now(),
        "updated_at": stored_now(),
    }
    await register_rows(w.ch, [verified])
    person, service = AccessList(emails=(w.ada,)), AccessList(emails=(SERVICE,))
    lists = {
        w.ordinary: {"person": person, "service": service, "group": AccessList(groups=(GROUP,))},
        w.restricted: {"service": service},
        p.outside: {"service": service},
    }
    for namespace, copies in lists.items():
        p.words[namespace] = await _source(w, namespace, copies)
        admin = w.mint(
            org=w.org,
            namespaces=[namespace],
            roles=["admin"],
            subject="owner@example.com",
            is_service_account=False,
            session_id=uuid.uuid4().hex,
        )
        mapping = {LABEL: [f"user:{SERVICE}", f"group:{GROUP}"]}
        body = {"org": w.org, "namespace": namespace, "name": "drive", "reads_as": mapping}
        # A mapping that adds a target stores with the hash of its dry run.
        dry = await call_op(w, str(admin), "knowledge.source.update", {**body, "dry_run": True})
        assert dry.status_code == 200, dry.text[:400]
        body["preview_sha256"] = dry.json()["preview_sha256"]
        mapped = await call_op(w, str(admin), "knowledge.source.update", body)
        assert mapped.status_code == 200, mapped.text[:400]
        assert mapped.json()["labels_without_bot"] == []
    return p


async def _own_token(p: Parity) -> str:
    """The bot's own token, for a proof signed with its key."""
    return await p.w.bot_token(p.bot)


async def _delegated_token(p: Parity) -> str:
    """The bot's token that reads as ada, who approved it on the consent page."""
    r = await redeem(p.w, p.bot, p.key, await approved_code(p.w, p.bot))
    assert r.status_code == 200, r.text[:400]
    return str(r.json()["access_token"])


@dataclass
class Seen:
    """The copy words a caller's reads of one namespace showed, by read, and every answer."""

    by_read: dict[str, set[str]]
    answers: list[httpx.Response]

    @property
    def words(self) -> set[str]:
        """The one set every read agrees on."""
        (agreed,) = {frozenset(found) for found in self.by_read.values()}
        return set(agreed)


async def _seen(p: Parity, token: str, namespace: str) -> Seen:
    """What `token` reads of `namespace`'s copies by fetch, search and listing."""
    scope = {"org": p.w.org, "namespace": namespace}
    words = p.words[namespace].values()
    by_read: dict[str, set[str]] = {"fetch": set(), "search": set(), "list": set()}
    answers: list[httpx.Response] = []

    async def call(op: str, body: dict[str, Any]) -> httpx.Response:
        r = await call_op(p.w, token, op, {**scope, **body})
        answers.append(r)
        return r

    for word in words:
        got = await call("knowledge.get", {"source_uri": f"gdrive:{word}"})
        if got.status_code == 200 and got.json().get("found") and word in got.text:
            by_read["fetch"].add(word)
        found = await call("knowledge.search", {"query": word})
        if found.status_code == 200 and word in found.text:
            by_read["search"].add(word)
    listed = await call("knowledge.list", {})
    if listed.status_code == 200:
        by_read["list"] = {word for word in words if word in listed.text}
    return Seen(by_read, answers)


async def test_the_bots_own_token_reads_what_its_label_maps_and_its_delegation_what_the_person_reads(
    parity: Parity,
) -> None:
    p, w = parity, parity.w
    person = w.session(w.ada)
    own, delegated = await _own_token(p), await _delegated_token(p)
    ordinary, restricted = p.words[w.ordinary], p.words[w.restricted]

    person_seen = await _seen(p, person, w.ordinary)
    assert person_seen.words == {ordinary["person"], ordinary["group"]}, person_seen.by_read
    own_seen = await _seen(p, own, w.ordinary)
    # A copy whose list names only ada is never the bot's own.
    assert own_seen.words == {ordinary["service"], ordinary["group"]}, own_seen.by_read
    assert (await _seen(p, delegated, w.ordinary)).words == person_seen.words

    # The restricted namespace: the bot reads it on its direct grant; ada holds no grant
    # there, so neither she nor her delegation reads it.
    assert (await _seen(p, own, w.restricted)).words == {restricted["service"]}
    assert (await _seen(p, person, w.restricted)).words == set()
    assert (await _seen(p, delegated, w.restricted)).words == set()

    # Outside the bot's roles: however mapped, no answer of a bot token names the copy or
    # the namespace beyond the request's own echo.
    for token in (own, delegated):
        outside = await _seen(p, token, p.outside)
        assert outside.words == set()
        for r in outside.answers:
            assert r.status_code != 200, r.text[:300]
            assert not any(word in r.text for word in p.words[p.outside].values()), r.text[:300]


async def _answer_token(token: str, namespace: str) -> str:
    """The token an answer to a question asked with `token` on `namespace` reads under, as
    `assistant.ask` mints it for a client that declares session protection
    (`runtime.answer_token`). Every tool call of the answer runs with it, so what it reads
    is what the answer can cite."""
    from server.assistant.app import runtime
    from server.auth.jwt import authenticate_token
    from server.auth.session_protection import request_declaration

    caller = await authenticate_token(token)
    with request_declaration({"headers": [(b"x-loom-session-protection", b"v1")]}):
        token, _ = await runtime.answer_token(
            caller, caller.org, (namespace,), [namespace], mirrored=True
        )
    return token


async def test_each_callers_answer_reads_what_the_caller_reads(parity: Parity) -> None:
    from server.core import grant_cache

    p, w = parity, parity.w
    ordinary = p.words[w.ordinary]
    # An answer's token is delegated within its caller's grant on the namespace, which the
    # bot's roles alone are not: the bot holds a direct one there too.
    await add_grant(w.ch, w.org, w.ordinary, f"sa:{p.bot}", "viewer")
    grant_cache.clear()
    callers = {
        "own": (await _own_token(p), {ordinary["service"], ordinary["group"]}),
        "delegated": (await _delegated_token(p), {ordinary["person"], ordinary["group"]}),
        "person": (w.session(w.ada), {ordinary["person"], ordinary["group"]}),
    }
    for caller, (token, words) in callers.items():
        answer = await _answer_token(token, w.ordinary)
        seen = await _seen(p, answer, w.ordinary)
        # The bot's own answer reads through the label's mapping, never ada's own copy.
        assert seen.words == words, (caller, seen.by_read)


async def test_every_token_the_bot_holds_introspects_within_its_roles(parity: Parity) -> None:
    p = parity
    for token in (await _own_token(p), await _delegated_token(p)):
        r = await p.w.client.get("/v1/whoami", headers={"Authorization": f"Bearer {token}"})
        assert r.status_code == 200, r.text[:300]
        who = r.json()
        held = dict(who.get("ns_roles") or {})
        assert held and held.items() <= p.ceiling.items(), who
        assert set(who["namespaces"]) <= set(p.ceiling), who
        assert {role.lower() for role in who["wielded_roles"]} <= {"viewer"}, who
