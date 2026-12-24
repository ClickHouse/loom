"""What a person erasure does to a memory row derived from the person's items
(docs/architecture/speaker-erasure.md, "Derived rows"): any writer's row, a shadow row
included, whose `derived_from` edge points at one of the person's items.

An erased row loses the head it was judged on to a tombstone written exactly over it,
through the funnel every delete takes (its vectors, chunks and summaries retired with
it), then every version of its key up to that tombstone is redacted in place
(`curation.redact_version`, ungated: the erasure was authorized when it was confirmed).
A write since the judgement is not the erasure's: the caller judges it again. A kept row
keeps its head; only the earlier versions the erasure names are redacted. The
extractor's decisions never come here: `decision_purge` purges them.

An erased key costs one history lookup per version and one redaction per distinct text:
a redaction also scrubs the later versions that copy its text, whose lookup then finds
them redacted and skips them. Each redaction is a head read, two mutations on
`loom.memory` and `loom.memory_versions` that wait for every replica, and the key's
derivative scrubs.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import dataclass

import server.memory.store as memory_repo
from server.core import pg
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.memory.app import curation, handlers, webhooks
from server.memory.domain.lineage import MemoryKey
from server.memory.domain.webhook_events import memory_change
from server.memory.store import pg_memory, version_over
from server.memory.store.rows import Identity, stored_value_text

log = logging.getLogger(__name__)

_OP = "erasure.speaker"


@dataclass(frozen=True, slots=True)
class HeadNow:
    """A memory key's head as the Postgres authority holds it."""

    memory_id: str
    version: int
    value: str  # as stored: the JSON `memory.set` wrote, as ClickHouse's column holds it
    label_set_id: int
    tombstoned: bool
    redacted: bool
    sensitivity: str


async def authority_heads(org: str, keys: Sequence[MemoryKey]) -> dict[MemoryKey, HeadNow]:
    """key -> its head on the Postgres authority, a deleted one too, for each of `keys`
    it holds; nothing under ClickHouse's authority, whose heads the caller read."""
    if not pg.enabled() or not keys:
        return {}
    rows = await memory_repo.memory_rows_by_identity_keys(
        [(org, *k) for k in keys], include_tombstoned=True
    )
    return {
        (r.namespace, r.agent, r.user_id, r.session_id, r.memory_key): HeadNow(
            memory_id=str(r.memory_id),
            version=int(r.version),
            value=stored_value_text(r),
            label_set_id=int(r.label_set_id),
            tombstoned=r.tombstoned_at is not None or r.status == "tombstoned",
            redacted=r.redacted_at is not None,
            sensitivity=r.sensitivity,
        )
        for r in rows.values()
    }


async def authority_left(
    org: str,
    ends: Sequence[tuple[MemoryKey, int]],
    versions: Sequence[tuple[MemoryKey, str, int]] = (),
) -> dict[str, int]:
    """What the erase of each key of `ends` (with the version that ended its judged head)
    and the scrub of `versions` ((key, memory_id, version)) left on the Postgres
    authority, by table (`pg_memory.text_left`); nothing under ClickHouse's."""
    if not pg.enabled() or not (ends or versions):
        return {}
    return await pg_memory.text_left(
        [((org, *k), e) for k, e in ends], [((org, *k), m, v) for k, m, v in versions]
    )


def _identity(org: str, key: MemoryKey) -> Identity:
    ns, agent, user_id, session_id, _ = key
    return Identity(org=org, namespace=ns, agent=agent, user_id=user_id, session_id=session_id)


async def tombstone(org: str, key: MemoryKey, *, at: int | None, trace: str) -> int | None:
    """The head at `key` ended while it is version `at` (None: whichever version is the
    head): tombstoned exactly over the head read, with what was derived from it retired
    and the `memory.tombstoned` event, or left as it is when already deleted. Answers the
    version that ends it (the tombstone's, or `at`), None when the head read is not
    version `at`: a later write or tombstone, or no row; with `at` None, also when the
    head was already deleted."""
    head = await memory_repo.get_by_key(
        _identity(org, key),
        key[4],
        fresh=True,
        strong=True,
        include_tombstoned=True,
        scope=WHOLE_NAMESPACE,
    )
    if head is None or (at is not None and head.version != at):
        return None
    if head.tombstoned_at is not None:
        return at
    version = version_over(head)
    await handlers._write_tombstone_row(
        head, version=version, trace=trace, refuse_value=False, exact=True
    )
    try:
        await handlers._retire_derived(head, version=version, op=_OP)
    finally:
        await webhooks.announce([("memory.tombstoned", memory_change(head, version))])
    return version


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


__all__ = ["HeadNow", "authority_heads", "authority_left", "redact", "tombstone"]
