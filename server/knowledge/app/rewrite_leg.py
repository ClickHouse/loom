"""The rewrite leg of a document search (`rewrite: "on"`): a model's hypothetical answer
to the query, embedded with the query and ranked as one more vector leg, fused with the
others under the same filters and access checks.

It runs only where `search_rewrite_enabled` allows it, on a read that may call a model,
in a search ranked by relevance with a vector leg. A request it cannot serve, and one
whose model gave no answer, is served without it and names why in `applied`, so a search
never reads as rewritten when it was not. A request resolves the leg once (`resolve`),
under the diagnostics scope its search runs in: a wider page of its search and the
repository search joined to it (`repo_docs.run_repo_search`) reuse it
(`SearchRequest.rewrite`). The answer lives for the request alone: it is embedded and
dropped, never stored, and the model call is the memory search's hypothetical-answer call
(`hypothetical_answer`).
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from typing import NamedTuple

from server.core.llm_free import reads_llm_free
from server.core.read_envelope import Applied
from server.embedding import get_embedder
from server.embedding.bound import bounded_embed
from server.knowledge.api.models_knowledge import KnowledgeSearchInput
from server.knowledge.app.search import REWRITE_DROPPED
from server.llm.embedding_route import Reads
from server.memory.app.search.embed import hypothetical_answer
from server.observability import degradations
from server.settings import settings

log = logging.getLogger(__name__)


class Rewrite(NamedTuple):
    """A request's rewrite leg as `resolve` found it."""

    # The query and the model's answer embedded together; empty when the leg does not run.
    vec: Sequence[float]
    # The `applied` entry of a request served without the leg; None otherwise.
    applied: Applied | None


# A request that does not ask for the leg.
NOT_ASKED = Rewrite((), None)


def _off(reason: str) -> Applied:
    return Applied(field="rewrite", requested="on", served="off", reason=reason)


def clamp(input: KnowledgeSearchInput) -> Applied | None:
    """`rewrite: "on"` served off before any model call, and why: the deployment turned
    it off (`search_rewrite_enabled`), it has no model (`llm_provider` set to `none`),
    the read may call no model (`reads_llm_free`), or nothing ranks by a vector
    (`order_recent`, a lexical `search_mode`). None when the leg may run."""
    # Each setting is named in `Applied(setting=...)` itself, the spelling the live
    # settings scanner reads as a name and not a read.
    if not settings.search_rewrite_enabled:
        return Applied(
            field="rewrite", requested="on", served="off", setting="search_rewrite_enabled"
        )
    if settings.llm_disabled():
        return Applied(field="rewrite", requested="on", served="off", setting="llm_provider")
    if reads_llm_free():
        return Applied(field="rewrite", requested="on", served="off", setting="reads_llm_free")
    if input.order == "recent":
        return _off("order_recent")
    if input.search_mode == "lexical":
        return _off("search_mode")
    return None


async def resolve(input: KnowledgeSearchInput, *, reads: Reads) -> Rewrite:
    """The rewrite leg of `input`, for a search reading `reads` with its vector: its
    vector, and the `applied` entry of a request served
    without it, one `clamp` names, or one whose model gave no answer (`no_answer`) or
    whose answer could not be embedded (`embed_failed`). A failed model call or
    embedding is noted as `knowledge: rewrite_dropped`, as a failed statement of the leg
    is; an empty answer is not. `NOT_ASKED` when the request does not ask for it."""
    if input.rewrite != "on":
        return NOT_ASKED
    if (off := clamp(input)) is not None:
        return Rewrite((), off)
    answer = await hypothetical_answer(input.query, provider="knowledge", effect=REWRITE_DROPPED)
    if not answer:
        return Rewrite((), _off("no_answer"))
    try:
        text = f"{input.query}\n{answer}"
        return Rewrite(await bounded_embed(get_embedder(), text, reads=reads), None)
    except Exception as e:  # noqa: BLE001 — an additive leg: the search runs without it
        degradations.partial("knowledge", REWRITE_DROPPED, e)
        log.warning("rewrite leg not embedded: %s", type(e).__name__)
        return Rewrite((), _off("embed_failed"))


def applied(rewrite: Rewrite, *, dropped: bool) -> list[Applied]:
    """The `applied` entries of the leg as the search served it: the one `resolve` gave,
    or for a leg whose statement failed (`dropped`, `search.rewrite_dropped`)
    `read_failed`."""
    if rewrite.applied is not None:
        return [rewrite.applied]
    return [_off("read_failed")] if dropped and rewrite.vec else []


__all__ = ["NOT_ASKED", "Rewrite", "applied", "clamp", "resolve"]
