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
reaches the snapshot or the output. Judgments of the claim verifier's cascade also need its
`--spec` and `--scoring`: the snapshot then reads only the labelled answers its held-out
half keeps, records its risk level, and measures its coverage and, when it has a
grounding checker, the checker's agreement with the verifier and with people.

`--mode online-judge` grades an operator-kept labelled set with the server's online answer
judge (`server/assistant/app/answer_judge.py`) through the same `answer_judge.grade` the
server's worker calls, with the judge model's own client and no fallback, and writes its
`JudgedAnswer` lines, which `--mode snapshot` turns into that judge's trust snapshot. Each
`--answers` line is one answer: `answer_id`, `cohort`, `question`, `answer` and `evidence`,
the excerpts of the items it cited first, in the shape and within the bounds the server
builds for a live answer. It prints the judge's fingerprint first, spends nothing without
`--paid`, and with it needs `--max-spend-usd`; no question, answer or evidence text reaches
its output.

`--mode thresholds` chooses the claim verifier's abstention thresholds from a run of it
with `--record-confidence` over people's labels, at the risk level `--alpha` (or the
scoring file's) with the scoring file's `delta`, by fixed-sequence testing, on the
labelled answers outside the scoring file's held-out half, the ones that run judged. An
answer whose first repeat erred gives no point, and a share of them above
`--failure-limit` is refused. Its `--spec` and `--scoring` must describe the run's judge.
It writes the scoring file with them, which changes the judge's fingerprint: judge the
held-out answers with it (`claim_verifier.py run --held-out`), then measure the snapshot.

    python bench/judge_calibration.py --dataset bench/datasets/locomo10.json \\
        --n 100 --judge-model gpt-4.1 --out bench/judge_calibration.json
    python bench/judge_calibration.py --labels-from loom --namespace support \\
        --since <date> --labels-out bench/out/answer_labels.jsonl
    python bench/judge_calibration.py --mode snapshot --judgments judgments.jsonl \\
        --labels bench/out/answer_labels.jsonl --out bench/out/trust_snapshot.json
    python bench/judge_calibration.py --mode thresholds --judgments confidences.jsonl \\
        --labels bench/out/answer_labels.jsonl --spec spec.json --scoring scoring.json \\
        --scoring-out bench/out/scoring.json --alpha 0.1
    python bench/judge_calibration.py --mode online-judge --answers answers.jsonl \\
        --judge-model <model> --repeats 2 --paid --max-spend-usd 20 \\
        --out bench/out/judgments.jsonl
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
from collections.abc import Collection, Iterable, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, get_args

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from bench._gate import (
    DEFAULT_FAILURE_LIMIT,
    MixedFingerprintError,
    load_thresholds,
    majority_label,
    rows_fingerprint,
)
from bench._http import post_json
from bench.agent_loop import SpendLedger
from bench.locomo_qa import _DEFAULT_JUDGE_MODEL, gold_answer, judge_label
from server.assistant.app import answer_judge
from server.core.naming import DECLARED_ID
from server.llm.client import get_llm_client_without_fallback, provider_key_missing
from server.observability import cost_accumulator
from server.observability.judge_trust import (
    TIERS,
    TrustSnapshot,
    fingerprint,
    passes,
    snapshot_json,
    tier_coverage,
)
from server.settings import settings
from server.settings.catalog import LLM_MAX_TOKENS, AssistantSettings
from server.tracker.domain.test_signal import wilson_lower

if TYPE_CHECKING:
    from bench.claim_verifier import Holdout, Scoring, VerifierSpec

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
# The thresholds `--mode thresholds` tests, walked down from the first.
DEFAULT_GRID = (1.0, 0.95, 0.9, 0.85, 0.8, 0.75, 0.7, 0.65, 0.6, 0.55, 0.5)
# Fewer answers kept than this at a threshold fail its test: a bound on a few is not one.
DEFAULT_MIN_KEPT = 30
# The keys of one --answers line of --mode online-judge.
ANSWER_KEYS = ("answer_id", "cohort", "question", "answer", "evidence")
# The online judge's label -> its repeat's label, as people's labels vote (PERSON_VOTES).
ONLINE_REPEAT_LABELS = {**PERSON_VOTES, "unknown": "UNDECIDED"}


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
    read, and the pseudonyms' key only for this call. ValueError for a page that is not a
    labels page (an error object, a list)."""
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
            try:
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
            except (KeyError, TypeError, AttributeError) as e:
                raise ValueError(
                    f"assistant.feedback.list answered a page with no labels to read "
                    f"({type(e).__name__}: {e})"
                ) from None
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
    # A cascade judge's rows only: operative claims by the tier that decided them; on a
    # full cascade, the claims the checker supported that the verifier also decided and
    # how many it verified; whether the checker supported every operative claim.
    tiers: Mapping[str, int] | None = None
    grounding: tuple[int, int] | None = None
    checker_supported: bool = False


@dataclasses.dataclass(frozen=True, slots=True)
class Cascade:
    """What a cascade judge's configuration says about measuring it."""

    alpha: float | None  # its recorded risk level
    holdout: Holdout | None  # the answers that measure trust
    checker: bool  # it has a grounding checker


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
    checker_supported = row.get("checker_supported", False)
    if not isinstance(checker_supported, bool):
        raise ValueError(f"checker_supported {checker_supported!r} is not true or false")
    return JudgedAnswer(
        answer_id,
        str(row["item_id"]),
        cohort,
        str(row["judge"]),
        labels,
        usd,
        budget,
        tiers=_tier_counts(row.get("tiers")),
        grounding=_grounding(row.get("grounding")),
        checker_supported=checker_supported,
    )


def _count(value: Any, what: str) -> int:
    if type(value) is not int or value < 0:
        raise ValueError(f"{what} {value!r} is not a count")
    return value


def _tier_counts(value: Any) -> Mapping[str, int] | None:
    if value is None:
        return None
    if not isinstance(value, dict) or not set(value) <= set(TIERS):
        raise ValueError(f"tiers are not counts by tier, each one of {', '.join(TIERS)}")
    return {t: _count(n, f"tiers {t}") for t, n in value.items()}


def _grounding(value: Any) -> tuple[int, int] | None:
    if value is None:
        return None
    if not isinstance(value, dict):
        raise ValueError("grounding is not {checked, agreed}")
    checked, agreed = (_count(value.get(k), f"grounding {k}") for k in ("checked", "agreed"))
    if agreed > checked:
        raise ValueError(f"grounding agreed {agreed} is above checked {checked}")
    return checked, agreed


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


def _rate(k: int, n: int) -> float:
    return round(k / n, 4) if n else 0.0


def build_snapshot(
    judged: Sequence[JudgedAnswer],
    majority: Mapping[str, str],
    *,
    failure_limit: float,
    created_at: str,
    cascade: Cascade | None = None,
) -> TrustSnapshot:
    """The judge measured against people's majority over the answers both hold. Raises
    SnapshotError for rows of two judges, an answer judged twice or once, and a broken
    share above `failure_limit`. A cascade judge's snapshot records its risk level and
    coverage; with a grounding checker it needs full-cascade rows, which give the
    checker's agreement with the verifier and with people."""
    fp = _one_judge(judged)
    rows = [(j, majority[j.answer_id]) for j in judged if j.answer_id in majority]
    for j, _ in rows:
        if len(j.repeat_labels) < 2:
            raise SnapshotError(
                f"answer {j.answer_id} has {len(j.repeat_labels)} judge run; self-agreement "
                "needs --repeats 2 or more"
            )
    # The label the gate scores: the majority label over the repeats.
    said = {j.answer_id: majority_label(j.repeat_labels) for j, _ in rows}
    usable = [(j, people) for j, people in rows if said[j.answer_id] != "ERROR"]
    broken = len(rows) - len(usable)
    _within_failure_limit(broken, len(rows), failure_limit, before="measuring trust")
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
    coverage, by_tier = tier_coverage(j.tiers for j, _ in usable if j.tiers is not None)
    grounding_agreement = grounding_human_agreement = None
    if cascade is not None and cascade.checker:
        if any(j.grounding is None for j, _ in usable):
            raise SnapshotError(
                "the judge has a grounding checker; measure the snapshot on a --full-cascade run"
            )
        checked = sum(j.grounding[0] for j, _ in usable if j.grounding)
        agreed = sum(j.grounding[1] for j, _ in usable if j.grounding)
        grounding_agreement = _rate(agreed, checked) if checked else None
        supported = [people for j, people in usable if j.checker_supported]
        if supported:
            grounding_human_agreement = _rate(supported.count("CORRECT"), len(supported))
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
        alpha=None if cascade is None else cascade.alpha,
        coverage=coverage,
        coverage_by_tier=by_tier,
        grounding_agreement=grounding_agreement,
        grounding_human_agreement=grounding_human_agreement,
        broken=broken,
        created_at=created_at,
    )


def cascade_of(args: argparse.Namespace, judged: Sequence[JudgedAnswer]) -> Cascade | None:
    """The cascade judge `--spec` and `--scoring` describe, None without them. Raises
    SnapshotError when rows of a cascade judge come without them, when one comes without
    the other, or when they describe another fingerprint than the rows'."""
    if not args.spec and not args.scoring:
        if any(j.tiers is not None for j in judged):
            raise SnapshotError(
                "the judgments are a cascade judge's: pass its --spec and --scoring, so the "
                "held-out half and the checker rule apply"
            )
        return None
    if not (args.spec and args.scoring):
        raise SnapshotError("pass --spec and --scoring together: the judge's configuration")
    spec, scoring = described_judge(args, _one_judge(judged))
    return Cascade(scoring.alpha, scoring.holdout, bool(spec.grounding_checker))


def described_judge(args: argparse.Namespace, judged: str) -> tuple[VerifierSpec, Scoring]:
    """The claim verifier's spec and scoring file, `--spec` and `--scoring`. Raises
    SnapshotError when they describe another judge than `judged`, the rows' fingerprint."""
    from bench import claim_verifier as cv

    spec = cv.load_spec(Path(args.spec))
    config, scoring = cv.judge_config(spec, Path(args.scoring))
    if judged != (described := fingerprint(config)):
        raise SnapshotError(
            f"the judgments were judged by {judged}; --spec and --scoring describe {described}"
        )
    return spec, scoring


def _one_judge(judged: Sequence[JudgedAnswer]) -> str:
    return _one_fingerprint(
        [{"answer_id": j.answer_id, "judge": j.judge} for j in judged], source="judgments"
    )


def _one_fingerprint(rows: Sequence[Mapping[str, Any]], *, source: str) -> str:
    """The one judge of judgments rows, each an answer's. Raises SnapshotError for rows of
    two judges, and for an answer with two rows."""
    try:
        judge = rows_fingerprint(rows, source=source)
    except MixedFingerprintError as e:
        raise SnapshotError(str(e)) from e
    seen = Counter(r["answer_id"] for r in rows)
    if twice := next((a for a, n in seen.items() if n > 1), None):
        raise SnapshotError(f"answer {twice} has {seen[twice]} judgments rows; one per answer")
    return judge


def _within_failure_limit(broken: int, labelled: int, failure_limit: float, *, before: str) -> None:
    """Raises SnapshotError when `broken` of `labelled` answers is a share above
    `failure_limit`."""
    if labelled and broken / labelled > failure_limit:
        raise SnapshotError(
            f"broken {100 * broken / labelled:.1f}% of labelled answers is above the failure "
            f"limit {100 * failure_limit:g}%; fix the judge run before {before}"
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
        cascade = cascade_of(args, judged)
        majority = human_majority(_snapshot_labels(args))
        if cascade is not None and cascade.holdout is not None:
            majority = {a: m for a, m in majority.items() if cascade.holdout.holds_out(a)}
        created_at = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        snapshot = build_snapshot(
            judged,
            majority,
            failure_limit=args.failure_limit,
            created_at=created_at,
            cascade=cascade,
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


@dataclasses.dataclass(frozen=True, slots=True)
class AnswerCase:
    """One --answers line: an answer people labelled, with what the online judge reads
    beside it. The file is the operator's, kept outside Loom and never committed."""

    answer_id: str  # the answer's run id when Loom answered it
    cohort: str
    question: str = dataclasses.field(repr=False)
    answer: str = dataclasses.field(repr=False)
    evidence: tuple[str, ...] = dataclasses.field(repr=False)


def read_answers(path: Path) -> list[AnswerCase]:
    """The cases of an --answers file, one JSON object a line. Raises ValueError naming
    the line of one that is not an object of exactly the five keys, whose `answer_id` is
    not a declared id or repeats an earlier line's, whose cohort is empty, or whose
    evidence is not a list of non-empty strings within the online judge's bounds (at most
    `excerpts` items of at most `excerpt_chars` characters)."""
    bounds = answer_judge.user_template()
    seen: set[str] = set()
    out: list[AnswerCase] = []
    for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        if not line.strip():
            continue
        try:
            case = _answer_case(json.loads(line), bounds)
        except ValueError as e:
            raise ValueError(f"{path.name}:{n}: {e}") from e
        if case.answer_id in seen:
            raise ValueError(f"{path.name}:{n}: answer_id {case.answer_id} is repeated")
        seen.add(case.answer_id)
        out.append(case)
    return out


def _answer_case(row: Any, bounds: Mapping[str, Any]) -> AnswerCase:
    if not isinstance(row, dict) or sorted(row) != sorted(ANSWER_KEYS):
        raise ValueError(f"not an object of the keys {', '.join(ANSWER_KEYS)}")
    answer_id, cohort, question, answer, evidence = (row[k] for k in ANSWER_KEYS)
    if not isinstance(answer_id, str) or not DECLARED_ID.fullmatch(answer_id):
        raise ValueError(f"answer_id {answer_id!r} is not a declared id of at most 128 characters")
    if not isinstance(cohort, str) or not cohort.strip():
        raise ValueError("cohort is empty")
    if not isinstance(question, str) or not isinstance(answer, str):
        raise ValueError("question and answer are not strings")
    if not isinstance(evidence, list) or not all(isinstance(e, str) and e for e in evidence):
        raise ValueError("evidence is not a list of non-empty strings")
    if len(evidence) > bounds["excerpts"]:
        raise ValueError(f"evidence has {len(evidence)} items; at most {bounds['excerpts']}")
    if (longest := max(map(len, evidence), default=0)) > bounds["excerpt_chars"]:
        raise ValueError(
            f"an evidence item has {longest} characters; at most {bounds['excerpt_chars']}"
        )
    return AnswerCase(answer_id, cohort, question, answer, tuple(evidence))


def case_budget_usd(
    model: str, *, max_input_tokens: int, max_output_tokens: int, repeats: int
) -> float:
    """The most one case can cost: every call of every repeat at both budgets."""
    per_call = cost_accumulator.turn_cost_usd(
        model, input_tokens=max_input_tokens, output_tokens=max_output_tokens
    )
    return repeats * len(answer_judge.CRITERIA) * per_call


async def judge_answers(
    cases: Sequence[AnswerCase],
    *,
    model: str,
    max_input_tokens: int,
    max_output_tokens: int,
    repeats: int,
    concurrency: int,
    ledger: SpendLedger,
) -> tuple[list[JudgedAnswer], int, int]:
    """(each judged case's row, the cases too large, the cases the spend cap cut). Every
    repeat grades through `answer_judge.grade`, the server worker's own path, with the
    model's client alone, sending `max_output_tokens` and asking for a JSON object, so the
    rows' fingerprint is the server judge's at these budgets. A case reserves the most it
    can cost before its first call; one the ledger refuses is left unjudged. A case over
    `max_input_tokens` costs no call, and a repeat whose call failed is ERROR."""
    judge = fingerprint(answer_judge.config_for(model, max_input_tokens, max_output_tokens))
    budget = case_budget_usd(
        model,
        max_input_tokens=max_input_tokens,
        max_output_tokens=max_output_tokens,
        repeats=repeats,
    )
    client = get_llm_client_without_fallback(model)
    slots = asyncio.Semaphore(max(1, concurrency))

    async def complete(system: str, user: str) -> str:
        out = await client.complete(
            system, user, max_tokens=max_output_tokens, response_format={"type": "json_object"}
        )
        return getattr(out, "text", "") or ""

    async def one(case: AnswerCase) -> JudgedAnswer | str:
        # Reserved before the first await, so the cap cuts the latest cases.
        if not ledger.reserve(case.answer_id, budget):
            return "cut"
        async with slots:
            spend = cost_accumulator.begin_op()
            labels: list[str] = []
            for _ in range(repeats):
                try:
                    verdicts = await answer_judge.grade(
                        complete,
                        case.question,
                        case.answer,
                        case.evidence,
                        max_input_tokens=max_input_tokens,
                    )
                except Exception:  # noqa: BLE001 — a failed call is that repeat's ERROR
                    labels.append("ERROR")
                    continue
                if verdicts is None:  # over the input budget: no call, on any repeat
                    break
                labels.append(ONLINE_REPEAT_LABELS[answer_judge.scoring_label(verdicts)])
        ledger.settle(case.answer_id, spend.cost_usd)
        if len(labels) < repeats:
            return "too_large"
        return JudgedAnswer(
            case.answer_id,
            case.answer_id,
            case.cohort,
            judge,
            tuple(labels),
            round(spend.cost_usd, 6),
            round(budget, 6),
        )

    results = await asyncio.gather(*(one(c) for c in cases))
    rows = [r for r in results if isinstance(r, JudgedAnswer)]
    return rows, results.count("too_large"), results.count("cut")


def _judged_line(j: JudgedAnswer) -> str:
    return json.dumps(
        {
            "answer_id": j.answer_id,
            "item_id": j.item_id,
            "cohort": j.cohort,
            "judge": j.judge,
            "repeat_labels": list(j.repeat_labels),
            "usd": j.usd,
            "budget_usd": j.budget_usd,
        },
        sort_keys=True,
    )


async def online_judge_command(args: argparse.Namespace) -> int:
    """`--mode online-judge`: print the judge's fingerprint, then spend nothing without
    `--paid`. With it, every refusal is printed before any model call and exits 2; then
    each case is judged and its row written to `--out`."""
    try:
        cases = read_answers(Path(args.answers))
    except (OSError, ValueError) as e:
        print(f"no judgments: {e}", file=sys.stderr)
        return 2
    model = args.judge_model
    judge = fingerprint(
        answer_judge.config_for(model, args.max_input_tokens, args.max_output_tokens)
    )
    print(f"judge {judge}")
    # The snapshot reports what judging cost.
    if not cost_accumulator.is_priced(model):
        print(
            f"model {model} has no price in the price table; the spend cap cannot hold",
            file=sys.stderr,
        )
        return 2
    budget = case_budget_usd(
        model,
        max_input_tokens=args.max_input_tokens,
        max_output_tokens=args.max_output_tokens,
        repeats=args.repeats,
    )
    high = budget * len(cases)
    calls = len(cases) * len(answer_judge.CRITERIA) * args.repeats
    if not args.paid:
        print(
            f"online-judge: dry; {len(cases)} answers x {len(answer_judge.CRITERIA)} criteria x "
            f"{args.repeats} repeats = {calls} calls, at most ${high:,.2f}; add --paid "
            "--max-spend-usd USD to spend"
        )
        return 0
    refusals = []
    if args.max_spend_usd is None:
        refusals.append("--paid needs --max-spend-usd")
    elif high > args.max_spend_usd:
        refusals.append(
            f"the high estimate ${high:,.2f} is above --max-spend-usd ${args.max_spend_usd:,.2f}"
        )
    provider = settings.provider_of(model)
    # Without its key the client would be the fake stand-in.
    if provider_key_missing(provider):
        refusals.append(f"model {model} runs on {provider} and its API key is not set")
    if refusals:
        print("\n".join(refusals), file=sys.stderr)
        return 2
    ledger = SpendLedger(args.max_spend_usd)
    rows, too_large, cut = await judge_answers(
        cases,
        model=model,
        max_input_tokens=args.max_input_tokens,
        max_output_tokens=args.max_output_tokens,
        repeats=args.repeats,
        concurrency=args.concurrency,
        ledger=ledger,
    )
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text("".join(_judged_line(j) + "\n" for j in rows), encoding="utf-8")
    print(
        f"online-judge: {len(rows)} answers judged, {too_large} over --max-input-tokens, "
        f"{cut} cut by the spend cap; ${ledger.spent:,.4f} of ${ledger.cap:,.2f} -> {out}"
    )
    return 0


def binom_cdf(k: int, n: int, p: float) -> float:
    """P(X <= k) for X ~ Binomial(n, p): each term's log from math.lgamma, summed."""
    if k < 0:
        return 0.0
    if k >= n or p <= 0:
        return 1.0
    if p >= 1:
        return 0.0
    log_p, log_q, head = math.log(p), math.log1p(-p), math.lgamma(n + 1)
    terms = (
        head - math.lgamma(i + 1) - math.lgamma(n - i + 1) + i * log_p + (n - i) * log_q
        for i in range(k + 1)
    )
    return min(1.0, sum(math.exp(t) for t in terms))


def choose_threshold(
    points: Sequence[tuple[float, bool]],
    *,
    alpha: float,
    delta: float,
    grid: Sequence[float],
    min_kept: int,
) -> float | None:
    """The lowest threshold a fixed-sequence test accepts, over (answer confidence,
    whether the tier's label agrees with people) points: P(risk <= alpha) >= 1 - delta for
    the answers kept at or above it. Walking `grid` down, a threshold is accepted when at
    least `min_kept` points are kept and so few of them disagree that a risk above alpha
    would give that few with probability at most delta. The walk stops at the first it
    does not accept, since testing on past it loses the guarantee; None when that is the
    first."""
    chosen = None
    for threshold in sorted(set(grid), reverse=True):
        kept = [agrees for confidence, agrees in points if confidence >= threshold]
        if len(kept) < min_kept or binom_cdf(kept.count(False), len(kept), alpha) > delta:
            break
        chosen = threshold
    return chosen


def tier_label(
    claims: Sequence[Mapping[str, Any]], tier: str, decided: Collection[str]
) -> tuple[str, float] | None:
    """An answer's label by one tier's decisions alone on the operative claims of its
    first repeat, and its confidence, the lowest of theirs; None when the tier did not
    decide each of them, with an outcome in `decided` (it erred, or never ran)."""
    outcomes: list[tuple[str, float]] = []
    for claim in claims:
        if claim["repeat"] != 0 or claim["role"] != "operative":
            continue
        said = next((t for t in claim.get("tier_outcomes", ()) if t["tier"] == tier), None)
        if said is None or said["outcome"] not in decided or said["confidence"] is None:
            return None
        outcomes.append((said["outcome"], float(said["confidence"])))
    if not outcomes:
        return None
    label = "CORRECT" if all(o == "verified" for o, _ in outcomes) else "WRONG"
    return label, min(c for _, c in outcomes)


def _is_tier_outcome(value: Any) -> bool:
    """Whether a claim's tier outcome is a tier, an outcome and a confidence, a finite
    number or null."""
    if not isinstance(value, dict) or "confidence" not in value:
        return False
    confidence = value["confidence"]
    number = type(confidence) in (int, float) and math.isfinite(confidence)
    return (
        isinstance(value.get("tier"), str)
        and isinstance(value.get("outcome"), str)
        and (confidence is None or number)
    )


def _is_confidence_claim(value: Any) -> bool:
    """Whether a confidence row's claim holds what `tier_label` reads: its repeat, its role
    and, when it has them, its tier outcomes."""
    if not isinstance(value, dict):
        return False
    outcomes = value.get("tier_outcomes", [])
    return (
        type(value.get("repeat")) is int
        and isinstance(value.get("role"), str)
        and isinstance(outcomes, list)
        and all(map(_is_tier_outcome, outcomes))
    )


def read_confidences(path: Path) -> tuple[str, list[dict[str, Any]]]:
    """The judge and the rows of a claim verifier run with `--record-confidence`. Raises
    SnapshotError for a row or claim it cannot read, rows of two judges, an answer twice,
    or rows that hold no tier's confidence."""
    rows = []
    for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except ValueError as e:
            raise SnapshotError(f"{path.name}:{n}: {e}") from e
        if not (
            isinstance(row, dict)
            and isinstance(row.get("answer_id"), str)
            and isinstance(row.get("repeat_labels"), list)
            and row["repeat_labels"]
            and isinstance(row.get("claims"), list)
            and all(map(_is_confidence_claim, row["claims"]))
        ):
            raise SnapshotError(
                f"{path.name}:{n}: a row has a string answer_id, its repeat_labels and its "
                "claims, each with its repeat, role and tier outcomes"
            )
        rows.append(row)
    judged = _one_fingerprint(rows, source=path.name)
    if not any("tier_outcomes" in c for r in rows for c in r["claims"]):
        raise SnapshotError(
            f"{path.name} holds no tier's confidence; judge the labelled answers with "
            "claim_verifier.py run --record-confidence"
        )
    return judged, rows


def calibration_answers(
    rows: Sequence[Mapping[str, Any]],
    majority: Mapping[str, str],
    holdout: Holdout,
    *,
    failure_limit: float,
) -> list[tuple[Sequence[Mapping[str, Any]], str]]:
    """The claims and people's majority of each answer that chooses thresholds: labelled,
    outside the held-out half, and with a first repeat, the one a tier's label reads, that
    did not err. An answer cut short by its budget holds only the claims decided before
    the cut, so its label would read a part as the whole. Raises SnapshotError when the
    share that erred is above `failure_limit`."""
    labelled = [
        r for r in rows if r["answer_id"] in majority and not holdout.holds_out(r["answer_id"])
    ]
    usable = [r for r in labelled if r["repeat_labels"][0] != "ERROR"]
    _within_failure_limit(
        len(labelled) - len(usable), len(labelled), failure_limit, before="choosing thresholds"
    )
    return [(r["claims"], majority[r["answer_id"]]) for r in usable]


def thresholds_command(args: argparse.Namespace) -> int:
    """`--mode thresholds`: each abstaining tier's threshold at the risk level, from a
    confidence run of the judge `--spec` and `--scoring` describe over the labelled
    answers outside the held-out half, written into the scoring file `--scoring-out`. Exit
    2 when the inputs cannot choose them, and 1, with nothing written, when no tier decides
    at the risk level and the judge has no checker."""
    from bench import claim_verifier as cv

    try:
        judged, rows = read_confidences(Path(args.judgments))
        spec, scoring = described_judge(args, judged)
        alpha = scoring.alpha if args.alpha is None else args.alpha
        if alpha is None:
            raise SnapshotError("no risk level: pass --alpha, or set alpha in the scoring file")
        if (holdout := scoring.holdout) is None:
            raise SnapshotError(
                f"{args.scoring} has no held-out half; set its holdout (seed, share) before "
                "the confidence run"
            )
        majority = human_majority(_snapshot_labels(args))
        calibration = calibration_answers(rows, majority, holdout, failure_limit=args.failure_limit)
    except (OSError, ValueError, httpx.HTTPError) as e:
        print(f"no thresholds: {e}", file=sys.stderr)
        return 2
    ran = {t["tier"] for r in rows for c in r["claims"] for t in c.get("tier_outcomes", ())}
    thresholds: dict[str, float | None] = {}
    for tier in (t for t in get_args(cv.AbstainTier) if t in ran):
        points = [
            (said[1], said[0] == people)
            for claims, people in calibration
            if (said := tier_label(claims, tier, cv.DECIDED))
        ]
        thresholds[tier] = chosen = choose_threshold(
            points, alpha=alpha, delta=scoring.delta, grid=args.grid, min_kept=args.min_kept
        )
        print(_threshold_line(tier, chosen, points, alpha))
    if all(t is None for t in thresholds.values()) and not spec.grounding_checker:
        print(
            f"no thresholds: no tier decides at risk level {alpha:g} and there is no grounding "
            "checker; label more answers or raise alpha",
            file=sys.stderr,
        )
        return 1
    try:
        chosen_scoring = cv.Scoring.model_validate(
            {**scoring.model_dump(), "alpha": alpha, "abstain_thresholds": thresholds}
        )
    except ValueError as e:
        print(f"no thresholds: {e}", file=sys.stderr)
        return 2
    out = Path(args.scoring_out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(chosen_scoring.model_dump(mode="json"), indent=2) + "\n")
    print(
        f"new scoring: {out}; its bytes change the judge fingerprint; judge the held-out "
        "answers with it (claim_verifier.py run --held-out) and measure the snapshot"
    )
    return 0


def _threshold_line(
    tier: str, chosen: float | None, points: Sequence[tuple[float, bool]], alpha: float
) -> str:
    if chosen is None:
        return (
            f"{tier}: no threshold keeps the risk at most {alpha:g} over {len(points)} answers; "
            "it decides nothing"
        )
    kept = [agrees for confidence, agrees in points if confidence >= chosen]
    return (
        f"{tier}: threshold {chosen:g}, {len(kept)} of {len(points)} answers kept, "
        f"{kept.count(False)} disagree"
    )


def _grid(text: str) -> tuple[float, ...]:
    try:
        grid = tuple(float(x) for x in text.split(",") if x.strip())
    except ValueError as e:
        raise argparse.ArgumentTypeError("comma-separated thresholds") from e
    if not grid or not all(0.5 <= x <= 1 for x in grid):
        raise argparse.ArgumentTypeError("thresholds between 0.5 and 1")
    return grid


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
        choices=["probes", "snapshot", "thresholds", "online-judge"],
        default="probes",
        help="probes: the judge's TPR and FPR on answers of known truth; snapshot: the "
        "judge's trust snapshot from people's labels; thresholds: the claim verifier's "
        "abstention thresholds at a recorded risk level; online-judge: the server's online "
        "answer judge's judgments of a labelled set",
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
    p.add_argument(
        "--judgments",
        default="",
        help="snapshot: the judge's JudgedAnswer lines; thresholds: the rows of a claim "
        "verifier run with --record-confidence",
    )
    p.add_argument(
        "--labels", default="", help="snapshot, thresholds: people's labels as HumanLabel lines"
    )
    p.add_argument(
        "--spec",
        default="",
        help="snapshot, thresholds: the claim verifier's judge spec, with --scoring, for its "
        "judgments",
    )
    p.add_argument(
        "--scoring",
        default="",
        help="snapshot: the claim verifier's scoring file, whose held-out half the snapshot "
        "reads; thresholds: the scoring file to choose thresholds for, whose held-out half "
        "the thresholds do not read",
    )
    p.add_argument("--scoring-out", default="", help="thresholds: where the new scoring goes")
    p.add_argument(
        "--alpha",
        type=float,
        default=None,
        help="thresholds: the risk level, in (0, 0.5) (default: the scoring file's alpha)",
    )
    p.add_argument(
        "--grid",
        type=_grid,
        default=DEFAULT_GRID,
        help="thresholds: the thresholds to test, comma-separated, walked from the highest "
        "(default 1.0,0.95,...,0.5)",
    )
    p.add_argument(
        "--min-kept",
        type=int,
        default=DEFAULT_MIN_KEPT,
        help=f"thresholds: the fewest answers a threshold may keep (default {DEFAULT_MIN_KEPT})",
    )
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
        help="snapshot, thresholds: the largest share of the labelled answers read that the "
        "judge may fail to judge",
    )
    p.add_argument(
        "--trust-thresholds",
        default="",
        help="snapshot: a JSON file of the figures the snapshot must reach; '' = the defaults",
    )
    p.add_argument("--n", type=int, default=100, help="known-correct probes (and as many wrong)")
    p.add_argument("--seed", type=int, default=7)
    p.add_argument(
        "--judge-model",
        default="",
        help="default: the harness's own judge model; online-judge: the server's "
        "answer_judge_model, required",
    )
    p.add_argument(
        "--answers", default="", help="online-judge: the labelled set's answers as JSON lines"
    )
    p.add_argument(
        "--max-input-tokens",
        type=int,
        default=AssistantSettings.model_fields["answer_judge_max_input_tokens"].default,
        help="online-judge: the server's answer_judge_max_input_tokens (default: the catalogue's)",
    )
    p.add_argument(
        "--max-output-tokens",
        type=int,
        default=LLM_MAX_TOKENS["answer_judge"],
        help="online-judge: the server's answer_judge output budget (default: the catalogue's)",
    )
    p.add_argument(
        "--repeats", type=int, default=2, help="online-judge: judge runs per answer (default 2)"
    )
    p.add_argument(
        "--paid", action="store_true", help="online-judge: make the model calls; dry without it"
    )
    p.add_argument(
        "--max-spend-usd",
        type=float,
        default=None,
        help="online-judge: the run's spend cap, which --paid needs",
    )
    p.add_argument("--concurrency", type=int, default=8)
    p.add_argument(
        "--out", default="", help="default bench/judge_calibration.json; required by snapshot"
    )
    p.add_argument("--probes-out", default="", help="write every probe + label as JSONL")
    args = p.parse_args(argv)
    if args.mode == "thresholds":
        if not (args.judgments and args.spec and args.scoring and args.scoring_out):
            p.error("--mode thresholds needs --judgments, --spec, --scoring and --scoring-out")
        if (args.labels_from == "loom") == bool(args.labels):
            p.error("--mode thresholds needs one of --labels and --labels-from loom")
        if args.alpha is not None and not 0 < args.alpha < 0.5:
            p.error("--alpha is a risk level between 0 and 0.5")
        return thresholds_command(args)
    if args.mode == "online-judge":
        if not args.answers or not args.judge_model:
            p.error("--mode online-judge needs --answers and --judge-model")
        if args.paid and not args.out:
            p.error("--mode online-judge --paid needs --out")
        if args.repeats < 1 or args.max_input_tokens < 1 or args.max_output_tokens < 1:
            p.error("--repeats, --max-input-tokens and --max-output-tokens are at least 1")
        return asyncio.run(online_judge_command(args))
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
