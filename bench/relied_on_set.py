"""A labelled relevance set from what agents actually relied on.

Every ranking lever in loom has sat default-off for the same reason: the A/B
that judged it had 12, 24 or 60 items, and twelve items cannot separate an
MRR of 0.713 from 0.709. Loom already writes the labels a bigger set needs:

  * `loom.search_trace_log` — the query (when the namespace consented to
    capture), the keys returned and the order they came back in;
  * `loom.memory_usage_events` with `event_type IN ('used', 'used_cited')` (an
    agent's label, or memory.ask's cited-key credit) — the memories an
    answer relied on. `memory.ask` credits every memory it cited; an agent's
    `run.complete` credits `memories_used`; `memory.outcome` credits by hand.

Joined, a trace whose returned keys were later relied on inside a short
window is a (query, gold_keys) pair labelled by use, not by a judge. This
script writes those pairs in the shape `bench/retrieval_recall.py` consumes
(one dataset per namespace), with the instrument recorded alongside,
so every rank term can be swept against thousands of
pairs with a bootstrap interval before a default moves.

    python bench/relied_on_set.py --org <org> --days 7 \\
        --out-dir bench/datasets/relied_on

The join is by time, not by id: `search_trace_log.run_id` is usually empty and
`memory_usage_events` has no trace id, while `memory.ask` credits its citations seconds
after its own search. `--window-seconds` (120) bounds the pairing; `--min-relied` (1) is
how many returned keys must have been relied on for a trace to become a question.

Only namespaces that consented to capture (`capture_generation_io`) carry
query text; the rest log a blank query and are skipped (usually most of
them — turn it on for bench namespaces). Reads ClickHouse
directly through `server.core.ch` (the server's own `.env`), read-only.

`--kind document --queries FILE` labels documents instead, by their citation
credits (`loom.citation_credits`: a checked citation of the document, against
the run that cited it). Loom stores no question text for a document read, so
FILE is the caller's JSONL of `{"run_id", "query"}`, such as a bench harness's
log of the questions it asked with their run ids. A run's question becomes a
pair when the run credited at least `--min-relied` of the documents its read
receipts say it was served; a credit for a document the run was not served is
dropped and counted. Each question also names the gold documents a run that did
not ask it credited too (`gold_credited_elsewhere`), within the window a search's
citation prior reads (`--prior-days`, default the deployment's
`retention_read_receipts_days`, its stored override included): the prior counts
the asking run's own credit of its gold, and the sweep reads the prior's lift
again on these alone.

    python bench/relied_on_set.py --org <org> --days 7 --kind document \\
        --queries runs.jsonl

The document sets go to `bench/datasets/relied_on_documents` unless `--out-dir`
names another directory, since the memory sets' directory holds files of the same
names.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, NamedTuple

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

# Where each kind's datasets go unless --out-dir names a directory: both kinds name a
# namespace's file `<org>__<namespace>.json`, so one kind never overwrites the other's.
OUT_DIRS = {"memory": "bench/datasets/relied_on", "document": "bench/datasets/relied_on_documents"}


@dataclass
class Pair:
    query: str
    returned_keys: list[str]
    relied_keys: list[str]
    ts: datetime
    agent: str = ""
    shape: str = ""  # search_trace_log.shape_sha256 of the labelling retrieval
    # rank (1-based) at which each relied key was SHOWN by the labelling
    # retrieval. A label is a click on a ranked list: it carries the list's
    # position bias, and the sweep weights it by 1/propensity(rank) to undo
    # that.
    shown_ranks: dict[str, int] = field(default_factory=dict)
    # A document question's relied keys that a run other than the ones that
    # asked it credited too; None for a memory question.
    credited_elsewhere: list[str] | None = None


@dataclass
class NamespaceSet:
    org: str
    namespace: str
    pairs: list[Pair] = field(default_factory=list)


def pair_traces(
    traces: list[dict[str, Any]],
    used: list[dict[str, Any]],
    *,
    window_seconds: int = 120,
    min_relied: int = 1,
) -> list[Pair]:
    """Pure core. `traces`: rows with ts, query, returned_keys, agent.
    `used`: rows with ts, memory_key (already resolved from memory_id).
    A trace pairs with every `used` key whose event lands in
    [trace.ts, trace.ts + window]; the trace becomes a pair when at least
    `min_relied` of its returned keys were relied on. Keys relied on but not
    returned are dropped — they label a different retrieval, not this one.
    A blank query never becomes a pair. Later traces take precedence for the
    same used event only in the sense that both may claim it; a used event
    is evidence for every retrieval that could have produced it."""
    used_sorted = sorted(
        ((u["ts"], str(u["memory_key"])) for u in used if u.get("memory_key")),
        key=lambda x: x[0],
    )
    out: list[Pair] = []
    win = timedelta(seconds=max(0, int(window_seconds)))
    import bisect

    ts_index = [t for t, _ in used_sorted]
    for t in traces:
        q = str(t.get("query") or "").strip()
        if not q:
            continue
        returned = [str(k) for k in (t.get("returned_keys") or []) if k]
        if not returned:
            continue
        ts = t["ts"]
        lo = bisect.bisect_left(ts_index, ts)
        hi = bisect.bisect_right(ts_index, ts + win)
        relied_set = {k for _, k in used_sorted[lo:hi]}
        relied = [k for k in returned if k in relied_set]  # keep returned order
        if len(relied) < max(1, int(min_relied)):
            continue
        out.append(
            Pair(
                query=q,
                returned_keys=returned,
                relied_keys=relied,
                ts=ts,
                agent=str(t.get("agent") or ""),
                shape=str(t.get("shape") or ""),
                shown_ranks={k: returned.index(k) + 1 for k in relied},
            )
        )
    return out


def dedupe_pairs(pairs: list[Pair]) -> list[Pair]:
    """One question per distinct query text: the union of relied keys across
    its traces (the same question asked twice with different windows is one
    question with more gold), keeping the earliest ts."""
    by_q: dict[str, Pair] = {}
    for p in sorted(pairs, key=lambda p: p.ts):
        cur = by_q.get(p.query)
        if cur is None:
            by_q[p.query] = Pair(
                p.query,
                list(p.returned_keys),
                list(p.relied_keys),
                p.ts,
                p.agent,
                p.shape,
                dict(p.shown_ranks),
                None if p.credited_elsewhere is None else list(p.credited_elsewhere),
            )
        else:
            for k in p.relied_keys:
                if k not in cur.relied_keys:
                    cur.relied_keys.append(k)
                if (
                    cur.credited_elsewhere is not None
                    and k in (p.credited_elsewhere or ())
                    and k not in cur.credited_elsewhere
                ):
                    cur.credited_elsewhere.append(k)
                r = p.shown_ranks.get(k)
                if r and (k not in cur.shown_ranks or r < cur.shown_ranks[k]):
                    cur.shown_ranks[k] = r  # the best position it was ever shown at
    return list(by_q.values())


def propensity_by_rank(pairs: list[Pair]) -> dict[str, float]:
    """Empirical examination propensity per shown rank: of everything the
    labelling retrievals showed at rank r, the share that was relied on. Pure
    counting over the UN-deduplicated pairs (every labelled trace counts once);
    ranks never shown are absent. A typical reading falls from ~0.6 at rank 1
    to ~0.3 at rank 15 — the click-model curve."""
    shown: dict[int, int] = {}
    relied: dict[int, int] = {}
    for p in pairs:
        rk = set(p.relied_keys)
        for i, k in enumerate(p.returned_keys, start=1):
            shown[i] = shown.get(i, 0) + 1
            relied[i] = relied.get(i, 0) + (1 if k in rk else 0)
    return {str(r): round(relied[r] / shown[r], 4) for r in sorted(shown) if shown[r]}


def read_queries(path: Path) -> dict[str, str]:
    """The question each run of a `--queries` JSONL file asked, by run id. A line with no
    run id or a blank query is skipped; a later line of a run replaces an earlier one."""
    queries: dict[str, str] = {}
    for line in path.read_text().splitlines():
        if not line.strip():
            continue
        row = json.loads(line)
        run_id, query = str(row.get("run_id") or ""), str(row.get("query") or "").strip()
        if run_id and query:
            queries[run_id] = query
    return queries


def document_pairs(
    queries: dict[str, str],
    served: list[dict[str, Any]],
    credited: list[dict[str, Any]],
    *,
    min_relied: int = 1,
    crediting_runs: dict[tuple[str, str], set[str]] | None = None,
) -> tuple[dict[str, list[Pair]], int]:
    """Pure core of `--kind document`. `served`: rows with namespace, run_id, served_at,
    agent and returned_keys (the run's served documents, in served order); `credited`: rows
    with namespace, run_id and relied_keys (the documents the run credited);
    `crediting_runs`: the runs that credited each (namespace, document) within the window
    a search's citation prior reads. Gold is the credits the run was served, in served
    order. A gold document one of those runs credited that did not ask the same question
    (by `queries`) is credited elsewhere. The pairs by namespace, and how many credits
    named a document the run was not served (dropped). Read receipts hold no rank, so a
    pair carries no shown ranks."""
    credits = {
        (str(c["namespace"]), str(c["run_id"])): {str(k) for k in c["relied_keys"]}
        for c in credited
    }
    crediting_runs = crediting_runs or {}
    asked_by: dict[str, set[str]] = defaultdict(set)
    for run, question in queries.items():
        asked_by[question].add(run)
    pairs: dict[str, list[Pair]] = defaultdict(list)
    dropped = 0
    for row in served:
        namespace, run_id = str(row["namespace"]), str(row["run_id"])
        query = queries.get(run_id)
        relied_set = credits.pop((namespace, run_id), set())
        returned = [str(k) for k in row["returned_keys"] if k]
        relied = [k for k in returned if k in relied_set]
        dropped += len(relied_set) - len(relied)
        if not query or len(relied) < max(1, int(min_relied)):
            continue
        asked = asked_by[query]
        pairs[namespace].append(
            Pair(
                query,
                returned,
                relied,
                row["served_at"],
                agent=str(row.get("agent") or ""),
                credited_elsewhere=[
                    k for k in relied if crediting_runs.get((namespace, k), set()) - asked
                ],
            )
        )
    # A run credited in a namespace its receipts never served there.
    dropped += sum(len(keys) for keys in credits.values())
    return dict(pairs), dropped


# What a dataset's gold is, by the kind of item it labels.
_ABOUT = {
    "memory": "Relevance set labelled by USE, not by a judge: each gold key was "
    "returned by memory.search and then relied on (a `used` usage event "
    "within the pairing window). Built by bench/relied_on_set.py.",
    "document": "Relevance set labelled by USE, not by a judge: each gold key is the "
    "source URI of a document a run was served and then credited, by document credits "
    "(a checked citation: a verified quote, a found citation check or a person's "
    "correct or partly_correct label). Built by bench/relied_on_set.py --kind document.",
}


def to_dataset(
    ns_set: NamespaceSet,
    *,
    instrument: dict[str, Any],
    window_seconds: int,
    days: int,
    propensity: dict[str, float] | None = None,
    kind: str = "memory",
) -> dict[str, Any]:
    """The `retrieval_recall.py` dataset shape, plus provenance fields."""
    qs = [
        {
            "query": p.query,
            "gold_keys": p.relied_keys,
            "note": f"relied-on {len(p.relied_keys)} of {len(p.returned_keys)} returned; "
            f"agent={p.agent or '-'}; ts={p.ts.isoformat()}",
            # The retrieval shape (search_mode, recipe, scope…) that produced the
            # label: gold is biased toward it, so a sweep over modes reads this.
            "shape": p.shape,
            # 1-based rank each gold key was shown at by the labelling retrieval.
            "gold_shown_ranks": {k: p.shown_ranks[k] for k in p.relied_keys if k in p.shown_ranks},
            # A document question's gold that a run which did not ask it credited too.
            **(
                {}
                if p.credited_elsewhere is None
                else {"gold_credited_elsewhere": p.credited_elsewhere}
            ),
        }
        for p in ns_set.pairs
    ]
    return {
        "_about": _ABOUT[kind],
        "_caveat": "Gold is what an answer cited or an agent reported relying on — "
        "a lower bound on relevance (a relevant key that was never cited is "
        "not gold) and biased toward what the current ranking surfaced. Use it "
        "for ORDERING deltas between arms on the same set, not as an absolute.",
        "_built": {
            "at": datetime.now(UTC).isoformat(),
            "days": days,
            "window_seconds": window_seconds,
            **instrument,
        },
        "org": ns_set.org,
        "namespace": ns_set.namespace,
        # How many distinct retrieval shapes labelled this set. One shape means
        # every gold key came from the same search_mode/recipe: a sweep over
        # modes on such a set measures agreement with that shape, not quality.
        "_label_shapes": sorted({p.shape for p in ns_set.pairs if p.shape}),
        # Examination propensity per shown rank over every labelled trace of
        # this namespace. The sweep weights a gold key by
        # 1/propensity(rank shown) so a key cited from rank 14 counts more than
        # one cited from rank 1 — the labelling list's position bias, undone.
        "_propensity_by_rank": propensity or {},
        "questions": qs,
    }


async def _fetch(
    org: str, namespaces: list[str] | None, days: int, ch: Any
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, Any]]:
    ns_clause = " AND namespace IN {nss:Array(String)}" if namespaces else ""
    e_ns_clause = " AND e.namespace IN {nss:Array(String)}" if namespaces else ""
    params: dict[str, Any] = {"org": org, "days": int(days)}
    if namespaces:
        params["nss"] = namespaces
    traces = await ch.query_all(
        f"""
        SELECT org, namespace, agent, query, returned_keys, ts, embedding_model,
               toString(shape_sha256) AS shape
        FROM loom.search_trace_log
        WHERE org = {{org:String}} AND ts > now() - INTERVAL {{days:UInt32}} DAY
          AND query != '' AND result_count > 0{ns_clause}
        ORDER BY ts
        """,
        params=params,
    )
    # `used` events carry memory_id; resolve to the key on the memory table.
    # `AS mid`, never `AS memory_id`.
    used = await ch.query_all(
        f"""
        SELECT e.namespace AS namespace, e.ts AS ts, m.memory_key AS memory_key
        FROM loom.memory_usage_events AS e
        INNER JOIN (
            SELECT toString(memory_id) AS mid, org, namespace, memory_key
            FROM loom.memory FINAL WHERE org = {{org:String}}
        ) AS m ON m.mid = toString(e.memory_id) AND m.org = e.org AND m.namespace = e.namespace
        WHERE e.org = {{org:String}} AND e.event_type IN ('used', 'used_cited')
          AND e.ts > now() - INTERVAL {{days:UInt32}} DAY{e_ns_clause}
        """,
        params=params,
    )
    health = await ch.query_one("SELECT version() AS ch_version")
    instrument = {
        "ch_version": str((health or {}).get("ch_version") or ""),
        "embedding_models": sorted({str(t.get("embedding_model") or "") for t in traces} - {""}),
    }
    return [dict(t) for t in traces], [dict(u) for u in used], instrument


class DocumentReads(NamedTuple):
    """What `--kind document` reads: `document_pairs`' served and credited rows and its
    crediting runs, and the instrument the datasets record."""

    served: list[dict[str, Any]]
    credited: list[dict[str, Any]]
    crediting_runs: dict[tuple[str, str], set[str]]
    instrument: dict[str, Any]


async def _fetch_documents(
    org: str,
    namespaces: list[str] | None,
    days: int,
    runs: list[str],
    ch: Any,
    *,
    prior_days: int,
) -> DocumentReads:
    """For each run of `runs`, by namespace: the documents its read receipts say it was
    served, distinct in served order, and the documents it credited; and every run that
    credited each of those documents within the last `prior_days`, the window a search's
    citation prior reads its credits in (`credit_counts`)."""
    ns_clause = " AND namespace IN {nss:Array(String)}" if namespaces else ""
    params: dict[str, Any] = {"org": org, "days": int(days), "runs": runs}
    if namespaces:
        params["nss"] = namespaces
    served = await ch.query_all(
        f"""
        SELECT namespace, run_id, min(ts) AS served_at, any(agent) AS agent,
               arrayDistinct(arrayMap(x -> x.2, arraySort(groupArray((ts, item_key)))))
                   AS returned_keys
        FROM loom.read_receipts
        WHERE org = {{org:String}} AND kind = 'document' AND run_id IN {{runs:Array(String)}}
          AND ts > now() - INTERVAL {{days:UInt32}} DAY{ns_clause}
        GROUP BY namespace, run_id
        ORDER BY served_at
        """,
        params=params,
    )
    credited = await ch.query_all(
        f"""
        SELECT namespace, run_id, groupUniqArray(item_key) AS relied_keys
        FROM loom.citation_credits
        WHERE org = {{org:String}} AND kind = 'document' AND run_id IN {{runs:Array(String)}}
          AND ts > now() - INTERVAL {{days:UInt32}} DAY{ns_clause}
        GROUP BY namespace, run_id
        """,
        params=params,
    )
    docs = sorted({(str(c["namespace"]), str(k)) for c in credited for k in c["relied_keys"]})
    counted = (
        await ch.query_all(
            """
            SELECT namespace, item_key, groupUniqArray(run_id) AS runs
            FROM loom.citation_credits
            WHERE org = {org:String} AND kind = 'document'
              AND (namespace, item_key) IN {docs:Array(Tuple(String, String))}
              AND ts >= now() - toIntervalDay({prior_days:UInt16})
            GROUP BY namespace, item_key
            """,
            params={"org": org, "docs": docs, "prior_days": int(prior_days)},
        )
        if docs
        else []
    )
    health = await ch.query_one("SELECT version() AS ch_version")
    return DocumentReads(
        served=[dict(r) for r in served],
        credited=[dict(c) for c in credited],
        crediting_runs={
            (str(r["namespace"]), str(r["item_key"])): {str(run) for run in r["runs"]}
            for r in counted
        },
        instrument={"ch_version": str((health or {}).get("ch_version") or ""), "kind": "document"},
    )


async def _prior_days_in_force(ch: Any) -> int:
    """The days a server's citation prior reads credits in: `retention_read_receipts_days`
    with the deployment's stored override laid over it, as a server's refresh lays it."""
    from server.core import settings_overrides
    from server.settings import settings

    await settings_overrides.refresh(ch=ch)
    return int(settings.retention_read_receipts_days)


async def _documents_main(args: argparse.Namespace, namespaces: list[str] | None, ch: Any) -> int:
    queries = read_queries(Path(args.queries))
    prior_days = args.prior_days or await _prior_days_in_force(ch)
    reads = await _fetch_documents(
        args.org, namespaces, args.days, sorted(queries), ch, prior_days=prior_days
    )
    by_ns, dropped = document_pairs(
        queries,
        reads.served,
        reads.credited,
        min_relied=args.min_relied,
        crediting_runs=reads.crediting_runs,
    )
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    print(
        f"relied-on documents: org={args.org} days={args.days} prior_days={prior_days} "
        f"runs={len(queries)} "
        f"served_runs={len(reads.served)} credited_runs={len(reads.credited)} "
        f"credits_not_served={dropped} namespaces={len(by_ns)}"
    )
    total = 0
    for ns, raw_pairs in sorted(by_ns.items(), key=lambda kv: -len(kv[1])):
        pairs = dedupe_pairs(raw_pairs)
        if len(pairs) < args.min_questions:
            print(f"  {ns:<40} questions={len(pairs):>5}  (below --min-questions, skipped)")
            continue
        ds = to_dataset(
            NamespaceSet(args.org, ns, pairs),
            instrument=reads.instrument,
            window_seconds=0,
            days=args.days,
            kind="document",
        )
        path = out_dir / f"{args.org}__{ns}.json"
        path.write_text(json.dumps(ds, indent=1, default=str))
        total += len(pairs)
        avg_gold = sum(len(p.relied_keys) for p in pairs) / len(pairs)
        elsewhere = sum(1 for p in pairs if p.credited_elsewhere)
        print(
            f"  {ns:<40} questions={len(pairs):>5} avg_gold={avg_gold:.2f} "
            f"gold_credited_elsewhere={elsewhere:>5}  -> {path.name}"
        )
    print(f"wrote {total} questions under {out_dir}")
    return 0 if total else 1


async def main_async(args: argparse.Namespace) -> int:
    from server.core.ch import get_client

    ch = get_client()
    await ch.connect()
    namespaces = [n for n in (args.namespace or "").split(",") if n.strip()] or None
    if args.kind == "document":
        return await _documents_main(args, namespaces, ch)
    traces, used, instrument = await _fetch(args.org, namespaces, args.days, ch)
    by_ns_t: dict[str, list[dict[str, Any]]] = defaultdict(list)
    by_ns_u: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for t in traces:
        by_ns_t[str(t["namespace"])].append(t)
    for u in used:
        by_ns_u[str(u["namespace"])].append(u)
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    print(
        f"relied-on set: org={args.org} days={args.days} window={args.window_seconds}s "
        f"traces_with_query={len(traces)} used_events={len(used)} namespaces={len(by_ns_t)}"
    )
    total = 0
    for ns, ts_rows in sorted(by_ns_t.items(), key=lambda kv: -len(kv[1])):
        raw_pairs = pair_traces(
            ts_rows,
            by_ns_u.get(ns, []),
            window_seconds=args.window_seconds,
            min_relied=args.min_relied,
        )
        pairs = dedupe_pairs(raw_pairs)
        if len(pairs) < args.min_questions:
            print(
                f"  {ns:<40} traces={len(ts_rows):>6} questions={len(pairs):>5}  "
                "(below --min-questions, skipped)"
            )
            continue
        ds = to_dataset(
            NamespaceSet(args.org, ns, pairs),
            instrument=instrument,
            window_seconds=args.window_seconds,
            days=args.days,
            propensity=propensity_by_rank(raw_pairs),
        )
        path = out_dir / f"{args.org}__{ns}.json"
        path.write_text(json.dumps(ds, indent=1, default=str))
        total += len(pairs)
        avg_gold = sum(len(p.relied_keys) for p in pairs) / len(pairs)
        print(
            f"  {ns:<40} traces={len(ts_rows):>6} questions={len(pairs):>5} "
            f"avg_gold={avg_gold:.2f}  -> {path.name}"
        )
    print(f"wrote {total} questions under {out_dir}")
    return 0 if total else 1


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument("--org", required=True)
    p.add_argument(
        "--namespace",
        default="",
        help="Comma-separated; default every consented namespace in the org.",
    )
    p.add_argument("--days", type=int, default=7)
    p.add_argument("--window-seconds", type=int, default=120)
    p.add_argument("--min-relied", type=int, default=1)
    p.add_argument(
        "--min-questions",
        type=int,
        default=20,
        help="Skip namespaces with fewer questions than this (too small to sweep).",
    )
    p.add_argument(
        "--out-dir",
        default="",
        help=f"Default: {OUT_DIRS['memory']}, or {OUT_DIRS['document']} with --kind document.",
    )
    p.add_argument(
        "--kind",
        choices=("memory", "document"),
        default="memory",
        help="memory: used events joined to searches by time; document: citation credits "
        "of the runs in --queries.",
    )
    p.add_argument(
        "--queries",
        default="",
        help="With --kind document: JSONL of {run_id, query}, the question each run asked.",
    )
    p.add_argument(
        "--prior-days",
        type=int,
        default=0,
        help="With --kind document: the days back other runs' credits of a gold document "
        "are read, as a search's citation prior reads them; default (0) the deployment's "
        "retention_read_receipts_days, its stored override included.",
    )
    args = p.parse_args(argv)
    if args.kind == "document" and not args.queries:
        p.error("--kind document needs --queries")
    args.out_dir = args.out_dir or OUT_DIRS[args.kind]
    return asyncio.run(main_async(args))


if __name__ == "__main__":
    raise SystemExit(main())
