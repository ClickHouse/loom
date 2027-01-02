"""The agents' tasks in rung H1's answers (`bench/content_scale_answers.py --rung H1`): each
task run by an agent command under the agent command contract (`bench/agent_command.py`)
once with its one search tool on each path, and the verdict of the pairs (`paired_runs`).
The shard path's tool is served by this process (`tool_app`, `serving`). Today's
`knowledge.search` is asked before anything is written, with the namespaces the agent's
token reads there (`today_probe`), and this process relays the agents' calls to it, noting
the runs in which it left a call unanswered (`relay_app`, `Unanswered`). Each run's model
dollars are priced from its reply's usage, or from the usage file a run that ended with no
reply kept (`reply_usd`, `unreplied_usd`).
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import os
import socket
import sys
import tempfile
from collections import Counter
from collections.abc import AsyncIterator, Awaitable, Callable, Container, Mapping, Sequence
from dataclasses import dataclass, field, replace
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
from server.auth.gateway import personal_namespace
from server.auth.jwt import AuthInfo
from server.core.errors import ValidationError as RequestInvalid
from server.core.numbers import FROM_THE_WIRE
from server.core.principals import USER, principal_id
from server.identity.api.models import NamespaceListAccessibleOutput
from server.knowledge.api.models_knowledge import KnowledgeSearchInput
from server.knowledge.app import readable
from server.observability import cost_accumulator
from server.operations.base import Role
from server.operations.registry import OPERATIONS_BY_NAME
from server.settings import settings
from server.transport import gates

PAGE = 10  # passages the tasks' endpoint asks a search for, on either path
TOKEN = "LOOM_ANSWERS_AGENT_TOKEN"  # the agent's token on today's answers server
INSTRUCTION = (
    "Answer the request from the passages the knowledge.search tool finds, and list each "
    "passage that supports the answer in relied_on, as a document by its source_uri."
)
PATHS = ("shard", "today")
# Broken tasks are replaced by the next ones while they stay within this share of the tasks
# asked; past it the verdict stays unresolved. A run today's server left unanswered is
# broken too (`relay_app`), so reaching the share may mean today's server failed, not the
# agent command.
BROKEN_MAX = 0.1
PROBE_S = 60.0  # the bound of today's probe search
# Each run reaches its path's tool under a prefix of its own: the run's index in the tasks.
ROUTE = "/{run:int}/v1/knowledge.search"
# Headers of one connection rather than of the call, which the relay's own connections set.
HOP_HEADERS = frozenset(
    "connection content-length host keep-alive te trailer transfer-encoding upgrade".split()
)
# httpx hands on today's body decoded, and this process's server stamps its own date and
# server headers.
REPLY_DROPPED = HOP_HEADERS | {"content-encoding", "date", "server"}
# A path's search: (namespaces, query, top_k) to knowledge.search's results, the namespace a
# call addressed first, then the others it reaches.
Search = Callable[[Sequence[str], str, int], Awaitable[list[dict[str, Any]]]]


@dataclass(frozen=True)
class Task:
    """A test query of a set, which an agent answers citing the passages that support it,
    with the query's relevant documents."""

    set: str
    query_id: str
    text: str
    relevant: frozenset[str]


@dataclass
class Unanswered:
    """The runs in which today's server left a call unanswered (`relay_app`): those with a
    call it failed, and those with a call still open, whose run may have ended with no reply
    to it."""

    failed: set[int] = field(default_factory=set)
    open: Counter[int] = field(default_factory=Counter)

    def __contains__(self, run: object) -> bool:
        return run in self.failed or run in self.open

    def close(self, run: int) -> None:
        self.open[run] -= 1
        if not self.open[run]:
            del self.open[run]


@dataclass(frozen=True)
class Served:
    """Where an agent's search tool is served on one path, with the agent's token there,
    and the runs whose calls the path left unanswered (`relay_app`), which are broken."""

    base_url: str
    token: str
    unanswered: Container[int] = frozenset()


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


class Unread(ValueError):
    """An agent's run that ended with no reply and no usage file to price it from: its
    spend could not be counted."""


def _run_name(task: Task, path: str) -> str:
    return f"task {task.set}/{task.query_id}'s run on the {path} path"


def unreplied_usd(task: Task, path: str, ended: str, usage_file: str, held: Sequence[str]) -> float:
    """The model dollars of `task`'s run on `path` that ended with no reply, for the reason
    `ended`, priced from the usage file it kept (`agent_command.read_usage`, which quotes a
    file it refuses with the tokens `held` replaced): Unread when it kept none, or one
    outside the contract, since under the contract every command writes it first, before
    anything else; Unpriced for one no price prices. Each names the run and `ended`."""
    run = f"{_run_name(task, path)} ended with no reply ({ended})"
    try:
        usage = agent_command.read_usage(usage_file, held)
    except agent_command.ReplyError as e:
        raise Unread(f"{run}: {e}: its spend cannot be counted") from e
    if usage is None:
        raise Unread(f"{run} and no usage file: its spend cannot be counted")
    try:
        return reply_usd(usage)
    except Unpriced as e:
        raise Unpriced(f"{run}: usage file {usage_file}: {e}") from e


def _cancelled(
    task: Task, path: str, usage_file: str, held: Sequence[str], record: Callable[[float], None]
) -> None:
    """The dollars of `task`'s run on `path`, cancelled in flight, handed to `record`; a run
    whose usage file prices nothing is named on stderr, as the tasks are stopping anyway."""
    try:
        usd = unreplied_usd(task, path, "cancelled in flight", usage_file, held)
    except ValueError as e:  # Unread or Unpriced
        print(f"model dollars not counted: {e}", file=sys.stderr)
        return
    record(usd)


def agents_row(pairs: Sequence[tuple[bool, bool]], broken: int, asked: int) -> dict[str, Any]:
    """The agents' verdict from each task's success on the shard path and on today's:
    `pass` when the paired bootstrap's lower bound of the shard path minus today's, in
    points of success, stays above `ANSWER_MARGIN` over at least `ANSWER_QUERIES` tasks;
    `unresolved` under that many or with more `broken` tasks than `BROKEN_MAX` of the
    `asked`, else `fail`."""
    n = len(pairs)
    b = paired_bootstrap([float(shard) - float(today) for shard, today in pairs])
    shard = fmean(float(s) for s, _ in pairs) if n else 0.0
    today = fmean(float(t) for _, t in pairs) if n else 0.0
    lower = b.lb * 100
    too_broken = broken > BROKEN_MAX * asked
    if n < ANSWER_QUERIES or too_broken:
        verdict = "unresolved"
    else:
        verdict = "pass" if lower > ANSWER_MARGIN else "fail"
    detail = (
        f"lower bound {lower:+.2f} points over {n} tasks, {shard:.3f} of them answered with a "
        f"relevant citation on the shard path against {today:.3f} on today's; {broken} left "
        "out as broken runs"
    )
    if too_broken:
        detail += f", more than {BROKEN_MAX:.0%} of the {asked} asked"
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
    task: Task, served: Served, held: Sequence[str], args: argparse.Namespace, usage_file: str
) -> agent_command.CommandResult:
    """`task` run once by the agent command with the search tool `served`, keeping its
    usage in `usage_file`. Both paths send the same request but for its endpoint's address
    and usage file: today's org and the set's namespace there, whose name the shard path's
    tool reads as the set."""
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
        usage_file,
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
    record: Callable[[float], None],
) -> dict[str, Any]:
    """The first `want` of `tasks` run by the agent command once on each path `served`,
    `--agent-concurrency` tasks at once, and the verdict of each task's pair
    (`agents_row`). Task `i`'s run reaches a path's tool under `/{i}` (`ROUTE`), and a run
    whose path left a call unanswered is broken. A task broken on either path is left out
    and replaced by the next of `tasks`, while the broken ones stay within `BROKEN_MAX` of
    `want`; past it no task starts and the verdict is unresolved. Each run's model dollars
    go to `spent` as it ends: its reply's, else its usage file's (`unreplied_usd`, Unread
    for a run with neither), and usage no price prices raises Unpriced; both name the run. A
    run cancelled in flight, as the others are once one raises, hands its usage file's
    dollars to `record`, which must not raise. The usage files are in a temporary directory,
    removed once the tasks end or stop."""
    held = [s.token for s in served.values()]
    outcomes: dict[int, dict[str, bool | None]] = {}
    unreplied = unanswered = 0

    async def one(i: int) -> None:
        nonlocal unreplied, unanswered
        found: dict[str, bool | None] = {}
        for path in PATHS:
            tool = served[path]
            reached = replace(tool, base_url=f"{tool.base_url}/{i}")
            usage_file = os.path.join(usage_dir, f"{i}-{path}.json")
            try:
                result = await agent_run(tasks[i], reached, held, args, usage_file)
            except asyncio.CancelledError:
                # The command's process group is killed by now, so its file is final.
                _cancelled(tasks[i], path, usage_file, held, record)
                raise
            if result.reply is None:
                unreplied += 1
                spent(unreplied_usd(tasks[i], path, result.detail, usage_file, held))
            else:
                try:
                    usd = reply_usd(result.reply)
                except Unpriced as e:
                    raise Unpriced(f"{_run_name(tasks[i], path)} replied: {e}") from e
                spent(usd)
            found[path] = cited(result, tasks[i].relevant)
            if i in tool.unanswered:
                unanswered += 1
                found[path] = None
        outcomes[i] = found

    def broken() -> int:
        return sum(None in o.values() for o in outcomes.values())

    def within() -> bool:
        return broken() <= BROKEN_MAX * want

    paired = 0
    with tempfile.TemporaryDirectory(prefix="agents-usage-") as usage_dir:
        while paired < want and len(outcomes) < len(tasks) and within():
            start = len(outcomes)
            more = range(start, min(start + want - paired, len(tasks)))
            # A task is taken as a slot frees (`load.bounded`): none starts past the share.
            await load.bounded((one(i) for i in more if within()), args.agent_concurrency)
            paired = len(outcomes) - broken()
    ran = [outcomes[i] for i in range(len(outcomes))]
    pairs = [(bool(o["shard"]), bool(o["today"])) for o in ran if None not in o.values()]
    row = agents_row(pairs, broken(), want)
    row["unreplied_runs"] = unreplied
    row["unanswered_runs"] = unanswered
    row["per_task"] = [
        {"set": t.set, "query": t.query_id, **o}
        for t, o in zip(tasks[: len(ran)], ran, strict=True)
    ]
    return row


def refusal(status: int, code: str, message: str, **more: Any) -> JSONResponse:
    """A refusal in the shape Loom's HTTP transport answers one."""
    detail = {"code": code, "message": message, **more}
    return JSONResponse({"detail": detail}, status_code=status)


def tool_app(search: Search, token: str, org: str, reads: Sequence[str]) -> Starlette:
    """An agent's search tool in `org` at `ROUTE`, with `token` as its bearer, answered by
    `search` in knowledge.search's shape. It reads the body as today's HTTP transport does
    (`gates.with_resolved_org`, then `KnowledgeSearchInput` from the wire) and refuses what
    today's refuses, in its order: an addressed `@me` with 400, as the transport maps it
    before its gate and the run's agent is no end user; another org or an addressed
    namespace outside `reads`, the ones the agent's token reads on today's server; a `top_k`
    past `search_top_k_max`; then the `namespaces` names in order, as the op's strict read
    takes them, `@me` with 422 and a name outside `reads` with 403.

    A call searches the namespaces the op reads for it: the addressed one under
    `namespace_scope: "this"`, it and `reads` under `all_mine`, and with a `namespaces`
    list, whatever the scope, it and those named. `state.searches` counts the searches
    answered."""
    op = OPERATIONS_BY_NAME["knowledge.search"]
    agent = AuthInfo(
        subject="agent", org=org, namespaces=(), roles=(Role.VIEWER,), is_service_account=True
    )

    def not_read(namespace: str) -> JSONResponse:
        message = f"the run's agent does not read namespace {namespace!r}"
        return refusal(403, gates.ROLE_REFUSAL_CODE, message)

    async def knowledge_search(request: Request) -> JSONResponse:
        if request.headers.get("authorization") != f"Bearer {token}":
            return refusal(401, "unauthenticated", "not this run's agent token")
        try:
            body = await request.json()
        except ValueError:
            return refusal(400, "VALIDATION_FAILED", "Body is not valid JSON")
        if isinstance(body, dict):
            body = gates.with_resolved_org(op, body, agent, fill_missing=True)
        try:
            asked = KnowledgeSearchInput.model_validate(body, context=FROM_THE_WIRE)
        except ValidationError as e:
            errors = e.errors(include_url=False, include_input=False, include_context=False)
            return refusal(422, "VALIDATION_FAILED", "Input validation failed", errors=errors)
        try:
            personal_namespace(agent, org, asked.namespace)
        except ValueError as e:
            return refusal(400, "VALIDATION_FAILED", str(e))
        if asked.org != org:
            message = f"the run's agent reads no namespace of org {asked.org!r}"
            return refusal(403, gates.ROLE_REFUSAL_CODE, message)
        if asked.namespace not in reads:
            return not_read(asked.namespace)
        if asked.top_k > (most := settings.search_top_k_max):
            message = f"top_k: {asked.top_k} sent, at most {most} (setting search_top_k_max)."
            return refusal(422, "VALIDATION_FAILED", message)
        for name in asked.namespaces:
            try:
                named = readable.resolve_alias(agent, org, name)
            except RequestInvalid as e:
                return refusal(e.status_code, e.code, e.message)
            if named not in reads:
                return not_read(named)
        if asked.namespaces:
            reached = [asked.namespace, *asked.namespaces]
        elif asked.namespace_scope == "all_mine":
            reached = [asked.namespace, *reads]
        else:
            reached = [asked.namespace]
        try:
            results = await search(list(dict.fromkeys(reached)), asked.query, asked.top_k)
        except KeyError as e:
            return refusal(404, "not_found", f"no namespace {e.args[0]!r}")
        app.state.searches += 1
        return JSONResponse({"results": results})

    app = Starlette(routes=[Route(ROUTE, knowledge_search, methods=["POST"])])
    app.state.searches = 0
    return app


def relay_app(today: httpx.AsyncClient) -> Starlette:
    """Today's `knowledge.search` as an agent's tool at `ROUTE`: each call sent on through
    `today`, a client of today's server, and answered with today's reply, both with their
    headers but the connection's own (`HOP_HEADERS`). The app's `state.unanswered` holds
    the runs in which today's server left a call unanswered (`Unanswered`): a call still
    open, no reply, a server error, a 429, or a 401, since the agents send the run's one
    token, which today's probe checked, and a later 401 is that token expiring or revoked.
    Any other 4xx is the op refusing the call, as the shard path's tool does, and fails the
    task. A 403 or a 404 among them, in a namespace the probe found the token reads, is a
    grant revoked or a namespace removed by the operator after the probe, a change to the
    run's own setup rather than today's server failing, so it is not taken as broken."""
    left = Unanswered()

    async def knowledge_search(request: Request) -> Response:
        run = request.path_params["run"]
        sent = [(k, v) for k, v in request.headers.items() if k not in HOP_HEADERS]
        left.open[run] += 1
        try:
            got = await today.post(
                "/v1/knowledge.search", content=await request.body(), headers=sent
            )
            if got.status_code >= 500 or got.status_code in (401, 429):
                left.failed.add(run)
        except httpx.HTTPError as e:
            left.failed.add(run)
            return refusal(502, "unavailable", f"today's knowledge.search: {e}")
        finally:
            left.close(run)
        kept = {k: v for k, v in got.headers.items() if k not in REPLY_DROPPED}
        return Response(got.content, got.status_code, headers=kept)

    app = Starlette(routes=[Route(ROUTE, knowledge_search, methods=["POST"])])
    app.state.unanswered = left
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


async def token_reads(client: httpx.AsyncClient, org: str, asked: Sequence[str]) -> None:
    """The agent's token checked on today's server: its subject and the namespaces it claims
    (`/v1/whoami`), and those its subject's grants add for a flat token
    (`namespace.list_accessible`). SystemExit when they cannot be read, when the subject is
    an end user's (`user:<id>`), whose call with no `namespace_scope` today's server reads
    as `this` where the shard path's tool reads it as `all_mine`, or when they take in the
    whole org or a namespace outside `asked`, which an `all_mine` search would reach on
    today's path alone."""
    try:
        got = await client.post("/v1/namespace.list_accessible", json={"org": org})
        got.raise_for_status()
        listed = NamespaceListAccessibleOutput.model_validate(got.json())
        got = await client.get("/v1/whoami")
        got.raise_for_status()
        me = got.json()
        subject = str(me["subject"])
        claimed = sorted(me["namespaces"])
        reads_org = me["reads_org"]
    except (httpx.HTTPError, ValueError, KeyError, TypeError) as e:
        raise SystemExit(
            f"the namespaces the agent's token reads on today's server at {client.base_url}: {e}"
        ) from e
    sets = ", ".join(asked)
    if principal_id(subject, USER):
        raise SystemExit(
            f"the agent's token in {TOKEN} is end user {subject}'s: today's knowledge.search "
            'reads a call that leaves out namespace_scope as "this" for an end user, and the '
            "shard path's tool as all_mine, so the pairs would compare unlike reads: mint a "
            f"viewer token for the sets' namespaces (loom mint-token --namespaces "
            f"{','.join(asked)} --roles viewer)"
        )
    past = "which an all_mine search would reach on today's path alone"
    if reads_org or "*" in claimed:
        raise SystemExit(
            f"the agent's token in {TOKEN} reads the whole org on today's server, past the "
            f"sets' namespaces: mint it for {sets} alone"
        )
    if outside := [ns for ns in claimed if ns not in asked]:
        raise SystemExit(
            f"the agent's token in {TOKEN} claims {outside[0]}, outside the sets' namespaces, "
            f"{past}: mint it for {sets} alone"
        )
    # Past the claim, a listed namespace outside the sets is one a grant adds.
    accessible = [r.namespace for r in listed.rows]
    if outside := [ns for ns in accessible if ns not in asked]:
        raise SystemExit(
            f"the agent's token in {TOKEN} reads {outside[0]} through a grant its subject "
            f"holds, outside the sets' namespaces, {past}: mint it for a subject with no "
            f"other grants, or scope it to {sets} alone with --namespace-role"
        )


async def today_probe(today: Served, org: str, asked: Mapping[str, str]) -> None:
    """Today's path checked before anything is written: the agent's token (`token_reads`),
    then in each set namespace of `asked` one `knowledge.search` for its query as an agent's
    tool asks it, and one `all_mine` search with the full coverage view, whose knowledge leg
    names each namespace its vector search ranked. Once it passes, the token reads the sets'
    namespaces and no other, and an `all_mine` call reads every set there, as it does on the
    shard path: the server's fan-out leaves out a namespace of a kind
    `knowledge_search_fanout_kinds` does not name, and no viewer token can read that
    setting. SystemExit on an error, an empty page, a set the `all_mine` search did not
    read, or a reply that does not say which it read."""
    headers = {"Authorization": f"Bearer {today.token}"}
    async with httpx.AsyncClient(base_url=today.base_url, headers=headers, timeout=PROBE_S) as c:
        await token_reads(c, org, list(asked))

        async def search(body: dict[str, Any]) -> dict[str, Any]:
            try:
                got = await c.post("/v1/knowledge.search", json=body)
                got.raise_for_status()
                reply = got.json()
                if not isinstance(reply, dict):
                    raise TypeError("the reply is not a JSON object")
            except (httpx.HTTPError, ValueError, KeyError, TypeError) as e:
                raise SystemExit(
                    f"today's knowledge.search at {today.base_url} in {body['namespace']}: {e}"
                ) from e
            return reply

        for namespace, query in asked.items():
            body = {
                "org": org,
                "namespace": namespace,
                "namespace_scope": "this",
                "query": query,
                "top_k": PAGE,
            }
            if not (await search(body)).get("results"):
                raise SystemExit(
                    f"today's knowledge.search at {today.base_url} found nothing in {namespace} "
                    f"for the agent's token in {TOKEN}"
                )
            fanned = await search({**body, "namespace_scope": "all_mine", "coverage": "full"})
            read = vector_namespaces(fanned)
            if read is None:
                raise SystemExit(
                    f"cannot tell which namespaces today's all_mine search in {namespace} at "
                    f"{today.base_url} read: its full coverage names no knowledge leg's vector "
                    "namespaces"
                )
            if missing := [ns for ns in asked if ns not in read]:
                raise SystemExit(
                    f"an all_mine search in {namespace} on today's server at {today.base_url} "
                    f"does not read {', '.join(missing)}, so an all_mine call would read fewer "
                    "sets there than on the shard path: the server's fan-out leaves out a "
                    "namespace whose kind is outside its knowledge_search_fanout_kinds, so "
                    "register it under a kind the setting names, or add its kind to the setting"
                )


def vector_namespaces(reply: Mapping[str, Any]) -> set[str] | None:
    """The namespaces a knowledge.search reply's knowledge leg ranked by vector, one
    `coverage.legs[].vector` entry each, which the full coverage view lists whole; None when
    the reply lists none."""
    for leg in (reply.get("coverage") or {}).get("legs") or []:
        if leg.get("leg") == "knowledge" and leg.get("vector"):
            return {v["namespace"] for v in leg["vector"]}
    return None
