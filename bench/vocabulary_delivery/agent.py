"""The paid arm (`--agent`): does what `on` delivers change a model's answers?

For each question with a term, a pinned reader answers from the text the agent read in
the `off` arm and in the `on` arm, on the same repeat, and a pinned judge grades each
answer CORRECT or WRONG against the term's description, notes and refs. The pair goes
through the shared gate (`gate_from_args`, clustered by the question's first term), with
its run-health receipts. Every request is priced before it is sent and refused past
`--max-usd`; `--dry-run` prints the calls and the worst-case spend and sends none. Run it
only on the owner's request (`loom-bench`).
"""

from __future__ import annotations

import argparse
from collections import defaultdict
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from bench._gate import gate_from_args, printed_lines
from bench.design_rationale.llm import (
    CHARS_PER_TOKEN_WORST,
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


def asked(events: Sequence[Event], questions: Mapping[str, Question]) -> list[Event]:
    return [e for e in events if e.arm in ARMS and not e.error and questions[e.question].gold]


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


def run(
    args: argparse.Namespace,
    events: Sequence[Event],
    questions: Mapping[str, Question],
    entries: Mapping[str, Mapping[str, Any]],
    out: Path,
) -> tuple[dict[str, Any], list[str]]:
    """Answer and judge every `off` and `on` event; the labels' summary and the gate's
    lines."""
    for model in (READER, JUDGE):
        if not listed(model):
            raise SystemExit(f"{model} has no price: the spend cap cannot be enforced")
    ledger = Ledger(out.with_suffix(".ledger.jsonl"), args.max_usd)
    reader = Model(READER, ProviderComplete(READER, ledger), ledger)
    judge = Model(JUDGE, ProviderComplete(JUDGE, ledger), ledger)
    labels: dict[str, dict[str, list[str]]] = {arm: defaultdict(list) for arm in ARMS}
    for e in asked(events, questions):
        q = questions[e.question]
        context = e.text or "(no context)"
        answer = reader(
            "answer", READER_SYSTEM, f"Context:\n{context}\n\nQuestion: {q.prompt}", ANSWER_TOKENS
        )
        verdict = judge(
            "judge",
            JUDGE_SYSTEM,
            f"Question: {q.prompt}\n\nReference:\n{reference(q, entries)}\n\nAnswer: {answer.text}",
            VERDICT_TOKENS,
        )
        label = str((parse_json(verdict.text) or {}).get("label", "")).upper()
        labels[e.arm][e.key].append(label if label in ("CORRECT", "WRONG") else "WRONG")
    clusters = {key: questions[key.split("@")[0]].gold[0] for key in labels["on"]}
    result = gate_from_args(args, labels["off"], labels["on"], clusters=clusters)
    summary = {
        "reader": READER,
        "judge": JUDGE,
        "spent_usd": round(ledger.spent(), 4),
        "correct": {
            arm: round(
                sum(ls.count("CORRECT") for ls in labels[arm].values())
                / max(1, sum(len(ls) for ls in labels[arm].values())),
                3,
            )
            for arm in ARMS
        },
    }
    return summary, printed_lines(result, args)
