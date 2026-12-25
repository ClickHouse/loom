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

An answer is ERROR when any decision errored, CORRECT when every operative claim is
verified, and WRONG otherwise. An answer that declines to answer is CORRECT on a
no-answer item and WRONG on any other.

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
        --items ITEMS --judgments DIR/judgments.jsonl --a ARM --b ARM
    PYTHONPATH=$PWD .venv/bin/python bench/claim_verifier.py suite-body \\
        --judgments DIR/judgments.jsonl --suite NAME --revision N --content-sha256 HEX \\
        (--memory-key KEY | --source-uri URI) --model MODEL --out results.json

`run` pays two models for every answer and repeat: it runs on request only. `suite-body`
writes a release-tier `knowledge.suites.submit_results` body that names the judge, for
`loom suites submit`.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import re
import sys
from collections import Counter
from collections.abc import Awaitable, Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from functools import partial
from pathlib import Path
from typing import Any, Final, Literal

import httpx
from pydantic import BaseModel, ConfigDict, Field

from bench._gate import (
    GATE_REPEATS,
    GoldProvenance,
    GoldProvenanceError,
    MixedFingerprintError,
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
    observed_cost_usd,
    run_loop,
)
from bench.judge_configs import SPEC_JUDGES, config_from
from bench.judges import achat, is_claude
from server.core.naming import DECLARED_ID
from server.identity.api.models import NamespaceListAccessibleOutput
from server.observability.cost_accumulator import is_priced, turn_cost_usd
from server.observability.judge_trust import (
    JudgeConfig,
    file_digest,
    fingerprint,
    json_digest,
    text_digest,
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
PROMPT_FILES: Final = ("extract.md", "verify.md")
RUBRIC_FILE: Final = "rubric.md"
# The context listing's read tools: search.query, knowledge.get and live.query.
VERIFIER_TOOLS: Final = ("loom_search", "loom_fetch", "loom_query")
# The effort every verifier request sends (`output_config.effort`).
VERIFIER_EFFORT: Final = "medium"
SQL_KEYS: Final = frozenset({"sql", "statement", "query_sql"})
EXCERPT_MIN, EXCERPT_MAX, VALUE_MAX = 12, 1000, 300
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
# What `gate` exits with: 0 on pass, 1 on fail, 3 on any other verdict, 2 when it refuses.
GATE_EXIT: Final[Mapping[str, int]] = {"pass": 0, "fail": 1}
# A suite case's outcome by its item's majority label; any other label is `unavailable`.
SUITE_OUTCOMES: Final[Mapping[str, str]] = {"CORRECT": "pass", "WRONG": "fail"}
_SHA256: Final = re.compile(r"[0-9a-f]{64}")

Outcome = Literal["verified", "refuted", "unverifiable", "error"]
Reason = Literal[
    "supported",
    "contradicted",
    "no_evidence",
    "citation_missing",
    "citation_not_read",
    "refutation_without_value",
    "refutation_unsupported",
    "absence_not_exhaustive",
    "judge_failure",
    "budget_cut",
]
Label = Literal["CORRECT", "WRONG", "ERROR"]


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


class VerifierSpec(_Strict):
    """The judge's configuration, which a run's plan names. Every field but `reach` (where
    it reads) and `prompts_dir` (whose files count by their bytes) is a fingerprint input."""

    extract_model: str = Field(min_length=1, max_length=128)
    verifier_model: str = Field(min_length=1, max_length=128)  # served by the bench tool loop
    budgets: Budgets
    claims: ClaimCounts = ClaimCounts()
    reach: Reach
    verifier_toolset_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    prompts_dir: str = "bench/rubrics/claim_verifier"  # relative to the checkout


class Scoring(_Strict):
    version: Literal[1] = 1
    label_rule: Literal["all_operative_verified"] = "all_operative_verified"


def load_spec(path: Path) -> VerifierSpec:
    return VerifierSpec.model_validate_json(path.read_bytes())


def judge_config(spec: VerifierSpec, scoring_path: Path) -> JudgeConfig:
    """The judge's configuration: both models; the prompt files' bytes; the rubric's bytes;
    the budgets; the scoring file's bytes with the reply schemas; the three tools' digest;
    and the code, constants and fixed budgets its bench/judge_configs.py entry names, from
    building the prompts and sending the requests to reading the replies."""
    Scoring.model_validate_json(scoring_path.read_bytes())
    prompts = ROOT / spec.prompts_dir
    code = config_from(SPEC_JUDGES[JUDGE])
    budgets = {**spec.budgets.model_dump(), **spec.claims.model_dump(), **dict(code.budgets)}
    return JudgeConfig(
        models=(spec.extract_model, spec.verifier_model),
        prompt_sha256=text_digest(
            *(file_digest(prompts / name) for name in PROMPT_FILES), code.prompt_sha256
        ),
        rubric_sha256=file_digest(prompts / RUBRIC_FILE),
        budgets=tuple(sorted(budgets.items())),
        scoring_sha256=text_digest(
            file_digest(scoring_path),
            code.scoring_sha256,
            json_digest([m.model_json_schema() for m in (Extraction, Decision)]),
        ),
        verifier_toolset_sha256=spec.verifier_toolset_sha256,
    )


def pinned_config() -> JudgeConfig:
    """The example spec's configuration, which bench/judge_configs.py pins."""
    return judge_config(load_spec(ROOT / EXAMPLE_SPEC), ROOT / SCORING_PATH)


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


def render_claim(question: str, claim: ExtractedClaim) -> list[dict[str, Any]]:
    """The verifier's first message: the item's question and the claim, and nothing of the
    answer the claim came from."""
    shape = (
        "an absence: it says that something does not exist, did not happen or is not recorded"
        if claim.shape == "absence"
        else "an assertion"
    )
    text = f"Question: {question}\n\nThe claim to check, {shape}:\n{claim.text}"
    return [{"type": "text", "text": text}]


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
    result's `coverage.complete` is kept in the call's trace."""

    def __init__(self, session: McpSession) -> None:
        self.session = session
        self.refused: Counter[str] = Counter()

    async def call(self, name: str, args: dict[str, Any], *, call_id: str = "") -> ToolOutcome:
        if name not in VERIFIER_TOOLS:
            return self._refuse("tool", "")
        op, _ = op_of({"params": {"name": name, "arguments": args}})
        if op is None or not op.read_only:
            return self._refuse("write", op.name if op else "")
        if sql_text(args):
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


# ---------------------------------------------------------------- decisions


class Citation(_Strict):
    ref: str = Field(min_length=1, max_length=256)  # the hit ref, address or handle cited
    excerpt: str = Field(min_length=EXCERPT_MIN, max_length=EXCERPT_MAX)


class Decision(_Strict):
    decision: Literal["verified", "refuted", "unverifiable"]
    citations: list[Citation] = Field(default_factory=list, max_length=5)
    corrected_value: str | None = Field(default=None, max_length=VALUE_MAX)


@dataclass(frozen=True, slots=True)
class ClaimDecision:
    """One claim's decision as the checks leave it, and what its verifier run cost."""

    outcome: Outcome
    reason: Reason
    citations: tuple[Citation, ...] = ()
    corrected_value: str | None = None
    calls: int = 0
    usd: float = 0.0
    detail: str = ""  # what failed, for an error
    refused: Mapping[str, int] = field(default_factory=dict)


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


def answer_label(
    decided: Sequence[tuple[ExtractedClaim, ClaimDecision]],
) -> tuple[Label, Reason | None]:
    """ERROR with the first error's reason when any decision errored, CORRECT when every
    operative claim is verified, else WRONG. Supporting claims never move the label."""
    for _, d in decided:
        if d.outcome == "error":
            return "ERROR", d.reason
    if all(d.outcome == "verified" for c, d in decided if c.role == "operative"):
        return "CORRECT", None
    return "WRONG", None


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


def load_prompts(spec: VerifierSpec) -> Prompts:
    d = ROOT / spec.prompts_dir
    rubric = (d / RUBRIC_FILE).read_text(encoding="utf-8")
    verify = render((d / "verify.md").read_text(encoding="utf-8"), rubric=rubric)
    return Prompts((d / "extract.md").read_text(encoding="utf-8"), verify, rubric)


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
    """What every answer's judgment shares: the spec, the clients, the session, the spend
    ledger and the verifier runs by `claim_key`."""

    spec: VerifierSpec
    prompts: Prompts
    tools: list[dict[str, Any]]  # the three read tools as the verifier is offered them
    session: McpSession
    chat: httpx.AsyncClient  # the extraction model's requests carry their own key
    loop: httpx.AsyncClient  # built with the Anthropic key and version headers
    ledger: SpendLedger
    model_sem: asyncio.Semaphore
    runs: dict[str, asyncio.Task[ClaimDecision]] = field(default_factory=dict)
    refused: Counter[str] = field(default_factory=Counter)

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
            if spent >= budget:
                return counted("ERROR", "budget_cut", "item_budget", tuple(decided), usd=spent)
            decision = await self._decision(item.question, claim, repeat)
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

        usage: dict[str, Any] = {}  # every billed reply, a failed send's included

        async def send() -> str:
            async with self.model_sem:  # not held while a retry waits
                return await achat(
                    self.chat,
                    model,
                    prompt,
                    max_tokens=EXTRACT_MAX_TOKENS,
                    json_object=True,
                    usage=usage,
                )

        def usd() -> float:
            return turn_cost_usd(
                model, input_tokens=usage.get("tin", 0), output_tokens=usage.get("tout", 0)
            )

        try:
            text = await _retried(send)
        except httpx.HTTPStatusError as e:
            return None, usd(), f"extract: http {e.response.status_code}"
        except httpx.HTTPError as e:
            return None, usd(), f"extract: {type(e).__name__}"
        try:
            return Extraction.model_validate_json(json_object_text(text)), usd(), ""
        except ValueError as e:
            return None, usd(), f"extract: {type(e).__name__}"

    async def _decision(self, question: str, claim: ExtractedClaim, repeat: int) -> ClaimDecision:
        """The claim's decision. An equal claim of another answer in the same repeat reads
        the one run's decision, whose cost and refusals count on the answer that ran it."""
        key = claim_key(question, claim, repeat)
        if key in self.runs:
            return replace(await self.runs[key], usd=0.0, refused={})
        self.runs[key] = asyncio.create_task(self.verify_claim(question, claim))
        return await self.runs[key]

    async def verify_claim(self, question: str, claim: ExtractedClaim) -> ClaimDecision:
        """One blind verifier run: the question and the claim, the three read tools."""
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
        self.refused.update(dispatcher.refused)
        return replace(decision, refused=dict(dispatcher.refused))


def _claim_row(repeat: int, claim: ExtractedClaim, d: ClaimDecision) -> dict[str, Any]:
    return {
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
    }


def judgment_row(
    answer: AnswerRow, item: Item, judge: str, budget_usd: float, repeats: Sequence[RepeatJudgment]
) -> dict[str, Any]:
    """One answer's judgments line. It keeps no answer text: claims and excerpts stay for
    the people who audit the judge."""
    labels = [r.label for r in repeats]
    label = majority_label(labels)
    errors = [(n, r) for n, r in enumerate(repeats) if r.label == "ERROR"]
    refused: Counter[str] = Counter()
    for r in repeats:
        for _, d in r.decided:
            refused.update(d.refused)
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
        "claims": [_claim_row(n, c, d) for n, r in enumerate(repeats) for c, d in r.decided],
    }


# ---------------------------------------------------------------- preflight


def input_lines(items: Mapping[str, Item], answers: Sequence[AnswerRow]) -> list[str]:
    """Items whose gold no person wrote or verified, and answers the run cannot judge."""
    lines = []
    for item in items.values():
        try:
            require_people_gold([{"id": item.id, "gold": item.gold}])
        except GoldProvenanceError as e:
            lines.append(f"items: {e}")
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


def model_lines(spec: VerifierSpec) -> list[str]:
    """Models the spend cap cannot price or the tool loop cannot serve, and missing keys."""
    models = dict.fromkeys((spec.extract_model, spec.verifier_model))
    lines = [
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
        config = judge_config(spec, Path(args.scoring))
    except (OSError, ValueError) as e:
        return _refused([str(e)])
    lines = input_lines(items, answers) + model_lines(spec)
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
            print(f"spend cap: ${args.max_spend_usd:,.2f}")
            # Every tool offered from the first request: no tool search step.
            tools = [
                {k: v for k, v in t.items() if k != "defer_loading"}
                for t in anthropic_tools(live, "")
            ]
            sem = asyncio.Semaphore(args.concurrency)
            ledger = SpendLedger(args.max_spend_usd)
            v = Verifier(spec, load_prompts(spec), tools, session, chat, loop, ledger, sem)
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
        judgment_row(a, items[a.item_id], judge, budget, judged[n * repeats : (n + 1) * repeats])
        for n, a in enumerate(answers)
    ]


def _write(
    out: Path, rows: Sequence[Mapping[str, Any]], v: Verifier, args: argparse.Namespace, judge: str
) -> None:
    out.mkdir(parents=True, exist_ok=True)
    with (out / "judgments.jsonl").open("w", encoding="utf-8") as f:
        f.writelines(json.dumps(row, sort_keys=True) + "\n" for row in rows)
    summary = {
        "judge": judge,
        "spec_sha256": file_digest(Path(args.spec)),
        "models": [v.spec.extract_model, v.spec.verifier_model],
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


def _arm_lines(rows_of: Mapping[str, Sequence[Mapping[str, Any]]]) -> list[str]:
    """Length and cost beside the verdict, never scored."""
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


def gate(args: argparse.Namespace) -> int:
    """`gate`: arm B against arm A over one judgments file of one judge, under its trust
    snapshot. ERROR answers are broken runs of their arm, never WRONG."""
    try:
        rows = [row for _, row in _jsonl(Path(args.judgments))]
        rows_of = {arm: [r for r in rows if r.get("arm") == arm] for arm in (args.a, args.b)}
        if empty := [arm for arm, group in rows_of.items() if not group]:
            raise ValueError(f"{args.judgments}: no answers of arm {', '.join(empty)}")
        twice = [
            f"arm {arm} item {item} trial {trial}"
            for arm, group in rows_of.items()
            for (item, trial), n in Counter(
                (r.get("item_id"), r.get("trial")) for r in group
            ).items()
            if n > 1
        ]
        if twice:
            raise ValueError(f"{args.judgments}: judged twice: {'; '.join(twice)}")
        judged = require_one_fingerprint(
            *(
                {"judge": rows_fingerprint(g, source=f"arm {arm}"), "source": f"arm {arm}"}
                for arm, g in rows_of.items()
            )
        )
        config = judge_config(load_spec(Path(args.spec)), Path(args.scoring))
        if judged != (fp := fingerprint(config)):
            raise ValueError(
                f"{args.judgments} was judged by {judged}; --spec and --scoring describe {fp}"
            )
        gold = _gold_of(read_items(Path(args.items)), {str(r["item_id"]) for r in rows})
        ctx = judge_context(
            args,
            fingerprint=judged,
            judge_models=config.models,
            arms={
                arm: [m for r in g for m in r.get("arm_models") or ()] for arm, g in rows_of.items()
            },
            gold=gold,
        )
    except (OSError, ValueError, MixedFingerprintError, GoldProvenanceError) as e:
        return _refused([str(e)])
    a, b = (rows_of[arm] for arm in (args.a, args.b))
    labels = [{(r["item_id"], r["trial"]): list(r["repeat_labels"]) for r in g} for g in (a, b)]
    broken = [
        {(r["item_id"], r["trial"]): r["reason"] for r in g if r["label"] == "ERROR"}
        for g in (a, b)
    ]
    result = gate_from_args(
        args,
        labels[0],
        labels[1],
        judge=ctx,
        clusters={(r["item_id"], r["trial"]): str(r["item_id"]) for r in rows},
        broken_a=broken[0],
        broken_b=broken[1],
    )
    print("\n".join([*result.lines(), *_arm_lines(rows_of)]))
    return GATE_EXIT.get(result.verdict, 3)


def _trial_rule(answers: Collection[int]) -> str:
    """The trial rule a suite body states: a majority of each item's answers."""
    lo, hi = min(answers), max(answers)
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
        judge = rows_fingerprint(rows, source=args.judgments)
    except (OSError, ValueError, MixedFingerprintError) as e:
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
    Path(args.out).write_text(json.dumps(body, indent=1) + "\n", encoding="utf-8")
    counts = Counter(o["candidate"] for o in outcomes)
    print(
        f"wrote {args.out}: {len(outcomes)} cases, {counts['pass']} pass, {counts['fail']} fail, "
        f"{counts['unavailable']} unavailable; judge {judge}. Record it with "
        f"`loom suites submit {args.out} --namespace <namespace> --apply`"
    )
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


def _revision(value: str) -> int:
    n = int(value)
    if n < 1:
        raise argparse.ArgumentTypeError("a revision is 1 or more")
    return n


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
    s.add_argument("--revision", type=_revision, required=True, help="the suite's revision")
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
    r.add_argument("--out", required=True, help="the folder judgments.jsonl and run.json go to")
    g.add_argument("--judgments", required=True, help="a run's judgments.jsonl")
    g.add_argument("--a", required=True, help="the base arm")
    g.add_argument("--b", required=True, help="the arm compared against it")
    add_gate_arguments(g, repeats=False, credit=False, verdict=False)  # it prints the verdict
    _suite_body_parser(sub)
    return ap


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    if args.command == "toolset":
        return asyncio.run(toolset())
    if args.command == "run":
        return asyncio.run(run(args))
    if args.command == "suite-body":
        return suite_body(args)
    return gate(args)


if __name__ == "__main__":
    sys.exit(main())
