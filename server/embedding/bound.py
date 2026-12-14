"""The bounded embed of a search: every embed a memory search makes and a knowledge search's
query embed."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from server.core.ch import QueryVector
from server.core.errors import EmbedTimeoutError
from server.settings import settings

log = logging.getLogger(__name__)


async def bounded_embed(
    embedder: Any, text: str, actual_work: dict[str, Any] | None = None
) -> QueryVector:
    """The vector of `text` within `memory_search_embed_bound_s` per attempt. A
    `QueryVector`, so the statements that bind it share one parameter text.

    The provider client allows 20 s per request and three retries, which is right for a
    write and wrong for a read the agent is waiting on (a single slow embed can take nearly
    the whole search's wall time). A timed-out attempt is cancelled (the request with it)
    and retried up to `memory_search_embed_bound_retries` times; then it raises
    `EmbedTimeoutError`: a query embed answers it as a 503 so the caller retries instead of
    waiting, and a side leg drops. A bound of 0 keeps the unbounded call."""
    bound = float(settings.memory_search_embed_bound_s)
    if bound <= 0:
        return QueryVector(await embedder.embed(text))
    attempts = 1 + max(0, int(settings.memory_search_embed_bound_retries))
    for attempt in range(1, attempts + 1):
        vector = await _attempt(embedder, text, bound)
        if vector is not None:
            return QueryVector(vector)
        if actual_work is not None:
            actual_work["embed_timeouts"] = int(actual_work.get("embed_timeouts", 0) or 0) + 1
        log.warning("search embed exceeded %.1fs (attempt %d/%d)", bound, attempt, attempts)
    raise EmbedTimeoutError(
        f"the embedding provider did not answer within {bound:.1f}s on {attempts} attempt(s)"
    )


async def _attempt(embedder: Any, text: str, bound: float) -> list[float] | None:
    """The vector of one try, or None when `bound` passes first. The call runs as a task of
    its own and gets one cancel, from the bound or from the caller's own cancellation,
    whichever comes first: a second cancel landing while the HTTP client closes the call's
    connection leaves the connection open, the provider still working on it. memory.ask
    cancels its knowledge read a moment before that read's own bound runs out when the
    memory search fails on the same stalled embed."""
    call: asyncio.Task[list[float]] = asyncio.create_task(embedder.embed(text))
    # A caller cancelled away never reads the call's error: read it here, so none is logged.
    call.add_done_callback(lambda c: c.cancelled() or c.exception())
    try:
        await asyncio.wait({call}, timeout=bound)
    finally:
        call.cancel()  # a no-op once the call is done
    if not call.done():
        await asyncio.wait({call})  # it closes its connection before the next try
    if call.cancelled():
        return None
    try:
        return call.result()
    except TimeoutError:  # the embedder's own timeout counts as the bound's
        return None
