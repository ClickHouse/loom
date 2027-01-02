"""The background work of a session is booked to that session: the step that embeds a save
after its answer, and the passes that read its capture, distil its tool calls, embed its
memories, look for links between them and name their entities each write what they spent
under the session, or under the run of the MCP connection only it used, and its receipt adds
them up.

The fake providers report no spend. Here they report it, at a price, and a list of bills
stands beside the ledger to compare. The real operations, gates, handlers and passes, in this
process (`_in_process.served`). Skips without LOOM_CH_HOST."""

from __future__ import annotations

import asyncio
import json
from collections import deque
from collections.abc import Callable, Coroutine
from datetime import UTC, datetime
from typing import Any, NamedTuple

import pytest

from server.auth.context import set_current_auth
from server.core.ch import get_client
from server.core.token_counter import estimated_tokens
from server.embedding.embedder import get_embedder
from server.embedding.fake import FakeNGramEmbedder
from server.llm.client import LLMResult
from server.llm.fake import FakeLLMClient
from server.memory.app import link_suggestions as suggestions
from server.memory.app.embed_queue import queue_written
from server.memory.store import link_suggestions as suggestion_jobs
from server.memory.workers import (
    embedding,
    entity_extractor,
    extraction_queue,
    link_suggestions,
    observe_extract,
)
from server.observability import cost_accumulator as costs
from server.settings import settings
from tests.integration.test_link_suggestions import CAPTURE_TAGS, _OnlyOrg
from tests.integration.test_session_receipt import ANA, TEAM, Desk, S
from tests.integration.test_session_receipt import desk as desk  # the fixture

pytestmark = pytest.mark.skipif(
    settings.storage_authority == "postgres",
    reason="a claim of queued captures takes no org filter under the Postgres authority",
)

T, WEB = "sess-two", "web"
CONNECTION = "c-1"
# The word in each text of session T, and of the memory that names no session. Every other
# text is of session S, or made from one that is.
WORDS = {T: "tramontane", "": "mistral"}
MICRO_USD = 1e-6  # what a stored cost is rounded to


class Bill(NamedTuple):
    """One provider call: its dollars, and the tokens of each session's texts in it."""

    usd: float
    tokens: dict[str, int]


class Row(NamedTuple):
    """One worker row of the ledger."""

    operation: str
    session_id: str
    run_id: str
    usd: float


def _bill(usd: float, texts: list[str]) -> Bill:
    tokens = {S: 0, T: 0, "": 0}
    for text in texts:
        tokens[next((session for session, word in WORDS.items() if word in text), S)] += (
            estimated_tokens(text)
        )
    return Bill(usd, tokens)


def _owed(bills: list[Bill], session: str) -> float:
    return sum(bill.usd * bill.tokens[session] / sum(bill.tokens.values()) for bill in bills)


class Suggests:
    """The suggestion model. A fake client would leave the pass idle."""

    provider, model = "openai", "fake-echo-1"

    async def complete(self, system: str, user: str, *_: Any, **__: Any) -> LLMResult:
        text = json.dumps({"kinds": [], "links": []})
        spent = {"tokens_in": len(user) // 4, "tokens_out": len(text) // 4}
        return LLMResult(text=text, provider=self.provider, model=self.model, **spent)


@pytest.fixture
def billed(monkeypatch: pytest.MonkeyPatch) -> list[Bill]:
    """Every call the fake providers answer, which now cost something."""
    bills: list[Bill] = []

    def completes(client: type) -> None:
        complete = client.complete

        async def bills_complete(self: Any, system: str, user: str, *a: Any, **kw: Any) -> Any:
            r = await complete(self, system, user, *a, **kw)
            usd = costs.report_llm(self.model, r.tokens_in, r.tokens_out)
            # A call for several memories sends an object of their texts.
            several = json.loads(user).values() if user.startswith("{") else [user]
            bills.append(_bill(usd, [str(text) for text in several]))
            return r

        monkeypatch.setattr(client, "complete", bills_complete)

    def embeds(name: str, texts_of: Callable[[Any], list[str]]) -> None:
        embed = getattr(FakeNGramEmbedder, name)

        async def bills_embed(self: Any, sent: Any) -> Any:
            vectors = await embed(self, sent)
            tokens = sum(map(self.count_tokens, texts_of(sent)))
            costs.report_embed(self.model_name, tokens)
            usd = costs.embed_cost_usd(self.model_name, tokens)
            bills.append(_bill(usd, texts_of(sent)))
            return vectors

        monkeypatch.setattr(FakeNGramEmbedder, name, bills_embed)

    completes(FakeLLMClient)
    completes(Suggests)
    embeds("embed", lambda text: [text])
    embeds("embed_many", list)
    prices = {FakeLLMClient().model: (0.001, 0.001), get_embedder().model_name: (0.002, 0.0)}
    for model, price in prices.items():
        monkeypatch.setitem(costs.PRICE_PER_1K_TOKENS, model, price)
    # The keys a pass left for its next one are of another test's org.
    monkeypatch.setattr(entity_extractor, "_backlog_keys", deque())
    monkeypatch.setattr(entity_extractor, "_queued", None)
    return bills


@pytest.fixture
def suggests(desk: Desk, monkeypatch: pytest.MonkeyPatch) -> None:
    """The suggestion pass has a model, and reads the jobs of this test's org alone."""
    monkeypatch.setattr(settings, "memory_link_suggestions_enabled", True)
    monkeypatch.setattr(suggestions, "every_live_replica_at", lambda _migration: True)
    monkeypatch.setattr(suggestions, "_client", Suggests)
    for name in ("due_jobs", "stale_jobs"):
        read = getattr(suggestion_jobs, name)

        async def of_this_org(*, read: Any = read, **kw: Any) -> Any:
            return await read(**kw, ch=_OnlyOrg(get_client(), desk.org))

        monkeypatch.setattr(suggestion_jobs, name, of_this_org)


async def _run(*passes: Coroutine[Any, Any, Any]) -> None:
    """Each pass in turn, in a task of its own, as no request's."""
    set_current_auth(None)
    for one in passes:
        await asyncio.create_task(one)


async def _work_on_memories(org: str, ch_client: Any) -> None:
    """The passes over stored memories. A save stores its vector beside the memory, so the
    vectors go first, as if every save had lost its own: one batch of the worker embeds all."""
    of_org = "WHERE org = {org:String}"
    ch_client.command(f"DELETE FROM loom.memory_embeddings {of_org}", parameters={"org": org})
    ch = get_client()
    saved = await ch.query_all(f"SELECT * FROM loom.memory FINAL {of_org}", params={"org": org})
    await queue_written(saved, ch=ch)
    await _run(
        embedding.run_pass(embedding.EmbeddingWorkerConfig(org_filter=org)),
        link_suggestions.run_pass(),
        entity_extractor.run_pass(entity_extractor.EntityExtractorConfig(org_filter=org)),
    )


async def _worker_rows(desk: Desk) -> list[Row]:
    """The oldest first."""
    await desk.landed()
    found = await get_client().query_all(
        "SELECT operation, session_id, run_id, toFloat64(upstream_cost_usd) AS usd "
        "FROM loom.agent_events WHERE org = {org:String} AND kind = 'worker' ORDER BY ts",
        params={"org": desk.org},
    )
    return [Row(**row) for row in found]


def _usd(rows: list[Row]) -> float:
    return sum(row.usd for row in rows)


async def _session_s(desk: Desk) -> None:
    """What a coding client sends of one session: a run, two saves that name it, a search and a
    save over an MCP connection that only declares it, a capture, two tool calls and a turn."""
    await desk.team("run.begin", run_id="R", session_id=S, goal="raise the retry limit")
    for key, text in {"retries": "retries five times", "owner": "is owned by payments"}.items():
        fact = {"memory_key": f"ledger-{key}", "value": f"The ledger service {text}"}
        await desk.team("memory.set", session_id=S, memory_type="semantic", **fact)
    await desk.tool("loom_search", CONNECTION, S, namespace=TEAM, query="who owns ledger")
    fact = {"memory_key": "ledger-window", "value": "The ledger deploy window opens at noon"}
    await desk.mcp("memory.set", CONNECTION, S, memory_type="semantic", **fact)
    said = (
        "queue is drained at night",
        "safe is locked on Fridays",
        "alerts go to Priya",
        "cache is warmed at deploy",
        "database runs in Dublin",
        "release branch is cut on Monday",
    )
    turns = [
        {"role": ("user", "assistant")[n % 2], "content": f"Remember that the ledger {what}."}
        for n, what in enumerate(said)
    ]
    capture = {"messages": turns, "extra_tags": list(CAPTURE_TAGS), "defer": True}
    await desk.team("memory.set_from_messages", session_id=S, **capture)
    for tool in ("Bash", "Read"):
        call = {"tool_input": {"command": "cat ledger.log"}, "tool_output": "ledger is healthy"}
        await desk.team("observe.record", session_id=S, tool_name=tool, **call)
    await desk.team("observe.crystallize", session_id=S)
    turn = {"message_id": "m1", "model": "claude-opus-5-5", "input_tokens": 1000}
    turn |= {"output_tokens": 100, "turn_at": datetime.now(UTC).isoformat()}
    await desk.team("cost.record_turns", session_id=S, consumer="claude-code", turns=[turn])
    closed = {"status": "completed", "metadata": {"subagents": 0}}
    await desk.team("run.complete", run_id="R", session_id=S, **closed)


async def test_each_pass_books_its_spend_to_the_session_it_worked_for(
    desk: Desk, billed: list[Bill], suggests: None, ch_client: Any
) -> None:
    person = {"subject": ANA, "roles": ["writer"], "is_service_account": False}
    desk.ana = desk.mint(org=desk.org, namespaces=[TEAM, WEB], **person)

    await _session_s(desk)
    # In another namespace, so no prompt of the session's work shows a text of theirs.
    for session, word in WORDS.items():
        fact = {"memory_key": word, "value": f"The {word} report is sent on Sundays"}
        fact |= {"namespace": WEB, "agent": "dev", "memory_type": "semantic"}
        named = {"session_id": session} if session else {}
        await desk.post("memory.set", {**fact, **named})
    # Each save over HTTP answered before it embedded.
    saves = await _worker_rows(desk)
    assert {row.operation for row in saves} == {"worker.set_verdict"}
    saved = {session: _usd([r for r in saves if r.session_id == session]) for session in (S, T)}
    assert min(saved.values()) > 0
    billed.clear()  # what is left are the calls of the passes
    await _run(
        extraction_queue.run_pass(extraction_queue.ExtractionQueueConfig(org_filter=desk.org)),
        observe_extract.run_pass(observe_extract.ObserveExtractConfig(org_filter=desk.org)),
    )
    await _work_on_memories(desk.org, ch_client)

    rows = (await _worker_rows(desk))[len(saves) :]
    near = len(rows) * MICRO_USD
    total = _usd(rows)
    assert total == pytest.approx(sum(bill.usd for bill in billed), abs=near)
    by_pass = {
        row.operation: _usd([r for r in rows if r.operation == row.operation]) for row in rows
    }
    assert by_pass.keys() == {
        "worker.extraction_queue",
        "worker.observe_extract",
        "worker.embedding",
        "worker.link_suggestions",
        "worker.entity_extractor",
    }
    assert all(usd > 0 for usd in by_pass.values()), by_pass
    connection = [row for row in rows if row.run_id == desk.connection_run(CONNECTION)]
    mine = [row for row in rows if row.session_id == S or row in connection]
    named = [row for row in rows if row in mine or row.session_id not in ("", "-")]
    share = _usd(named) / (total - _owed(billed, ""))
    print(f"{share:.1%} of the background dollars are named")
    assert share >= 0.95
    assert _usd(mine) == pytest.approx(_owed(billed, S), abs=near)
    for operation in ("worker.embedding", "worker.entity_extractor"):
        assert _usd([row for row in connection if row.operation == operation]) > 0

    cost = (await desk.receipt())["cost"]
    lines = [cost[line]["usd"] for line in ("agent_model", "loom_requests", "loom_background")]
    assert cost["total"]["usd"] == pytest.approx(sum(lines), abs=MICRO_USD) and min(lines) > 0
    assert lines[2] == pytest.approx(saved[S] + _usd(mine), abs=MICRO_USD)
    assert cost["partial"] == []
    cost = (await desk.receipt(session_id=T))["cost"]
    assert (cost["total"], cost["partial"][0]) == (None, "no_agent_turns")
    assert cost["loom_background"]["usd"] == pytest.approx(saved[T] + _owed(billed, T), abs=near)


async def test_a_connection_two_sessions_shared_is_billed_to_neither(
    desk: Desk, billed: list[Bill], ch_client: Any
) -> None:
    for session in (S, T):
        await desk.tool("loom_search", CONNECTION, session, namespace=TEAM, query="who owns ledger")
    fact = {"memory_key": "ledger-window", "value": "The ledger deploy window opens at noon"}
    await desk.mcp("memory.set", CONNECTION, S, memory_type="semantic", **fact)
    await desk.landed()
    await _work_on_memories(desk.org, ch_client)

    rows = await _worker_rows(desk)
    assert {row.operation for row in rows} == {"worker.embedding", "worker.entity_extractor"}
    assert {row.run_id for row in rows} == {desk.connection_run(CONNECTION)} and _usd(rows) > 0
    for session in (S, T):
        cost = (await desk.receipt(session_id=session))["cost"]
        assert cost["loom_background"]["usd"] == 0
        assert "shared_connection" in cost["partial"]
