"""Reranker latency profile: how long a rerank endpoint of the common shape takes to order
a knowledge search's head, at fixed head sizes, as the rows of the measured CPU profile
in `docs/operations/reranker.md`.

The protocol: each query of `--queries` is searched once through `knowledge.search` in a
namespace the token reads, at the largest head, unreranked, before sections collapse and
with no literal pass (`fetch_heads`). Each hit becomes an excerpt by the search's own
function (`rerank_excerpt`): the title and section breadcrumb as its context, then its
text, cut at `--excerpt-chars`. The harness cannot read the deployment's settings, so a
deployment whose `LOOM_KNOWLEDGE_SEARCH_RERANK_EXCERPT_CHARS` is not the default passes
it as `--excerpt-chars`. Then, per head, every query with at least that many hits sends
its first `head` excerpts straight to the endpoint in the common shape's body
(`common_shape_body`), shortest first as the search sends them, after `--warm` calls
that are not counted. A row is the head's p50 and p95 by nearest rank over
the measured calls, the pairs a second (head × calls ÷ wall seconds), the timeout the
page's rule gives (1.5 × p95, rounded up to 10 ms), and the largest head `--budget-s`
allows at that rate.

    export LOOM_RERANK_PROFILE_URL=https://reranker:8443/rerank
    export LOOM_RERANK_PROFILE_TOKEN='<token>'
    PYTHONPATH=$PWD .venv/bin/python bench/rerank_profile.py --org dev --namespace docs \\
        --queries queries.txt --label "small English cross-encoder" --params-m 22 \\
        --precision int8 --cores 16 --placement dedicated --heads 20,30,40 --markdown

The endpoint's URL comes from the environment (`--url-env`), with no credential, query
or fragment, which the search's settings refuse too; a token goes in `--token-env` and
is sent as `Authorization: Bearer`, never printed. The run sends the namespace's titles,
breadcrumbs and text to that endpoint and does not know whether the namespace is
restricted, so it refuses an endpoint off loopback over plain HTTP or with no token,
which a search refuses for a restricted namespace's hits, unless `--allow-insecure` is
given: give it only for a namespace whose content may go there. `--queries` is a BEIR
`queries.jsonl` (each line's `text`) or one query per line, `#` lines skipped. The
model, size, precision, cores and placement are recorded as given, never measured: run
on the node Loom's servers run on, so the network hop counts, with the endpoint held to
`--cores` by its container's CPU limit. A row needs at least 100 queries with that many
hits, which every head is checked for before the first call, and one failed call fails
the run: a failed call is not a latency. Calls are not cut at the search's timeout: a
call past 60 s fails.

The run writes nothing and calls no LLM and no builtin reranker: only the endpoint under
test scores, and each fetch embeds its query with the deployment's embedder, once per
query. It prints the instrument, with the `--budget-s` each row's `budget_head` is read
against, and one JSON row per head; `--out` writes the same JSON, timings and counts
only, never a query or an excerpt; `--markdown` prints the rows in the page's columns.
The instrument's `machine`, `cpu_count` and 1-minute load before and after the measured
calls are those of the node the harness runs on: the load shows a dedicated endpoint
idle only when the endpoint shares that node, so read a separate endpoint node's load
there.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import platform
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Final, Literal, get_args

import httpx

from bench._http import post_json
from bench.bench_namespaces import SyncPost
from bench.scale_load import nearest_rank
from server.core.hosts import is_loopback_host
from server.knowledge.domain.chunking import chunk_context, rerank_excerpt
from server.knowledge.domain.section_split import SEPARATOR
from server.llm.endpoint_posture import posture
from server.memory.app.rerank import common_shape_body
from server.settings import Settings
from server.settings.catalog import (
    RERANK_URL_CARRIES,
    lower_bound,
    rerank_url_fault,
    upper_bound,
    url_host,
)

COLUMNS: Final = (
    "Model",
    "Parameters",
    "Precision",
    "Cores",
    "Placement",
    "Head",
    "Concurrency",
    "Queries",
    "p50 ms",
    "p95 ms",
    "Pairs/s",
    "Timeout s",
)
MIN_QUERIES: Final = 100  # fewer calls give no p95 worth a timeout
DEFAULT_HEADS: Final = (20, 30, 40)
# The heads and excerpt lengths a search's settings take
HEAD_MIN: Final = lower_bound(Settings, "knowledge_search_rerank_top")
HEAD_MAX: Final = upper_bound(Settings, "knowledge_search_rerank_top")
_EXCERPT = "knowledge_search_rerank_excerpt_chars"
EXCERPT_MIN: Final = lower_bound(Settings, _EXCERPT)
EXCERPT_MAX: Final = upper_bound(Settings, _EXCERPT)
Placement = Literal["dedicated", "shared"]
PLACEMENTS: Final[tuple[Placement, ...]] = get_args(Placement)
URL_ENV: Final = "LOOM_RERANK_PROFILE_URL"
TOKEN_ENV: Final = "LOOM_RERANK_PROFILE_TOKEN"
# not a setting: a measured call is never cut short of its whole latency
_ENDPOINT_TIMEOUT: Final = httpx.Timeout(connect=2.0, read=60.0, write=10.0, pool=10.0)
_SEARCH = "/v1/knowledge.search"


@dataclass(frozen=True, slots=True)
class Instrument:
    """What a profile measured: the model class and node as given, and the node the
    harness ran on (`machine`, `cpu_count`, the load), which is the endpoint's only when
    the endpoint shares it."""

    model: str  # a class description, never a product name
    params_m: int
    precision: str
    cores: int
    placement: Placement
    concurrency: int
    excerpt_chars: int
    warm: int
    budget_s: float  # what each row's `budget_head` is read against
    machine: str
    cpu_count: int
    load_1m_start: float
    load_1m_end: float


@dataclass(frozen=True, slots=True)
class HeadRow:
    """One head's measurement."""

    head: int
    queries: int
    skipped: int  # queries with fewer than `head` hits
    p50_ms: int
    p95_ms: int
    pairs_per_s: int
    timeout_s: float
    budget_head: int  # the head `--budget-s` allows at `pairs_per_s`


def timeout_for(p95_ms: int) -> float:
    """The timeout the page's rule gives a p95, in seconds: 1.5 × p95, rounded up to
    10 ms."""
    return math.ceil(3 * p95_ms / 20) / 100


def read_queries(path: Path) -> list[str]:
    """The queries of `path`: each line's `text` in a `.jsonl` file (a BEIR queries file),
    else one query a line; blank lines and lines starting with `#` are skipped."""
    lines = [line.strip() for line in path.read_text(encoding="utf-8").splitlines()]
    if path.suffix == ".jsonl":
        return [json.loads(line)["text"] for line in lines if line]
    return [line for line in lines if line and not line.startswith("#")]


def excerpts(hits: Sequence[Mapping[str, Any]], chars: int) -> list[str]:
    """What a search sends its reranker of each hit (`rerank_excerpt`), from what the hit
    serves: its title and breadcrumb, then its text. A hit serves no document
    description, so the excerpt leaves that out."""
    return [
        rerank_excerpt(
            chunk_context(h["title"], "", SEPARATOR.join(h["section_path"])),
            h["content"],
            chars,
        )
        for h in hits
    ]


def fetch_heads(
    post: SyncPost, org: str, namespace: str, queries: Sequence[str], head: int, chars: int
) -> list[list[str]]:
    """Each query's first `head` served hits as rerank excerpts, fetched unreranked
    (`rerank: "none"`, so a deployment's default reranker does not run during the fetch),
    before sections collapse (the reranker reads chunks) and with no literal pass
    (`literal: "off"`). SystemExit when the server ignored a field, so the fetch did not
    run as sent.

    The fetch reads the vector index wherever a search reranking that head does
    (`page_rows`): from a head of 15 it asks the legs for the same rows as that search;
    below 15 it asks for fewer, since a search that folds sections asks for three times
    the default `top_k`. The fetched head is the served order, which can differ from the
    head a search reranks by two kinds of hit. The served order moves noise sections
    below the last close hit, and a search reranks its head before that move. The served
    order also holds the identifier matches that a `search.query` section's literal pass
    pins ahead of its head and never sends. Either kind is a passage of the namespace,
    cut as any other."""
    out = []
    for query in queries:
        answer = post(
            _SEARCH,
            {
                "org": org,
                "namespace": namespace,
                "namespace_scope": "this",
                "query": query,
                "top_k": head,
                "rerank": "none",
                "collapse_sections": False,
                "literal": "off",
            },
        )
        if ignored := answer.get("ignored_args"):
            raise SystemExit(f"knowledge.search ignored {ignored}: the fetch did not run as sent")
        out.append(excerpts(answer["results"], chars))
    return out


async def _ok(client: httpx.AsyncClient, url: str, body: dict[str, Any]) -> bool:
    """Whether the endpoint answered `body` with an order: a 200 holding a `results` list."""
    try:
        r = await client.post(url, json=body)
        payload = r.json() if r.status_code == 200 else None
    except (httpx.HTTPError, ValueError):
        return False
    return isinstance(payload, dict) and isinstance(payload.get("results"), list)


async def time_head(
    client: httpx.AsyncClient,
    url: str,
    batches: Sequence[tuple[str, list[str]]],
    head: int,
    *,
    concurrency: int,
    warm: int,
    budget_s: float,
    skipped: int,
    clock: Callable[[], float] = time.monotonic,
) -> HeadRow:
    """One row: each of `batches` (a query and its `head` excerpts) posted once,
    `concurrency` at a time, after the first `warm` are posted one at a time and not
    counted; `skipped` is the queries left out for too few hits. SystemExit when a call
    failed."""
    bodies = [common_shape_body(query, docs)[0] for query, docs in batches]
    failed = 0
    for body in bodies[:warm]:
        failed += not await _ok(client, url, body)
    latencies: list[float] = []
    gate = asyncio.Semaphore(concurrency)

    async def measured(body: dict[str, Any]) -> bool:
        async with gate:
            start = clock()
            ok = await _ok(client, url, body)
            latencies.append((clock() - start) * 1000)
            return ok

    t0 = clock()
    failed += sum(not ok for ok in await asyncio.gather(*map(measured, bodies)))
    wall = clock() - t0
    if failed:
        raise SystemExit(
            f"{failed} of {len(bodies) + min(warm, len(bodies))} calls at head {head} failed: "
            "a failed call is not a latency"
        )
    p95 = round(nearest_rank(latencies, 0.95))
    pairs = round(head * len(bodies) / wall)
    return HeadRow(
        head=head,
        queries=len(bodies),
        skipped=skipped,
        p50_ms=round(nearest_rank(latencies, 0.50)),
        p95_ms=p95,
        pairs_per_s=pairs,
        timeout_s=timeout_for(p95),
        budget_head=math.floor(budget_s * pairs),
    )


def markdown_row(inst: Instrument, row: HeadRow) -> str:
    """`row` as a line of the page's measured CPU profile, its cells in `COLUMNS` order."""
    cells = (
        inst.model,
        f"{inst.params_m}M",
        inst.precision,
        inst.cores,
        inst.placement,
        row.head,
        inst.concurrency,
        row.queries,
        row.p50_ms,
        row.p95_ms,
        row.pairs_per_s,
        f"{row.timeout_s:g}",
    )
    return "| " + " | ".join(map(str, cells)) + " |"


def _heads(raw: str) -> list[int]:
    try:
        heads = sorted({int(h) for h in raw.split(",")})
    except ValueError:
        raise argparse.ArgumentTypeError(
            f"{raw!r} is not a comma-separated list of heads"
        ) from None
    if not heads or not all(HEAD_MIN <= h <= HEAD_MAX for h in heads):
        raise argparse.ArgumentTypeError(f"each head is {HEAD_MIN} to {HEAD_MAX}")
    return heads


def _endpoint(url_env: str, token_env: str, *, insecure: bool) -> tuple[str, dict[str, str]]:
    """The endpoint's URL and the header its token rides in. SystemExit, naming the
    variable and never the URL, when the URL is unset or `rerank_url_fault` refuses it,
    or, unless `insecure`, when it is off loopback and plain HTTP or has no token: a
    search refuses such an endpoint a restricted namespace's hits, and the run cannot
    tell whether its namespace is restricted."""
    url = os.environ.get(url_env, "")
    if not url:
        raise SystemExit(f"set {url_env} to the endpoint URL")
    if fault := rerank_url_fault(url):
        hint = f": a token goes in {token_env}" if fault == RERANK_URL_CARRIES else ""
        raise SystemExit(f"{url_env} {fault}{hint}")
    token = os.environ.get(token_env, "")
    seen = posture(url, keyed=bool(token))
    if seen != "ok" and not insecure and not is_loopback_host(url_host(url)):
        how = "is plain HTTP" if seen == "plain_http" else f"has no token in {token_env}"
        raise SystemExit(
            f"{url_env} {how} off loopback, which a search refuses for a restricted "
            "namespace's hits: pass --allow-insecure only for a namespace whose content may "
            "go there"
        )
    return url, {"Authorization": f"Bearer {token}"} if token else {}


def refuse_short_heads(
    fetched: Sequence[tuple[str, list[str]]], heads: Sequence[int], min_queries: int
) -> None:
    """SystemExit naming each head fewer than `min_queries` queries fill, before any call:
    a head found short only once the smaller ones are timed would waste their calls."""
    filled = {h: sum(len(ex) >= h for _, ex in fetched) for h in heads}
    short = [f"head {h}: {n} queries have {h} hits" for h, n in filled.items() if n < min_queries]
    if short:
        raise SystemExit(f"{'; '.join(short)}; a row needs {min_queries}")


async def _time_heads(
    url: str,
    headers: dict[str, str],
    fetched: list[tuple[str, list[str]]],
    args: argparse.Namespace,
) -> list[HeadRow]:
    """A row per head of `args.heads`, ascending, over the queries with that many hits."""
    rows = []
    async with httpx.AsyncClient(
        headers=headers, timeout=_ENDPOINT_TIMEOUT, follow_redirects=False
    ) as client:
        for head in args.heads:
            batches = [(q, ex[:head]) for q, ex in fetched if len(ex) >= head]
            print(f"head {head}: {len(batches)} queries", file=sys.stderr)
            rows.append(
                await time_head(
                    client,
                    url,
                    batches,
                    head,
                    concurrency=args.concurrency,
                    warm=args.warm,
                    budget_s=args.budget_s,
                    skipped=len(fetched) - len(batches),
                )
            )
    return rows


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    ap.add_argument("--base-url", default=os.environ.get("LOOM_BASE_URL", "http://localhost:7777"))
    ap.add_argument("--token", default=os.environ.get("LOOM_API_KEY", ""))
    ap.add_argument("--org", required=True)
    ap.add_argument(
        "--namespace", required=True, help="a namespace the token reads; nothing is written"
    )
    ap.add_argument("--queries", type=Path, required=True, help="queries.jsonl or one a line")
    ap.add_argument("--url-env", default=URL_ENV, help="the variable holding the endpoint URL")
    ap.add_argument("--token-env", default=TOKEN_ENV, help="the variable holding its token")
    ap.add_argument(
        "--allow-insecure",
        action="store_true",
        help="send the namespace's excerpts to a plain-HTTP or tokenless endpoint off loopback",
    )
    ap.add_argument("--label", required=True, help="the model class, never a product name")
    ap.add_argument("--params-m", type=int, required=True, help="parameters, in millions")
    ap.add_argument("--precision", required=True, help="such as int8 or fp32")
    ap.add_argument("--cores", type=int, required=True, help="the endpoint's CPU limit")
    ap.add_argument("--placement", choices=PLACEMENTS, required=True)
    ap.add_argument(
        "--heads",
        type=_heads,
        default=list(DEFAULT_HEADS),
        help=f"comma-separated, each {HEAD_MIN}-{HEAD_MAX}",
    )
    ap.add_argument(
        "--excerpt-chars",
        type=int,
        default=Settings.model_fields[_EXCERPT].default,
        help=f"the deployment's LOOM_{_EXCERPT.upper()} (default %(default)s), "
        f"{EXCERPT_MIN}-{EXCERPT_MAX}",
    )
    ap.add_argument("--concurrency", type=int, default=1)
    ap.add_argument("--warm", type=int, default=5, help="uncounted calls before each head")
    ap.add_argument("--budget-s", type=float, default=1.0, help="the rerank's share of a search")
    ap.add_argument("--min-queries", type=int, default=MIN_QUERIES)
    ap.add_argument("--out", type=Path, help="write the instrument and rows as JSON")
    ap.add_argument("--markdown", action="store_true", help="print the rows as table lines")
    args = ap.parse_args(argv)
    if args.min_queries < MIN_QUERIES:
        ap.error(f"--min-queries is at least {MIN_QUERIES}")
    if args.concurrency < 1:
        ap.error("--concurrency is at least 1")
    if args.warm < 0:
        ap.error("--warm is at least 0")
    if args.budget_s <= 0:
        ap.error("--budget-s is above 0")
    if not EXCERPT_MIN <= args.excerpt_chars <= EXCERPT_MAX:
        ap.error(f"--excerpt-chars is {EXCERPT_MIN} to {EXCERPT_MAX}")
    url, endpoint_headers = _endpoint(args.url_env, args.token_env, insecure=args.allow_insecure)
    queries = read_queries(args.queries)
    if len(queries) < args.min_queries:
        raise SystemExit(f"{len(queries)} queries: a row needs at least {args.min_queries}")

    base = args.base_url.rstrip("/")
    with httpx.Client() as client:

        def post(path: str, body: dict[str, Any]) -> Any:
            return post_json(
                client, f"{base}{path}", body, token=args.token, attempts=3, timeout_s=120.0
            )

        found = fetch_heads(
            post, args.org, args.namespace, queries, max(args.heads), args.excerpt_chars
        )
    fetched = list(zip(queries, found, strict=True))
    refuse_short_heads(fetched, args.heads, args.min_queries)
    load_start = os.getloadavg()[0]
    rows = asyncio.run(_time_heads(url, endpoint_headers, fetched, args))
    inst = Instrument(
        model=args.label,
        params_m=args.params_m,
        precision=args.precision,
        cores=args.cores,
        placement=args.placement,
        concurrency=args.concurrency,
        excerpt_chars=args.excerpt_chars,
        warm=args.warm,
        budget_s=args.budget_s,
        machine=platform.machine(),
        cpu_count=os.cpu_count() or 0,
        load_1m_start=round(load_start, 2),
        load_1m_end=round(os.getloadavg()[0], 2),
    )
    report = {"instrument": asdict(inst), "rows": [asdict(r) for r in rows]}
    if args.out:
        args.out.write_text(json.dumps(report, indent=1) + "\n")
    print(json.dumps(report, indent=1))
    if args.markdown:
        print("\n".join(markdown_row(inst, r) for r in rows))
    return 0


if __name__ == "__main__":
    sys.exit(main())
