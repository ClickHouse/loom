"""bench/content_scale_agents.py with no server or provider: the agent runs are fakes, and the
search tool is served on a local port."""

from __future__ import annotations

import socket
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from bench import agent_command
from bench import content_scale_agents as agents
from bench import content_scale_gates as gates
from server.knowledge.api.models_knowledge import KnowledgeSearchInput
from server.observability import cost_accumulator
from server.settings import settings

MODEL = next(iter(cost_accumulator.PRICE_PER_1K_TOKENS))


def test_the_agents_verdict_passes_fails_and_stays_unresolved_under_the_tasks_asked() -> None:
    n = gates.ANSWER_QUERIES
    even = [(i % 3 == 0, i % 3 == 0) for i in range(n)]
    worse = [(i % 3 == 0 and i % 150 != 0, i % 3 == 0) for i in range(n)]
    lost = [(False, i % 2 == 0) if i < n // 5 else (True, True) for i in range(n)]

    passed = agents.agents_row(even, broken=2)
    assert (passed["verdict"], passed["tasks"], passed["broken"]) == ("pass", n, 2)
    assert passed["lower"] == 0.0 and passed["shard_success"] == passed["today_success"]
    assert passed["detail"].startswith(f"lower bound +0.00 points over {n} tasks")
    assert agents.agents_row(worse, broken=0)["verdict"] == "pass"  # two tasks lost
    failed = agents.agents_row(lost, broken=0)
    assert failed["verdict"] == "fail" and failed["lower"] < gates.ANSWER_MARGIN
    short = agents.agents_row(even[:-1], broken=0)
    assert short["verdict"] == "unresolved" and short["detail"].startswith("unresolved: ")
    for row, verdict in ((passed, "pass"), (failed, "fail"), (short, "fail")):
        results = {"answers": {gates.ANSWER_AGENTS: row}}
        checks = {c.name: c for c in gates.hosted_answers(results, gates.Model()).checks}
        assert checks["agents' tasks"].verdict == verdict


def _tasks(n: int) -> list[agents.Task]:
    return [agents.Task("arguana", f"q{i}", f"query {i}", frozenset({"d1"})) for i in range(n)]


def _runs(monkeypatch, breaks: set[tuple[str, str]]) -> list[tuple[str, str]]:
    """Agent runs that rely on the relevant document, but break for each (query, path) of
    `breaks`; each run as (query, path), in the order they ran."""
    ran: list[tuple[str, str]] = []

    async def agent_run(task, served, held, args) -> agent_command.CommandResult:
        ran.append((task.query_id, served.base_url))
        if (task.query_id, served.base_url) in breaks:
            return agent_command.CommandResult("agent_error", "agent", 0.1, detail="crashed")
        relied = [{"kind": "document", "namespace": "beir-arguana", "key": "beir:d1"}]
        usage = {"calls": 1, "input_tokens": 10, "output_tokens": 1}
        reply = {"relied_on": relied, "models": [MODEL], "usage": usage}
        return agent_command.CommandResult("reply", "agent", 0.1, reply=reply)

    monkeypatch.setattr(agents, "agent_run", agent_run)
    return ran


SERVED = {"shard": agents.Served("shard", "s"), "today": agents.Served("today", "t")}
ARGS: Any = SimpleNamespace(agent_concurrency=2)


async def test_a_task_broken_on_either_path_is_replaced_by_the_next_query(monkeypatch) -> None:
    ran = _runs(monkeypatch, {("q1", "today")})
    monkeypatch.setattr(agents, "BROKEN_MAX", 0.5)
    spent: list[float] = []

    row = await agents.paired_runs(_tasks(6), 3, SERVED, ARGS, spent.append)

    assert [t["query"] for t in row["per_task"]] == ["q0", "q1", "q2", "q3"]
    assert row["per_task"][1] == {"set": "arguana", "query": "q1", "shard": True, "today": None}
    assert (row["tasks"], row["broken"], row["unread_runs"]) == (3, 1, 1)
    assert sorted(ran) == sorted((f"q{i}", p) for i in range(4) for p in agents.PATHS)
    one = cost_accumulator.turn_cost_usd(MODEL, input_tokens=10, output_tokens=1)
    assert spent == pytest.approx([one] * 7)


async def test_an_agent_broken_past_the_share_is_not_topped_up(monkeypatch) -> None:
    _runs(monkeypatch, {(f"q{i}", "today") for i in range(6)})
    monkeypatch.setattr(agents, "BROKEN_MAX", 0.5)

    row = await agents.paired_runs(_tasks(6), 3, SERVED, ARGS, lambda usd: None)

    # Three broken in the first round are more than half of the three asked: no more run.
    assert [t["query"] for t in row["per_task"]] == ["q0", "q1", "q2"]
    assert (row["tasks"], row["broken"], row["verdict"]) == (0, 3, "unresolved")


async def test_the_tasks_stop_when_the_queries_run_out(monkeypatch) -> None:
    _runs(monkeypatch, {("q0", "shard")})
    monkeypatch.setattr(agents, "BROKEN_MAX", 1.0)

    row = await agents.paired_runs(_tasks(2), 2, SERVED, ARGS, lambda usd: None)

    assert (row["tasks"], row["broken"], len(row["per_task"])) == (1, 1, 2)


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


async def test_the_tool_reads_a_call_as_knowledge_search_and_refuses_a_bad_one() -> None:
    asked: list[tuple[str, str, int]] = []

    async def search(namespace: str, query: str, top_k: int) -> list[dict[str, Any]]:
        if namespace != "beir-arguana":
            raise KeyError(namespace)
        asked.append((namespace, query, top_k))
        return [{"source_uri": "beir:d1", "content": query}]

    app = agents.tool_app(search, "right")
    async with agents.serving(app) as url, httpx.AsyncClient(base_url=url) as client:

        async def post(body: Any, token: str = "right") -> httpx.Response:
            return await client.post("/v1/knowledge.search", json=body, headers=_bearer(token))

        body = {"org": "bench", "namespace": "beir-arguana", "query": "text"}
        ok = await post(body)
        # As the op reads a call's body: the numbers a tool call often sends as text or
        # floats are read as the integers they name.
        most = settings.search_top_k_max
        read = [await post({**body, "top_k": k}) for k in (most, "10", True, 2.0)]
        wrong = await post(body, "wrong")
        other = await post({**body, "namespace": "beir-fiqa"})
        refused = [
            await post(b)
            for b in (
                [body],
                {k: v for k, v in body.items() if k != "org"},
                {**body, "query": " "},
                *({**body, "top_k": k} for k in (0, most + 1, 2.5, "ten")),
            )
        ]
        broken = await client.post("/v1/knowledge.search", content=b"{", headers=_bearer("right"))
    assert ok.json() == {"results": [{"source_uri": "beir:d1", "content": "text"}]}
    assert [r.status_code for r in read] == [200] * 4
    # The op's default page when the agent sends none, else the one it sends.
    default = KnowledgeSearchInput.model_fields["top_k"].default
    assert [k for *_, k in asked] == [default, most, 10, 1, 2]
    assert (wrong.status_code, other.status_code) == (401, 404)
    assert [r.status_code for r in [*refused, broken]] == [422] * 8
    assert refused[1].json()["detail"]["errors"][0]["loc"] == ["org"]
    assert "at most" in refused[4].json()["detail"]["message"]
    assert app.state.searches == 5


async def test_the_relay_answers_as_today_and_counts_the_calls_left_unanswered() -> None:
    async def today(request: Request) -> JSONResponse:
        if request.headers.get("authorization") != "Bearer t":
            return JSONResponse({"detail": "unauthenticated"}, status_code=401)
        status = {"ok": 200, "bad": 422, "busy": 429, "crash": 500}[(await request.json())["q"]]
        return JSONResponse({"results": [], "status": status}, status_code=status)

    todays = Starlette(routes=[Route("/v1/knowledge.search", today, methods=["POST"])])
    with socket.create_server(("127.0.0.1", 0)) as gone:
        nowhere = f"http://127.0.0.1:{gone.getsockname()[1]}"  # closed: nothing listens there

    async with agents.serving(todays) as url, httpx.AsyncClient(base_url=url) as up:
        relay = agents.relay_app(up)
        async with agents.serving(relay) as relayed, httpx.AsyncClient(base_url=relayed) as c:
            got = {
                q: await c.post("/v1/knowledge.search", json={"q": q}, headers=_bearer("t"))
                for q in ("ok", "bad", "busy", "crash")
            }
            wrong = await c.post("/v1/knowledge.search", json={"q": "ok"}, headers=_bearer("x"))
    assert [r.status_code for r in got.values()] == [200, 422, 429, 500]
    assert got["ok"].json() == {"results": [], "status": 200}  # today's reply, as it came
    assert wrong.status_code == 401
    assert (relay.state.calls, relay.state.failed) == (5, 2)

    async with httpx.AsyncClient(base_url=nowhere) as down:
        relay = agents.relay_app(down)
        async with agents.serving(relay) as relayed, httpx.AsyncClient(base_url=relayed) as c:
            lost = await c.post("/v1/knowledge.search", json={"q": "ok"}, headers=_bearer("t"))
    assert lost.status_code == 502
    assert lost.json()["detail"]["message"].startswith("today's knowledge.search: ")
    assert (relay.state.calls, relay.state.failed) == (1, 1)


async def test_todays_search_is_probed_in_each_namespace_and_refused_without_a_page() -> None:
    pages = {"beir-arguana": [{"source_uri": "beir:d1"}], "beir-scidocs": []}
    asked: list[tuple[str, str, int]] = []

    async def search(namespace: str, query: str, top_k: int) -> list[dict[str, Any]]:
        asked.append((namespace, query, top_k))
        return pages[namespace]

    async with agents.serving(agents.tool_app(search, "agent-token")) as url:
        today = agents.Served(url, "agent-token")
        await agents.today_probe(today, "bench", {"beir-arguana": "a query"})
        assert asked == [("beir-arguana", "a query", agents.PAGE)]
        with pytest.raises(SystemExit, match="found nothing in beir-scidocs"):
            await agents.today_probe(today, "bench", {"beir-arguana": "a", "beir-scidocs": "b"})
        with pytest.raises(SystemExit, match="401"):
            await agents.today_probe(agents.Served(url, "another"), "bench", {"beir-arguana": "a"})
        with pytest.raises(SystemExit, match="in beir-fiqa: .*404"):
            await agents.today_probe(today, "bench", {"beir-fiqa": "a"})


def test_a_reply_is_priced_from_its_usage_and_refused_where_no_price_holds() -> None:
    one = cost_accumulator.turn_cost_usd(MODEL, input_tokens=10, output_tokens=5)
    usage = {"calls": 1, "input_tokens": 10, "output_tokens": 5}
    assert agents.reply_usd({"models": [MODEL], "usage": usage}) == one
    by_model = {**usage, "by_model": {MODEL: {"input_tokens": 10, "output_tokens": 5}}}
    assert agents.reply_usd({"models": [MODEL, "other"], "usage": by_model}) == one
    assert (
        agents.reply_usd({"models": [], "usage": {**usage, "input_tokens": 0, "output_tokens": 0}})
        == 0
    )
    with pytest.raises(agents.Unpriced, match="no usage by model"):
        agents.reply_usd({"models": [MODEL, "other"], "usage": usage})
    with pytest.raises(agents.Unpriced, match="no price"):
        agents.reply_usd({"models": ["a-model-of-no-price"], "usage": usage})


@pytest.mark.parametrize(
    ("by_model", "kind"),
    [
        ({}, "input_tokens"),
        ({MODEL: {"input_tokens": 9, "output_tokens": 5}}, "input_tokens"),
        ({MODEL: {"input_tokens": 10, "output_tokens": 4}}, "output_tokens"),
    ],
)
def test_a_usage_by_model_short_of_the_totals_is_refused(by_model, kind) -> None:
    usage = {"calls": 1, "input_tokens": 10, "output_tokens": 5, "by_model": by_model}
    with pytest.raises(agents.Unpriced, match=f"holds fewer {kind} than its "):
        agents.reply_usd({"models": [MODEL], "usage": usage})
