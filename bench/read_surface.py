"""Read surface against per-system tools: the replay's pre-registered plan and its check.

The replay asks whether an agent answers as well, and for less, through Loom's read tools
as through the per-system tools it calls today. Its arms:

* `a0`: the per-system tools as deployed, served from recordings;
* `a5`: `a0` with the client's best techniques where the cohort records them: tool search
  over at most five main tools, a parallel-call instruction and a programmatic reduce path;
* `b`: the cohort's recorded Loom listing plus the per-system write and lookup tools it
  keeps, with the same techniques;
* `aa`: `b` again on a sample of the items, to measure the noise band.

`plan` pins the run before any spend: the items, their strata and the frozen hold-out,
the arms and trials, the margin (it has no default), the judge, the budget against the
high estimate, and per cohort the hash of every input the run reads. `check` composes the
plan again from its own arguments and refuses one that was edited, or that this checkout
and these inputs no longer match, before any model call; with `--base-url` it also
compares each cohort's recorded listing with the one its client fetches. A plan is
refused whole: every refusal line prints, and the exit code is 2.

Items, cohort files, listings and recordings are private inputs kept outside the
repository; `fixtures/read_surface/` holds synthetic ones. A refusal names inputs by
name, hash and count, never by their content.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import math
import os
import re
import sys
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import asdict, dataclass
from fractions import Fraction
from functools import cached_property
from pathlib import Path
from typing import Any, Final

import httpx

from bench._gate import GATE_REPEATS, judged_set_size
from bench.agent_arms import (
    EMPTY_INPUT_SCHEMA,
    McpError,
    McpSession,
    anthropic_tools,
    definition_sha256,
    listing_diff,
)
from bench.agent_loop import LoopLimits
from bench.raw_sessions import canonical_bytes, plan_sha256, seeded_order, sha256_text, write_plan
from server.core.naming import DECLARED_ID
from server.observability.cost_accumulator import is_priced, turn_cost_usd

STRATA: Final = (
    "single_fact",
    "cross_source",
    "live_investigation",
    "precedent",
    "identifier",
    "no_answer",
)
# The provider's dated code-execution tool type a reduce path names (the provider refuses
# any other); the cohort file records it, and nothing else in the code names one.
REDUCE_TOOL_TYPE: Final = re.compile(r"code_execution_[0-9]{8}")
JUDGE_HARNESS: Final = "longmemeval"  # the existing judge the label step grades with
ARMS: Final = ("a0", "a5", "b", "aa")
DEFAULT_ARMS: Final = ("a0", "a5", "b")
UNITS: Final = ("turn", "run", "question", "ask")
LISTINGS: Final = ("context", "core+context", "coding+context")
TOOL_KINDS: Final = ("read", "write", "lookup")
# The per-system kinds arm B keeps beside Loom's listing.
RESIDUAL_KINDS: Final = ("write", "lookup")
A5_MAIN_TOOLS_MAX: Final = 5
DEFAULT_HOLD_OUT: Final = 0.3
AA_SHARE: Final = 0.2  # the A/A sample: B again on this share of the items
ITEM_ID_MAX: Final = 64  # so `<run>:<item>:<arm>:<trial>` stays a declared id
PLAN_VERSION: Final = 1
# Planning bounds per request, not measurements: an agent request's prompt, a judge call's
# prompt, and the calibration probes the label step judges (known-correct and as many
# known-wrong).
PROMPT_TOKENS_HIGH: Final = 40_000
JUDGE_TOKENS_HIGH: Final = 4_000
JUDGE_OUTPUT_TOKENS: Final = 10
CALIBRATION_PROBES: Final = 100
# One text for every arm: the tool-surface description is the only prompt difference.
SYSTEM_PROMPT: Final = (
    "You answer a colleague's question from the systems your tools reach. Find the "
    "evidence with the tools before you answer, and read the sources the answer rests on. "
    "Answer in a few sentences and name the sources you used. If the tools do not hold "
    "the answer, say that you do not know."
)


class PlanInputError(ValueError):
    """An input file the plan cannot read; the message names the file, the item or
    cohort, and the field."""


@dataclass(frozen=True, slots=True)
class Item:
    id: str  # a declared id of at most ITEM_ID_MAX characters
    cohort: str
    stratum: str  # one of STRATA
    question: str
    cluster: str = ""  # the bootstrap cluster (conversation or source item); "" reads as the id
    hops: int = 1  # links the question walks
    # The gold record: {answer?, nuggets?, evidence[], no_answer, provenance?, by?}, with
    # evidence[] = {namespace, source_uri, revision?, excerpt?, system?}, where `system`
    # names the system whose per-system tools reach it. None: the item is not judged.
    gold: Mapping[str, Any] | None = None


@dataclass(frozen=True, slots=True)
class SystemTool:
    system: str
    kind: str  # TOOL_KINDS: read, write, or lookup (a read before a write)
    tool: dict[str, Any]  # {name, description, input_schema}

    @property
    def name(self) -> str:
        return str(self.tool["name"])


@dataclass(frozen=True)
class RecordedListing:
    """A Loom listing as a cohort's client fetched it: the server's instructions and its
    MCP descriptors in listing order, before any client prefix."""

    instructions: str
    descriptors: tuple[dict[str, Any], ...]

    @cached_property
    def sha256(self) -> str:
        return definition_sha256(self.descriptors)

    @cached_property
    def tool_hashes(self) -> dict[str, str]:
        """Tool name -> the hash of its definition: what `listing_diff` compares."""
        return {str(d["name"]): definition_sha256([d]) for d in self.descriptors}


@dataclass(frozen=True, slots=True)
class Technique:
    value: Any  # the main tool names, the instruction text or the reduce tool type
    omitted: str = ""  # the reason, when the cohort's client cannot run it


@dataclass(frozen=True, slots=True)
class Cohort:
    name: str
    unit: str  # UNITS
    guarded: bool  # an agent cohort whose read tools B replaces; False for an answer app
    can_split_traffic: bool  # a held-back arm can run after cutover
    listing: str  # LISTINGS
    endpoint_query: str  # how the cohort's client mounts Loom, such as "toolset=context"
    headers: dict[str, str]  # the client's own headers
    tool_prefix: str  # how the client names Loom's tools to the model ("" for none)
    recorded: RecordedListing  # arm B's listing, as the cohort's client fetched it
    cutover_config: str  # the consumer configuration the cutover mounts (named in refusals)
    cutover: RecordedListing
    per_system: tuple[SystemTool, ...]
    residual: tuple[str, ...]  # the per-system write and lookup tools B keeps
    corpus_namespace: str
    surface_text: str  # the per-system tool-surface description of a0 and a5
    tool_search: Technique | None  # Technique(main tool names), or omitted; None: not recorded
    instruction: Technique | None  # Technique(parallel-call instruction text), or omitted
    reduce: Technique | None  # Technique(reduce tool type), or omitted
    recordings: Path


@dataclass(frozen=True, slots=True)
class LiveListing:
    """One cohort's listing as its client fetched it from a server, or why it could not."""

    base_url: str
    endpoint_query: str
    listing: RecordedListing | None = None
    error: str = ""


# ---------------------------------------------------------------- inputs


def load_items(path: Path) -> list[Item]:
    """The items file: one JSON object a line, `{id, cohort, stratum, question, cluster?,
    hops?, gold?}`. The gold record's shape is checked, not its provenance."""
    lines = _read_text(path, "items").splitlines()
    items: list[Item] = []
    seen: set[str] = set()
    for n, line in enumerate(lines, 1):
        if not line.strip():
            continue
        try:
            raw = json.loads(line)
        except ValueError as e:
            raise PlanInputError(f"items: line {n}: not JSON") from e
        item = _item(raw, n)
        if item.id in seen:
            raise PlanInputError(f"items: {item.id}: listed twice")
        seen.add(item.id)
        items.append(item)
    return items


def _item(raw: Any, n: int) -> Item:
    if not isinstance(raw, dict):
        raise PlanInputError(f"items: line {n}: not a JSON object")
    for key in ("id", "cohort", "stratum", "question"):
        if not isinstance(raw.get(key), str) or not raw[key]:
            raise PlanInputError(f"items: line {n}: no {key}")
    item_id = raw["id"]
    if raw["stratum"] not in STRATA:
        raise PlanInputError(
            f'items: {item_id}: stratum "{raw["stratum"]}" is not one of {", ".join(STRATA)}'
        )
    hops = raw.get("hops", 1)
    if isinstance(hops, bool) or not isinstance(hops, int) or hops < 1:
        raise PlanInputError(f"items: {item_id}: hops is not a whole number of at least 1")
    gold = raw.get("gold")
    if gold is not None:
        _check_gold(item_id, gold)
    cluster = raw.get("cluster") or ""
    return Item(item_id, raw["cohort"], raw["stratum"], raw["question"], str(cluster), hops, gold)


def _check_gold(item_id: str, gold: Any) -> None:
    if not isinstance(gold, dict):
        raise PlanInputError(f"items: {item_id}: gold is not an object")
    if not (gold.get("answer") or gold.get("nuggets") or gold.get("no_answer") is True):
        raise PlanInputError(f"items: {item_id}: gold has neither answer, nuggets nor no_answer")
    evidence = gold.get("evidence")
    if not isinstance(evidence, list):
        raise PlanInputError(f"items: {item_id}: gold has no evidence list")
    for i, entry in enumerate(evidence):
        uri = entry.get("source_uri") if isinstance(entry, dict) else None
        if not isinstance(uri, str) or not uri:
            raise PlanInputError(f"items: {item_id}: gold evidence {i} has no source_uri")


def load_cohorts(path: Path) -> dict[str, Cohort]:
    """The cohort file, `{"cohorts": {"<name>": {...}}}`; the file paths inside it
    resolve relative to it."""
    raw = _read_json(path, "cohorts")
    cohorts = raw.get("cohorts") if isinstance(raw, dict) else None
    if not isinstance(cohorts, dict) or not cohorts:
        raise PlanInputError(f"cohorts: {path.name} holds no cohorts object")
    return {name: _cohort(name, spec, path.parent) for name, spec in cohorts.items()}


_KIND_WORDS: Final[Mapping[type, str]] = {
    str: "a string",
    bool: "true or false",
    dict: "an object",
    list: "a list",
}


def _field(spec: Mapping[str, Any], key: str, kind: type, where: str, default: Any = None) -> Any:
    value = spec.get(key, default)
    if value is None:
        raise PlanInputError(f"{where}: no {key}")
    if not isinstance(value, kind):
        raise PlanInputError(f"{where}: {key} is not {_KIND_WORDS[kind]}")
    return value


def _one_of(value: str, allowed: Sequence[str], what: str, where: str) -> str:
    if value not in allowed:
        raise PlanInputError(f'{where}: {what} "{value}" is not one of {", ".join(allowed)}')
    return value


def _cohort(name: str, spec: Any, base: Path) -> Cohort:
    where = f"cohorts: {name}"
    if not isinstance(spec, dict):
        raise PlanInputError(f"{where}: not an object")
    client = _field(spec, "client", dict, where)
    headers = _field(client, "headers", dict, f"{where}: client", {})
    if not all(isinstance(k, str) and isinstance(v, str) for k, v in headers.items()):
        raise PlanInputError(f"{where}: client headers are not all strings")
    per_system = _per_system(base / _field(spec, "per_system", str, where), where)
    residual = tuple(_field(spec, "residual", list, where, []))
    _check_residual(residual, per_system, where)
    recordings = base / _field(spec, "recordings", str, where)
    if not recordings.is_file():
        raise PlanInputError(f"{where}: recordings {recordings.name} is not a file")
    a5 = _field(spec, "a5", dict, where, {})
    return Cohort(
        name=name,
        unit=_one_of(_field(spec, "unit", str, where), UNITS, "unit", where),
        guarded=_field(spec, "guarded", bool, where),
        can_split_traffic=_field(spec, "can_split_traffic", bool, where),
        listing=_one_of(_field(spec, "listing", str, where), LISTINGS, "listing", where),
        endpoint_query=_field(client, "endpoint_query", str, f"{where}: client"),
        headers=dict(headers),
        tool_prefix=_field(client, "tool_prefix", str, f"{where}: client", ""),
        recorded=_listing(base / _field(spec, "recorded_listing", str, where), where),
        cutover_config=_field(spec, "cutover_config", str, where),
        cutover=_listing(base / _field(spec, "cutover_listing", str, where), where),
        per_system=per_system,
        residual=residual,
        corpus_namespace=_field(spec, "corpus_namespace", str, where),
        surface_text=_field(spec, "surface_text", str, where),
        tool_search=_technique(a5, "tool_search", "main_tools", where, _main_tools),
        instruction=_technique(
            a5, "instruction", "path", where, lambda v, at: _read_text(base / _path(v, at), at)
        ),
        reduce=_technique(a5, "reduce", "tool_type", where, _tool_type),
        recordings=recordings,
    )


def _check_residual(residual: Sequence[Any], tools: Sequence[SystemTool], where: str) -> None:
    kinds = {t.name: t.kind for t in tools}
    for name in residual:
        if not isinstance(name, str) or name not in kinds:
            raise PlanInputError(f"{where}: residual tool {name} is not a per-system tool")
        if kinds[name] not in RESIDUAL_KINDS:
            raise PlanInputError(
                f"{where}: residual tool {name} is a read tool; B keeps only write and lookup tools"
            )


def _technique(
    a5: Mapping[str, Any],
    key: str,
    value_key: str,
    where: str,
    read: Callable[[Any, str], Any],
) -> Technique | None:
    """One A5 technique: absent is None; present, it records its value or the reason
    the cohort's client cannot run it."""
    entry = a5.get(key)
    if entry is None:
        return None
    where = f"{where}: a5 {key}"
    if not isinstance(entry, dict):
        raise PlanInputError(f"{where}: not an object")
    if "omitted" in entry:
        reason = entry["omitted"]
        if not isinstance(reason, str) or not reason.strip():
            raise PlanInputError(f"{where}: omitted with no reason; give the reason")
        return Technique(None, reason.strip())
    if value_key not in entry:
        raise PlanInputError(f"{where}: records neither {value_key} nor the reason it is omitted")
    return Technique(read(entry[value_key], where))


def _main_tools(value: Any, where: str) -> tuple[str, ...]:
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise PlanInputError(f"{where}: main_tools is not a list of tool names")
    return tuple(value)


def _tool_type(value: Any, where: str) -> str:
    if not isinstance(value, str):
        raise PlanInputError(f"{where}: tool_type is not a string")
    return value


def _path(value: Any, where: str) -> str:
    if not isinstance(value, str) or not value:
        raise PlanInputError(f"{where}: path is not a file name")
    return value


def _read_json(path: Path, where: str) -> Any:
    text = _read_text(path, where)
    try:
        return json.loads(text)
    except ValueError as e:
        raise PlanInputError(f"{where}: {path.name}: not JSON") from e


def _read_text(path: Path, where: str) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except OSError as e:
        raise PlanInputError(f"{where}: {path.name}: {e.strerror or e}") from e


def _listing(path: Path, where: str) -> RecordedListing:
    """A listing file: `{instructions, tools: [MCP descriptor, ...]}`."""
    raw = _read_json(path, where)
    tools = raw.get("tools") if isinstance(raw, dict) else None
    if not isinstance(tools, list) or not all(
        isinstance(t, dict) and isinstance(t.get("name"), str) for t in tools
    ):
        raise PlanInputError(f"{where}: {path.name} is not a listing of named tools")
    names = [t["name"] for t in tools]
    if len(set(names)) != len(names):
        raise PlanInputError(f"{where}: {path.name} lists a tool name twice")
    return RecordedListing(str(raw.get("instructions") or ""), tuple(tools))


def _per_system(path: Path, where: str) -> tuple[SystemTool, ...]:
    """The per-system tools file: `{tools: [{system, kind, name, description,
    input_schema}, ...]}`."""
    raw = _read_json(path, where)
    rows = raw.get("tools") if isinstance(raw, dict) else None
    if not isinstance(rows, list):
        raise PlanInputError(f"{where}: {path.name} holds no tools list")
    tools: list[SystemTool] = []
    for i, row in enumerate(rows):
        at = f"{where}: per-system tool {i}"
        if not isinstance(row, dict):
            raise PlanInputError(f"{at}: not an object")
        tool = {
            "name": _field(row, "name", str, at),
            "description": _field(row, "description", str, at, ""),
            "input_schema": _field(row, "input_schema", dict, at, EMPTY_INPUT_SCHEMA),
        }
        kind = _one_of(_field(row, "kind", str, at), TOOL_KINDS, "kind", at)
        tools.append(SystemTool(_field(row, "system", str, at), kind, tool))
    names = [t.name for t in tools]
    if len(set(names)) != len(names):
        raise PlanInputError(f"{where}: {path.name} lists a tool name twice")
    return tuple(tools)


# ---------------------------------------------------------------- the plan


def items_sha256(items: Sequence[Item]) -> str:
    """The hash of the planned items' records, gold records included, in id order."""
    records = [asdict(it) for it in sorted(items, key=lambda it: it.id)]
    return hashlib.sha256(canonical_bytes(records)).hexdigest()


def a5_entry(c: Cohort) -> dict[str, Any]:
    """The cohort's A5 record as the plan holds it: a technique the cohort file does not
    record is left out, an omitted one keeps its reason, and the instruction is held by
    its hash and length, never its text."""
    per_system = [t.name for t in c.per_system]
    forms: dict[str, tuple[Technique | None, Callable[[Any], dict[str, Any]]]] = {
        "tool_search": (
            c.tool_search,
            lambda main: {
                "main_tools": list(main),
                "deferred": [n for n in per_system if n not in main],
            },
        ),
        "instruction": (
            c.instruction,
            lambda text: {"sha256": sha256_text(text), "chars": len(text)},
        ),
        "reduce": (c.reduce, lambda tool_type: {"tool_type": tool_type}),
    }
    return {
        key: {"omitted": t.omitted} if t.omitted else form(t.value)
        for key, (t, form) in forms.items()
        if t is not None
    }


def cohort_entry(c: Cohort) -> dict[str, Any]:
    """A cohort's plan entry: how its client mounts Loom, arm B's tools, and the hash of
    every input of the cohort the run reads."""
    by_name = {t.name: t for t in c.per_system}
    residual = [by_name[name] for name in c.residual]
    b_tools = [c.tool_prefix + str(d["name"]) for d in c.recorded.descriptors] + list(c.residual)
    # B keeps every A5 technique: behind tool search, only the listing tools the server
    # marks to load upfront are offered, and the rest are loaded on search.
    if c.tool_search is not None and not c.tool_search.omitted:
        tools = anthropic_tools(c.recorded.descriptors, c.tool_prefix)
        upfront = {t["name"] for t in tools if not t.get("defer_loading")}
    else:
        upfront = set(b_tools)
    return {
        "unit": c.unit,
        "listing": c.listing,
        "guarded": c.guarded,
        "can_split_traffic": c.can_split_traffic,
        "client": {
            "endpoint_query": c.endpoint_query,
            "headers": dict(c.headers),
            "tool_prefix": c.tool_prefix,
        },
        "recorded_listing_sha256": c.recorded.sha256,
        "recorded_listing_tools": c.recorded.tool_hashes,
        "instructions_sha256": sha256_text(c.recorded.instructions),
        "cutover_config": c.cutover_config,
        "cutover_listing_sha256": c.cutover.sha256,
        "cutover_listing_tools": c.cutover.tool_hashes,
        "per_system_sha256": hashlib.sha256(
            canonical_bytes([asdict(t) for t in c.per_system])
        ).hexdigest(),
        "per_system_tools": {t.name: {"system": t.system, "kind": t.kind} for t in c.per_system},
        "residual": {t.name: t.kind for t in residual},
        "b_tools": b_tools,
        "b_tools_sha256": definition_sha256([*c.recorded.descriptors, *(t.tool for t in residual)]),
        "b_offered": [n for n in b_tools if n in upfront],
        "b_deferred": [n for n in b_tools if n not in upfront],
        "surface_sha256": sha256_text(c.surface_text),
        "recordings_sha256": _file_sha256(c.recordings),
        "corpus_namespace": c.corpus_namespace,
        "a5": a5_entry(c),
    }


def _file_sha256(path: Path) -> str:
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def checkout_values(items: Sequence[Item], cohorts: Mapping[str, Cohort]) -> dict[str, Any]:
    """What this checkout and these input files compute for every hashed plan entry:
    the system prompt, the loop limits, the items, and per cohort the recorded, cutover
    and per-system listings, the residual set, B's tools, the surface text, the
    recordings file and the A5 record."""
    limits = LoopLimits()
    return {
        "system_prompt_sha256": sha256_text(SYSTEM_PROMPT),
        "effort": limits.effort,
        "limits": limits.budgets(),
        "items_sha256": items_sha256(items),
        "cohorts": {name: cohort_entry(c) for name, c in cohorts.items()},
    }


def _share_of(share: float, n: int) -> int:
    """ceil(share · n), exact over the decimal share: 0.3 of 10 is 3, not 4."""
    return math.ceil(Fraction(str(share)) * n)


def estimate_usd(
    model: str,
    judge_model: str,
    *,
    runs: int,
    judged_runs: int,
    judged_items: int,
    limits: LoopLimits,
) -> tuple[float, float]:
    """Low and high USD of a run: each agent trial at the planning bounds, and one judge
    call per judged trial and per calibration probe. Prices come from the one price
    table (`turn_cost_usd`)."""
    low_trial = turn_cost_usd(
        model, input_tokens=PROMPT_TOKENS_HIGH // 4, output_tokens=limits.max_tokens // 4
    )
    high_trial = limits.model_turns * turn_cost_usd(
        model, input_tokens=PROMPT_TOKENS_HIGH, output_tokens=limits.max_tokens
    )
    judge_call = turn_cost_usd(
        judge_model, input_tokens=JUDGE_TOKENS_HIGH, output_tokens=JUDGE_OUTPUT_TOKENS
    )
    judging = (judged_runs + 2 * min(CALIBRATION_PROBES, judged_items)) * judge_call
    return runs * low_trial + judging, runs * high_trial + judging


def build_plan(
    items: Sequence[Item], cohorts: Mapping[str, Cohort], args: argparse.Namespace
) -> tuple[dict[str, Any], list[str]]:
    """The plan and its refusal lines, in a fixed order; a plan with any line is not
    written."""
    plan = _compose(items, cohorts, args)
    lines = []
    if args.margin_pp is None:
        lines.append(
            "plan: no margin; pass --margin-pp with the margin the claim is tested at, in "
            "points (7, or 5 for the tighter claim); a plan has no default"
        )
    if args.budget is None:
        lines.append("plan: no budget; pass --budget with the run's spend cap in USD")
    return plan, lines + plan_lines(plan, plan["cohorts"])


def _compose(
    items: Sequence[Item], cohorts: Mapping[str, Cohort], args: argparse.Namespace
) -> dict[str, Any]:
    """The plan these inputs and `plan` arguments give, before its refusals."""
    strata = [s for s in STRATA if s in args.strata]
    arms = [a for a in ARMS if a in args.arms]
    planned = [it for it in items if it.stratum in strata and it.cohort in cohorts]
    by_id = {it.id: it for it in planned}
    ids = seeded_order(by_id, args.seed)
    by_stratum = {s: [i for i in ids if by_id[i].stratum == s] for s in strata}
    hold_out = [
        i for s in strata for i in by_stratum[s][: _share_of(args.hold_out, len(by_stratum[s]))]
    ]
    aa_items = ids[: _share_of(AA_SHARE, len(ids))] if "aa" in arms else []
    judged = {i for i in ids if by_id[i].gold is not None}
    paired = len([a for a in arms if a != "aa"])
    low, high = estimate_usd(
        args.model,
        args.judge_model,
        runs=args.trials * (paired * len(ids) + len(aa_items)),
        judged_runs=args.trials * (paired * len(judged) + len(judged.intersection(aa_items))),
        judged_items=len(judged),
        limits=LoopLimits(),
    )
    return {
        "bench": "read_surface",
        "plan_version": PLAN_VERSION,
        "model": args.model,
        "seed": args.seed,
        "items": ids,
        "strata": by_stratum,
        "hold_out_share": args.hold_out,
        "hold_out": hold_out,
        "aa_items": aa_items,
        "arms": arms,
        "trials": args.trials,
        "arm_tags": {},
        "gate": {
            "margin_pp": args.margin_pp,
            "judge_j": args.judge_j,
            "judged_set_min": _judged_set(args.judge_j, args.margin_pp)[0],
            "repeats": args.trials,
            "time_sd_log_ratio": args.time_sd,
        },
        "judge": {"harness": JUDGE_HARNESS, "model": args.judge_model},
        "budget_usd": args.budget,
        "estimate_usd": [round(low, 2), round(high, 2)],
        **checkout_values(planned, cohorts),
    }


def _judged_set(judge_j: float | None, margin_pp: float | None) -> tuple[int | None, str]:
    """The judged-set size a judge J and a margin need, or the line refusing them (a
    judge below the floor, or a J or margin out of range); (None, "") when the plan
    states no judge J or no margin."""
    if judge_j is None or margin_pp is None:
        return None, ""
    try:
        return judged_set_size(judge_j, margin_pp), ""
    except ValueError as e:
        return None, f"plan: {e}"


def plan_lines(plan: Mapping[str, Any], cutover: Mapping[str, Any]) -> list[str]:
    """The refusals of a plan's own entries, in a fixed order: priced models and a high
    estimate within the spend cap, the item ids, each cohort's arm B listing
    against the listing it mounts at cutover (`cutover`: the cohort entries these inputs
    give), its A5 record, and the judge floor."""
    gate = plan.get("gate") or {}
    lines = _budget_lines(
        plan["model"], plan["judge"]["model"], plan.get("budget_usd"), plan["estimate_usd"][-1]
    )
    ids = plan.get("items") or []
    lines += [
        f"plan: item {i}: not a declared id of at most {ITEM_ID_MAX} characters"
        for i in ids
        if len(i) > ITEM_ID_MAX or not DECLARED_ID.fullmatch(i)
    ]
    if not ids:
        lines.append("plan: no item of the planned strata names a cohort of the cohort file")
    cohorts: Mapping[str, Any] = plan.get("cohorts") or {}
    for name, entry in cohorts.items():
        if name in cutover:
            lines += cutover_lines(name, entry, cutover[name])
    for name, entry in cohorts.items():
        lines += a5_lines(name, entry.get("a5") or {}, entry.get("per_system_tools") or {})
    if floor := _judged_set(gate.get("judge_j"), gate.get("margin_pp"))[1]:
        lines.append(floor)
    return lines


def _budget_lines(model: str, judge_model: str, budget: float | None, high: float) -> list[str]:
    """Priced models, and a high estimate within the spend cap."""
    unpriced = [
        f"plan: {flag} {name} has no price in server/observability/cost_accumulator.py, so "
        "the estimate cannot bound the spend; pick a priced model"
        for flag, name in (("--model", model), ("--judge-model", judge_model))
        if not is_priced(name)
    ]
    if budget is not None and not unpriced and high > budget:
        return [
            f"plan: the high estimate ${high:,.2f} is above the budget ${budget:,.2f}; "
            "raise --budget or plan fewer items, arms or trials"
        ]
    return unpriced


def cutover_lines(name: str, planned: Mapping[str, Any], now: Mapping[str, Any]) -> list[str]:
    """Arm B's listing (`planned`) against the listing the cohort mounts at cutover
    (`now`): one line naming the cohort and both listings when they differ."""
    recorded = planned.get("recorded_listing_sha256") or ""
    cutover = now.get("cutover_listing_sha256") or ""
    if recorded == cutover:
        return []
    diff = _diff(planned.get("recorded_listing_tools"), now.get("cutover_listing_tools"))
    return [
        f"plan: cohort {name}: arm B's listing {recorded[:12]} differs from the listing the "
        f"cohort mounts at cutover ({now.get('cutover_config')}, {cutover[:12]}): {diff}"
    ]


_A5_TECHNIQUES: Final = (
    # (key, the value it records, what the refusal calls it, what to record)
    (
        "tool_search",
        "main_tools",
        "tool-search configuration",
        f"its main tools (at most {A5_MAIN_TOOLS_MAX})",
    ),
    ("instruction", "sha256", "parallel-call instruction", "the path of its text file"),
    ("reduce", "tool_type", "reduce path", "its tool type"),
)


def a5_lines(name: str, a5: Mapping[str, Any], per_system: Collection[str]) -> list[str]:
    """Refusal lines for an incomplete A5 record: each technique records its value or the
    reason it is omitted, keeps at most A5_MAIN_TOOLS_MAX per-system main tools, and a
    reduce path names a dated code-execution tool type."""
    lines = []
    for key, value_key, what, record in _A5_TECHNIQUES:
        entry = a5.get(key) or {}
        if entry.get(value_key) is None and not str(entry.get("omitted") or "").strip():
            lines.append(
                f"plan: cohort {name}: A5 records no {what}; record {record} in the cohort "
                "file, or name it omitted with a reason"
            )
    main = (a5.get("tool_search") or {}).get("main_tools") or []
    if len(main) > A5_MAIN_TOOLS_MAX:
        lines.append(
            f"plan: cohort {name}: A5 keeps {len(main)} main tools; at most {A5_MAIN_TOOLS_MAX}"
        )
    lines += [
        f"plan: cohort {name}: A5 main tool {t} is not one of the cohort's per-system tools"
        for t in main
        if t not in per_system
    ]
    tool_type = (a5.get("reduce") or {}).get("tool_type")
    if tool_type is not None and not REDUCE_TOOL_TYPE.fullmatch(str(tool_type)):
        lines.append(
            f"plan: cohort {name}: A5 reduce path names tool type {tool_type}, not a dated "
            "code-execution tool type; record the provider's type or name the reduce path "
            "omitted with a reason"
        )
    return lines


def _diff(planned: Mapping[str, str] | None, live: Mapping[str, str] | None) -> str:
    """`listing_diff` of two per-tool hash maps; equal maps under different hashes are
    the same tools in another order."""
    return listing_diff(planned or {}, live or {}) or "the same tools in another order"


# ---------------------------------------------------------------- the check

# Flags a plan holds: the value each takes from the plan. `check` refuses a given one
# whose value differs from the plan's.
READ_SURFACE_FLAGS: Final[dict[str, Callable[[Mapping[str, Any]], Any]]] = {
    "--model": lambda p: p.get("model"),
    "--arms": lambda p: p.get("arms"),
    "--strata": lambda p: sorted(p.get("strata") or {}),
    "--trials": lambda p: p.get("trials"),
    "--margin-pp": lambda p: (p.get("gate") or {}).get("margin_pp"),
    "--hold-out": lambda p: p.get("hold_out_share"),
    "--budget": lambda p: p.get("budget_usd"),
    "--seed": lambda p: p.get("seed"),
    "--judge-model": lambda p: (p.get("judge") or {}).get("model"),
}
# The other `plan` flags: the value each takes from the plan.
_PLAN_ONLY_FLAGS: Final[dict[str, Callable[[Mapping[str, Any]], Any]]] = {
    "--judge-j": lambda p: (p.get("gate") or {}).get("judge_j"),
    "--time-sd": lambda p: (p.get("gate") or {}).get("time_sd_log_ratio"),
}
# Per-tool maps a cohort entry carries beside the hash they detail: compared through
# that hash, and read for the moved tools a refusal names.
_TOOL_MAPS: Final = {
    "recorded_listing_sha256": "recorded_listing_tools",
    "cutover_listing_sha256": "cutover_listing_tools",
}
_DETAIL_ENTRIES: Final = frozenset({*_TOOL_MAPS.values(), "per_system_tools"})


def check(
    plan: Mapping[str, Any],
    given: Mapping[str, Any],
    items: Sequence[Item],
    cohorts: Mapping[str, Cohort],
    live: Mapping[str, LiveListing] | None = None,
) -> list[str]:
    """Refusal lines; [] is a plan this checkout may run. `given` holds the plan flags
    the command line set, `items` and `cohorts` the input files, and `live` each cohort's
    listing as its client fetched it. The plan is composed again from its own arguments
    over the items it lists, and every entry must come out the same; the refusals of
    `plan` then apply to the plan's own entries."""
    if plan.get("plan_version") != PLAN_VERSION:
        return [
            f"plan: the plan's version is {plan.get('plan_version')}, not {PLAN_VERSION}; "
            "write it again at this checkout"
        ]
    listed = set(plan.get("items") or [])
    rebuilt = _compose([it for it in items if it.id in listed], cohorts, _plan_arguments(plan))
    lines = []
    if (plan.get("gate") or {}).get("margin_pp") is None:
        lines.append("plan: the plan states no margin; write it again with --margin-pp")
    if plan.get("budget_usd") is None:
        lines.append("plan: the plan states no budget; write it again with --budget")
    lines += _flag_lines(plan, given)
    lines += _rebuilt_lines(plan, rebuilt)
    planned: Mapping[str, Any] = plan.get("cohorts") or {}
    for name, entry in planned.items():
        lines += _composition_lines(name, entry)
    lines += plan_lines(plan, rebuilt["cohorts"])
    if live is not None:
        lines += _live_lines(planned, live)
    return lines


def _plan_arguments(plan: Mapping[str, Any]) -> argparse.Namespace:
    """The `plan` arguments a plan was written with, read back from it."""
    flags = {**READ_SURFACE_FLAGS, **_PLAN_ONLY_FLAGS}
    return argparse.Namespace(**{_dest(flag): read(plan) for flag, read in flags.items()})


def _dest(flag: str) -> str:
    """The argument a flag sets: `--judge-model` sets `judge_model`."""
    return flag.removeprefix("--").replace("-", "_")


def _flag_lines(plan: Mapping[str, Any], given: Mapping[str, Any]) -> list[str]:
    lines = []
    for flag, value in given.items():
        planned = READ_SURFACE_FLAGS[flag](plan)
        if _flag_value(value) != _flag_value(planned):
            lines.append(
                f"plan: {flag} {_flag_text(value)} differs from the plan "
                f"({_flag_text(planned)}); drop the flag, the plan sets it"
            )
    return lines


def _flag_value(value: Any) -> Any:
    if isinstance(value, list | tuple):
        return sorted(map(str, value))
    if isinstance(value, int | float) and not isinstance(value, bool):
        return float(value)
    return value


def _flag_text(value: Any) -> str:
    if isinstance(value, list | tuple):
        return ",".join(map(str, value))
    if isinstance(value, float):
        return f"{value:g}"
    return "none" if value is None else str(value)


def _moved(entry: str, diff: str = "") -> str:
    shown = f" ({diff})" if diff else ""
    return (
        f"plan: {entry} at this checkout differs from the plan's{shown}; the plan was "
        "edited, or the prompt, limits, prices, items, cohort file, listings, recordings or "
        "A5 record changed since it was written; write the plan again at this checkout"
    )


def _rebuilt_lines(plan: Mapping[str, Any], rebuilt: Mapping[str, Any]) -> list[str]:
    """A line for each entry the plan holds otherwise than `rebuilt`, the plan composed
    again at this checkout; a listing entry names the tools that moved."""
    lines = [
        _moved(key) for key, value in rebuilt.items() if key != "cohorts" and plan.get(key) != value
    ]
    planned: Mapping[str, Any] = plan.get("cohorts") or {}
    now: Mapping[str, Any] = rebuilt["cohorts"]
    for name in [*planned, *(n for n in now if n not in planned)]:
        p, c = planned.get(name), now.get(name)
        if p is None or c is None:
            lines.append(_moved(f"cohort {name}"))
            continue
        for key, value in c.items():
            if key in _DETAIL_ENTRIES or p.get(key) == value:
                continue
            tools = _TOOL_MAPS.get(key)
            lines.append(
                _moved(f"cohort {name} {key}", _diff(p.get(tools), c[tools]) if tools else "")
            )
    return lines


def _composition_lines(name: str, entry: Mapping[str, Any]) -> list[str]:
    """Arm B's tools recomputed from the plan's own entries: the recorded listing under
    the client's prefix, and the residual per-system write and lookup tools."""
    prefix = (entry.get("client") or {}).get("tool_prefix") or ""
    kinds = entry.get("per_system_tools") or {}
    allowed = {prefix + n for n in entry.get("recorded_listing_tools") or {}} | {
        n for n in entry.get("residual") or {} if (kinds.get(n) or {}).get("kind") in RESIDUAL_KINDS
    }
    b_tools = set(entry.get("b_tools") or [])
    listed = b_tools | set(entry.get("b_offered") or []) | set(entry.get("b_deferred") or [])
    lines = []
    if beyond := sorted(listed - allowed):
        lines.append(
            f"plan: cohort {name}: arm B lists {', '.join(beyond)} beyond the cohort's "
            "recorded listing and its residual writes"
        )
    if missing := sorted(allowed - b_tools):
        lines.append(
            f"plan: cohort {name}: arm B leaves out {', '.join(missing)} of the cohort's "
            "recorded listing and its residual writes"
        )
    return lines


def _live_lines(planned: Mapping[str, Any], live: Mapping[str, LiveListing]) -> list[str]:
    lines = []
    for name, entry in planned.items():
        fetched = live.get(name)
        if fetched is None or fetched.listing is None:
            error = fetched.error if fetched is not None else "not fetched"
            lines.append(f"plan: cohort {name}: listing fetch failed: {error}")
            continue
        recorded = entry.get("recorded_listing_sha256") or ""
        sha = fetched.listing.sha256
        if sha != recorded:
            diff = _diff(entry.get("recorded_listing_tools"), fetched.listing.tool_hashes)
            lines.append(
                f"plan: cohort {name}: the listing {fetched.base_url} serves on "
                f"{fetched.endpoint_query or '(no query)'} ({sha[:12]}) differs from the "
                f"plan's recorded listing ({recorded[:12]}): {diff}"
            )
    return lines


async def fetch_listings(
    plan: Mapping[str, Any], base_url: str, token: str, *, client: httpx.AsyncClient
) -> dict[str, LiveListing]:
    """Each planned cohort's listing as its client fetches it: the cohort's endpoint
    query and headers, `initialize`, then every page of `tools/list`. A fetch that fails
    keeps its error, so the check refuses: no proof runs without the listing."""
    fetched: dict[str, LiveListing] = {}
    for name, entry in (plan.get("cohorts") or {}).items():
        mount = entry.get("client") or {}
        query = str(mount.get("endpoint_query") or "")
        session = McpSession(
            client,
            base_url,
            token,
            name="read-surface",
            endpoint_query=query,
            headers=mount.get("headers") or {},
        )
        try:
            instructions = await session.open()
            listing = RecordedListing(instructions, tuple(await session.list_tools()))
        except (httpx.HTTPError, McpError, ValueError) as e:
            fetched[name] = LiveListing(base_url, query, error=_error_text(e))
            continue
        finally:
            await session.close()
        fetched[name] = LiveListing(base_url, query, listing)
    return fetched


def _error_text(e: Exception) -> str:
    if isinstance(e, httpx.HTTPStatusError):
        return f"HTTP {e.response.status_code} from {e.request.url.path}"
    first = str(e).splitlines()[0] if str(e) else ""
    return f"{type(e).__name__}: {first}" if first else type(e).__name__


# ---------------------------------------------------------------- command line


def _names(allowed: Sequence[str]) -> Callable[[str], list[str]]:
    def parse(text: str) -> list[str]:
        names = [n.strip() for n in text.split(",") if n.strip()]
        unknown = [n for n in names if n not in allowed]
        if unknown or not names:
            raise argparse.ArgumentTypeError(
                f"{','.join(unknown) or 'nothing'}: pick from {','.join(allowed)}"
            )
        return names

    return parse


def _number(low: float, high: float, *, low_open: bool, high_open: bool) -> Callable[[str], float]:
    def parse(text: str) -> float:
        try:
            value = float(text)
        except ValueError:
            raise argparse.ArgumentTypeError(f"{text} is not a number") from None
        above = value > low if low_open else value >= low
        below = value < high if high_open else value <= high
        if not (above and below):
            span = f"{'(' if low_open else '['}{low:g}, {high:g}{')' if high_open else ']'}"
            raise argparse.ArgumentTypeError(f"{text} is outside {span}")
        return value

    return parse


_positive = _number(0, math.inf, low_open=True, high_open=True)


def _positive_int(text: str) -> int:
    if not text.isdigit() or int(text) < 1:
        raise argparse.ArgumentTypeError(f"{text} is not a whole number of at least 1")
    return int(text)


def _plan_flags(p: argparse.ArgumentParser, *, plan: bool) -> None:
    """The flags a plan holds. `plan` takes them with their defaults; `check` takes them
    unset, and refuses one whose value differs from the plan's."""

    def default(value: Any) -> Any:
        return value if plan else None

    p.add_argument("--model", required=plan, help="the agent model of every arm")
    p.add_argument(
        "--judge-model", required=plan, help=f"the model the {JUDGE_HARNESS} judge grades with"
    )
    p.add_argument(
        "--margin-pp",
        type=_positive,
        help="the non-inferiority margin in points (7, or 5 for the tighter claim); no default",
    )
    p.add_argument("--budget", type=_positive, help="the run's spend cap in USD")
    p.add_argument("--arms", type=_names(ARMS), default=default(list(DEFAULT_ARMS)))
    p.add_argument("--strata", type=_names(STRATA), default=default(list(STRATA)))
    p.add_argument("--trials", type=_positive_int, default=default(GATE_REPEATS))
    p.add_argument(
        "--hold-out",
        type=_number(0, 1, low_open=False, high_open=True),
        default=default(DEFAULT_HOLD_OUT),
        help="the share of each stratum frozen as the hold-out",
    )
    p.add_argument("--seed", type=int, default=default(0))


def parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="read_surface", description=__doc__.split("\n\n", 1)[0] if __doc__ else None
    )
    sub = ap.add_subparsers(dest="command", required=True)
    plan = sub.add_parser("plan", help="write the pre-registered plan (no server, no spend)")
    plan.add_argument("--items", type=Path, required=True)
    plan.add_argument("--cohorts", type=Path, required=True)
    _plan_flags(plan, plan=True)
    plan.add_argument(
        "--judge-j",
        type=_number(0, 1, low_open=True, high_open=False),
        help="the judge's measured Youden J: sets the judged-set size the gate needs",
    )
    plan.add_argument(
        "--time-sd",
        type=_positive,
        help="the log-ratio sd of time to answer the baseline decomposition measured",
    )
    plan.add_argument("--out", type=Path, required=True)
    plan.set_defaults(run=run_plan)
    chk = sub.add_parser(
        "check", help="refuse a plan this checkout and these inputs no longer match"
    )
    chk.add_argument("--plan", type=Path, required=True)
    chk.add_argument("--items", type=Path, required=True)
    chk.add_argument("--cohorts", type=Path, required=True)
    _plan_flags(chk, plan=False)
    chk.add_argument("--base-url", help="also compare each cohort's listing with this server's")
    chk.add_argument(
        "--token-env", default="LOOM_API_KEY", help="the variable holding the server's token"
    )
    chk.set_defaults(run=run_check)
    return ap


def run_plan(args: argparse.Namespace) -> int:
    items = load_items(args.items)
    plan, lines = build_plan(items, load_cohorts(args.cohorts), args)
    if lines:
        print("\n".join(lines), file=sys.stderr)
        return 2
    write_plan(plan, args.out)
    left_out = len(items) - len(plan["items"])
    print(f"plan: {args.out} sha256 {plan_sha256(plan)}")
    print(
        f"  {len(plan['items'])} items, {len(plan['hold_out'])} held out"
        + (
            f", {left_out} left out (stratum not planned or cohort not in the file)"
            if left_out
            else ""
        )
        + f"; arms {','.join(plan['arms'])} x {plan['trials']} trials"
    )
    for name, entry in plan["cohorts"].items():
        print(
            f"  cohort {name}: listing {entry['recorded_listing_sha256'][:12]}, "
            f"B tools {entry['b_tools_sha256'][:12]} ({len(entry['b_tools'])} tools)"
        )
    low, high = plan["estimate_usd"]
    print(f"  estimate ${low:,.2f} to ${high:,.2f}, budget ${plan['budget_usd']:,.2f}")
    return 0


def run_check(args: argparse.Namespace) -> int:
    plan = _read_json(args.plan, "plan")
    if not isinstance(plan, dict):
        raise PlanInputError(f"plan: {args.plan.name} is not a plan object")
    items, cohorts = load_items(args.items), load_cohorts(args.cohorts)
    given = {
        flag: value
        for flag in READ_SURFACE_FLAGS
        if (value := getattr(args, _dest(flag))) is not None
    }
    live = None
    token_lines = []
    if args.base_url:
        token = os.environ.get(args.token_env, "")
        if token:
            live = asyncio.run(_fetch(plan, args.base_url, token))
        else:
            token_lines.append(f"plan: --base-url needs a token in ${args.token_env}")
    lines = check(plan, given, items, cohorts, live) + token_lines
    if lines:
        print("\n".join(lines), file=sys.stderr)
        return 2
    print(f"plan: ok {plan_sha256(plan)}")
    return 0


async def _fetch(plan: Mapping[str, Any], base_url: str, token: str) -> dict[str, LiveListing]:
    async with httpx.AsyncClient() as client:
        return await fetch_listings(plan, base_url, token, client=client)


def main(argv: Sequence[str] | None = None) -> int:
    args = parser().parse_args(argv)
    try:
        code: int = args.run(args)
    except PlanInputError as e:
        print(str(e), file=sys.stderr)
        return 2
    return code


if __name__ == "__main__":
    raise SystemExit(main())
