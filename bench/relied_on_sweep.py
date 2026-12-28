"""Sweep ranking arms against a relied-on set and ship the paired bound.

`bench/relied_on_set.py` writes (query, gold_keys) pairs labelled by use.
This runs every arm — a JSON dict of field overrides of the request `--op`
sends (`memory.search` by default, `search.query` or `knowledge.search`), the
same shape `retrieval_recall.py --param` takes — over the same questions, scores
each question per arm (reciprocal rank and hit@k of the best-ranked gold key,
`retrieval_recall.score_one`), and reports the PAIRED bootstrap delta of every
arm against the first one (`bench/bootstrap`): the 2.5th percentile of the mean
delta is the number a default moves on, not the point estimate.

    python bench/relied_on_sweep.py \\
        --dataset bench/datasets/relied_on/<org>__<namespace>.json \\
        --base-url $LOOM_BASE_URL --token $TOK --top-k 10 \\
        --arms '[{}, {"reinforcement_weight": 0}, {"personalization": "none"}]'

`--op knowledge.search` sweeps a document set (`relied_on_set.py --kind
document`), whose gold keys are source URIs: a hit's key is its document's
`source_uri`, each document once at its first hit. The citation prior's sweep:

    python bench/relied_on_sweep.py --op knowledge.search \\
        --dataset bench/datasets/relied_on_documents/<org>__<namespace>.json \\
        --top-k 10 --arms '[{}, {"citation_prior": 0.05}, {"citation_prior": 0.2}]'

A document set's gold was credited by the run that asked each question, and the
citation prior counts that credit. On such a set every arm's comparison is made
again on the questions whose gold a run that did not ask them credited too,
scored against that gold alone (`credited_elsewhere` in the report).

Questions from the same trace agent (or the same `cluster` field, when the
dataset carries one) are resampled together so correlated questions do not
narrow the interval.

A failed request is a broken run of its arm: counted, and never scored as a
miss. Every arm's comparison with the first goes through the run-health check
of `bench/_gate.py` on hit@k, printed with or without `--gate`, which adds the
statistical verdict block. An arm's MRR, hit@k and `vs_baseline` read the
questions the gate paired; the baseline's scores read the requests it
answered. A comparison is withheld when an arm's share of failed requests is
above `--gate-failure-limit`: that arm then shows no score, and neither does
the baseline when every comparison is withheld.

`--min-lb` turns the sweep into a gate on one arm, and exits 1 when that
arm's comparison is withheld.

A question may name its `kind` (`identifier`, `paraphrase`, `freshness`,
`multi_hop`, as `retrieval_recall.py` reads it). Each kind with at least
`--min-kind-n` questions gets its own paired comparison, and `--min-lb` gates
each of their MRR lower bounds beside the overall one: a default that helps
one kind can hurt another. A kind below the minimum is reported and not
gated; kinds are never merged to reach it.

`--compare-runs BASE.json TREAT.json` gates two saved `--out` reports of one
dataset without a server: the baseline arm of each, paired by question. Two
reports pair when their `questions_sha256`, the digest of each question's query,
gold keys and kind, match and they read one `--top-k`, `--op` and
`--namespace-scope`. A server setting changes between runs, not within
one, so a setting's default moves on this: one sweep before the change, one
after.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from bench._gate import (
    GateResult,
    add_gate_arguments,
    gate_from_args,
    identical_share,
    measurement_fields,
    printed_lines,
)
from bench.bootstrap import BootResult, paired_bootstrap
from bench.retrieval_recall import OPS, QUERY_KINDS, Row, question_kind, score_one
from server.core.hashing import sha256_value

PROPENSITY_FLOOR = 0.05  # clip so one rarely-examined rank cannot dominate a question
# The questions a kind needs for its own comparison to be gated.
MIN_KIND_N = 30
# What two saved reports must share to pair: their questions, and the flags each sweep
# read them with.
READ_WITH = ("top_k", "op", "namespace_scope")
PAIRED_BY = ("questions_sha256", *READ_WITH)


@dataclass
class ArmScores:
    arm: dict[str, Any]
    rows: list[Row]

    @property
    def answered(self) -> list[Row]:
        """The rows whose request succeeded. A failed request is counted and
        never scored: as a miss it would read as a ranking regression."""
        return [r for r in self.rows if not r.error]

    @property
    def mrr(self) -> float:
        rows = self.answered
        return sum(r.rr for r in rows) / len(rows) if rows else 0.0

    def recall_at(self, k: int) -> float:
        rows = self.answered
        if not rows:
            return 0.0
        return sum(r.found_by(k) for r in rows) / len(rows)


def per_question(rows: list[Row], *, k: int) -> tuple[list[float], list[float]]:
    """(reciprocal ranks, hit@k as 0/1) in question order."""
    rr = [r.rr for r in rows]
    hit = [1.0 if r.found_by(k) else 0.0 for r in rows]
    return rr, hit


def ips_recall(
    row: Row, *, k: int, shown_ranks: dict[str, int], propensity: dict[str, float]
) -> float:
    """Inverse-propensity-weighted recall@k of the gold set. Each gold key
    weighs 1/propensity(rank it was shown at by the labelling retrieval),
    normalised over the question's gold, so a key the reader cited from rank
    14 (rarely examined) counts more than one cited from rank 1, which any
    ranking resembling the labeller would have
    surfaced anyway. Gold keys without a shown rank weigh as rank 1. A gold
    key counts as retrieved when the arm returns it (substring match, as
    `score_one`) ranked within the first k."""
    if not row.gold_keys:
        return 0.0
    top = row.keys_within(k)
    p1 = float(propensity.get("1", 1.0) or 1.0)
    weights: list[float] = []
    hits: list[float] = []
    for g in row.gold_keys:
        r = shown_ranks.get(g)
        p = float(propensity.get(str(r), p1) if r else p1) if propensity else 1.0
        w = 1.0 / max(p, PROPENSITY_FLOOR)
        weights.append(w)
        hits.append(1.0 if any(g in key for key in top) else 0.0)
    z = sum(weights)
    return sum(w * h for w, h in zip(weights, hits, strict=True)) / z if z else 0.0


def compare(
    base: ArmScores,
    other: ArmScores,
    *,
    k: int,
    clusters: list[str] | None,
    resamples: int = 10_000,
    seed: int = 7,
    questions: list[dict[str, Any]] | None = None,
    propensity: dict[str, float] | None = None,
) -> dict[str, BootResult]:
    """Paired bootstrap of `other - base` on MRR, hit@k and, when the dataset
    carries shown ranks, IPS-weighted gold recall@k. Pure."""
    if len(base.rows) != len(other.rows):
        raise ValueError("arms scored different question counts")
    b_rr, b_hit = per_question(base.rows, k=k)
    o_rr, o_hit = per_question(other.rows, k=k)
    out = {
        "mrr": paired_bootstrap(
            [o - b for b, o in zip(b_rr, o_rr, strict=True)],
            clusters,
            resamples=resamples,
            seed=seed,
        ),
        f"hit@{k}": paired_bootstrap(
            [o - b for b, o in zip(b_hit, o_hit, strict=True)],
            clusters,
            resamples=resamples,
            seed=seed,
        ),
    }
    if questions and propensity:
        deltas = []
        for q, rb, ro in zip(questions, base.rows, other.rows, strict=True):
            sr = {str(a): int(b) for a, b in (q.get("gold_shown_ranks") or {}).items()}
            deltas.append(
                ips_recall(ro, k=k, shown_ranks=sr, propensity=propensity)
                - ips_recall(rb, k=k, shown_ranks=sr, propensity=propensity)
            )
        out[f"ips_recall@{k}"] = paired_bootstrap(deltas, clusters, resamples=resamples, seed=seed)
    return out


def kinds_of(rows: Sequence[Row]) -> list[str]:
    """The query kinds the rows name, in QUERY_KINDS order; an unlabelled row has none."""
    named = {r.kind for r in rows}
    return [kind for kind in QUERY_KINDS if kind in named]


def compare_kinds(
    base: ArmScores,
    other: ArmScores,
    kinds: Sequence[str],
    *,
    k: int,
    clusters: list[str] | None,
    min_n: int,
    resamples: int = 10_000,
    seed: int = 7,
) -> dict[str, dict[str, BootResult] | int]:
    """`compare` over each kind's paired questions, for each of `kinds` with at least
    `min_n` of them; a kind with fewer maps to its question count, reported and not
    gated. A kind whose questions fall in one cluster resamples questions, as
    `cluster_keys` does for a dataset. Pure."""
    out: dict[str, dict[str, BootResult] | int] = {}
    for kind in kinds:
        keep = [i for i, r in enumerate(base.rows) if r.kind == kind]
        if len(keep) < min_n:
            out[kind] = len(keep)
            continue
        sub = [clusters[i] for i in keep] if clusters else None
        out[kind] = compare(
            ArmScores(base.arm, [base.rows[i] for i in keep]),
            ArmScores(other.arm, [other.rows[i] for i in keep]),
            k=k,
            clusters=sub if sub and len(set(sub)) > 1 else None,
            resamples=resamples,
            seed=seed,
        )
    return out


_NO_CLUSTER = {"", "*", "-"}


def cluster_keys(questions: list[dict[str, Any]]) -> list[str] | None:
    """A dataset `cluster` field wins; else the trace agent recorded in the
    relied-on note (`agent=<name>`). None when nothing groups them, when the
    only label is the read-all agent (`*`) or unset (`-`), or when every
    question falls in ONE cluster — resampling a single cluster would return
    the same set every draw and print a zero-width interval."""
    out: list[str] = []
    for q in questions:
        c = str(q.get("cluster") or "")
        if not c:
            note = str(q.get("note") or "")
            for part in note.split(";"):
                part = part.strip()
                if part.startswith("agent="):
                    c = part[len("agent=") :]
        out.append("" if c in _NO_CLUSTER else c)
    distinct = {c for c in out if c}
    if len(distinct) < 2:
        return None
    # Unlabelled questions stay their own cluster.
    return [c or f"q{i}" for i, c in enumerate(out)]


def hit_labels(scores: ArmScores, k: int) -> dict[str, list[str]]:
    """hit@k per question as a CORRECT/WRONG label for the accuracy gate."""
    return {str(i): ["CORRECT" if r.found_by(k) else "WRONG"] for i, r in enumerate(scores.rows)}


# A document question's gold keys that a run which did not ask it credited too
# (`relied_on_set.py --kind document`).
ELSEWHERE = "gold_credited_elsewhere"


def credited_elsewhere_ids(questions: Sequence[dict[str, Any]]) -> list[str] | None:
    """The ids of the questions whose gold a run that did not ask them credited too; None
    for a set whose questions carry no `ELSEWHERE` key, which is not a document set."""
    if not any(ELSEWHERE in q for q in questions):
        return None
    return [str(i) for i, q in enumerate(questions) if q.get(ELSEWHERE)]


def elsewhere_labels(
    scores: ArmScores, questions: list[dict[str, Any]], k: int
) -> dict[str, list[str]]:
    """hit@k as `hit_labels` gives it, on the questions whose gold a run that did not ask
    them credited too, each scored against that gold alone (substring match, as
    `score_one`). The citation prior counts the asking run's own credit of its gold, so
    on the other questions a lift can be that label read back."""
    out: dict[str, list[str]] = {}
    for i, (row, q) in enumerate(zip(scores.rows, questions, strict=True)):
        if gold := q.get(ELSEWHERE):
            hit = any(g in key for key in row.keys_within(k) for g in gold)
            out[str(i)] = ["CORRECT" if hit else "WRONG"]
    return out


# The ops a sweep searches with: those `retrieval_recall.score_one` scores, and
# knowledge.search, whose hits are keyed by their document's `source_uri`.
SWEPT_OPS = (*OPS, "knowledge.search")


def document_keys(resp: dict[str, Any]) -> dict[str, Any]:
    """A `knowledge.search` answer as `score_one` reads it: each hit keyed by its
    document's `source_uri`, each document once at its first hit, in order."""
    seen: set[str] = set()
    hits = []
    for hit in resp.get("results") or []:
        uri = str(hit.get("source_uri") or "")
        if uri and uri not in seen:
            seen.add(uri)
            hits.append({**hit, "memory_key": uri})
    return {**resp, "results": hits}


def search_body(
    op: str,
    dataset: dict[str, Any],
    query: str,
    arm: dict[str, Any],
    *,
    top_k: int,
    namespace_scope: str,
    credit: bool = False,
) -> dict[str, Any]:
    """The request of one question under `arm`. A memory read reads every agent and,
    unless `credit`, credits no recall (an evaluation read: search.query has no such
    field, and a read of it that names no consumer credits nothing,
    server/memory/app/recall_credit.py); a document search sends neither. The arm's
    fields win."""
    body: dict[str, Any] = {
        "org": dataset["org"],
        "namespace": dataset["namespace"],
        "query": query,
        "top_k": top_k,
        "namespace_scope": namespace_scope,
    }
    if op != "knowledge.search":
        body.update({"agent": "*", **measurement_fields(op, credit=credit)})
    return {**body, **arm}


def _search(
    client: Any, base_url: str, token: str, body: dict[str, Any], op: str = "memory.search"
) -> dict[str, Any]:
    import time

    for attempt in range(6):
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        r = client.post(
            f"{base_url.rstrip('/')}/v1/{op}", json=body, headers=headers, timeout=120.0
        )
        if r.status_code == 429 and attempt < 5:
            time.sleep(float(r.headers.get("Retry-After") or 0) or 1.5 * (attempt + 1))
            continue
        r.raise_for_status()
        return r.json()
    raise RuntimeError("unreachable")


def run_arm(
    client: Any,
    *,
    base_url: str,
    token: str,
    dataset: dict[str, Any],
    arm: dict[str, Any],
    top_k: int,
    namespace_scope: str,
    credit: bool = False,
    op: str = "memory.search",
) -> ArmScores:
    rows: list[Row] = []
    for n, q in enumerate(dataset["questions"], start=1):
        body = search_body(
            op,
            dataset,
            q["query"],
            arm,
            top_k=top_k,
            namespace_scope=namespace_scope,
            credit=credit,
        )
        try:
            resp = _search(client, base_url, token, body, op)
            if op == "knowledge.search":
                row = score_one(document_keys(resp), list(q["gold_keys"]))
            else:
                row = score_one(resp, list(q["gold_keys"]), op)
        except Exception as e:  # noqa: BLE001 — a failed question is a row, not a crash
            row = Row(query="", gold_keys=list(q["gold_keys"]))
            row.error = str(e)[:120]
        row.query = q["query"]
        row.kind = question_kind(n, q)
        rows.append(row)
    return ArmScores(arm=arm, rows=rows)


def _boot_record(res: Mapping[str, BootResult]) -> dict[str, dict[str, float | int]]:
    return {
        m: {
            "mean": br.mean,
            "lb": br.lb,
            "ub": br.ub,
            "wins": br.wins,
            "ties": br.ties,
            "losses": br.losses,
        }
        for m, br in res.items()
    }


def questions_digest(questions: Sequence[Mapping[str, Any]]) -> str:
    """The SHA-256 of each question's query, gold keys and kind, in dataset order: what
    pairs two saved reports, whatever path each read the dataset from."""
    return sha256_value([[q["query"], list(q["gold_keys"]), q.get("kind")] for q in questions])


def _saved_rows(arm: Mapping[str, Any]) -> list[Row]:
    """An arm's rows as a report saved them: what `compare` reads, the kind, and the
    returned keys with their ranks, which a report of the comparison saves again."""
    return [
        Row(
            query=str(r["query"]),
            gold_keys=[],
            hit_rank=r["hit_rank"],
            returned=list(r["returned"]),
            ranks=list(r["ranks"]),
            error=str(r["error"]),
            kind=str(r["kind"]),
        )
        for r in arm["rows"]
    ]


def load_runs(base_path: str, treat_path: str) -> tuple[dict[str, Any], list[ArmScores]]:
    """Two saved `--out` reports as a pair of arms: the baseline arm of each, named by its
    file. Returns the first report. ValueError when a report records no `PAIRED_BY` key
    or keeps a baseline row with no `ranks`, when the runs answered other questions (a
    query, gold key set or kind, or their order, by `questions_sha256`), or when they read
    another `--top-k`, `--op` or `--namespace-scope`: rows pair by position, and a saved
    row keeps no gold key."""
    reports = [json.loads(Path(path).read_text()) for path in (base_path, treat_path)]
    for path, report in zip((base_path, treat_path), reports, strict=True):
        missing = [key for key in PAIRED_BY if key not in report]
        if not missing and any("ranks" not in row for row in report["arms"][0]["rows"]):
            missing.append("ranks in its rows")
        if missing:
            raise ValueError(
                f"{path} records no {', '.join(missing)}: sweep again with this checkout's "
                "--out to save a report that pairs"
            )
    base, treat = reports
    if base["questions_sha256"] != treat["questions_sha256"]:
        raise ValueError("runs answered different questions; compare runs of one dataset")
    for key in READ_WITH:
        if base[key] != treat[key]:
            flag = "--" + key.replace("_", "-")
            raise ValueError(f"runs read {flag} {base[key]} and {treat[key]}; use one")
    return base, [
        ArmScores({"run": path}, _saved_rows(r["arms"][0]))
        for path, r in zip((base_path, treat_path), reports, strict=True)
    ]


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    source = p.add_mutually_exclusive_group(required=True)
    source.add_argument("--dataset")
    source.add_argument(
        "--compare-runs",
        nargs=2,
        metavar=("BASE", "TREAT"),
        help="gate two saved --out reports of one dataset, their baseline arms paired by "
        "question; asks no server",
    )
    p.add_argument("--base-url", default=os.environ.get("LOOM_BASE_URL", "http://localhost:7777"))
    p.add_argument("--token", default=os.environ.get("LOOM_API_KEY", ""))
    p.add_argument("--top-k", type=int, default=10)
    p.add_argument("--namespace-scope", default="this", choices=["this", "all_mine"])
    p.add_argument(
        "--op",
        default="memory.search",
        choices=SWEPT_OPS,
        help="the op each arm calls; search.query keys its hits by memory_key or source_uri "
        "and ranks them within their section, and knowledge.search keys each document by its "
        "source_uri at its first hit",
    )
    p.add_argument(
        "--arms",
        default="[{}]",
        help="JSON list of request field overrides; the first is the baseline.",
    )
    p.add_argument("--resamples", type=int, default=10_000)
    p.add_argument("--seed", type=int, default=7)
    p.add_argument(
        "--min-lb",
        type=float,
        default=None,
        help="Gate: exit 1 unless the LAST arm's MRR lower bound beats this, overall and "
        "for each query kind with at least --min-kind-n questions.",
    )
    p.add_argument(
        "--min-kind-n",
        type=int,
        default=MIN_KIND_N,
        help=f"the questions a kind needs to be gated; fewer are reported (default {MIN_KIND_N})",
    )
    p.add_argument("--out", default="")
    add_gate_arguments(p)  # --repeats / --gate* / --credit / --judge-calibration
    args = p.parse_args(argv)

    if args.compare_runs:
        try:
            saved, pair = load_runs(*args.compare_runs)
        except (OSError, KeyError, ValueError) as e:
            print(f"--compare-runs: {e}", file=sys.stderr)
            return 2
        print(f"relied-on runs: {saved['dataset']} questions={len(pair[0].rows)}")
        return gate_report(
            args,
            pair,
            dataset=saved["dataset"],
            questions_sha256=saved["questions_sha256"],
            k=int(saved["top_k"]),
            op=saved["op"],
            namespace_scope=saved["namespace_scope"],
            clusters=saved.get("clusters"),
        )

    import httpx

    dataset = json.loads(Path(args.dataset).read_text())
    arms: list[dict[str, Any]] = json.loads(args.arms)
    if not arms:
        print("--arms needs at least the baseline {}", file=sys.stderr)
        return 2
    qs = dataset["questions"]
    try:
        for n, q in enumerate(qs, start=1):
            question_kind(n, q)
    except ValueError as e:
        print(e, file=sys.stderr)
        return 2
    clusters = cluster_keys(qs)
    elsewhere = credited_elsewhere_ids(qs)
    shapes = dataset.get("_label_shapes") or []
    propensity: dict[str, float] = dict(dataset.get("_propensity_by_rank") or {})
    print(
        f"relied-on sweep: {dataset['org']}/{dataset['namespace']} questions={len(qs)} "
        f"top_k={args.top_k} arms={len(arms)} built={dataset.get('_built', {}).get('at', '?')} "
        f"label_shapes={len(shapes)} op={args.op}"
    )
    if len(shapes) == 1:
        print(
            "  NOTE: every label came from ONE retrieval shape; an arm that reproduces that "
            "shape's ordering is favoured by construction (see the dataset _caveat)."
        )
    if elsewhere is not None:
        print(f"  gold credited elsewhere: {len(elsewhere)} of {len(qs)} questions")
    if propensity:
        lo = min(propensity.items(), key=lambda kv: int(kv[0]))
        hi = max(propensity.items(), key=lambda kv: int(kv[0]))
        print(
            f"  label propensity: rank {lo[0]} {lo[1]:.2f} … rank {hi[0]} {hi[1]:.2f} "
            f"(ips_recall@{args.top_k} weights gold by 1/propensity)"
        )
    scored: list[ArmScores] = []
    identical_rates: list[float] = []
    repeats = max(1, int(getattr(args, "repeats", 1) or 1))
    with httpx.Client() as client:
        for arm in arms:
            runs = [
                run_arm(
                    client,
                    base_url=args.base_url,
                    token=args.token,
                    dataset=dataset,
                    arm=arm,
                    top_k=args.top_k,
                    namespace_scope=args.namespace_scope,
                    credit=bool(getattr(args, "credit", False)),
                    op=args.op,
                )
                for _ in range(repeats)
            ]
            s = runs[0]
            errs = sum(1 for r in s.rows if r.error)
            # Retrieval on a fixed index is deterministic, so
            # --repeats here is the PIN CHECK — the share of questions whose
            # returned list was identical on every repeat — not a vote.
            ident = sum(
                identical_share([run.rows[i].returned for run in runs]) >= 1.0
                for i in range(len(s.rows))
            ) / max(1, len(s.rows))
            if repeats > 1:
                identical_rates.append(round(ident, 4))
            # The scores follow the comparisons: a withheld pair shows none.
            print(
                f"  arm {json.dumps(arm):<48} errors {errs}"
                + (f"  identical over {repeats} repeats {ident:.3f}" if repeats > 1 else "")
            )
            scored.append(s)
    return gate_report(
        args,
        scored,
        dataset=args.dataset,
        questions_sha256=questions_digest(qs),
        k=args.top_k,
        op=args.op,
        namespace_scope=args.namespace_scope,
        clusters=clusters,
        questions=qs,
        propensity=propensity,
        identical_rates=identical_rates,
    )


def _kind_scores(shown: ArmScores, k: int) -> dict[str, dict[str, Any]]:
    """MRR and hit@k of each query kind of an arm's shown rows."""
    out: dict[str, dict[str, Any]] = {}
    for kind in kinds_of(shown.rows):
        of_kind = ArmScores(shown.arm, [r for r in shown.rows if r.kind == kind])
        out[kind] = {
            "n": len(of_kind.answered),
            "mrr": round(of_kind.mrr, 4),
            f"hit@{k}": round(of_kind.recall_at(k), 4),
        }
    return out


def gate_report(
    args: argparse.Namespace,
    scored: list[ArmScores],
    *,
    dataset: str,
    questions_sha256: str,
    k: int,
    op: str,
    namespace_scope: str,
    clusters: list[str] | None,
    questions: list[dict[str, Any]] | None = None,
    propensity: dict[str, float] | None = None,
    identical_rates: Sequence[float] = (),
) -> int:
    """Each arm against the first: the run-health gate on hit@k, the paired comparison
    overall and per query kind, the `--out` report, and the `--min-lb` gate on the last
    arm. Returns the exit code."""
    n = len(scored[0].rows)
    # A document set's questions whose gold a run that did not ask them credited too.
    asked = questions or []
    elsewhere = credited_elsewhere_ids(asked)
    report: dict[str, Any] = {
        "dataset": dataset,
        "questions_sha256": questions_sha256,
        "top_k": k,
        "op": op,
        "namespace_scope": namespace_scope,
        "n": n,
        "clusters": clusters,
        "arms": [],
    }
    if elsewhere is not None:
        report["credited_elsewhere_share"] = round(len(elsewhere) / n, 4)
    base = scored[0]
    cl = {str(i): c for i, c in enumerate(clusters)} if clusters else None
    # Gate verdict on hit@k (a 0/1 label per question), each arm against the
    # first. A failed request is a broken run of its arm.
    gates = [
        gate_from_args(
            args,
            hit_labels(base, k),
            hit_labels(s, k),
            judge=None,
            clusters=cl,
            seed=args.seed,
            expected=[str(i) for i in range(n)],
            broken_a={str(i): "request_error" for i, r in enumerate(base.rows) if r.error},
            broken_b={str(i): "request_error" for i, r in enumerate(s.rows) if r.error},
        )
        for s in scored[1:]
    ]
    # The same comparisons on a document set's questions whose gold was credited elsewhere.
    held = [
        gate_from_args(
            args,
            elsewhere_labels(base, asked, k),
            elsewhere_labels(s, asked, k),
            judge=None,
            clusters=cl,
            seed=args.seed,
            expected=elsewhere,
            broken_a={i: "request_error" for i in elsewhere if base.rows[int(i)].error},
            broken_b={i: "request_error" for i in elsewhere if s.rows[int(i)].error},
        )
        if elsewhere is not None
        else None
        for s in scored[1:]
    ]

    def score_line(s: ArmScores, over: str) -> str:
        return f"MRR {s.mrr:.3f}  hit@{k} {s.recall_at(k):.3f}  over {len(s.answered)} {over}"

    last_lb = None
    last_kinds: dict[str, dict[str, BootResult] | int] = {}
    for position, (s, g, h) in enumerate(zip(scored, [None, *gates], [None, *held], strict=True)):
        # The scores an arm shows: the baseline's over the requests it
        # answered, another arm's over the questions the gate paired. A
        # withheld pair shows none, and the baseline none when every pair is.
        keep: list[int] = []
        shown: ArmScores | None = None
        if g is None:
            shown = s if not gates or any(x.verdict != "withheld" for x in gates) else None
        elif g.verdict != "withheld":
            keep = [int(key) for key in g.keys]
            shown = ArmScores(s.arm, [s.rows[i] for i in keep])
        entry: dict[str, Any] = {"arm": s.arm}
        if shown is not None:
            entry["mrr"] = round(shown.mrr, 4)
            entry[f"hit@{k}"] = round(shown.recall_at(k), 4)
            entry["kinds"] = _kind_scores(shown, k)
        # per-question rows so the bound can be recomputed offline
        entry["rows"] = [
            {
                "query": r.query,
                "kind": r.kind,
                "hit_rank": r.hit_rank,
                "rr": round(r.rr, 4),
                "returned": r.returned,
                "ranks": r.ranks,
                "error": r.error,
            }
            for r in s.rows
        ]
        if g is None:
            line = score_line(shown, "answered request(s)") if shown else "scores withheld"
            print(f"\n# baseline {json.dumps(s.arm)}: {line}")
        else:
            entry["gate"] = g.as_dict()
            print(f"\n# {json.dumps(s.arm)} vs baseline")
            for line in printed_lines(g, args):
                print("  " + line)
            last_lb = None
            last_kinds = {}
            if shown is not None:
                print("  " + score_line(shown, "paired question(s)"))
                paired_base = ArmScores(base.arm, [base.rows[i] for i in keep])
                paired_clusters = [clusters[i] for i in keep] if clusters else None
                res = compare(
                    paired_base,
                    shown,
                    k=k,
                    clusters=paired_clusters,
                    resamples=args.resamples,
                    seed=args.seed,
                    questions=[questions[i] for i in keep] if questions else None,
                    propensity=propensity,
                )
                for metric, br in res.items():
                    print(f"  {metric:<8} {br.line(scale=1.0, digits=3)}")
                entry["vs_baseline"] = _boot_record(res)
                last_lb = res["mrr"].lb
                last_kinds = compare_kinds(
                    paired_base,
                    shown,
                    kinds_of(shown.rows),
                    k=k,
                    clusters=paired_clusters,
                    min_n=args.min_kind_n,
                    resamples=args.resamples,
                    seed=args.seed,
                )
                for kind, kr in last_kinds.items():
                    if isinstance(kr, int):
                        print(f"  {kind}: n={kr} below --min-kind-n; reported, not gated")
                        continue
                    entry["kinds"][kind]["vs_baseline"] = _boot_record(kr)
                    for metric, br in kr.items():
                        print(f"  {kind} {metric:<8} {br.line(scale=1.0, digits=3)}")
        if h is not None:
            entry["credited_elsewhere"] = h.as_dict()
            print(f"  on the {len(elsewhere or ())} question(s) whose gold was credited elsewhere:")
            for line in printed_lines(h, args):
                print("    " + line)
            if isinstance(h, GateResult) and not getattr(args, "gate", False):
                interval = f"95% CI [{h.lb_pp:+.2f}, {h.ub_pp:+.2f}]"
                print(f"    hit@{k} delta {h.delta_pp:+.2f} pp  {interval}  n={h.n}")
        if identical_rates:
            entry["identical_over_repeats"] = identical_rates[position]
        report["arms"].append(entry)
    if args.out:
        Path(args.out).write_text(json.dumps(report, indent=1))
        print(f"wrote {args.out}")
    if args.min_lb is None:
        return 0
    if gates and gates[-1].verdict == "withheld":
        print("GATE: the last arm's comparison was withheld: it has no MRR lower bound")
        return 1
    failed = []
    if last_lb is None or last_lb <= args.min_lb:
        failed.append(f"GATE: last arm MRR lower bound {last_lb} <= {args.min_lb}")
    failed += [
        f"GATE: {kind} MRR lower bound {kr['mrr'].lb:.3f} <= {args.min_lb}"
        for kind, kr in last_kinds.items()
        if not isinstance(kr, int) and kr["mrr"].lb <= args.min_lb
    ]
    for line in failed:
        print(line)
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
