"""The session a key's `memory.set` chunks are written under (`loom.memory_chunks`). It
derives from the key alone, so a later write for the same key finds them by primary key
and a reader can tell a memory.set chunk from a conversation one. With it, the test of
whether a value is chunked at all, which a client that chooses between `memory.set` and
`memory.bulk_set` reads too: only `memory.set` writes the chunks."""

from __future__ import annotations

import json
from typing import Any

SESSION_PREFIX = "memory.set:"


def set_chunk_session_id(memory_key: str) -> str:
    """The deterministic `session_id` (and `source_url`) of a key's memory.set chunks."""
    return f"{SESSION_PREFIX}{memory_key}"


def derives_set_chunks(
    value: Any, memory_type: str, memory_key: str, limit: int | None = None
) -> bool:
    """Whether a `memory.set` of `value` under `memory_type` chunks it: the type is
    searchable and the row's own excerpt, of `limit` characters (the handler's when None),
    does not hold all of the value."""
    from server.memory.domain.embed_text import procedural_text_source
    from server.memory.domain.import_keys import is_import_key
    from server.memory.domain.memory_types import is_searchable_type

    if limit is None:
        # The handler's excerpt limit: what the row's own vector already covers.
        from server.memory.domain.excerpt import EXCERPT_LIMIT

        limit = EXCERPT_LIMIT
    if not is_searchable_type(memory_type):
        return False
    # Measured on the stored JSON, where a non-ASCII character takes six: never shorter
    # than the text the excerpt is cut from (`build_excerpt` reads those escapes back), so
    # every value the excerpt clips is chunked, and a value's chunk identities, which
    # search checks a chunk against, do not depend on its excerpt. The excerpt keeps room
    # for the key suffix `build_excerpt` adds.
    if memory_key and not is_import_key(memory_key):
        limit -= len(f" (#{memory_key})")
    embedded = procedural_text_source(memory_type, value) or json.dumps(value)
    return len(embedded) > limit
