"""The rerank seam: an optional cross-encoder pass over the fused head, or the
listwise pick over the ranking's header lines, budgeted and fail-open."""

from __future__ import annotations

import asyncio
import json
import logging
import re
from typing import Any

from server.code.app.search_legs import MODEL_LEG_MIN_MS
from server.code.app.spans import code_span
from server.code.domain.units import CodeUnit
from server.core.errors import ModelCallRefused
from server.core.llm_free import reads_llm_free
from server.llm import customer
from server.memory.domain.rerank_names import BUILTIN_PICK
from server.observability import degradations
from server.settings import settings

logger = logging.getLogger(__name__)


async def _rerank_stage(
    plan: tuple[str, int, int, Any],
    query: str,
    ranked: list[CodeUnit],
    work: dict[str, Any],
    result: Any,
) -> tuple[list[CodeUnit], frozenset[str]]:
    """The rerank seam: the reranker of `plan` (see `_rerank_plan`) over the head of the
    ranking, or its listwise pick (`_pick_units`). Fail-open; the fused order is kept on
    any failure. Returns the ranking and the ids of the units the model ordered, none
    when it did not run or failed open: it leaves their scores as they were, so a stage
    after it that sorts by score reads the ids to keep them where it put them."""
    rerank_endpoint, top, chars, picker = plan
    if not rerank_endpoint:
        return ranked, frozenset()
    # under a budget: skipped when what is left cannot pay for it, cut at what is left
    budget = result.budget
    left_ms = None if budget is None else budget.left_ms() - _PAGE_RESERVE_MS
    floor_ms = _RERANK_MIN_MS if picker is None else MODEL_LEG_MIN_MS
    if budget is not None and left_ms is not None and left_ms < floor_ms:
        budget.drop("rerank skipped")
        return ranked, frozenset()
    with code_span("search.rerank", results=min(len(ranked), top)):
        try:
            async with asyncio.timeout(None if left_ms is None else left_ms / 1000.0):
                if picker is not None:
                    ranked, ordered, said = await _pick_units(picker, query, ranked)
                else:
                    ranked, reranked = await _rerank_units(
                        rerank_endpoint,
                        query,
                        ranked,
                        top=top,
                        excerpt_chars=chars,
                    )
                    ordered, said = (min(len(ranked), top) if reranked else 0), ""
        except TimeoutError:
            if budget is not None:
                budget.drop("rerank cut at the deadline")
            return ranked, frozenset()
    if not ordered and not said:
        if picker is not None:
            work["pick_failed"] = 1  # the call or its reply: the answer is not replayed
        return ranked, frozenset()
    # only an order the model produced is named, beside what the explanation holds
    work["inline_rerank_used"] = 1
    result.pick_confidence = said
    extra = "rerank=" + (
        f"pick({said}, picks={ordered})" if said else rerank_endpoint.split(":")[0]
    )
    prior = result.score_explanation_extra
    result.score_explanation_extra = f"{prior}, {extra}" if prior else extra
    return ranked, frozenset(u.unit_id for u in ranked[:ordered])


def _rerank_plan(
    rerank_endpoint: str,
    ranked: list[CodeUnit],
    work: dict[str, Any],
    *,
    prose: bool,
    issue: bool = False,
) -> tuple[str, int, int, Any]:
    """(endpoint, top, excerpt_chars, pick client) of the reranker `_rerank_stage` calls
    for this search, or ("", 0, 0, None) when it has none to call: the request's endpoint
    over the top 50, or the deployment's kind-gated default over its own top and excerpt
    size when the request names none and the question is prose; "none" turns both off. A
    request's `builtin:pick` is the listwise pick (`_pick_units`) over its own pool, for
    an issue-shaped query (`issue`) on a deployment that names a pick model; anywhere
    else it has none to call. Resolved once, before the kind stage, which reads whether
    there is one."""
    if rerank_endpoint == "none" or not ranked:
        return "", 0, 0, None
    if rerank_endpoint == BUILTIN_PICK:
        picker = _pick_client(issue=issue)
        return ("", 0, 0, None) if picker is None else (rerank_endpoint, _PICK_POOL, 0, picker)
    if rerank_endpoint:
        return rerank_endpoint, 50, 300, None
    return (*_default_rerank(work), None) if prose else ("", 0, 0, None)


# Under a request budget: what the page after the rerank keeps back, and the least a
# cross-encoder call is started with. The pick is a model call of two to three seconds
# and takes the model legs' floor (`MODEL_LEG_MIN_MS`).
_PAGE_RESERVE_MS = 100


_RERANK_MIN_MS = 500


def _default_rerank(work: dict[str, Any]) -> tuple[str, int, int]:
    """(endpoint, top, excerpt_chars) of the deployment's default rerank for this
    question's kind, or ("", 0, 0) when none applies or reads are LLM-free (a reranker
    is a model call, and such a read runs only the one its request names)."""
    from server.code.domain.index.question_kind import kind_allowed

    endpoint = str(settings.code_search_rerank_default).strip()
    if (
        not endpoint
        or endpoint == BUILTIN_PICK  # only a request names the pick
        or reads_llm_free()
        or not kind_allowed(
            str(work.get("question_kind") or "other"),
            settings.code_search_rerank_kinds,
        )
    ):
        return "", 0, 0
    work["rerank_default"] = 1
    return (
        endpoint,
        max(1, int(settings.code_search_rerank_top)),
        max(60, int(settings.code_search_rerank_excerpt_chars)),
    )


async def _rerank_units(
    endpoint: str,
    query: str,
    units: list[CodeUnit],
    *,
    top: int = 50,
    excerpt_chars: int = 300,
) -> tuple[list[CodeUnit], bool]:
    """Re-order the top-`top` units via the shared rerank service (fail-open).
    Returns (units, reranked): False when the call failed and the fused
    order was kept, so the caller can count only real rerank assists."""
    from server.memory.app.rerank import RerankCandidate, rerank

    head, tail = units[:top], units[top:]
    by_id = {u.unit_id: u for u in head}
    candidates = [
        RerankCandidate(
            memory_key=u.unit_id,
            namespace="",
            # what a cross-encoder needs: where it lives + signature + body head
            content_excerpt=(
                f"{u.path} {u.symbol}{u.signature}\n{u.body[: max(600, excerpt_chars)]}"
            ),
            memory_type=u.kind,
            similarity=u.score,
        )
        for u in head
    ]
    try:
        ordered = await rerank(
            endpoint=endpoint,
            prompt_template="",
            query=query,
            candidates=candidates,
            excerpt_chars=excerpt_chars,
        )
    except customer.HOLDS:
        raise  # a refusal or an unread switch, not a provider fault
    except Exception as e:  # noqa: BLE001 — fail-open keeps fused order
        degradations.partial("rerank", "input_order_kept", e)
        logger.warning("code.search rerank failed (%s); fused order kept", e)
        return units, False
    # The service fails open by handing back the SAME candidate list (a provider error, or a reply
    # it could not parse — ~1.7% of calls). That is not a rerank: report it as none, so
    # `inline_rerank_used` counts only orders the model actually produced.
    if ordered is candidates:
        return units, False
    reordered = [by_id[c.memory_key] for c in ordered if c.memory_key in by_id]
    seen = {u.unit_id for u in reordered}
    reordered += [u for u in head if u.unit_id not in seen]
    return reordered + tail, True


# ---- the listwise pick -------------------------------------------------------------
# What one call reads: the report's head, and one header line for each of the first
# distinct units of the ranking. The pool, the line and the picks asked for are the
# measured shape: 100 header lines held a changed definition as often as 50 units with
# their bodies, for fewer tokens.
_PICK_POOL = 100
# not a setting: the instruction is written from it, and the word was measured at it
_PICK_MAX = 8
_PICK_REPORT_CHARS = 4000
# Leading lines of a unit read for the line that declares it, and what is kept of it.
_PICK_HEAD_LINES = 12
_PICK_DECLARATION_CHARS = 120
_PICK_WORDS = ("high", "medium", "low")

_PICK_SYSTEM = (
    "You locate where a bug fix must change code. You get a bug report and a numbered list of "
    "candidate code locations from the repository's index (functions, methods, classes, sometimes "
    "module-level code). Choose the candidates whose code the fix will most likely have to change. "
    "Prefer the definition that implements the faulty behaviour over its callers, its tests, and "
    'definitions the report only mentions in passing. Answer with JSON: "picks" is up to '
    f'{_PICK_MAX} candidate numbers, most likely first; "confidence" is "high" when you are '
    'confident your first pick is a definition the fix changes, "medium" when one of your picks '
    'probably is, and "low" when probably none of the candidates is the place.'
)
_PICK_FORMAT: dict[str, Any] = {
    "type": "json_schema",
    "json_schema": {
        "name": "picks",
        "strict": True,
        "schema": {
            "type": "object",
            "additionalProperties": False,
            "required": ["picks", "confidence"],
            "properties": {
                "picks": {"type": "array", "items": {"type": "integer"}},
                "confidence": {"type": "string", "enum": list(_PICK_WORDS)},
            },
        },
    },
}


def _pick_client(*, issue: bool) -> Any:
    """The client of the deployment's pick model, or None where the pick is off: a query
    that does not read as a bug report, an LLM-free read, no model named
    (`code_search_pick_model`), or a model whose provider has no key. Never the fallback
    model: the confidence word is the named model's."""
    from server.llm.client import get_llm_client_without_fallback
    from server.llm.fake import FakeLLMClient

    model = str(settings.code_search_pick_model).strip()
    if not issue or not model or reads_llm_free():
        return None
    try:
        client = get_llm_client_without_fallback(model)
    except Exception as e:  # noqa: BLE001 — a model no client is built for keeps the ranking
        degradations.partial("llm", "pick_skipped", e)
        logger.warning("code.search pick model %r has no client (%s); ranking kept", model, e)
        return None
    return None if isinstance(client, FakeLLMClient) else client


def _header_line(index: int, unit: CodeUnit) -> str:
    """`[index] path:lines symbol — declaration`: what the pick reads of one unit. The
    declaration is the first of the unit's leading lines that names its symbol, else the
    first with text; a decorator is neither."""
    head = (row.strip() for row in unit.body.split("\n")[:_PICK_HEAD_LINES])
    rows = [row for row in head if row and not row.startswith("@")]
    name = re.escape(unit.symbol.rsplit("::", 1)[-1])
    named = (row for row in rows if name and re.search(rf"\b{name}\b", row))
    declaration = next(named, rows[0] if rows else "")[:_PICK_DECLARATION_CHARS]
    line = f"[{index}] {unit.path}:{unit.start_line}-{unit.end_line} {unit.symbol}".rstrip()
    return f"{line} — {declaration}" if declaration else line


def _parse_picks(text: str, candidates: int) -> tuple[list[int], str]:
    """(the reply's distinct candidate numbers in its order, at most `_PICK_MAX`; its
    confidence word). ValueError when the reply is not that JSON object, or when its
    word has no candidate to be about: `high` is said of the first number, which must
    then be a candidate, and `medium` of the picks, one of which must be. `low` with no
    candidate is an answer."""
    reply = json.loads(text[text.find("{") : text.rfind("}") + 1])
    said = reply.get("confidence") if isinstance(reply, dict) else None
    if said not in _PICK_WORDS:
        raise ValueError("no confidence word")
    picks: list[int] = []
    first = False  # the reply's first number is a candidate
    for at, item in enumerate(reply.get("picks") or []):
        if type(item) is int and 0 <= item < candidates and item not in picks:
            picks.append(item)
            first = first or at == 0
    if (said == "high" and not first) or (said == "medium" and not picks):
        raise ValueError(f"{said!r} of no candidate")
    return picks[:_PICK_MAX], str(said)


async def _pick_units(
    client: Any, query: str, units: list[CodeUnit]
) -> tuple[list[CodeUnit], int, str]:
    """The listwise pick: one call reads the report against a header line for each of
    the first `_PICK_POOL` distinct units and names those a fix most likely changes,
    most likely first, with how sure it is of them. Returns the units with the picks
    first in the model's order, how many it picked and its confidence word; the input
    order, 0 and "" when the call fails, the inference gateway refuses it for the caller
    or asks it to wait, or its reply does not parse."""
    from server.observability.genai import llm_stage
    from server.settings.budgets import llm_max_tokens

    pool: dict[tuple[str, int, int], CodeUnit] = {}
    for unit in units:
        pool.setdefault((unit.path, unit.start_line, unit.end_line), unit)
        if len(pool) == _PICK_POOL:
            break
    candidates = list(pool.values())
    lines = "\n".join(_header_line(i, u) for i, u in enumerate(candidates))
    user = (
        f"Bug report:\n{query[:_PICK_REPORT_CHARS]}\n\nCandidates:\n{lines}\n\n"
        "Return the JSON object now."
    )
    try:
        with llm_stage("code_pick"):
            reply = await client.complete(
                _PICK_SYSTEM,
                user,
                max_tokens=llm_max_tokens("code_pick"),
                response_format=_PICK_FORMAT,
            )
        picks, said = _parse_picks(reply.text, len(candidates))
    except ModelCallRefused as e:
        # The gateway's answer for the caller at the pick's model, which it logged and no
        # one retries: it refused no other call of the search, so the search goes on.
        # `partial`: provider health does not count a refusal for the caller.
        degradations.partial("llm", "pick_skipped", e)
        logger.warning("code.search pick refused (%s); ranking kept", e)
        return units, 0, ""
    except customer.HOLDS:
        raise  # held before anything is sent, as the search's embedding is
    except Exception as e:  # noqa: BLE001 — fail-open keeps the ranking
        degradations.partial("llm", "pick_skipped", e)
        logger.warning("code.search pick failed (%s); ranking kept", e)
        return units, 0, ""
    picked = [candidates[i] for i in picks]
    ids = {u.unit_id for u in picked}
    return [*picked, *(u for u in units if u.unit_id not in ids)], len(picked), said
