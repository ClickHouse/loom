"""The paid arm (`--agent`): does what `on` delivers change a model's answers?

For each question with a term, a pinned reader answers from the text the agent read in
the `off` arm and in the `on` arm, on the same repeat, and a pinned judge grades each
answer CORRECT or WRONG against the term's description, notes and refs. A reply that
`normalize_label` cannot read as either is an ERROR label: the report counts each one,
the item's other repeats outvote it, and an item judged only ERROR is a broken run. The
pair goes through the shared gate (`gate_from_args`, clustered by the question's first
term), with its run-health receipts, and the report records the gate in every state.
Without a passing `--trust-snapshot` of the judge's fingerprint the verdict reads
`advisory`, with the statistical verdict beside it (`judge_trust`). The fixture's 24
terms are fewer clusters than `FEW_CLUSTERS`, so a pass or fail stands only when the
gate's sign-flip test confirms it. The reader has no tools: the arm measures what the
delivered text changes in an answer, and counting tool calls would need an agent loop
over the code plane, which this harness does not run. Every request is priced before it
is sent and refused past `--max-usd`; a run whose planned worst case the cap does not
cover is refused before it starts, and one the cap or a provider error stops keeps the
labels it has, which the gate withholds as unfinished. A question whose free-tier
request failed in every repeat of an arm is a broken run of that arm, which
`--gate-failure-limit` governs. `--dry-run` prints the calls and the worst-case spend
and sends none. Run it only on the owner's request (`loom-bench`).
"""

from __future__ import annotations

import argparse
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any, Final

import httpx

from bench._gate import (
    FEW_CLUSTERS,
    JUDGED,
    GateResult,
    GoldProvenance,
    JudgeContext,
    gate_from_args,
    judge_context,
    normalize_label,
)
from bench.design_rationale.llm import (
    CHARS_PER_TOKEN_WORST,
    CapReached,
    Ledger,
    Model,
    ProviderComplete,
    cost_usd,
    listed,
    parse_json,
)
from bench.vocabulary_delivery.arms import question_runs
from bench.vocabulary_delivery.scoring import Event, Question

READER = "gpt-4.1-mini"
JUDGE = "gpt-4.1"
# The fixture's terms, the references the judge grades against, are written by hand.
GOLD: Final[GoldProvenance] = "person_written"
ANSWER_TOKENS = 200
VERDICT_TOKENS = 60
ARMS = ("off", "on")
# The context a dry run assumes a question carries: the recall's and the prompt block's
# budgets, in characters.
PLANNED_CONTEXT_CHARS = 4 * (600 + 250)

READER_SYSTEM = (
    "You answer a developer's question about their team's codebase. Use only the context "
    "given; where it does not say, answer: The context does not say."
)
JUDGE_SYSTEM = (
    "You grade an answer against the team's definition of the term the question is about. "
    "CORRECT: the answer states what the reference says that bears on the question, and "
    "contradicts none of it. WRONG: it misses it, contradicts it, or says the context does "
    'not say. Return JSON only: {"label": "CORRECT"} or {"label": "WRONG"}.'
)


def reference(q: Question, entries: Mapping[str, Mapping[str, Any]]) -> str:
    """The question's terms as the judge reads them."""
    out = []
    for g in q.gold:
        e = entries[g]
        line = f"{e['name']}: {e['description']} Notes: {e['usage_notes']}"
        if e["code_refs"]:
            line += " Code: " + ", ".join(e["code_refs"])
        out.append(line)
    if q.gold_refs:
        out.append("The code asked for: " + ", ".join(q.gold_refs))
    return "\n".join(out)


def planned(events: Sequence[Event], questions: Mapping[str, Question]) -> list[Event]:
    """The `off` and `on` events of the questions with a term, failed ones included."""
    return [e for e in events if e.arm in ARMS and questions[e.question].gold]


def request_errors(events: Sequence[Event], arm: str) -> dict[str, str]:
    """The items whose request failed in every repeat of `arm`: never answered, so
    broken runs of that arm, not unfinished ones."""
    answered = {e.key for e in events if e.arm == arm and not e.error}
    return {e.key: "request_error" for e in events if e.arm == arm and e.key not in answered}


def correct_share(labels: Mapping[str, Sequence[str]], keys: Iterable[str]) -> float:
    """CORRECT over the judged labels of `keys`; an ERROR label is a judge failure, not a
    wrong answer, and is left out."""
    judged = [lb for k in keys for lb in labels[k] if lb in JUDGED]
    return round(sum(lb == "CORRECT" for lb in judged) / max(1, len(judged)), 3)


def plan(questions: Sequence[Question], repeats: int) -> dict[str, Any]:
    """The calls a run would send and their worst-case price, each context taken at the
    recall's and the prompt block's budgets."""
    answers = len(ARMS) * repeats * sum(len(list(question_runs(q))) for q in questions if q.gold)
    reader_in = (len(READER_SYSTEM) + PLANNED_CONTEXT_CHARS + 200) // CHARS_PER_TOKEN_WORST
    judge_in = (len(JUDGE_SYSTEM) + 800 + 4 * ANSWER_TOKENS) // CHARS_PER_TOKEN_WORST
    usd = answers * (
        cost_usd(READER, reader_in, ANSWER_TOKENS) + cost_usd(JUDGE, judge_in, VERDICT_TOKENS)
    )
    return {
        "reader": READER,
        "judge": JUDGE,
        "answers": answers,
        "calls": 2 * answers,
        "worst_usd": round(usd, 4),
    }


def judge_trust(args: argparse.Namespace) -> JudgeContext:
    """The gate's judge: its registered fingerprint, the trust snapshot and thresholds the
    flags name, and the reader as the model of both arms. Raises ValueError for a trust
    file it cannot read."""
    # Imported here: the registry imports this module to read the judge's inputs.
    from bench.judge_configs import fingerprint_of

    return judge_context(
        args,
        fingerprint=fingerprint_of("vocabulary_delivery"),
        judge_models=(JUDGE,),
        arms={arm: (READER,) for arm in ARMS},
        gold=GOLD,
    )


def ledger_path(out: Path) -> Path:
    return out.with_suffix(".ledger.jsonl")


def refusal(questions: Sequence[Question], repeats: int, max_usd: float, out: Path) -> str:
    """Why the paid arm must not start, or '': a model without a price, or a planned
    worst case past what `max_usd` leaves after the ledger's earlier spend."""
    for model in (READER, JUDGE):
        if not listed(model):
            return f"{model} has no price: the spend cap cannot be enforced"
    spent = Ledger(ledger_path(out), max_usd).spent()
    worst = plan(questions, repeats)["worst_usd"]
    if spent + worst > max_usd:
        return (
            f"the paid arm's worst case is {worst} USD and {ledger_path(out)} holds "
            f"{spent:.4f} USD spent: --max-usd {max_usd} would stop it partway"
        )
    return ""


def run(
    args: argparse.Namespace,
    events: Sequence[Event],
    questions: Mapping[str, Question],
    entries: Mapping[str, Mapping[str, Any]],
    out: Path,
    trust: JudgeContext,
) -> tuple[dict[str, Any], list[str]]:
    """Answer and judge every `off` and `on` event; the labels' summary with the gate's
    record, and the gate's lines. The gate reads the judge's `trust` (`judge_trust`). The
    spend cap or a provider error stops the loop with the labels so far."""
    ledger = Ledger(ledger_path(out), args.max_usd)
    reader = Model(READER, ProviderComplete(READER, ledger), ledger)
    judge = Model(JUDGE, ProviderComplete(JUDGE, ledger), ledger)
    labels: dict[str, dict[str, list[str]]] = {arm: defaultdict(list) for arm in ARMS}
    tokens = {arm: {"in": 0, "out": 0} for arm in ARMS}  # the reader's, per arm
    items = planned(events, questions)
    to_answer = [e for e in items if not e.error]
    stopped = ""
    try:
        for e in to_answer:
            q = questions[e.question]
            context = e.text or "(no context)"
            answer = reader(
                "answer",
                READER_SYSTEM,
                f"Context:\n{context}\n\nQuestion: {q.prompt}",
                ANSWER_TOKENS,
            )
            tokens[e.arm]["in"] += answer.tokens_in
            tokens[e.arm]["out"] += answer.tokens_out
            verdict = judge(
                "judge",
                JUDGE_SYSTEM,
                f"Question: {q.prompt}\n\nReference:\n{reference(q, entries)}\n\n"
                f"Answer: {answer.text}",
                VERDICT_TOKENS,
            )
            label = (parse_json(verdict.text) or {}).get("label")
            labels[e.arm][e.key].append(normalize_label(label))
    except (CapReached, httpx.HTTPError) as e:
        stopped = str(e)
    # Every planned item, so one the loop never reached reads as unfinished.
    keys = sorted({e.key for e in items})
    clusters = {key: questions[key.split("@")[0]].gold[0] for key in keys}
    result = gate_from_args(
        args,
        labels["off"],
        labels["on"],
        judge=trust,
        clusters=clusters,
        expected=keys,
        broken_a=request_errors(items, "off"),
        broken_b=request_errors(items, "on"),
        confirm_few_clusters=FEW_CLUSTERS,
    )
    summary = {
        "reader": READER,
        "judge": JUDGE,
        "spent_usd": round(ledger.spent(), 4),
        "stopped": stopped,
        "reader_tokens": tokens,
        "judge_errors": {
            arm: sum(ls.count("ERROR") for ls in labels[arm].values()) for arm in ARMS
        },
        # Over the items the gate paired, so the share and the verdict read the same rows;
        # a withheld comparison has none.
        "correct": {arm: correct_share(labels[arm], result.keys) for arm in ARMS}
        if isinstance(result, GateResult)
        else None,
        "gate": result.as_dict(),
    }
    lines = [f"paid arm stopped: {stopped}"] if stopped else []
    lines.append(
        "reader tokens: "
        + "; ".join(f"{arm} {t['in']} in, {t['out']} out" for arm, t in tokens.items())
    )
    # The verdict sets the run's exit code, so a published pair prints its block on every
    # run, as a withheld one prints its reason.
    return summary, lines + result.lines()
