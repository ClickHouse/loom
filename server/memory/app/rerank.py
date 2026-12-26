"""Pluggable per-namespace reranker, shared by memory.search, code.search and
knowledge.search.

When a namespace sets `rerank_endpoint` (or a request sets `rerank`),
`memory.search` POSTs its candidate pool to the endpoint of that NAME and orders
results by the response; code.search and knowledge.search post their fused heads
the same way. Rows an exact identifier match pins keep their place
and are not sent; with fewer than two rows left, no call is made. Names map to
URLs only in the operator's LOOM_RERANK_ENDPOINTS_JSON; a caller never supplies
the URL, and a value that is not a configured name (a URL included) reranks
nothing. An endpoint's bearer token (LOOM_RERANK_ENDPOINT_TOKENS_JSON) rides as
`Authorization: Bearer <token>`, and its request shape and own timeout come from
LOOM_RERANK_ENDPOINT_OPTIONS_JSON. The candidates go out shortest first, so a model
server pads each batch less. Loom owns the data plane, not the model.

Built-in rerankers (no separate service to run): `builtin:openai` (or
`builtin:openai:gpt-4o-mini`) routes through Loom's LLM client;
`builtin:cohere` (or `builtin:cohere:rerank-english-v3.0`) calls Cohere;
`builtin:local` (or `builtin:local:jina-v1-turbo`) scores at most the first 30
candidates (`LOCAL_RERANK_TOP`), as many of them as its time fits, the rest after them in
input order, with a pinned cross-encoder in this process (`server.embedding.local_rerank`),
with no key and no call out once its files are on disk.

Contract — request body:
{
  "query": "<original query string>",
  "prompt_template": "<the namespace's prompt_template, if any>",
  "candidates": [
    {"memory_key": "k", "namespace": "ns", "content_excerpt": "...",
     "memory_type": "preference", "similarity": 0.82},
    ...
  ]
}

Contract — response body:
{
  "ranked": [
    {"memory_key": "k", "namespace": "ns", "rank_score": 0.91},
    ...
  ]
}

Order of `ranked` is the new order; entries omitted from `ranked` get
appended after in their original order so a flaky reranker can't
silently drop hits. A key can name several candidates (one per session): each
entry naming it takes that key's next candidate in input order.

The common shape (`"shape": "common"`) posts {"query", "documents": [excerpt, ...],
"top_n"} and reads {"results": [{"index", "relevance_score"}, ...]},
each index a place in the documents sent; an index out of range or named again is
dropped, and a candidate the reply leaves out follows in input order.

If the endpoint times out / errors / returns malformed JSON or a reply that names no
candidate, the candidate pool is returned in its original order — fail-open — and the
outcome says the rerank was skipped and why (`rerank_outcome`). Rerank is a quality knob,
not a correctness gate. The built-in rerankers fail open the same
way. A call refused before it was sent (a plain-HTTP or keyless endpoint,
`ModelEndpointInsecure`; a host the outbound or gateway check refuses) also keeps the
input order, as `unavailable`: nothing was sent.
"""

from __future__ import annotations

import asyncio
import logging
import math
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from typing import Any, Literal

import httpx

from server.clients import _http
from server.core import pg, pg_registry, request_work
from server.core.errors import EgressRefused, GatewayRequiredError, ModelEndpointInsecure
from server.core.llm_free import no_llm_call
from server.core.read_envelope import RERANK_CALL_SKIPS, RerankSkip
from server.llm import customer
from server.llm.json_text import strip_code_fence
from server.memory.app.log_once import LogOnce
from server.memory.domain.rerank_names import (
    BUILTIN_OPENAI,
    LOCAL_RERANK_TOP,
    is_rerank_choice,
)
from server.observability import degradations as _degradations
from server.observability import metrics, provider_health
from server.observability.genai import llm_stage
from server.settings import (
    BUILTIN_COHERE,
    BUILTIN_LOCAL,
    RerankEndpoint,
    is_builtin_cohere,
    local_rerank_alias,
    local_rerank_unserved,
    rerank_endpoints,
    settings,
)

log = logging.getLogger(__name__)


def _timeout(read_s: float | None) -> httpx.Timeout:
    read = settings.memory_search_rerank_timeout_s if read_s is None else read_s
    # not a setting: the connect, write and pool waits; the read is the call's timeout,
    # else the setting
    return httpx.Timeout(connect=2.0, read=read, write=2.0, pool=2.0)


async def _post(
    url: str, body: dict[str, Any], headers: dict[str, str], read_s: float | None = None
) -> httpx.Response:
    """A reranker call on the model client, not followed elsewhere: its hook refuses a
    host off the gateway, sends the identity headers only to the gateway's hosts, and
    reads a gateway's refusal of the call's identity (`server.clients._http`). Its time is
    the request's provider wait."""
    with request_work.provider_wait():
        return await _http.get_model_client().post(
            url, json=body, headers=headers, timeout=_timeout(read_s), follow_redirects=False
        )


_BUILTIN_COHERE_DEFAULT_MODEL = "rerank-english-v3.0"
_COHERE_API_URL = "https://api.cohere.com/v2/rerank"
# The upstream `builtin:cohere` sends candidates' text to, as an evidence pack's residency
# file names it.
COHERE_ORIGIN = _COHERE_API_URL

_RERANK_SYSTEM_PROMPT = """Re-rank memory excerpts by how well they answer a query.

Input: a query and N candidate memories.
Output: a JSON object with one key, "ranked", whose value is the
candidates' integer indices in order from MOST to LEAST relevant.

Rules:
- Include EVERY candidate index. A memory that looks unrelated at a
  glance may answer the query in vocabulary the query doesn't share.
  Demote weak matches to the end of the list; dropping them is
  recall-destroying.
- If N == 0, return {"ranked": []}.
- If two candidates are equally relevant, either order is acceptable.

Output ONLY the JSON object. No commentary, no markdown.

Example (anchors the demote-not-drop rule):
  Query: "what is the user's preferred IDE?"
  Candidates:
    [0] User's IDE is VSCode.
    [1] User has a dog named Bowie.
    [2] User uses VSCode with the Catppuccin theme.
  Output: {"ranked": [0, 2, 1]}   (all three; [1] demoted, not dropped)"""


# Compared and hashed by identity: a caller maps each candidate the reranker hands back to
# its own row by it, since one key can name several rows.
@dataclass(eq=False)
class RerankCandidate:
    memory_key: str
    namespace: str
    content_excerpt: str
    memory_type: str
    similarity: float
    # The score the reranker's reply gave the candidate, set by `rerank`; None when it
    # gave none.
    rank_score: float | None = None


def _scored(candidate: RerankCandidate, score: object) -> RerankCandidate:
    """`candidate`, holding the score a reranker's reply gave it; unchanged for a score
    that is no finite number."""
    if isinstance(score, int | float) and not isinstance(score, bool) and math.isfinite(score):
        candidate.rank_score = float(score)
    return candidate


@dataclass(frozen=True)
class RerankOutcome:
    """What one rerank did. `applied`: `ordered` holds every candidate once in the
    reranker's order, each carrying the score it gave (`rank_score`), even an order that
    agrees with the input's. `skipped`: `ordered` is the input list itself, and `reason`
    says why. `ms` is the call's time, 0 when none was made."""

    ordered: list[RerankCandidate]
    state: Literal["applied", "skipped"]
    reason: RerankSkip | None = None
    ms: int = 0

    @property
    def called(self) -> bool:
        """Whether the reranker received a call: an applied order, or a call that timed out
        or failed."""
        return self.state == "applied" or self.reason in RERANK_CALL_SKIPS

    @property
    def ordered_count(self) -> int:
        """How many of the first candidates of `ordered` the reranker ordered: none for a
        skip. A reply puts the candidates it scored first and the ones it left out after
        them, unscored and in input order, so it ordered through the last one carrying a
        score, as builtin:local orders the head its time fits; a reply with no scores
        (builtin:openai's) ordered all of them."""
        if self.state == "skipped":
            return 0
        scored = (i for i, c in enumerate(self.ordered) if c.rank_score is not None)
        return 1 + max(scored, default=len(self.ordered) - 1)


def _applied(ordered: list[RerankCandidate]) -> RerankOutcome:
    return RerankOutcome(ordered, "applied")


def _skipped(candidates: list[RerankCandidate], reason: RerankSkip) -> RerankOutcome:
    return RerankOutcome(candidates, "skipped", reason)


def configured_endpoint(name: str) -> RerankEndpoint | None:
    """The operator's endpoint `name` with its options, as the settings stand now (both
    are live); None for a name the URL map lacks."""
    return rerank_endpoints(
        settings.rerank_endpoints_json, settings.rerank_endpoint_options_json
    ).get(name)


def endpoint_timeout_s(endpoint: str, op_timeout_s: float | None) -> float | None:
    """The seconds a call to reranker `endpoint` may take: its own `timeout_s`
    (LOOM_RERANK_ENDPOINT_OPTIONS_JSON), else the calling op's rerank timeout."""
    configured = configured_endpoint(endpoint)
    return configured.timeout_s if configured and configured.timeout_s else op_timeout_s


def metric_endpoint(endpoint: str) -> str:
    """The `endpoint` a rerank metric is counted under: a builtin's kind (never its model or
    alias) or a configured name; `other` for anything else, never a URL, so the series stay
    as few as the operator's endpoints."""
    for kind in (BUILTIN_OPENAI, BUILTIN_COHERE, BUILTIN_LOCAL):
        if endpoint == kind or endpoint.startswith(kind + ":"):
            return kind
    return endpoint if configured_endpoint(endpoint) is not None else "other"


# Names already logged as not configured, so a namespace holding one logs once per
# process, not once per search.
_UNCONFIGURED_LOGGED = LogOnce()
# Namespaces whose stored builtin:cohere was unset, logged once per process.
_COHERE_UNSET_LOGGED = LogOnce()


def _note_unconfigured(endpoint: str) -> None:
    """Log once that `endpoint` is not a configured name; nothing is posted to it."""
    shown = f"a URL on host {_host_of(endpoint)!r}" if "://" in endpoint else repr(endpoint[:64])
    if not _UNCONFIGURED_LOGGED.first(shown):
        return
    log.warning(
        "rerank endpoint %s is not a name in LOOM_RERANK_ENDPOINTS_JSON; not reranking", shown
    )


def _host_of(url: str) -> str:
    """Bounded span attribute: the reranker's host, never its full URL."""
    try:
        from urllib.parse import urlsplit

        return (urlsplit(url).hostname or "")[:64]
    except Exception:  # noqa: BLE001 — telemetry never raises
        return ""


async def rerank(
    *,
    endpoint: str,
    prompt_template: str,
    query: str,
    candidates: list[RerankCandidate],
    org: str,
    excerpt_chars: int = 300,
    timeout_s: float | None = None,
    left_s: float | None = None,
    own_deadline: bool = False,
    budget_cut: Callable[[str], None] | None = None,
) -> list[RerankCandidate]:
    """The order `rerank_outcome` gives, for a caller that needs nothing else of the
    outcome: the input order when the rerank was skipped."""
    outcome = await rerank_outcome(
        endpoint=endpoint,
        prompt_template=prompt_template,
        query=query,
        candidates=candidates,
        org=org,
        excerpt_chars=excerpt_chars,
        timeout_s=timeout_s,
        left_s=left_s,
        own_deadline=own_deadline,
        budget_cut=budget_cut,
    )
    return outcome.ordered


async def rerank_outcome(
    *,
    endpoint: str,
    prompt_template: str,
    query: str,
    candidates: list[RerankCandidate],
    org: str,
    excerpt_chars: int = 300,
    timeout_s: float | None = None,
    left_s: float | None = None,
    own_deadline: bool = False,
    budget_cut: Callable[[str], None] | None = None,
) -> RerankOutcome:
    """Call the reranker `endpoint` (a builtin or a configured name) once over
    `candidates`. Fail-open on every error path: a skip keeps the input order and says
    why. A held or refused model call raises (`customer.HOLDS`): a refused identity is
    never a kept order.

    `timeout_s` bounds the call, and builtin:local counts it from its call
    (`_rerank_with_builtin_local`); past it the rerank is skipped as `timeout`. With
    `own_deadline` it is the caller's own deadline (knowledge.search's): builtin:local,
    which that caller lets bound itself, then keeps the order with no provider failure.
    `left_s` is what a caller that cuts the call itself leaves it (code.search's stage);
    only builtin:local reads it, as its deadline, for the slot wait and the inference, when
    that is sooner. `budget_cut` hears what builtin:local scored when `left_s` set its end
    and left it a shorter head, or none (`_rerank_with_builtin_local`). `org` is the org
    the search addresses: builtin:local takes its turn at the process's one inference as
    that org's (`_Turns`). Fewer than two candidates make no call. Each call, its time and
    each skip are counted by endpoint (`metric_endpoint`).
    """
    if not endpoint or endpoint == "none":
        return _skipped(candidates, "not_configured")
    if len(candidates) < 2:
        outcome = _skipped(candidates, "too_few")
    else:
        began = time.monotonic()
        outcome = await _dispatch(
            endpoint,
            prompt_template,
            query,
            candidates,
            org=org,
            excerpt_chars=excerpt_chars,
            timeout_s=timeout_s,
            left_s=left_s,
            own_deadline=own_deadline,
            budget_cut=budget_cut,
        )
        if outcome.called:
            outcome = replace(outcome, ms=int((time.monotonic() - began) * 1000))
    metrics.record_rerank(
        metric_endpoint(endpoint), called=outcome.called, skipped=outcome.reason, ms=outcome.ms
    )
    return outcome


async def _dispatch(
    endpoint: str,
    prompt_template: str,
    query: str,
    candidates: list[RerankCandidate],
    *,
    org: str,
    excerpt_chars: int,
    timeout_s: float | None,
    left_s: float | None,
    own_deadline: bool,
    budget_cut: Callable[[str], None] | None,
) -> RerankOutcome:
    if endpoint.startswith(BUILTIN_OPENAI):
        if no_llm_call():
            # an LLM reranker; with no LLM call allowed, the fused order
            return _skipped(candidates, "not_configured")
        return await _rerank_with_builtin_openai(
            endpoint,
            query,
            candidates,
            excerpt_chars=excerpt_chars,
            timeout_s=timeout_s,
        )

    if endpoint.startswith(BUILTIN_COHERE):
        return await _rerank_with_builtin_cohere(endpoint, query, candidates, timeout_s)

    if (alias := local_rerank_alias(endpoint)) is not None:
        # A cross-encoder, not an LLM: LLM-free reads keep it.
        return await _rerank_with_builtin_local(
            alias,
            query,
            candidates,
            org=org,
            excerpt_chars=excerpt_chars,
            timeout_s=timeout_s,
            left_s=left_s,
            own_deadline=own_deadline,
            budget_cut=budget_cut,
        )

    configured = configured_endpoint(endpoint)
    if configured is None:
        _note_unconfigured(endpoint)
        return _skipped(candidates, "not_configured")
    return await _rerank_with_endpoint(configured, prompt_template, query, candidates, timeout_s)


def _shortest_first(texts: Sequence[str]) -> list[int]:
    """The places of `texts`, shortest first (ties in input order), so a model server pads
    each batch less."""
    return sorted(range(len(texts)), key=lambda i: len(texts[i]))


def common_shape_body(query: str, documents: Sequence[str]) -> tuple[dict[str, Any], list[int]]:
    """The common shape's request for `documents`: the query, the documents shortest first
    and `top_n` of all of them; with the place in `documents` of each one sent, in the
    order sent, which a reply's `index` counts in."""
    order = _shortest_first(documents)
    body = {"query": query, "documents": [documents[i] for i in order], "top_n": len(order)}
    return body, order


async def _rerank_with_endpoint(
    endpoint: RerankEndpoint,
    prompt_template: str,
    query: str,
    candidates: list[RerankCandidate],
    timeout_s: float | None,
) -> RerankOutcome:
    """A configured endpoint, in the shape its options name, with its bearer token."""
    # A `ranked` entry names its candidate by key, a common reply by its place in the batch.
    common = endpoint.shape == "common"
    excerpts = [c.content_excerpt for c in candidates]
    if common:
        body, order = common_shape_body(query, excerpts)
        batch = [candidates[i] for i in order]
    else:
        batch = [candidates[i] for i in _shortest_first(excerpts)]
        body = {
            "query": query,
            "prompt_template": prompt_template,
            "candidates": [
                {
                    "memory_key": c.memory_key,
                    "namespace": c.namespace,
                    "content_excerpt": c.content_excerpt,
                    "memory_type": c.memory_type,
                    "similarity": c.similarity,
                }
                for c in batch
            ],
        }
    # The operator endpoint is a plain HTTP hop with no LLM client behind it,
    # so nothing else would put it in the waterfall; without this span a slow
    # reranker read as slow retrieval.
    from server.observability.otel import traced

    # Outside the fail-open: a refused call is an error, not a kept order.
    headers = customer.headers(await customer.require())
    if token := settings.rerank_endpoint_token(endpoint.url):
        headers["Authorization"] = f"Bearer {token}"
    try:
        with traced("rerank.http", candidates=len(batch), endpoint_host=_host_of(endpoint.url)):
            async with asyncio.timeout(timeout_s):
                resp = await _post(endpoint.url, body, headers, timeout_s)
            resp.raise_for_status()
            payload = resp.json()
    except ModelEndpointInsecure as e:
        _degradations.partial("rerank", "input_order_kept", e)  # held unsent, logged where held
        return _skipped(candidates, "unavailable")
    except customer.HOLDS:
        raise  # the gateway refused or held the call's identity: never "kept the input order"
    except Exception as e:  # noqa: BLE001 — a failed reranker keeps the input order
        log.warning(
            "rerank.call to %s failed (%s); falling back to input order",
            endpoint.name,
            _failure_kind(e),
        )
        reason = _failure(e)
        # A call refused before it was sent is no failure of the endpoint's.
        _degradations.note("rerank", "input_order_kept", e, health=reason != "unavailable")
        return _skipped(candidates, reason)

    ordered = (
        _indexed_order(payload, batch, candidates) if common else _ranked_order(payload, candidates)
    )
    if ordered is None:
        log.warning("rerank.call returned malformed payload; falling back")
        _degradations.note("rerank", "input_order_kept", "malformed payload")
        return _skipped(candidates, "error")
    provider_health.record_success("rerank")
    return _applied(ordered)


def _failure(e: BaseException) -> RerankSkip:
    """`timeout` for a call its time limit or the read's ended, `unavailable` for one the
    outbound host or gateway check refused before it was sent, `error` for any other."""
    if isinstance(e, TimeoutError | httpx.TimeoutException):
        return "timeout"
    return "unavailable" if isinstance(e, EgressRefused | GatewayRequiredError) else "error"


def _failure_kind(e: BaseException) -> str:
    """A failed call as its log line names it: the error's kind and an answer's status,
    never the error's text, which can hold the endpoint's URL."""
    if isinstance(e, httpx.HTTPStatusError):
        return f"{type(e).__name__} {e.response.status_code}"
    return type(e).__name__


def _ranked_order(
    payload: object, candidates: list[RerankCandidate]
) -> list[RerankCandidate] | None:
    """The order a `ranked` reply gives, each candidate it names holding its `rank_score`,
    then the others in input order; None for a reply with no `ranked` list or one that
    names no candidate. The endpoint names a candidate by (namespace, key), and a key can
    name several (one per session): each entry takes the key's next candidate in input
    order."""
    ranked = payload.get("ranked") if isinstance(payload, dict) else None
    if not isinstance(ranked, list):
        return None
    by_key: dict[tuple[str, str], list[RerankCandidate]] = {}
    for c in candidates:
        by_key.setdefault((c.namespace, c.memory_key), []).append(c)
    ordered: list[RerankCandidate] = []
    for entry in ranked:
        if not isinstance(entry, dict):
            continue
        ns = entry.get("namespace") or ""
        key = entry.get("memory_key")
        if not key:
            continue
        queue = by_key.get((ns, key))
        if queue:
            ordered.append(_scored(queue.pop(0), entry.get("rank_score")))
    if not ordered:
        return None
    taken = {id(c) for c in ordered}
    ordered.extend(c for c in candidates if id(c) not in taken)
    return ordered


def _indexed_order(
    payload: object, batch: list[RerankCandidate], candidates: list[RerankCandidate]
) -> list[RerankCandidate] | None:
    """The order a `results[{index, relevance_score}]` reply gives: the candidates of
    `batch` (in the order they were sent) it names, each once and holding its score, then
    the other candidates in input order; None for a reply with no `results` list or one
    that names no candidate. An index out of range or named again is dropped."""
    results = payload.get("results") if isinstance(payload, dict) else None
    if not isinstance(results, list):
        return None
    picked: dict[int, RerankCandidate] = {}
    for r in results:
        ix = r.get("index") if isinstance(r, dict) else None
        if type(ix) is int and 0 <= ix < len(batch) and ix not in picked:
            picked[ix] = _scored(batch[ix], r.get("relevance_score"))
    if not picked:
        return None
    taken = {id(c) for c in picked.values()}
    return [*picked.values(), *(c for c in candidates if id(c) not in taken)]


async def _rerank_with_builtin_cohere(
    endpoint: str,
    query: str,
    candidates: list[RerankCandidate],
    timeout_s: float | None = None,
) -> RerankOutcome:
    """Cohere rerank via their hosted API, with COHERE_API_KEY: each candidate the reply
    names carries its `relevance_score` as `rank_score`.

    Fail-open: any error keeps the input order.
    """
    from server.core.provider_keys import rerank_key

    api_key = rerank_key("cohere")
    if not api_key:
        log.warning(
            "builtin:cohere rerank requested but COHERE_API_KEY unset; falling back to input order",
        )
        return _skipped(candidates, "not_configured")

    # Optional model override: builtin:cohere:rerank-english-v3.0
    model = endpoint.split(":", 2)[2] if endpoint.count(":") >= 2 else _BUILTIN_COHERE_DEFAULT_MODEL

    body = {
        "model": model,
        "query": query,
        "documents": [c.content_excerpt[:1024] for c in candidates],
        "top_n": len(candidates),
        "return_documents": False,
    }
    from server.observability.otel import traced

    who = await customer.require()  # outside the fail-open: a refusal is an error, not a kept order
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
        **customer.headers(who),
    }
    try:
        with traced("rerank.cohere", model=model, candidates=len(candidates)):
            async with asyncio.timeout(timeout_s):
                resp = await _post(_COHERE_API_URL, body, headers, timeout_s)
            resp.raise_for_status()
            payload = resp.json()
    except customer.HOLDS:
        raise  # never "kept the input order"
    except Exception as e:  # noqa: BLE001 — a failed Cohere call keeps the input order
        log.warning("Cohere rerank failed: %s; falling back to input order", e)
        reason = _failure(e)
        # A call refused before it was sent is no failure of Cohere's.
        _degradations.note("rerank:cohere", "input_order_kept", e, health=reason != "unavailable")
        return _skipped(candidates, reason)

    ordered = _indexed_order(payload, candidates, candidates)
    if ordered is None:
        _degradations.note("rerank:cohere", "input_order_kept", "malformed payload")
        return _skipped(candidates, "error")
    provider_health.record_success("rerank:cohere")
    return _applied(ordered)


# (alias, failure) pairs of a local reranker load already logged
_LOCAL_LOAD_FAILED_LOGGED = LogOnce()
# Aliases a search named that this install does not serve (`local_rerankers` does not list
# them, or fastembed is missing), logged once per process.
_LOCAL_UNSERVED_LOGGED = LogOnce()
# (org, namespace) pairs whose stored builtin:local alias this install does not serve,
# logged once per process so an operator can find the rows to change.
_LOCAL_UNSERVED_ROW_LOGGED = LogOnce()
# A kept order's reason when the rerank timeout set the inference's end and the checks
# before the inference took the time it needed.
_TIMEOUT_SPENT_BEFORE_INFERENCE = "timeout spent before inference"
# the same when the caller's cut set that end
_CUT_SPENT_BEFORE_INFERENCE = "cut spent before inference"
# what code.search's budget names when the time its deadline leaves fits no candidate
_NONE_SCORED = "scored no candidate in the time left"


async def _rerank_with_builtin_local(
    alias: str,
    query: str,
    candidates: list[RerankCandidate],
    *,
    org: str,
    excerpt_chars: int = 300,
    timeout_s: float | None = None,
    left_s: float | None = None,
    own_deadline: bool = False,
    budget_cut: Callable[[str], None] | None = None,
) -> RerankOutcome:
    """The pinned cross-encoder `alias` names (`LocalReranker.scores`) over the first
    `LOCAL_RERANK_TOP` candidates, or the head of them its time fits: those by score,
    highest first, ties in input order, each carrying its score as `rank_score`, then the
    rest in input order. Each reads the first `excerpt_chars` of its excerpt, as
    builtin:openai does.

    The deadline is `timeout_s` from this call, or LOOM_MEMORY_SEARCH_RERANK_TIMEOUT_S when
    `timeout_s` is None. When `left_s` is shorter (a caller's own cut, code.search's stage),
    the deadline is `left_s` from this call. The inference's end is the deadline, or the
    caller's fixed cut less CUT_RESERVE_S when that is sooner (`inference_end`). The slot
    judges the search's turn by that end and fits its head to it (`_Turns.admit`), so a
    caller that cuts at it is not judged by a later time. The checks before the inference
    can wait on a store read; when they leave a free slot's inference too little time for
    its first pair, where the time from this call to its end would have been enough, none
    starts (`Spent`). A timeout that cuts an inference counts a provider failure (memory
    search, code.search) unless `own_deadline` says it is the caller's own deadline
    (knowledge.search's). A cut at `left_s` is the caller's: its timer, started first,
    cancels this call.

    A head shorter than the candidates it read, or none started for want of time, goes to
    `budget_cut` when that is given and `left_s` set the inference's end
    (`local_rerank.inference_end`); otherwise it is noted in `degraded`, as `partly_reranked`
    or as what the checks spent. Either way the answer is kept out of caches, as a later
    call may score more.

    Fail-open: an alias this install does not serve (`local_rerankers` does not list it, or
    fastembed is missing), a model still loading or that failed to load, a busy slot, a
    timeout or an inference error keeps the input order; a deadline passed before the
    inference, or one the checks left too short for it (`Spent`), keeps it with no provider
    failure."""
    from server.embedding import local_rerank
    from server.observability.otel import traced

    loop = asyncio.get_running_loop()
    called = loop.time()
    if unserved := local_rerank_unserved(alias, settings.local_reranker_aliases()):
        if _LOCAL_UNSERVED_LOGGED.first(alias):
            log.warning("%s; searches naming it keep their input order", unserved)
        _degradations.partial("rerank:local", "input_order_kept", unserved)
        return _skipped(candidates, "not_configured")
    # Checked as a provider is, though nothing is sent: a switched-off org gets no rerank
    # here either. Outside the fail-open: a refusal is an error, not a kept order.
    await customer.require()
    head, tail = candidates[:LOCAL_RERANK_TOP], candidates[LOCAL_RERANK_TOP:]
    passages = [c.content_excerpt[:excerpt_chars] for c in head]
    timeout = settings.memory_search_rerank_timeout_s if timeout_s is None else timeout_s
    deadline = called + (timeout if left_s is None else min(timeout, left_s))
    # a search whose checks spent its time names the end they ran into: the timeout's, else
    # the caller's cut
    end = local_rerank.inference_end(deadline)
    budget = budget_cut if left_s is not None and left_s < timeout and end == deadline else None
    spent = (
        _TIMEOUT_SPENT_BEFORE_INFERENCE if end == called + timeout else _CUT_SPENT_BEFORE_INFERENCE
    )
    if deadline <= loop.time():
        # no provider was waited on: a kept order, not a failed call
        _note_cut(budget, _NONE_SCORED, "input_order_kept", spent)
        return _skipped(candidates, "unavailable")
    try:
        with traced("rerank.local", model=alias, candidates=len(head)) as span:
            # not provider_health.recording: it would count a loading model as a failure
            try:
                scores = await local_rerank.reranker(alias).scores(
                    query, passages, deadline=deadline, since=called, org=org
                )
                if span is not None:
                    span.set_attribute("scored", len(scores))
            # caught inside the span: a loading model, a busy slot (a deadline passed while
            # waiting for it included), a deadline the checks before the inference left too
            # short, or an inference the caller's own deadline cut is a kept order, not a
            # failed span or call
            except local_rerank.Unready as unready:
                _note_unready(alias, unready.cause)
                # loading or failed to load: no inference ran
                return _skipped(candidates, "unavailable")
            except local_rerank.Busy:
                _degradations.partial("rerank:local", "input_order_kept", "busy")
                return _skipped(candidates, "unavailable")
            except local_rerank.Spent:
                _note_cut(budget, _NONE_SCORED, "input_order_kept", spent)
                return _skipped(candidates, "unavailable")
            except TimeoutError as cut:
                if not own_deadline:
                    raise
                _degradations.partial("rerank:local", "input_order_kept", cut)
                log.info("builtin:local rerank cut at the caller's %ss deadline", timeout)
                return _skipped(candidates, "timeout")
    except Exception as e:  # noqa: BLE001 — a failed local rerank keeps the input order
        log.warning("builtin:local rerank failed (%r); falling back to input order", e)
        _degradations.note("rerank:local", "input_order_kept", e)
        return _skipped(candidates, _failure(e))
    provider_health.record_success("rerank:local")
    scored = len(scores)
    if scored < len(head):
        what = f"first {scored} of {len(head)} scored"
        _note_cut(budget, what, "partly_reranked", what)
    order = sorted(range(scored), key=lambda i: -scores[i])  # stable: ties keep order
    ranked = [_scored(head[i], float(scores[i])) for i in order]
    return _applied(ranked + head[scored:] + tail)


def _note_cut(
    budget: Callable[[str], None] | None, budget_text: str, effect: str, reason: str
) -> None:
    """A builtin:local rerank its time cut short, a head shorter than the candidates it read
    or none started: the budget's cut, when `left_s` set its end, hears `budget_text`, kept
    out of caches, or `degraded` notes `effect` with `reason`, with no provider failure."""
    if budget is not None:
        _degradations.unkeepable()
        budget(budget_text)
    else:
        _degradations.partial("rerank:local", effect, reason)


def _note_unready(alias: str, cause: BaseException | None) -> None:
    """The kept order of a local reranker that cannot score: no provider failure while it
    loads; a failed load counts as one, and is logged once per alias and cause. A download
    the outbound host check refused (`EgressRefused`) is a setting to fix and counts none."""
    from server.embedding.local_rerank import LOAD_RETRY_S

    if cause is None:
        _degradations.partial("rerank:local", "input_order_kept", "model loading")
        return
    if _LOCAL_LOAD_FAILED_LOGGED.first((alias, type(cause).__name__, str(cause)[:200])):
        log.warning(
            "builtin:local:%s failed to load (%r); searches keep their input order and the "
            "load is tried again after %.0f s",
            alias,
            cause,
            LOAD_RETRY_S,
        )
    if isinstance(cause, EgressRefused):
        _degradations.partial("rerank:local", "input_order_kept", cause)
        return
    _degradations.note("rerank:local", "input_order_kept", cause)


async def _rerank_with_builtin_openai(
    endpoint: str,
    query: str,
    candidates: list[RerankCandidate],
    *,
    excerpt_chars: int = 300,
    timeout_s: float | None = None,
) -> RerankOutcome:
    """Built-in LLM reranker via Loom's existing LLM client.

    Falls back to input order on any failure — never silently drops a hit.
    """
    import json as _json
    import re as _re

    from server.llm.client import get_llm_client, get_llm_client_for_model
    from server.llm.fake import FakeLLMClient

    # Optional model override: builtin:openai:gpt-4o-mini
    model_override = endpoint.split(":", 2)[2] if endpoint.count(":") >= 2 else ""

    candidate_lines = "\n".join(
        f"  [{i}] {c.content_excerpt[:excerpt_chars]}" for i, c in enumerate(candidates)
    )
    user_prompt = (
        f"Query: {query}\n\n"
        f"Candidates:\n{candidate_lines}\n\n"
        'Return the JSON {"ranked": [...]} object now.'
    )
    # Output is one index per candidate (~6 tokens); scale the budget to the
    # pool so a fixed cap can't truncate the ranking and pin deep hits.
    rerank_max_tokens = min(4096, max(256, len(candidates) * 6 + 64))

    try:
        client = get_llm_client()
        # FakeLLMClient can't rerank — fail-open so unit tests don't need an LLM.
        if isinstance(client, FakeLLMClient):
            return _skipped(candidates, "not_configured")
        # A per-model client, never a mutated shared one: `client` comes from a
        # process-wide cache, and concurrent requests with different overrides
        # would observe each other's model (cost accumulator and
        # `gen_ai.request.model` mis-attributed). get_llm_client_for_model
        # keeps a separate cache entry per (provider, model).
        if model_override:
            client = get_llm_client_for_model(model_override)
        with llm_stage("inline_rerank"):
            # Outside the deadline: the client's own check then finds the switch
            # and identity cached.
            await customer.require()
            async with asyncio.timeout(timeout_s):
                result = await client.complete(
                    system=_RERANK_SYSTEM_PROMPT,
                    user=user_prompt,
                    max_tokens=rerank_max_tokens,
                )
    except ModelEndpointInsecure as e:
        _degradations.partial("rerank:openai", "input_order_kept", e)  # held unsent
        return _skipped(candidates, "unavailable")
    except customer.HOLDS:
        raise  # a refusal or an unread switch: never "kept the input order"
    except Exception as e:  # noqa: BLE001 — a failed LLM rerank keeps the input order
        log.warning("builtin:openai rerank failed (%s); fallback", e)
        # Health off, since nothing records a success under rerank:openai.
        _degradations.partial("rerank:openai", "input_order_kept", e)
        return _skipped(candidates, _failure(e))

    try:
        text = strip_code_fence(result.text)
        start = text.find("{")
        end = text.rfind("}")
        if start == -1 or end <= start:
            raise ValueError("no JSON object")
        payload = _json.loads(text[start : end + 1])
        ranked = payload.get("ranked")
        if not isinstance(ranked, list):
            raise ValueError("ranked must be a list")
        indices: list[int] = []
        for item in ranked:
            if isinstance(item, int):
                indices.append(item)
            elif isinstance(item, str) and _re.fullmatch(r"\d+", item):
                indices.append(int(item))
        ordered = _in_index_order(candidates, indices)
        if ordered is None:
            raise ValueError("ranked names no candidate")
    except (ValueError, _json.JSONDecodeError) as e:
        log.warning("builtin:openai rerank parse failed (%s); fallback", e)
        _degradations.partial("rerank:openai", "input_order_kept", f"parse: {e}")
        return _skipped(candidates, "error")

    return _applied(ordered)


def _in_index_order(
    candidates: list[RerankCandidate], indices: list[int]
) -> list[RerankCandidate] | None:
    """The candidates `indices` names first, each once and in that order, then the others
    in input order: a ranking that leaves a hit out never drops it. None when `indices`
    names no candidate."""
    n = len(candidates)
    seen: set[int] = set()
    ordered: list[RerankCandidate] = []
    for ix in indices:
        if 0 <= ix < n and ix not in seen:
            ordered.append(candidates[ix])
            seen.add(ix)
    if not ordered:
        return None
    ordered.extend(c for i, c in enumerate(candidates) if i not in seen)
    return ordered


async def get_namespace_rerank_config(
    org: str,
    namespace: str,
) -> tuple[str, str]:
    """Look up (rerank_endpoint, rerank_prompt_template) for a namespace.

    Returns ("", "") when none is set or the stored one cannot run here.
    """
    try:
        if pg.enabled():
            row = await pg_registry.row(
                org, namespace, ("rerank_endpoint", "rerank_prompt_template")
            )
        else:
            from server.core.ch import get_client

            row = await get_client().query_one(
                """
                SELECT
                    ifNull(rerank_endpoint, '') AS rerank_endpoint,
                    ifNull(rerank_prompt_template, '') AS rerank_prompt_template
                FROM loom.namespaces FINAL
                WHERE org = {org:String} AND namespace = {ns:String}
                LIMIT 1
                """,
                params={"org": org, "ns": namespace},
            )
    except Exception as e:  # noqa: BLE001 — a failed config read means no reranker
        _degradations.partial("memory.search", "rerank_config_unread", e)
        log.warning("rerank config lookup failed: %s", e)
        return "", ""
    if not row:
        return "", ""
    endpoint = str(row.get("rerank_endpoint") or "").strip()
    if not is_rerank_choice(endpoint):
        # a row written before endpoints were names (a raw URL): never posted to
        _note_unconfigured(endpoint)
        return "", ""
    if endpoint == "none":
        return "", ""
    if settings.gateway_required() and is_builtin_cohere(endpoint):
        # Stored before the gateway was required: Cohere's own API would be
        # refused at each search, unseen behind the fail-open, so it is unset.
        if _COHERE_UNSET_LOGGED.first((org, namespace)):
            log.warning(
                "%s/%s reranks with builtin:cohere, refused while %s is set: not reranked",
                org,
                namespace,
                settings.gateway_required_by(),
            )
        return "", ""
    if (alias := local_rerank_alias(endpoint)) is not None and (
        unserved := local_rerank_unserved(alias, settings.local_reranker_aliases())
    ):
        # Stored before its alias left `local_rerankers`, or on an install without
        # fastembed: the search plans as with no reranker, so it takes no reranker's wider
        # pool or unmatched rows that nothing would order, and says why in `degraded`.
        if _LOCAL_UNSERVED_ROW_LOGGED.first((org, namespace)):
            log.warning(
                "%s/%s stores a reranker this install cannot run (%s): not reranked",
                org,
                namespace,
                unserved,
            )
        _degradations.partial("rerank:local", "input_order_kept", unserved)
        return "", ""
    return (endpoint, row.get("rerank_prompt_template") or "")
