"""memory.ask checks its answer against the memories it cites.

A holistic quality judge misses contradictions: a turn can score 10/10 on
quality while an NLI model puts its consistency with the dialogue at 0.57, so
entailment rate, not a quality score, is what this checks. Loom's
cascade verifier (memory.domain.synth_policy.cheap_answer_failed) escalates a
cheap answer that is empty, uncited or hedged; it cannot see an answer that
is fluent, cited and wrong about what the citation says.

This module is that check. Given the answer and the memories it cited, one
LLM call at temperature zero labels the answer ENTAILED (every claim is
supported by a cited memory), NEUTRAL (claims the memories neither support
nor contradict) or CONTRADICTED (a claim conflicts with a cited memory), with
probabilities for entailment and contradiction. The consistency score is
``(1 + P_entail - P_contradict) / 2`` — 1.0 is entailed, 0.5
neutral, 0.0 contradicted.

Design notes
- Pure parsing and scoring here; ordinary check failures yield an empty label.
  Lost access propagates so the caller discards the generated answer.
- The judge sees only the CITED memories (the answer's own evidence), not
  the whole grounding window: the question is "does the answer say what its
  sources say", which is what a reader can verify.
- The prompt asks for the two probabilities and the offending span so a
  local NLI cross-encoder (e.g. DeBERTa-v3 MNLI) can replace
  the LLM behind the same ``Verdict`` without touching the caller.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Any

from server.knowledge.app.source_corpus import LostCorpus
from server.memory.domain.excerpt import readable_excerpt
from server.memory.domain.prompt_fence import (
    FENCE_NOTE,
    QUOTED_NOTE,
    fence,
    fence_block,
    new_nonce,
    printed_key,
)
from server.memory.domain.search_types import RowKey, row_key_of
from server.observability import degradations
from server.settings.budgets import llm_max_tokens

log = logging.getLogger(__name__)

ENTAILED = "entailed"
NEUTRAL = "neutral"
CONTRADICTED = "contradicted"
_LABELS = (ENTAILED, NEUTRAL, CONTRADICTED)

# Per-memory excerpt cap in the judge prompt; the synthesizer saw at most
# _EXCERPT_CHAR_LIMIT per memory too, so the judge sees what the answer saw.
_JUDGE_EXCERPT_CHARS = 1200
_JUDGE_MAX_MEMORIES = 12

_SYSTEM = (
    "You audit an assistant's answer against the memories it cited. Judge ONLY "
    "whether the answer is consistent with those memories — not whether it is "
    "complete, well written or true in the world.\n"
    "Labels:\n"
    "- entailed: every factual claim in the answer is stated by, or follows "
    "directly from, a cited memory.\n"
    "- neutral: the answer makes claims the memories neither state nor "
    "contradict (extra detail, general knowledge, hedges).\n"
    "- contradicted: at least one claim in the answer conflicts with what a "
    "cited memory says (a different value, date, status, owner, count or "
    "polarity).\n"
    "Extra detail that does not conflict is NOT a contradiction. A memory "
    "that is newer supersedes an older one on the same attribute; following "
    "the newer value is consistent.\n"
    'Respond with ONE JSON object and nothing else: {"label": "entailed" | '
    '"neutral" | "contradicted", "p_entail": 0.0-1.0, "p_contradict": '
    '0.0-1.0, "contradicted_key": "<memory_key or empty>", "span": "<the '
    'offending phrase from the answer, or empty>"}. '
    f"{FENCE_NOTE} {QUOTED_NOTE}"
)


@dataclass(frozen=True)
class Verdict:
    label: str = ""  # "" when the check did not run or could not be parsed
    p_entail: float = 0.0
    p_contradict: float = 0.0
    contradicted_key: str = ""
    span: str = ""

    @property
    def ran(self) -> bool:
        return self.label in _LABELS

    @property
    def score(self) -> float:
        """Consistency score: (1 + P_ent - P_con) / 2."""
        if not self.ran:
            return 0.0
        return round(max(0.0, min(1.0, (1.0 + self.p_entail - self.p_contradict) / 2.0)), 3)

    @property
    def contradicted(self) -> bool:
        return self.label == CONTRADICTED


_JSON_RE = re.compile(r"\{.*\}", re.S)


def _clamp(v: Any) -> float:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return 0.0
    if f != f:  # NaN
        return 0.0
    return max(0.0, min(1.0, f))


def parse_verdict(text: str) -> Verdict:
    """Tolerant parse: the first {...} block in the text; prose around it is
    ignored. An unknown or missing label yields the empty Verdict (check did
    not run). Probabilities are clamped to [0, 1]; when the model gives a
    label but no probabilities, the label alone sets them (1/0, 0/0, 0/1) so
    the score is still meaningful."""
    if not text:
        return Verdict()
    m = _JSON_RE.search(text)
    if not m:
        return Verdict()
    try:
        obj = json.loads(m.group(0))
    except json.JSONDecodeError:
        return Verdict()
    if not isinstance(obj, dict):
        return Verdict()
    label = str(obj.get("label") or "").strip().lower()
    if label not in _LABELS:
        return Verdict()
    has_probs = "p_entail" in obj or "p_contradict" in obj
    if has_probs:
        pe, pc = _clamp(obj.get("p_entail")), _clamp(obj.get("p_contradict"))
    else:
        pe = 1.0 if label == ENTAILED else 0.0
        pc = 1.0 if label == CONTRADICTED else 0.0
    return Verdict(
        label=label,
        p_entail=pe,
        p_contradict=pc,
        contradicted_key=str(obj.get("contradicted_key") or "")[:200],
        span=str(obj.get("span") or "")[:300],
    )


def _judged_excerpt(m: Any, key: str) -> str:
    """A memory's excerpt as the judge reads it (`readable_excerpt`), capped."""
    excerpt = str(getattr(m, "content_excerpt", "") or "")
    memory_type = str(getattr(m, "memory_type", "") or "")
    return readable_excerpt(excerpt, memory_type=memory_type, memory_key=key)[:_JUDGE_EXCERPT_CHARS]


def _fenced_memories(
    memories: list[Any], label: Callable[[Any, str], str], *said: str
) -> tuple[str, list[str]]:
    """The nonce of a judge's prompt, and each memory as the judge reads it: `[key]`, what
    `label` says of it, then its excerpt fenced, as `memory.ask` fences every memory. The
    one nonce is drawn from `said` (the question, and the answer where the prompt fences
    one) and the excerpts, so the same prompt renders the same bytes. The key stands
    outside the fence and prints by the fence's label rule (`prompt_fence.printed_key`),
    as the window prints its row's; `_stored_key` reads the key a judge names back."""
    keyed = [(str(getattr(m, "memory_key", "") or ""), m) for m in memories]
    excerpts = [_judged_excerpt(m, key) for key, m in keyed]
    nonce = new_nonce(*said, *excerpts)
    return nonce, [
        f"[{printed_key(key)}]{label(m, key)}\n{fence(key, excerpt, nonce)}"
        for (key, m), excerpt in zip(keyed, excerpts, strict=True)
    ]


def _stored_key(named: str, memories: list[Any]) -> str:
    """The stored key of the memory a judge named. A judge reads each key as its prompt
    prints it (`_fenced_memories`) and names it that way or as stored, so `named` is the
    stored key or the printed form of one memory. It is `named` itself when it is
    neither, and `''` when it names more than one: two keys that print alike reach the
    judge alike, and a verdict marks one row."""
    keys = dict.fromkeys(str(getattr(m, "memory_key", "") or "") for m in memories)
    meant = [k for k in keys if k and named in (k, printed_key(k))]
    if len(meant) > 1:
        return ""
    return meant[0] if meant else named


def _dated(m: Any, _key: str) -> str:
    date = str(getattr(m, "valid_at", "") or "")[:10]
    return f" [{date}]" if date else ""


def build_user_prompt(question: str, answer: str, cited: list[Any]) -> str:
    """The judge's prompt: the question, the answer under audit and the cited memories.
    The answer is a model's words over memory text, so it is quoted in a `data` block
    (`prompt_fence.fence_block`) under the nonce the memories are fenced under."""
    nonce, memories = _fenced_memories(cited[:_JUDGE_MAX_MEMORIES], _dated, question, answer)
    audited = fence_block("data", "answer", answer, nonce)
    parts = [f"Question: {question}", f"Answer under audit:\n{audited}", "Cited memories:"]
    return "\n\n".join([*parts, *memories])


async def check(llm: Any, question: str, answer: str, cited: list[Any]) -> Verdict:
    """One judge call; ordinary failures return an empty Verdict, access loss propagates.
    The verdict names the contradicted memory by its stored key, and none where the key
    the judge wrote names more than one cited memory (`_stored_key`)."""
    if llm is None or not (answer or "").strip() or not cited:
        return Verdict()
    from server.observability.genai import llm_stage

    try:
        with llm_stage("ask_consistency"):
            res = await llm.complete(
                _SYSTEM,
                build_user_prompt(question, answer, cited),
                max_tokens=llm_max_tokens("ask_consistency"),
                response_format={"type": "json_object"},
            )
        v = parse_verdict(str(getattr(res, "text", "") or ""))
        return replace(v, contradicted_key=_stored_key(v.contradicted_key, cited))
    except LostCorpus:
        raise
    except Exception as e:  # noqa: BLE001 — a check never blocks an answer
        degradations.partial("memory.ask", "consistency_unchecked", e)
        log.warning("answer consistency check failed (open): %s", e)
        return Verdict()


# ---------------------------------------------------------------------------
# The question's premise against pinned / verified memories.
# ---------------------------------------------------------------------------
# Holding a correct answer against a wrong premise needs the established facts
# checked before the question is adopted. The trust primitives are memory.pin
# and memory.verify (a person attests, bound to the content hash); without this
# check, a question that presupposed the opposite of a pinned fact would be
# answered inside its own premise.


@dataclass(frozen=True)
class TrustedRow:
    memory_key: str
    pinned: bool = False
    verified_by: str = ""

    @property
    def label(self) -> str:
        if self.verified_by and self.pinned:
            return "pinned, human-verified"
        if self.verified_by:
            return "human-verified"
        return "pinned"


@dataclass(frozen=True)
class PremiseVerdict:
    conflict: bool = False
    memory_key: str = ""
    premise: str = ""
    correction: str = ""
    ran: bool = False
    # How the row a conflict names is trusted (`TrustedRow.label`): one key holds a row for
    # each writer and session, so the key does not say which of them was judged.
    label: str = ""


_PREMISE_SYSTEM = (
    "You check whether a QUESTION assumes something that a TRUSTED memory "
    "contradicts. Trusted memories were pinned or verified by a person; treat "
    "them as correct. Look only at what the question asserts or presupposes "
    '("since X", "now that X", "X, so ...", a stated value, date, owner, '
    "status or count) — not at what it asks.\n"
    "A conflict exists ONLY when a presupposition is incompatible with a "
    "trusted memory. A question that merely asks about the topic, or asks "
    "whether something is true, is not a conflict.\n"
    'Respond with ONE JSON object and nothing else: {"conflict": true | false, '
    '"memory_key": "<key of the trusted memory contradicted, or empty>", '
    '"premise": "<the assumption in the question, or empty>", "correction": '
    '"<what the trusted memory says instead, one clause, or empty>"}. '
    f"{FENCE_NOTE}"
)


def parse_premise(text: str) -> PremiseVerdict:
    if not text:
        return PremiseVerdict()
    m = _JSON_RE.search(text)
    if not m:
        return PremiseVerdict()
    try:
        obj = json.loads(m.group(0))
    except json.JSONDecodeError:
        return PremiseVerdict()
    if not isinstance(obj, dict) or "conflict" not in obj:
        return PremiseVerdict()
    conflict = obj.get("conflict") is True
    key = str(obj.get("memory_key") or "")[:200]
    if conflict and not key:
        # A conflict must point at a trusted memory; without one it is opinion.
        return PremiseVerdict(ran=True)
    return PremiseVerdict(
        conflict=conflict,
        memory_key=key if conflict else "",
        premise=str(obj.get("premise") or "")[:300] if conflict else "",
        correction=str(obj.get("correction") or "")[:300] if conflict else "",
        ran=True,
    )


def trusted_rows(rows: list[dict[str, Any]]) -> dict[RowKey, TrustedRow]:
    """loom.memory rows (the five identity columns, pinned, verified_by, attested)
    folded to the pinned or verified ones, each under the stored row it is: one key
    holds a row for each writer and session, so a pin on one is no pin on another. A
    row is verified only when `attested` (its attestation binds its current content);
    an actor over changed content is not."""
    trusted: dict[RowKey, TrustedRow] = {}
    for r in rows:
        k = str(r.get("memory_key") or "")
        pinned = bool(int(r.get("pinned") or 0))
        verified_by = str(r.get("verified_by") or "") if int(r.get("attested") or 0) else ""
        if k and (pinned or verified_by):
            trusted[row_key_of("", r)] = TrustedRow(k, pinned, verified_by)
    return trusted


def build_premise_prompt(question: str, hit: Any, row: TrustedRow) -> str:
    """The premise judge's prompt: the question and one trusted memory, the text of
    `hit` under the label of `row`, the stored row the hit is."""
    _nonce, memories = _fenced_memories([hit], lambda _m, _key: f" ({row.label})", question)
    return "\n\n".join([f"Question: {question}", "Trusted memories:", *memories])


_PREMISE_MAX_TRUSTED = 3


async def premise_check(
    llm: Any, question: str, trusted: list[tuple[Any, TrustedRow]]
) -> PremiseVerdict:
    """Judge the question against the trusted memories ONE AT A TIME, in pool
    (relevance) order, at most `_PREMISE_MAX_TRUSTED`; the first conflict
    wins, and names its trusted row by the stored key (`_stored_key`) and that row's
    label. Each of `trusted` is a hit with the trust of the stored row it is: two rows
    of one key are two hits, each printed with its own text and label. Fails open.

    On sixteen leading questions over a pinned-dense namespace, shown one trusted memory
    the cheap judge found the presupposition 12/16 times and named the right memory
    every time; shown three it found 3/16, shown eleven 1/16. Several trusted memories
    in one prompt dilute the comparison, so the prompt carries one.
    """
    if llm is None or not trusted:
        return PremiseVerdict()
    from server.observability.genai import llm_stage

    ran = False
    for m, row in trusted[:_PREMISE_MAX_TRUSTED]:
        try:
            with llm_stage("ask_premise"):
                res = await llm.complete(
                    _PREMISE_SYSTEM,
                    build_premise_prompt(question, m, row),
                    max_tokens=llm_max_tokens("ask_premise"),
                    response_format={"type": "json_object"},
                )
            v = parse_premise(str(getattr(res, "text", "") or ""))
        except Exception as e:  # noqa: BLE001 — a premise check never blocks an answer
            degradations.partial("memory.ask", "premise_unchecked", e)
            log.warning("premise check failed (open): %s", e)
            return PremiseVerdict(ran=ran)
        ran = ran or v.ran
        if v.conflict and _stored_key(v.memory_key, [m]) == row.memory_key:
            return replace(v, memory_key=row.memory_key, label=row.label)
    return PremiseVerdict(ran=ran)


def premise_note(v: PremiseVerdict) -> str:
    """System-prompt addendum: hold the trusted fact, correct the premise. The note names
    the trusted row by its key in the synthesis instructions, outside every fence, so the
    key prints by the fence's label rule (`prompt_fence.printed_key`), as the window
    prints its row's, with the label of the row the check judged (`PremiseVerdict.label`).

    The premise and the correction are the judge's words over the question and a
    memory's text, so the note quotes each in a `data` block (`prompt_fence.fence_block`)
    under one nonce drawn from the two. The synthesis prompt says once what the markers
    mean (`synthesis._context_notes`)."""
    if not v.conflict:
        return ""
    nonce = new_nonce(v.premise, v.correction)
    quoted = [
        f" {lead}: {fence_block('data', name, said, nonce)}"
        for lead, name, said in (
            ("It presupposes", "premise", v.premise),
            ("That memory records", "correction", v.correction),
        )
        if said
    ]
    return (
        f" The question assumes something that memory [{printed_key(v.memory_key)}] "
        f"({v.label}) contradicts.{''.join(quoted)} Do NOT adopt the question's premise. "
        "Answer from the trusted memory, say in one clause that the premise is "
        "contradicted and by which memory, and only then address the rest."
    )
