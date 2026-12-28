"""What a self-hosted content embedder costs a million tokens on its GPU, and how fast it
embeds a search's query while it embeds documents: the check a model passes, beside the
answer-quality comparison, before content namespaces embed with it by default
(docs/architecture/content-shards.md#the-content-embedder).

It sends to the endpoint the content settings name (`LOOM_CONTENT_EMBEDDING_PROVIDER`
`compatible`, `LOOM_CONTENT_EMBEDDING_BASE_URL`, `LOOM_CONTENT_EMBEDDING_MODEL` and
`LOOM_CONTENT_EMBEDDING_API_KEY`), such as the chart's `contentEmbedder`, through the client
content embedding builds (`server.embedding.content.content_embedder`), as the deployment's
own calls, which no cache serves. A BEIR dataset (`beir_knowledge.py --fetch`), or a corpus
in its shape, is cut into the windows a write cuts (`prefix_dims.windows`), held in memory,
and each window is sent once under a mixed load:

- ingest: `--concurrency` batch calls (`embed_many`) in flight, each one request of
  `--batch` window inputs;
- queries: the dataset's test queries in turn, one single-text embed (`embed`) started every
  1 / `--queries-a-second` seconds while ingest runs, each timed from its call to its
  vector.

Tokens are Loom's count of every text sent (`count_tokens`, cl100k), the unit the provider
bills and Loom sizes a corpus in, so a dollar figure compares with the provider's for the
same text; the endpoint's own count, from its answers' usage, is reported beside it. Tokens
a second is that count over the run's wall time, and a GPU's share of it that over `--gpus`.
Dollars a million tokens prices a GPU hour at `--gpu-hour-usd`. The verdict, in this order:

- `provider`: above the provider's small model's price in Loom's table (`--provider-model`),
  so content's default embedder stays the provider;
- `slow`: a query p99 above `QUERY_P99_MS`;
- `reprice`: above `--line-usd` a million tokens, so the self-hosted cost line is repriced
  at the measured figure;
- `pass`: at or below the line, with the query p99 at or below `QUERY_P99_MS`.

The GPU's price and the line come from the cost model, which is revised apart from this
code, so the command names both. The parameter count and the server's batch tokens (its
`--max-batch-tokens`) are the operator's to state, and the report records them. `--gpus 0`
is a CPU run: it checks that the endpoint answers every input and that the harness counts
and times them, and gives no verdict, since a CPU's rate says nothing of a GPU's. The rate
is a steady one, so a sample of the corpus that keeps the GPU busy for some minutes measures
it. A CPU serves a light load:

    PYTHONPATH=$PWD .venv/bin/python bench/embedder_cost.py --data bench/datasets/beir/scifact \\
        --parameters 3.35e8 --batch-tokens 16384 --gpus 0 --windows 60 --concurrency 1 \\
        --batch 4 --queries-a-second 0.5

Exit 0 when a GPU run passes or a CPU run answered every input, else 1.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import itertools
import json
import math
import sys
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any, NamedTuple

from bench import beir_knowledge, prefix_dims
from bench.knowledge_retrieval import digest
from server.clients._http import aclose
from server.embedding.compatible import CompatibleEmbedder
from server.embedding.content import content_embedder
from server.llm import customer
from server.observability import cost_accumulator

# The query embed's share of a search's latency budget.
QUERY_P99_MS = 30.0
PROVIDER_SMALL = "text-embedding-3-small"
PROGRESS = 1000  # batches between two progress lines


class Load(NamedTuple):
    concurrency: int  # batch calls in flight
    batch: int  # window inputs a batch call
    queries_a_second: float


class Run(NamedTuple):
    seconds: float
    inputs: int  # window inputs embedded
    tokens: int  # Loom's count of every text sent
    endpoint_tokens: int  # the endpoint's count, 0 when its answers carry no usage
    query_ms: list[float]  # each query's time to its vector


def percentile(values: Sequence[float], q: float) -> float:
    """The nearest-rank `q` quantile: the smallest value that a `q` share of `values` is
    at or below, so the p99 of fewer than 100 values is their largest."""
    ranked = sorted(values)
    return ranked[max(0, math.ceil(q * len(ranked)) - 1)]


def dollars_a_million(tokens_a_second_a_gpu: float, gpu_hour_usd: float) -> float:
    """What a million tokens cost on a GPU that embeds `tokens_a_second_a_gpu` and costs
    `gpu_hour_usd` an hour."""
    return gpu_hour_usd / (tokens_a_second_a_gpu * 3600) * 1_000_000


def verdict(dollars: float, query_p99_ms: float, *, line: float, provider: float) -> str:
    """`provider` above the provider's price a million tokens, else `slow` with a query p99
    above `QUERY_P99_MS`, else `reprice` above `line`, else `pass`."""
    if dollars > provider:
        return "provider"
    if query_p99_ms > QUERY_P99_MS:
        return "slow"
    return "reprice" if dollars > line else "pass"


async def measure(
    embedder: CompatibleEmbedder, inputs: Sequence[str], queries: Sequence[str], mix: Load
) -> Run:
    """Send `inputs` once in batch calls and `queries` one at a time while they go, as the
    deployment's own calls."""
    batches = [list(inputs[i : i + mix.batch]) for i in range(0, len(inputs), mix.batch)]
    counts = {text: embedder.count_tokens(text) for text in {*inputs, *queries}}
    tokens = sum(counts[text] for text in inputs)
    query_ms: list[float] = []
    ingested = asyncio.Event()
    pending = iter(enumerate(batches, 1))  # each worker takes the next batch

    async def ingest() -> None:
        for n, batch in pending:
            await embedder.embed_many(batch)
            if n % PROGRESS == 0:
                print(f"embedded {n} of {len(batches)} batches", file=sys.stderr)

    async def ask(text: str) -> None:
        start = time.perf_counter()
        await embedder.embed(text)
        query_ms.append((time.perf_counter() - start) * 1000)

    async def ask_while_ingesting() -> None:
        nonlocal tokens
        asked: list[asyncio.Task[None]] = []
        for text in itertools.cycle(queries):
            asked.append(asyncio.create_task(ask(text)))
            tokens += counts[text]
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(ingested.wait(), 1 / mix.queries_a_second)
            if ingested.is_set():
                break
        await asyncio.gather(*asked)

    async def ingest_all() -> None:
        try:
            await asyncio.gather(*(ingest() for _ in range(mix.concurrency)))
        finally:
            ingested.set()

    with customer.system(), cost_accumulator.isolated_op() as spent:
        start = time.perf_counter()
        await asyncio.gather(ingest_all(), ask_while_ingesting())
        seconds = time.perf_counter() - start
    return Run(seconds, len(inputs), tokens, spent.embed_tokens, query_ms)


def report(run: Run, args: argparse.Namespace, instrument: dict[str, Any]) -> dict[str, Any]:
    """The run's report: what it sent to, its load, its metrics and, on a GPU, its
    verdict."""
    p99 = percentile(run.query_ms, 0.99)
    metrics: dict[str, Any] = {
        "seconds": round(run.seconds, 3),
        "inputs": run.inputs,
        "tokens": run.tokens,
        "endpoint_tokens": run.endpoint_tokens or None,
        "tokens_a_second": round(run.tokens / run.seconds, 1),
        "queries": len(run.query_ms),
        "query_p50_ms": round(percentile(run.query_ms, 0.5), 2),
        "query_p99_ms": round(p99, 2),
    }
    found = {
        "instrument": instrument,
        "params": {
            "concurrency": args.concurrency,
            "batch": args.batch,
            "queries_a_second": args.queries_a_second,
        },
        "metrics": metrics,
        "verdict": None,
    }
    if args.gpus == 0:
        return found
    a_gpu = run.tokens / run.seconds / args.gpus
    dollars = dollars_a_million(a_gpu, args.gpu_hour_usd)
    provider = cost_accumulator.embed_cost_usd(args.provider_model, 1_000_000)
    metrics |= {"tokens_a_second_a_gpu": round(a_gpu, 1), "dollars_a_million": dollars}
    found["verdict"] = {
        "outcome": verdict(dollars, p99, line=args.line_usd, provider=provider),
        "gpu_hour_usd": args.gpu_hour_usd,
        "line_usd": args.line_usd,
        "provider_model": args.provider_model,
        "provider_usd": provider,
        "query_p99_line_ms": QUERY_P99_MS,
    }
    return found


OUTCOMES = {
    "pass": "passes: at or below the line, with the query p99 within its budget",
    "provider": "fails: it costs more a million tokens than {provider_model}, so content's "
    "default embedder stays the provider",
    "slow": "fails: the query p99 is above {query_p99_line_ms:g} ms",
    "reprice": "misses the line but costs less than {provider_model}: the self-hosted cost "
    "line is repriced at the measured figure",
}


def finish(found: dict[str, Any], out: Path | None) -> int:
    """Write the report to `out`, print it and its outcome; 0 only when a GPU run passes
    or a CPU run answered every input."""
    if out:
        out.write_text(json.dumps(found, indent=1) + "\n")
    print(json.dumps(found, indent=1))
    judged = found["verdict"]
    if judged is None:
        print("a CPU run checks correctness only: no verdict", file=sys.stderr)
        return 0
    print(OUTCOMES[judged["outcome"]].format(**judged), file=sys.stderr)
    return 0 if judged["outcome"] == "pass" else 1


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    ap.add_argument("--data", type=Path, required=True, help="a BEIR dataset directory")
    ap.add_argument("--windows", type=int, help="send only the corpus's first N windows")
    ap.add_argument("--parameters", type=float, required=True, help="the model's parameter count")
    ap.add_argument(
        "--batch-tokens", type=int, required=True, help="the server's --max-batch-tokens"
    )
    ap.add_argument(
        "--gpus", type=int, required=True, help="GPUs serving the endpoint; 0 is a CPU run"
    )
    ap.add_argument("--gpu-hour-usd", type=float, help="a GPU hour's price in the cost model")
    ap.add_argument(
        "--line-usd", type=float, help="the dollars a million tokens the embedder must reach"
    )
    ap.add_argument("--provider-model", default=PROVIDER_SMALL, help="the provider model it beats")
    ap.add_argument("--concurrency", type=int, default=16, help="batch calls in flight")
    ap.add_argument(
        "--batch",
        type=int,
        default=CompatibleEmbedder.REQUEST_INPUTS,
        help="window inputs a batch call, at most the client's inputs a request",
    )
    ap.add_argument("--queries-a-second", type=float, default=10.0)
    ap.add_argument("--out", type=Path, help="write the report as JSON")
    args = ap.parse_args(argv)
    counts = (args.parameters, args.batch_tokens, args.concurrency, args.queries_a_second)
    if min(counts) <= 0 or args.gpus < 0 or (args.windows is not None and args.windows < 1):
        ap.error("--gpus takes 0 or more; the other counts and the query rate, above 0")
    if not 0 < args.batch <= CompatibleEmbedder.REQUEST_INPUTS:
        ap.error(f"--batch takes 1 to {CompatibleEmbedder.REQUEST_INPUTS}, one request")
    prices = {"--gpu-hour-usd": args.gpu_hour_usd, "--line-usd": args.line_usd}
    given = [flag for flag, usd in prices.items() if usd is not None]
    if args.gpus == 0 and given:
        ap.error(f"a CPU run (--gpus 0) prices nothing, so {', '.join(given)} would be ignored")
    if args.gpus and not all(usd is not None and usd > 0 for usd in prices.values()):
        ap.error("a GPU run needs --gpu-hour-usd and --line-usd, each above 0")
    if args.gpus and not cost_accumulator.is_priced_for(args.provider_model, embedding=True):
        ap.error(f"--provider-model {args.provider_model!r} has no price in Loom's table")
    return args


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        embedder = content_embedder()
    except ValueError as e:
        raise SystemExit(f"the content settings name no endpoint: {e}") from None
    if not isinstance(embedder, CompatibleEmbedder):
        raise SystemExit(
            "content embeds with the embedding provider's prefix: set "
            "LOOM_CONTENT_EMBEDDING_PROVIDER=compatible and the endpoint's URL and model"
        )
    docs, queries, _ = beir_knowledge.load(args.data)
    found = prefix_dims.windows(docs, embedder)[: args.windows]
    inputs = [w["input"] for w in found]
    mix = Load(args.concurrency, args.batch, args.queries_a_second)

    async def run() -> Run:
        try:
            return await measure(embedder, inputs, list(queries.values()), mix)
        finally:
            await aclose()  # the shared client is bound to this event loop

    measured = asyncio.run(run())
    instrument = {
        "model": embedder.model_name,
        "dims": embedder.dim,
        "parameters": int(args.parameters),
        "batch_tokens": args.batch_tokens,
        "gpus": args.gpus,
        "dataset": args.data.name,
        "corpus": digest(docs),
        "windows": len(inputs),
    }
    return finish(report(measured, args, instrument), args.out)


if __name__ == "__main__":
    sys.exit(main())
