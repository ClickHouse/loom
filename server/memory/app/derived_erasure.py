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

An erased shadow row, a fact a capture drawn from per-item reads stored apart, takes the
turns that capture stored beside it (`purge_turns`): the evidence rows its links name and
the raw-turn chunks that copy them, whether or not each quotes the person, since the fact
was judged on what it took from them. A turn another fact of the capture links goes with
it: that fact keeps its links, with no turn text. A label namespace's erasure deletes the
turns of a shadow it finds through the rows it takes the same way (`shadow_turns`).

An erased key costs one history lookup per version and one redaction per distinct text:
a redaction also scrubs the later versions that copy its text, whose lookup then finds
them redacted and skips them. Each redaction is a head read, two mutations on
`loom.memory` and `loom.memory_versions` that wait for every replica, and the key's
derivative scrubs. The turns of a page of erased shadow rows are purged together
(`purge_turns`): a read of their links and one of each shadow's chunks that copy them, then
a count and a lightweight delete of each table and a chunk index purge request, each for as
many rows as a parameter carries.
"""

from __future__ import annotations

import logging
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

import server.memory.store as memory_repo
from server.core import pg
from server.core.ch import sequential_reads
from server.memory.app import curation, handlers, webhooks
from server.memory.domain.lineage import MemoryKey
from server.memory.domain.webhook_events import memory_change
from server.memory.store import apart_turns, pg_memory, version_over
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
    """The head at `key`, a deleted one too, read current from the memory authority under
    the name `key` is stored in, with no label condition, whatever its requester reads."""
    return await memory_repo.get_by_key_for_write(
        _identity(org, key), key[4], fresh=True, strong=True, include_tombstoned=True
    )


async def _end(head: MemoryRow, trace: str) -> int:
    """`head` tombstoned exactly over itself, with what was derived from it retired and
    the `memory.tombstoned` event; answers the tombstone's version."""
    version = version_over(head)
    await handlers._write_tombstone_row(
        head, version=version, trace=trace, refuse_value=False, exact=True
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
    """The live head at `key` ended while it carries `memory_id` (`_end`); False when no
    live head is left, or when the head carries another id: the key was deleted and
    written again since, and holds another memory."""
    head = await _head(org, key)
    if head is None or head.tombstoned_at is not None or head.memory_id != memory_id:
        return False
    await _end(head, trace)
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


async def purge_turns(org: str, ends: Sequence[tuple[MemoryKey, int]]) -> int:
    """The turns the captures stored beside the erased shadow rows of `ends` (each key and
    the version that ended its judged head) deleted (`apart_turns`), those each row's
    versions up to that version link, all of them at once; answers the rows deleted."""
    return sum((await _turns(org, ends, apply=True)).values())


async def turns_left(org: str, ends: Sequence[tuple[MemoryKey, int]]) -> dict[str, int]:
    """table -> the rows `purge_turns` still finds of the erased shadow rows of `ends` (each
    key and the version that ended its judged head), all of them read at once."""
    return {table: n for table, n in (await _turns(org, ends, apply=False)).items() if n}


async def _turns(org: str, ends: Sequence[tuple[MemoryKey, int]], *, apply: bool) -> dict[str, int]:
    """table -> the rows of the turns the rows of `ends` link (`apart_turns`), deleted with
    `apply`."""
    return await _scrubbed(org, await apart_turns.linked(org, ends), apply=apply)


async def shadow_turns(
    org: str,
    namespace: str,
    named: Mapping[str, Collection[tuple[str, str]]],
    *,
    reached: tuple[str, Mapping[str, Any]],
    apply: bool,
) -> dict[str, int]:
    """table -> the rows of the turns of the derived shadow `namespace` that `named` names
    (evidence id -> the session and user of each row that names it), with the chunks that
    copy them (`apart_turns.copied`), deleted with `apply`, the chunks first: a chunk's user
    is read from the evidence row of the turn it copies. A label namespace's erasure takes
    them so (`label_reach`). The chunks that meet `reached`, a condition with its
    parameters, stay: the step takes those raw-turn chunks itself, after the turns, so
    until the turns are gone a rerun and the census still find them through those
    chunks."""
    if not named:
        return {}
    found = {namespace: await apart_turns.copied(org, namespace, named)}
    return await _scrubbed(org, found, reached=reached, apply=apply)


LIVE_IDS_PAGE = 10_000  # not a setting: the memory ids one read of the heads binds


async def live_ids(org: str, pairs: Collection[tuple[str, str]]) -> frozenset[tuple[str, str]]:
    """Those of the (namespace, memory id) `pairs` whose namespace holds a head of the id
    under the Postgres authority, a tombstoned or expired one too
    (`pg_memory.head_keys_by_ids`): a memory that stays, whatever ClickHouse's copy says.
    Each namespace is asked only for its own ids, since a person's kept version in a
    derived shadow and the shared row beside it in the target can hold one memory id. A
    page of ids a read per namespace."""
    by_namespace: dict[str, set[str]] = {}
    for namespace, mid in pairs:
        by_namespace.setdefault(namespace, set()).add(mid)
    out: set[tuple[str, str]] = set()
    for namespace, ids in sorted(by_namespace.items()):
        asked = sorted(ids)
        for start in range(0, len(asked), LIVE_IDS_PAGE):
            page = asked[start : start + LIVE_IDS_PAGE]
            heads = await pg_memory.head_keys_by_ids(org, namespace, page)
            out.update((namespace, mid) for mid in heads)
    return frozenset(out)


async def _scrubbed(
    org: str,
    found: Mapping[str, apart_turns.Turns],
    *,
    reached: tuple[str, Mapping[str, Any]] | None = None,
    apply: bool,
) -> dict[str, int]:
    """table -> the rows of the turns `found`, but the chunks that meet `reached`, deleted
    with `apply`."""
    with sequential_reads():  # a count that misses a row would leave it
        scrubs = apart_turns.scrubs(org, found, reached=reached)
        return await memory_repo.run_scrubs(scrubs, apply=apply)


__all__ = [
    "HeadNow",
    "authority_heads",
    "authority_left",
    "live_ids",
    "purge_turns",
    "redact",
    "shadow_turns",
    "tombstone",
    "tombstone_id",
    "turns_left",
]
