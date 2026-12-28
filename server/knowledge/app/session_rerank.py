"""The rerank of a conversation search: the deployment's reranker orders the first fused
turns before the page takes its hits.

In a coding agent's transcript the turns that repeat a query's words most are often command
output, stack traces and status lines, so the fused order can put them above the short turn
that states the decision. The call, its timeout, its fallback to the fused order and its
metrics are `server.memory.app.rerank`'s, as document search uses them
(`knowledge_search._rerank`).
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Sequence

from server.core import cut_deadline
from server.core.llm_free import no_llm_call, reads_llm_free
from server.core.read_envelope import RerankLeg, rerank_leg
from server.knowledge.domain.session_refs import SessionHit, excerpt
from server.llm import endpoint_posture
from server.memory.app import rerank as rerank_service
from server.memory.app.log_once import LogOnce
from server.memory.domain.rerank_names import BUILTIN_OPENAI, check_rerank_name
from server.memory.domain.sensitivity import without_high
from server.observability import degradations
from server.settings import local_rerank_alias, settings

log = logging.getLogger("loom.session_rerank")

# A default that is no reranker's name is logged once per value.
_BAD_DEFAULT_LOGGED = LogOnce()
# not a setting: the least time a search.query section must have left to call its reranker,
# as knowledge search keeps; the section answers with the fused order in it.
_RESERVE_S = 0.05


def endpoint() -> str:
    """The deployment's reranker for conversation searches; '' for none. An LLM-free read
    takes none, and builtin:openai is none where no LLM call is allowed. A default that is
    not a reranker a request may name (a URL, an unconfigured name) is none."""
    if reads_llm_free():
        return ""
    default = settings.conversation_search_rerank_default
    try:
        name = check_rerank_name(default)
    except ValueError as e:
        if _BAD_DEFAULT_LOGGED.first(default):
            log.warning("conversation_search_rerank_default is not used: %s", e)
        return ""
    if name == "none" or (name.startswith(BUILTIN_OPENAI) and no_llm_call()):
        return ""
    return name


async def reranked(
    name: str,
    query: str,
    head: list[SessionHit],
    after: list[SessionHit],
    *,
    needles: Sequence[str],
    org: str,
    fits: Callable[[list[SessionHit]], bool],
) -> tuple[list[SessionHit], RerankLeg | None]:
    """`head`, turns with their text, in the order the reranker `name` gives them, and the
    reranker's leg of the coverage. A turn that reads as high is left out: no page serves it
    and no reranker may read it. `after` holds the turns the page may take past the head: when
    those of both that a page serves all have a place on it (`fits`), the reranker could
    leave none out, and there is no call and no leg. A timeout, a failure or a skipped call
    keeps the fused order, named in `degraded`; a held or refused model call raises.

    Each candidate shows the reranker the part of the turn around its first match
    (`excerpt`), since a match deep in a long turn is outside its first characters."""
    chars = settings.knowledge_search_rerank_excerpt_chars

    def candidates() -> tuple[list[SessionHit], bool, list[rerank_service.RerankCandidate]]:
        readable = without_high(head, lambda h: h.content)
        if fits(readable) and fits(readable + without_high(after, lambda h: h.content)):
            return readable, True, []
        sent = [
            rerank_service.RerankCandidate(
                memory_key=str(i),
                namespace="",
                content_excerpt=excerpt(h.content, needles, chars),
                memory_type="conversation",
                similarity=h.score,
            )
            for i, h in enumerate(readable)
        ]
        return readable, False, sent

    # Both read whole turns, which can be long: off the event loop.
    readable, all_placed, sent = await asyncio.to_thread(candidates)
    if all_placed:
        return readable, None
    if cut_deadline.left_s() <= _RESERVE_S:
        degradations.partial("rerank", "input_order_kept", "section cut")
        return readable, rerank_leg(name, "skipped", "timeout")
    # The call is judged by the namespace storing each turn it carries.
    with endpoint_posture.carrying({h.namespace for h in readable}):
        call = rerank_service.rerank_outcome(
            endpoint=name,
            prompt_template="",
            query=query,
            candidates=sent,
            org=org,
            excerpt_chars=chars,
            timeout_s=rerank_service.endpoint_timeout_s(
                name, settings.knowledge_search_rerank_timeout_s
            ),
            own_deadline=local_rerank_alias(name) is not None,
        )
        try:
            outcome = await cut_deadline.ahead(call, _RESERVE_S)
        except TimeoutError:
            # The section's cut, not the endpoint's failure.
            degradations.partial("rerank", "input_order_kept", "section cut")
            return readable, rerank_leg(name, "skipped", "timeout")
    if outcome.state == "skipped":
        return readable, rerank_leg(name, "skipped", outcome.reason)
    return [readable[int(c.memory_key)] for c in outcome.ordered], rerank_leg(name, "applied", None)
