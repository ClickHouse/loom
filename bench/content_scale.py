"""Content at scale: a ladder of rungs that measures the content shards' search path at
10^6 documents locally (rung L) and at 10^8, 10^9 and 10^10 on services of its own (H1,
H2, H3), fits each figure's growth and judges every gate against its line.

    plan   --rung R               the gates R judges on this build, the ones held back and
                                  why, and the ones another harness reports
    rig    --out F [--vectors V --real-queries Q]
                                  the vector leg's records at nested sizes of the real
                                  vectors in V (an .npy of unit rows, read with the queries
                                  in Q) and of the generator, their shared-slope fits, the
                                  generator's check, and the vector-growth section of a
                                  rung's results; no server
    run    --rung L --out F       rung L's load and searches on a stack of the ladder's own
                                  (`content_scale_load`); the end-to-end and cold sections
                                  of its results
    judge  --rung R --results F... --model M
                                  every gate of R on the recorded sections (merged from
                                  each file), exit 1 on a fail

A hosted rung refuses to start without its services' endpoints and the approval of its
spend, and creates nothing; this harness runs rung L, and each hosted rung's legs come with
its own change. Every run, the local one included, reads and writes only a stack of the
ladder's own. `rig` and `run` measure: they are benchmark runs, not tests.

The model file holds the lines measured before this harness (`content_scale_gates.Model`):
the planning line, the vector leg's scoped p99, the lexical leg's cost fit, the statement
counts per op and the scanned bytes a chunk.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import sys
from collections.abc import Mapping, Sequence
from dataclasses import asdict
from pathlib import Path
from typing import Any

import numpy as np

from bench import content_scale_corpus as corpus
from bench import content_scale_fit as fits
from bench import content_scale_gates as gates

# The real vectors' nested sizes the generator is calibrated on, below the held-out one.
REAL_SIZES = (22_703, 45_406, 90_813, 181_627)
HELD_OUT = 363_254
# The generator's nested sizes at rung L, up to its 8.6 x 10^6 chunks.
GENERATOR_SIZES = (363_254, 1_000_000, 3_000_000, 8_600_000)
RIG_QUERIES = 400
TARGET_RECALLS = (0.95, 0.90)
PROGRESS_EVERY_S = 60.0


def _records(
    values: np.ndarray, scales: np.ndarray, queries: np.ndarray, seed: int
) -> dict[str, np.ndarray]:
    """One size's IVF and code records (`content_scale_rig`)."""
    from bench import content_scale_rig as rig

    lists = rig.train_lists(values, seed=seed)
    return {
        "ivf": rig.ivf_records(values, scales, lists, queries),
        "codes": rig.code_records(values, scales, queries),
    }


def _figures(records: Mapping[str, np.ndarray]) -> dict[str, float]:
    out = {
        f"rows for recall {t:g}": fits.rows_for_recall(t)(records["ivf"]) for t in TARGET_RECALLS
    }
    for j, n in enumerate(fits.CODE_TOPS):
        out[f"codes recall@{n}"] = fits.column_mean(j)(records["codes"])
    return out


def _interval(records: np.ndarray, stat: fits.Statistic, seed: int) -> tuple[float, float]:
    rng = np.random.default_rng(seed)
    q = len(records)
    values = [stat(records[rng.integers(0, q, q)]) for _ in range(fits.RESAMPLES)]
    finite = [v for v in values if math.isfinite(v)]
    lo, hi = np.quantile(finite, [fits.ALPHA / 2, 1 - fits.ALPHA / 2])
    return float(lo), float(hi)


def _generated(spec: corpus.Spec, n: int) -> tuple[np.ndarray, np.ndarray]:
    """The generator's first `n` chunks' vectors of record, made a document at a time: the
    int8 values are the only copy of the slice held (8.8 GB at 8.6 x 10^6 chunks of 1024
    dimensions)."""
    values = np.empty((n, spec.dims), dtype=np.int8)
    scales = np.empty(n, dtype=np.float32)
    have, d = 0, 0
    while have < n:
        rows = corpus.document_vectors(spec, d)[: n - have]
        values[have : have + len(rows)], scales[have : have + len(rows)] = corpus.int8_rows(rows)
        have += len(rows)
        d += 1
    return values, scales


def _generator_records(spec: corpus.Spec, n: int, count: int, seed: int) -> dict[str, np.ndarray]:
    """The records of the generator's first `n` chunks, read with `count` of its queries."""
    queries = np.asarray([q.vector for q in corpus.queries(spec, count)])
    return _records(*_generated(spec, n), queries, seed)


def rig(args: argparse.Namespace) -> int:
    """The vector-growth leg: real prefixes and the generator, calibrated, checked, fit."""
    if bool(args.vectors) != bool(args.real_queries):
        raise SystemExit("--vectors and --real-queries go together")
    real = corpus.int8_rows(np.load(args.vectors)) if args.vectors else None
    dims = real[0].shape[1] if real is not None else corpus.Spec.dims
    spec = corpus.Spec(seed=args.seed, dims=dims)
    points: dict[str, list[fits.Point]] = {"ivf": [], "codes": []}
    checks: list[fits.Check] = []
    if real is not None:
        values, scales = real
        queries = np.load(args.real_queries).astype(np.float32)[: args.queries]
        if queries.shape[1] != dims:
            raise SystemExit(f"the queries are {queries.shape[1]} wide, the vectors {dims}")
        if len(values) < HELD_OUT:
            raise SystemExit(f"the real vectors hold {len(values):,} rows, {HELD_OUT:,} needed")
        order = np.random.default_rng(args.seed).permutation(len(values))
        found: dict[float, dict[str, float]] = {}
        held: dict[str, np.ndarray] = {}
        for n in (*REAL_SIZES, HELD_OUT):
            rows = np.sort(order[:n])
            got = _records(values[rows], scales[rows], queries, args.seed)
            points["ivf"].append(fits.Point(fits.REAL, n, got["ivf"]))
            points["codes"].append(fits.Point(fits.REAL, n, got["codes"]))
            found[n] = _figures(got)
            if n == HELD_OUT:
                held = got
        grid = [
            corpus.Spec(seed=args.seed, dims=dims, topics=t, doc_spread=s)
            for t in (1024, 4096)
            for s in (0.4, 0.6, 0.8)
        ]
        spec, calibrated_on = corpus.calibrate(
            lambda s, n: _figures(_generator_records(s, int(n), args.queries, args.seed)),
            found,
            grid,
            HELD_OUT,
        )
        predicted = _figures(_generator_records(spec, HELD_OUT, args.queries, args.seed))
        predictions = [
            fits.Prediction(
                name,
                predicted[name],
                found[HELD_OUT][name],
                _interval(
                    held["ivf"] if name.startswith("rows") else held["codes"],
                    _stat(name),
                    args.seed,
                ),
            )
            for name in fits.GENERATOR_FIGURES
        ]
        checks = fits.generator_check(calibrated_on, HELD_OUT, predictions)
    passed = fits.passed(checks)
    for n in GENERATOR_SIZES:
        got = _generator_records(spec, n, args.queries, args.seed)
        points["ivf"].append(fits.Point(fits.GENERATOR, n, got["ivf"]))
        points["codes"].append(fits.Point(fits.GENERATOR, n, got["codes"]))
    growth = [
        fits.fit(
            f"rows for recall {t:g}",
            points["ivf"],
            statistic=fits.rows_for_recall(t),
            generator_passed=passed,
        )
        for t in TARGET_RECALLS
    ]
    out = {
        "spec": asdict(spec),
        "generator_check": [asdict(c) for c in checks],
        "fits": [_fit_json(f) for f in growth],
        "vector_growth": {"fit": _fit_json(growth[0])},
    }
    Path(args.out).write_text(json.dumps(out, indent=2) + "\n")
    print(json.dumps(out["vector_growth"], indent=2))
    return 0


def _stat(name: str) -> fits.Statistic:
    if name.startswith("rows for recall"):
        return fits.rows_for_recall(float(name.rsplit(" ", 1)[1]))
    return fits.column_mean(fits.CODE_TOPS.index(int(name.rsplit("@", 1)[1])))


def _fit_json(f: fits.SlopeFit) -> dict[str, Any]:
    return {
        "figure": f.figure,
        "status": f.status,
        "b": f.b,
        "interval": list(f.interval) if f.interval else None,
        "levels": dict(f.levels),
        "points": [list(p) for p in f.points],
        "left_out": list(f.left_out),
        "proven": f.proven,
    }


def merged(paths: Sequence[str]) -> dict[str, Any]:
    """The sections of several results files as one: a list section's rows are joined, any
    other section is taken from the last file that holds it."""
    out: dict[str, Any] = {}
    for path in paths:
        for key, value in json.loads(Path(path).read_text()).items():
            if isinstance(value, list) and isinstance(out.get(key), list):
                out[key] = [*out[key], *value]
            else:
                out[key] = value
    return out


def judge(args: argparse.Namespace) -> int:
    rung = gates.RUNGS[args.rung]
    model = gates.Model.from_json(json.loads(Path(args.model).read_text()) if args.model else {})
    found = gates.judge(rung, merged(args.results), model)
    for r in found:
        print(f"{r.gate}: {r.verdict}" + (f" -> {r.then}" if r.then else ""))
        for c in r.checks:
            if c.verdict != "pass" or args.verbose:
                print(f"  {c.verdict:8} {c.name}" + (f": {c.detail}" if c.detail else ""))
    verdict = gates.rung_verdict(found)
    print(f"rung {rung.name}: {verdict}")
    return 0 if verdict == "pass" else 1


def plan(args: argparse.Namespace) -> int:
    rung = gates.RUNGS[args.rung]
    print(f"rung {rung.name}: {rung.documents:,} documents, {rung.chunks:,} chunks")
    why = gates.refusal(rung)
    print(f"  starts: {'no, ' + why if why else 'yes'}")
    runs, held, elsewhere = gates.plan(rung)
    print(f"  judges: {', '.join(runs)}")
    for name, need in held:
        print(f"  held back: {name}, until the build has {need}")
    for name, where in elsewhere:
        print(f"  reported by {where}: {name}")
    print(f"  leakage cases: {'; '.join(rung.leakage)}")
    return 0


def _refused(args: argparse.Namespace) -> str | None:
    rung = gates.RUNGS[args.rung]
    endpoints = (
        {"writer": args.writer, "search": args.search} if args.writer and args.search else {}
    )
    why = gates.hosted_refusal(rung, endpoints, args.approve_spend) or gates.refusal(rung)
    if why is None and rung.hosted:
        why = f"rung {rung.name}'s legs are not in this harness yet"
    return why


def run(args: argparse.Namespace) -> int:
    why = _refused(args)
    if why is not None:
        print(f"refused: {why}", file=sys.stderr)
        return 2
    from bench import content_scale_run

    results = asyncio.run(content_scale_run.rung_l(args))
    Path(args.out).write_text(json.dumps(results, indent=2) + "\n")
    print(f"wrote {args.out}")
    return 0


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    sub = p.add_subparsers(dest="command", required=True)
    s = sub.add_parser("plan")
    s.add_argument("--rung", choices=sorted(gates.RUNGS), default="L")
    s = sub.add_parser("rig")
    s.add_argument("--vectors", help="an .npy of the held-out real vectors, one unit row a chunk")
    s.add_argument("--real-queries", help="an .npy of the real queries' unit vectors")
    s.add_argument("--queries", type=int, default=RIG_QUERIES)
    s.add_argument("--seed", type=int, default=0)
    s.add_argument("--out", required=True)
    s = sub.add_parser("run")
    s.add_argument("--rung", choices=sorted(gates.RUNGS), default="L")
    s.add_argument("--writer", help="the shard's writer service, host:port")
    s.add_argument("--search", help="the shard's search service, host:port")
    s.add_argument("--database", default="content_ladder")
    s.add_argument("--target-bytes", type=int, default=1 << 42)
    s.add_argument("--documents", type=int, help="the rung's documents by default")
    s.add_argument("--batch", type=int, default=200, help="documents a writer batch")
    s.add_argument("--queries", type=int, default=RIG_QUERIES)
    s.add_argument("--layout", default="parts of a 0.27 TB shard", choices=gates.LAYOUTS)
    s.add_argument(
        "--ingest-rate", type=float, default=0.0, help="documents a second written while searching"
    )
    s.add_argument("--approve-spend", action="store_true", help="a hosted rung's spend is approved")
    s.add_argument("--seed", type=int, default=0)
    s.add_argument("--out", required=True)
    s = sub.add_parser("judge")
    s.add_argument("--rung", choices=sorted(gates.RUNGS), default="L")
    s.add_argument("--results", action="append", required=True)
    s.add_argument("--model")
    s.add_argument("--verbose", action="store_true")
    return p


def main(argv: Sequence[str] | None = None) -> int:
    args = parser().parse_args(argv)
    command = {"plan": plan, "rig": rig, "run": run, "judge": judge}[args.command]
    return command(args)


if __name__ == "__main__":
    raise SystemExit(main())
