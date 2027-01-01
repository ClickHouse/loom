"""What a self-hosted content embedder costs a million tokens on its GPU, and its query
embed's p50 and p99: the cost check a model passes before content namespaces embed with it
by default.

It runs two phases against the endpoint the content settings name, through the content
embedder's client (`content_embedder`): a BEIR corpus's windows in batch calls and nothing
else, whose tokens a second on one GPU price a million tokens, then single-text queries at
random gaps with no batch call in flight, which give the p50 and p99. Exit 0 when a GPU run
passes or a CPU run (`--gpus 0`) answers every input, 4 on `reprice` (no failure: only the
cost line moves), 3 when the harness itself may have set a figure that decides a GPU run (no
verdict: run it again from a faster core), 2 when it refuses the command or the content
settings, and 1 when the gate fails or the run crashes. The report's `correct` says whether
the endpoint answered every input, the figure a CPU run gives rung L's embedder gate
(`bench/content_scale_gates.py` `embedder`).
How to run it and how it judges: docs/benchmarks/running.md#self-hosted-embedder-cost.
"""

from __future__ import annotations

import argparse
import asyncio
import itertools
import json
import math
import random
import sys
import time
from collections.abc import Awaitable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, NoReturn

from bench import beir_knowledge, prefix_dims
from bench.knowledge_retrieval import digest
from server.clients._http import aclose
from server.embedding.compatible import CompatibleEmbedder
from server.embedding.content import content_embedder
from server.llm import customer
from server.observability import cost_accumulator
from server.settings import settings

# The query embed's share of a search's latency budget.
QUERY_P99_MS = 30.0
# Above this share of a phase's time on the harness's own CPU, its one event loop, not the
# server, may have set the phase's figure.
HARNESS_CPU_SHARE = 0.8
# Below this share of --queries-a-second sent, the server took a lighter load than asked.
OFFERED_SHARE = 0.95
# The exit code of a refused command or settings, as argparse exits on a refused flag.
REFUSED = 2
PROVIDER_SMALL = "text-embedding-3-small"
PROGRESS = 1000  # batches between two progress lines


@dataclass(frozen=True, kw_only=True)
class Load:
    concurrency: int  # batch calls in flight
    batch: int  # window inputs a batch call
    queries: int  # single-text embeds timed
    queries_a_second: float


@dataclass(frozen=True, kw_only=True)
class Run:
    seconds: float  # the batch calls' wall time
    inputs: int  # window inputs sent
    answered: int  # window vectors the batch calls returned
    tokens: int  # Loom's count of every window sent
    endpoint_tokens: int  # the endpoint's count, 0 when its answers carry no usage
    query_ms: list[float]  # each query's time to its vector
    offered: float  # the queries a second sent
    ingest_cpu_share: float  # the harness's CPU seconds over the batch calls' wall time
    query_cpu_share: float  # the same over the queries' wall time


def percentile(values: Sequence[float], q: float) -> float:
    """The nearest-rank `q` quantile: the smallest value that a `q` share of `values` is at
    or below, so the p99 of fewer than 100 values is their largest."""
    ranked = sorted(values)
    return ranked[max(0, math.ceil(q * len(ranked)) - 1)]


def dollars_a_million(tokens_a_second_a_gpu: float, gpu_hour_usd: float) -> float:
    """What a million tokens cost on a GPU that embeds `tokens_a_second_a_gpu` and costs
    `gpu_hour_usd` an hour."""
    return gpu_hour_usd / (tokens_a_second_a_gpu * 3600) * 1_000_000


def verdict(
    dollars: float,
    query_p99_ms: float,
    *,
    line: float,
    provider: float,
    ingest_bound: bool = False,
    query_bound: bool = False,
    short: bool = False,
) -> str:
    """`provider` above the provider's price a million tokens, else `slow` with a query p99
    above `QUERY_P99_MS`, else `reprice` above `line`, else `pass`. A phase bound by the
    harness's CPU measured a floor of the server's rate or a ceiling of its p99, so its
    figure can pass the run but not fail it. Queries sent `short` of the asked rate came
    from a loop that fell behind: the load was lighter and the timings carry its lag, so
    their p99 can do neither. `provider` and `slow` stand whatever the other figure, and
    `reprice` only with a p99 that passed; any other miss, or a `short` p99, is `harness`,
    no verdict."""
    if dollars > provider and not ingest_bound:
        return "provider"
    if query_p99_ms > QUERY_P99_MS and not (query_bound or short):
        return "slow"
    if query_p99_ms > QUERY_P99_MS or short:
        return "harness"
    if dollars > line:
        return "harness" if ingest_bound else "reprice"
    return "pass"


async def phase[T](work: Awaitable[T]) -> tuple[T, float, float]:
    """`work`'s result, its wall seconds and the share of them this process spent on its
    CPU."""
    wall, cpu = time.perf_counter(), time.process_time()
    result = await work
    seconds = time.perf_counter() - wall
    return result, seconds, (time.process_time() - cpu) / seconds


async def settle(tasks: Sequence[asyncio.Task[None]]) -> None:
    """Cancel whichever of `tasks` still run and wait until every one has ended, so no call
    of a failed phase outlives it. Their errors are dropped here: the phase's own gather has
    already raised the first."""
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


async def ingest(embedder: CompatibleEmbedder, inputs: Sequence[str], load: Load) -> int:
    """Send `inputs` once in batch calls, `load.concurrency` in flight and no query beside
    them, so the server's queue stays full; the vectors the calls returned."""
    batches = [list(inputs[i : i + load.batch]) for i in range(0, len(inputs), load.batch)]
    pending = iter(enumerate(batches, 1))  # each caller takes the next batch
    answered = 0

    async def call() -> None:
        nonlocal answered
        for n, batch in pending:
            vectors = await embedder.embed_many(batch)
            answered += len(vectors)
            if n % PROGRESS == 0:
                print(f"embedded {n} of {len(batches)} batches", file=sys.stderr)

    callers = [asyncio.create_task(call()) for _ in range(load.concurrency)]
    try:
        await asyncio.gather(*callers)
    finally:
        await settle(callers)
    return answered


async def ask(
    embedder: CompatibleEmbedder, queries: Sequence[str], load: Load
) -> tuple[list[float], float]:
    """Time `load.queries` single-text embeds with no batch call in flight, sent at random
    gaps that average 1 / `load.queries_a_second` seconds, as searches arrive: each one's
    milliseconds to its vector, and the queries a second sent, over the seconds until the
    last one went."""
    draws = random.Random(0)  # the same arrivals every run
    gaps = [draws.expovariate(1.0) for _ in range(load.queries)]
    scale = load.queries / load.queries_a_second / sum(gaps)  # their mean is 1 / the rate
    query_ms: list[float] = []

    async def one(text: str) -> None:
        start = time.perf_counter()
        await embedder.embed(text)
        query_ms.append((time.perf_counter() - start) * 1000)

    loop = asyncio.get_running_loop()
    began = due = loop.time()
    asked: list[asyncio.Task[None]] = []
    try:
        for gap, text in zip(gaps, itertools.cycle(queries), strict=False):
            # Each query is due at a time counted from the start, so a late wakeup delays
            # that query alone rather than every one after it.
            due += gap * scale
            await asyncio.sleep(max(0.0, due - loop.time()))
            asked.append(asyncio.create_task(one(text)))
        offered = load.queries / (loop.time() - began)
        await asyncio.gather(*asked)
    finally:
        await settle(asked)
    return query_ms, offered


async def measure(
    embedder: CompatibleEmbedder, inputs: Sequence[str], queries: Sequence[str], load: Load
) -> Run:
    """The batch calls, then the queries, as the deployment's own calls. A query sent while
    batch calls keep the server's queue full waits behind every input queued before it, so
    the queries go once the queue is empty, as on a replica that serves only queries."""
    with customer.system():
        with cost_accumulator.isolated_op() as spent:
            answered, seconds, ingest_cpu = await phase(ingest(embedder, inputs, load))
        (query_ms, offered), _, query_cpu = await phase(ask(embedder, queries, load))
    tokens = sum(embedder.count_tokens(text) for text in inputs)
    return Run(
        seconds=seconds,
        inputs=len(inputs),
        answered=answered,
        tokens=tokens,
        endpoint_tokens=spent.embed_tokens,
        query_ms=query_ms,
        offered=offered,
        ingest_cpu_share=ingest_cpu,
        query_cpu_share=query_cpu,
    )


def report(run: Run, args: argparse.Namespace, instrument: dict[str, Any]) -> dict[str, Any]:
    """The run's report: what it sent to, its load, its metrics, whether it answered every
    window and query (`correct`) and, on a GPU, its verdict."""
    p99 = percentile(run.query_ms, 0.99)
    metrics: dict[str, Any] = {
        "seconds": round(run.seconds, 3),
        "inputs": run.inputs,
        "tokens": run.tokens,
        "endpoint_tokens": run.endpoint_tokens or None,
        "tokens_a_second": round(run.tokens / run.seconds, 1),
        "queries": len(run.query_ms),
        "queries_a_second_offered": round(run.offered, 2),
        "query_p50_ms": round(percentile(run.query_ms, 0.5), 2),
        "query_p99_ms": round(p99, 2),
        "ingest_cpu_share": round(run.ingest_cpu_share, 3),
        "query_cpu_share": round(run.query_cpu_share, 3),
    }
    result = {
        "instrument": instrument,
        "params": {
            "concurrency": args.concurrency,
            "batch": args.batch,
            "queries": args.queries,
            "queries_a_second": args.queries_a_second,
        },
        "metrics": metrics,
        "correct": run.answered == run.inputs and len(run.query_ms) == args.queries,
        "verdict": None,
    }
    if args.gpus == 0:
        return result
    dollars = dollars_a_million(run.tokens / run.seconds, args.gpu_hour_usd)
    provider = cost_accumulator.embed_cost_usd(args.provider_model, 1_000_000)
    metrics["dollars_a_million"] = dollars
    outcome = verdict(
        dollars,
        p99,
        line=args.line_usd,
        provider=provider,
        ingest_bound=run.ingest_cpu_share > HARNESS_CPU_SHARE,
        query_bound=run.query_cpu_share > HARNESS_CPU_SHARE,
        short=run.offered < OFFERED_SHARE * args.queries_a_second,
    )
    result["verdict"] = {
        "outcome": outcome,
        "gpu_hour_usd": args.gpu_hour_usd,
        "line_usd": args.line_usd,
        "provider_model": args.provider_model,
        "provider_usd": provider,
        "query_p99_line_ms": QUERY_P99_MS,
        "harness_cpu_share_line": HARNESS_CPU_SHARE,
        "offered_share_line": OFFERED_SHARE,
    }
    return result


OUTCOMES = {
    "pass": "passes: at or below the line, with the query p99 within its budget",
    "provider": "fails: it costs more a million tokens than {provider_model}, so content's "
    "default embedder stays the provider",
    "slow": "fails: the query p99 is above {query_p99_line_ms:g} ms",
    "reprice": "misses the line but costs less than {provider_model}, with the query p99 "
    "within its budget: the self-hosted cost line is repriced at the measured figure",
    "harness": "gives no verdict: a figure that decides it may be the harness's, from a phase "
    "that kept the harness's CPU busy more than {harness_cpu_share_line:.0%} of its time or "
    "from queries sent below {offered_share_line:.0%} of the asked rate; run it again from a "
    "faster core",
}
# A reprice is no failure: the self-hosted model stays and only its cost line changes.
EXIT_CODES = {"pass": 0, "provider": 1, "slow": 1, "harness": 3, "reprice": 4}


def finish(result: dict[str, Any], out: Path | None) -> int:
    """Write the report to `out`, print it and its outcome; return 0 for a CPU run that
    answered every input, else the GPU outcome's code in `EXIT_CODES`."""
    if out:
        out.write_text(json.dumps(result, indent=1) + "\n")
    print(json.dumps(result, indent=1))
    judged = result["verdict"]
    if judged is None:
        print("a CPU run checks correctness only: no verdict", file=sys.stderr)
        return 0
    outcome = judged["outcome"]
    print(OUTCOMES[outcome].format(**judged), file=sys.stderr)
    return EXIT_CODES[outcome]


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    ap.add_argument("--data", type=Path, required=True, help="a BEIR dataset directory")
    ap.add_argument("--windows", type=int, help="send only the corpus's first N windows")
    ap.add_argument("--parameters", type=float, required=True, help="the model's parameter count")
    ap.add_argument(
        "--batch-tokens", type=int, required=True, help="the server's --max-batch-tokens"
    )
    ap.add_argument(
        "--gpus", type=int, required=True, help="1, the GPU serving the endpoint, or 0, a CPU run"
    )
    ap.add_argument("--gpu-hour-usd", type=float, help="a GPU hour's price in the cost model")
    ap.add_argument(
        "--line-usd", type=float, help="the dollars a million tokens the embedder must reach"
    )
    ap.add_argument(
        "--provider-model", help=f"the provider model it beats (default {PROVIDER_SMALL})"
    )
    ap.add_argument("--concurrency", type=int, default=16, help="batch calls in flight")
    ap.add_argument(
        "--batch",
        type=int,
        default=CompatibleEmbedder.REQUEST_INPUTS,
        help="window inputs a batch call, at most the client's inputs a request",
    )
    ap.add_argument("--queries", type=int, default=1000, help="single-text embeds to time")
    ap.add_argument(
        "--queries-a-second",
        type=float,
        required=True,
        help="the peak searches a second the server that embeds queries takes",
    )
    ap.add_argument("--out", type=Path, help="write the report as JSON")
    args = ap.parse_args(argv)
    if args.gpus not in (0, 1):
        ap.error("--gpus takes 0, a CPU run, or 1: one server on one GPU, as the chart runs it")
    positive = {
        "--parameters": args.parameters,
        "--batch-tokens": args.batch_tokens,
        "--concurrency": args.concurrency,
        "--queries": args.queries,
        "--queries-a-second": args.queries_a_second,
    }
    if args.windows is not None:
        positive["--windows"] = args.windows
    for flag, value in positive.items():
        if value <= 0:
            ap.error(f"{flag} takes a value above 0")
    if not 0 < args.batch <= CompatibleEmbedder.REQUEST_INPUTS:
        ap.error(f"--batch takes 1 to {CompatibleEmbedder.REQUEST_INPUTS}, one request")
    priced = {
        "--gpu-hour-usd": args.gpu_hour_usd,
        "--line-usd": args.line_usd,
        "--provider-model": args.provider_model,
    }
    if args.gpus == 0:
        given = [flag for flag, value in priced.items() if value is not None]
        if given:
            ap.error(f"a CPU run (--gpus 0) prices nothing, so {', '.join(given)} would be ignored")
        return args
    if not all(usd is not None and usd > 0 for usd in (args.gpu_hour_usd, args.line_usd)):
        ap.error("a GPU run needs --gpu-hour-usd and --line-usd, each above 0")
    args.provider_model = args.provider_model or PROVIDER_SMALL
    if not cost_accumulator.is_priced_for(args.provider_model, embedding=True):
        ap.error(f"--provider-model {args.provider_model!r} has no price in Loom's table")
    return args


def refuse(message: str) -> NoReturn:
    """Refuse the run before it sends anything: exit `REFUSED`, as argparse does, never a
    failed gate's 1."""
    print(message, file=sys.stderr)
    raise SystemExit(REFUSED)


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    context = settings.content_embedding_max_input_tokens
    if args.gpus and not context:
        refuse(
            "a GPU run needs LOOM_CONTENT_EMBEDDING_MAX_INPUT_TOKENS, the model's context, as "
            "a deployment sets it: without it the server cuts a longer window that Loom "
            "still counts in full"
        )
    try:
        embedder = content_embedder(settings.content_model())
    except ValueError as e:
        refuse(f"the content settings name no usable endpoint: {e}")
    if not isinstance(embedder, CompatibleEmbedder):
        refuse(
            "content embeds with the embedding provider's prefix: set "
            "LOOM_CONTENT_EMBEDDING_PROVIDER=compatible and the endpoint's URL and model"
        )
    try:
        docs, queries, _ = beir_knowledge.load(args.data)
    except SystemExit as e:  # the shared loader refuses a dataset with no judged test query
        refuse(str(e.code))
    windows = prefix_dims.windows(docs, embedder)[: args.windows]
    inputs = [w["input"] for w in windows]
    if not inputs:
        refuse(
            f"{args.data}: no passage in corpus.jsonl has a title or text, so the run has no "
            "window to send"
        )
    load = Load(
        concurrency=args.concurrency,
        batch=args.batch,
        queries=args.queries,
        queries_a_second=args.queries_a_second,
    )

    async def run() -> Run:
        try:
            return await measure(embedder, inputs, list(queries.values()), load)
        finally:
            await aclose()  # the shared client is bound to this event loop

    measured = asyncio.run(run())
    instrument = {
        "model": embedder.model_name,
        "dims": embedder.dim,
        "parameters": int(args.parameters),
        "batch_tokens": args.batch_tokens,
        "content_embedding_max_input_tokens": context,
        "gpus": args.gpus,
        "dataset": args.data.name,
        "corpus": digest(docs),
        "windows": len(inputs),
    }
    return finish(report(measured, args, instrument), args.out)


if __name__ == "__main__":
    sys.exit(main())
