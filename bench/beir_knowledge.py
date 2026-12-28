"""BEIR passage retrieval through `knowledge.search`, or the knowledge section of
`search.query` (`--op`): nDCG@10, recall@10/100, MRR@10.

A BEIR dataset is a corpus of passages, a set of queries and graded relevance
judgements (qrels). Each passage is ingested as one document (`beir:<doc id>`,
its title and text), each test query with a judgement is searched, and the hits
are scored against the qrels by document, the passage's chunks counted once at
the rank of the first and a hit on the query's own id dropped (ArguAna's queries
are corpus passages; BEIR's evaluation drops them the same way). `--fetch`
downloads one of the small datasets (`SMALL`) from the BEIR release, checks the
archive against its published MD5 and keeps only its corpus, queries and test
qrels:

    PYTHONPATH=$PWD .venv/bin/python bench/beir_knowledge.py --fetch scifact  # bench/datasets/beir

Then ingest once into a namespace you name, which is kept, and search it per arm:

    PYTHONPATH=$PWD .venv/bin/python bench/beir_knowledge.py --data bench/datasets/beir/scifact \\
        --base-url http://localhost:7790 --namespace beir-scifact --phase ingest
    PYTHONPATH=$PWD .venv/bin/python bench/beir_knowledge.py --data bench/datasets/beir/scifact \\
        --base-url http://localhost:7790 --namespace beir-scifact --phase search \\
        --param search_mode=hybrid --out /tmp/beir-hybrid.json

Without `--namespace` both phases run into a fresh namespace erased at the end.
A named namespace must start with `beir-` (and not `beir-run-`, a run's own), as
`knowledge_retrieval.py` does with its prefix. An ingest adds only the passages
the namespace does not hold yet, so a failed one is resumed by running it again.
A search over a namespace that does not hold exactly this corpus, embedded with
the server's current model, fails the run, and so does one that finds nothing.
`--param KEY=VALUE` sets one ranking knob of `knowledge.search`, as
`knowledge_retrieval.py` does, except `collapse_sections`, which the harness holds:
false on `knowledge.search`, and on `search.query` at that op's default, so the section
is judged as an agent gets it; filters, scope, depth, order and reply shape are refused.
`--setting NAME` records the value in force of a runtime setting in the report, as
`knowledge_retrieval.py` does, for an arm set through `loom settings set`. An arm on
`knowledge.search` that leaves `rerank` out runs with `rerank="none"`, whatever the
deployment default. A run records the server's embedding model and build and the corpus,
queries and judgements it scored, and refuses a fake embedder; a hybrid or lexical arm
whose lexical leg never fired fails, and so does a run whose reranker did not run as the
arm says (`check_arm_reranked`) or whose answer names a field the arm sent in
`ignored_args` or `applied`.

`--op search.query` scores the knowledge section of `search.query` instead, as
`knowledge_retrieval.py --op search.query` does: under the similarity floor, with that
op's own defaults and its knobs only. An arm that leaves `rerank` out runs at the
deployment's default reranker, none unless one is set, which the report records in
`settings`, and fails when its answers disagree with that default; one that names a
reranker, or `none`, fails when it did not run as it says, as on `knowledge.search`. On
either op, `literal_ran` counts the queries whose literal passes ran, and a query whose
passes failed fails the run.

A search returns at most 100 hits, which are chunks: recall@100 is over the
documents they hold (`depth` in the report: 100 when every passage is one chunk,
at most 99 on ArguAna, whose query finds its own passage and drops it). Ingest
cost is the corpus's embedding tokens (SciFact ≈ 5.2K passages, NFCorpus ≈ 3.6K,
ArguAna ≈ 8.7K, SCIDOCS ≈ 25K, FiQA ≈ 57K, each embedded by its own call); a
search arm embeds only its queries, plus one model call per query when it
reranks. Two arms pair by query id (`bench.bootstrap.paired_bootstrap`, each
query its own cluster).

`--prefix-dims DIMS` asks no server: it ranks the corpus's windows for each test query by
an exact scan at the configured embedder's full width and at its renormalised DIMS-prefix,
writes the two reports beside `--out` and prints the prefix's verdict against the full
width (`bench/prefix_dims.py`). It embeds the corpus and the queries once, and not at all
when `--vectors` holds them already:

    PYTHONPATH=$PWD LOOM_EMBEDDING_MODEL=text-embedding-3-large .venv/bin/python \\
        bench/beir_knowledge.py --data bench/datasets/beir/scifact --prefix-dims 1024 \\
        --out /tmp/scifact.json

`--sign-codes DIMS` asks no server either: on the same windows and vectors it stores each
window's DIMS-prefix as a content shard's int8 vector of record and sign code, and prints
whether the int8 scan keeps the float scan's top 10 and the codes' best candidates keep the
int8 scan's (`bench/sign_codes.py`), writing its report to `--out`.
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import math
import os
import sys
import zipfile
from collections import Counter
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import httpx

from bench import prefix_dims, sign_codes
from bench._http import post_json
from bench.bench_namespaces import (
    SyncPost,
    erase_on_exit_sync,
    gc_command,
    register_bench_namespace_sync,
    remember_bench_namespace,
)
from bench.knowledge_retrieval import (
    OPS,
    Op,
    check_arm_reranked,
    check_corpus,
    digest,
    listed_documents,
    parse_params,
    read_settings,
    require_real_embedder,
    run_namespace,
    search_hits,
    sent_params,
    settings_to_record,
)
from bench.quality import run_metadata
from bench.retrieval_gate import QUERY_RERANK_SETTING
from server.embedding.embedder import Embedder, get_embedder
from server.knowledge.api.models_knowledge import KnowledgeSearchInput
from server.knowledge.domain.discussion import discussion_kind

RELEASE = "https://public.ukp.informatik.tu-darmstadt.de/thakur/BEIR/datasets/{name}.zip"
# The small datasets and the MD5 the BEIR release publishes for each archive.
SMALL = {
    "scifact": "5f7d1de60b170fc8027bb7898e2efca1",
    "nfcorpus": "a89dba18a62ef92f7d323ec890a0d38d",
    "arguana": "8ad3e3c2a5867cdced806d6503f29b99",
    "scidocs": "38121350fc3a4d2f48850f6aff52e4a9",
    "fiqa": "17918ed23cd04fb15047f73e6c3bd9d9",
}
# What a fetch keeps from the release archive: nothing else is written.
KEPT = ("corpus.jsonl", "queries.jsonl", "qrels/test.tsv")
DATA_DIR = Path(__file__).parent / "datasets" / "beir"  # git-ignored
PREFIX = "beir-"
URI_PREFIX = "beir:"
DEPTH = 100  # hits a search asks for: the default of `search_top_k_max`
# Documents per knowledge.bulk_add (the op takes 500): each is embedded by its own call,
# so a batch must finish inside the client timeout on a slow embedder.
BATCH = 50


def fetch(name: str, data_dir: Path) -> Path:
    """Download one BEIR dataset, check the archive's MD5, and write its corpus,
    queries and test qrels under `data_dir/name`. Archive members are read by name,
    never extracted as paths."""
    if name not in SMALL:
        raise SystemExit(f"--fetch takes one of {', '.join(SMALL)}: {name!r}")
    with httpx.Client(timeout=600, follow_redirects=True) as client:
        r = client.get(RELEASE.format(name=name))
        r.raise_for_status()
    md5 = hashlib.md5(r.content, usedforsecurity=False).hexdigest()
    if md5 != SMALL[name]:
        raise SystemExit(f"{name}.zip has MD5 {md5}, not the published {SMALL[name]}")
    out = data_dir / name
    with zipfile.ZipFile(io.BytesIO(r.content)) as z:
        for member in KEPT:
            target = out / member
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(z.read(f"{name}/{member}"))
    print(f"wrote {', '.join(KEPT)} under {out}", file=sys.stderr)
    return out


def _jsonl(path: Path) -> list[dict]:
    # Read line by line: `str.splitlines` also breaks on U+2028 and its kin, which
    # JSON allows unescaped inside a string.
    with path.open(encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


def read_qrels(path: Path) -> dict[str, dict[str, int]]:
    """A qrels file (`query-id`, `corpus-id`, `score`, tab-separated, under a header) by
    query id, then document id."""
    qrels: dict[str, dict[str, int]] = {}
    for line in path.read_text(encoding="utf-8").splitlines()[1:]:
        if line.strip():
            qid, doc_id, score = line.split("\t")
            qrels.setdefault(qid, {})[doc_id] = int(score)
    return qrels


def load(root: Path) -> tuple[list[dict], dict[str, str], dict[str, dict[str, int]]]:
    """(the corpus as knowledge documents, the test queries by id, their qrels by query
    id then document id). A query no judgement names is left out; a judgement of 0
    stays in the qrels and counts as not relevant. A passage's `metadata` object is its
    document's when it makes the passage a discussion (`discussion_kind`); other metadata,
    such as a public corpus's links or authors, stays out of the document and its tag."""
    qrels = read_qrels(root / "qrels" / "test.tsv")
    queries = {q["_id"]: q["text"] for q in _jsonl(root / "queries.jsonl") if q["_id"] in qrels}
    docs = []
    for row in _jsonl(root / "corpus.jsonl"):
        title, text = row.get("title") or "", row.get("text") or ""
        if text or title:  # a passage with neither has nothing to index
            uri = f"{URI_PREFIX}{row['_id']}"
            doc = {"source_uri": uri, "title": title, "content": text or title}
            if discussion_kind(metadata := row.get("metadata") or {}):
                doc["metadata"] = metadata
            docs.append(doc)
    if not queries:
        raise SystemExit(f"{root}: no query in queries.jsonl has a test judgement")
    return docs, queries, {q: qrels[q] for q in queries}


def corpus_tag(docs: list[dict], embedding_model: str) -> str:
    """A tag naming this exact corpus and the model its chunks were embedded with: a
    search only reads chunks of the server's current model, so a namespace ingested
    under another would score as empty (or lexical only) without failing."""
    return f"beir:{digest([docs, embedding_model])}"


def ingest(
    post: SyncPost, org: str, namespace: str, docs: list[dict], tag: str, keep: bool
) -> None:
    """Add the passages the namespace does not hold yet. `knowledge.bulk_add` never
    supersedes a document's chunks, so a passage sent twice would have its chunks
    indexed twice: one already there with its chunks is skipped (one an interrupted
    write left without chunks is sent again), and the caller sends each batch once. A
    namespace holding anything but this corpus under this model (`tag`) is refused
    before anything is written. A batch of 50 embeds in well under the client timeout;
    after one times out anyway, run the ingest again only once the server has finished
    writing it."""
    rows = listed_documents(post, org, namespace)
    want = {d["source_uri"] for d in docs}
    foreign = sum(r["source_uri"] not in want or tag not in (r.get("tags") or []) for r in rows)
    if foreign:
        raise SystemExit(
            f"{org}/{namespace} holds {foreign} documents of another corpus or embedding model"
        )
    if keep:  # printed first, so a failed ingest leaves the command behind
        print(f"kept; erase it with: {gc_command(org, [namespace])}", file=sys.stderr)
    register_bench_namespace_sync(
        post, org=org, namespace=namespace, description="BEIR corpus", keep=keep
    )
    remember_bench_namespace(org, namespace)
    held = {r["source_uri"] for r in rows if r.get("chunk_count")}
    todo = [d for d in docs if d["source_uri"] not in held]
    for i in range(0, len(todo), BATCH):
        entries = [{**d, "tags": [tag]} for d in todo[i : i + BATCH]]
        post("/v1/knowledge.bulk_add", {"org": org, "namespace": namespace, "entries": entries})
        print(f"ingested {min(i + BATCH, len(todo))}/{len(todo)}", file=sys.stderr)


def ranked_docs(hits: list[dict], query_id: str) -> list[str]:
    """The documents of `hits` in rank order, each once, at its first chunk's rank, and
    never the query's own id."""
    out: list[str] = []
    for h in hits:
        doc_id = h["source_uri"].removeprefix(URI_PREFIX)
        if doc_id != query_id and doc_id not in out:
            out.append(doc_id)
    return out


def graded_ndcg(ranked: Sequence[str], qrels: Mapping[str, int], k: int) -> float:
    """nDCG@k with the graded judgement as the gain (the BEIR convention); 0.0 when no
    document is judged relevant (> 0)."""
    dcg = sum(qrels.get(d, 0) / math.log2(r + 2) for r, d in enumerate(ranked[:k]))
    ideal_gains = sorted((g for g in qrels.values() if g > 0), reverse=True)[:k]
    ideal = sum(g / math.log2(r + 2) for r, g in enumerate(ideal_gains))
    return dcg / ideal if ideal else 0.0


def graded_recall(ranked: Sequence[str], qrels: Mapping[str, int], k: int) -> float:
    """The share of the documents judged relevant (> 0) among the first k; 0.0 when none
    is."""
    relevant = {d for d, g in qrels.items() if g > 0}
    return len(relevant & set(ranked[:k])) / (len(relevant) or 1)


def score(ranked: list[str], qrels: dict[str, int]) -> dict[str, float]:
    """nDCG@10 with the graded judgement as the gain, recall@10 and @100 over the
    documents judged relevant (> 0), and MRR@10."""
    relevant = {d for d, g in qrels.items() if g > 0}
    first = next((r + 1 for r, d in enumerate(ranked[:10]) if d in relevant), None)
    return {
        "ndcg@10": graded_ndcg(ranked, qrels, 10),
        "recall@10": graded_recall(ranked, qrels, 10),
        "recall@100": graded_recall(ranked, qrels, 100),
        "mrr@10": 1.0 / first if first else 0.0,
    }


def means(rows: list[dict]) -> dict[str, float]:
    """Each metric's mean over the query rows, to 4 places."""
    keys = rows[0]["metrics"]
    return {k: round(sum(r["metrics"][k] for r in rows) / len(rows), 4) for k in keys}


def search(
    post: SyncPost,
    org: str,
    namespace: str,
    queries: dict[str, str],
    qrels: dict[str, dict[str, int]],
    params: dict,
    op: Op = "knowledge.search",
    *,
    rerank_default: str | None = None,
) -> dict:
    """The report of `params` over `queries`, judged by `qrels`; `rerank_default` as in
    `knowledge_retrieval.search`."""
    rows = []
    reranked = lexical_fired = literal_ran = 0
    in_force: Counter[str] = Counter()  # answers by the reranker in force, "" for none
    sent = sent_params(op, params)
    # Each document scores once already; `search.query` keeps its default, as an agent gets it.
    fixed = {"collapse_sections": False} if op == "knowledge.search" else {}
    for qid, text in queries.items():
        body = {
            **sent,
            **fixed,
            "org": org,
            "namespace": namespace,
            "namespace_scope": "this",
            "query": text,
            "top_k": DEPTH,
        }
        found = search_hits(post, op, body)
        in_force[found.reranker] += 1
        reranked += found.reranked
        lexical_fired += any(h.get("lexical_score", 0) > 0 for h in found.hits)
        literal_ran += found.literal_ran
        ranked = ranked_docs(found.hits, qid)
        metrics = {**score(ranked, qrels[qid]), "depth": float(len(ranked))}
        rows.append({"id": qid, "cluster": qid, "metrics": metrics})
    if not any(r["metrics"]["depth"] for r in rows):
        raise SystemExit(f"no query found anything in {org}/{namespace}: was it ingested?")
    mode = params.get("search_mode", KnowledgeSearchInput.model_fields["search_mode"].default)
    if mode != "semantic" and not lexical_fired:
        raise SystemExit("the lexical leg never fired: the arm ran as semantic")
    check_arm_reranked(sent, in_force, reranked, rerank_default)
    return {
        "params": sent,  # as sent
        "metrics": means(rows),
        "reranked": reranked,
        "lexical_fired": lexical_fired,
        "literal_ran": literal_ran,
        "queries": rows,
    }


def prefix_reports(
    embedder: Embedder,
    docs: list[dict],
    queries: dict[str, str],
    qrels: dict[str, dict[str, int]],
    dataset: str,
    dims: int,
    store: Path | None,
) -> tuple[dict, dict]:
    """The reports of an exact scan at `embedder`'s full width and at its `dims`-prefix
    (`prefix_dims.rank_both`), scored as `search` scores a search's hits."""
    ids = list(queries)
    ranked = prefix_dims.rank_both(embedder, docs, [queries[q] for q in ids], dims, DEPTH, store)
    instrument = {
        "embedding_model": ranked.model,
        "embedding_dim": ranked.full_dims,
        "dataset": dataset,
        "corpus": digest(docs),
        "queries": digest(queries),
        "qrels": digest(qrels),
        "chunks": ranked.chunks,
        "op": "exact",  # the scan, no op
    }

    def report(width: int, hits: list[list[dict[str, str]]]) -> dict:
        rows = []
        for qid, found in zip(ids, hits, strict=True):
            in_order = ranked_docs(found, qid)
            metrics = {**score(in_order, qrels[qid]), "depth": float(len(in_order))}
            rows.append({"id": qid, "cluster": qid, "metrics": metrics})
        return {
            "instrument": instrument,
            "params": {prefix_dims.ARM: width},
            "settings": {},
            "metrics": means(rows),
            "queries": rows,
        }

    return report(ranked.full_dims, ranked.full_hits), report(dims, ranked.prefix_hits)


def arm_params(pairs: list[str], op: Op = "knowledge.search") -> dict:
    """`parse_params`, refusing `collapse_sections`, which the harness holds on either op."""
    params = parse_params(pairs, op)
    if "collapse_sections" in params:
        held = "false" if op == "knowledge.search" else f"{op}'s default"
        raise SystemExit(f"--param collapse_sections is refused: the harness holds it at {held}")
    return params


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--fetch", metavar="DATASET", help=f"download one of: {', '.join(SMALL)}")
    ap.add_argument("--data-dir", type=Path, default=DATA_DIR, help="where --fetch writes")
    ap.add_argument("--data", type=Path, help="a dataset directory (corpus, queries, qrels)")
    ap.add_argument("--base-url", default=os.environ.get("LOOM_BASE_URL", "http://localhost:7777"))
    ap.add_argument("--token", default=os.environ.get("LOOM_API_KEY", ""))
    ap.add_argument("--org", default="bench")
    ap.add_argument(
        "--namespace",
        help=f"the namespace to ingest into or search, never erased; starts with {PREFIX!r} "
        "(default: a fresh one per run, erased at its end)",
    )
    ap.add_argument("--phase", choices=("ingest", "search", "both"), default="both")
    ap.add_argument(
        "--op",
        choices=OPS,
        default="knowledge.search",
        help="the op searched: knowledge.search, or search.query's knowledge section",
    )
    ap.add_argument("--param", action="append", default=[], help="ranking knob KEY=VALUE")
    ap.add_argument(
        "--setting",
        action="append",
        default=[],
        metavar="NAME",
        help="record the value in force of runtime setting NAME in the report (needs an "
        "admin token), the arm `retrieval_gate.py --arm-setting` compares",
    )
    ap.add_argument("--out", type=Path, help="write the full report (per query) as JSON")
    # Each mode asks no server and answers its own question: a run takes one.
    no_server = ap.add_mutually_exclusive_group()
    no_server.add_argument(
        "--prefix-dims",
        type=int,
        metavar="DIMS",
        help="no Loom server: rank by an exact scan at the embedder's full width and at its "
        "DIMS-prefix, write both reports beside --out and print the prefix's verdict",
    )
    no_server.add_argument(
        "--sign-codes",
        type=int,
        metavar="DIMS",
        help="no Loom server: store the windows' DIMS-prefix as int8 vectors of record and "
        "sign codes, and print whether their scans keep the exact top 10",
    )
    ap.add_argument(
        "--vectors",
        type=Path,
        help="where --prefix-dims and --sign-codes keep the vectors they embedded "
        f"(default {prefix_dims.VECTORS})",
    )
    args = ap.parse_args()
    if args.fetch:
        fetch(args.fetch, args.data_dir)
        return 0
    if not args.data:
        ap.error("--data (a dataset directory) or --fetch is required")
    if args.prefix_dims is not None:
        prefix_dims.refuse_server_flags(ap, args)
        docs, queries, qrels = load(args.data)
        full, prefix = prefix_reports(
            get_embedder(), docs, queries, qrels, args.data.name, args.prefix_dims, args.vectors
        )
        return prefix_dims.finish(full, prefix, args.out)
    if args.sign_codes is not None:
        prefix_dims.refuse_server_flags(ap, args, "--sign-codes")
        docs, queries, _ = load(args.data)
        instrument = {"dataset": args.data.name, "corpus": digest(docs), "queries": digest(queries)}
        found = sign_codes.report(
            get_embedder(), docs, list(queries.values()), args.sign_codes, args.vectors, instrument
        )
        return sign_codes.finish(found, args.out)
    if args.phase != "both" and not args.namespace:
        ap.error(f"--phase {args.phase} needs a --namespace (one ingest, many searches)")

    params = arm_params(args.param, args.op)
    namespace, keep = run_namespace(args.namespace, PREFIX)
    docs, queries, qrels = load(args.data)
    headers = {"Authorization": f"Bearer {args.token}"} if args.token else {}
    base = args.base_url.rstrip("/")
    with httpx.Client(headers=headers) as client:

        def post(path: str, body: dict[str, Any]) -> Any:
            # A resent bulk_add after a 5xx could write its batch twice.
            attempts = 1 if path.endswith("bulk_add") else 3
            return post_json(client, f"{base}{path}", body, attempts=attempts, timeout_s=300.0)

        health = client.get(f"{base}/v1/health", timeout=30)
        if health.status_code != 200:
            raise SystemExit(f"{base}/v1/health answered {health.status_code}: no run")
        instrument = run_metadata(health.json())
        require_real_embedder(instrument)
        instrument["dataset"] = args.data.name
        tag = corpus_tag(docs, instrument["embedding_model"])
        instrument["corpus"] = tag
        instrument["queries"] = digest(queries)
        instrument["qrels"] = digest(qrels)
        # `retrieval_gate.py` judges two reports only when they searched one op.
        instrument["op"] = args.op
        with erase_on_exit_sync(post, org=args.org, keep=keep):
            if args.phase in ("ingest", "both"):
                ingest(post, args.org, namespace, docs, tag, keep)
            if args.phase == "ingest":
                return 0
            instrument["chunks"] = check_corpus(post, args.org, namespace, docs, tag)
            recorded = read_settings(post, settings_to_record(args.setting, args.op))
            report = search(
                post,
                args.org,
                namespace,
                queries,
                qrels,
                params,
                args.op,
                rerank_default=recorded.get(QUERY_RERANK_SETTING),
            )
    report = {"instrument": instrument, "settings": recorded, **report}
    if args.out:
        args.out.write_text(json.dumps(report, indent=1) + "\n")
    print(json.dumps({k: v for k, v in report.items() if k != "queries"}, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
