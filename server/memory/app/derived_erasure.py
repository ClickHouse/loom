"""What a person erasure does to a memory row derived from the person's items
(docs/architecture/speaker-erasure.md, "Derived rows"): any writer's row, a shadow row
included, whose `derived_from` edge points at one of the person's items.

An erased row loses the head it was judged on to a tombstone written exactly over it,
through the funnel every delete takes (its vectors, chunks and summaries retired with
it), then every version of its key up to that tombstone is redacted in place
(`curation.redact_version`, ungated: the erasure was authorized when it was confirmed).
A write since the judgement is not the erasure's: the caller judges it again. A kept row
keeps its head; only the earlier versions the erasure names are redacted. The
extractor's decisions never come here: `decision_purge` purges them. Under the Postgres
authority a write held to a judged key (storage-authority.md#held-writes) is judged as
its next version, and one that quotes the person is deleted: never committed, it would
otherwise be admitted after the erasure.

An erased key costs one history lookup per version and one redaction per distinct text:
a redaction also scrubs the later versions that copy its text, whose lookup then finds
them redacted and skips them. Each redaction is a head read, two mutations on
`loom.memory` and `loom.memory_versions` that wait for every replica, and the key's
derivative scrubs.
"""

from __future__ import annotations

import logging
from collections.abc import Collection, Sequence
from dataclasses import dataclass

import server.memory.store as memory_repo
from server.core import pg
from server.core.naming import is_shadow, target_of
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.memory.app import curation, handlers, webhooks
from server.memory.domain.lineage import MemoryKey
from server.memory.domain.webhook_events import memory_change
from server.memory.store import pg_held, pg_memory, version_over
from server.memory.store.rows import Identity, MemoryRow, stored_value_text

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


async def _head(org: str, key: MemoryKey) -> MemoryRow | None:
    """The head at `key`, a deleted one too, read current from the memory authority."""
    return await memory_repo.get_by_key(
        _identity(org, key),
        key[4],
        fresh=True,
        strong=True,
        include_tombstoned=True,
        scope=WHOLE_NAMESPACE,
    )


async def _end(head: MemoryRow, trace: str, forget_held: pg_held.HeldForget | None = None) -> int:
    """`head` tombstoned exactly over itself, with what was derived from it retired and
    the `memory.tombstoned` event, the writes held that `forget_held` names superseded in
    its commit; answers the tombstone's version."""
    version = version_over(head)
    await handlers._write_tombstone_row(
        head, version=version, trace=trace, refuse_value=False, exact=True, forget_held=forget_held
    )
    try:
        await handlers._retire_derived(head, version=version, op=_OP)
    finally:
        await webhooks.announce([("memory.tombstoned", memory_change(head, version))])
    return version


async def tombstone(org: str, key: MemoryKey, *, at: int, trace: str) -> int | None:
    """The head at `key` ended while it is version `at` (`_end`), or left as it is when
    already deleted. Answers the version that ends it (the tombstone's, or `at`), None
    when the head read is not version `at`: a later write or tombstone, or no row."""
    head = await _head(org, key)
    if head is None or head.version != at:
        return None
    if head.tombstoned_at is not None:
        return at
    return await _end(head, trace)


async def tombstone_id(org: str, key: MemoryKey, *, memory_id: str, trace: str) -> bool:
    """The live head at `key` ended while it carries `memory_id` (`_end`). For a memory of
    the target, its commit supersedes the writes held to its key under its identity, as
    `memory.delete`'s does: each would have been a version of that memory. It refuses none
    of their text, as it refuses none of the memory's. False when no live head is left, or
    when the head carries another id: the key was deleted and written again since, and
    holds another memory."""
    head = await _head(org, key)
    if head is None or head.tombstoned_at is not None or head.memory_id != memory_id:
        return False
    # No write is held over a derived shadow's memory: one its label would store there is
    # refused, never held, and a held update whose memory moved there since is superseded at
    # its admission. So the tombstone of one supersedes none.
    held = None if is_shadow(key[0]) else pg_held.HeldForget(head=(org, *key))
    await _end(head, trace, held)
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


async def held_writes(org: str, namespace: str, keys: Sequence[str]) -> list[pg_held.HeldValue]:
    """The writes held to `keys` in `namespace`, under any identity; none under
    ClickHouse's authority, which holds no write."""
    if not pg.enabled() or not keys:
        return []
    return await pg_held.held_values(org, namespace, keys)


async def held_since(org: str, key: MemoryKey, seen: Collection[str]) -> bool:
    """Whether a write is held to `key`, named under its target, where every write is held,
    but those of `seen`, the ids its judgement read: one held since, which committed would
    have superseded the head judged."""
    ns, agent, user_id, session_id, memory_key = key
    return any(
        (h.agent, h.user_id, h.session_id) == (agent, user_id, session_id) and h.held_id not in seen
        for h in await held_writes(org, target_of(ns), [memory_key])
    )


async def moved_past(org: str, key: MemoryKey, seen: Collection[str], end: int) -> bool:
    """Whether the memory at `key` moved past `end`, the tombstone that ends its judged
    head: a write held to its identity since the judgement (`held_since`), or a later
    version over the tombstone, one its commit carried and admitted since or any other.
    Read in that order, so a write admitted between the two reads is the head at the
    second; nothing is read off the Postgres authority."""
    if await held_since(org, key, seen):
        return True
    head = (await authority_heads(org, [key])).get(key)
    return head is not None and head.version > end


async def erase_held(org: str, held_ids: Sequence[str]) -> int:
    """Delete the writes of `held_ids` that are still held, each judged to quote the
    person. One admitted since is a row, which the erasure judges as any write since.
    Answers how many."""
    if not pg.enabled() or not held_ids:
        return 0
    return await pg_held.erase(org, held_ids)


__all__ = [
    "HeadNow",
    "authority_heads",
    "authority_left",
    "erase_held",
    "held_since",
    "held_writes",
    "moved_past",
    "redact",
    "tombstone",
    "tombstone_id",
]
