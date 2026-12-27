"""Document retrieval quality of `knowledge.search`, or of the knowledge section of
`search.query` (`--op`), on a small labelled corpus.

The fixture (`bench/fixtures/knowledge_retrieval/`) is synthetic: handbooks of
four fictional products that share one heading layout, runbooks keyed by error
code, an old and a current version of one policy, design notes and meeting
notes. Each query names its relevant passages as (source_uri, answer text)
pairs: a hit is relevant when it comes from that document and its content holds
that text, so the labels survive a chunker change that keeps each answer inside
one chunk. Queries the corpus cannot answer carry no gold and measure how
similar the top hit still looks.

Two phases, run together by default into a fresh namespace that is erased when
the run ends. To compare arms on one ingest, ingest once into a namespace you
name, which is kept, and search it per arm:

    PYTHONPATH=$PWD .venv/bin/python bench/knowledge_retrieval.py \\
        --base-url http://localhost:7790 --namespace knowledge-retrieval-eval --phase ingest
    PYTHONPATH=$PWD .venv/bin/python bench/knowledge_retrieval.py \\
        --base-url http://localhost:7790 --namespace knowledge-retrieval-eval --phase search \\
        --param search_mode=hybrid --out /tmp/kr.json

A named namespace must start with `knowledge-retrieval-`, the prefix of every
namespace the harness writes, so it never touches anyone else's; it stays until
it is erased with the `loom namespaces-gc` command the ingest prints first. A
run's own fresh namespace (`knowledge-retrieval-run-…`) cannot be named. A
run records the server's embedding model and build (`instrument`) and refuses a
fake embedder.

`--setting NAME` records the value in force of a runtime setting in the report's
`settings`, read with an admin token before the searches: the evidence that a run
changed only by `loom settings set` ran its arm (`bench/retrieval_gate.py
--arm-setting`).

`--param KEY=VALUE` (JSON value, or a plain string) sets one of the ranking
knobs of `knowledge.search` (`SEARCH_FIELDS`), so two arms differ by one flag;
the depth, scope, filters, order and reply shape the harness fixes (`FIXED_FIELDS`)
and any other key are refused, and a search over a namespace that does not hold exactly
the fixture's documents fails the run, as does an answer that names a field the arm
sent in `ignored_args`, or in `applied` as served otherwise. An arm on
`knowledge.search` that leaves `rerank` out runs with `rerank="none"`, whatever the
deployment default, and an arm whose reranker did not run as it says fails
(`check_arm_reranked`).

`--op search.query` asks `search.query` for its knowledge section alone and scores that
section's hits, as an agent gets them: under the similarity floor and with `literal` at
that op's default unless the arm sets it. Its arms set the knobs `search.query` takes
(`QUERY_FIELDS`), the floor `min_similarity` and `rerank` among them. An arm that leaves
`rerank` out reranks its section as the deployment does by default, which the report
counts in `reranked` and records in `settings` (`knowledge_search_rerank_default`, read
with an admin token as `--setting` reads), and fails when its answers disagree with that
default; an arm that names a reranker, or `none`, fails when it did not run as it says,
as on `knowledge.search`. A reranker pair on this op names `rerank` in both arms, `none`
or the reranker in force on its baseline: a baseline that leaves `rerank` out runs at
the default, which may be the treatment's reranker. On either op, `literal_ran` counts
the queries whose literal passes ran (the knowledge leg's `literal` in `coverage`), and
a query whose passes failed (`dropped`) fails the run.

Reports recall@1/5/10 (a query counts when any relevant passage is in the top k,
so a query listing two accepted passages counts either), MRR, all-gold recall@10
and passage-level nDCG@10 (both reward finding every listed passage; see
`score_query`), overall and per query kind, plus the mean cosine similarity of
the top hit on answerable and on unanswerable queries (every hit carries one, in
every mode). A hybrid or lexical arm whose lexical leg never fired fails the run.
The `freshness` and `multi` kinds hold three and five queries, so their per-kind
figures are coarse; a superseded policy ranked above the current one shows in a
freshness query's R@1, MRR and nDCG@10, not its R@5. Ingesting embeds 21
documents: a few cents with a hosted embedder, free with a local one.

Two arms are compared per query, not by their means. `--compare` reads `--out`
reports and asks no server: the first is the baseline, each other one a pass of
the treatment.

    PYTHONPATH=$PWD .venv/bin/python bench/knowledge_retrieval.py \\
        --compare /tmp/kr.json /tmp/kr_rerank_1.json /tmp/kr_rerank_2.json

It prints every report's metrics, overall and per query kind, and with a
treatment the mean of the treatments minus the baseline per query, with its
interval from `bench.bootstrap.paired_bootstrap` over each row's `cluster` (the
fixture's: the queries whose results move together, one question asked of each
product and the queries that share a gold chunk), and how many treatment scores
are below the baseline's. The lower bound is what a change ships on. Reports pair
by query `id`, only when their `instrument` names the same corpus, queries, chunk
count, embedder and op (`PAIRED_BY`).

`--prefix-dims DIMS` asks no server: it ranks the fixture's windows for each answerable
query by an exact scan at the configured embedder's full width and at its renormalised
DIMS-prefix, writes the two reports beside `--out`, which `--compare` pairs, and prints the
prefix's verdict against the full width (`bench/prefix_dims.py`), unresolved on every kind
of a fixture this small.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import secrets
import sys
from collections import Counter, defaultdict
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, NamedTuple, get_args

import httpx

from bench._http import post_json
from bench.bench_namespaces import (
    SyncPost,
    erase_on_exit_sync,
    gc_command,
    register_bench_namespace_sync,
    remember_bench_namespace,
)
from bench.bootstrap import paired_bootstrap
from bench.quality import run_metadata
from bench.retrieval_gate import QUERY_RERANK_SETTING, served_default_reranker
from server.knowledge.api.models_knowledge import KnowledgeSearchInput
from server.memory.api.models_loom_search import SearchInput

if TYPE_CHECKING:
    from server.embedding.embedder import Embedder

FIXTURE = Path(__file__).parent / "fixtures" / "knowledge_retrieval"
KS = (1, 5, 10)
TOP_K = max(KS)
# The ops a run searches through: `knowledge.search`, or `search.query` asked for its
# knowledge section alone.
Op = Literal["knowledge.search", "search.query"]
OPS: tuple[Op, ...] = get_args(Op)


def digest(value: object) -> str:
    """A short digest of a JSON value, so two reports pair only over the same inputs."""
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()[:12]


def fixture_tag(docs: list[dict]) -> str:
    """A tag naming this version of the corpus, put on every ingested document so a
    search can tell an ingest of an older corpus from this one."""
    return f"fixture:{digest(docs)}"


def load_fixture(root: Path) -> tuple[list[dict], list[dict]]:
    docs = json.loads((root / "corpus.json").read_text())
    lines = (root / "queries.jsonl").read_text().splitlines()
    queries = [json.loads(line) for line in lines if line and not line.startswith("//")]
    return docs, queries


def relevant(hit: dict, gold: list[list[str]]) -> list[int]:
    """The indexes of the gold passages `hit` holds."""
    content = hit["content"]
    return [i for i, (uri, text) in enumerate(gold) if hit["source_uri"] == uri and text in content]


def score_query(hits: list[dict], gold: list[list[str]]) -> dict[str, float]:
    """Per-query metrics. A gold passage counts once, at the rank of the first hit that
    holds it. nDCG is passage-level: each passage discounted at that rank, over the
    ideal of one passage per rank, capped at 1 (a chunk holding two passages credits
    both at its rank). At the default chunk size every passage of one query sits in a
    chunk of its own, so the cap never applies there; compare nDCG across chunkings with that
    in mind."""
    found: dict[int, int] = {}
    for rank, hit in enumerate(hits, start=1):
        for g in relevant(hit, gold):
            found.setdefault(g, rank)
    first = min(found.values(), default=None)
    out = {f"recall@{k}": float(first is not None and first <= k) for k in KS}
    # `hits` is the top TOP_K, so every found passage is within it.
    out[f"all_gold@{TOP_K}"] = float(len(found) == len(gold))
    out["mrr"] = 1.0 / first if first else 0.0
    dcg = sum(1.0 / math.log2(r + 1) for r in found.values())
    ideal = sum(1.0 / math.log2(r + 1) for r in range(1, min(len(gold), TOP_K) + 1))
    out[f"ndcg@{TOP_K}"] = min(1.0, dcg / ideal) if ideal else 0.0
    return out


def mean_by_kind(rows: list[dict]) -> dict[str, dict[str, float]]:
    groups: dict[str, list[dict]] = defaultdict(list)
    for r in rows:
        groups["all"].append(r)
        groups[r["kind"]].append(r)
    out = {}
    for kind, items in sorted(groups.items()):
        keys = items[0]["metrics"].keys()
        out[kind] = {k: round(sum(i["metrics"][k] for i in items) / len(items), 3) for k in keys}
        out[kind]["n"] = len(items)
    return out


# Fields that define the measurement: the depth the metrics are computed at, what is
# searched, the filters that would score a subset of the corpus as the whole, and the
# order and its cursor: a page ordered by date is not a ranking these metrics score.
# `known_as_of` is one of those filters and stays unset: a record time reads the passages
# the namespace held at that instant, not the corpus `check_corpus` counted. `match`,
# `contains` and `contains_whole` are three more: the queries ask by meaning, and a search
# that keeps only the passages holding every word or a literal, whole or not, is measured
# by the literal leg of `bench/documents_scale.py`. `include_hidden` stays unset too: it
# adds the passages an original hid, which no agent's search reads. `include_turns` lists
# a meeting hit's turns, which changes no ranking, and `coverage` how much the answer's
# coverage block lists. `page` reads a later page and `reply_chars` cuts the reply, so a
# run scores the first page whole. `snippet_chars` cuts each hit's text, `fields` keeps
# some of its fields and `format` lays the hits out as a table: they shape the hits a
# run reads, never which hits rank where. `sources` and `kinds` keep the documents of
# some sources, and `date` picks the date `since` and `until` compare: more filters.
# `exclude` leaves out hits a caller has seen, which no query of a run has.
FIXED_FIELDS = (
    "top_k",
    "org",
    "namespace",
    "namespaces",
    "namespace_scope",
    "query",
    "match",
    "contains",
    "contains_whole",
    "tags",
    "tags_every",
    "exclude_tags",
    "uri_prefix",
    "since_seconds",
    "since",
    "until",
    "date",
    "sources",
    "kinds",
    "session_ids",
    "source_classes",
    "formats",
    "block_types",
    "known_as_of",
    "live_sources",
    # `linked_to`, `not_linked` and `facets` keep documents by their links or facet
    # values before ranking: filters.
    "linked_to",
    "not_linked",
    "facets",
    # The fixture promotes no definition, so `glossary` would add nothing to measure.
    "glossary",
    "glossary_namespaces",
    # The run's namespace archives nothing, so `lifecycle` would change no hit; its
    # `exclude_archived` is one more filter.
    "lifecycle",
    # The fixture's documents name no author kind, so `machine_authored` would move no hit.
    "machine_authored",
    # The fixture is upserted, not mirrored from a source, so `include_per_item`, which
    # scopes mirrored copies, would move no hit, and `recheck_permissions`, which rechecks
    # a mirrored copy's access at its source, would recheck none.
    "include_per_item",
    "recheck_permissions",
    # `audience` serves only what a named reader may also read: one more filter.
    "audience",
    "order",
    "cursor",
    # The run's namespace holds no citation credit, so `citation_prior` would move no hit;
    # `relied_on_sweep.py --op knowledge.search` measures it on use-labelled documents.
    "citation_prior",
    "include_hidden",
    "include_turns",
    "coverage",
    "page",
    "reply_chars",
    "snippet_chars",
    "fields",
    "format",
    "exclude",
    # `expand` adds each hit's links after ranking, `facet_counts` counts facet values over
    # the filtered items and `facet_values` caps the values each lists: reply shape, which
    # moves no hit.
    "expand",
    "facet_counts",
    "facet_values",
)
# The ranking knobs an arm may set. An allow-list: a field added to knowledge.search later
# is refused until it is named here, and the unit test fails until it is in one list.
SEARCH_FIELDS = frozenset(
    (
        "search_mode",
        "lexical_weight",
        "narrow_spans",
        "collapse_sections",
        "collapse_documents",
        "dedupe",
        "rerank",
        "brute_force",
        "literal",
        "prefer",
        "rewrite",
    )
)
# The knobs a `search.query` arm may set: those of `knowledge.search` it takes, and its
# similarity floor.
QUERY_FIELDS = frozenset({*(SEARCH_FIELDS & set(SearchInput.model_fields)), "min_similarity"})


def parse_params(pairs: list[str], op: Op = "knowledge.search") -> dict:
    """`KEY=VALUE` pairs as search fields; a key outside the knobs `op` takes
    (SEARCH_FIELDS, or QUERY_FIELDS for `search.query`) is refused. A `rerank` is
    stripped, as the server reads it, and refused when it is no string or is empty once
    stripped: the server reads an empty one as its default, which an arm on
    `knowledge.search` never runs with (`sent_params`), so on either op an arm names a
    reranker or `none`, or leaves `rerank` out."""
    knobs = QUERY_FIELDS if op == "search.query" else SEARCH_FIELDS
    out = {}
    for pair in pairs:
        if "=" not in pair:
            raise SystemExit(f"--param {pair!r} needs KEY=VALUE")
        key, _, raw = pair.partition("=")
        if key in FIXED_FIELDS:
            raise SystemExit(
                f"--param {key} is refused: the harness fixes depth, scope, filters, order"
                " and reply shape"
            )
        if key not in knobs:
            raise SystemExit(f"--param {key} is refused: not a ranking knob an arm may set on {op}")
        try:
            out[key] = json.loads(raw)
        except json.JSONDecodeError:
            out[key] = raw
    if "rerank" in out:
        rerank = out["rerank"]
        if not isinstance(rerank, str) or not rerank.strip():
            raise SystemExit("--param rerank is refused: name a reranker or none, or leave it out")
        out["rerank"] = rerank.strip()
    return out


def read_settings(post: SyncPost, names: list[str]) -> dict[str, Any]:
    """The value in force of each runtime setting `names` holds, as the server lists it
    (`/v1/admin/settings.list`, an admin read): what a report records (`--setting`) so
    the gate of a setting arm can tell its two runs apart (`retrieval_gate.py
    --arm-setting`). A name the server has no setting of is refused."""
    out: dict[str, Any] = {}
    for name in names:
        rows = post("/v1/admin/settings.list", {"prefix": name})["settings"]
        found = [row["value"] for row in rows if row["name"] == name]
        if not found:
            raise SystemExit(f"--setting {name}: the server has no such setting")
        out[name] = found[0]
    return out


def settings_to_record(names: list[str], op: Op) -> list[str]:
    """The runtime settings a report records, each once: the `--setting` names, and on
    `search.query` the default reranker, which ranks an arm that leaves `rerank` out, so
    the gate refuses a pair whose reranker changed between the arms."""
    rerank = [QUERY_RERANK_SETTING] if op == "search.query" else []
    return list(dict.fromkeys([*names, *rerank]))


# Every namespace the harness writes starts with this; a named one must too, so the
# harness never registers, fills or prints an erase command for anyone else's. A
# run's own fresh namespace has a sub-prefix a caller may not name, so no named run
# writes into a concurrent run's namespace.
PREFIX = "knowledge-retrieval-"


def require_real_embedder(instrument: dict) -> None:
    """Refuse a run whose server embeds with no model or a fake one: its numbers would
    measure trigram overlap, not retrieval."""
    model = instrument["embedding_model"]
    if not model or model.startswith("fake"):
        raise SystemExit(f"embedding model {model!r} is unknown or fake: no numbers")


def run_namespace(named: str | None, prefix: str = PREFIX) -> tuple[str, bool]:
    """(the namespace a run uses, whether it outlives the run). A named namespace is
    kept for later search arms; a made-up one (`<prefix>run-…`) is erased when the run
    ends."""
    fresh = f"{prefix}run-"
    if named:
        if not named.startswith(prefix) or named.startswith(fresh):
            raise SystemExit(f"--namespace must start with {prefix!r}, not {fresh!r}: {named!r}")
        return named, True
    return f"{fresh}{secrets.token_hex(4)}", False


def ingest(post: SyncPost, org: str, namespace: str, docs: list[dict], keep: bool) -> None:
    if keep:  # printed first, so a failed ingest leaves the command behind
        print(f"kept; erase it with: {gc_command(org, [namespace])}", file=sys.stderr)
    register_bench_namespace_sync(
        post, org=org, namespace=namespace, description="knowledge retrieval fixture", keep=keep
    )
    remember_bench_namespace(org, namespace)
    tag = fixture_tag(docs)
    for d in docs:
        body = {"org": org, "namespace": namespace, **d, "tags": [*d["tags"], tag]}
        post("/v1/knowledge.upsert", body)
    print(f"ingested {len(docs)} documents into {org}/{namespace}", file=sys.stderr)


def listed_documents(post: SyncPost, org: str, namespace: str) -> list[dict]:
    """Every live document of the namespace (`knowledge.list`, all pages)."""
    rows: list[dict] = []
    cursor = None
    while True:
        page = post(
            "/v1/knowledge.list",
            {
                "org": org,
                "namespace": namespace,
                "limit": 500,
                "cursor": cursor,
                "fields": ["tags", "chunk_count"],
            },
        )
        rows.extend(page["rows"])
        cursor = page.get("next_cursor")
        if not cursor:
            return rows


def check_corpus(
    post: SyncPost, org: str, namespace: str, docs: list[dict], tag: str | None = None
) -> int:
    """Refuse a namespace whose documents are not exactly `docs`, each carrying `tag`
    (default: this fixture's) and holding a chunk: an older or partial ingest skews
    every number without failing a query. Returns its chunk count, which names the
    chunking the run measured."""
    tag = tag or fixture_tag(docs)
    rows = listed_documents(post, org, namespace)
    have = {row["source_uri"] for row in rows}
    stale = sum(tag not in (row.get("tags") or []) for row in rows)
    empty = sum(not row.get("chunk_count") for row in rows)
    want = {d["source_uri"] for d in docs}
    if have != want or stale or empty:
        raise SystemExit(
            f"{org}/{namespace} is not this corpus: missing {len(want - have)}, "
            f"extra {len(have - want)}, from another version {stale}, without chunks "
            f"{empty}; ingest into a fresh namespace"
        )
    return sum(int(row.get("chunk_count") or 0) for row in rows)


def check_reranked(
    rerank: str, in_force: Counter[str], reranked: int, named_by: str = "the arm"
) -> None:
    """Fail an arm whose reranker did not run as `named_by` names it, given the answers
    under each reranker in force (`in_force`, "" for none) and the answers a reranker was
    applied to (`reranked`): `none` with a reranked answer; a named reranker applied to no
    answer, such as one not in force (`builtin:openai` on a read that may call no model, a
    recorded default the server refused) or one skipped on every query; an answer under
    another reranker or under none, such as one from a replica that has not yet read a
    change of the default. A reranker skipped on a query (too few hits, a timeout) leaves
    `reranked_by` empty, so a rerank arm needs one reranked answer, not every one. The
    refusals quote a reranker's name and write `none` bare, which a recorded empty default
    also names."""
    named = _reranker_named(rerank)
    if rerank == "none" and reranked:
        raise SystemExit(
            f"a reranker was applied to {reranked} of the answers, though {named_by} names none"
        )
    if rerank != "none" and not reranked:
        raise SystemExit(
            f"{named_by} names {named}, which was applied to no answer: it did not run"
        )
    want = "" if rerank == "none" else rerank
    if others := sorted((name, n) for name, n in in_force.items() if name != want):
        counts = ", ".join(f"{_reranker_named(name)} ({n})" for name, n in others)
        raise SystemExit(f"answers ran under {counts}, though {named_by} names {named}")


def _reranker_named(name: str) -> str:
    """A reranker as a refusal names it: its name quoted, or `none` bare for no reranker
    (`""` in force, `none` named)."""
    return "none" if name in ("", "none") else repr(name)


def check_arm_reranked(
    sent: dict, in_force: Counter[str], reranked: int, default: str | None
) -> None:
    """Hold an arm to the reranker it names: the `rerank` it sent, or, for a
    `search.query` arm that leaves it out, the default its report records
    (`QUERY_RERANK_SETTING`) when there is one, as the server serves it
    (`served_default_reranker`)."""
    if "rerank" in sent:
        check_reranked(sent["rerank"], in_force, reranked)
    elif default is not None:
        named = served_default_reranker(default)
        check_reranked(named, in_force, reranked, QUERY_RERANK_SETTING)


def sent_params(op: Op, params: dict) -> dict:
    """The knobs an arm sends through `op`: `params`, and on `knowledge.search` the
    reranker it names, `none` when it leaves `rerank` out, whatever the deployment default.
    On `search.query` an arm that leaves `rerank` out runs at the deployment's default
    reranker, none unless one is set."""
    if op == "search.query":
        return dict(params)
    return {**params, "rerank": params.get("rerank", "none")}


class Hits(NamedTuple):
    """One search's hits, best first, the reranker in force ("" when none), whether it was
    applied to them and whether the search's literal passes ran."""

    hits: list[dict]
    reranker: str
    reranked: bool
    literal_ran: bool


def search_hits(post: SyncPost, op: Op, body: dict[str, Any]) -> Hits:
    """The `Hits` of the search `body` asks through `op`: the answer's own on
    `knowledge.search`, the knowledge section's on a `search.query` asked for that section
    alone. The passes ran when the knowledge leg of the answer's coverage reads `literal`
    `first` or `none`; none run under `literal: "off"` or for a query that names no
    identifier. The reranker in force is the endpoint of that leg's `rerank`, which the
    leg carries whether the reranker was applied or skipped, and leaves out when none was
    in force. A reranked answer whose leg names no reranker fails the run: that server does
    not report what the harness checks. An answer that ignored an argument or served one it
    was sent otherwise (`applied`, such as `rewrite` on a deployment that turned it off), a
    section that failed, was cut off or was skipped, and literal passes that failed
    (`dropped`) fail the run: the arm did not run as sent."""
    if op == "search.query":
        body = {**body, "sections": ["knowledge"]}
    # The full view: the summary one may cut the leg to its state, `literal` with it.
    out = post(f"/v1/{op}", {**body, "coverage": "full"})
    if out.get("ignored_args"):
        raise SystemExit(f"{op} ignored {out['ignored_args']}: the arm did not run")
    if served_otherwise := [a for a in out.get("applied") or () if a.get("field") in body]:
        raise SystemExit(f"{op} served {served_otherwise} otherwise than sent: the arm did not run")
    answer = out["knowledge"] if op == "search.query" else out
    if unsearched := answer.get("error") or answer.get("cut_off") or answer.get("skipped"):
        raise SystemExit(f"the knowledge section was not searched: {unsearched}")
    legs = (out.get("coverage") or {}).get("legs", ())
    leg = next((one for one in legs if one["leg"] == "knowledge"), {})
    literal = leg.get("literal")
    if literal == "dropped":
        raise SystemExit("the literal passes failed on a query: the arm did not run as sent")
    reranker = (leg.get("rerank") or {}).get("endpoint", "")
    if answer.get("reranked_by") and not reranker:
        raise SystemExit(
            f"an answer was reranked by {answer['reranked_by']!r}, though the knowledge leg of"
            " its coverage names no reranker in force: the harness needs a server that"
            " reports it there"
        )
    return Hits(
        answer["results"],
        reranker,
        bool(answer.get("reranked_by")),
        literal in ("first", "none"),
    )


def search(
    post: SyncPost,
    org: str,
    namespace: str,
    queries: list[dict],
    params: dict,
    op: Op = "knowledge.search",
    *,
    rerank_default: str | None = None,
) -> dict:
    """The report of `params` over `queries`. `rerank_default`, the default reranker the
    run recorded, holds a `search.query` arm that leaves `rerank` out to it."""
    rows, top_answerable, top_unanswerable = [], [], []
    any_hits = False
    lexical_fired = 0  # queries with a hit the lexical leg scored
    literal_ran = 0  # queries whose literal passes ran
    in_force: Counter[str] = Counter()  # answers by the reranker in force, "" for none
    reranked = 0  # answers a reranker was applied to
    sent = sent_params(op, params)
    no_hits = {"answerable": 0, "unanswerable": 0}
    for q in queries:
        body = {
            **sent,
            "org": org,
            "namespace": namespace,
            "namespace_scope": "this",
            "query": q["query"],
            "top_k": TOP_K,
        }
        found = search_hits(post, op, body)
        hits = found.hits
        lexical_fired += any(h.get("lexical_score", 0) > 0 for h in hits)
        literal_ran += found.literal_ran
        in_force[found.reranker] += 1
        reranked += found.reranked
        if not hits:
            no_hits["answerable" if q["gold"] else "unanswerable"] += 1
        elif q["gold"]:
            top_answerable.append(hits[0]["similarity"])
        else:
            top_unanswerable.append(hits[0]["similarity"])
        if not q["gold"]:
            continue
        any_hits = any_hits or bool(hits)
        m = score_query(hits, q["gold"])
        rows.append({"id": q["id"], "cluster": q["cluster"], "kind": q["kind"], "metrics": m})
    if not any_hits:
        raise SystemExit(f"no query found anything in {org}/{namespace}: was it ingested?")
    # A hybrid search over a corpus with no lexical statistics runs its vector leg alone.
    mode = params.get("search_mode", KnowledgeSearchInput.model_fields["search_mode"].default)
    if mode != "semantic" and not lexical_fired:
        raise SystemExit("the lexical leg never fired: the arm ran as semantic")
    check_arm_reranked(sent, in_force, reranked, rerank_default)
    return {
        "params": sent,
        "metrics": mean_by_kind(rows),
        # The gap between the two is the room a similarity floor has to abstain.
        # Means over the queries that returned a hit; `no_hits` counts the others of each
        # kind (an unanswerable query with none abstained, an answerable one missed).
        "top_similarity": {
            "answerable": round(sum(top_answerable) / max(1, len(top_answerable)), 3),
            "unanswerable": round(sum(top_unanswerable) / max(1, len(top_unanswerable)), 3),
            "no_hits": no_hits,
        },
        "lexical_fired": lexical_fired,
        "literal_ran": literal_ran,
        "reranked": reranked,
        "misses@5": [r["id"] for r in rows if not r["metrics"]["recall@5"]],
        "queries": rows,
    }


def prefix_reports(
    embedder: Embedder, docs: list[dict], queries: list[dict], dims: int, store: Path
) -> tuple[dict, dict]:
    """The reports of an exact scan at `embedder`'s full width and at its `dims`-prefix
    (`prefix_dims.rank_both`) over the answerable queries, scored as `search` scores a
    search's hits."""
    from bench import prefix_dims  # the write path's import: seconds a server run never needs

    answerable = [q for q in queries if q["gold"]]
    asked = [q["query"] for q in answerable]
    ranked = prefix_dims.rank_both(embedder, docs, asked, dims, TOP_K, store)
    instrument = {
        "embedding_model": ranked.model,
        "embedding_dim": ranked.full,
        "fixture": fixture_tag(docs),
        "queries": digest(queries),
        "chunks": ranked.chunks,
        "op": "exact",  # the scan, no op
    }

    def report(width: int, hits: list[list[dict[str, str]]]) -> dict:
        rows = [
            {
                "id": q["id"],
                "cluster": q["cluster"],
                "kind": q["kind"],
                "metrics": score_query(found, q["gold"]),
            }
            for q, found in zip(answerable, hits, strict=True)
        ]
        return {
            "instrument": instrument,
            "params": {prefix_dims.ARM: width},
            "settings": {},
            "metrics": mean_by_kind(rows),
            "queries": rows,
        }

    return report(ranked.full, ranked.full_hits), report(dims, ranked.prefix_hits)


# What makes two reports one measurement: the corpus, the query set, the chunking, the
# embedder and the op searched.
PAIRED_BY = ("fixture", "queries", "chunks", "embedding_model", "embedding_dim", "op")


def _paired_by(report: dict) -> dict[str, Any]:
    """The `PAIRED_BY` fields of `report`; one written before the op was recorded
    searched `knowledge.search`."""
    instrument = {"op": "knowledge.search", **report["instrument"]}
    return {k: instrument[k] for k in PAIRED_BY}


def compare(baseline: dict, treatments: list[dict]) -> dict[str, dict]:
    """Reports the harness wrote, side by side: per query kind its `n` and, per metric,
    each report's mean (`values`, the baseline first). With a treatment, also `delta`,
    the paired bootstrap over the fixture's clusters of each query's mean over the
    treatments minus its baseline score, and `below`, how many treatment scores are
    under the baseline's (a query that drops in one treatment and gains in another
    shows there, not in the mean). Reports that differ on a `PAIRED_BY` field are
    refused; those that agree scored the same queries."""
    paired = _paired_by(baseline)
    for treatment in treatments:
        differ = [k for k, value in _paired_by(treatment).items() if value != paired[k]]
        if differ:
            raise SystemExit(f"the reports are not one measurement: they differ on {differ}")
    # By id: the bootstrap draws clusters by position, so its bounds follow the order of
    # the rows, and two files of one run must give one interval.
    rows = [sorted(r["queries"], key=lambda q: q["id"]) for r in (baseline, *treatments)]
    means = [mean_by_kind(r) for r in rows]
    out: dict[str, dict] = {}
    for kind, base_means in means[0].items():
        base, *others = ([q for q in r if kind in ("all", q["kind"])] for r in rows)
        metrics: dict[str, dict] = {}
        for metric in (m for m in base_means if m != "n"):
            row: dict[str, Any] = {"values": [m[kind][metric] for m in means]}
            if others:
                scores = [[q["metrics"][metric] for q in other] for other in others]
                deltas = [
                    sum(per_query) / len(others) - b["metrics"][metric]
                    for b, per_query in zip(base, zip(*scores, strict=True), strict=True)
                ]
                row["delta"] = paired_bootstrap(deltas, [q["cluster"] for q in base])
                row["below"] = sum(
                    s < b["metrics"][metric]
                    for one in scores
                    for b, s in zip(base, one, strict=True)
                )
            metrics[metric] = row
        out[kind] = {"n": base_means["n"], "metrics": metrics}
    return out


def print_comparison(paths: list[Path]) -> None:
    """What `--compare` prints: each report's instrument, arm and top-hit similarity (a
    `--prefix-dims` report has none), then `compare` by query kind, the paired delta in
    percentage points."""
    reports = [json.loads(p.read_text()) for p in paths]
    result = compare(reports[0], reports[1:])
    for i, (path, report) in enumerate(zip(paths, reports, strict=True)):
        print(f"{'treatment' if i else 'baseline'} {path}")
        for field in ("instrument", "params", "top_similarity"):
            if field in report:
                print(f"  {field} {json.dumps(report[field])}")
    for kind, block in result.items():
        print(f"{kind} (n={block['n']})")
        for metric, row in block["metrics"].items():
            line = f"  {metric:<12}" + "".join(f" {v:.3f}" for v in row["values"])
            if "delta" in row:
                line += f"  {row['delta'].line(unit='pp', scale=100)}"
                line += f"; {row['below']} treatment scores below the baseline"
            print(line)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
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
    ap.add_argument(
        "--compare",
        nargs="+",
        type=Path,
        metavar="REPORT",
        help="offline: print the metrics of the --out reports named, the first as the "
        "baseline, and the paired interval of the others against it; no server is asked",
    )
    ap.add_argument(
        "--prefix-dims",
        type=int,
        metavar="DIMS",
        help="no Loom server: rank by an exact scan at the embedder's full width and at its "
        "DIMS-prefix, write both reports beside --out and print the prefix's verdict",
    )
    ap.add_argument(
        "--vectors",
        type=Path,
        help="where --prefix-dims keeps the vectors it embedded (default bench/datasets/vectors/)",
    )
    args = ap.parse_args()
    if args.compare:
        print_comparison(args.compare)
        return 0
    if args.prefix_dims is not None:
        from bench import prefix_dims
        from server.embedding.embedder import get_embedder

        prefix_dims.refuse_server_flags(ap, args)
        store = args.vectors or prefix_dims.VECTORS
        docs, queries = load_fixture(FIXTURE)
        full, prefix = prefix_reports(get_embedder(), docs, queries, args.prefix_dims, store)
        return prefix_dims.finish(full, prefix, args.out)
    if args.phase != "both" and not args.namespace:
        ap.error(f"--phase {args.phase} needs a --namespace (one ingest, many searches)")

    params = parse_params(args.param, args.op)
    namespace, keep = run_namespace(args.namespace)
    docs, queries = load_fixture(FIXTURE)
    headers = {"Authorization": f"Bearer {args.token}"} if args.token else {}
    base = args.base_url.rstrip("/")
    with httpx.Client(headers=headers) as client:

        def post(path: str, body: dict[str, Any]) -> Any:
            return post_json(client, f"{base}{path}", body, attempts=3, timeout_s=120.0)

        health = client.get(f"{base}/v1/health", timeout=30)
        if health.status_code != 200:
            raise SystemExit(f"{base}/v1/health answered {health.status_code}: no run")
        instrument = run_metadata(health.json())
        require_real_embedder(instrument)
        # Two reports pair only when they scored one corpus, one query set and one chunking.
        instrument["fixture"] = fixture_tag(docs)
        instrument["queries"] = digest(queries)
        # `retrieval_gate.py` judges two reports only when they searched one op.
        instrument["op"] = args.op
        with erase_on_exit_sync(post, org=args.org, keep=keep):
            if args.phase in ("ingest", "both"):
                ingest(post, args.org, namespace, docs, keep)
            if args.phase == "ingest":
                return 0
            instrument["chunks"] = check_corpus(post, args.org, namespace, docs)
            recorded = read_settings(post, settings_to_record(args.setting, args.op))
            report = search(
                post,
                args.org,
                namespace,
                queries,
                params,
                args.op,
                rerank_default=recorded.get(QUERY_RERANK_SETTING),
            )
    report = {"instrument": instrument, "settings": recorded, **report}
    if args.out:
        args.out.write_text(json.dumps(report, indent=1) + "\n")
    summary = {k: v for k, v in report.items() if k != "queries"}
    print(json.dumps(summary, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
