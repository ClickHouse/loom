"""The read-surface run folder: one record shape per file, written by the run and read by
the reports and proofs computed from a finished run.

`bench/read_surface.py run` writes the files `RUN_FILES` names; a report regenerates
from them alone. Every loader raises ValueError naming the file, the line and the key it
could not read, so nothing computes from a half-read record. Timestamps are ISO-8601 UTC
with `Z`. The module does no I/O beyond the files it is given.
"""

from __future__ import annotations

import dataclasses
import functools
import hashlib
import json
import types
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any, Final, Literal, Union, get_args, get_origin, get_type_hints

from bench.agent_loop import RequestHead, RequestUsage

RUN_FILES: Final = {
    "plan": "plan.json",  # the run's plan, copied into the folder
    "trials": "trials.jsonl",  # one TrialRecord per trial that ran
    "transcripts": "transcripts",  # <prompt_id>.json per trial: the system and messages sent
    "ledger": "ledger.jsonl",  # one LedgerRow per ledger row the run's prompt ids hold
    "proofs": "proofs.json",  # one Proof per (cohort, arm)
    "rows": "rows.jsonl",  # one Row per trial of every arm but aa
    "aa_rows": "aa_rows.jsonl",  # the A/A arm's Rows: the noise band
    "calibration": "calibration.json",  # the label judge's TPR and FPR on known answers
    "spend": "spend.jsonl",  # the spend ledger's journal
}
Basis = Literal["measured", "estimated", "modelled"]


@dataclasses.dataclass(frozen=True, slots=True)
class A5Record:
    """A cohort's client techniques as the plan records them; None is a technique the
    cohort's client cannot run, with its reason in `omitted`."""

    main_tools: tuple[str, ...] | None  # the tools offered before a tool search
    deferred: tuple[str, ...]  # the per-system tools a tool search loads
    instruction_sha256: str | None  # the parallel-call instruction
    reduce_tool_type: str | None  # the code-execution tool type of the reduce path
    omitted: Mapping[str, str]  # technique -> the reason it is omitted


@dataclasses.dataclass(frozen=True, slots=True)
class CohortPlan:
    cohort: str
    unit: str
    guarded: bool
    can_split_traffic: bool
    units: int  # the plan's items of the cohort
    listing: str
    listing_sha256: str  # the listing the cohort mounts at cutover
    a5: A5Record
    corpus_namespace: str  # where arm B's Loom calls read, and its ledger rows land
    tool_prefix: str  # how the cohort's client names Loom's tools to the model
    per_system: Mapping[str, Mapping[str, str]]  # tool name -> {system, kind}
    b_tools: tuple[str, ...]  # arm B's tools: the listing (prefixed), then the residual tools
    b_offered: tuple[str, ...]  # those offered before a tool search
    b_tools_sha256: str
    systems: Mapping[str, str]  # arm -> sha256 of its system prompt (aa sends b's)


@dataclasses.dataclass(frozen=True, slots=True)
class Plan:
    plan_sha256: str
    model: str
    prompt_sha256: str
    margin_pp: float
    trials: int
    hold_out: float
    arms: tuple[str, ...]
    arm_tags: Mapping[str, tuple[str, ...]]
    cohorts: tuple[CohortPlan, ...]
    judge_model: str
    judge_fingerprint: str  # "" until the plan records one
    judge_youden_j: float | None
    time_sd_log_ratio: float | None

    def cohort(self, name: str) -> CohortPlan:
        return next(c for c in self.cohorts if c.cohort == name)


@dataclasses.dataclass(frozen=True, slots=True)
class CallTrace:
    """One call of a trial as the runner saw it, without its result text."""

    prompt_id: str
    tool_call_id: str  # the tool_use id, suffixed for a call the runner made for it
    tool: str
    op: str  # "" for a per-system or tool-search call
    caller: str  # the tool_use's caller (direct, or a code-execution type), or "runner"
    turn: int
    ended_ms: int
    latency_ms: int
    is_error: bool
    forwarded: bool  # reached the bench server
    system: str = ""  # a per-system call's system and kind
    kind: str = ""
    recording_miss: bool = False
    ignored_args: tuple[str, ...] = ()  # the reply's ignored_args
    loaded: tuple[str, ...] = ()  # a tool search's: the tool names it loaded
    guard_refused: bool = False
    switch_overrode: tuple[str, ...] = ()
    expanded: tuple[Mapping[str, Any], ...] = ()


@dataclasses.dataclass(frozen=True, slots=True)
class TrialRecord:
    case_id: str
    cohort: str
    arm: str
    trial: int
    prompt_id: str
    answer_sha256: str  # the answer text stays in the transcript
    error: str
    broken: str  # "", "recording_miss: <tool>", "loom_unreachable", "judge_failure", or error
    heads: tuple[RequestHead, ...]
    calls: tuple[CallTrace, ...]
    tool_search_calls: int
    requests: tuple[RequestUsage, ...]
    model_cost_usd: float
    answer_ms: int  # the loop's wall time on the runner's monotonic clock
    listing_sha256: str  # definition_sha256 of the Loom listing offered; "" for a0 and a5
    tools_sha256: str  # definition_sha256 of every tool the arm offers or loads, unprefixed


@dataclasses.dataclass(frozen=True, slots=True)
class LedgerRow:
    ts: str
    request_id: str
    prompt_id: str
    tool_call_id: str
    operation: str
    namespace: str
    success: bool
    error_code: str
    upstream_cost_usd: float
    args: Mapping[str, str]  # the row's args map


@dataclasses.dataclass(frozen=True, slots=True)
class Proof:
    """Whether one (cohort, arm) ran with its planned treatment, from its transcripts and
    its ledger rows; no number of an arm whose proof failed is printed."""

    cohort: str
    arm: str
    proved: bool
    trials: int
    calls: int  # Loom calls checked against the ledger (0 for a0 and a5)
    failures: tuple[str, ...]  # the first 20: "<prompt_id>[/<tool_call_id>]: <reason>"
    failures_total: int
    counted_apart: Mapping[str, int]  # residual_write, residual_lookup, writes_refused, ...
    broken: Mapping[str, str]  # case_id -> reason: the gate's broken runs
    programmatic_trials: int  # trials in which code called a tool
    interpretable: bool = True
    guard_refused_share: float | None = None
    notes: tuple[str, ...] = ()
    listing_sha256: str = ""


@dataclasses.dataclass(frozen=True, slots=True)
class Row:
    """One trial's figures; rows.jsonl and aa_rows.jsonl hold one per trial that ran."""

    arm: str
    cohort: str
    case_id: str
    cluster: str
    trial: int
    status: Literal["ok", "broken"]
    broken_reason: str
    stratum: str
    hop: Literal["single", "multi", "linked_multi"]
    tokens_uncached: int
    tokens_cache_write: int
    tokens_cache_read: int
    tokens_output: int
    tokens_basis: Basis
    tokens_by_part: Mapping[str, int]  # the decomposition's components, over the requests
    definitions_count: int  # tools offered per model request, the mean rounded
    definitions_basis: Literal["exact", "estimated"]
    model_calls: int
    tool_calls: int
    tool_turns: int
    first_evidence_ms: int | None
    first_evidence_basis: Literal["citation_map", "gold", "proxy"]
    answer_ms: int
    tool_time_critical_ms: int
    upstream_calls: int
    model_cost_usd: float
    model_cost_basis: Basis
    loom_cost_usd: float  # the trial's ledger rows' upstream cost
    label: str  # CORRECT | WRONG | "" (not judged)
    gold_in_reach: bool | None
    selection_error: bool | None
    guard_refused: bool
    listing_sha256: str


# ---------------------------------------------------------------- readers and writers


def load_plan(path: Path) -> Plan:
    """The run's plan (`bench/read_surface.py plan`'s JSON) as the proofs and reports
    read it."""
    raw = _read_json(path)
    at = _Keys(path.name)
    gate, judge = at.obj(raw, "gate"), at.obj(raw, "judge")
    return Plan(
        plan_sha256=hashlib.sha256(_canonical(raw).encode()).hexdigest(),
        model=at.get(raw, "model"),
        prompt_sha256=at.get(raw, "system_prompt_sha256"),
        margin_pp=at.get(gate, "margin_pp", "gate"),
        trials=at.get(raw, "trials"),
        hold_out=at.get(raw, "hold_out_share"),
        arms=tuple(at.get(raw, "arms")),
        arm_tags={k: tuple(v) for k, v in at.get(raw, "arm_tags").items()},
        cohorts=tuple(
            _cohort_plan(name, entry, at) for name, entry in at.obj(raw, "cohorts").items()
        ),
        judge_model=at.get(judge, "model", "judge"),
        judge_fingerprint=str(judge.get("fingerprint") or ""),
        judge_youden_j=gate.get("judge_j"),
        time_sd_log_ratio=gate.get("time_sd_log_ratio"),
    )


def _cohort_plan(name: str, entry: Mapping[str, Any], at: _Keys) -> CohortPlan:
    where = f"cohorts.{name}"
    a5 = at.obj(entry, "a5", where)
    techniques = {key: a5.get(key) or {} for key in ("tool_search", "instruction", "reduce")}
    search = techniques["tool_search"]
    return CohortPlan(
        cohort=name,
        unit=at.get(entry, "unit", where),
        guarded=at.get(entry, "guarded", where),
        can_split_traffic=at.get(entry, "can_split_traffic", where),
        units=at.get(entry, "units", where),
        listing=at.get(entry, "listing", where),
        listing_sha256=at.get(entry, "cutover_listing_sha256", where),
        a5=A5Record(
            main_tools=tuple(search["main_tools"]) if "main_tools" in search else None,
            deferred=tuple(search.get("deferred") or ()),
            instruction_sha256=techniques["instruction"].get("sha256"),
            reduce_tool_type=techniques["reduce"].get("tool_type"),
            omitted={k: str(t["omitted"]) for k, t in techniques.items() if "omitted" in t},
        ),
        corpus_namespace=at.get(entry, "corpus_namespace", where),
        tool_prefix=at.get(at.obj(entry, "client", where), "tool_prefix", f"{where}.client"),
        per_system=at.get(entry, "per_system_tools", where),
        b_tools=tuple(at.get(entry, "b_tools", where)),
        b_offered=tuple(at.get(entry, "b_offered", where)),
        b_tools_sha256=at.get(entry, "b_tools_sha256", where),
        systems=at.get(entry, "arm_system_sha256", where),
    )


def read_jsonl[T](path: Path, cls: type[T]) -> list[T]:
    """One `cls` per non-empty line."""
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError as e:
        raise ValueError(f"{path.name}: {e.strerror or e}") from e
    records = []
    for n, line in enumerate(lines, 1):
        if not line.strip():
            continue
        where = f"{path.name}: line {n}"
        try:
            value = json.loads(line)
        except ValueError as e:
            raise ValueError(f"{where}: not JSON") from e
        records.append(_decode(cls, value, where))
    return records


def write_jsonl(path: Path, records: Iterable[Any]) -> None:
    """Dataclasses as sorted-key JSON, one a line."""
    path.write_text(
        "".join(_canonical(dataclasses.asdict(r)) + "\n" for r in records), encoding="utf-8"
    )


def load_proofs(path: Path) -> dict[tuple[str, str], Proof]:
    """(cohort, arm) -> Proof."""
    raw = _read_json(path)
    if not isinstance(raw, list):
        raise ValueError(f"{path.name}: not a list of proofs")
    proofs = [_decode(Proof, value, f"{path.name}: proof {i}") for i, value in enumerate(raw)]
    return {(p.cohort, p.arm): p for p in proofs}


def write_proofs(path: Path, proofs: Iterable[Proof]) -> None:
    path.write_text(
        json.dumps([dataclasses.asdict(p) for p in proofs], sort_keys=True, indent=2) + "\n",
        encoding="utf-8",
    )


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except OSError as e:
        raise ValueError(f"{path.name}: {e.strerror or e}") from e
    except ValueError as e:
        raise ValueError(f"{path.name}: not JSON") from e


@dataclasses.dataclass(frozen=True)
class _Keys:
    """Reads keys of one JSON document, naming the file and the key path it lacks."""

    file: str

    def get(self, obj: Mapping[str, Any], key: str, where: str = "") -> Any:
        if key not in obj:
            raise ValueError(f"{self.file}: no {f'{where}.' if where else ''}{key}")
        return obj[key]

    def obj(self, obj: Mapping[str, Any], key: str, where: str = "") -> Mapping[str, Any]:
        value = self.get(obj, key, where)
        if not isinstance(value, dict):
            raise ValueError(f"{self.file}: {f'{where}.' if where else ''}{key} is not an object")
        return value


@functools.cache
def _hints(cls: type) -> dict[str, Any]:
    return get_type_hints(cls)


def _decode(tp: Any, value: Any, where: str) -> Any:
    """`value` read as type `tp`: a dataclass from an object, whose every field without a
    default must be present; a tuple from a list; a mapping from an object."""
    if isinstance(tp, type) and dataclasses.is_dataclass(tp):
        if not isinstance(value, dict):
            raise ValueError(f"{where}: not an object")
        hints = _hints(tp)
        kwargs = {}
        for f in dataclasses.fields(tp):
            if f.name in value:
                kwargs[f.name] = _decode(hints[f.name], value[f.name], f"{where}: {f.name}")
            elif f.default is dataclasses.MISSING and f.default_factory is dataclasses.MISSING:
                raise ValueError(f"{where}: no {f.name}")
        return tp(**kwargs)
    origin = get_origin(tp)
    if origin in (Union, types.UnionType):
        if value is None:
            return None
        (inner,) = [a for a in get_args(tp) if a is not type(None)]
        return _decode(inner, value, where)
    if origin is tuple:
        if not isinstance(value, list):
            raise ValueError(f"{where}: not a list")
        return tuple(_decode(get_args(tp)[0], v, where) for v in value)
    if origin is Mapping or origin is dict:
        if not isinstance(value, dict):
            raise ValueError(f"{where}: not an object")
        return {str(k): _decode(get_args(tp)[1], v, where) for k, v in value.items()}
    return value
