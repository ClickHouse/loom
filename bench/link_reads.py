"""knowledge.get with `links`: the time of a links read at depth 1, of a walk over
several hops and of the last page of a walk the node cap cut, against their bars (p95 at
most 300 ms at depth 1, and 1 s for a walk of 3 hops to the default node cap of 2,500
and for a page of one).

The harness seeds a link graph into an isolated deployment: `--docs` documents written
with `knowledge.bulk_add`, spread over `--namespaces` namespaces, and the links between
them inserted into `loom.item_links` as the store's row builder writes them
(`server.knowledge.store.item_links.link_row`), which the end table's view copies. Each
link is owned by its `from` document and points to a document of the same namespace, so
a walk, which looks for a link's other end in the namespaces of the items asserting it,
resolves every link and sees each document's whole degree. Most documents hold 2 to 12
links; `--hubs` of them hold 300 to 5,000, past the hub degree. The graph follows
`--seed`, so a second run with `--skip-seed` reads the same one. Then `knowledge.get`
with `links` is sent open loop, `--rate` calls a second for `--duration-s`, each from a
random document of the first namespace: `--arm depth1` sends `links: {}` and
`--arm walk` sends `links: {depth: 3}`. `--arm walk_last` first follows each page's
`next` of the 3-hop walks from up to `LAST_TRIES` such documents and keeps the call of
the last page of up to `LAST_POOL` walks the node cap cut, then sends those calls. A
page past the first replays the hops before its cursor, reading every node they reached,
so its time grows with how far into the walk it is. Each answered call's wall time is
kept and any other answer is counted as failed. The p95 is judged against the arm's bar
on its 95% interval (`scale_load.bar_verdict`), so too few answers leave it unresolved;
a failed call fails the run, and a loop that started its calls short of `--rate`
(`scale_load.rate_shortfall`) withholds it. The report gives the calls, the failures,
the sends skipped at the in-flight cap, p50 and p95, and the verdict with its reason.
Exit 0 when the bar holds, 1 otherwise, 2 when the setup is refused.

Run it only on request: it writes `--docs` documents and their links. Point it at a
server and a ClickHouse of its own (LOOM_CH_* in the environment, or a dotenv named by
`--env-file`).

    PYTHONPATH=$PWD .venv/bin/python bench/link_reads.py --base-url http://127.0.0.1:7777 \\
        --token "$LOOM_API_KEY" --docs 20000 --arm walk --out link_reads.json
"""

from __future__ import annotations

import argparse
import asyncio
import json
import random
import sys
import time
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final

import httpx

from bench._gate import worst
from bench.scale_load import (
    LoopResult,
    bar_verdict,
    ch_client,
    harness_env,
    open_loop_at,
    quantile_ci,
    rate_shortfall,
)
from server.knowledge.domain.item_links import (
    STATED_ASSERTER,
    Authority,
    Basis,
    ItemRef,
    LinkAssertion,
    Writer,
)
from server.knowledge.store.item_links import LINK_COLUMNS, link_row

# The bars of a links read, p95 in milliseconds, by arm.
BARS: Final = {"depth1": 300.0, "walk": 1_000.0, "walk_last": 1_000.0}
LINKS: Final = {"depth1": {}, "walk": {"depth": 3}, "walk_last": {"depth": 3}}
LAST_POOL: Final = 50  # the walks the node cap cut whose last page `walk_last` sends
LAST_TRIES: Final = 500  # the documents `walk_last` walks from at most to find them
PAGES_MAX: Final = 100  # the pages of one walk it follows before it fails as never ending
BULK: Final = 500  # documents one knowledge.bulk_add takes
MAX_IN_FLIGHT: Final = 128  # calls one run keeps open; one due past it is skipped, counted
WRITER: Final = Writer(actor="bench:link_reads", source_class="imported")


def address(i: int) -> str:
    return f"bench/links/{i:06d}.md"


def namespace_of(i: int, namespaces: Sequence[str]) -> str:
    return namespaces[i % len(namespaces)]


def graph(docs: int, hubs: int, seed: int, namespaces: int = 1) -> Iterator[tuple[int, int]]:
    """The links of the graph, `(from, to)` by document number: each document links to 2
    to 12 others of its namespace (`namespace_of`, over `namespaces` of them), and each of
    `hubs` documents, spread through the numbers, to 300 to 5,000, or to every other one
    there when its namespace holds fewer. No document links to itself or twice to one
    other."""
    rng = random.Random(seed)
    every = max(docs // max(hubs, 1), 1)
    for i in range(docs):
        ns, me = i % namespaces, i // namespaces
        peers = len(range(ns, docs, namespaces)) - 1  # the other documents of its namespace
        n = rng.randint(300, 5_000) if hubs and i % every == 0 else rng.randint(2, 12)
        for r in rng.sample(range(peers), min(n, peers)):
            yield i, ns + namespaces * (r if r < me else r + 1)


def link_rows(
    org: str, namespaces: Sequence[str], links: Iterator[tuple[int, int]]
) -> Iterator[list[Any]]:
    """The `loom.item_links` row of each link, owned by its `from` document, in
    `LINK_COLUMNS` order, every time in it aware UTC: the client sends a naive time as
    the host's local time."""
    at = datetime.now(UTC)
    for i, j in links:
        owner = ItemRef(org, namespace_of(i, namespaces), address(i), 1)
        a = LinkAssertion(
            "references", address(i), address(j), Basis.STATED, Authority.STRONG, STATED_ASSERTER
        )
        row = link_row(owner, a, WRITER, asserted_at=at, version=time.time_ns())
        yield [_utc(row[c]) for c in LINK_COLUMNS]


def _utc(value: Any) -> Any:
    """`value`, a naive time (the rows' epoch defaults) read as UTC."""
    if isinstance(value, datetime) and value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value


async def seed_documents(
    client: httpx.AsyncClient, org: str, namespaces: Sequence[str], docs: int
) -> None:
    """Write every document of the graph, `BULK` a call per namespace."""
    for ns in namespaces:
        mine = [i for i in range(docs) if namespace_of(i, namespaces) == ns]
        for start in range(0, len(mine), BULK):
            entries = [
                {"source_uri": address(i), "title": f"Link node {i}", "content": f"Node {i}."}
                for i in mine[start : start + BULK]
            ]
            body = {"org": org, "namespace": ns, "entries": entries}
            (await client.post("/v1/knowledge.bulk_add", json=body)).raise_for_status()


def seed_links(
    ch: Any, org: str, namespaces: Sequence[str], docs: int, hubs: int, seed: int
) -> int:
    """Insert the graph's links, 50,000 rows an insert; how many."""
    total, batch = 0, []
    for row in link_rows(org, namespaces, graph(docs, hubs, seed, len(namespaces))):
        batch.append(row)
        if len(batch) == 50_000:
            ch.insert("item_links", batch, column_names=list(LINK_COLUMNS))
            total, batch = total + len(batch), []
    if batch:
        ch.insert("item_links", batch, column_names=list(LINK_COLUMNS))
        total += len(batch)
    return total


@dataclass(frozen=True)
class Report:
    arm: str
    calls: int
    failed: int
    skipped: int
    p50_ms: float
    p95_ms: float
    bar_ms: float
    verdict: str
    reason: str


def report(arm: str, walls: Sequence[float], failed: int, loop: LoopResult) -> Report:
    """The arm's report over the answered calls' wall times (milliseconds): the worst of
    the bar's verdict on the p95 (`bar_verdict`), a fail for any failed call and a
    withheld run when the loop fell short of its schedule (`rate_shortfall`)."""
    judged = [bar_verdict(walls, 0.95, BARS[arm])]
    if failed:
        judged.append(("fail", f"{failed} of {len(walls) + failed} calls failed"))
    if short := rate_shortfall(loop):
        judged.append(("withheld", short))
    verdict = worst(v for v, _ in judged)
    p50, p95 = (round(quantile_ci(walls, q)[1], 1) for q in (0.5, 0.95)) if walls else (0.0, 0.0)
    return Report(
        arm,
        len(walls) + failed,
        failed,
        loop.skipped,
        p50,
        p95,
        BARS[arm],
        verdict,
        "; ".join(r for v, r in judged if v == verdict),
    )


def first_call(org: str, namespace: str, target: int, arm: str) -> dict[str, Any]:
    """The arm's read of the links of document `target`."""
    return {"org": org, "namespace": namespace, "source_uri": address(target), "links": LINKS[arm]}


async def last_page(client: httpx.AsyncClient, body: Mapping[str, Any]) -> dict[str, Any] | None:
    """The call that serves the last page of the walk `body` asks for, found by following
    each page's graph `next`; None when its first page holds the whole walk."""
    call: dict[str, Any] | None = None
    for _ in range(PAGES_MAX):
        answer = (await client.post("/v1/knowledge.get", json=body)).raise_for_status().json()
        cut = answer["graph"].get("cut")
        if cut is None:
            return call
        call = body = {"org": body["org"], **cut["next"]["arguments"]}
    raise RuntimeError(f"a walk from {body['source_uri']} passed {PAGES_MAX} pages")


async def last_pages(
    client: httpx.AsyncClient, org: str, namespace: str, targets: Sequence[int], seed: int
) -> list[dict[str, Any]]:
    """The calls of the last pages of up to `LAST_POOL` 3-hop walks the node cap cut, from
    up to `LAST_TRIES` of `targets` in a seeded order."""
    rng = random.Random(seed)
    calls: list[dict[str, Any]] = []
    for target in rng.sample(list(targets), min(len(targets), LAST_TRIES)):
        call = await last_page(client, first_call(org, namespace, target, "walk"))
        if call is not None:
            calls.append(call)
        if len(calls) == LAST_POOL:
            break
    return calls


async def measure(
    client: httpx.AsyncClient,
    bodies: Sequence[Mapping[str, Any]],
    *,
    arm: str,
    rate: float,
    duration_s: float,
    seed: int,
) -> Report:
    """Send the arm's calls, one of `bodies` at random each, open loop at `rate` a second
    for `duration_s`, each call at its own slot whatever the others take
    (`open_loop_at`)."""
    rng = random.Random(seed)
    picks = [rng.choice(bodies) for _ in range(round(rate * duration_s))] if bodies else []
    walls: list[float] = []
    failed = 0

    async def one(slot: int) -> None:
        nonlocal failed
        started = time.perf_counter()
        try:
            answer = await client.post("/v1/knowledge.get", json=picks[slot])
        except httpx.HTTPError:
            failed += 1
            return
        if answer.status_code != 200 or "graph" not in answer.json():
            failed += 1
            return
        walls.append((time.perf_counter() - started) * 1000)

    times = [slot / rate for slot in range(len(picks))]
    loop = await open_loop_at(times, MAX_IN_FLIGHT, one, span_s=duration_s)
    return report(arm, walls, failed, loop)


def parse(argv: Sequence[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--base-url", required=True)
    p.add_argument("--token", required=True)
    p.add_argument("--org", default="bench-links")
    p.add_argument("--namespaces", default="links-a,links-b,links-c")
    p.add_argument("--docs", type=int, default=20_000)
    p.add_argument("--hubs", type=int, default=20)
    p.add_argument("--seed", type=int, default=7)
    p.add_argument("--skip-seed", action="store_true", help="read the graph a run seeded")
    p.add_argument("--arm", choices=sorted(BARS), default="walk")
    p.add_argument("--rate", type=float, default=10.0)
    p.add_argument("--duration-s", type=float, default=120.0)
    p.add_argument("--env-file", type=Path, help="a dotenv of LOOM_CH_*; default .env")
    p.add_argument("--out", type=Path)
    return p.parse_args(argv)


async def run(args: argparse.Namespace) -> Report:
    namespaces = [ns for ns in args.namespaces.split(",") if ns]
    headers = {"Authorization": f"Bearer {args.token}"}
    async with httpx.AsyncClient(base_url=args.base_url, headers=headers, timeout=60) as client:
        if not args.skip_seed:
            await seed_documents(client, args.org, namespaces, args.docs)
            rows = seed_links(
                ch_client(harness_env(str(args.env_file or ".env"))),
                args.org,
                namespaces,
                args.docs,
                args.hubs,
                args.seed,
            )
            print(f"seeded {args.docs} documents and {rows} links", file=sys.stderr)
        first = [i for i in range(args.docs) if namespace_of(i, namespaces) == namespaces[0]]
        if args.arm == "walk_last":
            bodies = await last_pages(client, args.org, namespaces[0], first, args.seed)
            print(f"found {len(bodies)} walks the node cap cut", file=sys.stderr)
        else:
            bodies = [first_call(args.org, namespaces[0], i, args.arm) for i in first]
        return await measure(
            client,
            bodies,
            arm=args.arm,
            rate=args.rate,
            duration_s=args.duration_s,
            seed=args.seed,
        )


def main(argv: Sequence[str] | None = None) -> int:
    args = parse(argv)
    try:
        result = asyncio.run(run(args))
    except httpx.HTTPStatusError as e:
        print(f"setup refused: {e}", file=sys.stderr)
        return 2
    text = json.dumps(asdict(result), indent=2)
    print(text)
    if args.out is not None:
        args.out.write_text(text + "\n")
    return 0 if result.verdict == "pass" else 1


if __name__ == "__main__":
    raise SystemExit(main())
