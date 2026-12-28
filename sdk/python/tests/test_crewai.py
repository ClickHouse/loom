"""LoomCrewMemory: a CrewAI Memory over a fake Loom agent — what each memory
call sends, what a crew run asks of it (with a fake LLM, no network), and the
refusals for what Loom does not do."""

from __future__ import annotations

import asyncio
import dataclasses
import functools
import importlib
import json
import os
import sys
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest
from _automatic_fake import RECALL_PINS, automatic_read_sync
from crewai import Agent as CrewAgent
from crewai import Crew, Task
from crewai.llms.base_llm import BaseLLM
from crewai.memory.unified_memory import Memory
from crewai.tools.memory_tools import RecallMemoryTool, RememberTool
from loom import Agent, SyncAgent
from loom.errors import BackendUnavailable, from_response
from loom.integrations.crewai import LoomCrewMemory
from loom.memory import MemorySearchHit, MemorySearchResult
from loom.session_protection import (
    AutomaticCaptureSuppressed,
    SessionProtection,
    SessionProtectionUnavailable,
    observation_scope,
)
from pydantic import Field, ValidationError


class _FakeMemory:
    """A SyncAgent's memory client: blocking calls."""

    def __init__(self, hits: list[MemorySearchHit] | None = None, abstain: bool = False) -> None:
        self.calls: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []
        self._hits = hits or []
        self._abstain = abstain

    def search(self, query: str, **kw: Any) -> MemorySearchResult:
        self.calls.append(("search", (query,), kw))
        result = MemorySearchResult(self._hits)
        result.abstain = self._abstain
        return result

    def set(self, key: str, value: str, **kw: Any) -> dict[str, Any]:
        self.calls.append(("set", (key, value), kw))
        return {}

    def set_from_messages(self, messages: list[dict[str, Any]], **kw: Any) -> dict[str, Any]:
        self.calls.append(("set_from_messages", (messages,), kw))
        return {}


def _hit(key: str, text: str, sim: float = 0.9) -> MemorySearchHit:
    return MemorySearchHit(
        memory_key=key, memory_type="semantic", content_excerpt=text, similarity=sim
    )


@dataclasses.dataclass
class _TransportState:
    session_protection: SessionProtection | None = None


@dataclasses.dataclass
class _AgentState:
    transport: _TransportState = dataclasses.field(default_factory=_TransportState)


def _sync_agent(fake: _FakeMemory) -> SyncAgent:
    sync = object.__new__(SyncAgent)
    sync.memory = fake  # type: ignore[assignment]
    sync.automatic_read = functools.partial(automatic_read_sync, sync)  # type: ignore[method-assign]
    sync._agent = _AgentState()  # type: ignore[assignment]
    return sync


def _memory(fake: _FakeMemory, **kw: Any) -> LoomCrewMemory:
    return LoomCrewMemory(agent=_sync_agent(fake), **kw)


def test_it_is_a_crewai_memory_with_no_local_store() -> None:
    memory = _memory(_FakeMemory())
    assert isinstance(memory, Memory)
    # Reading the storage property can create the backend. Check the private fields directly.
    storage = {name for name in Memory.__private_attributes__ if "storage" in name}
    assert storage
    assert memory.__pydantic_private__ is not None
    for name in storage:
        assert memory.__pydantic_private__.get(name) is None, name


def test_recall_searches_loom_and_returns_matches() -> None:
    fake = _FakeMemory([_hit("k1", "Alice prefers aisle seats", 0.91)])
    matches = _memory(fake, user_id="alice").recall("seat", categories=["travel"], limit=3)
    assert fake.calls == [
        (
            "search",
            ("seat",),
            {
                **RECALL_PINS,
                "top_k": 3,
                "namespace_scope": "this",
                "tags": ["travel"],
                "user_id": "alice",
            },
        )
    ]
    assert [(m.record.id, m.record.content, m.score) for m in matches] == [
        ("k1", "Alice prefers aisle seats", 0.91)
    ]


def test_recall_returns_nothing_when_loom_abstains_unless_told_not_to() -> None:
    weak = _FakeMemory([_hit("k", "weak", 0.2)], abstain=True)
    assert _memory(weak).recall("seat") == []
    assert [m.record.id for m in _memory(weak, honour_abstain=False).recall("seat")] == ["k"]


def test_remember_writes_one_content_keyed_memory() -> None:
    fake = _FakeMemory()
    memory = _memory(fake, tags=["crew"], user_id="alice")
    first = memory.remember("Alice prefers aisle seats", categories=["travel"])
    again = memory.remember("  Alice prefers aisle seats ")
    with pytest.raises(ValueError, match="nothing to remember"):
        memory.remember("   ")
    assert first is not None and again is not None and first.id == again.id
    assert first.id.startswith("crewai/")
    assert fake.calls[0] == (
        "set",
        (first.id, "Alice prefers aisle seats"),
        {"tags": ["crew", "travel"], "user_id": "alice", "wait_for_verdict": True},
    )


# A bot's write refused for declaring nothing when its run read nothing.
UNDECLARED = {"code": "VALIDATION_FAILED", "reason": "derivation_required", "namespaces": []}


class _RefusingMemory(_FakeMemory):
    """Refuses each set that declares no `labels` with `UNDECLARED`."""

    def set(self, key: str, value: str, **kw: Any) -> dict[str, Any]:
        if "labels" not in kw:
            self.calls.append(("refused", (key, value), kw))
            raise from_response({"detail": UNDECLARED}, 422)
        return super().set(key, value, **kw)


def test_remember_refused_for_declaring_nothing_goes_once_more_declaring_outside_content() -> None:
    fake = _RefusingMemory()
    record = _memory(fake, user_id="alice").remember("Alice prefers aisle seats")
    assert record is not None
    kw = {"tags": None, "user_id": "alice", "wait_for_verdict": True}
    assert fake.calls == [
        ("refused", (record.id, "Alice prefers aisle seats"), kw),
        ("set", (record.id, "Alice prefers aisle seats"), {**kw, "labels": []}),
    ]


def test_remember_many_sends_the_texts_for_extraction() -> None:
    fake = _FakeMemory()
    assert (
        _memory(fake, tags=["crew"]).remember_many(["Task output one", " "], categories=["t"]) == []
    )
    assert fake.calls == [
        (
            "set_from_messages",
            ([{"role": "assistant", "content": "Task output one"}],),
            {"extra_tags": ["crew", "t"], "user_id": None, "defer": True},
        )
    ]


def test_extraction_is_loom_s() -> None:
    memory = _memory(_FakeMemory())
    assert memory.extract_memories("raw task output") == ["raw task output"]
    assert memory.extract_memories("  ") == []


def test_reset_and_forget_refuse() -> None:
    memory = _memory(_FakeMemory())
    with pytest.raises(NotImplementedError, match="memory.delete"):
        memory.reset()
    with pytest.raises(NotImplementedError, match="memory.delete"):
        memory.forget(scope="/")


class _FakeLLM(BaseLLM):
    """Answers every call at once and keeps the prompts it saw."""

    prompts: list[str] = Field(default_factory=list)

    def call(self, messages: Any, *args: Any, **kwargs: Any) -> str:
        self.prompts.append(str(messages))
        return "Thought: I know.\nFinal Answer: Alice wants an aisle seat."

    def supports_function_calling(self) -> bool:
        return False

    def get_context_window_size(self) -> int:
        return 8192


def test_a_crew_run_recalls_into_the_prompt_and_saves_its_output() -> None:
    fake = _FakeMemory([_hit("k1", "Alice flies to Lisbon every month")])
    llm = _FakeLLM(model="fake")
    agent = CrewAgent(role="travel agent", goal="book seats", backstory="", llm=llm)
    task = Task(description="Which seat does Alice want?", expected_output="a seat", agent=agent)
    crew = Crew(agents=[agent], tasks=[task], memory=_memory(fake))
    assert crew.kickoff().raw == "Alice wants an aisle seat."
    ops = [op for op, _, _ in fake.calls]
    assert ops[0] == "search" and "set_from_messages" in ops
    assert any("Alice flies to Lisbon every month" in p for p in llm.prompts)
    (messages,), _ = next((a, kw) for op, a, kw in fake.calls if op == "set_from_messages")
    assert "Alice wants an aisle seat." in messages[0]["content"]


def test_a_real_sync_agent_posts_memory_search_as_an_automatic_read() -> None:
    posts: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        posts.append(request)
        return httpx.Response(200, json={"results": []})

    with SyncAgent(
        org="acme", namespace="research", agent="bot", base_url="http://x", api_key="k"
    ) as sa:
        sa.transport._client = httpx.AsyncClient(
            base_url="http://x", transport=httpx.MockTransport(respond)
        )
        assert LoomCrewMemory(agent=sa, user_id="alice").recall("seat", limit=2) == []
    (request,) = posts
    body = json.loads(request.content)
    assert request.url.path == "/v1/memory.search"
    assert (body["query"], body["top_k"], body["user_id"]) == ("seat", 2, "alice")
    assert body["namespace_scope"] == "this"
    # The typed client's wire defaults, whatever the namespace's retrieval defaults.
    assert {k: body[k] for k in RECALL_PINS} == RECALL_PINS
    # The client's own read: its per-item setting and the mark.
    assert (body["include_per_item"], request.headers["X-Loom-Read"]) == ("own", "automatic")


def test_without_crewai_the_import_names_the_extra(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "crewai.memory.types", None)
    monkeypatch.delitem(sys.modules, "loom.integrations.crewai")
    with pytest.raises(ImportError, match=r"clickhouse-loom\[crewai\]"):
        importlib.import_module("loom.integrations.crewai")


def test_recall_leaves_out_rows_below_the_floor_then_caps_at_limit() -> None:
    weak = dataclasses.replace(_hit("k2", "weak", 0.2), below_threshold=True)
    fake = _FakeMemory([_hit("k1", "aisle seats"), weak, _hit("k3", "vegetarian")])
    assert [m.record.id for m in _memory(fake).recall("seat", limit=2)] == ["k1", "k3"]
    loose = _memory(fake, honour_abstain=False).recall("seat", limit=2)
    assert [m.record.id for m in loose] == ["k1", "k2"]


def test_an_async_loom_agent_is_refused() -> None:
    agent = Agent(org="acme", namespace="research", agent="bot", base_url="http://x", api_key="k")
    with pytest.raises(ValidationError, match="SyncAgent"):
        LoomCrewMemory(agent=agent)


def test_the_scope_tree_and_private_records_are_refused() -> None:
    memory = _memory(_FakeMemory())
    refused = (
        lambda: memory.scope("/agent/a"),
        lambda: memory.slice(["/agent/a"]),
        lambda: memory.update("crewai/k", content="x"),
        memory.list_scopes,
        memory.list_records,
        memory.info,
        memory.tree,
        memory.list_categories,
        memory.reset_all,
    )
    for call in refused:
        with pytest.raises(NotImplementedError):
            call()
    with pytest.raises(NotImplementedError, match="private"):
        memory.remember("Alice prefers aisle seats", private=True)
    with pytest.raises(NotImplementedError, match="private"):
        memory.remember_many(["Alice prefers aisle seats"], private=True)


def test_a_read_only_memory_saves_nothing() -> None:
    fake = _FakeMemory()
    memory = _memory(fake, read_only=True)
    assert memory.remember("Alice prefers aisle seats") is None
    assert memory.remember_many(["Alice prefers aisle seats"]) == []
    assert fake.calls == []
    memory.recall("seat")
    ((op, _, kw),) = fake.calls
    assert (op, kw["auto_touch"]) == ("search", False)  # a read records no usage


def test_the_remember_tool_saves_through_loom() -> None:
    fake = _FakeMemory()
    tool = RememberTool(memory=_memory(fake))
    assert tool._run(contents="Alice prefers aisle seats").startswith("Saved to memory")
    ((op, (key, value), _),) = fake.calls
    assert (op, value) == ("set", "Alice prefers aisle seats") and key.startswith("crewai/")
    with pytest.raises(ValueError, match="nothing to remember"):
        tool._run(contents="  ")


def test_recall_keeps_the_memory_s_tags_and_narrows_by_category() -> None:
    travel = dataclasses.replace(_hit("k1", "Alice prefers aisle seats"), tags=("crew-a", "travel"))
    food = dataclasses.replace(_hit("k2", "Alice is vegetarian"), tags=("crew-a", "food"))
    fake = _FakeMemory([travel, food])
    matches = _memory(fake, tags=["crew-a"]).recall("Alice", categories=["travel"])
    assert [m.record.id for m in matches] == ["k1"]
    ((_, _, kw),) = fake.calls
    assert (kw["tags"], kw["include_tags"], kw["top_k"]) == (["crew-a"], True, 50)
    assert (kw["bodies"], kw["explain"]) == ("full", False)  # the stored clip at any top_k
    fake.calls.clear()
    _memory(fake).recall("Alice", categories=["travel"])
    ((_, _, kw),) = fake.calls
    assert (kw["tags"], "include_tags" in kw) == (["travel"], False)


def test_a_narrowed_recall_finds_a_category_past_the_first_limit_hits() -> None:
    others = [
        dataclasses.replace(_hit(f"k{i}", f"Alice note {i}", 0.9), tags=("crew-a", "travel"))
        for i in range(12)
    ]
    billing = dataclasses.replace(_hit("b", "Alice pays by card", 0.5), tags=("crew-a", "billing"))

    class _TopK(_FakeMemory):
        def search(self, query: str, **kw: Any) -> MemorySearchResult:
            return MemorySearchResult(super().search(query, **kw)[: kw["top_k"]])

    fake = _TopK([*others, billing])
    matches = _memory(fake, tags=["crew-a"]).recall("Alice", categories=["billing"], limit=10)
    assert [m.record.id for m in matches] == ["b"]


def test_a_narrowed_recall_stays_within_memory_search_s_top_k_bound() -> None:
    fake = _FakeMemory()
    _memory(fake, tags=["crew-a"]).recall("Alice", categories=["billing"], limit=200)
    ((_, _, kw),) = fake.calls
    assert kw["top_k"] == 500


def test_an_unnarrowed_recall_stays_within_memory_search_s_top_k_bound() -> None:
    fake = _FakeMemory()
    _memory(fake).recall("Alice", limit=600)
    ((_, _, kw),) = fake.calls
    assert kw["top_k"] == 500


def test_a_crew_runs_on_when_loom_is_unreachable() -> None:
    class _Down(_FakeMemory):
        def search(self, query: str, **kw: Any) -> MemorySearchResult:
            super().search(query, **kw)
            raise BackendUnavailable("loom unreachable")

        def set(self, key: str, value: str, **kw: Any) -> dict[str, Any]:
            super().set(key, value, **kw)
            raise BackendUnavailable("loom unreachable")

        def set_from_messages(self, messages: list[dict[str, Any]], **kw: Any) -> dict[str, Any]:
            super().set_from_messages(messages, **kw)
            raise BackendUnavailable("loom unreachable")

    llm = _FakeLLM(model="fake")
    agent = CrewAgent(role="travel agent", goal="book seats", backstory="", llm=llm)
    task = Task(description="Which seat does Alice want?", expected_output="a seat", agent=agent)
    down = _Down()
    crew = Crew(agents=[agent], tasks=[task], memory=_memory(down))
    assert crew.kickoff().raw == "Alice wants an aisle seat."  # no memory, no error
    assert [op for op, _, _ in down.calls] == ["search", "set_from_messages"]  # both tried


@contextmanager
def _protected_agent(
    family: SessionProtection | None,
    respond: Callable[[httpx.Request], httpx.Response],
) -> Iterator[SyncAgent]:
    with pytest.MonkeyPatch.context() as environment:
        environment.setenv("NO_PROXY", "*")
        environment.setenv("no_proxy", "*")
        with SyncAgent(
            org="acme",
            namespace="support",
            agent="bot",
            base_url="http://inert.invalid",
            api_key="test-token",
            session_protection=family,
            pacing=False,
            coalesce_sets=False,
            auto_run=False,
            mentor_brief=False,
            retry={"max_attempts": 1},
        ) as agent:
            agent.transport._client._transport = httpx.MockTransport(respond)
            yield agent


def _reply(request: httpx.Request) -> httpx.Response:
    if request.url.path == "/v1/memory.search":
        return httpx.Response(200, json={"results": []})
    assert request.url.path in {"/v1/memory.set", "/v1/memory.set_from_messages"}
    return httpx.Response(200, json={"stored": True})


def _mirrored_reply() -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "mirrored": True,
            "results": [
                {
                    "memory_key": "seat",
                    "memory_type": "semantic",
                    "content_excerpt": "private recalled content",
                    "distance": 0.1,
                    "similarity": 0.9,
                }
            ],
        },
    )


def test_protected_agent_mock_transport_ignores_inherited_proxies(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for name in (
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "http_proxy",
        "https_proxy",
        "all_proxy",
    ):
        monkeypatch.setenv(name, "http://127.0.0.1:9")
    monkeypatch.setenv("NO_PROXY", "localhost")
    monkeypatch.setenv("no_proxy", "localhost")

    def respond(request: httpx.Request) -> httpx.Response:
        raise AssertionError("Transport selection must not send a request")

    with _protected_agent(None, respond) as agent:
        selected = agent.transport._client._transport_for_url(
            httpx.URL("http://inert.invalid/v1/memory.search")
        )
        assert isinstance(selected, httpx.MockTransport)
    assert os.environ["NO_PROXY"] == "localhost"
    assert os.environ["no_proxy"] == "localhost"


@pytest.mark.parametrize("operation", ["recall", "remember", "remember_many"])
@pytest.mark.parametrize("constructor_context", ["bound", "ambient"])
def test_automatic_callbacks_retain_constructor_contributors_after_rebinding(
    tmp_path: Path, constructor_context: str, operation: str
) -> None:
    original = SessionProtection.create(base=tmp_path / "original")
    replacement = SessionProtection.create(base=tmp_path / "replacement")
    producer = SessionProtection.create(base=tmp_path / "producer")
    posts: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        posts.append(request.url.path)
        return _reply(request)

    with _protected_agent(original if constructor_context == "bound" else None, respond) as agent:
        if constructor_context == "ambient":
            with observation_scope((original,)):
                memory = LoomCrewMemory(agent=agent)
        else:
            memory = LoomCrewMemory(agent=agent)
        agent.transport.session_protection = replacement
        original.mark()
        with producer.automatic(), pytest.raises(AutomaticCaptureSuppressed):
            if operation == "recall":
                memory.recall("private request")
            elif operation == "remember":
                memory.remember("automatic task output")
            else:
                memory.remember_many(["automatic task output"])
        assert posts == []
        assert not replacement.protected and not producer.protected


@pytest.mark.parametrize("earlier_callback", ["recall", "extract_memories"])
def test_automatic_capture_retains_earlier_callback_contributors(
    tmp_path: Path, earlier_callback: str
) -> None:
    original = SessionProtection.create(base=tmp_path / "original")
    contributor = SessionProtection.create(base=tmp_path / "contributor")
    replacement = SessionProtection.create(base=tmp_path / "replacement")
    producer = SessionProtection.create(base=tmp_path / "producer")
    posts: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        posts.append(request.url.path)
        return _reply(request)

    with _protected_agent(original, respond) as agent:
        memory = LoomCrewMemory(agent=agent)
        with observation_scope((contributor,)):
            if earlier_callback == "recall":
                assert memory.recall("ordinary request") == []
            else:
                assert memory.extract_memories("raw task output") == ["raw task output"]
        before = list(posts)
        contributor.mark()
        agent.transport.session_protection = replacement
        with producer.automatic(), pytest.raises(AutomaticCaptureSuppressed):
            memory.remember_many(["later automatic output"])
        assert posts == before
        assert not replacement.protected and not producer.protected


def test_native_crew_refuses_protected_automatic_recall_and_output_capture(tmp_path: Path) -> None:
    original = SessionProtection.create(base=tmp_path / "original")
    replacement = SessionProtection.create(base=tmp_path / "replacement")
    producer = SessionProtection.create(base=tmp_path / "producer")
    posts: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        posts.append(request.url.path)
        return _reply(request)

    with _protected_agent(original, respond) as agent:
        memory = LoomCrewMemory(agent=agent)
        llm = _FakeLLM(model="fake")
        crew_agent = CrewAgent(role="travel agent", goal="book seats", backstory="", llm=llm)
        task = Task(
            description="Which seat does Alice want?", expected_output="a seat", agent=crew_agent
        )
        crew = Crew(agents=[crew_agent], tasks=[task], memory=memory)
        agent.transport.session_protection = replacement
        original.mark()
        with producer.automatic():
            assert crew.kickoff().raw == "Alice wants an aisle seat."
        assert posts == []
        assert not replacement.protected and not producer.protected


def test_automatic_capture_retains_constructor_root_across_auth_await(tmp_path: Path) -> None:
    original = SessionProtection.create(base=tmp_path / "original")
    current = SessionProtection.create(base=tmp_path / "current")
    replacement = SessionProtection.create(base=tmp_path / "replacement")
    producer = SessionProtection.create(base=tmp_path / "producer")
    posts: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        posts.append(request.url.path)
        return _reply(request)

    with _protected_agent(original, respond) as agent:
        memory = LoomCrewMemory(agent=agent)
        agent.transport.session_protection = current

        class RebindingAuth(httpx.Auth):
            async def async_auth_flow(self, request: httpx.Request) -> AsyncIterator[httpx.Request]:
                await asyncio.sleep(0)
                original.mark()
                agent.transport.session_protection = replacement
                yield request

        agent.transport._client.auth = RebindingAuth()
        with producer.automatic(), pytest.raises(AutomaticCaptureSuppressed):
            memory.remember_many(["automatic task output"])
        assert posts == []
        assert not current.protected and not replacement.protected and not producer.protected


def test_marked_recall_is_retained_before_later_automatic_capture(tmp_path: Path) -> None:
    original = SessionProtection.create(base=tmp_path / "original")
    current = SessionProtection.create(base=tmp_path / "current")
    replacement = SessionProtection.create(base=tmp_path / "replacement")
    producer = SessionProtection.create(base=tmp_path / "producer")
    posts: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        posts.append(request.url.path)
        if request.url.path == "/v1/memory.search":
            return _mirrored_reply()
        return _reply(request)

    with _protected_agent(original, respond) as agent:
        memory = LoomCrewMemory(agent=agent)
        agent.transport.session_protection = current
        assert [match.record.content for match in memory.recall("private request")] == [
            "private recalled content"
        ]
        assert SessionProtection.open(current.pointer()).protected
        agent.transport.session_protection = replacement
        with producer.automatic(), pytest.raises(AutomaticCaptureSuppressed):
            memory.remember_many(["automatic task output"])
        assert SessionProtection.open(original.pointer()).protected
        assert posts == ["/v1/memory.search"]
        assert not replacement.protected and not producer.protected


def test_failed_retained_observation_withholds_recalled_content(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    broken = SessionProtection.create(base=tmp_path / "broken")
    current = SessionProtection.create(base=tmp_path / "current")
    mark = SessionProtection.mark
    posts: list[str] = []

    def fail_one(family: SessionProtection) -> None:
        if family == broken:
            raise SessionProtectionUnavailable()
        mark(family)

    def respond(request: httpx.Request) -> httpx.Response:
        posts.append(request.url.path)
        return _mirrored_reply()

    with _protected_agent(broken, respond) as agent:
        memory = LoomCrewMemory(agent=agent)
        agent.transport.session_protection = current
        monkeypatch.setattr(SessionProtection, "mark", fail_one)
        with pytest.raises(SessionProtectionUnavailable):
            memory.recall("withhold a failed observation")
        assert current.protected and posts == ["/v1/memory.search"]


@pytest.mark.parametrize("operation", ["remember", "remember_many", "recall"])
def test_protected_family_allows_explicit_native_memory_tools(
    tmp_path: Path, operation: str
) -> None:
    family = SessionProtection.create(base=tmp_path / "family")
    posts: list[tuple[str, dict[str, Any]]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        posts.append((request.url.path, json.loads(request.content)))
        return _reply(request)

    with _protected_agent(family, respond) as agent:
        memory = LoomCrewMemory(agent=agent, user_id="alice", tags=["crew"])
        with family.automatic():
            assert memory.recall("ordinary request") == []
        family.mark()
        if operation == "recall":
            assert (
                RecallMemoryTool(memory=memory)._run(queries="explicit search")
                == "No relevant memories found."
            )
            assert posts[-1][0] == "/v1/memory.search"
            assert posts[-1][1]["query"] == "explicit search"
        else:
            contents: str | list[str] = (
                "explicit note" if operation == "remember" else ["one", "two"]
            )
            result = RememberTool(memory=memory)._run(contents=contents)
            assert result.startswith(
                "Saved to memory" if operation == "remember" else "Saving 2 items"
            )
            assert posts[-1][0] == (
                "/v1/memory.set" if operation == "remember" else "/v1/memory.set_from_messages"
            )
        assert len(posts) == 2
        assert posts[-1][1]["user_id"] == "alice"
        assert family.protected


def test_read_only_protected_memory_keeps_native_no_write_semantics(tmp_path: Path) -> None:
    family = SessionProtection.create(base=tmp_path / "family")
    family.mark()
    posts: list[tuple[str, dict[str, Any]]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        posts.append((request.url.path, json.loads(request.content)))
        return _reply(request)

    with _protected_agent(family, respond) as agent:
        memory = LoomCrewMemory(agent=agent, read_only=True)
        assert memory.remember("ignored") is None
        assert memory.remember_many(["ignored"]) == []
        assert memory.recall("explicit read") == []
        assert [op for op, _ in posts] == ["/v1/memory.search"]
        assert posts[0][1]["auto_touch"] is False
