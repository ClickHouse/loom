"""A tracker binding on Loom's store at scale: load synthetic code-host items straight into
the document tables, then measure the tracker ops that read them.

Offline and free: no provider call. `load-ch` writes, by `INSERT…SELECT` from
`numbers()`, `--items` item documents of the `github` kind (seven issues to three change
requests over `CONTAINERS` repositories in two namespaces), `FACETS` facets of each,
`--links` strong links between them and `--aliases` moved-item aliases, under the org
`ORG`. Loom's search finds the items as it finds a sync's: each document has one chunk
of its title and text with a random vector of the fake embedder (`EMBED_MODEL`), and
carries the tag of a `github` source registered in its namespace (`SOURCE`, with no
credential, so a sync of it reads nothing). Run the server with that embedder
(`LOOM_EMBEDDING_MODEL=fake-ngram-3072`, `LOOM_EMBEDDING_DIM=3072`) on the ClickHouse
storage authority, whose registry the sources are written to. The org starts with
`scale-`: point the harness only at a ClickHouse of your own. Load a ClickHouse migrated
through the migration before the binding's (`loom migrate --target <n>`), then migrate
it: every part was then written before the document columns the binding reads existed,
the slowest state a deployment serves.

`measure` binds the two namespaces (`tracker.source.add` with `store: loom`, the token's
subject an admin of both) through a running server, then sends `--calls` requests of
distinct arguments to each op of `OPS`, so no request reads another's cached rows. It
reports each op's p50, p95 and p99 against the op's p99 budget (`OP_BUDGETS_P99_MS`) and,
from `system.query_log`, the rows its statements read per call and the binding statement
that read the most (`tracker.loom_store.<tag>`), so a miss names the statement that
scanned. With `tracker.similar` among the ops it refuses a server on another storage
authority or with another embedder, whose search finds no item of the load; the op counts
the calls answered with items (`with_items`), and its verdict is `withheld` while none
was, since such a call never ran the hit filter or the item reads it measures.
`tracker.source.check` names the binding alone, the same each call: its health
statements cache nothing. A call of it whose `health`, or a figure of it, is null counts
as refused (`health_unread`), since that figure's statement failed, as one past its time
budget does.

    PYTHONPATH=$PWD .venv/bin/python bench/tracker_store_load.py load-ch --items 1000000
    PYTHONPATH=$PWD .venv/bin/python bench/tracker_store_load.py measure \\
        --base-url http://127.0.0.1:7777 --token "$LOOM_TOKEN" \\
        --out bench/out/tracker-store/1m.json
"""

from __future__ import annotations

import argparse
import json
import random
import sys
import time
import uuid
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import httpx

from bench.scale_load import (
    EMBED_DIM,
    EMBED_MODEL,
    WORDS,
    _error_code,
    _pct,
    _save,
    ch_client,
    flush_logs,
    harness_env,
)

ORG = "scale-tracker"
NAMESPACES = ("scale-items-a", "scale-items-b")
TRACKER_NS = "qa-scale"
BINDING = "scale-store"
# The `github` source of each namespace, and the tag its items carry.
SOURCE = "scale-items"
SOURCE_TAG = f"source:{SOURCE}"
CONTAINERS = 16
# Issues per ten items; the rest are change requests.
ISSUES_PER_TEN = 7
FACETS = ("state", "label", "release")
RELEASES = 400
RELATIONS = ("fixes", "references", "duplicate_of")
ACTOR = "bench:tracker-store"
OPS = (
    "tracker.item",
    "tracker.links",
    "tracker.similar",
    "tracker.release",
    "tracker.answer",
    "tracker.source.check",
)
# The ops whose verdict needs a call answered with items.
NEEDS_ITEMS = frozenset({"tracker.similar"})
NUMBERS_PER_ITEM_CALL = 10


def containers() -> list[str]:
    return [f"acme/repo-{c:02d}" for c in range(CONTAINERS)]


def _namespace_of(container: int) -> str:
    """The namespace that holds the items of container `container`, as `_namespace_sql`."""
    return NAMESPACES[0] if container % CONTAINERS < CONTAINERS // 2 else NAMESPACES[1]


# --- the load ----------------------------------------------------------------------------


def _namespace_sql(n: str) -> str:
    return f"if(({n}) % {CONTAINERS} < {CONTAINERS // 2}, '{NAMESPACES[0]}', '{NAMESPACES[1]}')"


def _container_sql(n: str) -> str:
    return f"concat('acme/repo-', leftPad(toString(({n}) % {CONTAINERS}), 2, '0'))"


def _is_issue_sql(n: str) -> str:
    return f"(({n}) % 10 < {ISSUES_PER_TEN})"


def _number_sql(n: str) -> str:
    return f"(intDiv({n}, {CONTAINERS}) + 1)"


def address_sql(n: str, *, number: str = "") -> str:
    """The address of item `n` (an SQL expression), or of `number` in its container."""
    kind = f"if({_is_issue_sql(n)}, '/issues/', '/pull/')"
    return f"concat('github://', {_container_sql(n)}, {kind}, toString({number or _number_sql(n)}))"


def key_sql(address: str) -> str:
    """`addresses.key` of `address` in `ORG`: the first 8 bytes of sha256(org NUL address),
    big-endian, never 0."""
    k = f"reinterpretAsUInt64(reverse(substring(SHA256(concat('{ORG}', '\\0', {address})), 1, 8)))"
    return f"if({k} = 0, 1, {k})"


def _words_sql(seed: str, count: int) -> str:
    words = "[" + ",".join(f"'{w}'" for w in WORDS) + "]"
    return (
        f"arrayStringConcat(arrayMap(i -> {words}[1 + ({seed} * 31 + i * 7) % {len(WORDS)}],"
        f" range({count})), ' ')"
    )


def _title_sql(n: str) -> str:
    return f"concat('#', toString({_number_sql(n)}), ' ', {_words_sql(n, 6)})"


def _content_sql(n: str) -> str:
    return _words_sql(f"({n} + 7)", 60)


def _metadata_sql(n: str) -> str:
    return f"""toJSONString(map(
        'source_document_id', concat(if({_is_issue_sql(n)}, 'I_', 'PR_'), toString({n})),
        'source_created_at', toString(toDateTime(1700000000 + ({n}) * 60)),
        'source_author', concat('user', toString(({n}) % 500)),
        'source_link', concat('https://example.com/', {_container_sql(n)},
            if({_is_issue_sql(n)}, '/issues/', '/pull/'), toString({_number_sql(n)}))))"""


def documents_sql(start: int, count: int) -> str:
    """Items `start` to `start + count - 1`: one document each, as the `github` kind writes
    an issue or a change request, tagged as its namespace's source's."""
    return f"""
        INSERT INTO loom.documents (org, namespace, source_uri, title, content, tags,
            metadata, version, ingested_at, actor, source_class)
        SELECT '{ORG}', {_namespace_sql("n")}, {address_sql("n")}, {_title_sql("n")},
            {_content_sql("n")}, ['{SOURCE_TAG}'], {_metadata_sql("n")},
            1, now(), '{ACTOR}', 'external'
        FROM (SELECT number AS n FROM numbers({start}, {count}))
    """


def chunks_sql(start: int, count: int) -> str:
    """Items `start` to `start + count - 1`: each document's one chunk, its text with its
    title as the context, its metadata and tags, and a random vector of the fake embedder,
    which the search's legs read."""
    vector = f"arrayMap(j -> toBFloat16(randNormal(0, 1)), range({EMBED_DIM}))"
    return f"""
        INSERT INTO loom.chunks (org, namespace, source_uri, chunk_idx, content, context,
            tags, doc_metadata, doc_version, embedding_model, embedding_dim, embedding,
            source_class)
        SELECT '{ORG}', {_namespace_sql("n")}, {address_sql("n")}, 0,
            {_content_sql("n")}, {_title_sql("n")}, ['{SOURCE_TAG}'],
            {_metadata_sql("n")}, 1, '{EMBED_MODEL}', {EMBED_DIM}, {vector}, 'external'
        FROM (SELECT number AS n FROM numbers({start}, {count}))
    """


def sources_sql() -> str:
    """`SOURCE` in each namespace: a `github` source over the namespace's repositories with
    no credential, as an add registers one. The search keeps the documents of an active
    source of a kind it is sent (`kinds`)."""
    rows = []
    for ns in NAMESPACES:
        items = []
        for c, repo in enumerate(containers()):
            if _namespace_of(c) == ns:
                owner, name = repo.split("/")
                items.append({"type": "repository", "id": repo, "owner": owner, "name": name})
        source_id = uuid.uuid5(uuid.NAMESPACE_URL, f"{ORG}/{ns}/{SOURCE}")
        rows.append(
            f"('{ORG}', '{ns}', '{SOURCE}', '{source_id}', 'github',"
            f" '{json.dumps(items, sort_keys=True)}', '{ACTOR}')"
        )
    return (
        "INSERT INTO loom.knowledge_sources (org, namespace, name, source_id, kind,"
        f" items_json, created_by) VALUES {', '.join(rows)}"
    )


def facets_sql(start: int, count: int) -> str:
    """Each item's `FACETS`: its state, one label and its release."""
    issue_state = "if(n % 3 = 0, 'closed', 'open')"
    state = f"if({_is_issue_sql('n')}, {issue_state}, if(n % 2 = 0, 'merged', 'open'))"
    label = "arrayElement(['bug', 'crash', 'performance', 'docs'], 1 + n % 4)"
    release = f"concat('1.', toString(n % {RELEASES}))"
    return f"""
        INSERT INTO loom.document_facets (org, namespace, field, value, source_uri, value_type,
            rule_id, revision, actor, source_class)
        SELECT '{ORG}', {_namespace_sql("n")}, f.1, f.2, {address_sql("n")}, 'keyword',
            'bench', 1, '{ACTOR}', 'derived'
        FROM (SELECT number AS n FROM numbers({start}, {count}))
        ARRAY JOIN [('state', {state}), ('label', {label}), ('release', {release})] AS f
    """


def links_sql(items: int, start: int, count: int) -> str:
    """Links `start` to `start + count - 1`: link `i` from item `i % items` to item
    `(i * 7919 + 13) % items`, strong, owned by its source item."""
    a, b = f"(i % {items})", f"((i * 7919 + 13) % {items})"
    relations = "[" + ", ".join(f"'{r}'" for r in RELATIONS) + "]"
    return f"""
        INSERT INTO loom.item_links (org, namespace, owner_uri, asserter, relation,
            from_address, to_address, from_key, to_key, basis, authority, asserted_revision,
            asserted_at, actor, source_class)
        SELECT '{ORG}', {_namespace_sql(a)}, src, 'declared:host',
            arrayElement({relations}, 1 + i % {len(RELATIONS)}), src, dst,
            {key_sql("src")}, {key_sql("dst")}, 'declared', 'strong', 1, now64(3),
            '{ACTOR}', 'derived'
        FROM (SELECT number AS i, {address_sql(a)} AS src, {address_sql(b)} AS dst
              FROM numbers({start}, {count}))
    """


def aliases_sql(items: int, aliases: int, start: int, count: int) -> str:
    """Aliases `start` to `start + count - 1`: alias `j` names item `j * step` under an
    earlier number in its container, as a moved item's."""
    step = max(1, items // max(1, aliases))
    a = f"(j * {step})"
    earlier = f"({_number_sql(a)} + 10000000)"
    return f"""
        INSERT INTO loom.address_aliases (org, alias_key, namespace, canonical_address,
            owner_uri, alias_address, reason, asserted_revision, asserted_at, actor,
            source_class)
        SELECT '{ORG}', {key_sql("alias")}, {_namespace_sql(a)}, item, item, alias, 'moved', 1,
            now64(3), '{ACTOR}', 'derived'
        FROM (SELECT number AS j, {address_sql(a)} AS item,
                     {address_sql(a, number=earlier)} AS alias
              FROM numbers({start}, {count}))
    """


def own_stores(ch: Any) -> None:
    """Refuse a ClickHouse that holds another org's documents: the harness loads into it."""
    other = ch.query(
        "SELECT count() FROM loom.documents WHERE NOT startsWith(org, 'scale-')"
    ).result_rows[0][0]
    if other:
        raise SystemExit(
            f"this ClickHouse holds {other} documents of other orgs: point the harness only "
            "at a store of its own"
        )


def _batches(total: int, batch: int) -> list[tuple[int, int]]:
    return [(s, min(batch, total - s)) for s in range(0, total, batch)]


def load_ch(args: argparse.Namespace, ch: Any = None) -> dict[str, int]:
    """Load the namespaces' sources, the items with their chunks and facets, the links and
    the aliases; the rows of each."""
    ch = ch or ch_client(harness_env(args.env))
    own_stores(ch)
    links = args.links if args.links >= 0 else 2 * args.items
    aliases = min(args.aliases, args.items)
    plan = [
        ("sources", sources_sql()),
        *(("documents", documents_sql(s, c)) for s, c in _batches(args.items, args.batch)),
        *(("chunks", chunks_sql(s, c)) for s, c in _batches(args.items, args.batch)),
        *(("facets", facets_sql(s, c)) for s, c in _batches(args.items, args.batch)),
        *(("links", links_sql(args.items, s, c)) for s, c in _batches(links, args.batch)),
        *(
            ("aliases", aliases_sql(args.items, aliases, s, c))
            for s, c in _batches(aliases, args.batch)
        ),
    ]
    t0 = time.monotonic()
    for what, sql in plan:
        ch.command(sql, settings={"max_insert_threads": 8, "max_threads": 16})
        print(f"{what}: batch loaded ({time.monotonic() - t0:,.0f} s)", flush=True)
    return {
        "sources": len(NAMESPACES),
        "documents": args.items,
        "chunks": args.items,
        "facets": args.items * len(FACETS),
        "links": links,
        "aliases": aliases,
    }


# --- measure -----------------------------------------------------------------------------


def binding_body() -> dict[str, Any]:
    """The binding `measure` adds: both namespaces, the github defaults, and release items
    exploded from the release facet, so `tracker.release` and its template are ready."""
    return {
        "org": ORG,
        "name": BINDING,
        "store": "loom",
        "store_spec": {
            "read_namespaces": list(NAMESPACES),
            "tables": {
                "release_items": {
                    "family": "issue",
                    "explode": "release",
                    "columns": {
                        "release_version": "explode",
                        "issue_number": "item:number",
                        "issue_repo": "item:container",
                        "issue_state": "facet:state",
                        "status": "facet:state",
                    },
                }
            },
        },
        "namespaces": [{"namespace": TRACKER_NS, "repos": containers()}],
    }


def op_calls(op: str, items: int, n: int, rng: random.Random) -> list[tuple[str, dict[str, Any]]]:
    """`n` calls of `op` with distinct arguments, over the loaded item numbers."""
    base = {"org": ORG, "namespace": TRACKER_NS}
    top = max(1, items // CONTAINERS)
    numbers = rng.sample(range(1, top + 1), min(top, n * NUMBERS_PER_ITEM_CALL))
    versions = [f"1.{v}" for v in rng.sample(range(RELEASES), min(RELEASES, n))]
    out: list[tuple[str, dict[str, Any]]] = []
    body: dict[str, Any]
    for i in range(n):
        if op == "tracker.item":
            chunk = numbers[i * NUMBERS_PER_ITEM_CALL : (i + 1) * NUMBERS_PER_ITEM_CALL]
            body = {**base, "numbers": chunk or [numbers[i % len(numbers)]]}
        elif op == "tracker.links":
            body = {**base, "issue_number": numbers[i % len(numbers)]}
        elif op == "tracker.similar":
            body = {**base, "issue_number": numbers[i % len(numbers)], "top_k": 10}
        elif op == "tracker.release":
            body = {**base, "version": versions[i % len(versions)]}
        elif op == "tracker.answer":
            body = {**base, "anchors": {"versions": [versions[i % len(versions)]]}}
        elif op == "tracker.source.check":
            body = {"org": ORG, "name": BINDING}
        else:
            raise ValueError(f"no calls for {op}")
        out.append((f"/v1/{op}", body))
    return out


def drive(
    http: httpx.Client, calls: list[tuple[str, dict[str, Any]]], concurrency: int
) -> dict[str, Any]:
    """Send `calls` from `concurrency` threads: the answered calls' percentiles, how many
    were answered with items, the refused ones by status and code, and the checks that
    left a health figure unread (`health_unread`)."""

    def one(call: tuple[str, dict[str, Any]]) -> tuple[float | None, str, bool]:
        path, body = call
        t = time.perf_counter()
        try:
            r = http.post(path, json=body)
        except httpx.HTTPError as e:
            return None, type(e).__name__, False
        if r.status_code != 200:
            return None, f"{r.status_code}:{_error_code(r)}", False
        ms, answer = (time.perf_counter() - t) * 1000, r.json()
        if path == "/v1/tracker.source.check" and health_unread(answer):
            return ms, "health_unread", False
        return ms, "", bool(answer.get("items"))

    with ThreadPoolExecutor(concurrency) as pool:
        done = list(pool.map(one, calls))
    lat = [ms for ms, _, _ in done if ms is not None]
    return {
        "n": len(lat),
        "with_items": sum(items for *_, items in done),
        "p50_ms": round(_pct(lat, 0.50), 1),
        "p95_ms": round(_pct(lat, 0.95), 1),
        "p99_ms": round(_pct(lat, 0.99), 1),
        "errors": dict(Counter(e for _, e, _ in done if e)),
    }


def health_unread(answer: dict[str, Any]) -> bool:
    """Whether a `tracker.source.check` answer left the binding's health, or one of its
    figures, unread."""
    health = answer.get("health")
    return health is None or any(v is None for v in health.values())


def verdict(row: dict[str, Any], budget_ms: int, *, needs_items: bool = False) -> str:
    """`pass` when every call was answered within the op's p99 budget at the 99th
    percentile, `fail` when not, `withheld` with an unanswered call, or with no call
    answered with items when the op `needs_items`."""
    if row["errors"] or not row["n"] or (needs_items and not row["with_items"]):
        return "withheld"
    return "pass" if row["p99_ms"] <= budget_ms else "fail"


def store_reads(ch: Any, op: str, since: float, until: float, calls: int) -> dict[str, Any]:
    """The rows the op's statements read per call in the window, and the binding statement
    (`tracker.loom_store.<tag>`) that read the most rows."""
    rows = ch.query(
        "SELECT extract(log_comment, 'tracker\\.loom_store\\.(\\w+)') AS tag, count(), "
        "sum(read_rows), max(read_rows) FROM system.query_log "
        "WHERE type = 'QueryFinish' AND startsWith(log_comment, {op:String}) "
        "AND event_time_microseconds BETWEEN fromUnixTimestamp64Micro({a:Int64}) "
        "AND fromUnixTimestamp64Micro({b:Int64}) GROUP BY tag ORDER BY 4 DESC",
        parameters={"op": op + " ", "a": int(since * 1e6), "b": int(until * 1e6)},
    ).result_rows
    n = max(1, calls)
    widest = next((r for r in rows if r[0]), None)
    return {
        "statements_per_call": round(sum(int(r[1]) for r in rows) / n, 1),
        "read_rows_per_call": round(sum(int(r[2] or 0) for r in rows) / n, 1),
        "widest": {"tag": widest[0], "read_rows": int(widest[3] or 0)} if widest else None,
    }


def searches_the_load(http: httpx.Client) -> None:
    """Refuse a server whose search cannot find the load's items: one on another storage
    authority than ClickHouse, whose source registry holds none of the load's sources, or
    one whose embedder is not the one the chunks' vectors were loaded for."""
    health = http.get("/v1/health").json()
    authority = health.get("storage_authority")
    if authority != "clickhouse":
        raise SystemExit(
            f"the server's storage authority is {authority!r}: the load writes its sources "
            "to ClickHouse's registry, so run the server on the ClickHouse authority"
        )
    model, dims = health.get("embedding_model"), health.get("embedding_dim_configured")
    if (model, dims) != (EMBED_MODEL, EMBED_DIM):
        raise SystemExit(
            f"the server embeds with {model!r} at {dims} dimensions: start it with "
            f"LOOM_EMBEDDING_MODEL={EMBED_MODEL} and LOOM_EMBEDDING_DIM={EMBED_DIM}"
        )


def bind(http: httpx.Client) -> str:
    """Add the binding; `exists` when the org already holds it."""
    r = http.post("/v1/tracker.source.add", json=binding_body())
    if r.status_code == 200:
        return "added"
    if r.status_code == 409 or _error_code(r) in ("NAME_TAKEN", "CONFLICT"):
        return "exists"
    raise SystemExit(f"tracker.source.add refused: {r.status_code} {r.text[:400]}")


def measure(
    args: argparse.Namespace, http: httpx.Client | None = None, ch: Any = None
) -> dict[str, Any]:
    from server.settings.catalog import OP_BUDGETS_P99_MS

    ch = ch or ch_client(harness_env(args.env))
    headers = {"Authorization": f"Bearer {args.token}"} if args.token else {}
    http = http or httpx.Client(base_url=args.base_url, timeout=args.timeout, headers=headers)
    ops = args.ops.split(",")
    if "tracker.similar" in ops:
        searches_the_load(http)
    rng = random.Random(args.seed)
    items = int(
        ch.query(
            "SELECT count() FROM loom.documents WHERE org = {o:String}", parameters={"o": ORG}
        ).result_rows[0][0]
    )
    result: dict[str, Any] = {"items": items, "binding": bind(http), "ops": {}}
    for op in ops:
        calls = op_calls(op, items, args.calls, rng)
        t0 = time.time()
        row = drive(http, calls, args.concurrency)
        t1 = time.time()
        flush_logs(ch, log="query_log")
        budget = OP_BUDGETS_P99_MS[op]
        row.update(
            budget_p99_ms=budget,
            verdict=verdict(row, budget, needs_items=op in NEEDS_ITEMS),
            clickhouse=store_reads(ch, op, t0, t1, len(calls)),
        )
        result["ops"][op] = row
        print(op, json.dumps(row), flush=True)
        _save(args.out, result)  # after each op, so a run cut short keeps what it measured
    return result


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    load = sub.add_parser("load-ch", help="load sources, items, chunks, facets, links, aliases")
    load.add_argument("--env", default=".env")
    load.add_argument("--items", type=int, default=1_000_000)
    load.add_argument("--links", type=int, default=-1, help="default: two per item")
    load.add_argument("--aliases", type=int, default=20_000)
    load.add_argument("--batch", type=int, default=250_000)
    m = sub.add_parser("measure", help="bind the items and time the tracker ops")
    m.add_argument("--env", default=".env")
    m.add_argument("--base-url", required=True)
    m.add_argument("--token", default="")
    m.add_argument("--ops", default=",".join(OPS))
    m.add_argument("--calls", type=int, default=200)
    m.add_argument("--concurrency", type=int, default=4)
    m.add_argument("--timeout", type=float, default=60.0)
    m.add_argument("--seed", type=int, default=1)
    m.add_argument("--out", default="bench/out/tracker-store/run.json")
    args = ap.parse_args(argv)
    if args.cmd == "load-ch":
        print(json.dumps(load_ch(args)))
        return 0
    result = measure(args)
    print(f"wrote {args.out}")
    return 0 if all(r["verdict"] == "pass" for r in result["ops"].values()) else 1


if __name__ == "__main__":
    sys.exit(main())
