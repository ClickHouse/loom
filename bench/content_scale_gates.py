"""The content scale ladder's rungs and gates (`bench/content_scale.py`). Pure: no I/O.

Four rungs measure the content shards' search path at growing sizes: L, 10^6 documents in
local containers, and H1, H2 and H3, 10^8, 10^9 and 10^10 documents on services of their
own. `RUNGS` gives each one's size, what the build must hold before it starts, and the
gates it runs; a gate that needs more than its rung (`Gate.needs`) is held back, and named,
until the build holds it. A capability is held when its module is importable; one no build
has yet names no module and is never held.

A gate's line (`LINES`) reads the figures a rung recorded, one section of the results a
gate, and gives its verdict: `pass`, `fail` with what follows the fail, or `recorded` for
a figure the rung measures and does not judge. A figure a line needs and no section holds
fails as not measured. The lines that rest on figures measured or priced before this
harness, the lexical leg's cost fit, the statement counts per op, the vector leg's scoped
p99, the scanned bytes a chunk, the planning line, the cost model's other lines and the
reference ingest rate, come from a model file (`Model`), not from here.
"""

from __future__ import annotations

import importlib.util
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal

from bench.content_scale_fit import PlanningLine

Verdict = Literal["pass", "fail", "recorded", "held"]
Results = Mapping[str, Any]

CLASSES = ("one", "five", "org")
CACHES = ("warm", "cold_data", "cold")


@dataclass(frozen=True)
class ClassTarget:
    """A search class's targets: warm p50 and p99, and the cold p99 with nothing cached;
    None for the whole org, whose cold answer is complete or marked incomplete."""

    warm_p50_ms: float
    warm_p99_ms: float
    cold_p99_ms: float | None


TARGETS = {
    "one": ClassTarget(200.0, 600.0, 1500.0),
    "five": ClassTarget(250.0, 700.0, 2000.0),
    "org": ClassTarget(300.0, 900.0, None),
}
RECALL = 0.95  # end-to-end recall@10 against exact hybrid search over what the caller reads
SHARES = (1.0, 0.3, 0.1, 0.01, 0.001)
NARROWEST = 0.001
# The remedies for a recall miss at a share, in the order they are tried; the probes only
# where a slice of the search was read through its lists.
PROBES = "raise the share's probes in content_probe_table"
RESCORING = "raise the rescoring margin and limit"
NARROW_LAYOUT = "measure the narrow-reader layout"
# The layouts the end-to-end searches are repeated on.
LAYOUTS = (
    "parts of a 0.27 TB shard",
    "parts of a 2.7 TB shard",
    "granularity 8",
    "granularity 64",
    "heads at the old merge ceiling",
    "heads at the raised merge ceiling",
)
# Keyed reads a search: normally 200 vectors, 40 heads and 20 documents' segments; a
# refill round adds 40 heads, at most 3 rounds; an extra rescoring round adds 200 vectors.
KEYED_NORMAL = 260
KEYED_REFILL = 40
REFILL_ROUNDS = 3
KEYED_RESCORE = 200
KEYED_WORST = 2180
KEYED_CASES = ("normal", "refill", "worst")
# Each keyed round's GETs and cold p99 on a local object store with S3-like latency
# injected, measured before this harness: what each round's figures are recorded beside.
ROUND_BASELINES = {"vectors": (196, 825.0), "heads": (280, 446.0), "postings": (88, 354.0)}
# What `system.disks` names a local object store, whose cold p99s `cold` does not judge.
LOCAL_STORE = "Local"
TRANSITIONS = (
    "a topic absent at training, then added",
    "a slice growing tenfold in a day",
    "new terminology",
    "half the namespace deleted",
    "an embedding model upgrade mid-flight",
    "a namespace in several languages",
    "a new org's first hour",
)
WRITE_P99_MS = 600.0
WRITE_STEPS = ("heads read", "keys and holds", "batch log", "rows", "heads", "lease re-check")
PARTS = 11  # a partition's parts at the compaction pass's bound
DRIFT_MAX = 0.01
EXHAUSTIVE_RECALL = 0.995
LEXICAL_JUDGED = (1.0, 0.3, 0.1, 0.03)
LEXICAL_RECORDED = (0.01, 0.001)
LEXICAL_CPU_BAND = 0.5
COST_CEILING = 300_000.0  # dollars a PB-month at the reference mix
COST_COMPONENTS = (
    "candidate-scan CPU",
    "object-storage requests",
    "bytes transferred",
    "warm-set cache",
    "idle elastic replicas",
    "replica starts and recovery",
    "ingestion and merges",
    "restricted readers' extra probing",
    "hedged statements",
    "extra rescoring rounds",
)
SCANNED_BYTES_BAND = 0.10
ANSWER_WAYS = ("exhaustive path", "lists across 16 slices")
ANSWER_MARGIN = -3.0  # nDCG@10 points: the paired lower bound stays above it
ANSWER_QUERIES = 300
THREADS = (1, 2, 4)


@dataclass(frozen=True)
class Model:
    """The lines measured or priced before this harness, read from the model file: none has
    a default, so a gate whose line is missing fails rather than judge against a guess.
    `cost_lines` are the cost model's lines a PB-month beside the components the ladder
    measures (storage and the rest), in dollars; `ingest_docs_per_s` the reference mix's
    ingest rate at the rung's size, which the searches' writer must reach."""

    planning: PlanningLine | None = None
    scoped_p99_ms: float | None = None  # the vector leg's scoped p99
    lexical_cpu_ms: tuple[float, float] | None = None  # a statement's ms, and ms a range
    lexical_rows: tuple[float, float] | None = None  # R_LEX, and a granule's rows
    statements: Mapping[str, int] = field(default_factory=dict)  # each op's most
    scanned_bytes_a_chunk: float | None = None
    cost_lines: Mapping[str, float] = field(default_factory=dict)
    ingest_docs_per_s: float | None = None

    @classmethod
    def from_json(cls, d: Mapping[str, Any]) -> Model:
        p = d.get("planning")
        cpu, rows = d.get("lexical_cpu_ms"), d.get("lexical_rows")
        return cls(
            planning=PlanningLine(**p) if p else None,
            scoped_p99_ms=d.get("scoped_p99_ms"),
            lexical_cpu_ms=(float(cpu[0]), float(cpu[1])) if cpu else None,
            lexical_rows=(float(rows[0]), float(rows[1])) if rows else None,
            statements=dict(d.get("statements") or {}),
            scanned_bytes_a_chunk=d.get("scanned_bytes_a_chunk"),
            cost_lines={k: float(v) for k, v in (d.get("cost_lines") or {}).items()},
            ingest_docs_per_s=d.get("ingest_docs_per_s"),
        )


@dataclass(frozen=True)
class Check:
    name: str
    verdict: Verdict
    detail: str = ""


def _check(name: str, ok: bool, detail: str = "") -> Check:
    return Check(name, "pass" if ok else "fail", detail)


def _missing(name: str) -> Check:
    return Check(name, "fail", "not measured")


@dataclass(frozen=True)
class GateResult:
    gate: str
    verdict: Verdict
    checks: tuple[Check, ...]
    then: str = ""  # what follows the fail


def outcome(gate: str, checks: Sequence[Check], then: Sequence[str] = ()) -> GateResult:
    """A fail if any check fails, a pass if any passed, else recorded; `then` only for a
    fail."""
    verdicts = {c.verdict for c in checks}
    verdict: Verdict = (
        "fail" if "fail" in verdicts or not checks else "pass" if "pass" in verdicts else "recorded"
    )
    return GateResult(
        gate, verdict, tuple(checks), "; ".join(dict.fromkeys(then)) if verdict == "fail" else ""
    )


# --- the end-to-end searches --------------------------------------------------------------
def next_remedy(share: float, tried: Collection[str], *, probed: bool = True) -> str:
    """The next remedy for a recall miss at `share`, after those `tried`: the probes where a
    slice was read through its lists (`probed`), then the rescoring margin and limit, then,
    at the narrowest share alone, the narrow-reader layout; past them, the model is
    repriced."""
    order = [*([PROBES] if probed else []), RESCORING]
    order += [NARROW_LAYOUT] if share == NARROWEST else []
    return next((r for r in order if r not in tried), "reprice the model from the measured rows")


def _rows(results: Results, cls: str, share: float, cache: str) -> list[Mapping[str, Any]]:
    return [
        r
        for r in results.get("searches") or []
        if r.get("class") == cls and r.get("share") == share and r.get("cache") == cache
    ]


def _probed(row: Mapping[str, Any]) -> bool:
    """Whether a search read any slice through its lists."""
    return "lists" in (row.get("paths") or {}).values()


def _label(name: str, rows: Sequence[Mapping[str, Any]], i: int) -> str:
    """A check's name for row `i` of several rows of one cell, each a layout or a run."""
    if len(rows) == 1:
        return name
    return f"{name} ({rows[i].get('layout') or f'row {i + 1}'})"


def end_to_end(results: Results, model: Model) -> GateResult:
    """Recall@10 of the whole pipeline against exact hybrid search at each class and share,
    each class's warm p50 and p99 against its targets, every row of a cell judged (one a
    layout or a run), and each search's reads warm, cold-data and fully cold, its times to
    first result and first page with the early page's recall, and how often late shards
    change the top 10, recorded. The one-namespace class's slice is read through its lists,
    the layouts are each searched, and a writer ingests throughout at the reference rate."""
    checks, then = [], []
    tried: Mapping[str, Sequence[str]] = results.get("tried") or {}
    for cls in CLASSES:
        target = TARGETS[cls]
        for share in SHARES:
            name = f"{cls} at f={share:g}"
            warm = _rows(results, cls, share, "warm")
            if not warm:
                checks.append(_missing(f"recall {name}"))
                continue
            for i, row in enumerate(warm):
                recall = float(row["recall"])
                checks.append(
                    _check(_label(f"recall {name}", warm, i), recall >= RECALL, f"{recall:.4f}")
                )
                if recall < RECALL:
                    remedy = next_remedy(
                        share, tried.get(f"{cls}@{share:g}", ()), probed=_probed(row)
                    )
                    then.append(f"{name}: {remedy}")
                ok = row["p50_ms"] <= target.warm_p50_ms and row["p99_ms"] <= target.warm_p99_ms
                checks.append(
                    _check(
                        _label(f"warm latency {name}", warm, i),
                        ok,
                        f"p50 {row['p50_ms']:.0f} / p99 {row['p99_ms']:.0f} ms against "
                        f"{target.warm_p50_ms:.0f} / {target.warm_p99_ms:.0f}",
                    )
                )
                if not ok:
                    then.append("reprice the search service's replicas from the measured CPU")
            checks.extend(_recorded_search(name, results, cls, share))
    checks.append(_lists_probed(results))
    checks.extend(_layouts(results))
    checks.append(_ingesting(results, model))
    return outcome("end_to_end", checks, then)


def _lists_probed(results: Results) -> Check:
    """The one-namespace class's searches read its slice through its lists, so the IVF
    path, its probes and their share factors are what the rows measure."""
    name = "the one-namespace class probes its lists"
    rows = [r for r in results.get("searches") or [] if r.get("class") == "one"]
    if not rows:
        return _missing(name)
    whole = sum(not _probed(r) for r in rows)
    return _check(name, not whole, f"{whole} of {len(rows)} rows read every code row")


def _ingesting(results: Results, model: Model) -> Check:
    """A writer ingested through every search at the reference rate or above."""
    name = "a writer ingests throughout"
    rows = results.get("searches") or []
    found = results.get("ingest")
    if not rows or not found:
        return _missing(name)
    if model.ingest_docs_per_s is None:
        return Check(name, "fail", "the model gives no reference ingest rate")
    stopped = sum(not r.get("ingesting") for r in rows)
    rate = float(found["docs_per_s"])
    ok = not stopped and rate >= model.ingest_docs_per_s
    detail = f"{rate:.1f} documents a second against {model.ingest_docs_per_s:g}"
    if stopped:
        detail += f"; stopped before {stopped} of {len(rows)} rows ended ({found.get('error')})"
    return _check(name, ok, detail)


# Each search's reads, recorded per cache state.
_PER_SEARCH = ("read_bytes", "fetched_bytes", "cached_bytes", "cpu_s", "gets")
_STAGES = ("first_result_ms", "first_page_ms", "first_page_recall", "late_change_share")


def _recorded_search(name: str, results: Results, cls: str, share: float) -> list[Check]:
    out = []
    for cache in CACHES:
        rows = _rows(results, cls, share, cache)
        if not rows:
            out.append(_missing(f"{cache} reads {name}"))
        for i, r in enumerate(rows):
            label = _label(f"{cache} reads {name}", rows, i)
            if any(r.get(k) is None for k in _PER_SEARCH):
                out.append(_missing(label))
                continue
            detail = (
                f"{r['read_bytes']} bytes read, {r['fetched_bytes']} fetched, "
                f"{r['cached_bytes']} from the cache, {r['cpu_s']} CPU-s, {r['gets']} GETs"
            )
            out.append(Check(label, "recorded", detail))
    warm = _rows(results, cls, share, "warm")
    for i, r in enumerate(warm):
        label = _label(f"stages {name}", warm, i)
        if all(r.get(k) is not None for k in _STAGES):
            out.append(Check(label, "recorded", ", ".join(f"{k} {r[k]}" for k in _STAGES)))
        else:
            out.append(_missing(label))
    if not warm:
        out.append(_missing(f"stages {name}"))
    return out


def _layouts(results: Results) -> list[Check]:
    seen = {r.get("layout") for r in results.get("searches") or []}
    return [
        Check(f"layout: {layout}", "recorded") if layout in seen else _missing(f"layout: {layout}")
        for layout in LAYOUTS
    ]


def cold(results: Results, model: Model) -> GateResult:
    """Each class's p99 with nothing cached against its cold target; the whole org's cold
    answers are each complete or marked incomplete: none comes back short with no coverage
    note. The p99s are judged only where the shards' parts are on a remote object store
    (`object_stores`): a cold search reads a local one's files from the operating system's
    page cache, which no dropped cache empties, so there they are recorded and the gate
    fails as not measured. An S3-compatible store on the stack's own host serves from that
    page cache too, yet `system.disks` names it `S3`: its p99s are judged, and they mean a
    cold read only with S3-like latency injected in front of it."""
    stores = results.get("object_stores") or []
    remote = bool(stores) and LOCAL_STORE not in stores
    checks = []
    if not stores:
        checks.append(_missing("a remote object store"))
    elif not remote:
        checks.append(
            Check("a remote object store", "fail", "not measured: the parts are on a local one")
        )
    for cls in CLASSES:
        rows = [r for s in SHARES for r in _rows(results, cls, s, "cold")]
        if not rows:
            checks.append(_missing(f"cold {cls}"))
            continue
        target = TARGETS[cls].cold_p99_ms
        if target is None:
            short = sum(int(r.get("unmarked_short", 1)) for r in rows)
            checks.append(
                _check(f"cold {cls}", short == 0, f"{short} answers short with no coverage note")
            )
            continue
        p99 = max(float(r["p99_ms"]) for r in rows)
        detail = f"p99 {p99:.0f} ms against {target:.0f}"
        checks.append(
            _check(f"cold {cls}", p99 <= target, detail)
            if remote
            else Check(f"cold {cls}", "recorded", detail)
        )
    then = (
        "content_shard_target_bytes falls until one statement's cold p99 fits, "
        "or the cold targets are restated for approval"
        if remote
        else "run the rung on a remote object store behind a cache disk"
    )
    return outcome("cold", checks, [then])


def keyed_bound(refill_rounds: int, extra_rounds: int) -> int:
    """The keyed reads a search may take after its refill and extra rescoring rounds."""
    return KEYED_NORMAL + KEYED_REFILL * refill_rounds + KEYED_RESCORE * extra_rounds


def keyed_reads(results: Results, model: Model) -> GateResult:
    """Each search's keyed reads within their bound, the normal, refill and worst cases
    reported apart, and each round's GETs and cold and warm times recorded beside the
    rig's."""
    section = results.get("keyed_reads") or {}
    checks = []
    searches = section.get("searches") or []
    for case in KEYED_CASES:
        rows = [s for s in searches if s.get("case") == case]
        if not rows:
            checks.append(_missing(f"keyed reads, {case}"))
            continue
        worst = max(
            rows, key=lambda s: s["reads"] - keyed_bound(s["refill_rounds"], s["extra_rounds"])
        )
        bound = min(keyed_bound(worst["refill_rounds"], worst["extra_rounds"]), KEYED_WORST)
        ok = worst["reads"] <= bound and worst["refill_rounds"] <= REFILL_ROUNDS
        checks.append(
            _check(
                f"keyed reads, {case}",
                ok,
                f"{worst['reads']} reads after {worst['refill_rounds']} refill and "
                f"{worst['extra_rounds']} extra rescoring rounds, bound {bound}",
            )
        )
    for r in section.get("rounds") or []:
        base = ROUND_BASELINES.get(r["round"])
        beside = f" (rig: {base[0]} GETs, cold p99 {base[1]:.0f} ms)" if base else ""
        detail = (
            f"{r['gets']} GETs, cold {r['cold_p50_ms']:.0f} / {r['cold_p99_ms']:.0f} ms, "
            f"warm {r['warm_p50_ms']:.0f} / {r['warm_p99_ms']:.0f} ms{beside}"
        )
        checks.append(Check(f"round {r['round']}", "recorded", detail))
    return outcome(
        "keyed_reads", checks, ["the round past its bound is fixed, and the cost gate is repriced"]
    )


def transitions(results: Results, model: Model) -> GateResult:
    """Recall in each transition before retraining finishes: at the recall target before
    the recall check, or restored by it."""
    found = results.get("transitions") or {}
    checks = []
    for name in TRANSITIONS:
        r = found.get(name)
        if r is None:
            checks.append(_missing(name))
            continue
        ok = r["before"] >= RECALL or r["after"] >= RECALL
        checks.append(
            _check(name, ok, f"before the check {r['before']:.4f}, after {r['after']:.4f}")
        )
    return outcome(
        "transitions", checks, ["the recall check's trigger and the model-upgrade path change"]
    )


def write_chain(results: Results, model: Model) -> GateResult:
    """The writers' whole chain, Postgres's read and the lease re-check included, within
    the write p99, with the batch log before any shard insert."""
    section = results.get("write_chain")
    if not section:
        return outcome("write_chain", [_missing("the write chain")])
    steps = [s["step"] for s in section.get("steps") or []]
    checks = [
        _check(f"step {s}", s in steps, "" if s in steps else "not timed") for s in WRITE_STEPS
    ]
    if {"batch log", "rows", "heads"} <= set(steps):
        log = steps.index("batch log")
        checks.append(
            _check("the log first", log < steps.index("rows") and log < steps.index("heads"))
        )
    p99 = float(section["p99_ms"])
    checks.append(
        _check("chain p99", p99 <= WRITE_P99_MS, f"{p99:.0f} ms against {WRITE_P99_MS:.0f}")
    )
    return outcome(
        "write_chain", checks, ["the log stays first and the step past its share is fixed"]
    )


# --- the vector leg -----------------------------------------------------------------------
def vector_growth(results: Results, model: Model) -> GateResult:
    """The rows the IVF path scans for recall 0.95 grow no faster than the planning line
    on partitions of `PARTS` parts; recall across a namespace's shards equals a lone
    slice's within noise; recall after 30 simulated days of inserts stays within
    `DRIFT_MAX` of fresh centres. Every rung prices the model again from its rows."""
    section = results.get("vector_growth") or {}
    checks, then = [], ["reprice the model from the measured rows"]
    fit = section.get("fit")
    if not fit:
        checks.append(_missing("the scanned rows' growth"))
    elif fit.get("status") != "fit" or not fit.get("interval"):
        why = fit.get("status") if fit.get("status") != "fit" else "no interval"
        checks.append(Check("the scanned rows' growth", "fail", str(why)))
    elif not fit.get("proven"):
        checks.append(
            Check(
                "the scanned rows' growth",
                "fail",
                "the generator's points alone, and its check did not pass: not evidence",
            )
        )
    elif model.planning is None:
        checks.append(Check("the scanned rows' growth", "fail", "the model gives no planning line"))
    else:
        interval = (float(fit["interval"][0]), float(fit["interval"][1]))
        raised, rose = model.planning.against(interval)
        detail = f"b {fit['b']} ({interval[0]} to {interval[1]}) against {model.planning.slope}"
        checks.append(_check("the scanned rows' growth", not rose, detail))
        if rose:
            then.append(
                f"choose the list size and probes again, and the cutover waits; the planning "
                f"line rises to {raised.slope:.4g} and the cost gate's line to {raised.total:,.0f}"
            )
    parts = section.get("parts_per_partition")
    checks.append(
        _missing("parts a partition")
        if parts is None
        else _check("parts a partition", parts == PARTS, f"{parts} against {PARTS}")
    )
    across = section.get("across_shards")
    if across is None:
        checks.append(_missing("recall across shards"))
    else:
        lo, hi = across["interval"]
        checks.append(
            _check(
                "recall across shards",
                lo <= 0 <= hi,
                f"{across['recall']:.4f} against a lone slice's {across['lone']:.4f}",
            )
        )
    drift = section.get("drift")
    if drift is None:
        checks.append(_missing("recall after 30 days"))
    else:
        gap = drift["fresh"] - drift["after_30_days"]
        checks.append(_check("recall after 30 days", gap <= DRIFT_MAX, f"{gap:.4f} below fresh"))
        if gap > DRIFT_MAX:
            then.append("retrain centres more often than at 4x growth")
    return outcome("vector_growth", checks, then)


def exhaustive_rows(sweep: Sequence[Mapping[str, Any]], scoped_p99_ms: float) -> int | None:
    """The largest slice whose exhaustive path's p99 fits the vector leg's scoped p99 with
    recall@10 at `EXHAUSTIVE_RECALL` or above; None when none does."""
    fits = [
        int(r["rows"])
        for r in sweep
        if r["path"] == "exhaustive"
        and r["p99_ms"] <= scoped_p99_ms
        and r["recall"] >= EXHAUSTIVE_RECALL
    ]
    return max(fits, default=None)


def exhaustive(results: Results, model: Model) -> GateResult:
    """The threshold sweep: both paths on the same slices, and `content_exhaustive_rows`
    at the largest count the rule gives."""
    section = results.get("exhaustive") or {}
    sweep = section.get("sweep") or []
    if not sweep:
        return outcome("exhaustive", [_missing("the threshold sweep")])
    if model.scoped_p99_ms is None:
        return outcome(
            "exhaustive", [Check("the threshold", "fail", "the model gives no scoped p99")]
        )
    checks = [
        Check(
            f"{r['path']} at {r['rows']:,} rows",
            "recorded",
            f"{r['cpu_s']} CPU-s, p50 {r['p50_ms']} / p99 {r['p99_ms']} ms, recall {r['recall']}",
        )
        for r in sweep
    ]
    chosen = exhaustive_rows(sweep, model.scoped_p99_ms)
    setting = section.get("setting")
    if chosen is None:
        checks.append(Check("the threshold", "fail", "no exhaustive count fits"))
        return outcome("exhaustive", checks, ["the exhaustive path rescores more rounds"])
    checks.append(
        _check("the threshold", setting == chosen, f"{chosen:,} rows; in force {setting}")
    )
    return outcome("exhaustive", checks, [f"content_exhaustive_rows takes {chosen}"])


def lexical(results: Results, model: Model) -> GateResult:
    """The lexical leg's top 10 against exact BM25 over what the reader reads, its CPU a
    statement within a band of the cost fit, and its rows a term within twice R_LEX plus a
    granule a part."""
    section = results.get("lexical") or {}
    recall = {float(k): float(v) for k, v in (section.get("recall") or {}).items()}
    checks = []
    for share in LEXICAL_JUDGED:
        got = recall.get(share)
        checks.append(
            _missing(f"recall at f={share:g}")
            if got is None
            else _check(f"recall at f={share:g}", got >= RECALL, f"{got:.4f}")
        )
    for share in LEXICAL_RECORDED:
        got = recall.get(share)
        checks.append(
            _missing(f"recall at f={share:g}")
            if got is None
            else Check(f"recall at f={share:g}", "recorded", f"{got:.4f}")
        )
    checks.extend(_lexical_cost(section, model))
    return outcome(
        "lexical", checks, ["widen the cut-off's margin and reprice the candidate statement"]
    )


def _lexical_cost(section: Mapping[str, Any], model: Model) -> list[Check]:
    if model.lexical_cpu_ms is None or model.lexical_rows is None:
        return [Check("lexical cost", "fail", "the model gives no lexical cost line")]
    base, per_range = model.lexical_cpu_ms
    r_lex, granule = model.lexical_rows
    out = []
    for s in section.get("cpu") or []:
        line = base + per_range * s["ranges"]
        ok = abs(s["cpu_ms"] - line) <= LEXICAL_CPU_BAND * line
        out.append(
            _check(f"CPU at {s['ranges']} ranges", ok, f"{s['cpu_ms']:.1f} ms against {line:.1f}")
        )
    for s in section.get("rows_a_term") or []:
        bound = 2 * r_lex + granule * s["parts"]
        out.append(
            _check(
                f"rows a term at {s['parts']} parts",
                s["rows"] <= bound,
                f"{s['rows']} against {bound:.0f}",
            )
        )
    return out or [_missing("lexical cost")]


# --- the rest of rung L -------------------------------------------------------------------
def cost(results: Results, model: Model) -> GateResult:
    """A PB-month at the reference mix, priced from each named component at the measured
    rate with the cost model's other lines, at or below the ceiling; the scanned bytes a
    chunk within a band of the model's."""
    section = results.get("cost") or {}
    components: Mapping[str, float] = section.get("components") or {}
    checks = [
        Check(f"component: {c}", "recorded", f"{components[c]:,.0f}")
        if c in components
        else _missing(f"component: {c}")
        for c in COST_COMPONENTS
    ]
    checks += [
        Check(f"model line: {k}", "recorded", f"{v:,.0f}") for k, v in model.cost_lines.items()
    ]
    total = sum(float(v) for v in components.values()) + sum(model.cost_lines.values())
    if not model.cost_lines:
        checks.append(Check("a PB-month", "fail", "the model gives no other cost lines"))
    else:
        checks.append(
            _check("a PB-month", total <= COST_CEILING, f"{total:,.0f} against {COST_CEILING:,.0f}")
        )
    measured = section.get("scanned_bytes_a_chunk")
    if measured is None or model.scanned_bytes_a_chunk is None:
        checks.append(_missing("scanned bytes a chunk"))
    else:
        line = model.scanned_bytes_a_chunk
        ok = abs(measured - line) <= SCANNED_BYTES_BAND * line
        checks.append(_check("scanned bytes a chunk", ok, f"{measured} against {line}"))
    return outcome(
        "cost",
        checks,
        ["reprice the model; the cutover waits until the repriced total is approved"],
    )


def latency(results: Results, model: Model) -> GateResult:
    """At L, recorded: the candidate statements at 1, 2 and 4 threads with the concurrent
    read threshold lowered, the keyed reads with the keyed-read settings, and the code
    scan with and without them."""
    section = results.get("latency") or {}
    threads = {int(k): v for k, v in (section.get("threads") or {}).items()}
    checks = [
        Check(f"{t} threads", "recorded", f"{threads[t]} ms")
        if t in threads
        else _missing(f"{t} threads")
        for t in THREADS
    ]
    if 1 in threads and 4 in threads and threads[4]:
        checks.append(Check("speed-up at 4 threads", "recorded", f"{threads[1] / threads[4]:.2f}x"))
    for key in ("keyed_reads_ms", "code_scan_with_ms", "code_scan_without_ms"):
        got = section.get(key)
        checks.append(_missing(key) if got is None else Check(key, "recorded", f"{got} ms"))
    return outcome("latency", checks)


def answers(results: Results, model: Model) -> GateResult:
    """The whole pipeline answers as well as today's search, each way on each set: the
    paired nDCG@10 lower bound above the margin with enough queries."""
    section = results.get("answers") or {}
    checks = []
    for way in ANSWER_WAYS:
        sets = section.get(way)
        if not sets:
            checks.append(_missing(way))
            continue
        for name, r in sorted(sets.items()):
            enough = r["queries"] >= ANSWER_QUERIES
            ok = enough and r["lower"] > ANSWER_MARGIN
            why = f"lower bound {r['lower']:+.2f} points over {r['queries']} queries"
            checks.append(_check(f"{way}: {name}", ok, why if enough else f"unresolved: {why}"))
    return outcome(
        "answers",
        checks,
        ["the cutover does not merge; swap stages back to find the one that fails"],
    )


def embedder(results: Results, model: Model) -> GateResult:
    """At L, the content embedder's answers are correct on a CPU (`bench/embedder_cost.py`
    with `--gpus 0`)."""
    found = results.get("embedder")
    if found is None:
        return outcome("embedder", [_missing("embedder correctness")])
    return outcome("embedder", [_check("embedder correctness", bool(found.get("correct")))])


def statements(results: Results, model: Model) -> GateResult:
    """Statements per op at or below the model's table."""
    found: Mapping[str, int] = results.get("statements") or {}
    if not model.statements:
        return outcome("statements", [Check("statements", "fail", "the model gives no table")])
    checks = [
        _missing(op)
        if op not in found
        else _check(op, found[op] <= most, f"{found[op]} against {most}")
        for op, most in sorted(model.statements.items())
    ]
    return outcome("statements", checks, ["fix the change that added statements"])


def clickhouse_only(results: Results, model: Model) -> GateResult:
    """ClickHouse-only statement shapes and read counts as before."""
    found = results.get("clickhouse_only")
    if found is None:
        return outcome("clickhouse_only", [_missing("ClickHouse-only shapes")])
    checks = [_check("statement shapes", found.get("shapes") == "pass")]
    checks += [
        _check(f"reads of {op}", before == after, f"{before} then {after}")
        for op, (before, after) in sorted((found.get("reads") or {}).items())
    ]
    return outcome("clickhouse_only", checks, ["fix the change that moved them"])


def leakage(results: Results, model: Model) -> GateResult:
    found = results.get("leakage")
    if found is None:
        return outcome("leakage", [_missing("cross-org reads")])
    n = int(found.get("cross_org_reads", -1))
    return outcome("leakage", [_check("cross-org reads", n == 0, str(n))], ["the rung fails"])


def faults(results: Results, model: Model) -> GateResult:
    """The fault gate: the invariants hold in every case; the time a restarted or added
    replica's searches take to reach the warm figures is recorded."""
    cases: Mapping[str, Mapping[str, Any]] = (results.get("faults") or {}).get("cases") or {}
    if not cases:
        return outcome("faults", [_missing("fault cases")])
    checks = [_check(name, bool(c.get("held")), "") for name, c in sorted(cases.items())]
    checks += [
        Check(f"{name}: back to warm", "recorded", f"{c['warm_s']} s")
        for name, c in sorted(cases.items())
        if c.get("warm_s") is not None
    ]
    return outcome("faults", checks, ["the rung fails"])


def erasure_lookup(results: Results, model: Model) -> GateResult:
    """Each erasure pass's delete finds its run's staged keys through the primary key,
    reading no more rows than the pass is priced at."""
    deletes = (results.get("erasure_lookup") or {}).get("deletes") or []
    if not deletes:
        return outcome("erasure_lookup", [_missing("erasure deletes")])
    checks = [
        _check(
            f"delete on {d['table']}",
            bool(d["by_primary_key"]) and d["rows_read"] <= d["rows_priced"],
            f"{d['rows_read']} rows read against {d['rows_priced']} priced",
        )
        for d in deletes
    ]
    return outcome(
        "erasure_lookup",
        checks,
        ["derive the compaction bound's cost again and revisit its approval"],
    )


Line = Callable[[Results, Model], GateResult]
LINES: dict[str, Line] = {
    "end_to_end": end_to_end,
    "cold": cold,
    "keyed_reads": keyed_reads,
    "transitions": transitions,
    "write_chain": write_chain,
    "vector_growth": vector_growth,
    "exhaustive": exhaustive,
    "lexical": lexical,
    "cost": cost,
    "latency": latency,
    "answers": answers,
    "embedder": embedder,
    "statements": statements,
    "clickhouse_only": clickhouse_only,
    "leakage": leakage,
    "faults": faults,
    "erasure_lookup": erasure_lookup,
}


# --- the rungs ----------------------------------------------------------------------------
@dataclass(frozen=True)
class Need:
    """A capability a rung or a gate needs from the build, and the module that holds it;
    None for one no build has yet."""

    label: str
    module: str | None

    def held(self) -> bool:
        if self.module is None:
            return False
        try:
            return importlib.util.find_spec(self.module) is not None
        except ModuleNotFoundError:
            return False


SHARD_SEARCH = Need("one candidate statement a shard", "server.knowledge.app.content_search")
TRAINING = Need("IVF lists trained on the shards", "server.knowledge.app.vector_training")
MASKING = Need("the masking and compaction passes", "server.erasure.app.content_masking")
BACKUPS = Need("content shards' backup and restore", None)
PERMISSION_FEEDS = Need("permission feeds with evidence", None)
ERASURE_AT_SCALE = Need("erasure at petabyte scale", None)
CUTOVER_COPY = Need("the content tier's migration copy", None)
CUTOVER = Need("the content tier serving searches", None)
MOVES = Need("dedicated shards and namespace moves", None)


@dataclass(frozen=True)
class Gate:
    name: str
    rungs: tuple[str, ...]
    needs: tuple[Need, ...] = ()
    elsewhere: str = ""  # a gate another harness reports; the rung points to it


GATES = {
    g.name: g
    for g in (
        Gate("end_to_end", ("L",)),
        Gate("cold", ("L",)),
        Gate("keyed_reads", ("L",)),
        Gate("transitions", ("L",)),
        Gate("write_chain", ("L",)),
        Gate("vector_growth", ("L", "H1", "H2")),
        Gate("exhaustive", ("L", "H1")),
        Gate("answers", ("L", "H1")),
        Gate("latency", ("L", "H1", "H2")),
        Gate("lexical", ("L", "H2")),
        Gate("embedder", ("L", "H1")),
        Gate("cost", ("L", "H2")),
        Gate("statements", ("L", "H1", "H2", "H3")),
        Gate("clickhouse_only", ("L",)),
        Gate("leakage", ("L", "H1", "H2", "H3")),
        Gate("faults", ("L", "H1", "H2", "H3")),
        Gate("erasure_lookup", ("L",), (MASKING,)),
        Gate("dimensions", ("L",), elsewhere="bench/prefix_dims.py"),
        Gate("vocabulary", ("L",), elsewhere="bench/glossary_retrieval.py"),
        Gate("filtered_rows", ("H1", "H2")),
        Gate("visibility", ("H1",)),
        Gate("permissions", ("H1",), (PERMISSION_FEEDS,)),
        Gate("erasure_passes", ("H1",), (MASKING, ERASURE_AT_SCALE)),
        Gate("migration", ("H1",), (CUTOVER_COPY,)),
        Gate("org_fanout", ("H2",)),
        Gate("restore", ("H2",)),
        Gate("backup", ("H2",)),
        Gate("moves", ("H3",)),
        Gate("org_deletion", ("H3",)),
    )
}

# The leakage suite's cases: two orgs on one pooled shard and on two dedicated shards
# everywhere; the pooled per-org restore once backups exist, from H2.
LEAKAGE_BASE = ("two orgs on one pooled shard", "two orgs on two dedicated shards")
LEAKAGE_RESTORE = "one org restored while the other writes"


@dataclass(frozen=True)
class Rung:
    name: str
    documents: int
    chunks: int
    hosted: bool
    needs: tuple[Need, ...]
    leakage: tuple[str, ...]

    @property
    def gates(self) -> tuple[str, ...]:
        return tuple(g.name for g in GATES.values() if self.name in g.rungs)


_L_NEEDS = (SHARD_SEARCH, TRAINING)
_H1_NEEDS = _L_NEEDS
RUNGS = {
    "L": Rung("L", 10**6, 8_600_000, False, _L_NEEDS, LEAKAGE_BASE),
    "H1": Rung("H1", 10**8, 860_000_000, True, _H1_NEEDS, LEAKAGE_BASE),
    "H2": Rung(
        "H2", 10**9, 8_600_000_000, True, (*_H1_NEEDS, BACKUPS), (*LEAKAGE_BASE, LEAKAGE_RESTORE)
    ),
    "H3": Rung(
        "H3", 10**10, 86_000_000_000, True, (*_H1_NEEDS, BACKUPS, CUTOVER, MOVES),
        (*LEAKAGE_BASE, LEAKAGE_RESTORE),
    ),
}  # fmt: skip


def refusal(rung: Rung) -> str | None:
    """Why `rung` cannot start on this build: the capabilities it needs and lacks."""
    lacking = [n.label for n in rung.needs if not n.held()]
    return f"rung {rung.name} needs {', '.join(lacking)}" if lacking else None


def hosted_refusal(rung: Rung, endpoints: Mapping[str, str], approved: bool) -> str | None:
    """Why a hosted rung may not start: no endpoints for its services, or no approval of its
    spend. A local rung needs neither."""
    if not rung.hosted:
        return None
    if not endpoints:
        return f"rung {rung.name} runs on services of its own: name their endpoints"
    if not approved:
        return f"rung {rung.name} spends on hosted services: it needs the spend's approval"
    return None


def plan(rung: Rung) -> tuple[list[str], list[tuple[str, str]], list[tuple[str, str]]]:
    """The gates `rung` judges on this build, the ones held back with what they wait for,
    and the ones another harness reports, with where."""
    runs, held, elsewhere = [], [], []
    for name in rung.gates:
        g = GATES[name]
        if g.elsewhere:
            elsewhere.append((name, g.elsewhere))
            continue
        lacking = [n.label for n in g.needs if not n.held()]
        if lacking:
            held.append((name, ", ".join(lacking)))
        else:
            runs.append(name)
    return runs, held, elsewhere


def judge(rung: Rung, results: Results, model: Model) -> list[GateResult]:
    """Every gate of `rung` on its recorded `results`: a line's verdict, a held-back gate
    as held, and a gate with no line here as not measured."""
    runs, held, elsewhere = plan(rung)
    out = []
    for name in runs:
        line = LINES.get(name)
        out.append(
            line(results, model)
            if line is not None
            else outcome(name, [Check(name, "fail", "this harness has no line for it yet")])
        )
    out += [
        GateResult(name, "held", (Check(name, "held", f"waits for {why}"),)) for name, why in held
    ]
    out += [
        GateResult(name, "recorded", (Check(name, "recorded", f"reported by {where}"),))
        for name, where in elsewhere
    ]
    return out


def rung_verdict(results: Sequence[GateResult]) -> Literal["pass", "fail"]:
    return "fail" if any(r.verdict == "fail" for r in results) else "pass"
