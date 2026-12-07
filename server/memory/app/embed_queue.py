"""The embedding queue of a write that stores a memory without its vector."""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from typing import Any

from server.core.error_summary import error_summary

log = logging.getLogger(__name__)


async def queue_written(rows: Sequence[Mapping[str, Any]], *, ch: Any) -> None:
    """Queue the loom.memory `rows` a write just stored for the embedding worker, which
    embeds each under this deployment's embedder (`store.queue_for_embedding`). Never
    raises: the rows are stored, and the worker's orphan scan queues the ones a failure
    here leaves out."""
    import server.memory.store as memory_repo
    from server.embedding import get_embedder

    if not rows:
        return
    try:
        await memory_repo.queue_for_embedding(
            [memory_repo.identity_key(r) for r in rows],
            embedding_model=get_embedder().model_name,
            ch=ch,
        )
    except Exception as e:  # noqa: BLE001 — the memory rows are stored; the orphan scan queues them
        log.warning(
            "%d stored memories were not queued for embedding; the embedding worker's "
            "orphan scan queues them: %s",
            len(rows),
            error_summary(e),
        )
