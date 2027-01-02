"""bench/content_scale_agents.py with no server or provider: the agent runs are fakes, and the
search tool is served on a local port."""

from __future__ import annotations

import asyncio
import json
import re
import shlex
import socket
import sys
from collections.abc import Sequence
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.middleware.gzip import GZipMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from bench import agent_command
from bench import content_scale_agents as agents
from bench import content_scale_gates as gates
from server.core.read_envelope import LegCoverage, VectorLeg
from server.knowledge.api.models_knowledge import KnowledgeSearchInput
from server.observability import cost_accumulator
from server.settings import settings

MODEL = next(iter(cost_accumulator.PRICE_PER_1K_TOKENS))
ROOT = Path(__file__).resolve().parents[2]


def test_the_agents_verdict_passes_fails_and_stays_unresolved_under_the_tasks_asked() -> None:
    n = gates.ANSWER_QUERIES
    even = [(i % 3 == 0, i % 3 == 0) for i in range(n)]
    worse = [(i % 3 == 0 and i % 150 != 0, i % 3 == 0) for i in range(n)]
    lost = [(False, i % 2 == 0) if i < n // 5 else (True, True) for i in range(n)]

    passed = agents.agents_row(even, broken=2, asked=n)
    assert (passed["verdict"], passed["tasks"], passed["broken"]) == ("pass", n, 2)
    assert passed["lower"] == 0.0 and passed["shard_success"] == passed["today_success"]
    assert passed["detail"].startswith(f"lower bound +0.00 points over {n} tasks")
    assert agents.agents_row(worse, broken=0, asked=n)["verdict"] == "pass"  # two tasks lost
    failed = agents.agents_row(lost, broken=0, asked=n)
    assert failed["verdict"] == "fail" and failed["lower"] < gates.ANSWER_MARGIN
    short = agents.agents_row(even[:-1], broken=0, asked=n)
    assert short["verdict"] == "unresolved" and short["detail"].startswith("unresolved: ")
    # Enough tasks paired, but more broken ones than the share of those asked allows.
    most = int(agents.BROKEN_MAX * 2 * n)
    assert agents.agents_row(even, broken=most, asked=2 * n)["verdict"] == "pass"
    shaky = agents.agents_row(even, broken=most + 1, asked=2 * n)
    assert shaky["verdict"] == "unresolved" and shaky["detail"].startswith("unresolved: ")
    assert shaky["detail"].endswith(
        f"{most + 1} left out as broken runs, more than 10% of the {2 * n} asked"
    )
    for row, verdict in ((passed, "pass"), (failed, "fail"), (short, "fail"), (shaky, "fail")):
        results = {"answers": {gates.ANSWER_AGENTS: row}}
        checks = {c.name: c for c in gates.hosted_answers(results, gates.Model()).checks}
        assert checks["agents' tasks"].verdict == verdict


def _tasks(n: int) -> list[agents.Task]:
    return [agents.Task("arguana", f"q{i}", f"query {i}", frozenset({"d1"})) for i in range(n)]


USED = {"calls": 1, "input_tokens": 10, "output_tokens": 1}


def _keep(usage_file: str, text: str) -> None:
    """`text` written to a usage file whole, as the contract asks."""
    part = Path(f"{usage_file}.part")
    part.write_text(text)
    part.replace(usage_file)


def _used(usage_file: str, calls: int = 1) -> None:
    """A usage file after `calls` model calls."""
    usage = {k: calls * v for k, v in USED.items()}
    _keep(usage_file, json.dumps({"models": [MODEL], "usage": usage}))


def _runs(
    monkeypatch, breaks: set[tuple[str, str]], outcome: str = "agent_error"
) -> list[tuple[str, str]]:
    """Agent runs that make one model call and rely on the relevant document, but end
    with `outcome` and no reply for each (query, path) of `breaks`, their call in their
    usage file; each run as (query, path), in the order they ran."""
    ran: list[tuple[str, str]] = []

    async def agent_run(task, served, held, args, usage_file) -> agent_command.CommandResult:
        path, prefix = served.base_url.rsplit("/", 1)
        assert prefix == task.query_id.removeprefix("q")  # the task's index in the tasks
        ran.append((task.query_id, path))
        _used(usage_file)
        if (task.query_id, path) in breaks:
            return agent_command.CommandResult(outcome, "agent", 0.1, detail="ended")
        relied = [{"kind": "document", "namespace": "beir-arguana", "key": "beir:d1"}]
        reply = {"relied_on": relied, "models": [MODEL], "usage": USED}
        return agent_command.CommandResult("reply", "agent", 0.1, reply=reply)

    monkeypatch.setattr(agents, "agent_run", agent_run)
    return ran


SERVED = {"shard": agents.Served("shard", "s"), "today": agents.Served("today", "t")}
ARGS: Any = SimpleNamespace(agent_concurrency=2)


async def test_a_task_broken_on_either_path_is_replaced_by_the_next_query(monkeypatch) -> None:
    ran = _runs(monkeypatch, {("q1", "today")})
    monkeypatch.setattr(agents, "BROKEN_MAX", 0.5)
    spent: list[float] = []

    row = await agents.paired_runs(_tasks(6), 3, SERVED, ARGS, spent.append, _unrecorded)

    assert [t["query"] for t in row["per_task"]] == ["q0", "q1", "q2", "q3"]
    assert row["per_task"][1] == {"set": "arguana", "query": "q1", "shard": True, "today": None}
    counts = [row[k] for k in ("tasks", "broken", "unreplied_runs", "unanswered_runs")]
    assert counts == [3, 1, 1, 0]
    assert sorted(ran) == sorted((f"q{i}", p) for i in range(4) for p in agents.PATHS)
    # The broken run's model call is priced from its usage file.
    one = cost_accumulator.turn_cost_usd(MODEL, input_tokens=10, output_tokens=1)
    assert spent == pytest.approx([one] * 8)


@pytest.mark.parametrize("outcome", ["agent_error", "over_budget"])
async def test_a_run_that_ends_with_no_reply_is_priced_from_its_usage_file(
    outcome, monkeypatch
) -> None:
    _runs(monkeypatch, {("q0", "shard")}, outcome)
    spent: list[float] = []

    row = await agents.paired_runs(_tasks(1), 1, SERVED, ARGS, spent.append, _unrecorded)

    assert row["unreplied_runs"] == 1
    one = cost_accumulator.turn_cost_usd(MODEL, input_tokens=10, output_tokens=1)
    assert spent == pytest.approx([one, one])


async def test_a_replys_usage_is_the_one_of_record_over_its_usage_file(monkeypatch) -> None:
    async def agent_run(task, served, held, args, usage_file) -> agent_command.CommandResult:
        # The file holds a model call more than the reply says the run made.
        _used(usage_file, calls=2)
        reply = {"relied_on": [], "models": [MODEL], "usage": USED}
        return agent_command.CommandResult("reply", "agent", 0.1, reply=reply)

    monkeypatch.setattr(agents, "agent_run", agent_run)
    spent: list[float] = []

    await agents.paired_runs(_tasks(1), 1, SERVED, ARGS, spent.append, _unrecorded)

    one = cost_accumulator.turn_cost_usd(MODEL, input_tokens=10, output_tokens=1)
    assert spent == pytest.approx([one, one])


async def test_the_shipped_agent_refused_its_search_is_a_broken_run_that_spent_nothing(
    monkeypatch,
) -> None:
    monkeypatch.setenv("PYTHONPATH", str(ROOT))
    args: Any = SimpleNamespace(
        agent_concurrency=1,
        agent_command=shlex.join([sys.executable, "-m", "bench.knowledge_outcomes_agent"]),
        agent_seconds=60.0,
        agent_calls=4,
        org="example-org",
        run="r1",
    )
    refusing = agents.Served(agent_command.UNREACHABLE_BASE_URL, "agent-token")
    spent: list[float] = []

    row = await agents.paired_runs(
        _tasks(1), 1, {"shard": refusing, "today": refusing}, args, spent.append, _unrecorded
    )

    # It wrote its usage file before its search, with no model in it.
    assert (row["broken"], row["unreplied_runs"]) == (1, 2)
    assert spent == [0.0, 0.0]


@pytest.mark.parametrize(
    ("kept", "why"),
    [(None, " and no usage file"), ("[]", r": usage file \S+: not a JSON object: it holds '\[\]'")],
    ids=["none", "not-the-contract"],
)
async def test_a_run_with_no_reply_and_no_usage_file_stops_the_tasks(
    kept, why, monkeypatch
) -> None:
    async def agent_run(task, served, held, args, usage_file) -> agent_command.CommandResult:
        if served.base_url.startswith("today"):
            if kept is not None:
                _keep(usage_file, kept)
            return agent_command.CommandResult("agent_error", "agent", 0.1, detail="crashed")
        _used(usage_file)
        reply = {"relied_on": [], "models": [MODEL], "usage": USED}
        return agent_command.CommandResult("reply", "agent", 0.1, reply=reply)

    monkeypatch.setattr(agents, "agent_run", agent_run)
    spent: list[float] = []

    # The stop says why the run ended with no reply: the command's detail.
    run = re.escape("task arguana/q0's run on the today path ended with no reply (crashed)")
    with pytest.raises(agents.Unread, match=f"^{run}{why}: its spend cannot be counted$"):
        await agents.paired_runs(_tasks(1), 1, SERVED, ARGS, spent.append, _unrecorded)
    assert len(spent) == 1  # the shard run's reply


@pytest.mark.parametrize("replied", [False, True], ids=["no-reply", "replied"])
async def test_a_run_whose_usage_prices_nothing_names_its_task_file_and_reason(
    replied, monkeypatch
) -> None:
    unpriced = {"models": ["no-such-model"], "usage": USED}
    kept: list[str] = []

    async def agent_run(task, served, held, args, usage_file) -> agent_command.CommandResult:
        if served.base_url.startswith("shard"):
            _used(usage_file)
            reply = {"relied_on": [], "models": [MODEL], "usage": USED}
            return agent_command.CommandResult("reply", "agent", 0.1, reply=reply)
        _keep(usage_file, json.dumps(unpriced))
        kept.append(usage_file)
        if replied:
            reply = {"relied_on": [], **unpriced}
            return agent_command.CommandResult("reply", "agent", 0.1, reply=reply)
        return agent_command.CommandResult("agent_error", "agent", 0.1, detail="exit status 1")

    monkeypatch.setattr(agents, "agent_run", agent_run)
    spent: list[float] = []

    with pytest.raises(agents.Unpriced) as raised:
        await agents.paired_runs(_tasks(1), 1, SERVED, ARGS, spent.append, _unrecorded)

    run = "task arguana/q0's run on the today path"
    why = "no price for the agent's models ['no-such-model']: its spend cannot be counted"
    if replied:
        assert str(raised.value) == f"{run} replied: {why}"
    else:
        ended = f"{run} ended with no reply (exit status 1)"
        assert str(raised.value) == f"{ended}: usage file {kept[0]}: {why}"
    assert len(spent) == 1  # the shard run's reply


async def test_the_runs_a_stop_cancels_hand_the_dollars_of_their_usage_files_to_record(
    monkeypatch, capsys
) -> None:
    in_flight: list[str] = []
    all_in_flight = asyncio.Event()

    async def agent_run(task, served, held, args, usage_file) -> agent_command.CommandResult:
        if task.query_id != "q0":
            # q1 and q2 are in their third model call when they are cancelled, q3 in its
            # first, before it wrote its usage file.
            if task.query_id != "q3":
                _used(usage_file, calls=2)
            in_flight.append(task.query_id)
            if len(in_flight) == 3:
                all_in_flight.set()
            await asyncio.sleep(600)
        await all_in_flight.wait()
        reply = {"relied_on": [], "models": [MODEL], "usage": USED}
        return agent_command.CommandResult("reply", "agent", 0.1, reply=reply)

    class Stop(Exception):
        pass

    def spent(usd: float) -> None:
        raise Stop

    monkeypatch.setattr(agents, "agent_run", agent_run)
    recorded: list[float] = []
    four_at_once: Any = SimpleNamespace(agent_concurrency=4)

    with pytest.raises(Stop):
        await agents.paired_runs(_tasks(4), 4, SERVED, four_at_once, spent, recorded.append)

    two = cost_accumulator.turn_cost_usd(MODEL, input_tokens=20, output_tokens=2)
    assert recorded == pytest.approx([two, two])
    err = capsys.readouterr().err
    run = "task arguana/q3's run on the shard path"
    assert f"{run} ended with no reply (cancelled in flight) and no usage file" in err


def _unrecorded(usd: float) -> None:
    raise AssertionError("no run was cancelled")


async def test_an_agent_broken_past_the_share_starts_no_other_task(monkeypatch) -> None:
    _runs(monkeypatch, {(f"q{i}", "today") for i in range(6)})
    monkeypatch.setattr(agents, "BROKEN_MAX", 0.5)
    one_at_a_time: Any = SimpleNamespace(agent_concurrency=1)

    row = await agents.paired_runs(
        _tasks(6), 3, SERVED, one_at_a_time, lambda usd: None, _unrecorded
    )

    # Two broken are more than half of the three asked: q2 does not start, in the first
    # round or after it.
    assert [t["query"] for t in row["per_task"]] == ["q0", "q1"]
    assert (row["tasks"], row["broken"], row["verdict"]) == (0, 2, "unresolved")


async def test_the_verdict_is_unresolved_past_the_share_whatever_the_tasks_asked(
    monkeypatch,
) -> None:
    _runs(monkeypatch, {("q3", "today"), ("q4", "shard")})
    monkeypatch.setattr(agents, "ANSWER_QUERIES", 3)
    monkeypatch.setattr(agents, "BROKEN_MAX", 0.1)
    one_at_a_time: Any = SimpleNamespace(agent_concurrency=1)

    row = await agents.paired_runs(
        _tasks(12), 10, SERVED, one_at_a_time, lambda usd: None, _unrecorded
    )

    # Three tasks paired, the least a verdict needs, but two broken are more than a tenth of
    # the ten asked: q5 does not start, and the pairs decide nothing.
    assert [t["query"] for t in row["per_task"]] == ["q0", "q1", "q2", "q3", "q4"]
    assert (row["tasks"], row["broken"], row["verdict"]) == (3, 2, "unresolved")


async def test_the_tasks_stop_when_the_queries_run_out(monkeypatch) -> None:
    _runs(monkeypatch, {("q0", "shard")})
    monkeypatch.setattr(agents, "BROKEN_MAX", 1.0)

    row = await agents.paired_runs(_tasks(2), 2, SERVED, ARGS, lambda usd: None, _unrecorded)

    assert (row["tasks"], row["broken"], len(row["per_task"])) == (1, 1, 2)


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


async def test_the_tool_reads_a_call_as_todays_transport_and_refuses_a_bad_one() -> None:
    asked: list[tuple[list[str], str, int]] = []

    async def search(namespaces: Sequence[str], query: str, top_k: int) -> list[dict[str, Any]]:
        asked.append((list(namespaces), query, top_k))
        return [{"source_uri": "beir:d1", "content": query}]

    app = agents.tool_app(search, "right", "bench", ["beir-arguana"])
    async with agents.serving(app) as url, httpx.AsyncClient(base_url=f"{url}/7") as client:

        async def post(body: Any, token: str = "right") -> httpx.Response:
            return await client.post("/v1/knowledge.search", json=body, headers=_bearer(token))

        body = {"org": "bench", "namespace": "beir-arguana", "query": "text"}
        ok = await post(body)
        # As the op reads a call's body: the numbers a tool call often sends as text or
        # floats are read as the integers they name.
        most = settings.search_top_k_max
        read = [await post({**body, "top_k": k}) for k in (most, "10", True, 2.0)]
        # As today's transport fills and strips them for a token of the run's org: an org
        # left out or "-" is the run's, and a padded org or namespace is stripped.
        filled = [
            await post(b)
            for b in (
                {k: v for k, v in body.items() if k != "org"},
                {**body, "org": "-"},
                {**body, "org": " bench ", "namespace": " beir-arguana "},
            )
        ]
        # The op searches a blank query: it checks only the query's length.
        blank = await post({**body, "query": "   "})
        wrong = await post(body, "wrong")
        # Today's gate refuses a namespace the token does not read before the op checks the
        # page, and the op checks the page before a named list.
        other = await post({**body, "namespace": "beir-fiqa", "top_k": most + 1})
        named = await post({**body, "namespaces": ["beir-fiqa"], "top_k": most + 1})
        elsewhere = await post({**body, "org": "another"})
        refused = [
            await post(b)
            for b in (
                [body],
                {**body, "org": None},
                {**body, "namespace": "-"},
                *({**body, "top_k": k} for k in (0, most + 1, 2.5, "ten")),
            )
        ]
        broken = await client.post("/v1/knowledge.search", content=b"{", headers=_bearer("right"))
        unprefixed = await client.post(f"{url}/v1/knowledge.search", json=body)
    assert ok.json() == {"results": [{"source_uri": "beir:d1", "content": "text"}]}
    assert [r.status_code for r in [*read, *filled, blank]] == [200] * 8
    # The op's default page when the agent sends none, else the one it sends.
    default = KnowledgeSearchInput.model_fields["top_k"].default
    assert [k for *_, k in asked] == [default, most, 10, 1, 2, default, default, default, default]
    assert asked[-1][1] == "   "
    assert (wrong.status_code, unprefixed.status_code) == (401, 404)
    assert [(r.status_code, r.json()["detail"]["code"]) for r in (other, elsewhere, named)] == [
        (403, "AUTH_INSUFFICIENT"),
        (403, "AUTH_INSUFFICIENT"),
        (422, "VALIDATION_FAILED"),
    ]
    assert "beir-fiqa" in other.json()["detail"]["message"]
    assert [r.status_code for r in refused] == [422] * 7
    assert {r.json()["detail"]["code"] for r in refused} == {"VALIDATION_FAILED"}
    assert refused[1].json()["detail"]["errors"][0]["loc"] == ["org"]
    assert refused[2].json()["detail"]["errors"][0]["loc"] == ["namespace"]
    assert "at most" in refused[4].json()["detail"]["message"]
    # Today's transport answers a body that is not JSON before the op reads it.
    assert broken.status_code == 400
    assert broken.json() == {
        "detail": {"code": "VALIDATION_FAILED", "message": "Body is not valid JSON"}
    }
    assert app.state.searches == 9


async def test_the_tool_searches_the_namespaces_the_calls_scope_reaches_as_the_op_does() -> None:
    asked: list[list[str]] = []

    async def search(namespaces: Sequence[str], query: str, top_k: int) -> list[dict[str, Any]]:
        asked.append(list(namespaces))
        return []

    # The set namespaces the agent's token reads on today's server.
    app = agents.tool_app(search, "right", "bench", ["beir-arguana", "beir-scidocs"])
    async with agents.serving(app) as url, httpx.AsyncClient(base_url=f"{url}/3") as client:

        async def post(**fields: Any) -> httpx.Response:
            body = {"org": "bench", "namespace": "beir-arguana", "query": "text", **fields}
            return await client.post("/v1/knowledge.search", json=body, headers=_bearer("right"))

        got = [
            await post(namespace_scope="this"),
            await post(),  # all_mine, the op's default
            await post(namespace="beir-scidocs", namespace_scope="all_mine"),
            # A named list reads the addressed namespace and those it names, whatever the
            # scope says.
            await post(namespace_scope="this", namespaces=["beir-scidocs"]),
            await post(namespaces=["beir-arguana"]),
        ]
        outside = await post(namespaces=["beir-scidocs", "beir-fiqa"])
    assert [r.status_code for r in got] == [200] * 5
    assert asked == [
        ["beir-arguana"],
        ["beir-arguana", "beir-scidocs"],
        ["beir-scidocs", "beir-arguana"],
        ["beir-arguana", "beir-scidocs"],
        ["beir-arguana"],
    ]
    # A name the token does not read is refused as today's transport refuses it.
    assert outside.status_code == 403
    assert outside.json()["detail"]["code"] == "AUTH_INSUFFICIENT"
    assert "beir-fiqa" in outside.json()["detail"]["message"]
    assert app.state.searches == 5


def _today() -> Starlette:
    """Today's server as the relay reaches it: it answers the status each body's `q` names,
    for the run token "t", with the run id the call carried and a Retry-After, gzipped; a
    `q` of "slow" is answered after half a second."""

    async def today(request: Request) -> JSONResponse:
        if request.headers.get("authorization") != "Bearer t":
            return JSONResponse({"detail": "unauthenticated"}, status_code=401)
        q = (await request.json())["q"]
        if q == "slow":
            await asyncio.sleep(0.5)
        status = {
            "ok": 200,
            "slow": 200,
            "bad": 422,
            "denied": 403,
            "gone": 404,
            "busy": 429,
            "crash": 500,
            "down": 503,
        }[q]
        headers = {"X-Run-Seen": request.headers.get("x-loom-run-id", ""), "Retry-After": "2"}
        return JSONResponse({"results": [], "q": q}, status_code=status, headers=headers)

    route = Route("/v1/knowledge.search", today, methods=["POST"])
    return Starlette(routes=[route], middleware=[Middleware(GZipMiddleware, minimum_size=1)])


async def test_the_relay_answers_as_today_and_notes_the_runs_it_left_unanswered() -> None:
    with socket.create_server(("127.0.0.1", 0)) as gone:
        nowhere = f"http://127.0.0.1:{gone.getsockname()[1]}"  # closed: nothing listens there

    sent = {"X-Loom-Run-Id": "r1", **_bearer("t")}
    async with agents.serving(_today()) as url, httpx.AsyncClient(base_url=url) as up:
        relay = agents.relay_app(up)
        async with agents.serving(relay) as relayed, httpx.AsyncClient(base_url=relayed) as c:
            got = {
                q: await c.post(f"/{run}/v1/knowledge.search", json={"q": q}, headers=sent)
                for run, q in enumerate(("ok", "bad", "busy", "crash"))
            }
            expired = await c.post("/4/v1/knowledge.search", json={"q": "ok"}, headers=_bearer("x"))
            refused = [
                await c.post(f"/{run}/v1/knowledge.search", json={"q": q}, headers=sent)
                for run, q in ((5, "denied"), (6, "gone"))
            ]
    assert [r.status_code for r in got.values()] == [200, 422, 429, 500]
    # Today's reply as it came, with its headers and the call's: the run id it carried, and
    # the Retry-After of a 429. The body arrives decoded, so its encoding is not handed on.
    assert got["ok"].json() == {"results": [], "q": "ok"}
    assert got["ok"].headers["x-run-seen"] == "r1"
    assert got["busy"].headers["retry-after"] == "2"
    assert "content-encoding" not in got["ok"].headers
    assert expired.status_code == 401
    # A 429, a server error and a 401 to the run's token leave the run unanswered. A 403 or
    # a 404 is the op refusing the call, in a scope the probe checked before the tasks.
    assert [r.status_code for r in refused] == [403, 404]
    assert relay.state.unanswered == agents.Unanswered({2, 3, 4})

    async with httpx.AsyncClient(base_url=nowhere) as down:
        relay = agents.relay_app(down)
        async with agents.serving(relay) as relayed, httpx.AsyncClient(base_url=relayed) as c:
            lost = await c.post("/5/v1/knowledge.search", json={"q": "ok"}, headers=sent)
    assert lost.status_code == 502
    assert lost.json()["detail"]["message"].startswith("today's knowledge.search: ")
    assert relay.state.unanswered == agents.Unanswered({5})


async def test_a_run_todays_server_left_unanswered_is_broken_and_its_task_replaced(
    monkeypatch,
) -> None:
    async def agent_run(task, served, held, args, usage_file) -> agent_command.CommandResult:
        relied = [{"kind": "document", "namespace": "beir-arguana", "key": "beir:d1"}]
        if served.token == "t":
            # Today's search, through the relay, fails for q1 and q2, and the agent still
            # replies, relying on nothing.
            q = "down" if task.query_id in ("q1", "q2") else "ok"
            async with httpx.AsyncClient(base_url=served.base_url) as client:
                sent = _bearer(served.token)
                got = await client.post("/v1/knowledge.search", json={"q": q}, headers=sent)
            relied = relied if got.status_code == 200 else []
        usage = {"calls": 1, "input_tokens": 0, "output_tokens": 0}
        reply = {"relied_on": relied, "models": [], "usage": usage}
        return agent_command.CommandResult("reply", "agent", 0.1, reply=reply)

    monkeypatch.setattr(agents, "agent_run", agent_run)
    monkeypatch.setattr(agents, "BROKEN_MAX", 0.5)
    async with agents.serving(_today()) as url, httpx.AsyncClient(base_url=url) as up:
        relay = agents.relay_app(up)
        async with agents.serving(relay) as relayed:
            today = agents.Served(relayed, "t", relay.state.unanswered)
            served = {"shard": agents.Served("shard", "s"), "today": today}
            row = await agents.paired_runs(
                _tasks(6), 4, served, ARGS, lambda usd: None, _unrecorded
            )

    assert relay.state.unanswered == agents.Unanswered({1, 2})
    assert [t["today"] for t in row["per_task"]] == [True, None, None, True, True, True]
    counts = [row[k] for k in ("tasks", "broken", "unreplied_runs", "unanswered_runs")]
    assert counts == [4, 2, 0, 2]


async def test_a_run_that_ends_before_today_answers_its_call_is_broken(monkeypatch) -> None:
    async def agent_run(task, served, held, args, usage_file) -> agent_command.CommandResult:
        relied = [{"kind": "document", "namespace": "beir-arguana", "key": "beir:d1"}]
        if served.token == "t":
            # Today's server is slow for q1, and the agent's own client gives up first: it
            # replies relying on nothing while the relayed call is still open.
            q, gives_up = ("slow", 0.1) if task.query_id == "q1" else ("ok", 5.0)
            async with httpx.AsyncClient(base_url=served.base_url, timeout=gives_up) as client:
                sent = _bearer(served.token)
                try:
                    await client.post("/v1/knowledge.search", json={"q": q}, headers=sent)
                except httpx.TimeoutException:
                    relied = []
        usage = {"calls": 1, "input_tokens": 0, "output_tokens": 0}
        reply = {"relied_on": relied, "models": [], "usage": usage}
        return agent_command.CommandResult("reply", "agent", 0.1, reply=reply)

    monkeypatch.setattr(agents, "agent_run", agent_run)
    monkeypatch.setattr(agents, "BROKEN_MAX", 0.5)
    async with agents.serving(_today()) as url, httpx.AsyncClient(base_url=url) as up:
        relay = agents.relay_app(up)
        async with agents.serving(relay) as relayed:
            today = agents.Served(relayed, "t", relay.state.unanswered)
            served = {"shard": agents.Served("shard", "s"), "today": today}
            row = await agents.paired_runs(
                _tasks(4), 3, served, ARGS, lambda usd: None, _unrecorded
            )

    assert [t["today"] for t in row["per_task"]] == [True, None, True, True]
    counts = [row[k] for k in ("tasks", "broken", "unreplied_runs", "unanswered_runs")]
    assert counts == [3, 1, 0, 1]
    # Today's server answered the call later, with a 200: the run broke while it was open.
    assert relay.state.unanswered == agents.Unanswered()


def _today_server(
    search: agents.Search,
    reads: list[str],
    *,
    claimed: list[str] | None = None,
    reads_org: bool = False,
    subject: str = "bench-agent",
    fanned: list[str] | None = None,
) -> Starlette:
    """Today's server for the token "agent-token" of `subject` in org "bench", reached under
    run 0's prefix: its knowledge.search a tool over `search`, and its `/v1/whoami` and
    `namespace.list_accessible` answering that the token claims `claimed` (`reads` by
    default), reads `reads`, and the org when `reads_org`. Each answer it gives about the
    token is counted in `state.introspected`, and each search's body is kept in
    `state.bodies`. A search with the full coverage view answers, in its knowledge leg, the
    namespaces its vector search ranked: `fanned` (`reads` by default), which an all_mine
    search's fan-out keeps, and no vector list when it is empty."""
    claimed = reads if claimed is None else claimed
    fanned = reads if fanned is None else fanned
    app = agents.tool_app(search, "agent-token", "bench", reads)
    [tool] = app.routes
    app.state.introspected = 0
    app.state.bodies = []

    async def knowledge_search(request: Request) -> Response:
        reply = await tool.endpoint(request)
        body = await request.json()
        app.state.bodies.append(body)
        if reply.status_code != 200 or body.get("coverage") != "full":
            return reply
        vector = [VectorLeg(namespace=ns, method="brute_force") for ns in fanned]
        leg = LegCoverage(leg="knowledge", state="searched", vector=vector or None)
        coverage = {"legs": [leg.model_dump(mode="json")]}
        return JSONResponse({**json.loads(reply.body), "coverage": coverage})

    async def whoami(request: Request) -> JSONResponse:
        app.state.introspected += 1
        if request.headers.get("authorization") != "Bearer agent-token":
            return JSONResponse({"authenticated": False, "reason": "bad token"})
        me = {
            "authenticated": True,
            "subject": subject,
            "org": "bench",
            "namespaces": claimed,
            "reads_org": reads_org,
        }
        return JSONResponse(me)

    async def accessible(request: Request) -> JSONResponse:
        app.state.introspected += 1
        if request.headers.get("authorization") != "Bearer agent-token":
            return JSONResponse({"detail": {"code": "unauthenticated"}}, status_code=401)
        assert await request.json() == {"org": "bench"}
        rows = [{"namespace": ns, "role": "viewer"} for ns in reads]
        return JSONResponse({"rows": rows, "wildcard_role": None})

    app.router.routes[:] = [
        Route(agents.ROUTE, knowledge_search, methods=["POST"]),
        Route("/0/v1/whoami", whoami),
        Route("/0/v1/namespace.list_accessible", accessible, methods=["POST"]),
    ]
    return app


async def test_todays_search_is_probed_in_each_namespace_and_refused_without_a_page() -> None:
    pages = {"beir-arguana": [{"source_uri": "beir:d1"}], "beir-scidocs": []}
    asked: list[tuple[list[str], str, int]] = []

    async def search(namespaces: Sequence[str], query: str, top_k: int) -> list[dict[str, Any]]:
        asked.append((list(namespaces), query, top_k))
        return pages[namespaces[0]]

    sets = {"beir-arguana": "a query", "beir-scidocs": "b query"}
    # The token claims one set's namespace and reads the other's through a grant.
    app = _today_server(search, list(sets), claimed=["beir-arguana"])
    async with agents.serving(app) as url:
        today = agents.Served(f"{url}/0", "agent-token")
        with pytest.raises(SystemExit, match="found nothing in beir-scidocs"):
            await agents.today_probe(today, "bench", sets)
        pages["beir-scidocs"] = [{"source_uri": "beir:d2"}]
        await agents.today_probe(today, "bench", sets)
        another = agents.Served(f"{url}/0", "another")
        with pytest.raises(SystemExit, match="401"):
            await agents.today_probe(another, "bench", sets)
    # Each namespace searched alone as an agent's tool asks it, then with all_mine, which
    # reads the other set too: the second set's all_mine search is not sent once its own
    # search finds nothing.
    a_this, s_this = [([ns], query, agents.PAGE) for ns, query in sets.items()]
    a_all = (["beir-arguana", "beir-scidocs"], "a query", agents.PAGE)
    s_all = (["beir-scidocs", "beir-arguana"], "b query", agents.PAGE)
    assert asked == [a_this, a_all, s_this, a_this, a_all, s_this, s_all]

    async with agents.serving(_today_server(search, ["beir-fiqa"])) as url:
        today = agents.Served(f"{url}/0", "agent-token")
        with pytest.raises(SystemExit, match="in beir-fiqa: .*404"):
            await agents.today_probe(today, "bench", {"beir-fiqa": "a"})


@pytest.mark.parametrize(
    "reads, more, why",
    [
        # A grant of the token's subject, which its claim does not name: a flat token for
        # beir-arguana alone reads it too.
        (
            ["beir-arguana", "notes"],
            {"claimed": ["beir-arguana"]},
            "reads notes through a grant its subject holds, .*: mint it for a subject with no "
            "other grants, or scope it to beir-arguana alone with --namespace-role$",
        ),
        (
            ["beir-arguana", "drafts"],
            {},
            "claims drafts, outside the sets' namespaces, .*: mint it for beir-arguana alone$",
        ),
        (["beir-arguana"], {"reads_org": True}, "reads the whole org"),
        (["beir-arguana"], {"claimed": ["*"]}, "reads the whole org"),
    ],
)
async def test_a_token_that_reads_past_the_sets_is_refused_before_any_search(
    reads, more, why
) -> None:
    asked: list[list[str]] = []

    async def search(namespaces: Sequence[str], query: str, top_k: int) -> list[dict[str, Any]]:
        asked.append(list(namespaces))
        return [{"source_uri": "beir:d1"}]

    app = _today_server(search, reads, **more)
    async with agents.serving(app) as url:
        today = agents.Served(f"{url}/0", "agent-token")
        with pytest.raises(SystemExit, match=why):
            await agents.today_probe(today, "bench", {"beir-arguana": "a query"})
    # An all_mine search or a named list would reach it on today's path alone.
    assert asked == []
    assert app.state.introspected == 2


async def test_an_end_users_token_is_refused_before_any_search() -> None:
    asked: list[list[str]] = []

    async def search(namespaces: Sequence[str], query: str, top_k: int) -> list[dict[str, Any]]:
        asked.append(list(namespaces))
        return [{"source_uri": "beir:d1"}]

    sets = {"beir-arguana": "a query", "beir-scidocs": "b query"}
    # A token an end-user issuer signs: today's server reads a call that leaves out
    # namespace_scope as "this" for it, the shard path's tool as all_mine.
    app = _today_server(search, list(sets), subject="user:alice")
    async with agents.serving(app) as url:
        today = agents.Served(f"{url}/0", "agent-token")
        with pytest.raises(SystemExit, match="end user user:alice's") as refused:
            await agents.today_probe(today, "bench", sets)
    assert "mint a viewer token" in str(refused.value)
    assert "--namespaces beir-arguana,beir-scidocs --roles viewer" in str(refused.value)
    assert asked == []
    assert app.state.introspected == 2

    async with agents.serving(_today_server(search, list(sets))) as url:
        await agents.today_probe(agents.Served(f"{url}/0", "agent-token"), "bench", sets)
    assert len(asked) == 4


async def test_todays_probe_refuses_a_set_its_all_mine_search_does_not_read() -> None:
    async def search(namespaces: Sequence[str], query: str, top_k: int) -> list[dict[str, Any]]:
        return [{"source_uri": "beir:d1"}]

    sets = {"beir-arguana": "a query", "beir-scidocs": "b query"}
    app = _today_server(search, list(sets))
    async with agents.serving(app) as url:
        await agents.today_probe(agents.Served(f"{url}/0", "agent-token"), "bench", sets)
    # Each set asked once as an agent's tool asks it, and once with all_mine at the full
    # coverage view, which names every namespace the search ranked.
    seen = [(b["namespace"], b["namespace_scope"], b.get("coverage")) for b in app.state.bodies]
    assert seen == [
        ("beir-arguana", "this", None),
        ("beir-arguana", "all_mine", "full"),
        ("beir-scidocs", "this", None),
        ("beir-scidocs", "all_mine", "full"),
    ]
    assert {b["query"] for b in app.state.bodies[:2]} == {"a query"}
    assert {b["top_k"] for b in app.state.bodies} == {agents.PAGE}

    # The fan-out leaves beir-scidocs out, as it does a namespace whose kind is outside
    # knowledge_search_fanout_kinds: an all_mine call would read one set there, two on the
    # shard path.
    app = _today_server(search, list(sets), fanned=["beir-arguana"])
    async with agents.serving(app) as url:
        today = agents.Served(f"{url}/0", "agent-token")
        with pytest.raises(SystemExit, match="does not read beir-scidocs") as refused:
            await agents.today_probe(today, "bench", sets)
    assert "knowledge_search_fanout_kinds" in str(refused.value)
    assert len(app.state.bodies) == 2

    # A reply that does not say which namespaces it read fails closed.
    app = _today_server(search, list(sets), fanned=[])
    async with agents.serving(app) as url:
        today = agents.Served(f"{url}/0", "agent-token")
        with pytest.raises(SystemExit, match="cannot tell which namespaces"):
            await agents.today_probe(today, "bench", sets)


async def test_the_tool_answers_me_as_todays_transport_and_op_do() -> None:
    async def search(namespaces: Sequence[str], query: str, top_k: int) -> list[dict[str, Any]]:
        return []

    app = agents.tool_app(search, "right", "bench", ["beir-arguana"])
    async with agents.serving(app) as url, httpx.AsyncClient(base_url=f"{url}/1") as client:

        async def post(**fields: Any) -> httpx.Response:
            body = {"org": "bench", "namespace": "beir-arguana", "query": "text", **fields}
            return await client.post("/v1/knowledge.search", json=body, headers=_bearer("right"))

        # Today's transport maps an addressed @me after the body validates and before its
        # gate checks the org: the run's agent is no end user.
        addressed = [await post(namespace="@me"), await post(namespace="@me", org="another")]
        # The op's strict read takes the names in order, @me before its read check.
        named = await post(namespaces=["@me"])
        unread_first = await post(namespaces=["beir-fiqa", "@me"])
        me_first = await post(namespaces=["@me", "beir-fiqa"])
        listed = await post(namespaces=["beir-arguana"])
    message = "'@me' names an end user's personal collection"
    for r in addressed:
        assert r.status_code == 400
        assert r.json() == {"detail": {"code": "VALIDATION_FAILED", "message": message}}
    for r in (named, me_first):
        assert r.status_code == 422
        assert r.json() == {"detail": {"code": "VALIDATION_FAILED", "message": message}}
    assert unread_first.status_code == 403
    assert unread_first.json()["detail"]["code"] == "AUTH_INSUFFICIENT"
    assert "beir-fiqa" in unread_first.json()["detail"]["message"]
    assert listed.status_code == 200
    assert app.state.searches == 1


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
