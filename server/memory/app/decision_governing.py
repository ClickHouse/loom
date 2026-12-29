"""The item a per-item decision is read through (docs/architecture/decision-lineage.md,
Per-item decisions): its active record's `origin_item`, first the item it was mined from.

When that item leaves every read, the cascade hands the decision to the newest live item
of its lineage with the same list origin, by when each said it, rewriting `origin_item` in
place under the decision's review lease: no new version, no memory row write, and a
hash-only `decision.cascade` audit row naming the two items by their addresses' sha256.
With none left, `origin_item` is emptied and the decision reads orphaned: its scope is
set, and no reader is admitted to it (`decision_mirror.governing_item`). A later version
carries the item forward (`decision.version_payload`).
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping, Sequence
from contextlib import AbstractAsyncContextManager, nullcontext
from typing import Any

from server.core.ch import own_write_reads
from server.core.datetimes import as_aware_utc
from server.core.errors import OverloadedError
from server.knowledge.app.document_state import HeadFacts
from server.knowledge.app.removal_audit import address_sha256
from server.memory.app import decision_review
from server.memory.app import records as record_writes
from server.memory.app.decision_causes import DocRef, is_gone
from server.memory.app.decisions import parse_record_json
from server.memory.domain.decision_schema import SCHEMA_NAME
from server.memory.domain.decision_scope import scope_value
from server.memory.domain.lineage import CASCADE_ACTOR, LineageEdge
from server.memory.store import DecisionRecord, MemoryRow, active_decision_records
from server.observability import audit

log = logging.getLogger("loom.decision_governing")


def next_item(
    edges: Sequence[LineageEdge], scope: str, live: Callable[[tuple[str, str]], bool]
) -> str:
    """The item that governs a per-item decision of the list origin `scope` once its own
    left: the newest by said time among its live lineage edges of that scope whose
    document is live, the later address on a tie; '' with none."""
    held = [e for e in edges if e.state == "live" and e.scope == scope and live(e.address)]
    if not held:
        return ""
    newest = max(
        held,
        key=lambda e: (
            e.said_at is not None,
            as_aware_utc(e.said_at) if e.said_at is not None else None,
            e.source_uri,
        ),
    )
    return newest.source_uri


async def reassign(
    org: str,
    mirror: str,
    keys: Sequence[str],
    edges: Mapping[str, Sequence[LineageEdge]],
    heads: Mapping[str, MemoryRow],
    facts: Mapping[DocRef, HeadFacts],
    *,
    pass_id: str,
) -> int:
    """For each of `keys`, per-item decisions of `mirror` the cascade swept, whose active
    record's governing item is no longer live, that record's `origin_item` rewritten to
    the item that governs now (`next_item` over its `edges`), under the review lease of
    its row in `heads`, tombstoned or not, never waited for. An item lives while its head
    in `facts` (the heads its edges cite) does, a worker's copy included: the cascade
    reads every copy address live, which would keep a gone copy governing. A key with no
    row has no review to wait for: a review reads the row it judges. A key whose lease is
    held or whose record moved is left for the next pass. Each rewrite that landed is
    audited under the cascade's pass `pass_id` (`_handoff`), in one insert once the loop
    ends or raises, since it changes who reads the decision. Answers the records
    rewritten."""
    if not keys:
        return 0

    def live(ref: DocRef) -> bool:
        return not is_gone(facts, ref)

    with own_write_reads():
        held = await active_decision_records(org, mirror, list(keys))
    handed: list[dict[str, Any]] = []
    try:
        for r in held:
            record = parse_record_json(r.record_json)
            scope = scope_value(record)
            item = str(record.get("origin_item") or "")
            if not scope or (item and live((mirror, item))):
                continue
            new = next_item(edges.get(r.memory_key, ()), scope, live)
            if new == item:
                continue
            head = heads.get(r.memory_key)
            memory_id = str(head.memory_id) if head is not None else ""
            try:
                landed = await _restamp(org, mirror, r, record | {"origin_item": new}, memory_id)
            except OverloadedError as e:
                log.info("governing item of %s left for the next pass: %s", r.memory_key, e)
                continue
            if landed:
                handed.append(_handoff(r, memory_id, item, new, pass_id))
    finally:
        await audit.emit_many(
            "decision.cascade", org=org, namespace=mirror, actor=CASCADE_ACTOR, subjects=handed
        )
    return len(handed)


def _handoff(
    r: DecisionRecord, memory_id: str, item: str, new: str, pass_id: str
) -> dict[str, Any]:
    """The hash-only audit subject of the record `r` handed from the item `item` to `new`,
    each named by its address's sha256, '' for none: `orphaned` when `new` is ''."""
    return {
        "memory_key": r.memory_key,
        "memory_id": memory_id,
        "record_id": r.record_id,
        "action": "handed_off" if new else "orphaned",
        "from_address_sha256": address_sha256(item) if item else "",
        "to_address_sha256": address_sha256(new) if new else "",
        "pass_id": pass_id,
    }


async def _restamp(
    org: str, mirror: str, r: DecisionRecord, record: dict[str, Any], memory_id: str
) -> int:
    lease: AbstractAsyncContextManager[None] = (
        decision_review.review_lease(org, memory_id, wait_s=0) if memory_id else nullcontext()
    )
    async with lease:
        change = record_writes.RecordChange(record, read_version=r.version)
        return await record_writes.restamp_records(
            org, mirror, SCHEMA_NAME, r.memory_key, {r.record_id: change}
        )


__all__ = ["next_item", "reassign"]
