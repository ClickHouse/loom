"""The agents' tasks in rung H1's answers (`bench/content_scale_answers.py --rung H1`): each
task run by an agent command under the agent command contract (`bench/agent_command.py`)
once with its one search tool on each path, and the verdict of the pairs (`paired_runs`).
The shard path's tool is served by this process (`tool_app`, `serving`). Today's
`knowledge.search` is asked once before anything is written (`today_probe`), and this
process relays the agents' calls to it, counting the ones it left unanswered (`relay_app`).
Each reply's model dollars are priced from its usage (`reply_usd`).
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import os
import socket
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from statistics import fmean
from typing import Any

import httpx
import uvicorn
from pydantic import ValidationError
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from bench import agent_command
from bench import beir_knowledge as beir
from bench import content_scale_load as load
from bench.bootstrap import paired_bootstrap
from bench.content_scale_gates import ANSWER_MARGIN, ANSWER_QUERIES
from server.core.numbers import FROM_THE_WIRE
from server.knowledge.api.models_knowledge import KnowledgeSearchInput
from server.observability import cost_accumulator
from server.settings import settings

PAGE = 10  # passages the tasks' endpoint asks a search for, on either path
TOKEN = "LOOM_ANSWERS_AGENT_TOKEN"  # the agent's token on today's answers server
INSTRUCTION = (
    "Answer the request from the passages the knowledge.search tool finds, and list each "
    "passage that supports the answer in relied_on, as a document by its source_uri."
)
PATHS = ("shard", "today")
# Broken tasks are replaced by the next ones while they stay within this share of the tasks
# asked; past it the agent command is taken as broken and the verdict stays unresolved.
BROKEN_MAX = 0.1
PROBE_S = 60.0  # the bound of today's probe search
# A path's search: (namespace, query, top_k) to knowledge.search's results.
Search = Callable[[str, str, int], Awaitable[list[dict[str, Any]]]]


@dataclass(frozen=True)
class Task:
    """A test query of a set, which an agent answers citing the passages that support it,
    with the query's relevant documents."""

    set: str
    query_id: str
    text: str
    relevant: frozenset[str]


@dataclass(frozen=True)
class Served:
    """Where an agent's search tool is served on one path, with the agent's token there."""

    base_url: str
    token: str


def cited(result: agent_command.CommandResult, relevant: frozenset[str]) -> bool | None:
    """Whether an agent's run succeeded: a document it relied on is among the query's
    relevant ones. A run past its budget failed; None for a broken run (`agent_error`)."""
    if result.outcome == "over_budget":
        return False
    if result.reply is None:
        return None
    keys = {
        r["key"].removeprefix(beir.URI_PREFIX)
        for r in result.reply["relied_on"]
        if r["kind"] == "document"
    }
    return bool(keys & relevant)


class Unpriced(ValueError):
    """An agent's reply whose usage no price prices: its spend could not be counted."""


def reply_usd(reply: Mapping[str, Any]) -> float:
    """The model dollars of an agent's reply, priced from its usage by model at the price
    table's rates: `by_model`, else the totals under its one model. Unpriced for usage the
    table does not price, or a `by_model` whose tokens fall short of the totals."""
    usage = reply["usage"]
    by_model = usage.get("by_model")
    if by_model is None:
        spent = usage["input_tokens"] + usage["output_tokens"]
        if not spent:
            return 0.0
        if len(reply["models"]) != 1:
            raise Unpriced(
                f"an agent's reply spent {spent:,} tokens over models {reply['models']} with "
                "no usage by model: its spend cannot be counted"
            )
        by_model = {reply["models"][0]: usage}
    for kind in ("input_tokens", "output_tokens"):
        if sum(t[kind] for t in by_model.values()) < usage[kind]:
            raise Unpriced(
                f"an agent's usage by model holds fewer {kind} than its {usage[kind]:,}: its "
                "spend cannot be counted"
            )
    unpriced = [m for m in by_model if not cost_accumulator.is_priced(m)]
    if unpriced:
        raise Unpriced(f"no price for the agent's models {unpriced}: its spend cannot be counted")
    return sum(
        cost_accumulator.turn_cost_usd(
            m, input_tokens=t["input_tokens"], output_tokens=t["output_tokens"]
        )
        for m, t in by_model.items()
    )


def agents_row(pairs: Sequence[tuple[bool, bool]], broken: int) -> dict[str, Any]:
    """The agents' verdict from each task's success on the shard path and on today's:
    `pass` when the paired bootstrap's lower bound of the shard path minus today's, in
    points of success, stays above `ANSWER_MARGIN` over at least `ANSWER_QUERIES` tasks;
    `unresolved` under that many, else `fail`."""
    n = len(pairs)
    b = paired_bootstrap([float(shard) - float(today) for shard, today in pairs])
    shard = fmean(float(s) for s, _ in pairs) if n else 0.0
    today = fmean(float(t) for _, t in pairs) if n else 0.0
    lower = b.lb * 100
    verdict = "unresolved" if n < ANSWER_QUERIES else "pass" if lower > ANSWER_MARGIN else "fail"
    detail = (
        f"lower bound {lower:+.2f} points over {n} tasks, {shard:.3f} of them answered with a "
        f"relevant citation on the shard path against {today:.3f} on today's; {broken} left "
        "out as broken runs"
    )
    return {
        "verdict": verdict,
        "detail": f"unresolved: {detail}" if verdict == "unresolved" else detail,
        "tasks": n,
        "broken": broken,
        "shard_success": shard,
        "today_success": today,
        "mean": b.mean * 100,
        "lower": lower,
        "upper": b.ub * 100,
        "wins_losses_ties": [b.wins, b.losses, b.ties],
    }


async def agent_run(
    task: Task, served: Served, held: Sequence[str], args: argparse.Namespace
) -> agent_command.CommandResult:
    """`task` run once by the agent command with the search tool `served`. Both paths send
    the same request but for its endpoint's address: today's org and the set's namespace
    there, whose name the shard path's tool reads as the set."""
    endpoint = {
        "base_url": served.base_url,
        "org": args.org,
        "run_id": args.run,
        "namespace": f"{beir.PREFIX}{task.set}",
        "ops": ["knowledge.search"],
        "fields": {"knowledge.search": {"top_k": PAGE, "namespace_scope": "this"}},
    }
    request = agent_command.build_request(
        {"request": task.text, "instruction": INSTRUCTION},
        endpoint,
        {"max_seconds": args.agent_seconds, "max_calls": args.agent_calls},
    )
    env = agent_command.child_environment(os.environ, held, served.token, served.base_url, args.org)
    return await agent_command.run_command(
        args.agent_command, request, env, args.agent_seconds, secrets=held
    )


async def paired_runs(
    tasks: Sequence[Task],
    want: int,
    served: Mapping[str, Served],
    args: argparse.Namespace,
    spent: Callable[[float], None],
) -> dict[str, Any]:
    """The first `want` of `tasks` run by the agent command once on each path `served`,
    `--agent-concurrency` tasks at once, and the verdict of each task's pair
    (`agents_row`). A task broken on either path is left out and replaced by the next of
    `tasks`, while the broken ones stay within `BROKEN_MAX` of `want`. Each reply's model
    dollars go to `spent` as it arrives; a run that ended with no reply leaves its dollars
    unread, and is counted."""
    held = [s.token for s in served.values()]
    outcomes: dict[int, dict[str, bool | None]] = {}
    unread = 0

    async def one(i: int) -> None:
        nonlocal unread
        found: dict[str, bool | None] = {}
        for path in PATHS:
            result = await agent_run(tasks[i], served[path], held, args)
            if result.reply is None:
                unread += 1
            else:
                spent(reply_usd(result.reply))
            found[path] = cited(result, tasks[i].relevant)
        outcomes[i] = found

    paired = broken = 0
    while paired < want and len(outcomes) < len(tasks) and broken <= BROKEN_MAX * want:
        at = len(outcomes)
        more = range(at, min(at + want - paired, len(tasks)))
        await load.bounded((one(i) for i in more), args.agent_concurrency)
        paired = sum(None not in o.values() for o in outcomes.values())
        broken = len(outcomes) - paired
    ran = [outcomes[i] for i in range(len(outcomes))]
    pairs = [(bool(o["shard"]), bool(o["today"])) for o in ran if None not in o.values()]
    row = agents_row(pairs, broken)
    row["unread_runs"] = unread
    row["per_task"] = [
        {"set": t.set, "query": t.query_id, **o}
        for t, o in zip(tasks[: len(ran)], ran, strict=True)
    ]
    return row


def tool_app(search: Search, token: str) -> Starlette:
    """An agent's search tool: `POST /v1/knowledge.search` with `token` as its bearer,
    answered by `search` in knowledge.search's shape. The body is read as the op reads a
    call's (`KnowledgeSearchInput` from the wire), so a `top_k` of "10" is 10 on both paths,
    and `top_k` is refused past `search_top_k_max`. The app's `state.searches` counts the
    searches it answered."""

    def refused(status: int, code: str, message: str, **more: Any) -> JSONResponse:
        detail = {"code": code, "message": message, **more}
        return JSONResponse({"detail": detail}, status_code=status)

    async def knowledge_search(request: Request) -> JSONResponse:
        if request.headers.get("authorization") != f"Bearer {token}":
            return refused(401, "unauthenticated", "not this run's agent token")
        try:
            asked = KnowledgeSearchInput.model_validate(await request.json(), context=FROM_THE_WIRE)
        except ValidationError as e:
            errors = e.errors(include_url=False, include_input=False, include_context=False)
            return refused(422, "VALIDATION_FAILED", "Input validation failed", errors=errors)
        except ValueError:
            return refused(422, "invalid_request", "knowledge.search takes a JSON object")
        if not asked.query.strip():
            return refused(422, "invalid_request", "knowledge.search takes a query")
        if asked.top_k > (most := settings.search_top_k_max):
            message = f"top_k: {asked.top_k} sent, at most {most} (setting search_top_k_max)."
            return refused(422, "VALIDATION_FAILED", message)
        try:
            results = await search(asked.namespace, asked.query, asked.top_k)
        except KeyError:
            return refused(404, "not_found", f"no namespace {asked.namespace!r}")
        app.state.searches += 1
        return JSONResponse({"results": results})

    app = Starlette(routes=[Route("/v1/knowledge.search", knowledge_search, methods=["POST"])])
    app.state.searches = 0
    return app


def relay_app(today: httpx.AsyncClient) -> Starlette:
    """Today's `knowledge.search` as an agent's tool: each call sent on as the agent sent it
    through `today`, a client of today's server, and answered with today's reply. The app's
    `state.calls` counts the calls, and `state.failed` the ones today's server left
    unanswered: no reply, a server error or a 429. Any other 4xx is the op refusing the
    call, as the shard path's tool does."""

    async def knowledge_search(request: Request) -> Response:
        app.state.calls += 1
        sent = {k: v for k, v in request.headers.items() if k in ("authorization", "content-type")}
        try:
            got = await today.post(
                "/v1/knowledge.search", content=await request.body(), headers=sent
            )
        except httpx.HTTPError as e:
            app.state.failed += 1
            detail = {"code": "unavailable", "message": f"today's knowledge.search: {e}"}
            return JSONResponse({"detail": detail}, status_code=502)
        if got.status_code >= 500 or got.status_code == 429:
            app.state.failed += 1
        return Response(got.content, got.status_code, media_type=got.headers.get("content-type"))

    app = Starlette(routes=[Route("/v1/knowledge.search", knowledge_search, methods=["POST"])])
    app.state.calls = app.state.failed = 0
    return app


@contextlib.asynccontextmanager
async def serving(app: Starlette) -> AsyncIterator[str]:
    """`app` served on a free local port on this process's loop, so its searches share the
    process's clients: its base URL."""
    sock = socket.create_server(("127.0.0.1", 0))
    server = uvicorn.Server(
        uvicorn.Config(app, log_level="warning", access_log=False, log_config=None)
    )
    serve = asyncio.ensure_future(server.serve(sockets=[sock]))
    try:
        while not server.started:
            if serve.done():
                serve.result()
                raise RuntimeError("the agents' search tool stopped before it listened")
            await asyncio.sleep(0.05)
        yield f"http://127.0.0.1:{sock.getsockname()[1]}"
    finally:
        server.should_exit = True
        await asyncio.wait({serve}, timeout=10)
        serve.cancel()
        sock.close()


async def today_probe(today: Served, org: str, asked: Mapping[str, str]) -> None:
    """Today's `knowledge.search` asked once in each namespace of `asked` for its query, as
    an agent's tool asks it: SystemExit on an error or an empty page, so a path the agents
    could not search is refused before anything is written."""
    headers = {"Authorization": f"Bearer {today.token}"}
    async with httpx.AsyncClient(base_url=today.base_url, headers=headers, timeout=PROBE_S) as c:
        for namespace, query in asked.items():
            body = {
                "org": org,
                "namespace": namespace,
                "namespace_scope": "this",
                "query": query,
                "top_k": PAGE,
            }
            try:
                got = await c.post("/v1/knowledge.search", json=body)
                got.raise_for_status()
                hits = got.json()["results"]
            except (httpx.HTTPError, ValueError, KeyError, TypeError) as e:
                raise SystemExit(
                    f"today's knowledge.search at {today.base_url} in {namespace}: {e}"
                ) from e
            if not hits:
                raise SystemExit(
                    f"today's knowledge.search at {today.base_url} found nothing in {namespace} "
                    f"for the agent's token in {TOKEN}"
                )
