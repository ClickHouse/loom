"""Content at scale: a ladder of rungs that measures the content shards' search path at
10^6 documents locally (rung L) and at 10^8, 10^9 and 10^10 on services of its own (H1,
H2, H3), fits each figure's growth and judges every gate against its line.

    plan   --rung R               the gates R judges on this build, the ones held back and
                                  why, and the ones another harness reports
    rig    --out F [--vectors V --real-queries Q [--real-documents D] [--model M]
                [--check-only]]
                                  the vector leg's records at nested sizes of the real
                                  vectors in V (an .npy of unit rows, read with the queries
                                  in Q) and of the generator, the generator's calibration
                                  and check, and the vector-growth section of a rung's
                                  results: the shared-slope fits, the held-out slice's
                                  recall across shards against a lone slice's and, with M,
                                  its recall after 30 days of inserts at the model's
                                  reference ingest rate against fresh centres; no server.
                                  Its points go to F's .npz, and each generator measurement
                                  to F's .measured.jsonl, which a rerun reads back. With D,
                                  each real row's document, and V holding only the
                                  held-out rows, the generator's filtered check too. With
                                  --check-only, it stops after the checks and removes F's
                                  .npz, and a rerun without it to the same F measures the
                                  growth sizes and adds the vector-growth section
    transitions --vectors V --real-queries Q --out F [--real-documents D] [--languages L]
                [--wide-vectors W --wide-queries WQ] [--renamed R]
                                  rung L's transitions section from the real vectors in V
                                  (`content_scale_rig.transitions`): each transition's list
                                  coverage of the exact top 10 before the recall check and
                                  once it raised the probes; a transition whose input is not
                                  given is left out.
                                  D gives each row's document, for the topics; L a language
                                  label a row; W the same rows in the upgraded model's
                                  space, with its queries WQ; R the renamed chunks' rows and
                                  re-embedded vectors; no server
    run    --rung L --rig F --out F
                                  rung L's load and searches on a stack of the ladder's own
                                  (`content_scale_load`), its corpus drawn from the
                                  generator the rig calibrated, as load whether its check
                                  passed or not; the load_generator section, the end-to-end
                                  and cold sections of its results, saved after each row,
                                  the get, keyed-reads, statements and erasure-lookup
                                  sections, the vector layout, and with --ingest-rate the
                                  write-chain section
    run    --rung H1 --out F --writer W --search S --approve-spend --rung-l F... --model M
                                  rung H1's load and legs on services of the ladder's own
                                  (`content_scale_hosted`): the filtered-rows, latency,
                                  exhaustive-threshold and spend sections, and the growth
                                  points in F's .npz, each saved as it is measured. It
                                  starts only on rung L's results files (--rung-l) and
                                  sections read whole (--rung-l-section NAME=F) that pass as
                                  judge judges them with M. Its load runs over --loaders
                                  processes, a writer bucket's documents in one, and
                                  --resume continues it from each bucket's record
    run    --rung H2 ... --peak-rate R
                                  rung H2's, a shard a namespace and neighbour orgs beside
                                  its own: the filtered-rows, whole-org, latency at the 3x
                                  peak and victim, cost and spend sections, and the growth
                                  points; the cost section prices each component at M's cost
                                  rates. Its load runs and resumes as H1's
    drop   --results F [--service ID...]
                                  the services a run kept, or each ID alone, stopped and
                                  deleted, and the hours they were kept added to F's spend
                                  at their prices. A run keeps them for the rung's suites
                                  (`--keep-services`), when its drop leaves them standing,
                                  or when it is killed before it logs its spend. Refused
                                  while a run writes F
    guard  --results F [--spend-file S...]
                                  the kept services' hours read every minute with F's spend
                                  and each S's, the answers' model dollars among them, and
                                  every kept service dropped at the cap the run recorded
                                  (`--spend-cap-usd`). Refused while a run writes F; a
                                  reading skips while a resumed run writes it
    suite  permissions|migration|leakage --results F --hours H [--spend-file S...] --out O
                                  a suite of rung H1 on the services its run kept
                                  (`content_scale_suites`): the permission feed's drain,
                                  gaps and listing; the cutover copy of the loaded corpus
                                  written into main's tables; or the leakage suite against
                                  a server on them. Each writes its section to O, which
                                  judge reads with --section NAME=O, and refuses to start
                                  when H hours at the kept services' prices pass what the
                                  cap leaves of the guard's meter
    growth --points P... [--rig F] --out F
                                  the vector-growth section from every source's points: the
                                  shared-slope fit, the generator pooled only if the rig's
                                  check passed, the generator's slope against the
                                  self-hosted vectors' over the sizes both were measured at,
                                  and each hosted checkpoint's parts a partition; and with
                                  F, the generator section rung H3's generator gate reads,
                                  each hosted checkpoint's live rows and compressed bytes
                                  by table, and beside them the rig's spec, its two checks
                                  and that slope check. Every generator point must be of
                                  the rig's spec
    judge  --rung R --results F... --model M [--section NAME=F...]
                                  every gate of R on the recorded sections (merged from
                                  each file, and each NAME read whole from its F in place
                                  of the files'), exit 1 on a fail, and exit 2, refused, on
                                  a file that is missing or holds no JSON object, or two
                                  files that hold one section with different values, a
                                  list's rows aside; rung L's answers section is
                                  `content_scale_answers`'s results, and its leakage,
                                  faults, clickhouse_only and embedder sections, each read
                                  whole, come from the leakage suite
                                  (`tests/_leakage_section.py`), the fault gate's content
                                  profile, `content_scale_clickhouse_only` and
                                  `embedder_cost`'s CPU run

A hosted rung refuses to start without its services' endpoints, the approval of its spend
and what its spend and its services' drop need, and creates nothing; rung H1 also refuses
until rung L passes, so a fault rung L can find costs nothing. A fresh hosted run refuses
results that record services still billing, which `drop` takes. `run` exits 2 on every
refusal, and when one of its JSON input files is missing or holds no JSON object, the
refusal names it. A hosted rung stops and drops its services once its spend reaches
`--spend-cap-usd`. This harness runs rungs L, H1 and H2. The generator is load, not
evidence: rung L and H1's generator run, on its growth leg alone, take it whether its check
passed or not, and rung L records the figures that read its neighbourhoods without judging
them. The harness judges rung H3, which runs on the generator's vectors and refuses a
generator whose rows are lighter than real ones at H1's checkpoints; H3's legs, which drive
namespace moves and org deletion on content shards, are not in this harness yet, and the
rung waits for searches served from content shards. Every run, the local one included, reads
and writes only a stack of the ladder's own. `rig` and `run` measure: they are benchmark
runs, not tests.

The model file holds the lines measured or priced before this harness
(`content_scale_gates.Model`): the planning line, the vector leg's scoped p99, the lexical
leg's cost fit, the statement counts per op, the scanned bytes a chunk, the cost model's
other lines and the rates rung H2's cost leg prices its components at, the reference ingest
rate and the hosted rungs' lines, rung L's draw count at the narrowest share among them.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import fcntl
import itertools
import json
import math
import os
import sys
import time
from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from dataclasses import asdict
from operator import itemgetter
from pathlib import Path
from typing import Any

import numpy as np

from bench import content_scale_corpus as corpus
from bench import content_scale_fit as fits
from bench import content_scale_gates as gates

# The real vectors' nested sizes the generator is calibrated on, below the held-out one.
REAL_SIZES = (corpus.ANCHOR_ROWS, 45_406, 90_813, 181_627)
HELD_OUT = 363_254
# The calibration grid's axes, 912 specs: the document's, and the queries' anchors and
# spread beside 0 anchors, a query that is a chunk of a new document. Within each topic
# count the widest document spread comes first: a near spec found early drops more of the
# others.
GRID_TOPICS = (1024, 2048, 4096, 8192)
GRID_DOC_SPREADS = (1.0, 0.8, 0.6, 0.4)
GRID_CHUNK_SPREADS = (0.3, 0.4, 0.5)
GRID_ANCHORS = (2, 4, 6)
GRID_QUERY_SPREADS = (0.3, 0.4, 0.5, 0.6, 0.8, 1.0)
# The generator's nested sizes at rung L, up to its 8.6 x 10^6 chunks.
GENERATOR_SIZES = (363_254, 1_000_000, 3_000_000, 8_600_000)
RIG_QUERIES = 400
# Each H2 neighbour org's documents: their first namespace's 3 in 10, at 8.6 chunks each,
# are 2.6 x 10^6 rows on that namespace's shard, so the eight neighbours' copies add about
# 2% of a full shard to the one the ladder fills.
NEIGHBOUR_DOCUMENTS = 10**6
# A run's record of itself, which no gate reads, so the judge leaves it out: H1's runs on
# the real corpus and on the generator each record their own corpus, load and spend cap, and
# a hosted run its start and what it runs on until its spend is logged and the versions its
# erasure leg ends.
RUN_RECORD = frozenset(
    {
        "rung",
        "corpus",
        "shards",
        "loaded",
        "drawn",
        "kept",
        "deal",
        "spend_cap",
        "started_at",
        "running",
        "erasure_ends",
    }
)
TARGET_RECALLS = (0.95, 0.90)
# The figures a size's records give, by name, with the records each reads: the IVF path's
# rows scanned for each target recall, and the codes' recall at each top N.
FIGURES: dict[str, tuple[str, fits.Statistic]] = {
    **{f"rows for recall {t:g}": ("ivf", fits.rows_for_recall(t)) for t in TARGET_RECALLS},
    **{f"codes recall@{n}": ("codes", fits.column_mean(j)) for j, n in enumerate(fits.CODE_TOPS)},
}


def _records(
    values: np.ndarray, scales: np.ndarray, queries: np.ndarray, seed: int, *, codes: bool
) -> dict[str, np.ndarray]:
    """One size's IVF records, and its code records with `codes` (`content_scale_rig`)."""
    from bench import content_scale_rig as rig

    lists = rig.train_lists(values, seed=seed)
    out = {"ivf": rig.ivf_records(values, scales, lists, queries)}
    if codes:
        out["codes"] = rig.code_records(values, scales, queries)
    return out


def _figures(records: Mapping[str, np.ndarray]) -> dict[str, float]:
    return {name: stat(records[kind]) for name, (kind, stat) in FIGURES.items()}


def _generated(spec: corpus.Spec, n: int) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """The generator's first `n` chunks' vectors of record and each one's document, made a
    document at a time: the int8 values are the only copy of the slice held (8.8 GB at
    8.6 x 10^6 chunks of 1024 dimensions)."""
    values = np.empty((n, spec.dims), dtype=np.int8)
    scales = np.empty(n, dtype=np.float32)
    documents = np.empty(n, dtype=np.int64)
    have, d = 0, 0
    while have < n:
        rows = corpus.document_vectors(spec, d)[: n - have]
        values[have : have + len(rows)], scales[have : have + len(rows)] = corpus.int8_rows(rows)
        documents[have : have + len(rows)] = d
        have += len(rows)
        d += 1
    return values, scales, documents


def calibration_grid(seed: int, dims: int) -> list[corpus.Spec]:
    """Every spec the rig calibrates over, the query axes innermost."""
    queries = [(0, 0.0), *itertools.product(GRID_ANCHORS, GRID_QUERY_SPREADS)]
    documents = itertools.product(GRID_TOPICS, GRID_DOC_SPREADS, GRID_CHUNK_SPREADS)
    return [
        corpus.Spec(
            seed=seed,
            dims=dims,
            topics=t,
            doc_spread=d,
            chunk_spread=c,
            query_anchors=a,
            query_spread=q,
        )
        for t, d, c in documents
        for a, q in queries
    ]


def measured_path(out: str) -> Path:
    """Where a rig whose output goes to `out` keeps its generator measurements."""
    return Path(out).with_suffix(".measured.jsonl")


def cached(path: Path, measure: corpus.Measure, made_under: dict[str, Any]) -> corpus.Measure:
    """`measure`, its figures at each (spec, size) appended to `path` as one JSON line and
    read back from it first, so a rerun or a wider grid measures nothing twice. `made_under`
    holds what else the figures depend on, such as the query count, the training seed and
    the settings the records read: a line made under other values is not read. The file
    holds one build's measurements: a change to the rig's code needs a new one."""

    def key(spec: Mapping[str, Any], n: float) -> str:
        return json.dumps([spec, int(n)], sort_keys=True)

    known: dict[str, Mapping[str, float]] = {}
    if path.exists():
        for line in path.read_text().splitlines():
            found = json.loads(line)
            if found["made_under"] == made_under:
                known[key(found["spec"], found["n"])] = found["figures"]

    def measured(spec: corpus.Spec, n: float) -> Mapping[str, float]:
        k = key(asdict(spec), n)
        if k not in known:
            known[k] = dict(measure(spec, n))
            line = {
                "spec": asdict(spec),
                "n": int(n),
                "made_under": made_under,
                "figures": known[k],
            }
            with path.open("a") as f:
                f.write(json.dumps(line) + "\n")
        return known[k]

    return measured


def _generator_queries(spec: corpus.Spec, count: int) -> np.ndarray:
    return np.asarray([q.vector for q in corpus.queries(spec, count)])


def _generator_records(
    spec: corpus.Spec, n: int, count: int, seed: int, *, codes: bool = True
) -> dict[str, np.ndarray]:
    """The records of the generator's first `n` chunks, read with `count` of its queries."""
    values, scales, _ = _generated(spec, n)
    return _records(values, scales, _generator_queries(spec, count), seed, codes=codes)


def _filtered_records(
    values: np.ndarray, scales: np.ndarray, documents: np.ndarray, queries: np.ndarray, seed: int
) -> dict[float, np.ndarray]:
    """The slice's IVF records at each share of `fits.FILTERED_CHECK_SHARES`, its documents
    dealt as rung H1's proportional namespace deals them and a reader draw's records on
    axis 1."""
    from bench import content_scale_rig as rig

    lists = rig.train_lists(values, seed=seed)
    found, inverse, chunks = np.unique(documents, return_inverse=True, return_counts=True)
    layout = corpus.proportional_layout(len(found))
    rows, wide = corpus.group_rows(layout, chunks.tolist())
    # Each chunk's group by its document's index, -1 for a namespace-wide one, read by all.
    dealt = [layout.group_of(i) for i in range(len(found))]
    groups = np.asarray([-1 if g is None else g for g in dealt])[inverse]
    rng = np.random.default_rng(seed)
    out = {}
    for share in fits.FILTERED_CHECK_SHARES:
        draws = []
        for _ in range(gates.FILTERED_DRAWS[share]):
            granted = corpus.grant(rows, share, rng, held=wide)
            if granted is None:
                raise SystemExit(f"no draw of {len(rows):,} groups reaches f = {share:g}")
            readable = (groups < 0) | np.isin(groups, granted)
            draws.append(rig.ivf_records(values, scales, lists, queries, readable))
        out[share] = np.stack(draws, axis=1)
    return out


def filtered_check(
    spec: corpus.Spec,
    real: tuple[np.ndarray, np.ndarray, np.ndarray],
    queries: np.ndarray,
    seed: int,
) -> list[fits.Check]:
    """The generator at `spec` against the real slice's values, scales and documents in
    `real`, read with `queries`: one check a share, its filtered rows for recall 0.95."""
    stat = fits.draws_mean(fits.rows_for_recall(gates.RECALL))
    measured = _filtered_records(*real, queries, seed)
    generated = _generated(spec, len(real[0]))
    predicted = _filtered_records(*generated, _generator_queries(spec, len(queries)), seed)
    predictions = [
        fits.Prediction(
            name, stat(predicted[f]), stat(measured[f]), fits.interval(measured[f], stat, seed=seed)
        )
        for f, name in zip(fits.FILTERED_CHECK_SHARES, fits.FILTERED_FIGURES, strict=True)
    ]
    return fits.predicted_within(predictions, fits.FILTERED_FIGURES)


def rig(args: argparse.Namespace) -> int:
    """The vector-growth leg: real prefixes and the generator, calibrated, checked, fit."""
    if bool(args.vectors) != bool(args.real_queries):
        raise SystemExit("--vectors and --real-queries go together")
    if args.real_documents and not args.vectors:
        raise SystemExit("--real-documents goes with --vectors")
    if args.check_only and not args.vectors:
        raise SystemExit("--check-only checks the generator against --vectors")
    real = corpus.int8_rows(np.load(args.vectors)) if args.vectors else None
    dims = real[0].shape[1] if real is not None else corpus.Spec.dims
    spec = corpus.Spec(seed=args.seed, dims=dims)
    points: list[fits.Point] = []
    checks: list[fits.Check] = []
    filtered: list[fits.Check] = []
    found: dict[float, dict[str, float]] = {}
    if real is not None:
        values, scales = real
        queries = np.load(args.real_queries).astype(np.float32)[: args.queries]
        if queries.shape[1] != dims:
            raise SystemExit(f"the queries are {queries.shape[1]} wide, the vectors {dims}")
        if len(values) < HELD_OUT:
            raise SystemExit(f"the real vectors hold {len(values):,} rows, {HELD_OUT:,} needed")
        documents = np.load(args.real_documents) if args.real_documents else None
        if documents is not None and len(documents) != len(values):
            raise SystemExit(
                f"the real vectors hold {len(values):,} rows and {len(documents):,} documents"
            )
        if documents is not None and len(values) != HELD_OUT:
            # The held-out slice of a longer file would split its documents, and the
            # generator's slice it is checked against holds whole ones.
            raise SystemExit(
                f"the filtered check reads the held-out vectors whole: {HELD_OUT:,} rows, "
                f"not {len(values):,}"
            )
        order = np.random.default_rng(args.seed).permutation(len(values))
        held: dict[str, np.ndarray] = {}
        held_slice: tuple[np.ndarray, np.ndarray, np.ndarray] | None = None
        held_rows = np.sort(order[:HELD_OUT])
        for n in (*REAL_SIZES, HELD_OUT):
            rows = np.sort(order[:n])
            sliced = values[rows], scales[rows]
            got = _records(*sliced, queries, args.seed, codes=True)
            points.append(fits.Point(fits.REAL, n, got["ivf"]))
            found[n] = _figures(got)
            if n == HELD_OUT:
                held = got
                if documents is not None:
                    held_slice = (*sliced, documents[rows])
        from bench.content_scale_rig import record_settings

        measure = cached(
            measured_path(args.out),
            lambda s, n: _figures(_generator_records(s, int(n), args.queries, args.seed)),
            {"queries": args.queries, "seed": args.seed, "settings": record_settings()},
        )
        spec, calibrated_on = corpus.calibrate(
            measure, found, calibration_grid(args.seed, dims), HELD_OUT
        )
        predicted = measure(spec, HELD_OUT)
        predictions = []
        for name in fits.GENERATOR_FIGURES:
            kind, stat = FIGURES[name]
            spread = fits.interval(held[kind], stat, seed=args.seed)
            predictions.append(
                fits.Prediction(name, predicted[name], found[HELD_OUT][name], spread)
            )
        checks = fits.generator_check(calibrated_on, HELD_OUT, predictions)
        if held_slice is not None:
            filtered = filtered_check(spec, held_slice, queries, args.seed)
    out: dict[str, Any] = {"spec": asdict(spec), "generator_check": [asdict(c) for c in checks]}
    if found:
        # What the calibration's loss and the check read, by size.
        out["real_figures"] = {str(int(n)): figures for n, figures in found.items()}
    if filtered:
        out["filtered_check"] = [asdict(c) for c in filtered]
    if args.check_only:
        # A rerun without --check-only to the same --out measures the growth sizes: it reads
        # the calibration and the held-out prediction back from the measurement file. The
        # points an earlier full run saved beside --out may be of other settings: none stay.
        Path(args.out).write_text(json.dumps(out, indent=2) + "\n")
        points_path(args.out).unlink(missing_ok=True)
        print(json.dumps(out, indent=2))
        return 0
    for n in GENERATOR_SIZES:
        got = _generator_records(spec, n, args.queries, args.seed, codes=False)
        points.append(fits.Point(fits.GENERATOR, n, got["ivf"]))
    growth = [
        fits.fit(
            f"rows for recall {t:g}",
            points,
            statistic=fits.rows_for_recall(t),
            generator_passed=fits.passed(checks),
        )
        for t in TARGET_RECALLS
    ]
    out["vector_growth"] = {
        "fit": _fit_json(growth[0]),
        f"fit at recall {TARGET_RECALLS[1]:g}": _fit_json(growth[1]),
    }
    if real is not None:
        named = documents[held_rows] if documents is not None else held_rows
        out["vector_growth"].update(
            spread_and_drift(
                values[held_rows], scales[held_rows], named, queries, args.model, args.seed
            )
        )
    Path(args.out).write_text(json.dumps(out, indent=2) + "\n")
    rig_meta = {"rung": "rig"}
    generator_meta = {**rig_meta, "spec": asdict(spec)}
    save_points(
        points_path(args.out),
        [(p, generator_meta if p.source == fits.GENERATOR else rig_meta) for p in points],
    )
    print(json.dumps(out["vector_growth"], indent=2))
    return 0


def spread_and_drift(
    values: np.ndarray,
    scales: np.ndarray,
    documents: np.ndarray,
    queries: np.ndarray,
    model_path: str | None,
    seed: int,
) -> dict[str, Any]:
    """The held-out slice's recall across shards (`content_scale_rig.across_shards`), its
    rows placed by `documents`, and with a model that gives the reference ingest rate, its
    recall after `DRIFT_DAYS` of inserts at that rate (`content_scale_rig.drift`)."""
    from bench import content_scale_rig as rig

    held = rig.Slice(values, scales)
    shards = rig.placed(documents, rig.SPREAD_SHARDS)
    out: dict[str, Any] = {
        "across_shards": asdict(rig.across_shards(held, shards, queries, seed=seed))
    }
    rate = gates.Model.read(model_path).ingest_docs_per_s
    if rate is not None:
        inserted = rate * rig.DRIFT_DAYS * 86_400 * corpus.Spec.chunks_mean
        out["drift"] = asdict(rig.drift(held, queries, inserted, seed=seed))
    return out


def _per_row(path: str, rows: int, what: str) -> np.ndarray:
    found: np.ndarray = np.load(path)
    if len(found) != rows:
        raise SystemExit(f"{path} holds {len(found):,} {what}, the vectors {rows:,} rows")
    return found


def _queries(path: str, count: int, dims: int) -> np.ndarray:
    found: np.ndarray = np.load(path).astype(np.float32)[:count]
    if found.shape[1] != dims:
        raise SystemExit(f"the queries in {path} are {found.shape[1]} wide, their vectors {dims}")
    return found


def transitions(args: argparse.Namespace) -> int:
    """Rung L's transitions section from the real vectors (`content_scale_rig.transitions`):
    each transition whose input is given, the others left out."""
    from bench import content_scale_rig as rig

    if bool(args.wide_vectors) != bool(args.wide_queries):
        raise SystemExit("--wide-vectors and --wide-queries go together")
    real = rig.Slice(*corpus.int8_rows(np.load(args.vectors)))
    n, dims = real.values.shape
    queries = _queries(args.real_queries, args.queries, dims)
    documents = _per_row(args.real_documents, n, "documents") if args.real_documents else None
    languages = _per_row(args.languages, n, "labels") if args.languages else None
    wide = None
    if args.wide_vectors:
        space = rig.Slice(*corpus.int8_rows(_per_row(args.wide_vectors, n, "rows")))
        wide = space, _queries(args.wide_queries, args.queries, space.values.shape[1])
    renamed = None
    if args.renamed:
        with np.load(args.renamed) as found:
            rows, fresh = found["rows"].astype(np.int64), found["vectors"]
        if len(rows) != len(fresh) or len(set(rows.tolist())) != len(rows):
            raise SystemExit(f"{args.renamed} needs one vector for each of its distinct rows")
        if len(rows) and not (0 <= rows.min() and rows.max() < n):
            raise SystemExit(f"{args.renamed} names rows past the vectors' {n:,}")
        if fresh.shape[1] != dims:
            raise SystemExit(f"the renamed vectors are {fresh.shape[1]} wide, the vectors {dims}")
        renamed = rows, rig.Slice(*corpus.int8_rows(fresh))
    found = rig.transitions(
        real,
        queries,
        seed=args.seed,
        documents=documents,
        languages=languages,
        wide=wide,
        renamed=renamed,
    )
    out = {"transitions": {name: asdict(t) for name, t in found.items()}}
    Path(args.out).write_text(json.dumps(out, indent=2) + "\n")
    print(json.dumps(out, indent=2))
    return 0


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


def points_path(out: str) -> Path:
    """Where a run whose results go to `out` keeps its points."""
    return Path(out).with_suffix(".npz")


def save_points(path: Path, points: Sequence[tuple[fits.Point, Mapping[str, Any]]]) -> None:
    """Each point's records under its index, and an index of each one's source, size and
    facts (its rung, the slice's rows, lists and parts), in one compressed file."""
    index = [{**meta, "source": p.source, "n": p.n} for p, meta in points]
    records: dict[str, Any] = {str(i): p.records for i, (p, _) in enumerate(points)}
    records["index"] = np.asarray(json.dumps(index))
    np.savez_compressed(path, **records)


def load_points(path: str | Path) -> list[tuple[fits.Point, dict[str, Any]]]:
    with np.load(path) as found:
        index = json.loads(str(found["index"]))
        return [
            (fits.Point(m["source"], float(m["n"]), found[str(i)]), m) for i, m in enumerate(index)
        ]


def growth(args: argparse.Namespace) -> int:
    """The vector-growth section from the points of every file: the fit of the rows for
    recall 0.95 over every source, the generator's slope against the self-hosted vectors'
    over the sizes both were measured at, and each hosted checkpoint's parts a partition;
    and with the rig's results, the generator section rung H3's gate reads: each hosted
    checkpoint's live rows and compressed bytes by table, and beside them the rig's spec,
    its two checks and that slope check. Refused, with exit 2, when the rig's file is
    missing, holds no JSON object or names no spec, as `content_scale_run.rig_generator`
    refuses it, and when a generator point is of another spec than the rig's."""
    rig_out: dict[str, Any] = {}
    if args.rig:
        try:
            rig_out = gates.read_object(args.rig)
        except (OSError, ValueError) as e:
            print(f"refused: {e}", file=sys.stderr)
            return 2
        if not rig_out.get("spec"):
            why = f"{args.rig} names no generator spec: --rig takes the rig's output"
            print(f"refused: {why}", file=sys.stderr)
            return 2
    found = [pm for path in args.points for pm in load_points(path)]
    # The rig's checks and the slope check count for the generator at the rig's spec alone.
    if args.rig and any(
        m.get("spec") != rig_out["spec"] for p, m in found if p.source == fits.GENERATOR
    ):
        raise SystemExit(f"generator points of another spec than {args.rig}'s")
    checks = rig_out.get("generator_check", [])
    passed = bool(checks) and all(c["verdict"] == "pass" for c in checks)
    name, stat = f"rows for recall {TARGET_RECALLS[0]:g}", fits.rows_for_recall(TARGET_RECALLS[0])
    fit = fits.fit(name, [p for p, _ in found], statistic=stat, generator_passed=passed)
    section: dict[str, Any] = {"fit": _fit_json(fit)}
    # The rig's points are at sizes of their own: the two sources' slopes are compared over
    # the hosted runs' checkpoints.
    slope = generator_slope([p for p, m in found if m.get("rung") != "rig"], stat)
    if slope is not None:
        section["generator_slope"] = {"verdict": slope.verdict, "detail": slope.detail}
    layouts = sorted((p.source, p.n, m["parts"]) for p, m in found if "parts" in m)
    if layouts:
        section["parts"] = [{"source": s, "n": n, "parts": k} for s, n, k in layouts]
    out: dict[str, Any] = {"vector_growth": section}
    if args.rig:
        measured = [
            {"rung": m["rung"], "source": p.source, "n": p.n, "table": table, **figures}
            for p, m in found
            for table, figures in (m.get("tables") or {}).items()
        ]
        measured.sort(key=itemgetter("rung", "source", "n", "table"))
        generator = {
            "spec": rig_out["spec"],
            "tables": measured,
            "generator_check": checks,
            "filtered_check": rig_out.get("filtered_check"),
            "slope": section.get("generator_slope"),
        }
        out["generator"] = {k: v for k, v in generator.items() if v}
    Path(args.out).write_text(json.dumps(out, indent=2) + "\n")
    print(json.dumps(out, indent=2))
    return 0


def generator_slope(points: Sequence[fits.Point], stat: fits.Statistic) -> fits.Check | None:
    """The generator's slope against the self-hosted vectors', each fit alone over the
    sizes both sources were measured at; None when either source has no point."""
    by = {s: [p for p in points if p.source == s] for s in (fits.SELF_HOSTED, fits.GENERATOR)}
    if not all(by.values()):
        return None
    common = {p.n for p in by[fits.SELF_HOSTED]} & {p.n for p in by[fits.GENERATOR]}
    real, generated = (
        fits.fit(source, [p for p in found if p.n in common], statistic=stat, generator_passed=True)
        for source, found in by.items()
    )
    return fits.same_slope(real, generated)


def merged(paths: Sequence[str], skip: Collection[str] = ()) -> dict[str, Any]:
    """The sections of several results files as one: a list section's rows are joined, and
    any other section is taken from the file that holds it. ValueError when two files hold
    one such section with different values: no gate's verdict rests on which file came
    last. A run's own record (`RUN_RECORD`) and the sections `skip` names are left out."""
    out: dict[str, Any] = {}
    held: dict[str, str] = {}  # the file each section came from
    for path in paths:
        for key, value in gates.read_object(path).items():
            if key in RUN_RECORD or key in skip:
                continue
            if isinstance(value, list) and isinstance(out.get(key), list):
                out[key] = [*out[key], *value]
            elif key in out and out[key] != value:
                raise ValueError(f"{held[key]} and {path} hold different {key} sections")
            else:
                out[key] = value
                held[key] = path
    return out


def read_results(paths: Sequence[str], sections: Sequence[str] = ()) -> dict[str, Any]:
    """What a rung is judged on: each NAME=FILE of `sections` read whole as the section
    NAME, and the other sections of the results files `merged`. The files' own NAME
    sections are not read, so they never conflict. Every file holds a JSON object
    (`gates.read_object`)."""
    whole: dict[str, Any] = {}
    for named in sections:
        name, _, path = named.partition("=")
        whole[name] = gates.read_object(path)
    return {**merged(paths, skip=whole.keys()), **whole}


def judge(args: argparse.Namespace) -> int:
    rung = gates.RUNGS[args.rung]
    try:
        model = gates.Model.read(args.model)
        results = read_results(args.results, args.section or ())
    except (OSError, ValueError) as e:
        print(f"refused: {e}", file=sys.stderr)
        return 2
    found = gates.judge(rung, results, model)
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
    load = [name for name in runs if rung.name in gates.GATES[name].load]
    if load:
        print(f"  records as load, the generator is not evidence: {', '.join(load)}")
    for name, need in held:
        print(f"  held back: {name}, until the build has {need}")
    for name, where in elsewhere:
        print(f"  reported by {where}: {name}")
    print(f"  leakage cases: {'; '.join(rung.leakage)}")
    return 0


def generator_refusal(args: argparse.Namespace) -> str | None:
    """Why rung H3 may not start on its corpus: not the generator at the rig's spec, or a
    generator whose gate fails on H1's growth file (`--growth`), or one of another spec.
    A file missing or holding no JSON object raises, naming it (`gates.read_object`)."""
    if args.corpus != "generator":
        return "rung H3 runs on the generator's vectors: --corpus generator"
    if not args.rig:
        return "the generator runs at the spec the rig calibrated: --rig"
    if not args.growth:
        return "rung H3's gates rest on the generator's bytes a row: --growth, H1's growth file"
    found = gates.read_object(args.growth)
    failing = _failing(gates.generator_bytes(found, gates.Model()).checks)
    if failing:
        return f"H3's lines would pass on a lighter load: the generator fails {failing}"
    spec = (found.get("generator") or {}).get("spec")
    if spec != gates.read_object(args.rig).get("spec"):
        return "the generator section in --growth is of another spec than --rig's"
    return None


def rung_l_refusal(args: argparse.Namespace) -> str | None:
    """Why rung H1 may not start: no rung L results (`--rung-l`) or no model file, or a gate
    of rung L that fails on them, with the sections read whole (`--rung-l-section`), judged
    as `judge --rung L` judges them. A fault found at rung L costs nothing; found at H1, it
    costs hosted days. A file it cannot read, or two that conflict, raise, naming them
    (`read_results`)."""
    if not args.rung_l:
        return "rung H1 starts once rung L passes: --rung-l names rung L's results files"
    if not args.model:
        return "rung H1 starts once rung L passes, judged on the model file's lines: --model"
    model = gates.Model.read(args.model)
    results = read_results(args.rung_l, args.rung_l_section or ())
    failed = [
        f"{r.gate} ({_failing(r.checks)})"
        for r in gates.judge(gates.RUNGS["L"], results, model)
        if r.verdict == "fail"
    ]
    return f"rung H1 starts once rung L passes: it fails {', '.join(failed)}" if failed else None


def _failing(checks: Sequence[gates.Check]) -> str:
    """The failing checks, each with its detail as the judge prints it."""
    return "; ".join(
        f"{c.name}: {c.detail}" if c.detail else c.name for c in checks if c.verdict == "fail"
    )


def rig_refusal(args: argparse.Namespace) -> str | None:
    """Why rung L may not run on `--rig`'s generator: no `--rig`, or a resumed run's `--out`
    holds no run of it, or one drawn with other figures. The run being resumed saved its
    spec and draw before loading: a stack loaded from another generator or count holds
    documents the truth would not, and rows of other readers, queries, writer rate or
    lexical weight are not one run with the new ones. No flag sets the weight, so a file
    saved at another one needs a fresh run. A file missing, holding no JSON object or, for
    `--rig`, no spec raises, naming it (`content_scale_run.rig_generator`)."""
    from bench import content_scale_run

    if not args.rig:
        return "rung L draws its corpus from the generator a rig calibrated: --rig"
    _, generator = content_scale_run.rig_generator(args.rig)
    if not args.resume:
        return None
    earlier = gates.read_object(args.out) if Path(args.out).exists() else {}
    if (earlier.get("load_generator") or {}).get("spec") != generator["spec"]:
        return f"{args.out} holds no run of this rig's generator"
    draw = content_scale_run.drawn(args)
    changed = [k for k, v in draw.items() if (earlier.get("drawn") or {}).get(k) != v]
    if changed:
        return f"{args.out} holds a run drawn with other {', '.join(changed)}"
    return None


def billing_refusal(args: argparse.Namespace) -> str | None:
    """Why a fresh hosted run may not write over `--out`: it records services still billing,
    those a run kept (`kept`) or a killed run's (`running`), which `drop` and `guard` find
    only there. OSError or ValueError naming `--out` when it holds no JSON object."""
    if args.resume or not Path(args.out).exists():
        return None
    earlier = gates.read_object(args.out)
    if "kept" in earlier or "running" in earlier:
        return (
            f"{args.out} records services still billing, which a fresh run would overwrite: "
            f"take them with `content_scale.py drop --results {args.out}`, or continue that "
            "run with --resume"
        )
    return None


def _refused(args: argparse.Namespace) -> str | None:
    """Why `run` may not start. Each check returns its reason, or raises OSError or
    ValueError naming an input file it cannot use, which `run` refuses on too. A hosted rung
    checks first that it would overwrite no record of services still billing."""
    rung = gates.RUNGS[args.rung]
    endpoints = (
        {"writer": args.writer, "search": args.search} if args.writer and args.search else {}
    )
    why = billing_refusal(args) if rung.hosted else None
    why = why or gates.hosted_refusal(rung, endpoints, args.approve_spend)
    if why is None and rung.name == "H1":
        why = rung_l_refusal(args)
    if why is None and rung.name == "H3":
        why = generator_refusal(args)
    if why is None and rung.hosted and rung.name not in gates.LEGS:
        why = f"rung {rung.name}'s legs are not in this harness yet"
    # The build's capabilities refuse before a hosted run's own checks, which read its
    # corpus whole.
    why = why or gates.refusal(rung)
    if why is None and not rung.hosted:
        why = rig_refusal(args)
    if why is None and rung.hosted:
        from bench import content_scale_hosted as hosted

        why = hosted.refusal(args)
        # Last, as it reads each service from the Cloud API.
        if why is None:
            why = asyncio.run(
                hosted.service_refusal(args.cloud_org, list(args.service), args.writer, args.search)
            )
    return why


def saver(path: Path) -> Callable[[dict[str, Any]], None]:
    """Results written to `path` whole each time, through a file beside it, so a run that
    stops leaves the last rows it saved. `path`'s directory is made when the saver is."""
    path.parent.mkdir(parents=True, exist_ok=True)

    def save(results: dict[str, Any]) -> None:
        part = path.with_name(path.name + ".part")
        part.write_text(json.dumps(results, indent=2) + "\n")
        part.replace(path)

    return save


def run(args: argparse.Namespace) -> int:
    """The rung `args` names, once no check refuses it (`_refused`). A hosted rung takes its
    results' lock (`run_lock`) before its checks, which read a resumed run's results and
    each service, so none reads a file a live run, a drop or a guard's reading writes. Rung
    L's results are local: it takes no lock."""
    if args.rung == "L":
        return 2 if _refuses(args) else _rung_l(args)
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    with run_lock(out) as held:
        if not held:
            print(f"refused: {LOCK_HELD} {args.out}", file=sys.stderr)
            return 2
        return 2 if _refuses(args) else _hosted(args, out)


def _refuses(args: argparse.Namespace) -> bool:
    """Whether a check refuses `run` (`_refused`), printing why when one does."""
    try:
        why = _refused(args)
    except (OSError, ValueError) as e:  # an input file a check cannot use
        why = str(e)
    if why is not None:
        print(f"refused: {why}", file=sys.stderr)
    return why is not None


def _hosted(args: argparse.Namespace, out: Path) -> int:
    """The hosted rung `args` names, its results saved to `out` and its points beside it."""
    from bench import content_scale_hosted

    points = points_path(args.out)
    earlier: dict[str, Any] = {}
    found: list[tuple[fits.Point, dict[str, Any]]] = []
    if args.resume:
        # What the run it resumes measured, which this one keeps: its refusal read the file.
        earlier = json.loads(out.read_text())
        found = load_points(points) if points.exists() else []
    try:
        asyncio.run(
            content_scale_hosted.rung(
                args,
                saver(out),
                lambda measured: save_points(points, measured),
                earlier=earlier,
                points=found,
            )
        )
    except content_scale_hosted.CapReached as e:
        print(f"stopped at the spend cap: {e}; wrote {args.out} and {points}", file=sys.stderr)
        return 1
    print(f"wrote {args.out} and {points}")
    return 0


def _rung_l(args: argparse.Namespace) -> int:
    from bench import content_scale_run

    if args.in_flight is None:
        args.in_flight = 8

    # Both files were read by its refusal (`rig_refusal`): a resumed run's `--out` holds the
    # run it resumes.
    spec, generator = content_scale_run.rig_generator(args.rig)
    out = Path(args.out)
    earlier = gates.read_object(args.out) if args.resume else {}
    results = asyncio.run(content_scale_run.rung_l(args, spec, generator, saver(out), earlier))
    saver(out)(results)
    print(f"wrote {args.out}")
    return 0


@contextlib.contextmanager
def locked(path: Path) -> Iterator[None]:
    """`path` held against another `drop` or `guard` of it until the block ends: each reads
    the results, drops services and writes them back."""
    with path.with_name(path.name + ".lock").open("w") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        yield


@contextlib.contextmanager
def run_lock(path: Path) -> Iterator[bool]:
    """Takes the lock a hosted run holds on its results at `path` while it lives, without
    waiting, and yields whether it got it. The kernel releases it when the holder dies,
    however it dies."""
    with path.with_name(path.name + ".run").open("w") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            held = True
        except BlockingIOError:
            held = False
        yield held


# Why `drop` and `guard` leave the results of a run that holds its lock.
RUN_LIVE = "the run is still running: it drops or keeps its services as it ends"
# Why a hosted run does not start on results whose lock another process holds: a run holds
# it while it lives, and a drop and each reading of a guard while they act.
LOCK_HELD = "another run, a drop or a guard holds"


@contextlib.contextmanager
def ended_run_results(out: Path) -> Iterator[dict[str, Any] | None]:
    """The results at `out`, held against another `drop`, `guard` or run until the block
    ends; None while a run holds its lock (`run_lock`). A killed run's services are kept
    from now, and the results saved so (`adopt`)."""
    from bench import content_scale_hosted

    with locked(out), run_lock(out) as held:
        if not held:
            yield None
            return
        results = json.loads(out.read_text())
        if "running" in results:
            content_scale_hosted.adopt(results)
            saver(out)(results)
        yield results


def drop(args: argparse.Namespace) -> int:
    """The services a run kept, or those `--service` names, stopped and deleted, and the
    hours they were kept added to its results' spend. A run keeps them for its rung's
    suites, when its drop leaves them standing, or when it is killed before it logs its
    spend (`ended_run_results`)."""
    from bench import content_scale_hosted

    out = Path(args.results)
    services = args.service or ()
    with ended_run_results(out) as results:
        if results is None:
            print(f"refused: {RUN_LIVE}", file=sys.stderr)
            return 2
        if why := content_scale_hosted.drop_refusal(results, services):
            print(f"refused: {why}", file=sys.stderr)
            return 2
        left = asyncio.run(content_scale_hosted.drop_kept(results, services))
        saver(out)(results)
    if left:
        print(f"services NOT dropped, kept for the next drop: {', '.join(left)}", file=sys.stderr)
        return 1
    return 0


def guard(args: argparse.Namespace) -> int:
    """The services a run kept, metered every minute against the cap it recorded, with the
    spend of each `--spend-file`, and all dropped once the meter reaches it, the dollars it
    reached saved first (`reached`, which the answers stop on); one a drop leaves standing
    is dropped again at the next reading. Each reading holds the results and the run's lock
    (`ended_run_results`), so it takes a killed run's services, and skips while a resumed
    run writes them, as that run meters itself. Exit 0 once a `drop` took every one before
    the cap, 1 once they are gone past it."""
    from bench import content_scale_hosted as hosted

    out = Path(args.results)
    spend = args.spend_file or ()
    with ended_run_results(out) as results:
        why = _guard_refusal(results)
    if why is not None:
        print(f"refused: {why}", file=sys.stderr)
        return 2
    hosted.name_unwritten(spend)
    while True:
        with ended_run_results(out) as results:
            ended = None if results is None else _guard_reading(out, results, spend)
        if ended is not None:
            return ended
        time.sleep(hosted.METER_S)


def _guard_refusal(results: dict[str, Any] | None) -> str | None:
    """Why `guard` may not meter a run's results: a run holds them (None), `drop` may not
    take its services, or it recorded no spend cap."""
    from bench import content_scale_hosted as hosted

    if results is None:
        return RUN_LIVE
    if why := hosted.drop_refusal(results):
        return why
    if "usd" not in (results.get("spend_cap") or {}):
        return "the run recorded no spend cap: drop its services with `drop`"
    return None


def _guard_reading(out: Path, results: dict[str, Any], spend: Sequence[str]) -> int | None:
    """One reading of `guard` on the results at `out`: its exit code once no service is kept
    or the drop at the cap took them all, else None."""
    from bench import content_scale_hosted as hosted

    cap = results["spend_cap"]
    if "kept" not in results:
        print("no service is kept", file=sys.stderr)
        return 1 if "reached" in cap else 0
    dollars = hosted.metered(results, hosted.spend_files(spend), time.time())
    if dollars < cap["usd"]:
        return None
    cap.setdefault("reached", round(dollars, 2))
    # Saved before the drop, whose waits on Cloud leave the services kept: the answers read
    # `reached` and stop on it.
    saver(out)(results)
    print(f"stopped at the spend cap: {hosted.cap_reached(dollars, cap['usd'])}", file=sys.stderr)
    left = asyncio.run(hosted.drop_kept(results))
    saver(out)(results)
    if left:
        print(f"services NOT dropped, tried again in a minute: {', '.join(left)}", file=sys.stderr)
        return None
    return 1


def suite(args: argparse.Namespace) -> int:
    """A suite of rung H1 on the services its run kept (`content_scale_suites`), its
    section written to `--out`."""
    from bench import content_scale_hosted, content_scale_suites
    from server.wiring import wire

    content_scale_hosted.name_unwritten(args.spend_file or ())
    why = content_scale_suites.refusal(args)
    if why is not None:
        print(f"refused: {why}", file=sys.stderr)
        return 2
    wire()  # the stamps and observers a server's writes take, which the suites' writes need
    return content_scale_suites.run(args)


def _checkpoints(value: str) -> tuple[int, ...]:
    return tuple(int(float(x)) for x in value.split(","))


class _Services(argparse.Action):
    """Each `--service ID=USD` into one dict of the services' prices an hour."""

    def __call__(
        self,
        parser: argparse.ArgumentParser,
        namespace: argparse.Namespace,
        values: Any,
        option_string: str | None = None,
    ) -> None:
        service, price = values
        services = getattr(namespace, self.dest) or {}
        if service in services:
            parser.error(f"{option_string} {service}: each service is named once")
        setattr(namespace, self.dest, {**services, service: price})


def _service(value: str) -> tuple[str, float]:
    """A service id and its price an hour, `ID=USD`."""
    service, _, usd = value.partition("=")
    try:
        price = float(usd)
    except ValueError:
        price = math.nan
    if not (service and math.isfinite(price) and price > 0):
        raise argparse.ArgumentTypeError(
            f"{value!r} is not ID=USD, a service and its price an hour"
        )
    return service, price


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
    s.add_argument(
        "--real-documents", help="an .npy of each real vector's document: the filtered check"
    )
    s.add_argument(
        "--model", help="the model file, whose reference ingest rate the drift's inserts take"
    )
    s.add_argument("--queries", type=int, default=RIG_QUERIES)
    s.add_argument("--seed", type=int, default=0)
    s.add_argument(
        "--check-only",
        action="store_true",
        help="stop after the generator's checks: no growth sizes and no points",
    )
    s.add_argument("--out", required=True)
    s = sub.add_parser("transitions")
    s.add_argument("--vectors", required=True, help="an .npy of the real vectors in write order")
    s.add_argument("--real-queries", required=True, help="an .npy of the real queries")
    s.add_argument("--real-documents", help="an .npy of each real vector's document: topics")
    s.add_argument("--languages", help="an .npy of each real vector's language label")
    s.add_argument("--wide-vectors", help="an .npy of the same rows in the upgraded model's space")
    s.add_argument("--wide-queries", help="an .npy of the real queries in that space")
    s.add_argument(
        "--renamed", help="an .npz of renamed chunks: their `rows` and re-embedded `vectors`"
    )
    s.add_argument("--queries", type=int, default=RIG_QUERIES)
    s.add_argument("--seed", type=int, default=0)
    s.add_argument("--out", required=True)
    s = sub.add_parser("run")
    s.add_argument("--rung", choices=sorted(gates.RUNGS), default="L")
    s.add_argument(
        "--rig",
        help="the rig's output: the generator it checked, rung L's corpus and a hosted "
        "rung's generator corpus",
    )
    s.add_argument("--writer", help="the shard's writer service, host:port")
    s.add_argument("--search", help="the shard's search service, host:port")
    s.add_argument("--database", default="content_ladder")
    s.add_argument("--target-bytes", type=int, default=1 << 42)
    s.add_argument("--documents", type=int, help="the rung's documents by default")
    s.add_argument(
        "--batch",
        type=int,
        default=200,
        help=(
            "documents a write holds at rung L, all of one namespace, split over its writer"
            " buckets; at a hosted rung, the documents of a loader's batch, over every"
            " namespace"
        ),
    )
    s.add_argument(
        "--in-flight",
        type=int,
        help=(
            "writes run at once: of one namespace at rung L (8 by default), of a batch's"
            " namespaces at a hosted rung (by default floor(half the Postgres statement"
            " timeout / (4 x the longest loop block of the loader's second batch)), from 1"
            " to 8)"
        ),
    )
    s.add_argument(
        "--resume",
        action="store_true",
        help=(
            "continue a run on its stack: written documents, saved rows and the statements"
            " section are kept; at a hosted rung, its load from each writer bucket's record"
        ),
    )
    s.add_argument("--queries", type=int, default=RIG_QUERIES)
    s.add_argument(
        "--ingest-rate",
        type=float,
        default=0.0,
        help="documents a second written while searching, the reference rate to pass",
    )
    s.add_argument("--approve-spend", action="store_true", help="a hosted rung's spend is approved")
    s.add_argument("--seed", type=int, default=0)
    s.add_argument("--out", required=True)
    h = s.add_argument_group("a hosted rung (content_scale_hosted)")
    h.add_argument("--corpus", choices=("real", "generator"), default="real")
    h.add_argument(
        "--texts", help='the real corpus: a JSONL file of {"text": ..., "path": ...} documents'
    )
    h.add_argument("--growth", help="H3: H1's growth file, whose generator section it rests on")
    h.add_argument(
        "--rung-l",
        action="append",
        help="H1: a results file of rung L, which must pass before H1 starts",
    )
    h.add_argument(
        "--rung-l-section",
        action="append",
        help="H1: NAME=FILE, a section of rung L read whole, as judge's --section",
    )
    h.add_argument(
        "--leg",
        action="append",
        choices=sorted({leg for found in gates.LEGS.values() for leg in found}),
        help="every leg of the rung by default",
    )
    h.add_argument("--checkpoints", type=_checkpoints, help="the growth slice's rows, a,b,...")
    h.add_argument(
        "--model",
        help="the model file: H1 needs it, as rung L is judged on its lines before H1 starts; "
        "rung L's draw count at f = 0.001, H2's peak and cost rates",
    )
    h.add_argument("--training-wait", type=float, default=6 * 3600.0, help="seconds")
    h.add_argument(
        "--embed-concurrency", type=int, default=8, help="embedding calls at once a batch"
    )
    h.add_argument(
        "--loaders",
        type=int,
        # One core for the run's own process and one for the rest of the host.
        default=max(1, (os.cpu_count() or 3) - 2),
        help="a hosted rung's loader processes, each writing its writer buckets' documents",
    )
    h.add_argument(
        "--deal-dir",
        help="a hosted rung's folder of the load's deal by writer bucket, the buckets' "
        "records and the load's figures, beside --out by default",
    )
    h.add_argument("--latency-queries", type=int, default=40)
    h.add_argument("--burst-concurrency", type=int, default=64)
    h.add_argument("--burst-seconds", type=float, default=300.0)
    h.add_argument(
        "--hourly-usd", type=float, help="the run's price an hour: its services' and its embedder's"
    )
    h.add_argument(
        "--spend-cap-usd",
        type=float,
        help="the spend at which the run stops and drops its services, kept or not",
    )
    h.add_argument("--cloud-org", help="the ClickHouse Cloud organization of the services")
    h.add_argument(
        "--service",
        action=_Services,
        type=_service,
        help="ID=USD: a service id dropped on exit, and its price an hour within --hourly-usd; "
        "the insert service, --writer's and the warehouse's first, is named first, then "
        "--search's",
    )
    h.add_argument("--peak-rate", type=float, help="H2: searches a second at the 3x peak")
    h.add_argument("--peak-seconds", type=float, default=600.0, help="H2: each mix's pass")
    h.add_argument(
        "--labelled",
        help="H2's lexical leg: a BEIR set's directory, its passages written into the first "
        "namespace among its real text",
    )
    h.add_argument(
        "--labelled-questions",
        type=int,
        default=600,
        help="H2's lexical leg: the set's questions drawn, each with a relevant passage",
    )
    h.add_argument(
        "--neighbour-documents",
        type=int,
        default=NEIGHBOUR_DOCUMENTS,
        help="H2: each neighbour org's",
    )
    h.add_argument(
        "--neighbour-concurrency",
        type=int,
        default=4,
        help="H2: whole-org searches each neighbour keeps running",
    )
    h.add_argument(
        "--keep-services",
        action="store_true",
        help="keep the services for the rung's suites; `drop` drops them afterwards",
    )
    s = sub.add_parser("drop")
    s.add_argument("--results", required=True, help="the results of a run that kept them")
    s.add_argument(
        "--service",
        action="append",
        help="a kept service's id, dropped while the others stay kept; every one by default",
    )
    s = sub.add_parser("guard")
    s.add_argument("--results", required=True, help="the results of a run that kept them")
    s.add_argument(
        "--spend-file",
        action="append",
        help="another results file whose spend counts toward the cap, such as the answers'",
    )
    s = sub.add_parser("suite")
    s.add_argument("name", choices=("permissions", "migration", "leakage"))
    s.add_argument("--results", required=True, help="the results of a run that kept them")
    s.add_argument("--out", required=True, help="the section, which judge reads with --section")
    s.add_argument(
        "--documents",
        type=int,
        help="permissions: the copies the feed changes, one namespace's at H1 by default; "
        "migration: the corpus's documents copied, the rung's by default",
    )
    s.add_argument("--texts", help="migration: the corpus the run loaded")
    s.add_argument(
        "--database",
        default="content_migration",
        help="migration: the content database the cutover copies into",
    )
    s.add_argument("--batch", type=int, default=200, help="documents a write")
    s.add_argument("--in-flight", type=int, default=8, help="writes at once")
    s.add_argument(
        "--hours",
        type=float,
        required=True,
        help="the hours it keeps the services, estimated: refused past the cap's remainder",
    )
    s.add_argument(
        "--spend-file",
        action="append",
        help="another results file whose spend counts toward the cap, such as the answers'",
    )
    s = sub.add_parser("growth")
    s.add_argument("--points", action="append", required=True)
    s.add_argument("--rig", help="the rig's results, whose generator check decides pooling")
    s.add_argument("--out", required=True)
    s = sub.add_parser("judge")
    s.add_argument("--rung", choices=sorted(gates.RUNGS), default="L")
    s.add_argument("--results", action="append", required=True)
    s.add_argument("--model")
    s.add_argument(
        "--section",
        action="append",
        help="NAME=FILE: a section read whole, in place of the files' own NAME, not merged",
    )
    s.add_argument("--verbose", action="store_true")
    return p


def main(argv: Sequence[str] | None = None) -> int:
    args = parser().parse_args(argv)
    commands = {
        "plan": plan,
        "rig": rig,
        "transitions": transitions,
        "run": run,
        "drop": drop,
        "guard": guard,
        "suite": suite,
        "growth": growth,
        "judge": judge,
    }
    return commands[args.command](args)


if __name__ == "__main__":
    raise SystemExit(main())
