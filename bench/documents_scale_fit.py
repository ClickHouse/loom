"""The growth fits and the pass bars of the documents scale ladder
(`bench/documents_scale_ladder.py`). Pure: no I/O.

A figure is fit as a power law of the axis that drives it: documents for ingestion, Postgres
bytes and erasure, chunk rows for search, index memory and build time. The fit is a
least-squares line of log(figure) on log(N); it needs at least three points spanning at
least a decade, else the figure is reported as not fit. Each fit records its exponent `b`,
the exponent's 95% interval, the largest residual, the figure extrapolated to 10^10
documents (8×10^10 chunk rows), and the N at which the extrapolation crosses the figure's
bar, when it has one.

A rung is fit together with the earlier rungs' points (`--predictions`) where the
figure's pool (`Pool`) admits them: a size (bytes a document or a chunk row, WAL bytes,
rows read, graph bytes) pools every rung's points, since no hardware moves it; a time
(latency, CPU, build time, throughput, erasure and org deletion) pools only the points of
hosted rungs on one service size, so a shared host's times and another service's never set
its line. The earlier rungs' fits that test a later rung's points pool the same way.

`verdicts` maps a rung's rows to its pass criteria: pass, fail or recorded (a figure the
rung measures and does not judge). A figure a criterion needs and no row holds fails.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass
from typing import Any, Literal

TARGET_DOCUMENTS = 1e10
TARGET_CHUNKS = 8e10  # eight chunk rows a document
MIN_POINTS = 3
MIN_SPAN = 10.0  # the points span at least a decade
# The exponent above which a figure is flagged: a cost that should grow linearly, and a
# latency an index serves, which should barely grow.
COST_FLAG = 1.05
INDEX_FLAG = 0.3
# math.exp overflows a float past about 709: a value beyond this log is reported as None.
LOG_LIMIT = 700.0
# Student's t at 0.975 for 1 to 30 degrees of freedom; 1.96 past them.
_T975 = (
    12.706, 4.303, 3.182, 2.776, 2.571, 2.447, 2.365, 2.306, 2.262, 2.228,
    2.201, 2.179, 2.160, 2.145, 2.131, 2.120, 2.110, 2.101, 2.093, 2.086,
    2.080, 2.074, 2.069, 2.064, 2.060, 2.056, 2.052, 2.048, 2.045, 2.042,
)  # fmt: skip

Axis = Literal["documents", "chunk_rows"]
# `cost`: flagged past COST_FLAG; `index`: an index-served figure, flagged past INDEX_FLAG;
# `plain`: never flagged.
Kind = Literal["cost", "index", "plain"]
Verdict = Literal["pass", "fail", "recorded"]
# Which earlier rungs' points a figure's fit pools (see the module).
Pool = Literal["size", "time"]
POOLS: tuple[Pool, ...] = ("size", "time")


def t975(df: int) -> float:
    return _T975[df - 1] if df <= len(_T975) else 1.96


def _exp(x: float) -> float | None:
    """e**x, or None past what a float holds."""
    return math.exp(x) if x < LOG_LIMIT else None


@dataclass(frozen=True)
class Fit:
    figure: str
    axis: Axis
    points: list[tuple[float, float]]
    status: str  # "fit", or "not fit: <why>"
    b: float | None = None
    ci95: tuple[float, float] | None = None
    max_residual: float | None = None  # the largest |log residual|
    at_target: float | None = None  # None past what a float holds
    bar: float | None = None
    crosses_bar_at: float | None = None  # N; None when it never does, or past a float
    flag: str = ""
    pool: Pool = "time"

    def predicts(self, n: float, value: float) -> bool:
        """Whether a later point (n, value) lies inside the fit's 95% interval of the
        exponent, extrapolated from the fit's own centre."""
        if self.ci95 is None or self.status != "fit":
            return False
        xs = [math.log(x) for x, _ in self.points]
        ys = [math.log(y) for _, y in self.points]
        xm, ym = sum(xs) / len(xs), sum(ys) / len(ys)
        dx = math.log(n) - xm
        ends = (ym + self.ci95[0] * dx, ym + self.ci95[1] * dx)
        return min(ends) - self._spread() <= math.log(value) <= max(ends) + self._spread()

    def _spread(self) -> float:
        return self.max_residual or 0.0


def fit(
    figure: str,
    axis: Axis,
    points: Iterable[tuple[float, float]],
    *,
    kind: Kind = "plain",
    bar: float | None = None,
    pool: Pool = "time",
) -> Fit:
    """The power-law fit of `figure` over `points` (N, value); see the module."""
    pts = sorted((float(n), float(v)) for n, v in points if n > 0 and v > 0)
    if len(pts) < MIN_POINTS:
        why = f"not fit: {len(pts)} points, {MIN_POINTS} needed"
        return Fit(figure, axis, pts, why, bar=bar, pool=pool)
    if pts[-1][0] / pts[0][0] < MIN_SPAN:
        why = "not fit: the points span less than a decade"
        return Fit(figure, axis, pts, why, bar=bar, pool=pool)
    xs = [math.log(n) for n, _ in pts]
    ys = [math.log(v) for _, v in pts]
    k = len(pts)
    xm, ym = sum(xs) / k, sum(ys) / k
    sxx = sum((x - xm) ** 2 for x in xs)
    b = sum((x - xm) * (y - ym) for x, y in zip(xs, ys, strict=True)) / sxx
    a = ym - b * xm
    residuals = [y - (a + b * x) for x, y in zip(xs, ys, strict=True)]
    se = math.sqrt(sum(r * r for r in residuals) / (k - 2) / sxx)
    half = t975(k - 2) * se
    target = TARGET_DOCUMENTS if axis == "documents" else TARGET_CHUNKS
    crosses = None
    if bar is not None and b > 0:
        # A nearly flat figure crosses its bar far past any N a float holds.
        crosses = _exp((math.log(bar) - a) / b)
    flag = ""
    if kind == "cost" and b > COST_FLAG:
        flag = f"b {b:.2f} is above {COST_FLAG} for a cost that should grow linearly"
    elif kind == "index" and b > INDEX_FLAG:
        flag = f"b {b:.2f} is above {INDEX_FLAG} for a figure an index serves"
    return Fit(
        figure,
        axis,
        pts,
        "fit",
        b=round(b, 4),
        ci95=(round(b - half, 4), round(b + half, 4)),
        max_residual=round(max(abs(r) for r in residuals), 4),
        at_target=_exp(a + b * math.log(target)),
        bar=bar,
        crosses_bar_at=crosses,
        flag=flag,
        pool=pool,
    )


def as_json(fits: Sequence[Fit]) -> list[dict[str, Any]]:
    return [asdict(f) for f in fits]


def from_json(rows: Sequence[Mapping[str, Any]]) -> list[Fit]:
    """Fits as `as_json` wrote them, so a later rung tests an earlier one's."""
    out = []
    for r in rows:
        ci = r.get("ci95")
        out.append(
            Fit(
                **{
                    **r,
                    "points": [tuple(p) for p in r["points"]],
                    "ci95": tuple(ci) if ci else None,
                }
            )
        )
    return out


# --- the figures of a rung's rows ---------------------------------------------------------

METHODS = ("exact", "codes_first", "hnsw", "ivf")
INDEXED = ("hnsw", "ivf")


def leg_of(method: str) -> str:
    """The ladder leg that measures `method`: `method-codes-first` for `codes_first`."""
    return f"method-{method.replace('_', '-')}"


SEARCH_P99_BAR_MS = 250.0  # knowledge.search's p99 budget (goal 7)
SEARCH_P99_BAR_AT_TEN_MS = 750.0
DEADLINE_MS = 30_000.0  # ch_timeout_read_s
RECALL_BAR = 0.95
HEAD_BYTES_BAR = 2300.0  # knowledge-heads-no-text's bound on a slim head
INGEST_RATIO_BAR = 0.8  # within 20%
TIMEOUT = "504:BACKEND_TIMEOUT"  # a statement past its read deadline, as the server names it
HEAD_BYTES_B_BAR = 0.05
ERASURE_B_BAR = 1.1


def _rows(rows: Iterable[Mapping[str, Any]], leg: str, authority: str) -> list[Mapping[str, Any]]:
    return [r for r in rows if r.get("leg") == leg and r.get("authority") == authority]


def _rate(row: Mapping[str, Any], rate: float) -> Mapping[str, Any] | None:
    return next((x for x in row.get("rates") or [] if x.get("rate") == rate), None)


def figures(pools: Mapping[Pool, Sequence[Mapping[str, Any]]], authority: str) -> list[Fit]:
    """Every fit of one authority, each over the rows of its own pool (a rung's own fits:
    its rows for every pool): the search figures of each method on chunk rows, the stores'
    bytes, ingestion, erasure and deletion on documents."""

    def rows(leg: str, pool: Pool) -> list[Mapping[str, Any]]:
        return _rows(pools[pool], leg, authority)

    out: list[Fit] = []
    for method in METHODS:
        kind: Kind = "index" if method in INDEXED else "cost"
        p99_bar = SEARCH_P99_BAR_MS if method in INDEXED else DEADLINE_MS
        searched: tuple[tuple[str, str, float, float | None, Pool], ...] = (
            ("p50_ms", "p50_ms", 1.0, None, "time"),
            ("p99_ms", "p99_ms", 1.0, p99_bar, "time"),
            (
                "p99_ms at 10/s",
                "p99_ms",
                10.0,
                SEARCH_P99_BAR_AT_TEN_MS if kind == "index" else p99_bar,
                "time",
            ),
            ("cpu_ms per search", "cpu_ms", 1.0, None, "time"),
            ("rows read per search", "read_rows", 1.0, None, "size"),
        )
        for name, key, rate, figure_bar, pool in searched:
            pts = [
                (r["point"]["chunks"], at[key])
                for r in rows(leg_of(method), pool)
                if (at := _rate(r, rate)) is not None and at.get(key)
            ]
            out.append(
                fit(f"{method} {name}", "chunk_rows", pts, kind=kind, bar=figure_bar, pool=pool)
            )
        if method in INDEXED:
            built: tuple[tuple[str, str, Pool], ...] = (
                ("build_s", "build_s", "time"),
                ("graph bytes", "graph_bytes", "size"),
            )
            for name, key, pool in built:
                pts = [
                    (r["point"]["chunks"], r[key]) for r in rows(leg_of(method), pool) if r.get(key)
                ]
                out.append(fit(f"{method} {name}", "chunk_rows", pts, kind="cost", pool=pool))
    stored: tuple[tuple[str, str, Axis, float | None], ...] = (
        ("postgres bytes a document", "head_bytes", "documents", HEAD_BYTES_BAR),
        ("clickhouse bytes a chunk row", "clickhouse_bytes_per_chunk", "chunk_rows", None),
    )
    for name, key, axis, bytes_bar in stored:
        pts = [
            (r["point"]["docs" if axis == "documents" else "chunks"], r["at_rest"][key])
            for r in rows("postgres-bytes", "size")
            if (r.get("at_rest") or {}).get(key)
        ]
        out.append(fit(name, axis, pts, kind="plain", bar=bytes_bar, pool="size"))
    ingested: tuple[tuple[str, str, Kind, Pool], ...] = (
        ("ingest documents a second", "docs_per_s", "plain", "time"),
        ("ingest WAL bytes a document", "wal_bytes_per_doc", "plain", "size"),
        ("ingest commit p99_ms", "commit_p99_ms", "cost", "time"),
    )
    for name, key, ingest_kind, pool in ingested:
        pts = [(r["point"]["docs"], r[key]) for r in rows("ingest", pool) if r.get(key)]
        out.append(fit(name, "documents", pts, kind=ingest_kind, pool=pool))
    for leg in ("namespace-erasure", "org-deletion"):
        pts = [(r["point"]["docs"], r["seconds"]) for r in rows(leg, "time") if r.get("seconds")]
        out.append(fit(f"{leg} seconds", "documents", pts, kind="cost", pool="time"))
    return out


# --- the verdicts -------------------------------------------------------------------------


@dataclass(frozen=True)
class Check:
    criterion: str
    verdict: Verdict
    detail: str = ""


def _answered(row: Mapping[str, Any]) -> Verdict:
    """A leg row's verdict: fail for an error, recorded for a leg the stack could not run
    (with its reason), else pass. A refusal the design names (`refused`: ivf not accepted,
    an index past the memory budget) is an answer."""
    if "error" in row:
        return "fail"
    return "recorded" if "not_run" in row else "pass"


def _why(row: Mapping[str, Any]) -> str:
    return str(row.get("error") or row.get("refused") or row.get("not_run") or "")


def _residue(row: Mapping[str, Any]) -> str:
    left = {k: v for k, v in (row.get("residue") or {}).items() if v}
    if row.get("status") != "completed":
        return f"status {row.get('status')!r}"
    return f"residue {left}" if left else ""


def verdicts(
    rung: str,
    rows: Sequence[Mapping[str, Any]],
    fits: Mapping[str, Sequence[Fit]],
    *,
    legs: Sequence[str],
    hosted: bool,
    points: int,
) -> list[Check]:
    """The rung's criteria over its rows and each authority's fits, which hold the earlier
    rungs' points too where they were given. `legs`: the legs the rung runs, each of which
    every point and authority must answer; `hosted`: the rung is judged against the search
    and ingest bars, which a shared host only records; `points`: the rung's own points."""
    out: list[Check] = []
    authorities = sorted({str(r["authority"]) for r in rows})
    for authority in authorities:
        mine = [r for r in rows if r["authority"] == authority]
        for leg in legs:
            got = [r for r in mine if r["leg"] == leg]
            if not got:
                out.append(Check(f"{authority} {leg} answers", "fail", "no row"))
                continue
            found = {r["point"]["namespace"]: _answered(r) for r in got}
            verdict: Verdict = "pass"
            if "fail" in found.values():
                verdict = "fail"
            elif "recorded" in found.values():
                verdict = "recorded"
            notes = [
                f"{r['point']['namespace']}: {_why(r)}"
                for r in got
                if _answered(r) != "pass" or "refused" in r
            ]
            out.append(Check(f"{authority} {leg} answers", verdict, "; ".join(notes)))
        for leg in ("namespace-erasure", "org-deletion"):
            for r in (r for r in mine if r["leg"] == leg and not r.get("not_run")):
                why = _residue(r)
                out.append(
                    Check(
                        f"{authority} {leg} {r['point']['namespace']} zero residue",
                        "fail" if why else "pass",
                        why,
                    )
                )
        if authority == "postgres":
            out += _head_bytes(mine)
        if points >= MIN_POINTS:
            produced = any(f.status == "fit" for f in fits.get(authority, []))
            out.append(Check(f"{authority} fits produced", "pass" if produced else "fail"))
        if not hosted:
            out.append(Check(f"{authority} latencies", "recorded", "the host is shared"))
            continue
        out += _goal_7(mine, authority)
        out += _ingest(rows, mine, authority, points)
        if rung in ("H2", "H3"):
            out += _exponent_bars(fits.get(authority, []), mine, authority)
    return out


def _head_bytes(rows: Sequence[Mapping[str, Any]]) -> list[Check]:
    got = [r for r in rows if r["leg"] == "postgres-bytes"]
    if not got:
        return [Check("postgres head bytes", "fail", "no postgres-bytes row")]
    out = []
    for r in got:
        for when in ("at_rest", "after_ingest"):
            size = (r.get(when) or {}).get("head_bytes")
            if size is None:
                out.append(
                    Check(
                        f"postgres head bytes {when} {r['point']['namespace']}",
                        "fail",
                        "not measured",
                    )
                )
                continue
            ok = size <= HEAD_BYTES_BAR
            out.append(
                Check(
                    f"postgres head bytes {when} {r['point']['namespace']}",
                    "pass" if ok else "fail",
                    f"{size:,.0f} B a head against {HEAD_BYTES_BAR:,.0f}",
                )
            )
    return out


def _goal_7(rows: Sequence[Mapping[str, Any]], authority: str) -> list[Check]:
    out = []
    for method in METHODS:
        for r in (r for r in rows if r["leg"] == leg_of(method)):
            name = f"{authority} {method} {r['point']['namespace']}"
            if "error" in r:
                out.append(Check(name, "fail", str(r["error"])))
                continue
            if "refused" in r:
                out.append(Check(name, "recorded", f"refused: {r['refused']}"))
                continue
            one, ten = _rate(r, 1.0), _rate(r, 10.0)
            if one is None or ten is None:
                out.append(Check(name, "fail", "a rate is not measured"))
                continue
            if method in INDEXED:
                misses = []
                if one["p99_ms"] > SEARCH_P99_BAR_MS:
                    misses.append(f"p99 {one['p99_ms']} ms at 1/s")
                if ten["p99_ms"] > SEARCH_P99_BAR_AT_TEN_MS:
                    misses.append(f"p99 {ten['p99_ms']} ms at 10/s")
                if one["failed"] or ten["failed"]:
                    misses.append(f"failures {one['failed'] or ten['failed']}")
                recall = r.get("recall_at_10")
                if recall is None or recall < RECALL_BAR:
                    misses.append(f"recall@10 {recall}")
                out.append(Check(name, "fail" if misses else "pass", "; ".join(misses)))
            else:
                # Exact and codes-first pass by answering within the deadline or by naming
                # the timeout: the server's own, not a client's or the embedder's.
                other = {
                    code: n
                    for at in (one, ten)
                    for code, n in (at.get("failed") or {}).items()
                    if code != TIMEOUT
                }
                out.append(
                    Check(name, "fail" if other else "pass", f"failures {other}" if other else "")
                )
    return out


def _ingest(
    rows: Sequence[Mapping[str, Any]],
    mine: Sequence[Mapping[str, Any]],
    authority: str,
    points: int,
) -> list[Check]:
    out = []
    ingest = sorted((r for r in mine if r["leg"] == "ingest"), key=lambda r: r["point"]["docs"])
    got = [r for r in ingest if r.get("docs_per_s")]
    name = f"{authority} ingest at the largest base"
    if points < 2:
        out.append(Check(name, "recorded", "the rung has one base"))
    elif not ingest:
        out.append(Check(name, "fail", "no ingest row"))
    elif not ingest[-1].get("docs_per_s"):
        largest = ingest[-1]
        why = _why(largest) or f"failed calls {largest.get('failed')}"
        out.append(Check(name, "fail", f"{largest['point']['namespace']} has no rate: {why}"))
    else:
        # The bar spans one decade: the largest base against the smallest within a decade
        # below it (H2's 10^8 against its 10^7, not its 10^6).
        largest = ingest[-1]
        below = [r for r in got[:-1] if 10 * r["point"]["docs"] >= largest["point"]["docs"]]
        if not below:
            out.append(Check(name, "fail", "no ingest row within a decade below the largest base"))
        else:
            ratio = largest["docs_per_s"] / below[0]["docs_per_s"]
            out.append(
                Check(
                    name,
                    "pass" if ratio >= INGEST_RATIO_BAR else "fail",
                    f"{ratio:.2f} of the {below[0]['point']['docs']:,}-document base's rate",
                )
            )
    if authority == "postgres":
        ch = {
            r["point"]["docs"]: r
            for r in rows
            if r["leg"] == "ingest" and r["authority"] == "clickhouse"
        }
        for r in got:
            base = ch.get(r["point"]["docs"])
            if base is None or not base.get("docs_per_s"):
                out.append(
                    Check(
                        f"postgres ingest {r['point']['namespace']} against clickhouse-only",
                        "recorded",
                        "no ClickHouse-only row",
                    )
                )
                continue
            ratio = r["docs_per_s"] / base["docs_per_s"]
            out.append(
                Check(
                    f"postgres ingest {r['point']['namespace']} against clickhouse-only",
                    "pass" if ratio >= INGEST_RATIO_BAR else "fail",
                    f"{ratio:.2f} of ClickHouse-only's documents a second",
                )
            )
    return out


# The exponent bars of H2 and H3: a figure, the leg that measures it, and its bar. The org
# deletion is measured once a rung, each rung on a service size of its own, so its exponent
# is recorded (None): a line across service sizes measures the services as much as the
# growth.
EXPONENT_BARS: tuple[tuple[str, str, float | None], ...] = (
    ("postgres bytes a document", "postgres-bytes", HEAD_BYTES_B_BAR),
    ("namespace-erasure seconds", "namespace-erasure", ERASURE_B_BAR),
    ("org-deletion seconds", "org-deletion", None),
)


def _has_point(row: Mapping[str, Any]) -> bool:
    """Whether a row of an exponent bar's leg holds the point `figures` fits: its seconds,
    or its head bytes at rest."""
    return bool(row.get("seconds") or (row.get("at_rest") or {}).get("head_bytes"))


def _exponent_bars(
    fits: Sequence[Fit], rows: Sequence[Mapping[str, Any]], authority: str
) -> list[Check]:
    """The exponent bars, over the points of this rung (`rows`) and the earlier rungs its
    pool takes. A figure with fewer than three of them is recorded; a leg the rung ran whose
    rows kept none of its points fails, since its bar would be judged on the earlier rungs'
    points alone, or not at all."""
    out = []
    pooled = {f.figure: f for f in fits}
    for figure, leg, bar in EXPONENT_BARS:
        if authority != "postgres" and figure.startswith("postgres"):
            continue
        name = f"{authority} {figure} exponent"
        f = pooled.get(figure)
        of_leg = [r for r in rows if r["leg"] == leg]
        ran = any("not_run" not in r for r in of_leg)
        if f is None:
            out.append(Check(name, "fail", "no figure"))
        elif ran and not any(_has_point(r) for r in of_leg):
            out.append(Check(name, "fail", f"the rung ran {leg} and kept none of its points"))
        elif bar is None:
            out.append(
                Check(name, "recorded", "one point a rung, each on its own service size: not fit")
            )
        elif f.b is not None:
            out.append(Check(name, "pass" if f.b <= bar else "fail", f"b {f.b} against {bar}"))
        elif len(f.points) < MIN_POINTS:
            out.append(Check(name, "recorded", f.status))
        else:
            out.append(Check(name, "fail", f.status))
    return out


def predictions(earlier: Sequence[Fit], later: Sequence[Fit]) -> list[Check]:
    """Each later point of a figure an earlier rung fit, inside its interval or a finding: a
    point outside it is never a pass."""
    out = []
    by_name = {f.figure: f for f in earlier if f.status == "fit"}
    for f in later:
        before = by_name.get(f.figure)
        if before is None:
            continue
        for n, v in f.points:
            inside = before.predicts(n, v)
            out.append(
                Check(
                    f"{f.figure} at {n:,.0f}",
                    "pass" if inside else "fail",
                    "" if inside else f"{v:,.4g} is outside the earlier fit's interval (finding)",
                )
            )
    return out
