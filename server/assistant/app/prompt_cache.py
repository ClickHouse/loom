"""The answer loop's cached prompt prefix: its digest, and the gate that lets one answer
write a prefix to the provider's cache while the others on it wait to read it.

A provider caches a prefix once a response to it begins. Answers that start together on
a prefix no answer has written would each pay its write, so the first answer on a digest
sends at once and the others wait until its response begins streaming, at most
`assistant_prompt_cache_wait_s`. The gate is an optimisation of one process: it holds no
state outside it, and a replica that does not wait only pays the write again.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from typing import Any, Final

from server.core.hashing import sha256_value
from server.core.ttl_cache import TtlCache
from server.llm import agent as models
from server.settings import settings

log = logging.getLogger(__name__)

# How long the provider keeps a prefix after its last read, by the lifetime its marker asks
# for: a marker without one asks for the provider's default.
_TTL_S: Final = {"5m": 300.0, "1h": 3_600.0}
# The prefixes an answer of this process wrote, by digest: an event set once the writer's
# response began, or it gave up. An entry lives as long as the provider keeps its prefix,
# and each read puts it again, as a read restarts the provider's lifetime.
_PREFIXES: TtlCache[str, asyncio.Event] = TtlCache(
    _TTL_S["5m"], name="assistant.prompt_prefixes", maxsize=1_024
)


def prefix_digest(model: str, tools: Sequence[Mapping[str, Any]], system: str) -> str:
    """What the provider caches for every answer, as a key: the route and model, the tool
    descriptors in their order and the system text. Independent of dict key order."""
    return sha256_value([model, tools, system])[:32]


def lifetime_s(provider: str, marker: Mapping[str, str]) -> float:
    """How long the provider keeps the prefix after its last read: what `marker` asks for
    on a route that sends it (`CACHE_MARKER_PROVIDERS`), else the provider's default."""
    asked = marker.get("ttl", "5m") if provider in models.CACHE_MARKER_PROVIDERS else "5m"
    return _TTL_S[asked]


@contextlib.asynccontextmanager
async def turn(digest: str, kept_s: float) -> AsyncIterator[Callable[[], None] | None]:
    """Hold the answer's first model call on `digest`, which the provider keeps `kept_s`
    after its last read (`lifetime_s`). The caller passes what it yields to its turn
    (`Turn.on_stream`): the writing answer's function, which the turn calls once the
    response began, or None for an answer that reads and so wakes no one."""
    started = _PREFIXES.get(digest)
    if started is not None:
        _PREFIXES.put(digest, started, ttl_s=kept_s)
        clock = asyncio.get_running_loop().time
        began = clock()
        role = "read"
        if not started.is_set():
            role = "waited"
            with contextlib.suppress(TimeoutError):
                async with asyncio.timeout(settings.assistant_prompt_cache_wait_s):
                    await started.wait()
        log.debug(
            "assistant prompt cache %s digest=%s waited_ms=%d",
            role,
            digest[:12],
            int((clock() - began) * 1000),
        )
        yield None
        return
    started = asyncio.Event()
    _PREFIXES.put(digest, started, ttl_s=kept_s)
    log.debug("assistant prompt cache write digest=%s waited_ms=0", digest[:12])
    try:
        yield started.set
    finally:
        if not started.is_set():
            # The write never began (a refusal, an error, a cancel, or a route that does
            # not stream): release the waiters, and forget the digest so the next answer
            # writes.
            started.set()
            if _PREFIXES.get(digest) is started:
                _PREFIXES.pop(digest)
