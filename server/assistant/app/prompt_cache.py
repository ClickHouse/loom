"""The answer loop's cached prompt prefix: its digest, and the gate that lets one answer
write a prefix to the provider's cache while the others on it wait to read it.

A provider caches a prefix once a response to it begins. Answers that start together on
a prefix no answer has written would each pay its write, so the first answer on a digest
sends at once and the others wait until its response begins streaming, at most
`FANOUT_WAIT_S`. The gate is an optimisation of one process: it holds no state outside
it, and a replica that does not wait only pays the write again.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections import OrderedDict
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final

from server.core.hashing import sha256_value

log = logging.getLogger(__name__)

# The longest a later answer waits for the first one's response to begin.
FANOUT_WAIT_S: Final = 10.0
# Prefixes one process remembers; the least recently used is forgotten first.
FANOUT_DIGESTS: Final = 1_024
# How long the provider keeps a prefix after its last use, by the lifetime its marker asks
# for: a marker without one asks for the provider's default.
_TTL_S: Final = {"5m": 300.0, "1h": 3_600.0}


def prefix_digest(model: str, tools: Sequence[Mapping[str, Any]], system: str) -> str:
    """What the provider caches for every answer, as a key: the route and model, the tool
    descriptors in their order and the system text. Independent of dict key order."""
    return sha256_value([model, tools, system])[:32]


@dataclass
class _Entry:
    started: asyncio.Event  # set once the writer's response began, or it gave up
    # On the loop's clock; past it, the next answer on the digest writes again. Each read
    # restarts it, as a read restarts the provider's lifetime.
    expires: float


class FanOut:
    """The first answer on a digest writes the provider's cache; the others wait for its
    response to begin, at most `FANOUT_WAIT_S`, then read what it wrote."""

    def __init__(self) -> None:
        self._entries: OrderedDict[str, _Entry] = OrderedDict()

    @contextlib.asynccontextmanager
    async def turn(
        self, digest: str, marker: Mapping[str, str]
    ) -> AsyncIterator[Callable[[], None]]:
        """Hold the answer's first model call on `digest`, whose requests carry `marker`
        (`agent.cache_marker`). The caller passes the yielded function to its turn
        (`Turn.on_stream`), which calls it once the response began."""
        clock = asyncio.get_running_loop().time
        began = clock()
        expires = began + _TTL_S[marker.get("ttl", "5m")]
        entry = self._entries.get(digest)
        if entry is not None and entry.expires > began:
            entry.expires = expires
            self._entries.move_to_end(digest)
            role = "read"
            if not entry.started.is_set():
                role = "waited"
                with contextlib.suppress(TimeoutError):
                    async with asyncio.timeout(FANOUT_WAIT_S):
                        await entry.started.wait()
            log.debug(
                "assistant prompt cache %s digest=%s waited_ms=%d",
                role,
                digest[:12],
                int((clock() - began) * 1000),
            )
            yield _nothing
            return
        entry = _Entry(asyncio.Event(), expires)
        self._entries[digest] = entry
        self._entries.move_to_end(digest)
        while len(self._entries) > FANOUT_DIGESTS:
            self._entries.popitem(last=False)
        log.debug("assistant prompt cache write digest=%s waited_ms=0", digest[:12])
        try:
            yield entry.started.set
        finally:
            if not entry.started.is_set():
                # The write never began (a refusal, an error, a cancel, or a route that
                # does not stream): release the waiters, and forget the digest so the next
                # answer writes.
                entry.started.set()
                if self._entries.get(digest) is entry:
                    del self._entries[digest]


def _nothing() -> None:
    """A waiting answer's turn wakes no one."""


FANOUT = FanOut()
