"""Calibrate the LoCoMo judge once: TPR / FPR on answers of known truth.

The judge is the instrument every accuracy gate reads through, and it is
quoted without an error rate. Estimating the judge's true- and false-positive
rates on a small labelled set lets the gate correct the test's threshold for
them. There is no hand-labelled LoCoMo set here, so the
labelled set is CONSTRUCTED from the gold answers:

* known-correct: the item's own gold answer, written as the reader would
  ("Based on their conversations, <gold>.") — a judge that fails these has
  a false-negative rate;
* known-wrong: another item's gold from the same category, same shape —
  the topical-but-wrong answer a lenient judge waves through.

Adversarial items (no gold) are excluded. The judge prompt and model are
`bench/locomo_qa.py`'s own, so the rates describe the instrument the bench
runs. Output JSON feeds `--judge-calibration` on every gate
(`bench/_gate.py`), which de-attenuates a paired delta by Youden's
J = TPR − FPR and widens its interval by the calibration variance.

`--harness longmemeval` builds the same two kinds of probe from LongMemEval golds
(`build_lme_probes`) and grades them with that bench's official judge prompt.

`--labels-from loom` instead exports people's labels on a namespace's assistant answers
(`assistant.feedback.list`, read with `LOOM_BASE_URL`, `LOOM_API_KEY` and `LOOM_ORG`) as
`HumanLabel` JSON lines, one per person's label, each labeler under a pseudonym keyed
for that export alone. It makes no model call.

`--mode snapshot` measures one judge fingerprint against people's labels and writes its
trust snapshot (`server/observability/judge_trust.py`), the input every judged gate's
`--trust-snapshot` reads. Its inputs are a judgments file (`JudgedAnswer` lines: one row
per answer, the judge's label on each repeat) and people's labels, from a `HumanLabel`
file or read from Loom. Only labels whose stored labeler is a person count: `correct` is
CORRECT, `wrong` and `partly_correct` are WRONG, `unsure` counts for neither, and an
answer whose people tie has no majority. It makes no model call, and no labeler id
reaches the snapshot or the output.

    python bench/judge_calibration.py --dataset bench/datasets/locomo10.json \\
        --n 100 --judge-model gpt-4.1 --out bench/judge_calibration.json
    python bench/judge_calibration.py --labels-from loom --namespace support \\
        --since <date> --labels-out bench/out/answer_labels.jsonl
    python bench/judge_calibration.py --mode snapshot --judgments judgments.jsonl \\
        --labels bench/out/answer_labels.jsonl --out bench/out/trust_snapshot.json
"""

from __future__ import annotations

import argparse
import asyncio
import dataclasses
import hashlib
import hmac
import json
import math
import os
import random
import re
import secrets
import sys
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from bench._gate import (
    DEFAULT_FAILURE_LIMIT,
    JUDGED,
    MixedFingerprintError,
    load_thresholds,
    majority_label,
    rows_fingerprint,
)
from bench._http import post_json
from bench.locomo_qa import _DEFAULT_JUDGE_MODEL, gold_answer, judge_label
from server.core.naming import DECLARED_ID
from server.observability.judge_trust import TrustSnapshot, passes, snapshot_json
from server.tracker.domain.test_signal import wilson_lower

POSITIVE_SHAPE = "Based on their conversations, {gold}."
# The answer a reader gives when the conversations do not hold one.
ABSTENTION_ANSWER = "I do not know; the conversations do not say."
# Preference golds are rubrics ("The user would prefer responses that…"), which the
# preference judge reads differently in reader form: they would measure the probe.
LME_SKIPPED_TYPES = frozenset({"single-session-preference"})
# The most answers one page of assistant.feedback.list holds.
LABELS_PAGE = 200
# People's label -> the side of the majority it votes for; unsure votes for neither.
PERSON_VOTES = {"correct": "CORRECT", "partly_correct": "WRONG", "wrong": "WRONG"}
# The labels a judge repeat may carry in a judgments file.
JUDGE_LABELS = frozenset({"CORRECT", "WRONG", "UNDECIDED", "ERROR"})


@dataclasses.dataclass(frozen=True, slots=True)
class HumanLabel:
    """One labeler's label of one answer, the one shape a file of people's labels holds."""

    # The answer's run id; in a hand-made file, any id the judged answers carry.
    answer_id: str
    # correct, partly_correct, wrong or unsure; a withdrawn label is never exported.
    label: str
    # `labeler_pseudonym(export key, stored key)`, never the stored key.
    labeler: str
    # person, automation or judge, as the stored label says.
    labeler_kind: str


def labeler_pseudonym(key: bytes, labeler: str) -> str:
    """The first 16 hex characters of the HMAC-SHA256 of the stored labeler key under
    `key`. One key keeps labelers distinct within an export; drawn at random for that
    export and kept nowhere, it leaves a file an erasure cannot reach with no way back to
    the person, not even from their email."""
    return hmac.new(key, labeler.encode(), hashlib.sha256).hexdigest()[:16]


def loom_labels(
    base_url: str, api_key: str, org: str, namespace: str, since: str = ""
) -> list[HumanLabel]:
    """Every person's label on the namespace's assistant answers since `since` (an ISO date;
    empty for the server's default window), one per labeler and answer, paged from
    `assistant.feedback.list` without notes. Labels of automation and the judge, and
    withdrawn ones, are left out. Each stored labeler key is held only while its page is
    read, and the pseudonyms' key only for this call."""
    body: dict[str, Any] = {
        "org": org,
        "namespace": namespace,
        "labeler_kind": "person",
        "include_notes": False,
        "limit": LABELS_PAGE,
    }
    if since:
        body["since"] = since
    key = secrets.token_bytes(32)
    out: list[HumanLabel] = []
    cursor = ""
    with httpx.Client(base_url=base_url) as client:
        while True:
            page = post_json(
                client, "/v1/assistant.feedback.list", {**body, "cursor": cursor}, token=api_key
            )
            out += [
                HumanLabel(
                    answer_id=item["run_id"],
                    label=label["label"],
                    labeler=labeler_pseudonym(key, label["labeler"]),
                    labeler_kind=label["labeler_kind"],
                )
                for item in page["items"]
                for label in item["labels"]
                if label["labeler_kind"] == "person" and label["label"] != "retracted"
            ]
            cursor = page["next_cursor"]
            if not cursor:
                return out


def read_labels(path: Path) -> list[HumanLabel]:
    """The labels of a JSON-lines file in `HumanLabel`'s shape. Raises ValueError naming the
    file and line of a line that is not a JSON object, and the key of one that lacks one."""
    fields = [f.name for f in dataclasses.fields(HumanLabel)]
    out: list[HumanLabel] = []
    for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        if not line.strip():
            continue
        try:
            record = json.loads(line)
        except json.JSONDecodeError as e:
            raise ValueError(f"{path}:{n}: not JSON ({e.msg})") from e
        if not isinstance(record, dict):
            raise ValueError(f"{path}:{n}: not a JSON object")
        missing = [f for f in fields if not isinstance(record.get(f), str)]
        if missing:
            raise ValueError(f"{path}:{n}: no {missing[0]!r}")
        out.append(HumanLabel(**{f: record[f] for f in fields}))
    return out


def write_labels(path: Path, labels: Iterable[HumanLabel]) -> None:
    """`labels` as JSON lines with sorted keys, one per label."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "".join(json.dumps(dataclasses.asdict(label), sort_keys=True) + "\n" for label in labels),
        encoding="utf-8",
    )


def export_loom_labels(args: argparse.Namespace) -> int:
    """Write people's labels on `--namespace`'s assistant answers to `--labels-out`."""
    base_url = os.environ.get("LOOM_BASE_URL", "")
    org = os.environ.get("LOOM_ORG", "")
    if not base_url or not org or not args.namespace:
        print("--labels-from loom needs LOOM_BASE_URL, LOOM_ORG and --namespace", file=sys.stderr)
        return 2
    labels = loom_labels(
        base_url, os.environ.get("LOOM_API_KEY", ""), org, args.namespace, args.since
    )
    write_labels(Path(args.labels_out), labels)
    print(f"{len(labels)} person labels -> {args.labels_out}")
    return 0


class SnapshotError(ValueError):
    """Judgments and labels that cannot measure the judge; nothing is written."""


@dataclasses.dataclass(frozen=True, slots=True)
class JudgedAnswer:
    """One judgments row: a judge's labels on one answer, one per repeat."""

    answer_id: str  # the run id, or the trial's prompt id; a declared id (at most 128)
    item_id: str
    cohort: str
    judge: str  # the judge's fingerprint
    repeat_labels: tuple[str, ...]  # CORRECT, WRONG, UNDECIDED or ERROR per repeat
    usd: float  # what judging the answer cost
    budget_usd: float  # what judging it was allowed to cost


def read_judgments(path: Path) -> list[JudgedAnswer]:
    """The judgments file's rows, one JSON object a line. Raises SnapshotError naming the
    line and the field it cannot read."""
    out: list[JudgedAnswer] = []
    for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        if not line.strip():
            continue
        try:
            row = json.loads(line)
            out.append(_judged_answer(row))
        except (ValueError, TypeError, KeyError) as e:
            raise SnapshotError(f"{path.name}:{n}: {e}") from e
    return out


def _judged_answer(row: Mapping[str, Any]) -> JudgedAnswer:
    answer_id = row["answer_id"]
    if not isinstance(answer_id, str) or not DECLARED_ID.fullmatch(answer_id):
        raise ValueError(f"answer_id {answer_id!r} is not a declared id of at most 128 characters")
    labels = tuple(row["repeat_labels"])
    if not labels or not set(labels) <= JUDGE_LABELS:
        raise ValueError(f"repeat_labels are not each one of {', '.join(sorted(JUDGE_LABELS))}")
    cohort = row["cohort"]
    if not isinstance(cohort, str) or not cohort:
        raise ValueError(f"cohort {cohort!r} is not a cohort name")
    usd, budget = float(row["usd"]), float(row["budget_usd"])
    if not all(math.isfinite(x) and x >= 0 for x in (usd, budget)):
        raise ValueError("usd and budget_usd are not finite amounts")
    return JudgedAnswer(
        answer_id, str(row["item_id"]), cohort, str(row["judge"]), labels, usd, budget
    )


def human_majority(labels: Iterable[HumanLabel]) -> dict[str, str]:
    """answer id -> CORRECT or WRONG, the side most people voted for. Only labels whose
    labeler is a person count, each labeler's last label of an answer once; an answer
    whose people tie, or that no person voted on, has no majority."""
    votes: dict[str, dict[str, str]] = {}  # answer -> labeler -> vote
    for label in labels:
        vote = PERSON_VOTES.get(label.label)
        if label.labeler_kind == "person" and vote is not None:
            votes.setdefault(label.answer_id, {})[label.labeler] = vote
        elif label.labeler_kind == "person":
            votes.get(label.answer_id, {}).pop(label.labeler, None)
    out = {}
    for answer, by_labeler in votes.items():
        top = Counter(by_labeler.values()).most_common()
        if top and (len(top) == 1 or top[0][1] > top[1][1]):
            out[answer] = top[0][0]
    return out


def answer_label(repeat_labels: Sequence[str]) -> str:
    """An answer's judge label over its repeats: the majority of the repeats that decided
    (CORRECT or WRONG); UNDECIDED when none decided and one left it undecided; ERROR when
    every repeat errored."""
    decided = [label for label in repeat_labels if label in JUDGED]
    if decided:
        return majority_label(decided)
    return "UNDECIDED" if "UNDECIDED" in repeat_labels else "ERROR"


def _rate(k: int, n: int) -> float:
    return round(k / n, 4) if n else 0.0


def build_snapshot(
    judged: Sequence[JudgedAnswer],
    majority: Mapping[str, str],
    *,
    failure_limit: float,
    created_at: str,
) -> TrustSnapshot:
    """The judge measured against people's majority over the answers both hold. Raises
    SnapshotError for rows of two judges, an answer judged twice or once, and a broken
    share above `failure_limit`."""
    try:
        fp = rows_fingerprint(({"judge": j.judge} for j in judged), source="judgments")
    except MixedFingerprintError as e:
        raise SnapshotError(str(e)) from e
    seen = Counter(j.answer_id for j in judged)
    if twice := next((a for a, n in seen.items() if n > 1), None):
        raise SnapshotError(f"answer {twice} has {seen[twice]} judgments rows; one per answer")
    rows = [(j, majority[j.answer_id]) for j in judged if j.answer_id in majority]
    for j, _ in rows:
        if len(j.repeat_labels) < 2:
            raise SnapshotError(
                f"answer {j.answer_id} has {len(j.repeat_labels)} judge run; self-agreement "
                "needs --repeats 2 or more"
            )
    said = {j.answer_id: answer_label(j.repeat_labels) for j, _ in rows}
    usable = [(j, people) for j, people in rows if said[j.answer_id] != "ERROR"]
    broken = len(rows) - len(usable)
    if rows and broken / len(rows) > failure_limit:
        raise SnapshotError(
            f"broken {100 * broken / len(rows):.1f}% of labelled answers is above the failure "
            f"limit {100 * failure_limit:g}%; fix the judge run before measuring trust"
        )
    decided = [
        (said[j.answer_id], people) for j, people in usable if said[j.answer_id] != "UNDECIDED"
    ]
    agree = sum(judge == people for judge, people in decided)
    wrong = [said[j.answer_id] for j, people in usable if people == "WRONG"]
    caught = sum(label == "WRONG" for label in wrong)
    pos = [judge for judge, people in decided if people == "CORRECT"]
    neg = [judge for judge, people in decided if people == "WRONG"]
    tpr, fpr = _rate(pos.count("CORRECT"), len(pos)), _rate(neg.count("CORRECT"), len(neg))
    # Identical repeats are steady, a repeated abstention included: undecided_rate counts it.
    steady = sum(len(set(j.repeat_labels)) == 1 for j, _ in usable)
    usd, budget = sum(j.usd for j, _ in rows), sum(j.budget_usd for j, _ in rows)
    return TrustSnapshot(
        fingerprint=fp,
        labels=len(usable),
        labels_by_cohort=tuple(sorted(Counter(j.cohort for j, _ in usable).items())),
        agreement=_rate(agree, len(decided)),
        agreement_lower=wilson_lower(agree, len(decided)),
        wrong_recall=_rate(caught, len(wrong)),
        wrong_recall_lower=wilson_lower(caught, len(wrong)),
        undecided_rate=_rate(len(usable) - len(decided), len(usable)),
        self_agreement=_rate(steady, len(usable)),
        youden_j=round(tpr - fpr, 4),
        tpr=tpr,
        fpr=fpr,
        n_pos=len(pos),
        n_neg=len(neg),
        cost_ratio=round(usd / budget, 4) if budget else 0.0,
        judge_usd_per_item=round(usd / len(rows), 6) if rows else 0.0,
        alpha=None,
        coverage=1.0,
        coverage_by_tier=(),
        grounding_agreement=None,
        grounding_human_agreement=None,
        broken=broken,
        created_at=created_at,
    )


def snapshot_command(args: argparse.Namespace) -> int:
    """`--mode snapshot`: write the judge's trust snapshot to `--out`, and say whether it
    passes the thresholds. Exit 2, with nothing written, when the inputs cannot measure
    the judge."""
    try:
        thresholds = load_thresholds(args.trust_thresholds)
        if args.cohorts:
            thresholds = dataclasses.replace(
                thresholds, cohorts=tuple(c.strip() for c in args.cohorts.split(",") if c.strip())
            )
        # The local file first: a bad one is refused before a call to the server.
        judged = read_judgments(Path(args.judgments))
        majority = human_majority(_snapshot_labels(args))
        created_at = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        snapshot = build_snapshot(
            judged, majority, failure_limit=args.failure_limit, created_at=created_at
        )
        text = snapshot_json(snapshot)
    except (OSError, ValueError, httpx.HTTPError) as e:
        print(f"no trust snapshot: {e}", file=sys.stderr)
        return 2
    unjudged = len(majority.keys() - {j.answer_id for j in judged})
    if unjudged == 1:
        print("1 labelled answer has no judgment; it is not in the snapshot")
    elif unjudged:
        print(f"{unjudged} labelled answers have no judgment; they are not in the snapshot")
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(text, encoding="utf-8")
    ok, reasons = passes(snapshot, thresholds)
    state = "PASSING" if ok else "FAILING — " + "; ".join(reasons)
    print(f"trust snapshot {snapshot.fingerprint}: {state} -> {out}")
    return 0


def _snapshot_labels(args: argparse.Namespace) -> list[HumanLabel]:
    """People's labels from `--labels`, or read from Loom with `--labels-from loom`."""
    if args.labels_from != "loom":
        return read_labels(Path(args.labels))
    base_url, org = os.environ.get("LOOM_BASE_URL", ""), os.environ.get("LOOM_ORG", "")
    if not base_url or not org or not args.namespace:
        raise SnapshotError("--labels-from loom needs LOOM_BASE_URL, LOOM_ORG and --namespace")
    return loom_labels(
        base_url, os.environ.get("LOOM_API_KEY", ""), org, args.namespace, args.since
    )


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", s.lower()).strip()


def build_probes(
    data: list[dict[str, Any]], n: int, seed: int, *, categories: tuple[int, ...] = (1, 2, 3, 4)
) -> list[dict[str, Any]]:
    """`n` known-correct and `n` known-wrong probes, deterministic under
    `seed`. A wrong answer is another item's gold from the SAME category
    whose normalised text differs from the item's own gold (and from a
    trivially shared token like a bare year), so the label is wrong by
    construction and not by accident."""
    items: list[dict[str, Any]] = []
    for conv in data:
        for i, q in enumerate(conv.get("qa") or []):
            cat = int(q.get("category", 0))
            gold = gold_answer(q)
            if cat in categories and gold:
                items.append(
                    {
                        "sample_id": str(conv.get("sample_id", "")),
                        "question_index": i,
                        "category": cat,
                        "question": str(q.get("question", "")),
                        "gold": gold,
                    }
                )
    rng = random.Random(seed)
    rng.shuffle(items)
    chosen = items[:n]
    by_cat: dict[int, list[dict[str, Any]]] = {}
    for it in items:
        by_cat.setdefault(it["category"], []).append(it)
    probes: list[dict[str, Any]] = []
    for it in chosen:
        probes.append(
            {**it, "truth": "CORRECT", "generated": POSITIVE_SHAPE.format(gold=it["gold"])}
        )
        pool = [
            o
            for o in by_cat[it["category"]]
            if _norm(o["gold"]) != _norm(it["gold"])
            and _norm(o["gold"]) not in _norm(it["gold"])
            and _norm(it["gold"]) not in _norm(o["gold"])
        ]
        other = rng.choice(pool) if pool else None
        if other is None:
            continue
        probes.append(
            {
                **it,
                "truth": "WRONG",
                "generated": POSITIVE_SHAPE.format(gold=other["gold"]),
                "swapped_from": f"{other['sample_id']}:{other['question_index']}",
            }
        )
    return probes


def _unrelated(a: str, b: str) -> bool:
    """Neither normalised gold equals or contains the other."""
    na, nb = _norm(a), _norm(b)
    return na != nb and na not in nb and nb not in na


def _quotas(sizes: dict[Any, int], n: int) -> dict[Any, int]:
    """`n` split across strata in proportion to their sizes (largest remainder)."""
    total = sum(sizes.values())
    exact = {k: n * v / total for k, v in sizes.items()}
    out = {k: int(x) for k, x in exact.items()}
    for k in sorted(exact, key=lambda k: (out[k] - exact[k], str(k)))[: n - sum(out.values())]:
        out[k] += 1
    return out


def build_lme_probes(data: list[dict[str, Any]], n: int, seed: int) -> list[dict[str, Any]]:
    """`n` known-correct probes and up to `n` known-wrong ones from LongMemEval items,
    stratified by question type and abstention in the data's proportions, preference
    items left out. Known-correct is the gold in reader form, or for an abstention
    item (`_abs`) the abstention answer. Known-wrong is the gold of another item of
    the same type, never an abstention item's: those golds explain that the answer is
    missing, which the abstention judge accepts, so they would read as false positives."""
    items = [
        d
        for d in data
        if d["question_type"] not in LME_SKIPPED_TYPES and str(d.get("answer", "")).strip()
    ]
    strata: dict[tuple[str, bool], list[dict[str, Any]]] = {}
    answered: dict[str, list[dict[str, Any]]] = {}  # non-abstention items per type
    for d in items:
        abstention = "_abs" in str(d["question_id"])
        strata.setdefault((d["question_type"], abstention), []).append(d)
        if not abstention:
            answered.setdefault(d["question_type"], []).append(d)
    rng = random.Random(seed)
    quotas = _quotas({k: len(v) for k, v in strata.items()}, min(n, len(items)))
    chosen = []
    for key in sorted(strata):
        pool = sorted(strata[key], key=lambda d: str(d["question_id"]))
        chosen += rng.sample(pool, quotas[key])
    probes: list[dict[str, Any]] = []
    for d in chosen:
        qid, qtype, gold = str(d["question_id"]), d["question_type"], str(d["answer"])
        abstention = "_abs" in qid
        base = {
            "question_id": qid,
            "category": qtype,
            "question": str(d["question"]),
            "gold": gold,
            "abstention": abstention,
        }
        right = ABSTENTION_ANSWER if abstention else POSITIVE_SHAPE.format(gold=gold)
        probes.append({**base, "truth": "CORRECT", "generated": right})
        pool = [
            o
            for o in answered.get(qtype, [])
            if str(o["question_id"]) != qid and _unrelated(str(o["answer"]), gold)
        ]
        if pool:
            other = rng.choice(pool)
            probes.append(
                {
                    **base,
                    "truth": "WRONG",
                    "generated": POSITIVE_SHAPE.format(gold=str(other["answer"])),
                    "swapped_from": str(other["question_id"]),
                }
            )
    return probes


async def judge_lme_probes(
    client: httpx.AsyncClient,
    probes: list[dict[str, Any]],
    judge_model: str,
    *,
    concurrency: int = 8,
    api_key: str = "",
) -> dict[str, Any]:
    """Label every probe with LongMemEval's official judge; returns its token usage."""
    from bench.longmemeval import _llm_judge

    usage: dict[str, Any] = {"tin": 0, "tout": 0, "calls": 0, "per_call": []}
    sem = asyncio.Semaphore(max(1, concurrency))

    async def one(p: dict[str, Any]) -> None:
        call_usage = {"tin": 0, "tout": 0, "calls": 0}
        async with sem:
            label, raw = await _llm_judge(
                client,
                p["question"],
                p["gold"],
                p["generated"],
                judge_model,
                api_key,
                p["category"],
                p["abstention"],
                call_usage,
            )
        usage["tin"] += call_usage["tin"]
        usage["tout"] += call_usage["tout"]
        usage["calls"] += call_usage["calls"]
        if call_usage["calls"]:
            usage["per_call"].append((call_usage["tin"], call_usage["tout"]))
        p["label"] = label or "ERROR"
        if label is None:
            p["error"] = raw[:120]

    await asyncio.gather(*(one(p) for p in probes))
    return usage


def summarize(probes: list[dict[str, Any]], judge_model: str) -> dict[str, Any]:
    """TPR = judged CORRECT among known-correct; FPR = judged CORRECT among
    known-wrong; errors (unparseable replies) are excluded from both."""
    pos = [p for p in probes if p["truth"] == "CORRECT" and p.get("label") in ("CORRECT", "WRONG")]
    neg = [p for p in probes if p["truth"] == "WRONG" and p.get("label") in ("CORRECT", "WRONG")]
    tp = sum(p["label"] == "CORRECT" for p in pos)
    fp = sum(p["label"] == "CORRECT" for p in neg)
    tpr = tp / len(pos) if pos else 0.0
    fpr = fp / len(neg) if neg else 0.0
    by_cat: dict[str, dict[str, Any]] = {}
    for p in pos + neg:
        c = by_cat.setdefault(str(p["category"]), {"pos": 0, "tp": 0, "neg": 0, "fp": 0})
        if p["truth"] == "CORRECT":
            c["pos"] += 1
            c["tp"] += p["label"] == "CORRECT"
        else:
            c["neg"] += 1
            c["fp"] += p["label"] == "CORRECT"
    for c in by_cat.values():
        c["tpr"] = round(c["tp"] / c["pos"], 3) if c["pos"] else None
        c["fpr"] = round(c["fp"] / c["neg"], 3) if c["neg"] else None
    return {
        "judge_model": judge_model,
        "tpr": round(tpr, 4),
        "fpr": round(fpr, 4),
        "youden": round(tpr - fpr, 4),
        "n_pos": len(pos),
        "n_neg": len(neg),
        "errors": sum(1 for p in probes if p.get("label") not in ("CORRECT", "WRONG")),
        "by_category": by_cat,
        "false_negatives": [
            {"question": p["question"], "gold": p["gold"], "generated": p["generated"]}
            for p in pos
            if p["label"] == "WRONG"
        ][:10],
        "false_positives": [
            {"question": p["question"], "gold": p["gold"], "generated": p["generated"]}
            for p in neg
            if p["label"] == "CORRECT"
        ][:10],
    }


async def run(args: argparse.Namespace) -> int:
    harness = getattr(args, "harness", "locomo")  # a Namespace built before the flag
    lme = harness == "longmemeval"
    if not args.judge_model and lme:
        from bench.longmemeval import _DEFAULT_JUDGE_MODEL as _LME_JUDGE_MODEL

        args.judge_model = _LME_JUDGE_MODEL
    elif not args.judge_model:
        args.judge_model = _DEFAULT_JUDGE_MODEL
    api_key = os.environ.get("BENCH_OPENAI_API_KEY") or os.environ.get("OPENAI_API_KEY", "")
    if args.judge_model.startswith("claude"):
        if not os.environ.get("ANTHROPIC_API_KEY"):
            print("ANTHROPIC_API_KEY is required for a claude judge", file=sys.stderr)
            return 2
    elif not api_key:
        print("OPENAI_API_KEY is required for the judge", file=sys.stderr)
        return 2
    data = json.loads(Path(args.dataset).read_text())
    if lme:
        probes = build_lme_probes(data, int(args.n), int(args.seed))
        async with httpx.AsyncClient() as client:
            usage = await judge_lme_probes(
                client, probes, args.judge_model, concurrency=int(args.concurrency), api_key=api_key
            )
        return _write(args, probes, usage, harness, "another item's gold of the same type")
    probes = build_probes(data, int(args.n), int(args.seed))
    usage = {"tin": 0, "tout": 0, "calls": 0}
    sem = asyncio.Semaphore(max(1, int(args.concurrency)))
    async with httpx.AsyncClient() as client:

        async def _one(p: dict[str, Any]) -> None:
            async with sem:
                try:
                    p["label"], _ = await judge_label(
                        client,
                        args.judge_model,
                        api_key,
                        category=p["category"],
                        question=p["question"],
                        gold=p["gold"],
                        generated=p["generated"],
                        usage=usage,
                    )
                except (httpx.HTTPError, KeyError, IndexError, ValueError) as e:
                    p["label"] = "ERROR"
                    p["error"] = str(e)[:120]

        await asyncio.gather(*(_one(p) for p in probes))
    return _write(args, probes, usage, harness, "another item's gold from the same category")


def _write(
    args: argparse.Namespace,
    probes: list[dict[str, Any]],
    usage: Mapping[str, Any],
    harness: str,
    negative_construction: str,
) -> int:
    summary = summarize(probes, args.judge_model)
    summary.update(
        {
            "dataset": str(args.dataset),
            "harness": harness,
            "seed": int(args.seed),
            "positive_shape": POSITIVE_SHAPE,
            "negative_construction": negative_construction,
            "judge_tokens_in": usage["tin"],
            "judge_tokens_out": usage["tout"],
            "judge_calls": usage["calls"],
        }
    )
    if args.probes_out:
        Path(args.probes_out).write_text("\n".join(json.dumps(p) for p in probes) + "\n")
    if not summary["n_pos"] or not summary["n_neg"]:
        # TPR 0 / FPR 0 from zero judged probes reads as a calibration (J = 0);
        # write none, so no gate picks it up.
        print(
            f"no calibration: {summary['n_pos']} known-correct and {summary['n_neg']} "
            f"known-wrong probes judged ({summary['errors']} errors); {args.out} not written",
            file=sys.stderr,
        )
        return 1
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(summary, indent=1))
    print(
        f"judge {args.judge_model}: TPR {summary['tpr']} ({summary['n_pos']} known-correct)  "
        f"FPR {summary['fpr']} ({summary['n_neg']} known-wrong)  J {summary['youden']}  "
        f"errors {summary['errors']}  → {out}"
    )
    for cat, c in sorted(summary["by_category"].items()):
        print(f"  category {cat}: TPR {c['tpr']} ({c['pos']})  FPR {c['fpr']} ({c['neg']})")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    p = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    p.add_argument(
        "--mode",
        choices=["probes", "snapshot"],
        default="probes",
        help="probes: the judge's TPR and FPR on answers of known truth; snapshot: the "
        "judge's trust snapshot from people's labels",
    )
    p.add_argument(
        "--harness",
        choices=["locomo", "longmemeval"],
        default="locomo",
        help="whose golds and judge prompt the probes use",
    )
    p.add_argument(
        "--labels-from",
        choices=["dataset", "loom"],
        default="dataset",
        help="dataset: calibrate on the dataset's golds; loom: export people's answer labels",
    )
    p.add_argument("--dataset", help="locomo10.json, or the LongMemEval JSON with --harness")
    p.add_argument("--namespace", default="", help="with --labels-from loom: whose answers")
    p.add_argument(
        "--since",
        default="",
        help="with --labels-from loom: answers finished on or after this ISO date "
        "(default: the server's 30 days)",
    )
    p.add_argument("--labels-out", default="bench/out/answer_labels.jsonl")
    p.add_argument("--judgments", default="", help="snapshot: the judge's JudgedAnswer lines")
    p.add_argument("--labels", default="", help="snapshot: people's labels as HumanLabel lines")
    p.add_argument(
        "--cohorts",
        default="",
        help="snapshot: the main cohorts the pass check reads, comma-separated (default: the "
        "thresholds' cohorts, else every cohort present)",
    )
    p.add_argument(
        "--failure-limit",
        type=float,
        default=DEFAULT_FAILURE_LIMIT,
        help="snapshot: the largest share of labelled answers the judge may fail to judge",
    )
    p.add_argument(
        "--trust-thresholds",
        default="",
        help="snapshot: a JSON file of the figures the snapshot must reach; '' = the defaults",
    )
    p.add_argument("--n", type=int, default=100, help="known-correct probes (and as many wrong)")
    p.add_argument("--seed", type=int, default=7)
    p.add_argument("--judge-model", default="", help="default: the harness's own judge model")
    p.add_argument("--concurrency", type=int, default=8)
    p.add_argument(
        "--out", default="", help="default bench/judge_calibration.json; required by snapshot"
    )
    p.add_argument("--probes-out", default="", help="write every probe + label as JSONL")
    args = p.parse_args(argv)
    if args.mode == "snapshot":
        if not args.judgments or not args.out:
            p.error("--mode snapshot needs --judgments and --out")
        if (args.labels_from == "loom") == bool(args.labels):
            p.error("--mode snapshot needs one of --labels and --labels-from loom")
        return snapshot_command(args)
    if args.labels_from == "loom":
        return export_loom_labels(args)
    if not args.dataset:
        p.error("--dataset is required unless --labels-from loom")
    args.out = args.out or "bench/judge_calibration.json"
    return asyncio.run(run(args))


if __name__ == "__main__":
    raise SystemExit(main())
