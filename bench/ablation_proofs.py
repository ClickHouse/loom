"""The treatment proofs of the read-surface ablation arms, read from the request ledger.

An ablation arm is arm B with one lever of the read surface off (`agent_arms.ABLATIONS`).
B's proof of the arm (`read_surface.prove_arm`) already holds that every Loom call that
reached the server owns one ledger row in the corpus namespace. `prove_lever` adds the
lever's own failures: a row of another op than its call, a reply whose `ignored_args`
names a switched field, a failed row whose refusal named a field the runner set, and the
arm's predicate over each successful row's `args`. A row of an op the switch reaches that
lacks the key the predicate reads fails, naming the key: a build that does not record it
cannot prove the arm. The decision-fields arm sets no switch and the server sees no
change: its predicate reads the fields the runner removed from each reply
(`CallTrace.fields_removed`), and with none removed its numbers are not measured. Pure: it
reads the records it is given.
"""

from __future__ import annotations

import dataclasses
import json
from collections.abc import Collection, Mapping, Sequence
from typing import Final

from bench.agent_arms import ABLATIONS, MINIMAL_FIELDS, SWITCHED_OPS, Ablation, switch_value
from bench.goal_records import (
    JUDGE_FAILURE,
    CallTrace,
    CohortPlan,
    Failure,
    LedgerRow,
    TrialRecord,
    ledger_count,
    row_lacks,
)
from bench.goal_report import NOT_MEASURED, RULES

# The read surface's searches: `format` shapes their hits and live legs fan them out.
SEARCH_OPS: Final = frozenset({"search.query", "knowledge.search"})
# Where a build records the vector legs a search ran: a JSON array of `|`-joined leg
# notes, the fifth field the reason the leg was skipped, `-` for a leg that ran.
VECTOR_LEGS: Final = "out_vector_legs"
NO_VECTOR_LEGS: Final = "vector legs not recorded by this build"
NO_DECISION_FIELDS: Final = f"{NOT_MEASURED}no decision hit carried the fields"


@dataclasses.dataclass(frozen=True, slots=True)
class Lever:
    """What an ablation arm's proof adds to B's: its failures, as `Proof.failures` words
    them, the share of trials the fan-out guard refused (None for another arm), whether
    the arm's numbers can be read, and notes on what the ledger or the replies did not
    show."""

    failures: tuple[str, ...]
    guard_refused_share: float | None
    interpretable: bool
    notes: tuple[str, ...]


def prove_lever(
    arm: str,
    *,
    cohort: CohortPlan,
    trials: Sequence[TrialRecord],
    ledger: Mapping[str, Sequence[LedgerRow]],
) -> Lever:
    """The lever's proof over an arm's trials and their ledger rows (`ledger`, by prompt
    id). A trial broken before its answer was judged is left out of the checks; every
    trial counts in the guard's share, which is per trial: one refused call refuses it."""
    ablation = ABLATIONS[arm]
    checked = [t for t in trials if not t.broken or t.broken == JUDGE_FAILURE]
    rows = [r for t in checked for r in ledger.get(t.prompt_id, ())]
    vectors = any(VECTOR_LEGS in r.args for r in rows)
    failures: list[str] = []
    for t in checked:
        by_call: dict[str, list[LedgerRow]] = {}
        for r in ledger.get(t.prompt_id, ()):
            by_call.setdefault(r.tool_call_id, []).append(r)
        runner = {c.tool_call_id for c in t.calls if c.caller == "runner"}
        found: list[Failure] = []
        for c in t.calls:
            if c.forwarded:
                found += [
                    (c.tool_call_id, reason)
                    for reason in _call_failures(arm, ablation, c, by_call.get(c.tool_call_id, []))
                ]
                found += [
                    (c.tool_call_id, reason) for reason in _chain_failures(c, runner, by_call)
                ]
        if arm == "b_rank" and vectors:
            found += [
                (r.tool_call_id, row_lacks(VECTOR_LEGS))
                for r in ledger.get(t.prompt_id, ())
                if r.success and _knowledge_leg(r) and VECTOR_LEGS not in r.args
            ]
        if arm == "b_fanout" and t.listing_sha256 != cohort.fanout_listing_sha256:
            found.append(
                (
                    None,
                    f"its listing hashes {t.listing_sha256[:12]}, not the plan's fan-out "
                    f"listing {cohort.fanout_listing_sha256[:12]}",
                )
            )
        failures += [
            f"{t.prompt_id}{'' if call_id is None else '/' + call_id}: {reason}"
            for call_id, reason in found
        ]
    # Broken trials are not checked, so an arm whose every trial broke has no call to prove.
    if trials and not any(c.forwarded for t in checked for c in t.calls):
        failures.append("no Loom call reached the server")
    share = None
    if ablation.fanout_guard and trials:
        share = sum(any(c.guard_refused for c in t.calls) for t in trials) / len(trials)
    # The arm differs from B only where a reply's decision hit carried a people field.
    measured = not ablation.strip_decision_people or any(
        c.forwarded and c.fields_removed for t in checked for c in t.calls
    )
    notes = (NO_VECTOR_LEGS,) if arm == "b_rank" and not vectors else ()
    return Lever(
        failures=tuple(failures),
        guard_refused_share=share,
        interpretable=measured and (share is None or share <= RULES.guard_refused_max),
        notes=notes if measured else (*notes, NO_DECISION_FIELDS),
    )


def _call_failures(
    arm: str, ablation: Ablation, c: CallTrace, rows: Sequence[LedgerRow]
) -> list[str]:
    """One forwarded call's failures over its rows: the op, the reply's ignored fields,
    a refused switch, then the arm's predicate on each successful row."""
    found = [
        f"its ledger row is of {r.operation}, not {c.op or c.tool}"
        for r in rows
        if r.operation != c.op
    ]
    found += [f"ignored_args names {name}" for name in c.ignored_args if name in ablation.switch]
    if c.forced_field_refused and any(not r.success for r in rows):
        found.append("the server refused the switch")
    for r in rows:
        if r.success and r.operation == c.op:
            found += _row_failures(arm, r)
    return found


def _row_failures(arm: str, r: LedgerRow) -> list[str]:
    """The arm's predicate over one successful row of its call's op."""
    args, op = r.args, r.operation
    if arm == "b_rank" and op in SWITCHED_OPS["search_mode"]:
        return _expect(args, "search_mode", ("lexical",)) + [
            f"a vector leg not skipped: {entry}" for entry in _vector_legs_run(args)
        ]
    if arm == "b_table" and op in SEARCH_OPS:
        return _expect(args, "format", ("table",))
    if arm == "b_table" and op == "live.query":
        # "" is a live query none of whose calls returned rows.
        return _expect(args, "out_format", ("table", ""))
    if arm == "b_evidence" and (sent := switch_value(op, "fields", MINIMAL_FIELDS)) is not None:
        if "fields" not in args:
            return [row_lacks("fields")]
        kept = set(args["fields"].split(","))
        return [] if kept == set(sent) else [f"fields {args['fields']}, not {','.join(sent)}"]
    if arm == "b_fanout" and op in SEARCH_OPS:
        legs = [
            e.partition("=") for e in filter(None, args.get("out_coverage_legs", "").split(","))
        ]
        found = [
            f"a live leg ran: live={state}"
            for leg, _, state in legs
            if leg == "live" and state.split(":", 1)[0] != "skipped"
        ]
        # The ledger counts the legs a long list leaves out as `+N`: any could be live.
        if legs and legs[-1][0].startswith("+"):
            found.append("coverage legs cut: cannot show no live leg ran")
        # A document search's coverage names its documents leg alone: the live sources
        # it asked for show as the count of its `live_sources`, absent when none were.
        if op == "knowledge.search" and args.get("live_sources", "0") != "0":
            found.append(f"{args['live_sources']} live sources asked")
        return found
    if arm == "b_fanout" and op == "live.query":
        if "out_calls" not in args:
            return [row_lacks("out_calls")]
        calls = ledger_count(args["out_calls"])
        return [] if calls in (0, 1) else [f"{args['out_calls']} calls in one"]
    return []


def _chain_failures(
    c: CallTrace, runner: Collection[str], by_call: Mapping[str, Sequence[LedgerRow]]
) -> list[str]:
    """The whole records a call's document hits were replaced by: each page has one
    runner trace (`runner`, the trial's runner call ids) and one row, the pages' spans
    run on from 0 without a gap, the last one is complete at the document's
    `body_total`, and the record holds that many characters."""
    found: list[str] = []
    for entry in c.expanded:
        ids = [str(i) for i in entry.get("call_ids") or ()]
        where = f"record {entry.get('k')}"
        if missing := [i for i in ids if i not in runner or len(by_call.get(i, ())) != 1]:
            found.append(f"{where}: pages {', '.join(missing)} lack one runner call and one row")
            continue
        end, last = 0, None
        for page in ids:
            last = by_call[page][0].args
            start = ledger_count(last.get("out_char_start"))
            stop = ledger_count(last.get("out_char_end"))
            if start is None or stop is None:
                found.append(
                    f"{where}: page {page}: {row_lacks('out_char_start and out_char_end')}"
                )
                break
            if start != end:
                found.append(f"{where}: page {page} starts at {start}, not {end}")
                break
            end = stop
        else:
            total = entry.get("body_total")
            if last is None or last.get("out_complete") != "true":
                found.append(f"{where}: its last page is not complete")
            if last is None or "out_body_total" not in last:
                found.append(f"{where}: {row_lacks('out_body_total')}")
            elif last["out_body_total"] != str(total):
                found.append(
                    f"{where}: its rows' body_total is {last['out_body_total']}, not {total}"
                )
            if entry.get("chars") != total:
                found.append(f"{where}: read {entry.get('chars')} characters of {total}")
    return found


def _vector_legs_run(args: Mapping[str, str]) -> list[str]:
    """The entries of a row's vector legs that name no skip reason in their fifth field."""
    if VECTOR_LEGS not in args:
        return []
    try:
        legs = json.loads(args[VECTOR_LEGS])
    except ValueError:
        return [f"{VECTOR_LEGS} is not a list"]
    if not isinstance(legs, list):
        return [f"{VECTOR_LEGS} is not a list"]
    return [
        str(leg) for leg in legs if len(fields := str(leg).split("|")) < 5 or fields[4] in ("", "-")
    ]


def _knowledge_leg(r: LedgerRow) -> bool:
    """A row whose search read documents: a document search, or a search whose coverage
    names its knowledge leg."""
    legs = r.args.get("out_coverage_legs", "").split(",")
    return r.operation == "knowledge.search" or (
        r.operation == "search.query" and any(e.startswith("knowledge=") for e in legs)
    )


def _expect(args: Mapping[str, str], key: str, allowed: Sequence[str]) -> list[str]:
    if key not in args:
        return [row_lacks(key)]
    return [] if args[key] in allowed else [f"{key} {args[key] or '(empty)'}, not {allowed[0]}"]
