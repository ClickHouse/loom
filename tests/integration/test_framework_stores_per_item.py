"""Framework stores, sessions and chat memories against a running Loom: each reads back its
own rows as reads the client makes on its own. At each `automatic_per_item` setting
(`"own"`, `False`, `True`) every read a store makes of its rows carries `X-Loom-Read:
automatic` and the setting as `include_per_item`, which the server reads (no answer names it
in `ignored_args`), but for Haystack's duplicate check before a write, which sends at least
`"own"`; no write carries either; and the store reads back what it wrote, which holds no
per-item content, so every setting serves it.

The TypeScript stores run the same cases in `sdk/typescript/test/integ/store-per-item.test.ts`,
the Java chat memories and the n8n chat memory in their own suites."""

from __future__ import annotations

import json
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import httpx
import pytest
from loom import Agent, per_item
from loom.integrations.langgraph import LoomStore
from loom.integrations.strands import LoomMemoryStore

from tests.integration._eventually import eventually
from tests.integration._resources import unique_org

SETTINGS: list[per_item.AutomaticPerItem] = ["own", False, True]
NAMESPACE = "stores"
# What a request that sent no `include_per_item` is recorded with.
UNSENT = "-"
# Builds a client's keyword arguments for a fresh org's namespace (`identity`).
Identity = Callable[..., dict[str, Any]]


@dataclass(frozen=True)
class _Sent:
    """One op request: the op, its read mark, the `include_per_item` it sent and the answer's
    `ignored_args`."""

    op: str
    mark: str | None
    per_item: object
    ignored: tuple[str, ...]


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


def _agent(name: str, **identity: Any) -> Agent:
    return Agent(agent=name, mentor_brief=False, auto_run=False, **identity)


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
async def test_the_openai_agents_session_reads_back_its_items(
    setting: per_item.AutomaticPerItem, sent: list[_Sent], identity: Identity
) -> None:
    # SDK extras, outside the server's environment: install them to run these.
    pytest.importorskip("agents")
    from loom.integrations.openai_agents import LoomSession

    # The second item is past the list's preview, so the session reads it whole by key.
    items = [
        {"role": "user", "content": "I prefer aisle seats"},
        {"role": "user", "content": "x" * 5000},
    ]
    async with _agent("openai-agents", **identity("stores-openai-agents", setting)) as agent:
        if not (await agent.capabilities()).has("memory.append_batch"):
            pytest.skip(
                "the session appends through memory.append_batch, which this server does not serve"
            )
        session = LoomSession(agent, "trip-42", user_id="alice")
        await session.add_items(items)
        assert await session.get_items() == items
        assert await session.pop_item() == items[1]
        await session.clear_session()
        assert await session.get_items() == []
    _marked(sent, setting, {"memory.list", "memory.get"})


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
    # The duplicate check before the write reads at least the token's own documents.
    check = next(s for s in sent if s.op == "knowledge.get")
    assert (check.mark, check.per_item) == ("automatic", setting or "own"), check
    rest = [s for s in sent if s is not check]
    _marked(rest, setting, {"knowledge.get", "knowledge.list"})
