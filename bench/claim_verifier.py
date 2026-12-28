"""Judge answers claim by claim, each decision backed by an excerpt the verifier read.

An extraction model splits each answer into its operative claims (what the question asks)
and its supporting claims, each with the words of the answer that make it. A verifier
model then decides each claim from Loom's read tools alone: `loom_search`, `loom_fetch`
and `loom_query` on the `context` listing. It reads the item's question and the claim,
never the answer, its arm or its id, so an equal claim of two arms is decided once per
repeat, by one blind run. Each decision is checked against the text of that run's tool
results, as the model read them; an excerpt a call's own arguments hold, a search's words
aside, is not read from that call's result, since a result may echo them:

* verified      every excerpt it cites is in a result it read; an absence also needs a
                search of the run whose coverage was complete
* refuted       a corrected value inside an excerpt it read
* unverifiable  anything else, with the reason
* error         the judge failed, every call of its run failed or was refused and one
                failed in Loom, or a budget ran out: a broken run, never a wrong answer

A claim goes through a cascade of tiers. A local grounding checker, when the spec names
one, scores an assertion against windows of its item's gold evidence, fetched through the
same read tools: support at or above the scoring file's bar verifies it, and anything
else goes on to the verifier. The verifier's tool loop makes its first decision; more
decisions over the results that loop read, each in another seeded order, give its
confidence, the share that agree. Below the scoring file's threshold for the tier it
abstains, and the claim goes to a second model family, which decides the same way, or is
left undecided. Thresholds are chosen at a recorded risk level by `judge_calibration.py
--mode thresholds`.

An answer is ERROR when any decision errored, WRONG when an operative claim is refuted,
UNDECIDED when one is undecided, WRONG when one is unverifiable, and CORRECT otherwise.
An answer that declines to answer is CORRECT on a no-answer item and WRONG on any other.

The verifier only reads. A call to another tool, an op that writes, or an argument holding
SQL text is refused before anything is sent, and its token must be a viewer token whose
reach is exactly the judge spec's. The spec file is the judge's configuration: its models,
its budgets, its prompt and rubric files and the digest of the three tools' definitions
enter the judge's fingerprint, with the scoring file and the code and constants that
bench/judge_configs.py names for it, from building the prompts to reading the replies.

    PYTHONPATH=$PWD .venv/bin/python bench/claim_verifier.py toolset
    PYTHONPATH=$PWD .venv/bin/python bench/claim_verifier.py run --spec SPEC \\
        --items ITEMS --answers ANSWERS --max-spend-usd USD --out DIR
    PYTHONPATH=$PWD .venv/bin/python bench/claim_verifier.py gate --spec SPEC \\
        --items ITEMS --judgments DIR/judgments.jsonl --a ARM --b ARM [--by cohort] \\
        [--from-run RUN]
    PYTHONPATH=$PWD .venv/bin/python bench/claim_verifier.py answers --from-run RUN \\
        --items ITEMS --out ANSWERS
    PYTHONPATH=$PWD .venv/bin/python bench/claim_verifier.py suite-body \\
        --judgments DIR/judgments.jsonl --suite NAME --revision N --content-sha256 HEX \\
        (--memory-key KEY | --source-uri URI) --model MODEL --out results.json

`run` pays two models or more for every answer and repeat: it runs on request only.
`--full-cascade` also runs the verifier on the claims the checker supported, to measure
how often they agree; `--record-confidence` runs every tier on every claim of the answers
outside the scoring file's held-out half and records each tier's decision and confidence,
the input of `judge_calibration.py --mode thresholds`; `--held-out` judges only the answers
of that half, which the trust snapshot reads. Each answer is judged in one of the two.
`suite-body` writes a release-tier `knowledge.suites.submit_results` body that names the
judge, for `loom suites submit`. `gate --by cohort` adds each cohort's gate after the
pooled one; a cohort of fewer than goal_report's `min_units` items is reported, never
gated, and only the pooled verdict sets the exit code. `answers` writes the answers of a
`read_surface.py run` folder as `--answers` lines, from its trials and transcripts,
leaving out the trials of an item whose gold no person wrote or verified; `gate
--from-run` counts the run's trials that broke before an answer as broken runs.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import math
import os
import random
import re
import sys
from collections import Counter
from collections.abc import Awaitable, Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from functools import partial
from pathlib import Path
from typing import Annotated, Any, Final, Literal

import httpx
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from bench._gate import (
    FEW_CLUSTERS,
    GATE_EXIT,
    GATE_REPEATS,
    GateResult,
    GoldProvenance,
    GoldProvenanceError,
    JudgeContext,
    WithheldResult,
    add_gate_arguments,
    gate_from_args,
    judge_context,
    majority_label,
    require_one_fingerprint,
    require_people_gold,
    rows_fingerprint,
)
from bench._http import backoff_5xx_s, retry_after_s
from bench.agent_arms import (
    McpError,
    McpSession,
    anthropic_tools,
    as_claude_code_json,
    definition_sha256,
    listing_diff,
    mcp_error,
    mcp_text,
)
from bench.agent_loop import (
    REQUEST_ATTEMPTS,
    REQUEST_WAITS_429,
    LoopLimits,
    LoopResult,
    RefusedRequest,
    SpendLedger,
    ToolCall,
    ToolOutcome,
    _text_of,
    observed_cost_usd,
    run_loop,
)
from bench.goal_records import (
    JUDGE_FAILURE,
    RUN_FILES,
    TrialRecord,
    load_plan,
    read_jsonl,
)
from bench.goal_report import RULES
from bench.judge_configs import SPEC_JUDGES, config_from
from bench.judges import achat, is_claude
from bench.raw_sessions import plural
from server.core.hashing import sha256_text
from server.core.llm_provider import provider_for_model
from server.core.naming import DECLARED_ID
from server.identity.api.models import NamespaceListAccessibleOutput
from server.observability.cost_accumulator import is_priced, turn_cost_usd
from server.observability.judge_trust import (
    TIERS,
    JudgeConfig,
    file_digest,
    fingerprint,
    json_digest,
    text_digest,
    tier_coverage,
)
from server.transport.mcp_op import op_of

ROOT: Final = Path(__file__).resolve().parents[1]
try:
    from loom.parity.readonly import RefusedToken, require_read_only
except ModuleNotFoundError:  # a checkout without the SDK installed
    sys.path.insert(0, str(ROOT / "sdk" / "python"))
    from loom.parity.readonly import RefusedToken, require_read_only

# Its entry in bench/judge_configs.py, which names the code and constants it runs.
JUDGE: Final = "claim_verifier"
SCORING_PATH: Final = "bench/rubrics/claim_verifier/scoring.json"
# The spec whose fingerprint bench/fixtures/judge_fingerprints.json pins.
EXAMPLE_SPEC: Final = "bench/fixtures/judge_trust/judge_spec.json"
PROMPT_FILES: Final = ("decide.md", "extract.md", "verify.md")
RUBRIC_FILE: Final = "rubric.md"
# The context listing's read tools: search.query, knowledge.get and live.query.
VERIFIER_TOOLS: Final = ("loom_search", "loom_fetch", "loom_query")
# The effort every verifier request sends (`output_config.effort`).
VERIFIER_EFFORT: Final = "medium"
SQL_KEYS: Final = frozenset({"sql", "statement", "query_sql"})
EXCERPT_MIN, EXCERPT_MAX, VALUE_MAX = 12, 1000, 300
REF_MAX: Final = 256  # a citation's ref: a hit ref, an address or a handle
EXTRACT_MAX_TOKENS: Final = 2048
ANSWER_MAX_CHARS: Final = 20_000
ARM_MODELS_MAX: Final = 8
REPEATS_MAX: Final = 7
REFUSALS: Final[Mapping[str, str]] = {
    "tool": "refused: the verifier reads with loom_search, loom_fetch and loom_query only",
    "write": "refused: the verifier sends no write",
    "sql": "refused: SQL text is not sent; search in words",
}
_SQL_VERBS = (
    "select|insert|update|delete|create|drop|alter|truncate|attach|detach|optimize|system"
    "|kill|rename|grant|revoke|with"
)
_SQL_SECOND = "from|into|table|where|values|set|database|view|join"
# A value that opens, after any spaces, brackets and comments, with a SQL verb in any case
# and later names a second keyword, or an upper-case verb followed anywhere by an
# upper-case keyword. Some plain sentences match ("select the plan from the list"): the
# refusal tells the model to search in words. The opening is matched possessively, so a
# run of dashes cannot backtrack.
_OPENS_WITH_SQL: Final = re.compile(
    rf"(?:\s|\(|--[^\n]*|/\*.*?\*/)*+(?:{_SQL_VERBS})\b.*\b(?:{_SQL_SECOND})\b", re.I | re.S
)
_UPPER_SQL: Final = re.compile(
    rf"\b(?:{_SQL_VERBS.upper()})\b.*\b(?:{_SQL_SECOND.upper()})\b", re.S
)
_JSON_ESCAPE: Final = re.compile(r'\\(?:u([0-9a-fA-F]{4})|(["\\/bfnrt]))')
# What each JSON string escape stands for.
_UNESCAPED: Final[Mapping[str, str]] = {
    '"': '"',
    "\\": "\\",
    "/": "/",
    "b": "\b",
    "f": "\f",
    "n": "\n",
    "r": "\r",
    "t": "\t",
}
_SLOT: Final = re.compile(r"\{\{(\w+)\}\}")
# A suite case's outcome by its item's majority label; any other label is `unavailable`.
SUITE_OUTCOMES: Final[Mapping[str, str]] = {"CORRECT": "pass", "WRONG": "fail"}
_SHA256: Final = re.compile(r"[0-9a-f]{64}")
# Where `run` finds the grounding checker when `--grounding-url` is not given.
GROUNDING_URL_ENV: Final = "BENCH_GROUNDING_URL"
CHECKER_TIMEOUT_S: Final = 30.0
# The pages of one gold evidence document the checker's windows read, each as long as the
# server's reply budget allows; the text past them gets no window.
EVIDENCE_PAGES_MAX: Final = 8
# The outcomes of a tier that decided. A tie between them keeps the first: the one
# furthest from CORRECT.
DECIDED: Final = ("refuted", "unverifiable", "verified")
_WORD: Final = re.compile(r"\w+")

Outcome = Literal["verified", "refuted", "unverifiable", "undecided", "error"]
Reason = Literal[
    "supported",
    "contradicted",
    "no_evidence",
    "citation_missing",
    "citation_not_read",
    "refutation_without_value",
    "refutation_unsupported",
    "absence_not_exhaustive",
    "abstained",
    "judge_failure",
    "budget_cut",
]
Label = Literal["CORRECT", "WRONG", "UNDECIDED", "ERROR"]
# The tier that decided a claim (judge_trust.TIERS), and the tiers that can abstain.
Tier = Literal["checker", "verifier", "second_family", "undecided"]
AbstainTier = Literal["verifier", "second_family"]


# ---------------------------------------------------------------- the judge spec


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Budgets(_Strict):
    tool_calls_per_claim: int = Field(default=8, ge=1, le=20)
    model_turns: int = Field(default=10, ge=2, le=24)
    max_tokens: int = Field(default=4096, ge=256, le=16_384)
    result_chars: int = Field(default=12_000, ge=1_000, le=50_000)
    cost_micro_usd_per_item: int = Field(gt=0, le=5_000_000)  # one answer, one repeat

    @property
    def item_usd(self) -> float:
        return self.cost_micro_usd_per_item / 1e6


class ClaimCounts(_Strict):
    operative_max: int = Field(default=5, ge=1, le=10)
    supporting_max: int = Field(default=10, ge=0, le=20)


class Reach(_Strict):
    org: str = Field(min_length=1, max_length=128)
    namespaces: tuple[str, ...] = Field(min_length=1, max_length=64)


_FAMILY = r"^[a-z0-9_-]{1,32}$"


class SecondFamily(_Strict):
    """The model a claim goes to when the verifier abstains. Its family and the verifier's
    are declared, and must differ, as must the providers the two model names run on."""

    model: str = Field(min_length=1, max_length=128)
    family: str = Field(pattern=_FAMILY)
    verifier_family: str = Field(pattern=_FAMILY)


class VerifierSpec(_Strict):
    """The judge's configuration, which a run's plan names. Every field but `reach` (where
    it reads), `prompts_dir` (whose files count by the texts a run reads) and the second
    family's two declared families (which only the preflight reads) is a fingerprint
    input."""

    extract_model: str = Field(min_length=1, max_length=128)
    verifier_model: str = Field(min_length=1, max_length=128)  # served by the bench tool loop
    budgets: Budgets
    claims: ClaimCounts = ClaimCounts()
    reach: Reach
    verifier_toolset_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    prompts_dir: str = "bench/rubrics/claim_verifier"  # relative to the checkout
    second_family: SecondFamily | None = None
    decision_repeats: int = Field(default=3, ge=1, le=7)  # decisions per tier and claim
    # The identity the grounding checker reports; "" runs no checker. Never a model name in
    # code: the operator's endpoint names its checker.
    grounding_checker: str = Field(default="", pattern=r"^[A-Za-z0-9._:/@+-]{0,128}$")


class CheckerScoring(_Strict):
    support_min: float = Field(default=0.9, gt=0, le=1)  # support that verifies a claim
    window_chars: int = Field(default=1000, ge=200, le=4000)
    window_overlap: int = Field(default=200, ge=0, le=1000)
    batch_pairs: int = Field(default=32, ge=1, le=128)  # pairs a checker request carries

    @model_validator(mode="after")
    def _windows_advance(self) -> CheckerScoring:
        if self.window_overlap >= self.window_chars:
            raise ValueError("checker: window_overlap must be below window_chars")
        return self


class Holdout(_Strict):
    """The labelled answers kept out of choosing thresholds, so trust is measured on
    answers that did not choose them."""

    seed: int = Field(ge=0)
    share: float = Field(gt=0, lt=1)

    def holds_out(self, answer_id: str) -> bool:
        """Whether an answer is in the held-out half: the first 8 bytes of
        sha256("<seed>:<answer_id>"), as a share of 2**64, below `share`. The same answers
        on every run."""
        digest = hashlib.sha256(f"{self.seed}:{answer_id}".encode()).digest()
        return int.from_bytes(digest[:8], "big") / 2**64 < self.share


class Scoring(_Strict):
    version: Literal[1] = 1
    label_rule: Literal["all_operative_verified"] = "all_operative_verified"
    alpha: float | None = Field(default=None, gt=0, lt=0.5)  # the recorded risk level
    delta: float = Field(default=0.1, gt=0, lt=0.5)  # P(the risk exceeds alpha) is below it
    # A tier left out never abstains; None decides nothing, as no threshold met alpha; a
    # value abstains below it.
    abstain_thresholds: dict[AbstainTier, Annotated[float, Field(ge=0.5, le=1)] | None] = Field(
        default_factory=dict
    )
    checker: CheckerScoring = CheckerScoring()
    holdout: Holdout | None = None

    @model_validator(mode="after")
    def _thresholds_have_a_risk_level(self) -> Scoring:
        missing = [name for name in ("alpha", "holdout") if getattr(self, name) is None]
        if self.abstain_thresholds and missing:
            raise ValueError(
                f"scoring: abstain_thresholds without {' and '.join(missing)}; thresholds "
                "come from judge_calibration --mode thresholds, which records the risk level "
                "and the held-out half"
            )
        return self


def load_spec(path: Path) -> VerifierSpec:
    return VerifierSpec.model_validate_json(path.read_bytes())


def judge_config(spec: VerifierSpec, scoring_path: Path) -> tuple[JudgeConfig, Scoring]:
    """The judge's configuration, and the scoring file it read once. The configuration
    holds its models in tier order; the prompt files' and the rubric's texts as a run
    reads them (`_prompt_files`); the budgets and the decisions per tier; the scoring
    file's bytes and the values read from it, with the defaults it leaves out, its risk
    level and thresholds among them; the reply schemas; the three tools' digest; the
    grounding checker's identity; and the code, constants and fixed budgets its
    bench/judge_configs.py entry names, from building the prompts and sending the requests
    to reading the replies and running the cascade."""
    raw = scoring_path.read_bytes()
    scoring = Scoring.model_validate_json(raw)
    digests = {name: sha256_text(text) for name, text in _prompt_files(spec).items()}
    code = config_from(SPEC_JUDGES[JUDGE])
    budgets = {
        **spec.budgets.model_dump(),
        **spec.claims.model_dump(),
        "decision_repeats": spec.decision_repeats,
        **dict(code.budgets),
    }
    second = (spec.second_family.model,) if spec.second_family else ()
    config = JudgeConfig(
        models=(spec.extract_model, spec.verifier_model, *second),
        prompt_sha256=text_digest(*(digests[name] for name in PROMPT_FILES), code.prompt_sha256),
        rubric_sha256=digests[RUBRIC_FILE],
        budgets=tuple(sorted(budgets.items())),
        scoring_sha256=text_digest(
            hashlib.sha256(raw).hexdigest(),
            # The values as read: a default the file leaves out counts too.
            json_digest(scoring.model_dump(mode="json")),
            code.scoring_sha256,
            json_digest([m.model_json_schema() for m in (Extraction, Decision, GoldEvidence)]),
        ),
        verifier_toolset_sha256=spec.verifier_toolset_sha256,
        grounding_checker=spec.grounding_checker,
    )
    return config, scoring


def pinned_config() -> JudgeConfig:
    """The example spec's configuration, which bench/judge_configs.py pins."""
    return judge_config(load_spec(ROOT / EXAMPLE_SPEC), ROOT / SCORING_PATH)[0]


def verifier_descriptors(descriptors: Sequence[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    """The three read tools' MCP descriptors, in listing order."""
    return [d for d in descriptors if d.get("name") in VERIFIER_TOOLS]


def toolset_sha256(descriptors: Sequence[Mapping[str, Any]]) -> str:
    """`definition_sha256` of the three read tools a listing serves, in its order."""
    return definition_sha256(verifier_descriptors(descriptors))


def _tool_hashes(descriptors: Sequence[Mapping[str, Any]]) -> dict[str, str]:
    return {str(d["name"]): definition_sha256([d]) for d in descriptors}


async def offline_listing() -> list[dict[str, Any]]:
    """The `context` listing this checkout's server answers, built without a server."""
    from server.transport.mcp_tools import _tools_descriptor

    return await _tools_descriptor(toolset="context")


# ---------------------------------------------------------------- inputs


@dataclass(frozen=True, slots=True)
class Item:
    id: str
    cohort: str
    question: str
    gold: Mapping[str, Any]  # {provenance, by, answer?, nuggets?, evidence[], no_answer?}


class GoldEvidence(BaseModel):
    """A gold evidence entry as the grounding checker reads it, by `loom_fetch`, and cites
    it, by its `source_uri`. Its other keys are the gold's own."""

    model_config = ConfigDict(frozen=True, strict=True)

    namespace: str = Field(min_length=1)
    source_uri: str = Field(min_length=1, max_length=REF_MAX)
    revision: int | None = Field(default=None, ge=1)


def gold_evidence(item: Item) -> list[GoldEvidence]:
    """The item's gold evidence entries. ValueError names the first the checker can neither
    read nor cite."""
    evidence = item.gold.get("evidence") or []
    if not isinstance(evidence, list):
        raise ValueError(f"item {item.id}: gold evidence is not a list")
    out = []
    for n, entry in enumerate(evidence):
        try:
            out.append(GoldEvidence.model_validate(entry))
        except ValidationError:
            raise ValueError(
                f"item {item.id}: gold evidence {n} is not an object with a namespace, a "
                f"source_uri of at most {REF_MAX} characters and, when it names one, a "
                "revision from 1; the grounding checker reads and cites it"
            ) from None
    return out


def gold_refusal(item: Item) -> str:
    """Why an answer to the item cannot be judged ("" when it can): no person wrote or
    verified its gold, or that gold has no evidence or nothing to check an answer against."""
    try:
        require_people_gold([{"id": item.id, "gold": item.gold}])
    except GoldProvenanceError as e:
        return str(e)
    return ""


class AnswerRow(_Strict):
    answer_id: str = Field(pattern=f"^{DECLARED_ID.pattern}$")
    item_id: str = Field(min_length=1, max_length=128)
    arm: str = Field(min_length=1, max_length=64)
    trial: int = Field(ge=0)
    answer: str = Field(max_length=ANSWER_MAX_CHARS)
    answer_usd: float = Field(ge=0)
    models: tuple[str, ...] = Field(max_length=ARM_MODELS_MAX)  # answered, ranked or reranked


def _jsonl(path: Path) -> list[tuple[int, Any]]:
    lines = path.read_text(encoding="utf-8").splitlines()
    return [(n, json.loads(line)) for n, line in enumerate(lines, start=1) if line.strip()]


def read_items(path: Path) -> dict[str, Item]:
    """`--items`: one `{id, cohort, question, gold}` object a line. ValueError names the
    line it cannot read."""
    items: dict[str, Item] = {}
    for n, row in _jsonl(path):
        keys = ("id", "cohort", "question")
        values = [row.get(k) for k in keys] if isinstance(row, dict) else [None]
        if not all(isinstance(v, str) and v for v in values):
            raise ValueError(f"{path.name}:{n}: an item has a string id, cohort and question")
        if row["id"] in items:
            raise ValueError(f"{path.name}:{n}: item {row['id']} is listed twice")
        items[row["id"]] = Item(row["id"], row["cohort"], row["question"], row.get("gold") or {})
    return items


def read_answers(path: Path) -> list[AnswerRow]:
    """`--answers`: one answer a line. ValueError names the line it cannot read."""
    out = []
    for n, row in _jsonl(path):
        try:
            out.append(AnswerRow.model_validate(row))
        except ValueError as e:
            raise ValueError(f"{path.name}:{n}: {e}") from e
    return out


def run_trials(
    folder: Path, items: Mapping[str, Item]
) -> tuple[list[TrialRecord], list[TrialRecord], dict[str, str]]:
    """A read-surface run folder's trials as the claim verifier reads them: those that
    answered, those that broke before an answer, and by item why none of an item's trials
    is judged (`gold_refusal`). A trial only the run's label judge could not grade
    answered. ValueError names the file it cannot read, or a trial whose item `items`
    lacks."""
    refusals = {item.id: gold_refusal(item) for item in items.values()}
    answered, broken, unjudged = [], [], {}
    for t in read_jsonl(folder / RUN_FILES["trials"], TrialRecord):
        if t.case_id not in refusals:
            raise ValueError(f"trial {t.prompt_id}: item {t.case_id} is not in --items")
        if refusals[t.case_id]:
            unjudged[t.case_id] = refusals[t.case_id]
        elif t.broken and t.broken != JUDGE_FAILURE:
            broken.append(t)
        else:
            answered.append(t)
    return answered, broken, unjudged


def run_answers(
    folder: Path, items: Mapping[str, Item]
) -> tuple[list[AnswerRow], list[TrialRecord], dict[str, str]]:
    """The answered trials of `run_trials` as `--answers` rows, with its broken trials and
    unjudged items. Each row's models are the plan's model, the one every request of the
    run is sent to. ValueError names the file or the trial it cannot read."""
    model = load_plan(folder / RUN_FILES["plan"]).model
    answered, broken, unjudged = run_trials(folder, items)
    rows = []
    for t in answered:
        path = folder / RUN_FILES["transcripts"] / f"{t.prompt_id}.json"
        answer = _transcript_answer(path)
        if sha256_text(answer) != t.answer_sha256:
            raise ValueError(
                f"{path.name}: its answer does not hash to the answer_sha256 of trial {t.prompt_id}"
            )
        try:
            rows.append(
                AnswerRow(
                    answer_id=t.prompt_id,
                    item_id=t.case_id,
                    arm=t.arm,
                    trial=t.trial,
                    answer=answer,
                    answer_usd=t.model_cost_usd,
                    models=(model,),
                )
            )
        except ValidationError as e:
            raise ValueError(f"trial {t.prompt_id}: {e}") from e
    return rows, broken, unjudged


def _transcript_answer(path: Path) -> str:
    """The text of a transcript's last assistant turn: the answer its trial's loop ended
    at."""
    try:
        messages = json.loads(path.read_text(encoding="utf-8"))["messages"]
        turns = [m["content"] for m in messages if m["role"] == "assistant"]
        return _text_of(turns[-1]) if turns else ""
    except OSError as e:
        raise ValueError(f"{path.name}: {e.strerror or e}") from e
    except (ValueError, LookupError, TypeError, AttributeError) as e:
        raise ValueError(f"{path.name}: not a transcript of a trial's messages") from e


# ---------------------------------------------------------------- extraction


class ExtractedClaim(_Strict):
    role: Literal["operative", "supporting"]
    shape: Literal["assertion", "absence"]
    text: str = Field(min_length=1, max_length=500)
    quote: str = Field(min_length=1, max_length=1000)


class Extraction(_Strict):
    operative_question: str = Field(min_length=1, max_length=500)  # phrased from the answer
    abstains: bool = False
    claims: list[ExtractedClaim] = Field(default_factory=list, max_length=30)


def normalized(text: str) -> str:
    """`text` with every run of whitespace one space, trimmed."""
    return " ".join(text.split())


def json_object_text(text: str) -> str:
    """The text from the first `{` to the last `}`: a reply's JSON object. ValueError when
    it holds none."""
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end < start:
        raise ValueError("the reply holds no JSON object")
    return text[start : end + 1]


def kept_claims(
    extraction: Extraction, answer: str, counts: ClaimCounts
) -> tuple[list[ExtractedClaim], int, int]:
    """(the claims to verify in the order the answer makes them, the claims whose quote is
    not in the answer, the claims past `counts`). Quotes match after whitespace runs are
    made one space."""
    said = normalized(answer)
    placed = []
    for claim in extraction.claims:
        at = said.find(normalized(claim.quote))
        if at >= 0:
            placed.append((at, claim))
    placed.sort(key=lambda pair: pair[0])
    caps = {"operative": counts.operative_max, "supporting": counts.supporting_max}
    kept = []
    for _, claim in placed:
        if caps[claim.role] > 0:
            caps[claim.role] -= 1
            kept.append(claim)
    return kept, len(extraction.claims) - len(placed), len(placed) - len(kept)


def render(template: str, **values: str) -> str:
    """`template` with each `{{name}}` replaced by its value. ValueError for a slot with no
    value."""
    missing = set(_SLOT.findall(template)) - values.keys()
    if missing:
        raise ValueError(f"no value for {', '.join(sorted(missing))}")
    return _SLOT.sub(lambda m: values[m[1]], template)


def claim_text(question: str, claim: ExtractedClaim) -> str:
    """The item's question and the claim, and nothing of the answer the claim came from."""
    shape = (
        "an absence: it says that something does not exist, did not happen or is not recorded"
        if claim.shape == "absence"
        else "an assertion"
    )
    return f"Question: {question}\n\nThe claim to check, {shape}:\n{claim.text}"


def render_claim(question: str, claim: ExtractedClaim) -> list[dict[str, Any]]:
    """The verifier's first message."""
    return [{"type": "text", "text": claim_text(question, claim)}]


def render_results(read: Sequence[ToolCall], order: Sequence[int]) -> str:
    """The results a verifier run read, numbered in `order`: each its tool and the text
    the model read."""
    if not order:
        return "(the run read no result)"
    return "\n\n".join(
        f"### Result {n} ({read[i].tool})\n{read[i].text}" for n, i in enumerate(order, start=1)
    )


def seeded_orders(results: int, count: int, seed: str) -> list[tuple[int, ...]]:
    """`count` orders of `results` results, each shuffled by a generator seeded with `seed`
    and its place, so a run gives the same orders again. They differ while an unused
    order is left: decisions at temperature 0 over one prompt would all agree."""
    orders: list[tuple[int, ...]] = []
    left = math.factorial(results)
    for n in range(count):
        rng = random.Random(f"{seed}:{n}")
        order = list(range(results))
        rng.shuffle(order)
        while tuple(order) in orders and len(set(orders)) < left:
            rng.shuffle(order)
        orders.append(tuple(order))
    return orders


# ---------------------------------------------------------------- the dispatcher


def sql_text(value: Any) -> bool:
    """Whether an argument holds SQL: a key in SQL_KEYS at any depth, or a string that
    reads as a statement."""
    if isinstance(value, Mapping):
        return any(str(k).lower() in SQL_KEYS or sql_text(v) for k, v in value.items())
    if isinstance(value, list | tuple):
        return any(sql_text(v) for v in value)
    if isinstance(value, str):
        return bool(_OPENS_WITH_SQL.match(value) or _UPPER_SQL.search(value))
    return False


class VerifierDispatcher:
    """Serves one verifier run's calls over the context listing. Never raises.

    A call to a tool outside the three read tools, of an op that is not read-only, or with
    SQL text in its arguments is refused before anything is sent, and counted in `refused`
    by kind. Every other call is sent as the model made it: the token's reach, which the
    preflight checked, bounds what it reads, so no namespace is forced. A `loom_search`
    result's `coverage.complete` is kept in the call's trace. `refuse_sql=False` serves the
    harness's own reads, whose arguments are the operator's gold and no model's: a source
    URI such as `create-table.md` reads as SQL."""

    def __init__(self, session: McpSession, *, refuse_sql: bool = True) -> None:
        self.session = session
        self.refuse_sql = refuse_sql
        self.refused: Counter[str] = Counter()

    async def call(self, name: str, args: dict[str, Any], *, call_id: str = "") -> ToolOutcome:
        if name not in VERIFIER_TOOLS:
            return self._refuse("tool", "")
        op, _ = op_of({"params": {"name": name, "arguments": args}})
        if op is None or not op.read_only:
            return self._refuse("write", op.name if op else "")
        if self.refuse_sql and sql_text(args):
            return self._refuse("sql", op.name)
        trace: dict[str, Any] = {}
        try:
            result = await self.session.rpc("tools/call", {"name": name, "arguments": args})
        except McpError as e:
            return mcp_error(op.name, "jsonrpc", str(e), trace)
        except httpx.HTTPStatusError as e:
            return mcp_error(op.name, str(e.response.status_code), e.response.text, trace)
        except (httpx.HTTPError, ValueError) as e:
            return mcp_error(op.name, "transport", f"{type(e).__name__}: {e}", trace)
        if result.get("isError"):
            return mcp_error(op.name, "isError", mcp_text(result), trace)
        structured = result.get("structuredContent")
        if not isinstance(structured, dict):
            return ToolOutcome(mcp_text(result), is_error=False, op=op.name, trace=trace)
        if op.name == "search.query":
            coverage = structured.get("coverage")
            trace["coverage_complete"] = (
                coverage.get("complete") if isinstance(coverage, dict) else None
            )
        return ToolOutcome(as_claude_code_json(structured), is_error=False, op=op.name, trace=trace)

    def _refuse(self, kind: str, op: str) -> ToolOutcome:
        self.refused[kind] += 1
        return ToolOutcome(REFUSALS[kind], is_error=True, op=op, trace={"refused": kind})


# ---------------------------------------------------------------- the grounding checker


class CheckerError(Exception):
    """A grounding checker that did not answer, or answered what cannot be read: the
    claim goes on to the verifier."""


class GroundingChecker:
    """The operator's local grounding checker, named only by the identity it reports.

        POST <url>  {"pairs": [{"id": <str>, "claim": <str>, "passage": <str>}, ...]}
        200         {"checker": <identity>, "scores": [{"id": <str>, "support": <0..1>}, ...]}

    A request carries at most `batch_pairs` pairs; `{"pairs": []}` asks only its identity.
    A score counts only from an answer that names `identity`, the spec's: the fingerprint
    covers the checker, so one restarted as another during a run scores nothing."""

    def __init__(
        self,
        client: httpx.AsyncClient,
        url: str,
        identity: str,
        *,
        batch_pairs: int,
    ) -> None:
        self.client = client
        self.url = url
        self.identity = identity
        self.batch_pairs = batch_pairs

    async def reported(self) -> str:
        """The identity the checker reports."""
        checker = (await self._post([])).get("checker")
        if not isinstance(checker, str) or not checker:
            raise CheckerError("the answer names no checker")
        return checker

    async def scores(self, pairs: Sequence[tuple[str, str, str]]) -> dict[str, float]:
        """id -> support for each (id, claim, passage). CheckerError for a non-200, a
        timeout, an answer that names another checker than `identity`, a missing id or a
        support that is not a number in [0, 1]."""
        out: dict[str, float] = {}
        for start in range(0, len(pairs), self.batch_pairs):
            batch = pairs[start : start + self.batch_pairs]
            answer = await self._post(batch)
            if (named := answer.get("checker")) != self.identity:
                raise CheckerError(f"the answer names checker {named!r}, not {self.identity}")
            scored = answer.get("scores")
            for entry in scored if isinstance(scored, list) else ():
                pair_id = entry.get("id") if isinstance(entry, dict) else None
                support = entry.get("support") if isinstance(entry, dict) else None
                if isinstance(support, bool) or not isinstance(support, int | float):
                    raise CheckerError(f"pair {pair_id}: support {support!r} is not a number")
                if not 0 <= support <= 1:
                    raise CheckerError(f"pair {pair_id}: support {support} is outside [0, 1]")
                out[str(pair_id)] = float(support)
            if missing := [pair_id for pair_id, _, _ in batch if pair_id not in out]:
                raise CheckerError(f"no support for pair {missing[0]}")
        return out

    async def _post(self, pairs: Sequence[tuple[str, str, str]]) -> dict[str, Any]:
        body = {"pairs": [{"id": i, "claim": c, "passage": p} for i, c, p in pairs]}
        try:
            r = await self.client.post(self.url, json=body, timeout=CHECKER_TIMEOUT_S)
        except httpx.HTTPError as e:
            raise CheckerError(type(e).__name__) from e
        if r.status_code != 200:
            raise CheckerError(f"http {r.status_code}")
        try:
            answer = r.json()
        except ValueError as e:
            raise CheckerError("the answer is not JSON") from e
        if not isinstance(answer, dict):
            raise CheckerError("the answer is not a JSON object")
        return answer


@dataclass(frozen=True, slots=True)
class Window:
    """A passage of a gold evidence document, as the checker scores it."""

    source_uri: str
    text: str


def evidence_windows(source_uri: str, text: str, size: int, overlap: int) -> list[Window]:
    """`text` in windows of `size` characters, each starting `size - overlap` after the one
    before, the last reaching the end. A window shorter than an excerpt, once trimmed, is
    left out: it cannot back a citation."""
    out = []
    for start in range(0, len(text), size - overlap):
        piece = text[start : start + size].strip()
        if len(piece) >= EXCERPT_MIN:
            out.append(Window(source_uri, piece))
        if start + size >= len(text):
            break
    return out


def best_span(window: str, claim: str) -> str:
    """The excerpt of a window the checker supported: the window when it fits an excerpt,
    else the slice of EXCERPT_MAX characters, stepping by a tenth of that, that holds the
    most of the claim's words (the first on a tie)."""
    if len(window) <= EXCERPT_MAX:
        return window
    words = set(_WORD.findall(claim.lower()))
    starts = [*range(0, len(window) - EXCERPT_MAX, EXCERPT_MAX // 10), len(window) - EXCERPT_MAX]
    return max(
        (window[i : i + EXCERPT_MAX] for i in starts),
        key=lambda span: len(words & set(_WORD.findall(span.lower()))),
    )


async def fetched_document(dispatcher: VerifierDispatcher, args: dict[str, Any]) -> str:
    """A document's text, read with `loom_fetch` a page at a time while each page's
    `cut.next` reads on, up to EVIDENCE_PAGES_MAX pages; "" for a document not found
    (deleted, or out of the token's reach). An error, or a page of a document changed
    since the first, ends the read with the text before it."""
    text = ""
    for _ in range(EVIDENCE_PAGES_MAX):
        outcome = await dispatcher.call("loom_fetch", args)
        if outcome.is_error or not isinstance(outcome.text, str):
            break
        try:
            page = json.loads(outcome.text)
        except ValueError:
            break
        if not isinstance(page, dict) or not page.get("found") or page.get("set_changed"):
            break
        if not isinstance(content := page.get("content"), str):
            break
        text += content
        call = (page.get("cut") or {}).get("next") or {}
        if call.get("tool") != "loom_fetch":
            break
        args = call["arguments"]
    return text


# ---------------------------------------------------------------- decisions


class Citation(_Strict):
    ref: str = Field(min_length=1, max_length=REF_MAX)  # the hit ref, address or handle cited
    excerpt: str = Field(min_length=EXCERPT_MIN, max_length=EXCERPT_MAX)


class Decision(_Strict):
    decision: Literal["verified", "refuted", "unverifiable"]
    citations: list[Citation] = Field(default_factory=list, max_length=5)
    corrected_value: str | None = Field(default=None, max_length=VALUE_MAX)


@dataclass(frozen=True, slots=True)
class TierOutcome:
    """What one tier decided on a claim: its outcome ("escalated" for a checker's support
    below the bar) and its confidence, None for an error."""

    tier: Tier
    outcome: Outcome | Literal["escalated"]
    confidence: float | None


@dataclass(frozen=True, slots=True)
class ClaimDecision:
    """One claim's decision as the checks leave it, the tier that made it, and what its
    tiers cost."""

    outcome: Outcome
    reason: Reason
    citations: tuple[Citation, ...] = ()
    corrected_value: str | None = None
    calls: int = 0
    usd: float = 0.0
    detail: str = ""  # what failed, for an error
    refused: Mapping[str, int] = field(default_factory=dict)
    tier: Tier = "verifier"
    confidence: float | None = None  # the checker's support, or the share of decisions agreeing
    checker_failed: bool = False  # the checker did not answer: the claim went to the verifier
    # On a full cascade, the verifier's decision on a claim the checker supported.
    verifier: TierOutcome | None = None
    # On a confidence run, every tier's decision.
    tier_outcomes: tuple[TierOutcome, ...] = ()


def read_haystacks(text: str) -> tuple[str, str]:
    """A tool result as the model read it, whitespace runs made one space, and the same
    with JSON string escapes decoded, so an excerpt across an escaped newline or quote
    still matches. Results are written with non-ASCII as is, so only those escapes occur."""
    decoded = _JSON_ESCAPE.sub(lambda m: chr(int(m[1], 16)) if m[1] else _UNESCAPED[m[2]], text)
    return normalized(text), normalized(decoded)


def _searched_completely(calls: Sequence[ToolCall]) -> bool:
    return any(
        c.op == "search.query" and not c.is_error and c.trace.get("coverage_complete") is True
        for c in calls
    )


def _result_and_echo(call: ToolCall) -> tuple[tuple[str, str], tuple[str, str]]:
    """(`read_haystacks` of the call's result, the same of what that result may echo). A
    result may echo any argument its call sent but a search's words, which a search looks
    for in what it reads and does not write back; a string of the result that is the
    search's words whole is still taken for their echo, and left out of the result."""
    echoed, text = dict(call.args), call.text
    words = echoed.get("query") if call.op == "search.query" else None
    if isinstance(words, str):
        del echoed["query"]
        text = text.replace(json.dumps(words, ensure_ascii=False), "")
    return read_haystacks(text), read_haystacks(json.dumps(echoed, ensure_ascii=False))


def _loom_failed(calls: Sequence[ToolCall]) -> bool:
    """Whether the run read nothing and Loom failed it: every call failed or was refused (an
    `isError` answer included), and one of them failed with a transport, HTTP or JSON-RPC
    error. Refusals and `isError` answers alone leave the claim unverifiable."""
    return all(c.is_error for c in calls) and any(
        c.trace.get("error_code") not in (None, "isError") for c in calls
    )


def check_decision(
    d: Decision, claim: ExtractedClaim, calls: Sequence[ToolCall]
) -> tuple[Outcome, Reason]:
    """The decision that stands once its citations are checked against the results the
    run read (`ToolCall.text`, after the result cut; an error result counts as unread). An
    excerpt is not read from a result that may only echo it (`_result_and_echo`), as
    `live.query` answers each call's `op` as it was sent."""
    if d.decision == "unverifiable":
        return "unverifiable", "no_evidence"
    runs = [_result_and_echo(c) for c in calls if not c.is_error]
    read = [
        any(any(x in h for h in result) and not any(x in h for h in echo) for result, echo in runs)
        for x in (normalized(c.excerpt) for c in d.citations)
    ]
    if d.decision == "refuted":
        value = normalized(d.corrected_value or "")
        if not value:
            return "unverifiable", "refutation_without_value"
        if not read or not all(read):
            return "unverifiable", "citation_not_read"
        if not any(value in normalized(x.excerpt) for x in d.citations):
            return "unverifiable", "refutation_unsupported"
        return "refuted", "contradicted"
    if not d.citations:
        return "unverifiable", "citation_missing"
    if not all(read):
        return "unverifiable", "citation_not_read"
    if claim.shape == "absence" and not _searched_completely(calls):
        return "unverifiable", "absence_not_exhaustive"
    return "verified", "supported"


def decide(result: LoopResult, claim: ExtractedClaim, usd: float) -> ClaimDecision:
    """One verifier run's decision: a failed loop, or a run that read nothing and Loom
    failed (`_loom_failed`), is an error; a reply with no decision is a budget cut when the
    loop's limit forced it, else an error."""
    calls = len(result.calls)
    if result.error:
        return ClaimDecision(
            "error", "judge_failure", calls=calls, usd=usd, detail=f"loop: {result.error}"
        )
    if _loom_failed(result.calls):
        return ClaimDecision(
            "error", "judge_failure", calls=calls, usd=usd, detail="loom_unavailable"
        )
    try:
        d = Decision.model_validate_json(json_object_text(result.answer))
    except ValueError:
        reason: Reason = "budget_cut" if result.limit_hit else "judge_failure"
        detail = "loop_limit" if result.limit_hit else "decision_unparseable"
        return ClaimDecision("error", reason, calls=calls, usd=usd, detail=detail)
    outcome, why = check_decision(d, claim, result.calls)
    return ClaimDecision(outcome, why, tuple(d.citations), d.corrected_value, calls, usd)


def vote(decisions: Sequence[ClaimDecision]) -> tuple[ClaimDecision, float]:
    """A tier's decision and its confidence, over decisions none of which errored: the
    outcome most of them reached and the share that did, the first to reach it standing
    for them. A tie between outcomes has confidence 0 and keeps the first of `DECIDED`."""
    counts = Counter(d.outcome for d in decisions)
    top = max(counts.values())
    tied = [o for o in DECIDED if counts[o] == top]
    first = next(d for d in decisions if d.outcome == tied[0])
    return first, 0.0 if len(tied) > 1 else top / len(decisions)


def stands(
    tier: AbstainTier, confidence: float, thresholds: Mapping[AbstainTier, float | None]
) -> bool:
    """Whether a tier's decision stands: a tier with no threshold never abstains, one whose
    threshold is None decides nothing, and any other decides at or above it."""
    if tier not in thresholds:
        return True
    threshold = thresholds[tier]
    return threshold is not None and confidence >= threshold


def answer_label(
    decided: Sequence[tuple[ExtractedClaim, ClaimDecision]],
) -> tuple[Label, Reason | None]:
    """ERROR with the first error's reason when any decision errored; else, over the
    operative claims, WRONG when one is refuted, UNDECIDED when one is undecided, WRONG
    when one is unverifiable, and CORRECT when all are verified. Supporting claims never
    move the label."""
    for _, d in decided:
        if d.outcome == "error":
            return "ERROR", d.reason
    operative = {d.outcome for c, d in decided if c.role == "operative"}
    if "refuted" in operative:
        return "WRONG", None
    if "undecided" in operative:
        return "UNDECIDED", None
    if "unverifiable" in operative:
        return "WRONG", None
    return "CORRECT", None


# ---------------------------------------------------------------- the run


@dataclass(frozen=True, slots=True)
class RepeatJudgment:
    """One answer's judgment in one repeat."""

    label: Label
    reason: Reason | None = None
    detail: str = ""
    decided: tuple[tuple[ExtractedClaim, ClaimDecision], ...] = ()
    dropped_quotes: int = 0
    cut_claims: int = 0
    usd: float = 0.0


@dataclass(frozen=True, slots=True)
class Prompts:
    extract: str  # the template, rendered per answer
    verify: str  # the verifier's system prompt
    rubric: str
    decide: str  # the template of a decision over a run's results, rendered per call


def _prompt_files(spec: VerifierSpec) -> dict[str, str]:
    """Each prompt file and the rubric under the spec's prompts directory, by name: the
    texts `load_prompts` renders and `judge_config` hashes, so the fingerprint covers what
    a run reads, the list of files included."""
    d = ROOT / spec.prompts_dir
    return {name: (d / name).read_text(encoding="utf-8") for name in (*PROMPT_FILES, RUBRIC_FILE)}


def load_prompts(spec: VerifierSpec) -> Prompts:
    texts = _prompt_files(spec)
    rubric = texts[RUBRIC_FILE]
    verify = render(texts["verify.md"], rubric=rubric)
    return Prompts(texts["extract.md"], verify, rubric, texts["decide.md"])


async def _retried[T](send: Callable[[], Awaitable[T]]) -> T:
    """`send()`, sent again as the tool loop's model requests are: after a 429's
    Retry-After, up to REQUEST_WAITS_429 times, and after a 5xx or a transport error with
    the 5xx backoff, until REQUEST_ATTEMPTS sends failed. The last error raises."""
    failed = waited = 0
    while True:
        try:
            return await send()
        except httpx.HTTPStatusError as e:
            status = e.response.status_code
            if status == 429 and waited < REQUEST_WAITS_429:
                waited += 1
                await asyncio.sleep(retry_after_s(e.response))
                continue
            failed += 1
            if status < 500 or failed == REQUEST_ATTEMPTS:
                raise
        except httpx.TransportError:
            failed += 1
            if failed == REQUEST_ATTEMPTS:
                raise
        await asyncio.sleep(backoff_5xx_s(failed - 1))


def claim_key(question: str, claim: ExtractedClaim, repeat: int) -> str:
    """What makes two claims one verifier run: the question, the claim and the repeat."""
    parts = (question, claim.text, claim.shape, str(repeat))
    return hashlib.sha256("\0".join(parts).encode()).hexdigest()


@dataclass
class Verifier:
    """What every answer's judgment shares: the spec and scoring, the clients, the
    session, the grounding checker, the spend ledger, the cascades by claim, the
    evidence windows by item and repeat, and the run's refusals and checker failures."""

    spec: VerifierSpec
    prompts: Prompts
    tools: list[dict[str, Any]]  # the three read tools as the verifier is offered them
    session: McpSession
    chat: httpx.AsyncClient  # the extraction and decision requests carry their own key
    loop: httpx.AsyncClient  # built with the Anthropic key and version headers
    ledger: SpendLedger
    model_sem: asyncio.Semaphore
    scoring: Scoring
    checker: GroundingChecker | None
    full_cascade: bool  # the verifier also decides what the checker supported
    record_confidence: bool  # every tier decides every claim
    runs: dict[str, asyncio.Task[ClaimDecision]] = field(default_factory=dict)
    windows: dict[str, asyncio.Task[tuple[Window, ...]]] = field(default_factory=dict)
    refused: Counter[str] = field(default_factory=Counter)
    # Cascades whose checker failed, each once; every answer that reads one counts it too.
    checker_failed: int = 0

    @property
    def full(self) -> bool:
        """Whether the verifier also decides the claims the checker supported: on a full
        cascade, and on a confidence run, where every tier decides every claim."""
        return self.full_cascade or self.record_confidence

    async def judge_answer(self, answer: AnswerRow, item: Item, repeat: int) -> RepeatJudgment:
        """The answer's judgment in one repeat, within its reserved budget."""
        key, budget = f"{answer.answer_id}:{repeat}", self.spec.budgets.item_usd
        if not self.ledger.reserve(key, budget):
            return RepeatJudgment("ERROR", "budget_cut", "spend_cap")
        judgment = await self._judge(answer, item, repeat, budget)
        self.ledger.settle(key, judgment.usd)
        return judgment

    async def _judge(
        self, answer: AnswerRow, item: Item, repeat: int, budget: float
    ) -> RepeatJudgment:
        extraction, spent, failure = await self._extract(answer, item)
        if extraction is None:
            return RepeatJudgment("ERROR", "judge_failure", failure, usd=spent)
        if extraction.abstains:
            return RepeatJudgment("CORRECT" if item.gold.get("no_answer") else "WRONG", usd=spent)
        claims, dropped, cut = kept_claims(extraction, answer.answer, self.spec.claims)
        counted = partial(RepeatJudgment, dropped_quotes=dropped, cut_claims=cut)
        if not any(c.role == "operative" for c in claims):
            return counted("ERROR", "judge_failure", "no_operative_claim", usd=spent)
        decided: list[tuple[ExtractedClaim, ClaimDecision]] = []
        for claim in claims:
            # Checked between claims only: one cascade serves every answer to the item that
            # makes the claim in this repeat, so no one answer's budget may cut it.
            if spent >= budget:
                return counted("ERROR", "budget_cut", "item_budget", tuple(decided), usd=spent)
            decision = await self._decision(item, claim, repeat)
            spent += decision.usd
            decided.append((claim, decision))
        label, reason = answer_label(decided)
        detail = next((d.detail for _, d in decided if d.outcome == "error"), "")
        return counted(label, reason, detail, tuple(decided), usd=spent)

    async def _extract(self, answer: AnswerRow, item: Item) -> tuple[Extraction | None, float, str]:
        """(the extraction or None, what it cost, why it failed)."""
        model = self.spec.extract_model
        prompt = render(
            self.prompts.extract,
            rubric=self.prompts.rubric,
            question=item.question,
            answer=answer.answer,
            operative_max=str(self.spec.claims.operative_max),
            supporting_max=str(self.spec.claims.supporting_max),
        )

        text, usd, failure = await self._ask(model, prompt, EXTRACT_MAX_TOKENS, "extract")
        if text is None:
            return None, usd, failure
        try:
            return Extraction.model_validate_json(json_object_text(text)), usd, ""
        except ValueError as e:
            return None, usd, f"extract: {type(e).__name__}"

    async def _ask(
        self, model: str, prompt: str, max_tokens: int, step: str
    ) -> tuple[str | None, float, str]:
        """(the reply or None, what every billed reply cost, a failed send's included, why
        it failed). The request is sent again as the tool loop's are (`_retried`). A reply
        whose body is not JSON fails this request only."""
        usage: dict[str, Any] = {}

        async def send() -> str:
            async with self.model_sem:  # not held while a retry waits
                return await achat(
                    self.chat, model, prompt, max_tokens=max_tokens, json_object=True, usage=usage
                )

        text, failure = None, ""
        try:
            text = await _retried(send)
        except httpx.HTTPStatusError as e:
            failure = f"{step}: http {e.response.status_code}"
        except (httpx.HTTPError, ValueError) as e:
            failure = f"{step}: {type(e).__name__}"
        usd = turn_cost_usd(
            model, input_tokens=usage.get("tin", 0), output_tokens=usage.get("tout", 0)
        )
        return text, usd, failure

    async def _decision(self, item: Item, claim: ExtractedClaim, repeat: int) -> ClaimDecision:
        """The claim's decision. An equal claim of another answer to the item in the same
        repeat reads the one cascade's decision, whose cost and refusals count on the
        answer that ran it. The cascade is stored before anything is awaited, so two
        answers never both start it, and its key seeds the orders its decisions read."""
        key = f"{item.id}\0{claim_key(item.question, claim, repeat)}"
        if key in self.runs:
            return replace(await self.runs[key], usd=0.0, refused={})
        self.runs[key] = asyncio.create_task(self.cascade_claim(item, claim, repeat, seed=key))
        return await self.runs[key]

    async def _windows(self, item: Item, repeat: int) -> tuple[Window, ...]:
        """The checker's passages for the item in one repeat, fetched once."""
        key = f"{item.id}\0{repeat}"
        if key not in self.windows:
            self.windows[key] = asyncio.create_task(self._fetch_windows(item))
        return await self.windows[key]

    async def _fetch_windows(self, item: Item) -> tuple[Window, ...]:
        """Windows of each gold evidence document, read with `loom_fetch` under the
        verifier's token, so a checker decision cites what the run read. A document the
        token cannot read, or that is gone, gives none."""
        c = self.scoring.checker
        dispatcher = VerifierDispatcher(self.session, refuse_sql=False)
        out: list[Window] = []
        for evidence in gold_evidence(item):
            text = await fetched_document(dispatcher, evidence.model_dump(exclude_none=True))
            out += evidence_windows(evidence.source_uri, text, c.window_chars, c.window_overlap)
        return tuple(out)

    async def cascade_claim(
        self, item: Item, claim: ExtractedClaim, repeat: int, *, seed: str
    ) -> ClaimDecision:
        """The claim through the tiers: the checker when it is an assertion (no passage
        supports an absence) and there are windows of the item's gold evidence to read,
        then the verifier, then the second family, until one decides; an error ends the
        cascade, and a claim no tier decided is undecided. A full cascade also runs the
        verifier on what the checker supported, keeping the checker's decision; a
        confidence run runs every tier and keeps the first that decided. On those runs an
        error after a tier decided ends the cascade and leaves that decision standing."""
        question, record = item.question, self.record_confidence
        recorded: list[TierOutcome] = []
        decided: ClaimDecision | None = None
        failed = False
        checked = self.checker is not None and claim.shape == "assertion"
        windows = await self._windows(item, repeat) if checked else ()
        if windows:
            try:
                decided, support = await self.checker_decision(claim, windows)
            except CheckerError:
                failed = True
                self.checker_failed += 1
            else:
                recorded.append(
                    TierOutcome("checker", "escalated" if decided is None else "verified", support)
                )
                if decided is not None and not self.full:
                    return decided
        first, calls = await self.verify_claim(question, claim)
        tiers: list[tuple[AbstainTier, str, ClaimDecision | None]] = [
            ("verifier", self.spec.verifier_model, first)
        ]
        if self.spec.second_family is not None:
            tiers.append(("second_family", self.spec.second_family.model, None))
        usd, beside = 0.0, None
        for tier, model, opening in tiers:
            d = await self.tier_decision(tier, model, question, claim, calls, seed, opening)
            usd += d.usd
            recorded.append(TierOutcome(tier, d.outcome, d.confidence))
            if tier == "verifier" and decided is not None:
                beside = recorded[-1]
            if d.outcome == "error":
                decided = decided or d
                break
            if decided is None and stands(
                tier, d.confidence or 0.0, self.scoring.abstain_thresholds
            ):
                decided = d
            if decided is not None and not record:
                break
        return replace(
            decided or ClaimDecision("undecided", "abstained", tier="undecided"),
            calls=len(calls),
            usd=usd,
            refused=first.refused,
            checker_failed=failed,
            verifier=beside,
            tier_outcomes=tuple(recorded) if record else (),
        )

    async def checker_decision(
        self, claim: ExtractedClaim, windows: Sequence[Window]
    ) -> tuple[ClaimDecision | None, float]:
        """The checker's decision, None below its bar (it never refutes), and its support:
        the best window's, which the citation quotes."""
        assert self.checker is not None
        scores = await self.checker.scores(
            [(f"w{n}", claim.text, w.text) for n, w in enumerate(windows)]
        )
        n = max(range(len(windows)), key=lambda i: scores[f"w{i}"])
        support, window = scores[f"w{n}"], windows[n]
        if support < self.scoring.checker.support_min:
            return None, support
        citation = Citation(ref=window.source_uri, excerpt=best_span(window.text, claim.text))
        return ClaimDecision(
            "verified", "supported", (citation,), tier="checker", confidence=support
        ), support

    async def tier_decision(
        self,
        tier: AbstainTier,
        model: str,
        question: str,
        claim: ExtractedClaim,
        calls: Sequence[ToolCall],
        seed: str,
        opening: ClaimDecision | None,
    ) -> ClaimDecision:
        """A tier's decision over the verifier run's results, with its confidence: the
        run's own decision (`opening`) when there is one, then decisions over the results
        it read, each in another seeded order, up to `decision_repeats`, each checked
        against the run. When the run read too few results for an unused order, an order
        that comes again counts its one decision again: at temperature 0 the same prompt
        gives the same answer, so a second request would pay for nothing new. Any error is
        the tier's decision, with no confidence."""
        if opening is not None and opening.outcome == "error":
            return replace(opening, tier=tier)
        read = [c for c in calls if not c.is_error]
        count = self.spec.decision_repeats - (opening is not None)
        orders = seeded_orders(len(read), count, f"{seed}:{tier}")
        distinct = list(dict.fromkeys(orders))
        made = await asyncio.gather(
            *(self.decide_once(model, question, claim, read, order) for order in distinct)
        )
        by_order = dict(zip(distinct, made, strict=True))
        opened = [opening] if opening is not None else []
        decisions = [*opened, *(by_order[order] for order in orders)]
        usd = sum(d.usd for d in (*opened, *made))
        if error := next((d for d in decisions if d.outcome == "error"), None):
            return replace(error, usd=usd, tier=tier)
        d, confidence = vote(decisions)
        return replace(d, usd=usd, tier=tier, confidence=confidence)

    async def decide_once(
        self,
        model: str,
        question: str,
        claim: ExtractedClaim,
        read: Sequence[ToolCall],
        order: Sequence[int],
    ) -> ClaimDecision:
        """One decision over the run's results in `order`, checked against them."""
        prompt = render(
            self.prompts.decide,
            rubric=self.prompts.rubric,
            claim=claim_text(question, claim),
            results=render_results(read, order),
        )
        text, usd, failure = await self._ask(model, prompt, self.spec.budgets.max_tokens, "decide")
        if text is None:
            return ClaimDecision("error", "judge_failure", usd=usd, detail=failure)
        try:
            d = Decision.model_validate_json(json_object_text(text))
        except ValueError:
            return ClaimDecision("error", "judge_failure", usd=usd, detail="decision_unparseable")
        outcome, why = check_decision(d, claim, read)
        return ClaimDecision(outcome, why, tuple(d.citations), d.corrected_value, usd=usd)

    async def verify_claim(
        self, question: str, claim: ExtractedClaim
    ) -> tuple[ClaimDecision, list[ToolCall]]:
        """One blind verifier run, the question and the claim with the three read tools:
        its decision and the calls it made."""
        b = self.spec.budgets
        model = self.spec.verifier_model
        dispatcher = VerifierDispatcher(self.session)
        limits = LoopLimits(
            tool_calls=b.tool_calls_per_claim,
            tool_search_calls=0,  # no tool search is offered
            model_turns=b.model_turns,
            result_chars=b.result_chars,
            max_tokens=b.max_tokens,
            effort=VERIFIER_EFFORT,
        )
        calls: list[ToolCall] = []
        try:
            result = await run_loop(
                self.loop,
                model=model,
                system=self.prompts.verify,
                tools=self.tools,
                first_user=render_claim(question, claim),
                dispatcher=dispatcher,
                limits=limits,
                model_sem=self.model_sem,
            )
        except RefusedRequest as e:  # a request the API refuses: this claim only
            usd = observed_cost_usd(model, e.requests)  # the turns paid before it
            detail = f"loop: http {e.response.status_code}"
            decision = ClaimDecision("error", "judge_failure", usd=usd, detail=detail)
        else:
            decision = decide(result, claim, observed_cost_usd(model, result.requests))
            calls = result.calls
        self.refused.update(dispatcher.refused)
        return replace(decision, refused=dict(dispatcher.refused)), calls


def _tier_outcome(t: TierOutcome) -> dict[str, Any]:
    return {"tier": t.tier, "outcome": t.outcome, "confidence": t.confidence}


def _claim_row(repeat: int, claim: ExtractedClaim, d: ClaimDecision) -> dict[str, Any]:
    row: dict[str, Any] = {
        "repeat": repeat,
        "role": claim.role,
        "shape": claim.shape,
        "text": claim.text,
        "decision": d.outcome,
        "reason": d.reason,
        "detail": d.detail,
        "corrected_value": d.corrected_value,
        "citations": [c.model_dump() for c in d.citations],
        "calls": d.calls,
        "tier": d.tier,
        "confidence": d.confidence,
    }
    if d.verifier is not None:
        row["verifier"] = _tier_outcome(d.verifier)
    if d.tier_outcomes:
        row["tier_outcomes"] = [_tier_outcome(t) for t in d.tier_outcomes]
    return row


def grounding(decisions: Sequence[ClaimDecision]) -> dict[str, int]:
    """The checker against the verifier over the operative claims the checker supported
    and the verifier also decided: how many, and how many the verifier verified too."""
    beside = [d.verifier for d in decisions if d.tier == "checker" and d.verifier is not None]
    checked = [t for t in beside if t.outcome != "error"]
    return {"checked": len(checked), "agreed": sum(t.outcome == "verified" for t in checked)}


def judgment_row(
    answer: AnswerRow,
    item: Item,
    judge: str,
    budget_usd: float,
    repeats: Sequence[RepeatJudgment],
    *,
    with_grounding: bool = False,
) -> dict[str, Any]:
    """One answer's judgments line. It keeps no answer text: claims and excerpts stay for
    the people who audit the judge. `tiers` counts its operative claims by the tier that
    decided them, an error in none; `grounding` is counted `with_grounding`, on a run where
    the verifier also decides what the checker supported, else None."""
    labels = [r.label for r in repeats]
    label = majority_label(labels)
    errors = [(n, r) for n, r in enumerate(repeats) if r.label == "ERROR"]
    refused: Counter[str] = Counter()
    for r in repeats:
        for _, d in r.decided:
            refused.update(d.refused)
    operative = [d for r in repeats for c, d in r.decided if c.role == "operative"]
    tiers = Counter(d.tier for d in operative if d.outcome != "error")
    return {
        "answer_id": answer.answer_id,
        "item_id": answer.item_id,
        "arm": answer.arm,
        "trial": answer.trial,
        "cohort": item.cohort,
        "judge": judge,
        "repeat_labels": labels,
        "label": label,
        "reason": errors[0][1].reason if label == "ERROR" else None,
        "errors": [{"repeat": n, "reason": r.reason, "detail": r.detail} for n, r in errors],
        "usd": round(sum(r.usd for r in repeats), 6),
        "budget_usd": round(budget_usd * len(repeats), 6),
        "answer_chars": len(answer.answer),
        "answer_usd": answer.answer_usd,
        "arm_models": list(answer.models),
        "dropped_quotes": sum(r.dropped_quotes for r in repeats),
        "cut_claims": sum(r.cut_claims for r in repeats),
        "supporting_refuted": sum(
            c.role == "supporting" and d.outcome == "refuted" for r in repeats for c, d in r.decided
        ),
        "refused": {kind: refused[kind] for kind in REFUSALS},
        "tiers": {t: tiers[t] for t in TIERS},
        "grounding": grounding(operative) if with_grounding else None,
        "checker_supported": bool(operative) and all(d.tier == "checker" for d in operative),
        "checker_failed": sum(d.checker_failed for r in repeats for _, d in r.decided),
        "claims": [_claim_row(n, c, d) for n, r in enumerate(repeats) for c, d in r.decided],
    }


# ---------------------------------------------------------------- preflight


def input_lines(items: Mapping[str, Item], answers: Sequence[AnswerRow]) -> list[str]:
    """Answered items whose gold no person wrote or verified, and answers the run cannot
    judge. An item no answer names is not judged, so its gold is not read."""
    named = {a.item_id for a in answers}
    lines = [
        f"items: {why}"
        for item in items.values()
        if item.id in named and (why := gold_refusal(item))
    ]
    seen: set[str] = set()
    answered: set[tuple[str, str, int]] = set()
    for a in answers:
        if a.item_id not in items:
            lines.append(f"answers: {a.answer_id}: item {a.item_id} is not in --items")
        if a.answer_id in seen:
            lines.append(f"answers: {a.answer_id}: the answer id is repeated")
        seen.add(a.answer_id)
        if (a.item_id, a.arm, a.trial) in answered:
            lines.append(
                f"answers: {a.answer_id}: arm {a.arm} already answers item {a.item_id} in "
                f"trial {a.trial}"
            )
        answered.add((a.item_id, a.arm, a.trial))
        if not a.models:
            lines.append(
                f"answers: {a.answer_id}: no models; name the models that answered so the "
                "circular check can run"
            )
    return lines


def evidence_lines(items: Mapping[str, Item]) -> list[str]:
    """Items whose gold evidence the grounding checker can neither read nor cite."""
    lines = []
    for item in items.values():
        try:
            gold_evidence(item)
        except ValueError as e:
            lines.append(f"items: {e}")
    return lines


def model_lines(spec: VerifierSpec) -> list[str]:
    """Models the spend cap cannot price or the tool loop cannot serve, missing keys, and a
    second family that is the verifier's."""
    second = (spec.second_family.model,) if spec.second_family else ()
    models = dict.fromkeys((spec.extract_model, spec.verifier_model, *second))
    lines = family_lines(spec) + [
        f"model {m} has no price in the price table; the spend cap cannot hold"
        for m in models
        if not is_priced(m)
    ]
    if not is_claude(spec.verifier_model):
        lines.append(f"verifier_model {spec.verifier_model} is not served by the bench tool loop")
    keys = {("ANTHROPIC_API_KEY" if is_claude(m) else "OPENAI_API_KEY"): m for m in models}
    return lines + [
        f"{key} is not set; {m} needs it" for key, m in keys.items() if not os.environ.get(key)
    ]


def family_lines(spec: VerifierSpec) -> list[str]:
    """A second family declared as the verifier's, or whose model runs on the verifier's
    provider: a declared family cannot hide one provider."""
    sf = spec.second_family
    if sf is None:
        return []
    if sf.family == sf.verifier_family:
        return [
            f"second_family: {sf.family} is the verifier's family; the cascade needs another family"
        ]
    provider = provider_for_model(sf.model, "")
    if provider and provider == provider_for_model(spec.verifier_model, ""):
        return [
            f"second_family: {sf.model} runs on {provider}, the verifier's provider; the cascade "
            "needs another family"
        ]
    return []


async def checker_lines(
    spec: VerifierSpec, checker: GroundingChecker | None, *, flag_url: str
) -> list[str]:
    """A spec that names a checker no URL reaches, a URL given for a spec that names none,
    and a checker whose reported identity is not the spec's: the fingerprint covers it."""
    if not spec.grounding_checker:
        if flag_url:
            return [
                "--grounding-url is set, but the judge spec names no grounding_checker; name "
                "the identity the checker reports there, so the fingerprint covers it"
            ]
        return []
    if checker is None:
        return [
            f"the judge spec names grounding checker {spec.grounding_checker}; pass "
            f"--grounding-url or set {GROUNDING_URL_ENV}"
        ]
    try:
        identity = await checker.reported()
    except CheckerError as e:
        return [f"grounding checker at {checker.url} could not be read ({e})"]
    if identity != spec.grounding_checker:
        return [
            f"grounding checker at {checker.url} reports {identity}; the judge spec names "
            f"{spec.grounding_checker}; the fingerprint covers the checker"
        ]
    return []


def _reach(org: str, namespaces: Iterable[str]) -> str:
    return f"{org}/{','.join(sorted(namespaces))}"


def _mint_hint(reach: Reach) -> str:
    return (
        "mint a viewer token with exactly the declared reach, for a subject that holds no "
        f"grant: loom mint-token --subject verifier --org {reach.org} --namespaces "
        f"{','.join(reach.namespaces)} --roles viewer"
    )


async def _json(sent: Awaitable[httpx.Response]) -> Any:
    """The answer's JSON. httpx.HTTPError for an error status, ValueError for an answer
    that is not JSON."""
    r = await sent
    r.raise_for_status()
    return r.json()


async def token_lines(
    client: httpx.AsyncClient, base_url: str, token: str, reach: Reach
) -> list[str]:
    """A token that is not read-only, or whose reach is not exactly the spec's. Its reach
    is what it claims (`/v1/whoami`) and every namespace the server lets it read
    (`namespace.list_accessible`): a flat token also reads where its subject holds a
    grant, at the grant's role. One that reads org-wide or names `*` never equals a
    declared list. A repository the org lets every member read is readable under any
    token of the org, and no reach leaves it out."""
    try:
        await require_read_only(base_url, "verifier", token)
    except RefusedToken as e:
        return [f"the verifier token is refused: {e.why}; {_mint_hint(reach)}"]
    auth = {"Authorization": f"Bearer {token}"}
    try:
        me = await _json(client.get(f"{base_url}/v1/whoami", headers=auth))
    except (httpx.HTTPError, ValueError) as e:
        return [f"/v1/whoami could not be read ({type(e).__name__}); the reach is unchecked"]
    org = str(me.get("org") or "")
    namespaces = {str(n) for n in me.get("namespaces") or ()}
    namespaces |= {str(n) for n in me.get("ns_roles") or ()}
    if me.get("reads_org"):
        namespaces.add("*")
    if org == reach.org:
        listing = client.post(
            f"{base_url}/v1/namespace.list_accessible", json={"org": org}, headers=auth
        )
        try:
            listed = NamespaceListAccessibleOutput.model_validate(await _json(listing))
        except (httpx.HTTPError, ValueError) as e:
            name = type(e).__name__
            return [f"namespace.list_accessible could not be read ({name}); the reach is unchecked"]
        held = [f"{r.role} on namespace '{r.namespace}'" for r in listed.rows if r.role != "viewer"]
        if held:
            return [
                f"the verifier token is refused: it holds {', '.join(held)}; {_mint_hint(reach)}"
            ]
        namespaces |= {r.namespace for r in listed.rows}
        if listed.wildcard_role:
            namespaces.add("*")
    if org == reach.org and namespaces == set(reach.namespaces):
        return []
    return [
        f"the verifier token reaches {_reach(org, namespaces)}; the judge spec declares "
        f"{_reach(reach.org, reach.namespaces)}; {_mint_hint(reach)}"
    ]


async def listing_lines(
    session: McpSession, base_url: str, spec: VerifierSpec
) -> tuple[list[str], list[Mapping[str, Any]]]:
    """(refusals, the three read tools' live descriptors): a listing that lacks one, or
    whose digest is not the spec's, refuses."""
    try:
        await session.open()
        live = verifier_descriptors(await session.list_tools())
    except (httpx.HTTPError, McpError, ValueError) as e:
        return [f"the context listing at {base_url} could not be read ({type(e).__name__})"], []
    missing = [n for n in VERIFIER_TOOLS if n not in {d["name"] for d in live}]
    if missing:
        return [f"the context listing at {base_url} lacks {', '.join(missing)}"], []
    sha, pinned = toolset_sha256(live), spec.verifier_toolset_sha256
    if sha == pinned:
        return [], live
    checkout = verifier_descriptors(await offline_listing())
    diff = (
        listing_diff(_tool_hashes(checkout), _tool_hashes(live))
        if toolset_sha256(checkout) == pinned
        else "this checkout's listing differs from the spec too; run claim_verifier.py toolset"
    )
    return [
        f"the context listing {base_url} serves ({sha[:12]}) differs from the judge spec's "
        f"toolset ({pinned[:12]}): {diff}; the fingerprint covers the toolset, so pin the new "
        "digest and measure a new trust snapshot"
    ], []


# ---------------------------------------------------------------- commands


def _refused(lines: Sequence[str]) -> int:
    print("\n".join(lines), file=sys.stderr)
    return 2


def _load_inputs(args: argparse.Namespace) -> tuple[VerifierSpec, dict[str, Item], list[AnswerRow]]:
    return (
        load_spec(Path(args.spec)),
        read_items(Path(args.items)),
        read_answers(Path(args.answers)),
    )


async def run(args: argparse.Namespace, transport: httpx.AsyncBaseTransport | None = None) -> int:
    """`run`: every check before any model call, each refusal printed and exit 2; then
    each answer and repeat, and `judgments.jsonl` and `run.json` in `--out`."""
    try:
        spec, items, answers = _load_inputs(args)
        config, scoring = judge_config(spec, Path(args.scoring))
    except (OSError, ValueError) as e:
        return _refused([str(e)])
    lines = input_lines(items, answers) + model_lines(spec)
    if spec.grounding_checker:
        lines += evidence_lines(items)
    if args.held_out or args.record_confidence:
        # The two halves: a confidence run chooses the thresholds on the answers outside the
        # held-out half, and a held-out run measures trust on the rest.
        if scoring.holdout is None:
            flag = "--held-out" if args.held_out else "--record-confidence"
            lines.append(
                f"{flag}: {args.scoring} has no held-out half; set its holdout (seed, share) "
                "before the confidence run"
            )
        else:
            held = scoring.holdout.holds_out
            answers = [a for a in answers if held(a.answer_id) == args.held_out]
    high = len(answers) * args.repeats * spec.budgets.item_usd
    if high > args.max_spend_usd:
        lines.append(
            f"the high estimate ${high:,.2f} is above --max-spend-usd ${args.max_spend_usd:,.2f}"
        )
    token = os.environ.get(args.token_env, "")
    base_url = args.base_url.rstrip("/")
    key = {"x-api-key": os.environ.get("ANTHROPIC_API_KEY", ""), "anthropic-version": "2023-06-01"}
    async with (
        httpx.AsyncClient(transport=transport, timeout=120.0) as loom,
        httpx.AsyncClient(transport=transport, timeout=300.0) as chat,
        httpx.AsyncClient(transport=transport, timeout=300.0, headers=key) as loop,
    ):
        session = McpSession(
            loom,
            base_url,
            token,
            name="claim-verifier",
            endpoint_query="toolset=context",
            headers={},
        )
        url = args.grounding_url or os.environ.get(GROUNDING_URL_ENV, "")
        checker = (
            GroundingChecker(
                chat, url, spec.grounding_checker, batch_pairs=scoring.checker.batch_pairs
            )
            if url and spec.grounding_checker
            else None
        )
        lines += await checker_lines(spec, checker, flag_url=args.grounding_url)
        try:
            live: list[Mapping[str, Any]] = []
            if not token:
                lines.append(f"{args.token_env} holds no token")
            else:
                lines += await token_lines(loom, base_url, token, spec.reach)
                refusals, live = await listing_lines(session, base_url, spec)
                lines += refusals
            if lines:
                return _refused(lines)
            judge = fingerprint(config)
            print(f"judge {judge}")
            if args.held_out:
                print(f"the held-out half: {len(answers)} answers")
            elif args.record_confidence:
                print(f"outside the held-out half: {len(answers)} answers")
            print(f"spend cap: ${args.max_spend_usd:,.2f}")
            # Every tool offered from the first request: no tool search step.
            tools = [
                {k: v for k, v in t.items() if k != "defer_loading"}
                for t in anthropic_tools(live, "")
            ]
            sem = asyncio.Semaphore(args.concurrency)
            ledger = SpendLedger(args.max_spend_usd)
            v = Verifier(
                spec,
                load_prompts(spec),
                tools,
                session,
                chat,
                loop,
                ledger,
                sem,
                scoring=scoring,
                checker=checker,
                full_cascade=args.full_cascade,
                record_confidence=args.record_confidence,
            )
            rows = await _judge_all(v, items, answers, args.repeats, args.concurrency, judge)
            _write(Path(args.out), rows, v, args, judge)
        finally:
            await session.close()
    return 0


async def _judge_all(
    v: Verifier,
    items: Mapping[str, Item],
    answers: Sequence[AnswerRow],
    repeats: int,
    concurrency: int,
    judge: str,
) -> list[dict[str, Any]]:
    """Each answer's row, its repeats judged apart, `concurrency` answers at once."""
    slots = asyncio.Semaphore(concurrency)

    async def one(answer: AnswerRow, repeat: int) -> RepeatJudgment:
        async with slots:
            return await v.judge_answer(answer, items[answer.item_id], repeat)

    judged = await asyncio.gather(*(one(a, r) for a in answers for r in range(repeats)))
    budget = v.spec.budgets.item_usd
    return [
        judgment_row(
            a,
            items[a.item_id],
            judge,
            budget,
            judged[n * repeats : (n + 1) * repeats],
            with_grounding=v.full,
        )
        for n, a in enumerate(answers)
    ]


def coverage_line(
    coverage: float, by_tier: Sequence[tuple[str, float]], alpha: float | None
) -> str:
    """The share of operative claims the cascade decided, by tier, and its risk level."""
    tiers = ", ".join(f"{t} {share:.4f}" for t, share in by_tier) or "no operative claim"
    risk = "no abstention" if alpha is None else f"alpha {alpha:g}"
    return f"coverage {coverage:.4f} ({tiers}); {risk}"


def _write(
    out: Path, rows: Sequence[Mapping[str, Any]], v: Verifier, args: argparse.Namespace, judge: str
) -> None:
    out.mkdir(parents=True, exist_ok=True)
    with (out / "judgments.jsonl").open("w", encoding="utf-8") as f:
        f.writelines(json.dumps(row, sort_keys=True) + "\n" for row in rows)
    coverage, by_tier = tier_coverage(row["tiers"] for row in rows)
    second = [v.spec.second_family.model] if v.spec.second_family else []
    if v.record_confidence:
        mode = "record_confidence"
    elif v.full_cascade:
        mode = "full_cascade"
    else:
        mode = "cascade"
    summary = {
        "judge": judge,
        "spec_sha256": file_digest(Path(args.spec)),
        "models": [v.spec.extract_model, v.spec.verifier_model, *second],
        "grounding_checker": v.spec.grounding_checker,
        "mode": mode,
        "alpha": v.scoring.alpha,
        "coverage": coverage,
        "coverage_by_tier": dict(by_tier),
        "checker_failed": v.checker_failed,
        "answers": len(rows),
        "repeats": args.repeats,
        "spend": v.ledger.summary(),
        "refused": {kind: v.refused[kind] for kind in REFUSALS},
        "labels": dict(Counter(row["label"] for row in rows)),
        "errors_by_reason": dict(Counter(e["reason"] for row in rows for e in row["errors"])),
        "claims_by_reason": dict(Counter(c["reason"] for row in rows for c in row["claims"])),
    }
    (out / "run.json").write_text(json.dumps(summary, indent=1, sort_keys=True) + "\n")
    print(f"wrote {out / 'judgments.jsonl'}: {len(rows)} answers; spent ${v.ledger.spent:,.4f}")
    if v.record_confidence:
        print(
            "confidence run: every tier decided every claim; choose the thresholds with "
            "judge_calibration.py --mode thresholds. These rows carry no verdict."
        )
    else:
        print(coverage_line(coverage, by_tier, v.scoring.alpha))


def _arm_lines(
    rows_of: Mapping[str, Sequence[Mapping[str, Any]]], alpha: float | None
) -> list[str]:
    """Length, cost and the cascade's coverage beside the verdict, never scored."""
    lines = ["answer length and cost, beside the verdict and not scored:"]
    for arm, rows in rows_of.items():
        n = len(rows)
        chars = sum(int(r.get("answer_chars") or 0) for r in rows) / n
        answer_usd = sum(float(r.get("answer_usd") or 0) for r in rows) / n
        judge_usd = sum(float(r.get("usd") or 0) for r in rows)
        lines.append(
            f"  {arm}: answers={n} mean answer_chars={chars:.0f} mean answer_usd=${answer_usd:.4f} "
            f"judge_usd=${judge_usd:.4f} judge_usd per answer=${judge_usd / n:.4f}"
        )
        coverage, by_tier = tier_coverage(r["tiers"] for r in rows)
        lines.append(f"  {arm}: {coverage_line(coverage, by_tier, alpha)}")
    rows = [r for group in rows_of.values() for r in group]
    reasons = Counter(e["reason"] for r in rows for e in r.get("errors") or ())
    refused = Counter(
        {k: sum(int((r.get("refused") or {}).get(k) or 0) for r in rows) for k in REFUSALS}
    )
    lines.append(
        "  judge errors: " + (", ".join(f"{k}={n}" for k, n in sorted(reasons.items())) or "none")
    )
    lines.append("  verifier refusals: " + " ".join(f"{k}={refused[k]}" for k in REFUSALS))
    return lines


def _gold_of(items: Mapping[str, Item], item_ids: set[str]) -> GoldProvenance | None:
    missing = sorted(item_ids - items.keys())
    if missing:
        raise ValueError(f"items {', '.join(missing)} are judged but not in --items")
    return require_people_gold([{"id": i, "gold": items[i].gold} for i in sorted(item_ids)])


def _refuse_judged_twice(path: str, rows_of: Mapping[str, Sequence[Mapping[str, Any]]]) -> None:
    """ValueError naming each arm's item and trial judged more than once, as a run resumed
    into its own file or two files joined hold: that answer would count twice."""
    twice = [
        f"arm {arm} item {item} trial {trial}"
        for arm, group in rows_of.items()
        for (item, trial), n in Counter((r.get("item_id"), r.get("trial")) for r in group).items()
        if n > 1
    ]
    if twice:
        raise ValueError(f"{path}: judged twice: {'; '.join(twice)}")


def _refuse_cohorts_apart(
    path: str, rows: Sequence[Mapping[str, Any]], items: Mapping[str, Item]
) -> None:
    """ValueError for `--by`, which reads an item's cohort both from its judgments and from
    `items`, so the two must agree: a judgment without a cohort refuses, and so does one
    whose cohort differs from its item's in `items`, as when `--items` is not the file
    that was judged. With `--from-run`, such an item would otherwise count in two cohorts:
    its judgments in theirs, its trials that broke before an answer in the one `items`
    names."""
    if any(not r.get("cohort") for r in rows):
        raise ValueError(f"{path}: a judgment has no cohort, which --by reads")
    apart = sorted(
        {
            (str(r["item_id"]), str(r["cohort"]))
            for r in rows
            if str(r["cohort"]) != items[str(r["item_id"])].cohort
        }
    )
    if apart:
        raise ValueError(
            f"{path}: a judgment's cohort is not its item's in --items: "
            + "; ".join(f"item {i} judged in {c}, listed in {items[i].cohort}" for i, c in apart)
        )


def gate(args: argparse.Namespace) -> int:
    """`gate`: arm B against arm A over one judgments file of one judge, under its trust
    snapshot and the few-cluster rule. ERROR answers, and with `--from-run` the run's
    trials that broke before an answer, are broken runs of their arm, never WRONG. Rows of
    other arms are not compared. `--by cohort` adds each cohort's gate after the pooled
    one, whose verdict alone sets the exit code."""
    try:
        rows = [row for _, row in _jsonl(Path(args.judgments))]
        rows_of = {arm: [r for r in rows if r.get("arm") == arm] for arm in (args.a, args.b)}
        if empty := [arm for arm, group in rows_of.items() if not group]:
            raise ValueError(f"{args.judgments}: no answers of arm {', '.join(empty)}")
        _refuse_judged_twice(args.judgments, rows_of)
        compared = [r for group in rows_of.values() for r in group]
        if any("tier_outcomes" in c for r in compared for c in r.get("claims") or ()):
            raise ValueError(
                f"{args.judgments} is a --record-confidence run: its rows choose thresholds "
                "and carry no verdict; gate a run without that flag"
            )
        judged = require_one_fingerprint(
            *(
                {"judge": rows_fingerprint(g, source=f"arm {arm}"), "source": f"arm {arm}"}
                for arm, g in rows_of.items()
            )
        )
        config, scoring = judge_config(load_spec(Path(args.spec)), Path(args.scoring))
        if judged != (fp := fingerprint(config)):
            raise ValueError(
                f"{args.judgments} was judged by {judged}; --spec and --scoring describe {fp}"
            )
        items = read_items(Path(args.items))
        gold = _gold_of(items, {str(r["item_id"]) for r in compared})
        if args.by:
            _refuse_cohorts_apart(args.judgments, compared, items)
        receipts = _run_receipts(args.from_run, items)
        ctx = judge_context(
            args,
            fingerprint=judged,
            judge_models=config.models,
            arms={
                arm: [m for r in g for m in r.get("arm_models") or ()] for arm, g in rows_of.items()
            },
            gold=gold,
        )
    except (OSError, ValueError) as e:
        return _refused([str(e)])
    result = _paired(args, rows_of, ctx, receipts)
    lines = [*result.lines(), *_arm_lines(rows_of, scoring.alpha)]
    if args.by:
        lines += _cohort_lines(args, rows_of, ctx, receipts, items)
    print("\n".join(lines))
    return GATE_EXIT[result.verdict]


def _run_receipts(folder: str | None, items: Mapping[str, Item]) -> list[TrialRecord]:
    """The trials of the `--from-run` folder that broke before an answer; none without one.
    A ValueError of `run_trials` is raised again under the folder's name."""
    if not folder:
        return []
    try:
        return run_trials(Path(folder), items)[1]
    except ValueError as e:
        raise ValueError(f"{folder}: {e}") from e


def _paired(
    args: argparse.Namespace,
    rows_of: Mapping[str, Sequence[Mapping[str, Any]]],
    judge: JudgeContext,
    receipts: Sequence[TrialRecord],
    *,
    confirm_few_clusters: int = FEW_CLUSTERS,
) -> GateResult | WithheldResult:
    """Arm B against arm A over `rows_of`, an answer keyed by its item and trial and
    clustered by its item, under the few-cluster rule unless `confirm_few_clusters` is 0.
    ERROR answers and the `receipts`, trials that broke before an answer, are broken runs
    of their arm."""
    a, b = (rows_of[arm] for arm in (args.a, args.b))
    labels = [{(r["item_id"], r["trial"]): list(r["repeat_labels"]) for r in g} for g in (a, b)]
    broken = [
        {(t.case_id, t.trial): t.broken for t in receipts if t.arm == arm}
        | {(r["item_id"], r["trial"]): r["reason"] for r in rows_of[arm] if r["label"] == "ERROR"}
        for arm in (args.a, args.b)
    ]
    return gate_from_args(
        args,
        labels[0],
        labels[1],
        judge=judge,
        clusters={(r["item_id"], r["trial"]): str(r["item_id"]) for r in (*a, *b)},
        broken_a=broken[0],
        broken_b=broken[1],
        confirm_few_clusters=confirm_few_clusters,
    )


def _cohort_lines(
    args: argparse.Namespace,
    rows_of: Mapping[str, Sequence[Mapping[str, Any]]],
    judge: JudgeContext,
    receipts: Sequence[TrialRecord],
    items: Mapping[str, Item],
) -> list[str]:
    """`--by cohort`: the gate of each cohort the judgments or the compared arms' receipts
    name, under the pooled gate's judge and the few-cluster rule. A receipt counts in its
    item's cohort in `items`, the one `gate` holds each judgment to, so an item whose every
    compared trial broke, which no judgment names, counts in its cohort as in the pooled
    gate. A cohort of fewer than `RULES.min_units` items is reported, never gated: it
    prints its gate's lines without a verdict, so the rule, which confirms a verdict, is
    off. No cohort changes the exit code, which the pooled verdict sets."""
    receipts_of: dict[str, list[TrialRecord]] = {}
    for t in receipts:
        if t.arm in rows_of:
            receipts_of.setdefault(items[t.case_id].cohort, []).append(t)
    cohorts = {str(r["cohort"]) for g in rows_of.values() for r in g} | receipts_of.keys()
    lines = ["by cohort, beside the pooled verdict, which alone sets the exit code:"]
    for cohort in sorted(cohorts):
        of = {arm: [r for r in g if str(r["cohort"]) == cohort] for arm, g in rows_of.items()}
        broke = receipts_of.get(cohort, [])
        n = len({r["item_id"] for g in of.values() for r in g} | {t.case_id for t in broke})
        gated = n >= RULES.min_units
        result = _paired(args, of, judge, broke, confirm_few_clusters=FEW_CLUSTERS if gated else 0)
        if gated:
            lines.append(f"cohort {cohort}: {plural(n, 'item')}, gated")
            lines += [f"  {line}" for line in result.lines()]
        else:
            lines.append(
                f"cohort {cohort}: {plural(n, 'item')}, below {RULES.min_units}: reported, "
                "not gated"
            )
            lines += [f"  {line}" for line in _reported(result)]
    return lines


def _reported(result: GateResult | WithheldResult) -> list[str]:
    """A reported cohort's gate lines without any verdict: its run health and its
    intervals, observed and, under a trust snapshot of the judge, judge-calibrated; or why
    it has none."""
    lines = result.lines(verdict=False)
    if isinstance(result, WithheldResult):
        lines.append(f"no interval: withheld — {result.reason}")
    return lines


def _trial_rule(answers_per_item: Collection[int]) -> str:
    """The trial rule a suite body states: a majority of each item's answers."""
    lo, hi = min(answers_per_item), max(answers_per_item)
    return f"majority of {lo}" if lo == hi else f"majority of {lo} to {hi}"


def suite_body(args: argparse.Namespace) -> int:
    """`suite-body`: a release-tier `knowledge.suites.submit_results` body, without `org`
    and `namespace`, from one arm's judgments of one judge. Each item is a case under its
    own id: `pass` when its majority label is CORRECT, `fail` when WRONG, `unavailable`
    when every judgment of the item errored. The server checks the cases and the
    revision."""
    try:
        rows = [row for _, row in _jsonl(Path(args.judgments))]
        arms = sorted({str(r.get("arm")) for r in rows})
        if args.arm:
            rows = [r for r in rows if r.get("arm") == args.arm]
        elif len(arms) > 1:
            raise ValueError(
                f"{args.judgments} holds the answers of arms {', '.join(arms)}; name the arm "
                "that ran the candidate with --arm"
            )
        if not rows:
            of_arm = f" of arm {args.arm}" if args.arm else ""
            raise ValueError(f"{args.judgments}: no answers{of_arm}")
        _refuse_judged_twice(args.judgments, {args.arm or arms[0]: rows})
        judge = rows_fingerprint(rows, source=args.judgments)
    except (OSError, ValueError) as e:
        return _refused([str(e)])
    labels: dict[str, list[str]] = {}
    for r in rows:
        labels.setdefault(str(r["item_id"]), []).append(str(r["label"]))
    outcomes = [
        {
            "case_id": item,
            "candidate": SUITE_OUTCOMES.get(majority_label(labels[item]), "unavailable"),
        }
        for item in sorted(labels)
    ]
    target = {"memory_key": args.memory_key} if args.memory_key else {"source_uri": args.source_uri}
    body = {
        "suite": args.suite,
        "revision": args.revision,
        **target,
        "content_sha256": args.content_sha256,
        "outcomes": outcomes,
        "config": {
            "model": args.model,
            "grader": "claim_verifier",
            "trials": _trial_rule([len(v) for v in labels.values()]),
            "tier": "release",
            "judge": judge,
        },
    }
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(body, indent=1) + "\n", encoding="utf-8")
    counts = Counter(o["candidate"] for o in outcomes)
    print(
        f"wrote {args.out}: {len(outcomes)} cases, {counts['pass']} pass, {counts['fail']} fail, "
        f"{counts['unavailable']} unavailable; judge {judge}. Record it with "
        f"`loom suites submit {args.out} --namespace <namespace> --apply`"
    )
    return 0


def answers(args: argparse.Namespace) -> int:
    """`answers`: a read-surface run folder's answers as an `--answers` file. The trials
    that broke before an answer and the items whose answers cannot be judged are listed
    apart. Nothing is written when a file cannot be read, a trial's item is not in
    `--items`, a transcript does not hold its trial's answer, or a trial's answer is not
    an `--answers` line."""
    try:
        items = read_items(Path(args.items))
    except (OSError, ValueError) as e:
        return _refused([str(e)])
    try:
        rows, broken, unjudged = run_answers(Path(args.from_run), items)
    except ValueError as e:
        return _refused([f"{args.from_run}: {e}"])
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text("".join(row.model_dump_json() + "\n" for row in rows), encoding="utf-8")
    lines = [
        f"wrote {out}: {len(rows)} answers; broken trials left out: {len(broken)}; "
        f"items not judged: {len(unjudged)}"
    ]
    lines += [f"  arm {t.arm} item {t.case_id} trial {t.trial}: {t.broken}" for t in broken]
    lines += [f"  {why}" for _, why in sorted(unjudged.items())]
    print("\n".join(lines))
    return 0


async def toolset() -> int:
    """`toolset`: the digest of this checkout's three read tools, for a judge spec."""
    descriptors = verifier_descriptors(await offline_listing())
    missing = [n for n in VERIFIER_TOOLS if n not in {d["name"] for d in descriptors}]
    if missing:
        print(f"this checkout's context listing lacks {', '.join(missing)}", file=sys.stderr)
        return 1
    print(toolset_sha256(descriptors))
    return 0


def _repeats(value: str) -> int:
    n = int(value)
    if not 1 <= n <= REPEATS_MAX:
        raise argparse.ArgumentTypeError(f"between 1 and {REPEATS_MAX}")
    return n


def _at_least_one(value: str) -> int:
    n = int(value)
    if n < 1:
        raise argparse.ArgumentTypeError("1 or more")
    return n


def _usd(value: str) -> float:
    usd = float(value)
    if not usd > 0:
        raise argparse.ArgumentTypeError("a positive amount")
    return usd


def _sha256(value: str) -> str:
    if not _SHA256.fullmatch(value):
        raise argparse.ArgumentTypeError("64 lower-case hex characters, as the server served it")
    return value


def _suite_body_parser(sub: Any) -> None:
    s = sub.add_parser(
        "suite-body",
        help="write a release-tier knowledge.suites.submit_results body from one arm's judgments",
    )
    s.add_argument("--judgments", required=True, help="a run's judgments.jsonl")
    s.add_argument(
        "--arm",
        default="",
        help="the arm whose answers ran the candidate; needed when the file holds several",
    )
    s.add_argument("--suite", required=True, help="the suite whose cases the items are")
    s.add_argument("--revision", type=_at_least_one, required=True, help="the suite's revision")
    target = s.add_mutually_exclusive_group(required=True)
    target.add_argument("--memory-key", help="the memory key the candidate content is for")
    target.add_argument("--source-uri", help="the document the candidate content is a revision of")
    s.add_argument(
        "--content-sha256",
        type=_sha256,
        required=True,
        help="the candidate content's content_sha256, as the server served it",
    )
    s.add_argument("--model", required=True, help="the model that answered")
    s.add_argument("--out", required=True, help="the file the body is written to")


def _parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    sub = ap.add_subparsers(dest="command", required=True)
    sub.add_parser("toolset", help="print the digest of this checkout's three read tools")
    r = sub.add_parser("run", help="judge every answer, paid; refuses before any model call")
    g = sub.add_parser("gate", help="arm B against arm A from one judgments file")
    for p in (r, g):
        p.add_argument("--spec", required=True, help="the judge spec (JSON)")
        p.add_argument("--scoring", default=str(ROOT / SCORING_PATH), help="the scoring file")
        p.add_argument("--items", required=True, help="JSONL: {id, cohort, question, gold}")
    r.add_argument("--answers", required=True, help="JSONL: one answer of one arm and trial a line")
    r.add_argument("--base-url", default=os.environ.get("LOOM_BASE_URL", "http://localhost:7777"))
    r.add_argument("--token-env", default="LOOM_TOKEN", help="the variable holding a viewer token")
    r.add_argument("--max-spend-usd", type=_usd, required=True, help="the run's spend cap")
    r.add_argument(
        "--repeats",
        type=_repeats,
        default=GATE_REPEATS,
        help=f"1 to {REPEATS_MAX}; default {GATE_REPEATS}",
    )
    r.add_argument(
        "--concurrency", type=_at_least_one, default=4, help="answers and model requests at once"
    )
    r.add_argument(
        "--grounding-url",
        default="",
        help=f"the grounding checker the spec names (default: ${GROUNDING_URL_ENV})",
    )
    r.add_argument(
        "--full-cascade",
        action="store_true",
        help="also run the verifier on the claims the checker supported, keeping the "
        "checker's decision: the run that measures how often the two agree",
    )
    half = r.add_mutually_exclusive_group()
    half.add_argument(
        "--record-confidence",
        action="store_true",
        help="judge only the answers outside the scoring file's held-out half, running every "
        "tier on every claim and recording each tier's decision and confidence, for "
        "judge_calibration.py --mode thresholds; its rows carry no verdict",
    )
    half.add_argument(
        "--held-out",
        action="store_true",
        help="judge only the answers in the scoring file's held-out half, the ones its "
        "trust snapshot reads",
    )
    r.add_argument("--out", required=True, help="the folder judgments.jsonl and run.json go to")
    g.add_argument("--judgments", required=True, help="a run's judgments.jsonl")
    g.add_argument("--a", required=True, help="the base arm")
    g.add_argument("--b", required=True, help="the arm compared against it")
    g.add_argument(
        "--by",
        choices=("cohort",),
        default="",
        help="also gate each cohort of the judgments and the --from-run receipts; a cohort "
        f"of fewer than {RULES.min_units} items prints its interval as reported, and only "
        "the pooled verdict sets the exit code",
    )
    g.add_argument(
        "--from-run",
        default="",
        help="the read_surface.py run folder the answers came from: its trials that broke "
        "before an answer are broken runs of their arm",
    )
    add_gate_arguments(g, repeats=False, credit=False, verdict=False)  # it prints the verdict
    _suite_body_parser(sub)
    a = sub.add_parser("answers", help="write a read_surface.py run's answers as --answers")
    a.add_argument("--from-run", required=True, help="the read_surface.py run folder")
    a.add_argument(
        "--items",
        required=True,
        help="the run's items: the trials of an item whose gold no person wrote or verified "
        "are left out",
    )
    a.add_argument("--out", required=True, help="the JSONL file the answers are written to")
    return ap


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    if args.command == "toolset":
        return asyncio.run(toolset())
    if args.command == "run":
        return asyncio.run(run(args))
    if args.command == "suite-body":
        return suite_body(args)
    if args.command == "answers":
        return answers(args)
    return gate(args)


if __name__ == "__main__":
    sys.exit(main())
