"""Framework stores, sessions and chat memories against a running Loom: each reads back its
own rows as reads the client makes on its own. At each `automatic_per_item` setting
(`"own"`, `False`, `True`) every read a store makes of its rows carries `X-Loom-Read:
automatic` and the setting as `include_per_item`, which the server reads (no answer names it
in `ignored_args`), but for Haystack's get of a document by its URI, which sends neither; no
write carries either; and the store reads back what it wrote, which holds no per-item
content, so every setting serves it.

On a server that requires sign-in, person x reads a mirrored copy whose list names x and z
and saves through a store. Where person r, whom the list leaves out, reads the namespace,
the save is kept for x: its answer names x's scope, the store reads it back at `"own"` and
`True`, under another user than the one it is filed under, and not at `False`, a LangGraph
save warns at `False` alone, and r reads it not at all. Where only x and z read the
namespace, the save is stored labelled, under the user the store names, and read back the
same way. A row z saved after reading the copy is read by none of x's stores at `"own"` or
`False` (the LangGraph store's get, list, bulk get and ranked search, Agno) and by each at
`True`. A read at `True` checks those rows' items against the mirror, so its answer carries
`mirrored` and sets the stores' session protection, and so does a save or a delete there,
which checks them, and the copy a save is drawn from, as a read at `True` does; no answer
to a read at `"own"` or `False` carries it, and a session of x's that read no copy records
no per-item read from them, so its next save is stored plain. A store's delete reaches a
row kept for x. Each save holds a note of its own: a save that says what another key holds
is merged into that key and stores no row.

With `bulk_per_item: off` on the copy's collection the stores read x's saves back the same;
with `recall_per_item: off` as well, a read at `True` reads back x's kept and labelled saves
and none of z's, and names the recall limit, while x's own search, which the client did not
make on its own, serves z's row. A previous release's stores, which send neither the setting
nor the mark, read x's kept and labelled saves and none of z's, unmarked, and go on saving
and reading back kept rows, each save's answer marked as the current release's is.

The TypeScript stores run the first cases in `sdk/typescript/test/integ/store-per-item.test.ts`,
and the LangGraph.js store's and the Mastra storage's kept saves there too, driven from here
(`npm` and the SDK's dependencies installed).
The Java chat memories and the n8n chat memory run against a recorded server in their own
suites. The OpenAI Agents session appends through `memory.append_batch`, which only the
Postgres memory authority serves, so its case runs in the Postgres job: after x read the
copy, its append is kept for x as a whole and read back as the other stores' saves are,
and its marked answer stops the session's callback once the batch is stored. Its reads
are checked over the wire in `sdk/python/tests/test_openai_agents.py` and
`sdk/typescript/src/store-own-scope-reads.test.ts`."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import shutil
import signal
import uuid
import warnings
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
import pytest
from loom import Agent, per_item
from loom.integrations.langgraph import LoomStore
from loom.integrations.strands import LoomMemoryStore
from loom.session_protection import AutomaticCaptureSuppressed, SessionProtection

from tests.integration._eventually import acl_change_adopted_async, eventually
from tests.integration._per_item_entry import per_item_entry
from tests.integration._resources import grant_rows, register_rows, unique_org
from tests.integration.fixtures.access import previous_build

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


def _found_as(fact: str) -> str:
    """What the Strands store's search answers for `fact`: its hit's excerpt as Loom stores
    it, the fact as a JSON string and then the key the store added it under, which the
    fact's digest names."""
    key = f"strands/{hashlib.sha256(fact.encode()).hexdigest()[:20]}"
    return f"{json.dumps(fact)} (#{key})"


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

        assert _found_as(fact) in await eventually(found, description="the fact found")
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

    client = identity("stores-agno", setting)
    with SyncAgent(agent="agno", base_url=client.pop("base_url"), **client) as agent:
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

# r reads KEPT, whose saves are then kept for x; only x and z read LABELLED. The copy is in
# KEPT, or, where the case sets its collection's limits, in the collection COPY_COLLECTION,
# which x and z read and r does not.
KEPT, LABELLED, COPY_COLLECTION = "stores-kept", "stores-labelled", "col-stores-copy"
STORE_NS = ("trips",)
# What every save here names, and the query a store's ranked search finds it by.
NOTE = "partner discount"


def _note() -> dict[str, str]:
    """The value of one save: `NOTE` and a token of its own, so no save is merged into
    another key's row."""
    return {"note": f"{NOTE} {uuid.uuid4().hex[:16]}"}


@dataclass(frozen=True)
class _World:
    """An org on a server that requires sign-in, holding a mirrored copy in `copy` whose
    list names x and z, with person tokens of x, z and r, each of its own sign-in session,
    of x's later session (`x-later`), which reads no copy, and of the curator who
    administers `copy` where it is a collection."""

    base: str
    org: str
    secret: str
    copy: str
    tokens: Mapping[str, str]


async def _call(base: str, token: str, op: str, **body: Any) -> dict[str, Any]:
    """`op`'s answer to `body`, sent with `token` and no read mark."""
    async with httpx.AsyncClient(base_url=base, timeout=30) as client:
        r = await client.post(f"/v1/{op}", json=body, headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 200, f"{op}: {r.text[:400]}"
    answer: dict[str, Any] = r.json()
    return answer


@asynccontextmanager
async def _world(
    label: str, mint: Callable[..., str], *, collection: bool = False
) -> AsyncIterator[_World]:
    """x, z and r with a contact address each; x and z write `KEPT` and `LABELLED`, r reads
    `KEPT`; the copy, which a search for `secret` finds, in `KEPT`. With `collection`, the
    copy is in `COPY_COLLECTION`, which the curator makes a collection before anyone else
    holds a grant there and whose readers x and z it grants, so the copy's per-item limits
    can be set (`_limits`)."""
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
    secret = f"the {uuid.uuid4().hex[:8]} rate card lists the {NOTE}"
    copy = COPY_COLLECTION if collection else KEPT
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

        def person(subject: str, role: str) -> str:
            return mint(
                org=org,
                namespaces=sorted({KEPT, LABELLED, copy}),
                roles=[role],
                subject=subject,
                is_service_account=False,
                session_id=f"s-{uuid.uuid4().hex[:8]}",
                first_party=True,
            )

        tokens = {"x": person("x", "writer"), "x-later": person("x", "writer")}
        tokens |= {"z": person("z", "writer"), "r": person("r", "viewer")}
        tokens["curator"] = person("curator", "admin")
        if collection:
            # The server announces a grant it writes, which a collection's reads rely on.
            on_copy = {"org": org, "namespace": copy}
            await _call(base, tokens["curator"], "collection.create", **on_copy)
            for p in ("x", "z"):
                await _call(
                    base, tokens["curator"], "grants.create", **on_copy, subject=p, role="viewer"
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
        if collection:
            await acl_change_adopted_async()
        await mirrored.install(
            org, copy, secret, AccessList(emails=(_email("x"), _email("z"))), embed=secret
        )
        yield _World(base, org, secret, copy, tokens)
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
        namespace=world.copy,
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
    *,
    writes: bool = False,
) -> AsyncIterator[Agent]:
    """`who`'s client of a store, at `setting`, with the session protection of `family`,
    which the copy's read did not share. A read at `True` checks the per-item rows of the
    namespace's derived shadow against the mirror, which marks its answer, and so does a
    save or a delete (`writes`), which checks them, and the copy a save is drawn from, as
    a read at `True` does. So the store's reads set the protection at `True` and at no
    other setting, and its saves and deletes at every setting; each store here reads at
    `True`, saves or deletes only where such a row exists or its save is drawn from the
    copy."""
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
    assert protection.protected is (setting is True or writes), (name, namespace, setting)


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
    every = {"agent": "*", "user_id": "*", "session_id": "*"}
    listed = await _call(
        world.base, world.tokens[who], "memory.list", org=world.org, namespace=namespace, **every
    )
    assert listed["entries"] == [], listed


async def _stored_in(world: _World, key_part: str, namespace: str) -> None:
    """The row whose key holds `key_part` is stored in `namespace` under no user: in a
    namespace's derived shadow, labelled, and in the namespace itself, plain; kept in
    neither."""
    from server.core.ch import get_client

    async def where() -> list[tuple[str, str]]:
        rows = await get_client().query_all(
            "SELECT namespace, user_id FROM loom.memory FINAL WHERE org = {org:String}"
            " AND position(memory_key, {part:String}) > 0 AND tombstoned_at IS NULL"
            " SETTINGS select_sequential_consistency = 1",
            {"org": world.org, "part": key_part},
        )
        return [(str(r["namespace"]), str(r["user_id"])) for r in rows]

    found = await eventually(where, description=f"the row of {key_part} stored")
    assert found == [(namespace, "-")], found


async def _searchable(world: _World, namespace: str, key_part: str) -> None:
    """x's own search of `namespace`, which the client did not make on its own and which
    takes no collection limit, finds the row whose key holds `key_part`: its search
    document has landed, so a store's ranked search that leaves the row out does so by its
    scope."""

    async def found() -> list[str]:
        answer = await _call(
            world.base,
            world.tokens["x"],
            "memory.search",
            org=world.org,
            namespace=namespace,
            agent="*",
            query=NOTE,
            top_k=20,
            include_per_item=True,
        )
        return [hit["memory_key"] for hit in answer["results"] if key_part in hit["memory_key"]]

    assert await eventually(found, max_wait=60, description=f"{key_part} found by x's search")


def _holds(
    world: _World, tmp_path: Path, who: str = "x"
) -> Callable[[str, per_item.AutomaticPerItem, str], Awaitable[bool]]:
    """Whether `who`'s LangGraph store at a setting reads a key of `STORE_NS` in a namespace
    back: by its get, by its search with no query, which lists the keys and gets them in
    bulk, and by its ranked search (`memory.search`) for `NOTE`, once the row is
    `_searchable`; each read with a session protection of its own, which only a read at
    `True` sets."""

    async def holds(namespace: str, setting: per_item.AutomaticPerItem, key: str) -> bool:
        family = tmp_path / f"{who}-{namespace}-{setting}-{key}-{uuid.uuid4().hex[:6]}"
        async with _store_agent(world, who, namespace, setting, family, "langgraph") as a:
            store = LoomStore(a)
            got = await store.aget(STORE_NS, key) is not None
            listed = key in [i.key for i in await store.asearch(STORE_NS)]
            ranked = key in [i.key for i in await store.asearch(STORE_NS, query=NOTE)]
        assert got is listed is ranked, (namespace, setting, key, got, listed, ranked)
        return got

    return holds


async def _put(world: _World, who: str, namespace: str, key: str, tmp_path: Path) -> None:
    """`who`'s LangGraph store at `"own"` puts `key` in `namespace`, drawn from what `who`
    read, and warns of no save it reads back."""
    family = tmp_path / f"put-{who}-{namespace}-{key}"
    async with _store_agent(world, who, namespace, "own", family, "langgraph", writes=True) as a:
        with warnings.catch_warnings():
            warnings.simplefilter("error", per_item.LoomKeptWriteWarning)
            await LoomStore(a).aput(STORE_NS, key, _note())


async def test_the_langgraph_store_reads_back_a_save_kept_or_labelled_for_its_person(
    sent: list[_Sent], tmp_path: Path, mint_test_token: Callable[..., str]
) -> None:
    async with _world("stores-kept-langgraph", mint_test_token) as world:
        await _read_copy(world, "x")
        holds = _holds(world, tmp_path)

        # Filed under x's user, read under none: at "own" the store reads its kept saves back
        # under any user, so it warns of none.
        await _put(world, "x", KEPT, "kept-plan", tmp_path)
        assert _kept_in(_saved(sent, "memory.set")) == {"namespace": KEPT, "user_id": "x"}
        await _searchable(world, KEPT, "kept-plan")
        # Back at "own" and True, not at False.
        assert [await holds(KEPT, s, "kept-plan") for s in SETTINGS] == [True, False, True]
        # At False the store reads no kept save, so it warns of one.
        family = tmp_path / "kept-false"
        with pytest.warns(per_item.LoomKeptWriteWarning, match="under user 'x'"):
            async with _store_agent(world, "x", KEPT, False, family, "langgraph", writes=True) as a:
                await LoomStore(a).aput(STORE_NS, "kept-false", _note())
        assert _kept_in(_saved(sent, "memory.set")) == {"namespace": KEPT, "user_id": "x"}
        await _reads_none(world, "r", KEPT)
        # Deleted at "own", the kept row is gone: the delete reaches it under x's user.
        family = tmp_path / "d"
        async with _store_agent(world, "x", KEPT, "own", family, "langgraph", writes=True) as a:
            await LoomStore(a).adelete(STORE_NS, "kept-plan")
        assert not await holds(KEPT, True, "kept-plan")

        # z read the copy too: z's save is labelled for the readers its list admits.
        await _read_copy(world, "z")
        await _put(world, "z", LABELLED, "z-plan", tmp_path)
        assert _kept_in(_saved(sent, "memory.set")) is None
        await _stored_in(world, "z-plan", f"{LABELLED}~derived")
        await _searchable(world, LABELLED, "z-plan")
        # x's later session, which read no copy, is served none of z's row at "own" or False,
        # which LABELLED holds alone of the rows that carry per-item content: no per-item read
        # is recorded for it, so its next save is stored plain. Once it reads the row at True,
        # its next save is labelled.
        later = _holds(world, tmp_path, "x-later")
        assert [await later(LABELLED, s, "z-plan") for s in ("own", False)] == [False, False]
        await _put(world, "x-later", LABELLED, "later-plain", tmp_path)
        await _stored_in(world, "later-plain", LABELLED)
        assert await later(LABELLED, True, "z-plan")
        await _put(world, "x-later", LABELLED, "later-labelled", tmp_path)
        await _stored_in(world, "later-labelled", f"{LABELLED}~derived")

        await _put(world, "x", LABELLED, "labelled-plan", tmp_path)
        assert _kept_in(_saved(sent, "memory.set")) is None
        await _stored_in(world, "labelled-plan", f"{LABELLED}~derived")
        await _searchable(world, LABELLED, "labelled-plan")
        # x's token wrote the labelled row: "own" serves it, False does not.
        labelled = [await holds(LABELLED, s, "labelled-plan") for s in SETTINGS]
        assert labelled == [True, False, True]

        # z's row is per-item content x did not write: no read of x's at "own" or False serves
        # it, and each read at True that serves it is marked.
        before = len(sent)
        assert [await holds(LABELLED, s, "z-plan") for s in SETTINGS] == [False, False, True]
        marked = {s.op for s in sent[before:] if s.answer.get("mirrored")}
        assert marked == {"memory.get", "memory.list", "memory.bulk_get", "memory.search"}, marked
    _unmarked_below_true(sent)


async def test_the_strands_store_finds_a_save_kept_for_its_person(
    sent: list[_Sent], tmp_path: Path, mint_test_token: Callable[..., str]
) -> None:
    async with _world("stores-kept-strands", mint_test_token) as world:
        await _read_copy(world, "x")
        fact = f"The partner discount applies to the {uuid.uuid4().hex[:8]} route"
        family = tmp_path / "w"
        async with _store_agent(world, "x", KEPT, "own", family, "strands", writes=True) as agent:
            await LoomMemoryStore(agent, honour_abstain=False).add(fact)
        assert _kept_in(_saved(sent, "memory.set")) == {"namespace": KEPT, "user_id": "x"}
        # Its search reads every user's rows under no user: at True the kept row is found.
        async with _store_agent(world, "x", KEPT, True, tmp_path / "r", "strands") as agent:
            store = LoomMemoryStore(agent, honour_abstain=False)

            async def found() -> list[str]:
                return [e.content for e in await store.search("partner discount route")]

            assert _found_as(fact) in await eventually(found, description="the kept fact found")
        await _reads_none(world, "r", KEPT)
    _unmarked_below_true(sent)


async def test_the_openai_agents_session_reads_back_an_item_kept_for_its_person(
    sent: list[_Sent],
    tmp_path: Path,
    mint_test_token: Callable[..., str],
    control_plane_url: str,
) -> None:
    """Fails when the session's append after x read the copy is stored for every reader of
    the namespace, refused, or kept where the session does not read it back: the batch is
    kept for x, under x's user, its answer names x's scope and is marked, which stops the
    session's callback once the batch is stored, the session reads the item back at
    `"own"` and `True` and not at `False`, and r reads it not at all."""
    pytest.importorskip("agents")
    from loom.integrations.openai_agents import LoomSession

    # Every server lists memory.append_batch among its ops; under ClickHouse alone it
    # refuses each call of it.
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=30) as client:
        health = (await client.get("/v1/health")).json()
    if health.get("storage_authority") != "postgres":
        pytest.skip(
            "the session appends through memory.append_batch, which only the Postgres memory"
            " authority serves"
        )
    item = {"role": "user", "content": "Apply the partner discount"}
    async with _world("stores-kept-openai", mint_test_token) as world:
        await _read_copy(world, "x")

        async def items(setting: per_item.AutomaticPerItem) -> list[Any]:
            family = tmp_path / f"read-{setting}"
            async with _store_agent(world, "x", KEPT, setting, family, "openai-agents") as a:
                return await LoomSession(a, "trip-42").get_items()

        # The append's answer is marked as a save's is, once the batch is stored: the
        # session's callback raises on it and the batch stays.
        family = tmp_path / "w"
        async with _store_agent(world, "x", KEPT, "own", family, "openai-agents", writes=True) as a:
            with pytest.raises(AutomaticCaptureSuppressed):
                await LoomSession(a, "trip-42").add_items([item])
        assert _kept_in(_saved(sent, "memory.append_batch")) == {"namespace": KEPT, "user_id": "x"}
        assert [await items(s) for s in SETTINGS] == [[item], [], [item]]
        await _reads_none(world, "r", KEPT)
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

        def database(
            who: str, namespace: str, setting: per_item.AutomaticPerItem, protection: Any
        ) -> SyncAgent:
            return SyncAgent(
                org=world.org,
                namespace=namespace,
                agent="agno",
                base_url=world.base,
                api_key=world.tokens[who],
                automatic_per_item=setting,
                session_protection=protection,
            )

        def save(who: str, namespace: str, memory_id: str) -> Any:
            """`who`'s database at "own" upserts the memory, and warns of no save it reads
            back; the save's `withheld.kept_in`."""
            protection = SessionProtection.create(base=tmp_path / f"save-{who}-{memory_id}")
            with database(who, namespace, "own", protection) as agent:
                # The database names x in another case than the handle a kept save is filed
                # under, a user its reads do not match: at "own" and True they read the save
                # back as the token's own.
                db = LoomMemoryDb(agent, user_id="X")
                with warnings.catch_warnings():
                    warnings.simplefilter("error", per_item.LoomKeptWriteWarning)
                    db.upsert_user_memory(
                        UserMemory(memory="Partner discount", memory_id=memory_id)
                    )
            return _kept_in(_saved(sent, "memory.set"))

        def read(namespace: str, setting: per_item.AutomaticPerItem) -> list[str]:
            """The memory ids x's database lists at `setting`, each also got by its id;
            checking a per-item row against the mirror marks only a read at True."""
            protection = SessionProtection.create(
                base=tmp_path / f"read-{namespace}-{setting}-{uuid.uuid4().hex[:6]}"
            )
            with database("x", namespace, setting, protection) as agent:
                db = LoomMemoryDb(agent, user_id="X")
                ids = sorted(str(m.memory_id) for m in db.get_user_memories())
                for memory_id in ("seat", "x-seat", "z-seat"):
                    memory = db.get_user_memory(memory_id)
                    assert (memory is not None) is (memory_id in ids), (namespace, setting, ids)
            assert protection.protected is (setting is True), (namespace, setting)
            return ids

        def clear() -> None:
            """At True the database clears the kept memory it reads back."""
            protection = SessionProtection.create(base=tmp_path / "clear")
            with database("x", KEPT, True, protection) as agent:
                db = LoomMemoryDb(agent, user_id="X")
                memory = db.get_user_memory("seat")
                assert isinstance(memory, UserMemory) and memory.memory == "Partner discount"
                db.clear_memories()
                assert db.get_user_memories() == []
            assert protection.protected

        kept_in = await asyncio.to_thread(save, "x", KEPT, "seat")
        assert kept_in == {"namespace": KEPT, "user_id": "x"}
        # The org's first labelled row: another server process reads none until its next poll.
        await acl_change_adopted_async()
        assert [await asyncio.to_thread(read, KEPT, s) for s in SETTINGS] == [
            ["seat"],
            [],
            ["seat"],
        ]
        await _reads_none(world, "r", KEPT)
        # Labelled where only x and z read: x's memory comes back at "own" and True, and z's,
        # saved after z read the copy, at True alone.
        assert await asyncio.to_thread(save, "x", LABELLED, "x-seat") is None
        await _read_copy(world, "z")
        assert await asyncio.to_thread(save, "z", LABELLED, "z-seat") is None
        assert [await asyncio.to_thread(read, LABELLED, s) for s in SETTINGS] == [
            ["x-seat"],
            [],
            ["x-seat", "z-seat"],
        ]
        await asyncio.to_thread(clear)


# ------------------------------------------------- collection limits and earlier releases


async def _limits(world: _World, **limits: str) -> None:
    """The curator sets per-item limits on the collection the copy is in."""
    on_copy = {"org": world.org, "namespace": world.copy}
    stored = await _call(
        world.base, world.tokens["curator"], "collection.settings_set", **on_copy, **limits
    )
    assert {name: stored[name] for name in limits} == limits, stored


async def _saves(world: _World, tmp_path: Path) -> None:
    """x's kept save in `KEPT` and labelled one in `LABELLED`, and z's labelled one there,
    each saved after its writer read the copy and each `_searchable`."""
    await _read_copy(world, "x")
    await _put(world, "x", KEPT, "kept-plan", tmp_path)
    await _put(world, "x", LABELLED, "labelled-plan", tmp_path)
    await _read_copy(world, "z")
    await _put(world, "z", LABELLED, "z-plan", tmp_path)
    await _stored_in(world, "labelled-plan", f"{LABELLED}~derived")
    await _stored_in(world, "z-plan", f"{LABELLED}~derived")
    await _searchable(world, KEPT, "kept-plan")
    await _searchable(world, LABELLED, "labelled-plan")
    await _searchable(world, LABELLED, "z-plan")


async def test_a_collection_limit_leaves_another_writer_s_save_out_of_the_stores_reads_at_true(
    sent: list[_Sent], tmp_path: Path, mint_test_token: Callable[..., str]
) -> None:
    async with _world("stores-limits", mint_test_token, collection=True) as world:
        await _saves(world, tmp_path)
        holds = _holds(world, tmp_path)

        # A limit binds no read of the caller's own rows: x's saves come back the same.
        await _limits(world, bulk_per_item="off")
        assert [await holds(KEPT, s, "kept-plan") for s in SETTINGS] == [True, False, True]
        labelled = [await holds(LABELLED, s, "labelled-plan") for s in SETTINGS]
        assert labelled == [True, False, True]

        # Under the recall limit too, which binds every read the client makes on its own, a
        # read at True serves x's own saves and none of z's, and names the recall limit.
        await _limits(world, recall_per_item="off")
        assert await holds(KEPT, True, "kept-plan")
        before = len(sent)
        assert await holds(LABELLED, True, "labelled-plan")
        assert not await holds(LABELLED, True, "z-plan")
        reads = [s for s in sent[before:] if s.per_item is True]
        ops = {"memory.get", "memory.list", "memory.bulk_get", "memory.search"}
        assert {s.op for s in reads} == ops, reads
        for s in reads:
            entry = per_item_entry(s.answer) or {}
            assert (entry.get("setting"), entry.get("reason")) == ("recall_per_item", "clamped"), s

        # x's own search, which the client did not make on its own, takes no recall limit.
        await _searchable(world, LABELLED, "z-plan")
    _unmarked_below_true(sent)


def _sent_as_previous_release(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every op request from here on goes as the previous release's Python SDK sends it:
    with neither the read mark nor `include_per_item`, and that release's build as its
    `X-Loom-SDK`."""
    build = previous_build("loom-py")
    send = httpx.AsyncClient.send

    async def previous(
        self: httpx.AsyncClient, request: httpx.Request, **kw: Any
    ) -> httpx.Response:
        json_body = request.headers.get("content-type", "").startswith("application/json")
        if request.method == "POST" and "/v1/" in request.url.path and json_body:
            dropped = {"x-loom-read", "x-loom-sdk", "content-length"}
            headers = {k: v for k, v in request.headers.items() if k.lower() not in dropped}
            headers["X-Loom-SDK"] = build
            body = json.loads(request.content)
            body.pop("include_per_item", None)
            request = httpx.Request(
                "POST",
                request.url,
                headers=headers,
                content=json.dumps(body).encode(),
                extensions=request.extensions,
            )
        return await send(self, request, **kw)

    monkeypatch.setattr(httpx.AsyncClient, "send", previous)


async def test_a_previous_release_s_store_reads_its_own_saves_and_none_of_another_writer_s(
    sent: list[_Sent],
    tmp_path: Path,
    mint_test_token: Callable[..., str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The previous release's Python SDK sends neither the setting nor the mark: its
    `memory.get` and `memory.search` are an earlier client's reads and its `memory.list` and
    `memory.bulk_get` bulk reads that send no setting, each served the caller's own kept
    and labelled rows, the kept ones under any user, and none another writer drew from the
    copy, unmarked; two more turns of reads and saves on one session protection then save
    and read back kept rows the same way, and the marked answers are the saves', each of
    them. The server reads every earlier build the same way, and a request with none
    (`tests/unit/test_per_item_scope.py`). The sessions' and the Java chat memories'
    transcripts are conversation turns, which carry no label, and a session's pack, a recall
    read that sends no setting, serves no per-item row."""
    async with _world("stores-previous", mint_test_token) as world:
        await _saves(world, tmp_path)
        _sent_as_previous_release(monkeypatch)
        before = len(sent)
        holds = _holds(world, tmp_path)
        # The store's setting goes unsent, so its reads set no session protection.
        assert await holds(KEPT, "own", "kept-plan")
        assert await holds(LABELLED, "own", "labelled-plan")
        assert not await holds(LABELLED, "own", "z-plan")
        family = tmp_path / "turns"
        async with _store_agent(world, "x", KEPT, "own", family, "langgraph", writes=True) as a:
            store = LoomStore(a)
            for turn in ("turn-1", "turn-2"):
                assert await store.aget(STORE_NS, "kept-plan") is not None
                await store.aput(STORE_NS, turn, _note())
                assert _kept_in(_saved(sent, "memory.set")) == {"namespace": KEPT, "user_id": "x"}
            listed = {i.key for i in await store.asearch(STORE_NS)}
            assert {"kept-plan", "turn-1", "turn-2"} <= listed, listed
        requests = sent[before:]
        ops = {"memory.get", "memory.list", "memory.bulk_get", "memory.search", "memory.set"}
        assert {s.op for s in requests} >= ops, requests
        assert all((s.mark, s.per_item) == (None, UNSENT) for s in requests), requests
        # The marked requests are the saves, each of them: one left unmarked fails here.
        saves = [s for s in requests if s.op == "memory.set"]
        assert [s for s in requests if s.answer.get("mirrored")] == saves, requests


# The TypeScript SDK, whose stores run from here with npm once its dependencies are installed.
TYPESCRIPT_SDK = Path(__file__).resolve().parents[2] / "sdk" / "typescript"
NPM = shutil.which("npm")


@pytest.mark.skipif(
    NPM is None or not (TYPESCRIPT_SDK / "node_modules").is_dir(),
    reason="needs npm and the TypeScript SDK's dependencies (npm --prefix sdk/typescript ci)",
)
async def test_the_typescript_stores_read_back_a_save_kept_for_their_person(
    tmp_path: Path, mint_test_token: Callable[..., str]
) -> None:
    """The LangGraph.js store's and the Mastra storage's kept saves in
    `sdk/typescript/test/integ/store-per-item.test.ts`, on x's token after x read the copy;
    the Mastra storage's resource is x, the user Loom keeps x's saves under, as it reads only
    its resource's rows."""
    async with _world("stores-kept-ts", mint_test_token) as world:
        await _read_copy(world, "x")
        env = {k: v for k, v in os.environ.items() if k not in ("LOOM_API_KEY", "FORCE_COLOR")}
        env |= {
            "LOOM_BASE_URL": world.base,
            "LOOM_ORG": world.org,
            "LOOM_KEPT_NAMESPACE": KEPT,
            "LOOM_KEPT_TOKEN": world.tokens["x"],
            "LOOM_KEPT_USER": "x",
            "NO_COLOR": "1",
        }
        run = await asyncio.create_subprocess_exec(
            str(NPM),
            "run",
            "test:integ",
            "--",
            "test/integ/store-per-item.test.ts",
            "-t",
            "kept",
            cwd=TYPESCRIPT_SDK,
            env=env,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            start_new_session=True,
        )
        try:
            out, _ = await asyncio.wait_for(run.communicate(), 300)
        finally:
            # A run cut short leaves none of its processes behind: npm, vitest and its
            # workers share the session npm leads.
            if run.returncode is None:
                with suppress(ProcessLookupError):
                    os.killpg(run.pid, signal.SIGKILL)
                await run.wait()
    printed = out.decode(errors="replace")
    assert run.returncode == 0, printed[-4000:]
    assert re.search(r"Tests\s+2 passed", printed), printed[-4000:]
