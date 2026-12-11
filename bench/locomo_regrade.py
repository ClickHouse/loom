"""Regrade paired archived LoCoMo answers without a reader or a Loom server.

Run python -m bench.locomo_regrade --plan for a free inventory. With --cache PATH,
each distinct judge request is scored once and committed before the next request.
Redirect stdout to save the JSON report. Rerun with the same settings after an
error; a provider can bill a request whose reply never reached the checkpoint.
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import hashlib
import json
import os
import sqlite3
import sys
from collections import Counter
from contextlib import closing
from pathlib import Path
from typing import Any

import httpx

from bench.judges import ANTHROPIC_URL, achat, is_claude, openai_chat_url
from bench.locomo_qa import (
    _DEFAULT_JUDGE_MODEL,
    _JUDGE_ADVERSARIAL_TEMPLATE,
    _JUDGE_TEMPLATE,
    _qkey,
    judge_prompt,
    paired_compare,
    parse_judge_label,
)

Pair = tuple[dict[str, str], dict[str, str]]
MAX_TOKENS = 20


def digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def load_archive(path: Path, reader: str) -> dict[tuple[str, str], dict[str, str]]:
    rows = {}
    fields = {
        "sample_id",
        "question_index",
        "category",
        "question",
        "gold",
        "generated",
        "reader",
        "label",
    }
    with path.open(encoding="utf-8-sig", newline="") as stream:
        csv_rows = csv.DictReader(stream)
        if not fields.issubset(csv_rows.fieldnames or []):
            raise ValueError(f"{path}: missing required archive columns")
        for row in csv_rows:
            if not row["sample_id"] or not (row["question_index"] or "").isdecimal():
                raise ValueError(f"{path}: invalid question key at line {csv_rows.line_num}")
            row["question_index"] = str(int(row["question_index"]))
            key = _qkey(row)
            if key in rows:
                raise ValueError(f"{path}: duplicate question key {key}")
            if row["reader"] != reader or row["category"] not in ("1", "2", "3", "4", "5"):
                raise ValueError(f"{path}: unexpected reader or category at {key}")
            if not row["question"] or (row["category"] != "5" and not row["gold"]):
                raise ValueError(f"{path}: missing question or reference at {key}")
            if row["generated"] is None or row["label"] not in ("CORRECT", "WRONG", "ERROR"):
                raise ValueError(f"{path}: malformed answer or archived label at {key}")
            rows[key] = row
    if not rows:
        raise ValueError(f"{path}: empty archive")
    return rows


def pair_archives(external: Path, ask: Path) -> tuple[list[Pair], dict[str, str]]:
    left = load_archive(external, "external")
    right = load_archive(ask, "ask")
    if left.keys() != right.keys():
        raise ValueError("Archive question keys differ")
    pairs = []
    prompts = {}
    for key, a in left.items():
        b = right[key]
        if any(a[k] != b[k] for k in ("category", "question", "gold")):
            raise ValueError(f"Archive question, category or reference differs at {key}")
        for row in (a, b):
            # A reader error can leave no answer to grade.
            if row["label"] == "ERROR" and not row["generated"].strip():
                continue
            prompt = judge_prompt(
                int(row["category"]), row["question"], row["gold"], row["generated"]
            )
            row["request_id"] = digest(prompt)
            prompts[row["request_id"]] = prompt
        pairs.append((a, b))
    return pairs, prompts


async def grade(
    prompts: dict[str, str], cache: Path, model: str, key: str
) -> tuple[dict[str, Any], str | None, int, int]:
    endpoint = ANTHROPIC_URL if is_claude(model) else openai_chat_url()
    scope = digest(json.dumps([endpoint, model, MAX_TOKENS, 0.0]))
    answers = {}
    error = None
    attempts = 0
    http_requests = 0
    request_settings: list[dict[str, Any]] = []

    async def record_settings(request: httpx.Request) -> None:
        nonlocal http_requests
        http_requests += 1
        body = json.loads(request.content)
        fields = (
            "model",
            "temperature",
            "reasoning_effort",
            "max_tokens",
            "max_completion_tokens",
            "thinking",
            "output_config",
        )
        request_settings.append({field: body[field] for field in fields if field in body})

    async with httpx.AsyncClient(event_hooks={"request": [record_settings]}) as client:
        with closing(sqlite3.connect(cache, timeout=0)) as db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS grades (scope TEXT, id TEXT, result TEXT,"
                " PRIMARY KEY(scope,id))"
            )
            for ident, prompt in prompts.items():
                with db:
                    # Serialize the lookup and paid call if another process shares this cache.
                    db.execute("BEGIN IMMEDIATE")
                    saved = db.execute(
                        "SELECT result FROM grades WHERE scope=? AND id=?", (scope, ident)
                    ).fetchone()
                    if saved:
                        answers[ident] = json.loads(saved[0])
                        continue
                    if error:
                        continue  # still include later cached answers in the partial report
                    request_settings.clear()
                    attempts += 1
                    try:
                        reply, usage = await achat(
                            client, model, prompt, max_tokens=MAX_TOKENS, api_key=key
                        )
                        label = parse_judge_label(reply)
                        if label is None:
                            error = f"{ident}: unparseable judge label"
                            continue
                    except (httpx.HTTPError, KeyError, IndexError, ValueError) as exc:
                        reason = (
                            str(exc.response.status_code)
                            if isinstance(exc, httpx.HTTPStatusError)
                            else type(exc).__name__
                        )
                        error = f"{ident}: {reason}"
                        continue
                    result = {
                        "label": label,
                        "reply": reply,
                        "usage": usage,
                        "wire_settings": list(request_settings),
                    }
                    db.execute(
                        "INSERT INTO grades VALUES (?,?,?)", (scope, ident, json.dumps(result))
                    )
                    answers[ident] = result
    return answers, error, attempts, http_requests


def paired_report(pairs: list[Pair], answers: dict[str, Any]) -> dict[str, Any]:
    rows = []
    groups: dict[str, list[Pair]] = {"qa": [], "adversarial_abstention": []}
    totals: Counter[str] = Counter()
    for a, b in pairs:
        scored = [answers.get(r.get("request_id", ""), {}).get("label") for r in (a, b)]
        group = "adversarial_abstention" if a["category"] == "5" else "qa"
        totals[a["category"]] += 1
        if scored[0] is not None and scored[1] is not None:
            groups[group].append(({**a, "label": scored[0]}, {**b, "label": scored[1]}))
        rows.append(
            {
                "sample_id": a["sample_id"],
                "question_index": int(a["question_index"]),
                "category": a["category"],
                "external_old": a["label"],
                "ask_old": b["label"],
                "external": scored[0],
                "ask": scored[1],
                "external_request": a.get("request_id"),
                "ask_request": b.get("request_id"),
            }
        )
    metrics = {}
    for name, complete in groups.items():
        left = [{**a, "category_name": a["category"]} for a, b in complete]
        right = [{**b, "category_name": b["category"]} for a, b in complete]
        comparison = paired_compare(left, right) if complete else {}
        categories = {}
        for cat in ("5",) if name == "adversarial_abstention" else ("1", "2", "3", "4"):
            counts = comparison.get("by_category", {}).get(cat, {})
            categories[cat] = {
                "total_pairs": totals[cat],
                "scored_pairs": counts.get("n", 0),
                "external_correct": counts.get("a", 0),
                "ask_correct": counts.get("b", 0),
                "ask_only_correct": counts.get("up", 0),
                "external_only_correct": counts.get("down", 0),
            }
        metrics[name] = {
            "categories": categories,
            "delta_pp": comparison.get("delta_pp"),
            "ci95_pp": comparison.get("ci95_pp"),
            "scored_pairs": len(complete),
        }
    return {"metrics": metrics, "rows": rows}


async def run(args: argparse.Namespace) -> int:
    pairs, prompts = pair_archives(args.external, args.ask)
    report: dict[str, Any] = {
        "archive_sha256": {
            r: hashlib.sha256(p.read_bytes()).hexdigest()
            for r, p in (("external", args.external), ("ask", args.ask))
        },
        "pairs_by_category": dict(Counter(a["category"] for a, b in pairs)),
        "total_pairs": len(pairs),
        "distinct_requests": len(prompts),
        "prompt_characters": sum(map(len, prompts.values())),
        "judge_model": args.judge_model,
        "requested_temperature": 0.0,
        "requested_max_tokens": MAX_TOKENS,
        "rubrics": {"qa": _JUDGE_TEMPLATE, "adversarial_abstention": _JUDGE_ADVERSARIAL_TEMPLATE},
    }
    if args.plan:
        print(json.dumps({**report, "mode": "plan"}, indent=2))
        return 0
    key = (
        os.getenv("ANTHROPIC_API_KEY")
        if is_claude(args.judge_model)
        else os.getenv("BENCH_OPENAI_API_KEY") or os.getenv("OPENAI_API_KEY")
    )
    if not key:
        raise ValueError("Missing API key for the selected judge")
    answers, error, attempts, http_requests = await grade(
        prompts, args.cache, args.judge_model, key
    )
    report.update(paired_report(pairs, answers))
    report.update(
        {
            "grades": answers,
            "error": error,
            "attempted_this_run": attempts,
            "http_requests_this_run": http_requests,
            "all_requests_graded": len(answers) == len(prompts),
        }
    )
    report["complete"] = sum(g["scored_pairs"] for g in report["metrics"].values()) == len(pairs)
    print(json.dumps(report, indent=2))
    return 0 if report["complete"] else 1


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--external", type=Path, default=Path("bench/results/locomo_qa.csv"))
    parser.add_argument("--ask", type=Path, default=Path("bench/results/locomo_qa_ask.csv"))
    parser.add_argument("--judge-model", default=_DEFAULT_JUDGE_MODEL)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--plan", action="store_true")
    mode.add_argument("--cache", type=Path, help="SQLite checkpoint for live requests")
    try:
        return asyncio.run(run(parser.parse_args()))
    except (ValueError, OSError, sqlite3.Error) as exc:
        print(exc, file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
