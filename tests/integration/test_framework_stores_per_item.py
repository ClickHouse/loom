"""Framework stores, sessions and chat memories against a running Loom: each reads back its
own rows as reads the client makes on its own. At each `automatic_per_item` setting
(`"own"`, `False`, `True`) every read a store makes of its rows carries `X-Loom-Read:
automatic` and the setting as `include_per_item`, which the server reads (no answer names it
in `ignored_args`), but for Haystack's get of a document by its URI, which sends neither; no
write carries either; and the store reads back what it wrote, which holds no per-item
content, so every setting serves it.

On a server that requires sign-in, person x reads a mirrored copy whose list names x and z
and saves through a store. Where person r, whom the list leaves out, reads the namespace,
the save is kept for x: its answer names x's scope, the store reads it back at `True` alone
and under another user than the one it is filed under, a LangGraph save warns of it below
`True` alone, and r reads it not at all. Where
only x and z read the namespace, the save is stored labelled, under the user the store
names, and read back at `"own"`, which serves the per-item rows the store's token wrote,
and at `True`; a row z saved after reading the copy is read by x's stores at `True`
alone. A read at `True` checks those rows' items against the mirror, so its
answer carries `mirrored` and sets the stores' session protection; no answer to a read at
`"own"` or `False` carries it. A store's delete reaches a row kept for x.

The TypeScript stores run the first cases in `sdk/typescript/test/integ/store-per-item.test.ts`,
the Java chat memories and the n8n chat memory in their own suites. The OpenAI Agents session
appends through `memory.append_batch`, which only the Postgres memory authority serves, so
its case runs in the Postgres job; its reads are checked over the wire in
`sdk/python/tests/test_openai_agents.py` and `sdk/typescript/src/store-own-scope-reads.test.ts`."""

from __future__ import annotations

import asyncio
import json
import os
import uuid
import warnings
from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
import pytest
from loom import Agent, per_item
from loom.integrations.langgraph import LoomStore
from loom.integrations.strands import LoomMemoryStore
from loom.session_protection import SessionProtection

from tests.integration._eventually import eventually
from tests.integration._resources import grant_rows, register_rows, unique_org

SETTINGS: list[per_item.AutomaticPerItem] = ["own", False, True]
NAMESPACE = "stores"
# What a request that sent no `include_per_item` is recorded with.
UNSENT = "-"
# Builds a client's keyword arguments for a fresh org's namespace (`identity`).
Identity = Callable[..., dict[str, Any]]


@dataclass(frozen=True)
class _Sent:
    """One op request: the op, its read mark, the `include_per_item` it sent and the answer's
    `ignored_args`, and the answer itself."""

    op: str
    mark: str | None
    per_item: object
    ignored: tuple[str, ...]
    answer: Mapping[str, Any] = field(default_factory=dict, compare=False)


@pytest.fixture
def sent(monkeypatch: pytest.MonkeyPatch) -> list[_Sent]:
    """Every op request the test's clients send, as each answer arrives: a synchronous client
    sends through an `httpx.AsyncClient` on its own loop too."""
    record: list[_Sent] = []
    send = httpx.AsyncClient.send

    async def recording(
        self: httpx.AsyncClient, request: httpx.Request, **kw: Any
    ) -> httpx.Response:
        response = await send(self, request, **kw)
        op = request.url.path.rpartition("/v1/")[2]
        json_body = request.headers.get("content-type", "").startswith("application/json")
        if request.method == "POST" and json_body and "." in op and "/" not in op:
            body = json.loads(request.content)
            answer = response.json() if response.is_success else {}
            ignored = answer.get("ignored_args") if isinstance(answer, dict) else None
            record.append(
                _Sent(
                    op,
                    request.headers.get("X-Loom-Read"),
                    body.get("include_per_item", UNSENT),
                    tuple(ignored or ()),
                    answer if isinstance(answer, dict) else {},
                )
            )
        return response

    monkeypatch.setattr(httpx.AsyncClient, "send", recording)
    return record


def _marked(sent: list[_Sent], setting: per_item.AutomaticPerItem, reads: set[str]) -> None:
    """Each op of `reads` was sent, and each request of one carried the mark and `setting`,
    which the server read; no other request carried either."""
    assert reads <= {s.op for s in sent}, sent
    for s in sent:
        if s.op in reads:
            assert (s.mark, s.per_item) == ("automatic", setting), s
            assert "include_per_item" not in s.ignored, s
        else:
            assert (s.mark, s.per_item) == (None, UNSENT), s


@pytest.fixture
def identity(control_plane_url: str, mint_test_token: Callable[..., str]) -> Identity:
    """The keyword arguments of a client for a fresh org's namespace, built at a setting."""

    def build(
        label: str, setting: per_item.AutomaticPerItem, roles: tuple[str, ...] = ("writer",)
    ) -> dict[str, Any]:
        org = unique_org(label)
        return {
            "org": org,
            "namespace": NAMESPACE,
            "base_url": control_plane_url,
            "api_key": mint_test_token(org=org, namespaces=[NAMESPACE], roles=list(roles)),
            "automatic_per_item": setting,
        }

    return build


def _agent(name: str, *, base_url: str, **identity: Any) -> Agent:
    return Agent(agent=name, base_url=base_url, mentor_brief=False, auto_run=False, **identity)


@pytest.mark.parametrize("setting", SETTINGS)
async def test_the_langgraph_store_reads_back_its_items(
    setting: per_item.AutomaticPerItem, sent: list[_Sent], identity: Identity
) -> None:
    ns = ("users", "alice")
    async with _agent("langgraph", **identity("stores-langgraph", setting)) as agent:
        store = LoomStore(agent)
        await store.aput(ns, "prefs", {"seat": "aisle", "meal": "vegetarian"})
        item = await store.aget(ns, "prefs")
        assert item is not None and item.value == {"seat": "aisle", "meal": "vegetarian"}
        assert [i.key for i in await store.asearch(ns)] == ["prefs"]
        assert ns in await store.alist_namespaces()

        async def ranked() -> list[str]:
            return [i.key for i in await store.asearch(ns, query="aisle seat vegetarian meal")]

        # A write is ranked once its search document lands.
        assert await eventually(ranked, description="the item ranked") == ["prefs"]
    _marked(sent, setting, {"memory.get", "memory.list", "memory.bulk_get", "memory.search"})


@pytest.mark.parametrize("setting", SETTINGS)
async def test_the_strands_store_finds_what_it_added(
    setting: per_item.AutomaticPerItem, sent: list[_Sent], identity: Identity
) -> None:
    fact = f"Alice prefers aisle seats on the {uuid.uuid4().hex[:8]} flight"
    async with _agent("strands", **identity("stores-strands", setting)) as agent:
        store = LoomMemoryStore(agent, honour_abstain=False)
        await store.add(fact)

        async def found() -> list[str]:
            return [entry.content for entry in await store.search("Alice aisle seats flight")]

        assert fact in await eventually(found, description="the fact found")
    _marked(sent, setting, {"memory.search"})


@pytest.mark.parametrize("setting", SETTINGS)
async def test_a_session_reads_back_its_transcript_and_resumes(
    setting: per_item.AutomaticPerItem, sent: list[_Sent], identity: Identity
) -> None:
    turn = {"role": "user", "content": "I prefer aisle seats"}
    # Recording conversations is a namespace admin's switch.
    async with _agent("session", **identity("stores-session", setting, ("admin",))) as agent:
        await agent.call("conversation.set_logging", {"enabled": True})
        session = agent.session(f"thread-{uuid.uuid4().hex[:8]}", user_id="alice", flush_every=0)
        await session.append(turn)
        assert session.transcript_stored is True

        async def history() -> list[tuple[str, str]]:
            return [(m["role"], m["content"]) for m in await session.history()]

        assert await eventually(history, description="the turn read back") == [
            (turn["role"], turn["content"])
        ]
        resumed = await session.resume()
        assert [(m["role"], m["content"]) for m in resumed.messages] == [
            (turn["role"], turn["content"])
        ]
    _marked(sent, setting, {"context.pack", "conversation.get"})


@pytest.mark.parametrize("setting", SETTINGS)
def test_the_agno_database_reads_back_its_memories(
    setting: per_item.AutomaticPerItem, sent: list[_Sent], identity: Identity
) -> None:
    pytest.importorskip("agno")
    from agno.db.schemas.memory import UserMemory
    from loom import SyncAgent
    from loom.integrations.agno import LoomMemoryDb

    with SyncAgent(agent="agno", **identity("stores-agno", setting)) as agent:
        db = LoomMemoryDb(agent, user_id="alice")
        db.upsert_user_memory(UserMemory(memory="Aisle seats", memory_id="seat"))
        memory = db.get_user_memory("seat")
        assert isinstance(memory, UserMemory) and memory.memory == "Aisle seats"
        memories = db.get_user_memories()
        assert isinstance(memories, list) and [m.memory_id for m in memories] == ["seat"]
        db.clear_memories()
        assert db.get_user_memories() == []
    _marked(sent, setting, {"memory.list", "memory.get"})


@pytest.mark.parametrize("setting", SETTINGS)
def test_the_haystack_store_reads_back_its_documents(
    setting: per_item.AutomaticPerItem, sent: list[_Sent], identity: Identity
) -> None:
    pytest.importorskip("haystack")
    from haystack import Document
    from haystack.utils import Secret
    from loom.integrations.haystack import LoomDocumentStore

    client = identity("stores-haystack", setting)
    store = LoomDocumentStore(
        client["org"],
        client["namespace"],
        base_url=client["base_url"],
        api_key=Secret.from_token(client["api_key"]),
        automatic_per_item=setting,
    )
    document = Document(id="travel", content="Alice prefers aisle seats on flights.")
    assert store.write_documents([document]) == 1
    [stored] = store.filter_documents()
    assert stored.to_dict(flatten=False) == document.to_dict(flatten=False)
    store.delete_documents(["travel"])
    assert store.count_documents() == 0
    # It gets each document by its URI, the existence checks included, unmarked.
    assert "knowledge.get" in {s.op for s in sent}, sent
    _marked(sent, setting, {"knowledge.list"})


# ---------------------------------------------------------------- kept and labelled saves

# r reads KEPT, whose saves are then kept for x; only x and z read LABELLED.
KEPT, LABELLED = "stores-kept", "stores-labelled"
STORE_NS = ("trips",)


@dataclass(frozen=True)
class _World:
    """An org on a server that requires sign-in, holding a mirrored copy in `KEPT` whose list
    names x and z, with person tokens of x, z and r, each of its own sign-in session."""

    base: str
    org: str
    secret: str
    tokens: Mapping[str, str]


@asynccontextmanager
async def _world(label: str, mint: Callable[..., str]) -> AsyncIterator[_World]:
    """x, z and r with a contact address each; x and z write `KEPT` and `LABELLED`, r reads
    `KEPT`; the copy in `KEPT`, which a search for `secret` finds."""
    base = os.environ.get("LOOM_BASE_URL") or pytest.skip("LOOM_BASE_URL not set")
    os.environ.get("LOOM_CH_HOST") or pytest.skip("LOOM_CH_HOST not set")
    from server.core import pg
    from server.core.ch import get_client, set_query_tag
    from server.core.datetimes import naive_utc_now
    from server.knowledge.domain.access_list import AccessList
    from server.settings import settings
    from tests.integration import _mirrored_copy as mirrored

    assert settings.auth_actually_required(), "Run the kept saves in the auth-on profile"
    org = unique_org(label)
    secret = f"the {uuid.uuid4().hex[:8]} rate card lists the partner discount"
    ch = get_client()
    set_query_tag("test.framework_stores_per_item")
    try:
        await ch.connect()
        now = naive_utc_now()
        account = {"org": org, "password_hash": "", "description": "", "tags": [], "active": True}
        account |= {"visibility": "private", "created_at": now, "updated_at": now}
        await register_rows(
            ch,
            [
                {**account, "namespace": f"home-{p}", "owner_email": p, "contact_email": _email(p)}
                for p in ("x", "z", "r")
            ],
        )
        granted = {"status": "active", "granted_at": now, "granted_by": "ops", "revoked_at": None}
        roles = [("x", KEPT, "writer"), ("x", LABELLED, "writer"), ("z", KEPT, "writer")]
        roles += [("z", LABELLED, "writer"), ("r", KEPT, "viewer")]
        await grant_rows(
            ch,
            [
                {"org": org, "namespace": ns, "subject": p, "role": role, "version": 1, **granted}
                for p, ns, role in roles
            ],
        )
        await mirrored.install(
            org, KEPT, secret, AccessList(emails=(_email("x"), _email("z"))), embed=secret
        )

        def person(subject: str, role: str) -> str:
            return mint(
                org=org,
                namespaces=[KEPT, LABELLED],
                roles=[role],
                subject=subject,
                is_service_account=False,
                session_id=f"s-{uuid.uuid4().hex[:8]}",
                first_party=True,
            )

        tokens = {"x": person("x", "writer"), "z": person("z", "writer")}
        yield _World(base, org, secret, {**tokens, "r": person("r", "viewer")})
    finally:
        try:
            await ch.disconnect()
        finally:
            await pg.close_pool()


def _email(person: str) -> str:
    return f"{person}@example.com"


async def _read_copy(world: _World, who: str) -> None:
    """`who` reads the copy at `True`, which its list admits: the read its next save is
    drawn from."""
    async with Agent(
        org=world.org,
        namespace=KEPT,
        agent="reader",
        base_url=world.base,
        api_key=world.tokens[who],
        automatic_per_item=True,
        mentor_brief=False,
        auto_run=False,
    ) as reader:
        answer = await reader.automatic_read(
            "knowledge.search", {"query": world.secret, "namespace_scope": "this"}
        )
    assert world.secret in [hit["content"] for hit in answer["results"]], answer


@asynccontextmanager
async def _store_agent(
    world: _World,
    who: str,
    namespace: str,
    setting: per_item.AutomaticPerItem,
    family: Path,
    name: str,
) -> AsyncIterator[Agent]:
    """`who`'s client of a store, at `setting`, with the session protection of `family`,
    which the copy's read did not share. A read at `True` checks the per-item rows of the
    namespace's derived shadow against the mirror, which marks its answer, so the store's
    reads set the protection there and at no other setting; each store here reads at `True`
    only once such a row exists."""
    protection = SessionProtection.create(base=family)
    async with Agent(
        org=world.org,
        namespace=namespace,
        agent=name,
        base_url=world.base,
        api_key=world.tokens[who],
        automatic_per_item=setting,
        session_protection=protection,
        mentor_brief=False,
        auto_run=False,
    ) as agent:
        yield agent
    assert protection.protected is (setting is True), (name, namespace, setting)


def _saved(sent: list[_Sent], op: str) -> Mapping[str, Any]:
    """The answer of the last `op` request."""
    return [s.answer for s in sent if s.op == op][-1]


def _kept_in(answer: Mapping[str, Any]) -> Any:
    """The `withheld.kept_in` of a write's answer, or of its one written row."""
    rows = [answer, *(answer.get("written") or ())]
    held = [r["withheld"] for r in rows if isinstance(r, Mapping) and r.get("withheld")]
    return held[0].get("kept_in") if held else None


def _unmarked_below_true(sent: list[_Sent]) -> None:
    """No answer to a read sent at `"own"` or `False` carries `mirrored`: those reads check no
    per-item row against the mirror."""
    mirrored = [s.op for s in sent if s.per_item in ("own", False) and s.answer.get("mirrored")]
    assert not mirrored, mirrored


async def _reads_none(world: _World, who: str, namespace: str) -> None:
    """`who` lists no row of `namespace`, under any agent, user or session."""
    body = {"org": world.org, "namespace": namespace, "agent": "*", "user_id": "*"}
    async with httpx.AsyncClient(base_url=world.base, timeout=30) as client:
        r = await client.post(
            "/v1/memory.list",
            json={**body, "session_id": "*"},
            headers={"Authorization": f"Bearer {world.tokens[who]}"},
        )
    assert r.status_code == 200, r.text[:400]
    assert r.json()["entries"] == [], r.json()


async def _stored_labelled(world: _World, key_part: str) -> None:
    """The row whose key holds `key_part` is stored in `LABELLED`'s derived shadow under no
    user: labelled, not kept."""
    from server.core.ch import get_client

    async def where() -> list[tuple[str, str]]:
        rows = await get_client().query_all(
            "SELECT namespace, user_id FROM loom.memory FINAL WHERE org = {org:String}"
            " AND position(memory_key, {part:String}) > 0 AND tombstoned_at IS NULL"
            " SETTINGS select_sequential_consistency = 1",
            {"org": world.org, "part": key_part},
        )
        return [(str(r["namespace"]), str(r["user_id"])) for r in rows]

    found = await eventually(where, description="the labelled row in the mirror")
    assert found == [(f"{LABELLED}~derived", "-")], found


async def test_the_langgraph_store_reads_back_a_save_kept_or_labelled_for_its_person(
    sent: list[_Sent], tmp_path: Path, mint_test_token: Callable[..., str]
) -> None:
    async with _world("stores-kept-langgraph", mint_test_token) as world:
        await _read_copy(world, "x")

        async def holds(namespace: str, setting: per_item.AutomaticPerItem, key: str) -> bool:
            family = tmp_path / f"{namespace}-{setting}-{key}"
            async with _store_agent(world, "x", namespace, setting, family, "langgraph") as a:
                store = LoomStore(a)
                got = await store.aget(STORE_NS, key) is not None
                listed = key in [i.key for i in await store.asearch(STORE_NS)]
            assert got is listed, (namespace, setting, key)
            return got

        # Filed under x's user, read under none: below True the store warns of the save.
        with pytest.warns(per_item.LoomKeptWriteWarning, match="under user 'x'"):
            async with _store_agent(world, "x", KEPT, "own", tmp_path / "kept", "langgraph") as a:
                await LoomStore(a).aput(STORE_NS, "kept-plan", {"note": "partner discount"})
        assert _kept_in(_saved(sent, "memory.set")) == {"namespace": KEPT, "user_id": "x"}
        # Back at True alone.
        assert [await holds(KEPT, s, "kept-plan") for s in SETTINGS] == [False, False, True]
        # At True the store reads its kept saves back under any user, so it warns of none.
        async with _store_agent(world, "x", KEPT, True, tmp_path / "again", "langgraph") as a:
            store = LoomStore(a)
            with warnings.catch_warnings():
                warnings.simplefilter("error", per_item.LoomKeptWriteWarning)
                await store.aput(STORE_NS, "kept-again", {"note": "partner discount"})
            assert await store.aget(STORE_NS, "kept-again") is not None
        assert _kept_in(_saved(sent, "memory.set")) == {"namespace": KEPT, "user_id": "x"}
        await _reads_none(world, "r", KEPT)
        # Deleted at "own", the kept row is gone: the delete reaches it under x's user.
        async with _store_agent(world, "x", KEPT, "own", tmp_path / "d", "langgraph") as a:
            await LoomStore(a).adelete(STORE_NS, "kept-plan")
        assert not await holds(KEPT, True, "kept-plan")

        async with _store_agent(world, "x", LABELLED, "own", tmp_path / "l", "langgraph") as a:
            await LoomStore(a).aput(STORE_NS, "labelled-plan", {"note": "partner discount"})
        assert _kept_in(_saved(sent, "memory.set")) is None
        await _stored_labelled(world, "labelled-plan")
        # x's token wrote the labelled row: "own" serves it, False does not.
        labelled = [await holds(LABELLED, s, "labelled-plan") for s in SETTINGS]
        assert labelled == [True, False, True]

        # z read the copy too: z's save is labelled for the readers its list admits.
        await _read_copy(world, "z")
        async with _store_agent(world, "z", LABELLED, "own", tmp_path / "z", "langgraph") as a:
            await LoomStore(a).aput(STORE_NS, "z-plan", {"note": "partner discount"})
        assert _kept_in(_saved(sent, "memory.set")) is None
        await _stored_labelled(world, "z-plan")
        # z's row is per-item content x did not write: "own" serves it to x not at all, and
        # each read that serves it is marked.
        assert not await holds(LABELLED, "own", "z-plan")
        before = len(sent)
        assert await holds(LABELLED, True, "z-plan")
        marked = {s.op for s in sent[before:] if s.answer.get("mirrored")}
        assert marked == {"memory.get", "memory.list", "memory.bulk_get"}, marked
    _unmarked_below_true(sent)


async def test_the_strands_store_finds_a_save_kept_for_its_person(
    sent: list[_Sent], tmp_path: Path, mint_test_token: Callable[..., str]
) -> None:
    async with _world("stores-kept-strands", mint_test_token) as world:
        await _read_copy(world, "x")
        fact = f"The partner discount applies to the {uuid.uuid4().hex[:8]} route"
        async with _store_agent(world, "x", KEPT, "own", tmp_path / "w", "strands") as agent:
            await LoomMemoryStore(agent, honour_abstain=False).add(fact)
        assert _kept_in(_saved(sent, "memory.set")) == {"namespace": KEPT, "user_id": "x"}
        # Its search reads every user's rows under no user: at True the kept row is found.
        async with _store_agent(world, "x", KEPT, True, tmp_path / "r", "strands") as agent:
            store = LoomMemoryStore(agent, honour_abstain=False)

            async def found() -> list[str]:
                return [e.content for e in await store.search("partner discount route")]

            assert fact in await eventually(found, description="the kept fact found")
        await _reads_none(world, "r", KEPT)
    _unmarked_below_true(sent)


async def test_the_openai_agents_session_reads_back_an_item_kept_for_its_person(
    sent: list[_Sent], tmp_path: Path, mint_test_token: Callable[..., str]
) -> None:
    pytest.importorskip("agents")
    from loom.integrations.openai_agents import LoomSession

    item = {"role": "user", "content": "Apply the partner discount"}
    async with _world("stores-kept-openai", mint_test_token) as world:
        await _read_copy(world, "x")

        async def items(setting: per_item.AutomaticPerItem) -> list[Any]:
            family = tmp_path / f"read-{setting}"
            async with _store_agent(world, "x", KEPT, setting, family, "openai-agents") as a:
                return await LoomSession(a, "trip-42").get_items()

        async with _store_agent(world, "x", KEPT, "own", tmp_path / "w", "openai-agents") as a:
            if not (await a.capabilities()).has("memory.append_batch"):
                pytest.skip(
                    "the session appends through memory.append_batch, which this server"
                    " does not serve"
                )
            await LoomSession(a, "trip-42").add_items([item])
        assert _kept_in(_saved(sent, "memory.append_batch")) == {"namespace": KEPT, "user_id": "x"}
        assert [await items(s) for s in SETTINGS] == [[], [], [item]]
        await _reads_none(world, "r", KEPT)
        # Popped at True, the item is gone: the delete reaches the kept row.
        async with _store_agent(world, "x", KEPT, True, tmp_path / "p", "openai-agents") as a:
            session = LoomSession(a, "trip-42")
            assert await session.pop_item() == item
            assert await session.get_items() == []
    _unmarked_below_true(sent)


async def test_the_agno_database_reads_back_a_memory_kept_for_its_person(
    sent: list[_Sent], tmp_path: Path, mint_test_token: Callable[..., str]
) -> None:
    pytest.importorskip("agno")
    from agno.db.schemas.memory import UserMemory
    from loom import SyncAgent
    from loom.integrations.agno import LoomMemoryDb

    async with _world("stores-kept-agno", mint_test_token) as world:
        await _read_copy(world, "x")
        protection = SessionProtection.create(base=tmp_path / "agno")

        def run() -> None:
            with SyncAgent(
                org=world.org,
                namespace=KEPT,
                agent="agno",
                base_url=world.base,
                api_key=world.tokens["x"],
                automatic_per_item=True,
                session_protection=protection,
            ) as agent:
                # The database names x in another case than the handle a kept save is filed
                # under, a user its reads do not match: at True they read the save back as
                # x's own, and checking it against the mirror marks their answers.
                db = LoomMemoryDb(agent, user_id="X")
                db.upsert_user_memory(UserMemory(memory="Partner discount", memory_id="seat"))
                kept_in = _kept_in(_saved(sent, "memory.set"))
                assert kept_in == {"namespace": KEPT, "user_id": "x"}
                memory = db.get_user_memory("seat")
                assert isinstance(memory, UserMemory) and memory.memory == "Partner discount"
                db.clear_memories()
                assert db.get_user_memories() == []

        await asyncio.to_thread(run)
        assert protection.protected
        await _reads_none(world, "r", KEPT)
