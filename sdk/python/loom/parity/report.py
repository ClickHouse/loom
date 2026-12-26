"""The parity replay's gates, verdict and report: one dict, written as JSON and Markdown.

The report holds addresses, baseline ids, counts and request ids. Only `--show-queries`
adds text: the query text, and each check's links by relation, facet values and the
named-read rows one side alone holds, as the answers hold them, so they may name people or
quote a document. The persons signal writes counts alone, either way. An interrupted run's
report is marked incomplete and judges nothing, since a partial sample is not the sample
asked for. The checks' signals are reported and never judged: the verdict reads the gates
alone. A run with a judged phase after the replay (`replay.Replayed`) carries its block as
`judged`, rendered by `_judged`; a run without one has no such key.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final, Literal

from loom._files import write_atomic
from loom.parity import signals
from loom.parity.identifiers import identifier_verdict
from loom.parity.measures import rounded
from loom.parity.thresholds import (
    DECOYS_MAX,
    IDENTIFIER_RECALL_MIN,
    LITERAL_CLASSES,
    LITERAL_OVERLAP_MIN,
    NOT_COMPARABLE_MAX,
    NOT_FOUND_MAX,
    REACH_LOSS_MAX,
    UNMAPPED_MAX,
)

if TYPE_CHECKING:
    from loom.parity.replay import ReplayResult

FORMAT: Final = "loom-parity-report/1"
JSON_NAME: Final = "parity-report.json"
MARKDOWN_NAME: Final = "parity-report.md"
_MEASURES: Final = ("recall", "overlap", "rbo")
# The counts every signal's summary holds; its other fields are its headline.
_COUNTS: Final = ("checks", "compared", "incomplete", "errors")

Verdict = Literal["pass", "fail", "incomplete"]


@dataclass(frozen=True, slots=True)
class Gate:
    gate: str
    cell: str
    value: float
    threshold: float
    verdict: Literal["pass", "fail"]


def _at_most(gate: str, value: int, threshold: int) -> Gate:
    return Gate(gate, "all", value, threshold, "pass" if value <= threshold else "fail")


def gates(result: ReplayResult) -> list[Gate]:
    """Every gate the run is judged on, sorted by (gate, cell); none for an interrupted run.
    The identifier_recall and decoys rows come from `identifier_verdict`."""
    if not result.complete:
        return []
    ident = identifier_verdict(result.identifier_cases, gate_decoys=result.options.identifier_gate)
    rows = [
        Gate(
            "identifier_recall",
            c.cell,
            round(c.recall or 0.0, 4),
            IDENTIFIER_RECALL_MIN,
            "pass" if c.verdict == "pass" else "fail",
        )
        for c in ident.cells
        if c.verdict != "not_applicable"
    ]
    for (principal, cls), cell in result.phase2.items():
        overlap = cell["overlap"]
        if cls in LITERAL_CLASSES and overlap is not None:
            verdict: Literal["pass", "fail"] = "pass" if overlap >= LITERAL_OVERLAP_MIN else "fail"
            name = f"{principal}/{cls}"
            rows.append(
                Gate("literal_overlap", name, round(overlap, 4), LITERAL_OVERLAP_MIN, verdict)
            )
    phase1, phase2 = result.phase1.values(), result.phase2.values()
    rows.append(_at_most("unmapped", sum(c["unmapped"] for c in phase1), UNMAPPED_MAX))
    not_found = sum(c["missing"].get("not_found", 0) for c in phase1)
    rows.append(_at_most("not_found", not_found, NOT_FOUND_MAX))
    if result.inputs["reach_measured"]:
        lost = sum(len(a) for a in result.reach.values())
        rows.append(_at_most("reach_loss", lost, REACH_LOSS_MAX))
    not_comparable = sum(c["not_comparable"] for c in phase2)
    rows.append(_at_most("not_comparable", not_comparable, NOT_COMPARABLE_MAX))
    if ident.decoys_gated:
        rows.append(_at_most("decoys", ident.decoys, DECOYS_MAX))
    return sorted(rows, key=lambda g: (g.gate, g.cell))


def _verdict(complete: bool, rows: Iterable[Gate]) -> Verdict:
    if not complete:
        return "incomplete"
    return "fail" if any(g.verdict == "fail" for g in rows) else "pass"


def verdict(result: ReplayResult) -> Verdict:
    """fail when any gate fails; incomplete for an interrupted run."""
    return _verdict(result.complete, gates(result))


def _identifiers(result: ReplayResult) -> dict[str, list[dict[str, Any]]]:
    """Every miss and every decoy of the identifier cases, gated or not, in cell order; with
    --show-queries each names the identifier text."""
    texts = {q["query_id"]: q["identifiers"] for q in result.queries if "identifiers" in q}
    misses: list[dict[str, Any]] = []
    decoys: list[dict[str, Any]] = []
    for cell in sorted(result.identifier_cases):
        principal = cell.split("/", 1)[0]
        for case in result.identifier_cases[cell]:
            said = texts.get(case.query_id)
            row: dict[str, Any] = {"query_id": case.query_id, "principal": principal}
            for rank, address in case.misses:
                miss = {**row, "rank": rank, "address": address}
                if said is not None:
                    miss["identifier_text"] = ", ".join(said)
                misses.append(miss)
            for rank, address, index in case.decoys:
                decoy = {**row, "rank": rank, "address": address, "identifier": index}
                if said is not None:
                    decoy["identifier_text"] = said[index]
                decoys.append(decoy)
    return {"misses": misses, "decoys": decoys}


def as_dict(result: ReplayResult) -> dict[str, Any]:
    """The report: what `to_json` writes and `to_markdown` renders."""
    rows = gates(result)
    return {
        "format": FORMAT,
        "complete": result.complete,
        "phase": result.phase,
        "finished": result.finished,
        "inputs": result.inputs,
        "principals": result.principals,
        "phase1": [
            {"principal": p, "class": c, **cell} for (p, c), cell in sorted(result.phase1.items())
        ],
        "phase2": [
            {
                "principal": p,
                "class": c,
                **{k: rounded(v) if k in _MEASURES else v for k, v in cell.items()},
            }
            for (p, c), cell in sorted(result.phase2.items())
        ],
        "identifiers": _identifiers(result),
        "reach": [
            {"principal": p, "class": c, "lost": len(lost), "addresses": sorted(set(lost))}
            for (p, c), lost in sorted(result.reach.items())
        ],
        "queries": result.queries,
        "signals": {
            "rows": [asdict(r) for r in result.signals],
            "summary": signals.summary(result.signals),
        },
        "gates": [asdict(g) for g in rows],
        "verdict": _verdict(result.complete, rows),
        **({} if result.judged is None else {"judged": result.judged}),
    }


def to_json(result: ReplayResult) -> str:
    """The report as JSON: sorted keys and no clock, so the same inputs give the same bytes."""
    return json.dumps(as_dict(result), sort_keys=True, indent=2) + "\n"


def _cell(value: object) -> str:
    if value is None:
        return "-"
    if isinstance(value, dict):
        return ", ".join(f"{k} {_cell(v)}" for k, v in sorted(value.items())) or "-"
    if isinstance(value, list):
        return ", ".join(_cell(v) for v in value) or "-"
    return str(value).replace("|", "\\|").replace("\n", " ")


def _figures_text(row: dict[str, Any]) -> str:
    """A signal row's figures in a few words: counts and ratios only, or its error."""
    if row["state"] == "error":
        return str(row["error"])
    f, signal = row["figures"], row["signal"]
    if signal == "links":
        return f"relations equal {f['relations_equal']} of {f['relations']}"
    if signal == "facets":
        return (
            f"agreement {f['agreement']}; values only in Loom {f['values_only_loom']}, "
            f"only in the baseline {f['values_only_baseline']}"
        )
    if signal == "persons":
        return (
            f"matched {f['matched']}, only in Loom {f['loom_only']}, only in the baseline "
            f"{f['baseline_only']}; precision {_cell(f['precision'])}, "
            f"recall {_cell(f['recall'])}"
        )
    if signal == "exposure":
        return f"Loom {f['loom']}, baseline {f['baseline']}, delta {f['delta']}"
    said = "equivalent" if f["equivalent"] else "not equivalent"
    return (
        f"{said}; rows in Loom {f['loom_rows']}, in the baseline {f['baseline_rows']}; only in "
        f"Loom {f['loom_only_rows']}, only in the baseline {f['baseline_only_rows']}"
    )


def _table(title: str, rows: Sequence[dict[str, Any]], columns: dict[str, str]) -> list[str]:
    if not rows:
        return [f"## {title}", "", "None.", ""]
    lines = [f"## {title}", "", "| " + " | ".join(columns.values()) + " |"]
    lines.append("|" + " --- |" * len(columns))
    lines += ["| " + " | ".join(_cell(r.get(k)) for k in columns) + " |" for r in rows]
    return [*lines, ""]


def _signals(block: dict[str, Any]) -> list[str]:
    """The report's `signals`: the checks, one row each, and each signal's summary;
    nothing for a recording without checks."""
    if not block["rows"]:
        return []
    rows = [{**r, "figures": _figures_text(r)} for r in block["rows"]]
    lines = _table(
        "Signals",
        rows,
        {
            "check_id": "Check",
            "signal": "Signal",
            "principal": "Principal",
            "op": "Op",
            "as_of": "As of",
            "state": "State",
            "figures": "Figures",
        },
    )
    totals = [
        {
            "signal": name,
            **{k: v for k, v in s.items() if k in _COUNTS},
            "headline": {k: v for k, v in s.items() if k not in _COUNTS},
        }
        for name, s in block["summary"].items()
    ]
    columns = {"signal": "Signal", **{k: k.capitalize() for k in _COUNTS}, "headline": "Headline"}
    return lines + _table("Signals summary", totals, columns)


def _judged(j: dict[str, Any], k: int) -> list[str]:
    """The judged phase's section: the judge, the pool, the graded measures per system, each
    gate's printed lines, the human audit's agreement and the order-swapped comparison."""
    model = f" ({j['judge_model']})" if j.get("judge_model") else ""
    lines = ["## Judged", "", f"Judge {j['judge']}{model}; verdict {_cell(j['verdict'])}.", ""]
    cls = {"class": "Class"}
    lines += _table(
        "Judged pool",
        j["pool"],
        {
            **cls,
            "pooled": "Pooled",
            "both": "Both",
            "baseline_only": "Baseline only",
            "loom_only": "Loom only",
            "unjudged_baseline": "Unjudged baseline",
            "unjudged_loom": "Unjudged Loom",
            "no_relevant": "No relevant",
            "broken": "Judge errors",
        },
    )
    measures = {"system": "System", "queries": "Queries", "ndcg": f"nDCG@{k}"}
    lines += _table("Judged measures", j["metrics"], {**cls, **measures, "recall": f"recall@{k}"})
    lines += ["## Judged gates", ""]
    for g in j["gates"]:
        lines += [f"{g['class']} {g['metric']}:", "", "```", *g["lines"], "```", ""]
    if not j["gates"]:
        lines += ["None.", ""]
    audit = j["audit"]
    lines += [f"Human audit: {audit['labelled']} of {audit['drawn']} drawn pairs labelled.", ""]
    lines += _table(
        "Judge agreement",
        audit["agreement"],
        {
            "scope": "Scope",
            "labelled": "Labelled",
            "exact": "Exact",
            "exact_lower": "Exact lower bound",
            "binary": "Binary",
            "binary_lower": "Binary lower bound",
            "confusion": "Judge/person grades",
        },
    )
    if j.get("pairwise") is not None:
        lines += _table(
            "Pairwise, both orders",
            j["pairwise"],
            {
                **cls,
                "compared": "Compared",
                "wins": "Loom wins",
                "ties": "Ties",
                "losses": "Loom losses",
                "order_dependent": "Order-dependent",
                "position_consistency": "Position consistency",
                "broken": "Judge errors",
                "not_compared": "Not compared",
            },
        )
    return lines


def to_markdown(result: ReplayResult) -> str:
    """The report for a person, rendered from the same dict as `to_json`. Request ids are
    in the JSON only."""
    d = as_dict(result)
    i = d["inputs"]
    k = i["k"]
    stopped = (
        ""
        if d["complete"]
        else f", interrupted in phase {d['phase']} after {d['finished']} queries"
    )
    classes = ", ".join(i["classes"])
    op = i["op"]
    # The time both phases read at.
    at = "the present time" if op == "search.query" else i["as_of"] or "each query's recorded time"
    lines = [
        f"# Parity replay: {d['verdict']}",
        "",
        f"{i['selected']} of {i['queries']} recorded queries at k = {k}{stopped}; classes "
        f"{classes}; searched through {op} at {at}; recording sha256 "
        f"{i['recording_sha256']}; map sha256 {i['map_sha256']}.",
        "",
    ]
    lines += _table("Principals", d["principals"], {"label": "Label", "token": "Token"})
    cell = {"principal": "Principal", "class": "Class"}
    lines += _table(
        "Phase 1: coverage",
        d["phase1"],
        {
            **cell,
            "hits": "Hits",
            "present": "Present",
            "missing": "Missing",
            "reasons": "Map reasons",
            "not_found_gaps": "Not found with a gap",
            "unmapped": "Unmapped",
            "deleted_upstream": "Deleted upstream",
            "map_stale": "Map stale",
        },
    )
    lines += _table(
        "Phase 2: retrieval",
        d["phase2"],
        {
            **cell,
            "queries": "Queries",
            "measured": "Measured",
            "not_comparable": "Not comparable",
            "not_readable": "Not readable",
            "recall": f"recall@{k}",
            "overlap": f"overlap@{k}",
            "rbo": "RBO",
            "unmapped_found_by_link": "Unmapped found by link",
            "gaps": "Gaps",
        },
    )
    query = {"query_id": "Query", "principal": "Principal", "rank": "Rank", "address": "Address"}
    lines += _table("Identifier misses", d["identifiers"]["misses"], query)
    lines += _table("Decoys", d["identifiers"]["decoys"], {**query, "identifier": "Identifier"})
    lines += _table("Reach", d["reach"], {**cell, "lost": "Lost", "addresses": "Addresses"})
    lines += _signals(d["signals"])
    lines += _table(
        "Gates",
        d["gates"],
        {
            "gate": "Gate",
            "cell": "Cell",
            "value": "Value",
            "threshold": "Threshold",
            "verdict": "Verdict",
        },
    )
    if "judged" in d:
        lines += _judged(d["judged"], k)
    return "\n".join(lines).rstrip("\n") + "\n"


def write(result: ReplayResult, out: Path) -> tuple[Path, Path]:
    """Write `parity-report.json` and `parity-report.md` into `out`, created if missing,
    each readable by its owner alone."""
    paths = out / JSON_NAME, out / MARKDOWN_NAME
    write_atomic(paths[0], to_json(result).encode(), mode=0o600)
    write_atomic(paths[1], to_markdown(result).encode(), mode=0o600)
    return paths
