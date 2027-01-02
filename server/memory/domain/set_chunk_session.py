"""The session a key's `memory.set` chunks are written under (`loom.memory_chunks`). It
derives from the key alone, so a later write for the same key finds them by primary key
and a reader can tell a memory.set chunk from a conversation one, whose source is a
capture's (`CAPTURE_SOURCE`). Also what a write's chunk step does with the value it stores
(`SetChunks`)."""

from __future__ import annotations

from typing import NamedTuple

SESSION_PREFIX = "memory.set:"
# The `source_url` of a capture's raw-turn chunks, then `:<session id>`
# (`chunk_projection.write_memory_chunks`); a key's chunks carry its session instead.
CAPTURE_SOURCE = "memory.set_from_messages"


class SetChunks(NamedTuple):
    """What a write's chunk step does with the value of the row it stores: whether it cuts
    the value into chunks, and whether the chunk cap leaves the value's tail out of them."""

    chunked: bool = False
    clipped: bool = False

    def stored(self, written: int) -> SetChunks:
        """What the step did once it wrote `written` chunk rows: this plan, or nothing when
        it wrote none (the embedder failed, the key's head changed while they embedded, or
        its writer holds a `high` memory of the key)."""
        return self if written else SetChunks()


def set_chunk_session_id(memory_key: str) -> str:
    """The deterministic `session_id` (and `source_url`) of a key's memory.set chunks."""
    return f"{SESSION_PREFIX}{memory_key}"
