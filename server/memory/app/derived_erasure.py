"""What a person erasure does to a memory row derived from the person's items
(docs/architecture/speaker-erasure.md, "Derived rows"): any writer's row, a shadow row
included, whose `derived_from` edge points at one of the person's items.

An erased row loses its live head to a tombstone, through the funnel every delete takes
(its vectors, chunks and summaries retired with it), then every version of its key,
the tombstone included, is redacted in place (`curation.redact_version`, ungated: the
erasure was authorized when it was confirmed). A kept row keeps its head; only the
earlier versions the erasure names are redacted. The extractor's decisions never come
here: `decision_purge` purges them.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence

import server.memory.store as memory_repo
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.memory.app import curation, handlers, webhooks
from server.memory.domain.lineage import MemoryKey
from server.memory.domain.webhook_events import memory_change
from server.memory.store import version_over
from server.memory.store.rows import Identity

log = logging.getLogger(__name__)

_OP = "erasure.speaker"


def _identity(org: str, key: MemoryKey) -> Identity:
    ns, agent, user_id, session_id, _ = key
    return Identity(org=org, namespace=ns, agent=agent, user_id=user_id, session_id=session_id)


async def tombstone(org: str, key: MemoryKey, *, trace: str) -> bool:
    """The live head at `key` tombstoned, exact over the head read, with what was derived
    from it retired and the `memory.tombstoned` event; False when no live head is left."""
    head = await memory_repo.get_by_key(
        _identity(org, key),
        key[4],
        fresh=True,
        strong=True,
        include_tombstoned=True,
        scope=WHOLE_NAMESPACE,
    )
    if head is None or head.tombstoned_at is not None:
        return False
    version = version_over(head)
    await handlers._write_tombstone_row(
        head, version=version, trace=trace, refuse_value=False, exact=True
    )
    try:
        await handlers._retire_derived(head, version=version, op=_OP)
    finally:
        await webhooks.announce([("memory.tombstoned", memory_change(head, version))])
    return True


async def redact(
    org: str, versions: Sequence[tuple[str, int]], *, reason: str, redacted_by: str
) -> int:
    """Each (memory_id, version) of `versions` redacted in place with its copies and what
    quotes it; a version no store holds any longer, or the live head, is skipped. Answers
    the versions redacted."""
    done = 0
    for memory_id, version in versions:
        target = await memory_repo.find_history_target(org, memory_id, int(version))
        if target is None or target.redacted_at is not None:
            continue
        out = await curation.redact_version(
            org,
            target,
            int(version),
            memory_id=memory_id,
            reason=reason,
            redacted_by=redacted_by,
            gated=False,
        )
        if out.refused_head:
            log.info("derived erasure: the live head of a kept row is not redacted")
            continue
        done += int(bool(out.redacted))
    return done


__all__ = ["redact", "tombstone"]
