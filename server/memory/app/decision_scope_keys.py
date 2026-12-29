"""A new decision's key, apart from the decision another scope of its collection keeps at
the same key (docs/architecture/decision-lineage.md, Per-item decisions)."""

import asyncio
from collections.abc import Collection

from server.core.ch import get_client
from server.memory.app import decision_gates
from server.memory.domain.decision_schema import SCHEMA_NAME
from server.memory.domain.decision_scope import Scope, disambiguated
from server.memory.store import ActiveRecord, active_record
from server.memory.store.records import scoped_record_rows


async def other_stores(org: str, scope: Scope) -> list[str]:
    """The stores of the collection of `scope` other than its own that may hold a decision
    at a key of `scope`: the collection for a per-item decision, which a widening moves
    there with its key. None for a decision of the whole collection: every key a mirror
    holds carries a list origin's digest (`under_origin`), a narrowed decision's too, so no
    read of a mirror decides such a key, and a writer the mirror's lists refuse learns
    nothing of the mirror from the key it is answered. None, with no read, while a live
    server reads no scoped key."""
    if not scope.per_item or not await decision_gates.scope_ready():
        return []
    return [scope.namespace]


async def recorded_key(org: str, key: str, scope: Scope) -> tuple[str, ActiveRecord | None]:
    """Where a decision of `scope` whose store holds no live record at `key` is recorded,
    and the live record there (None for a new decision): `disambiguated(key, scope)` when
    the store holds a live decision under it, one of the same scope recorded while the
    collection held `key`, or when the collection holds a live decision at `key`
    (`other_stores`); else `key`. A per-item decision a widening moved into the collection
    keeps its key, so a new one of the same list origin, category and scenario would
    otherwise share it, and (collection, key) would name two rows. One gathered round of
    keyed head reads, the disambiguated key in the store and `key` in the collection; none
    for a decision of the whole collection, which takes no disambiguated key, or while a
    live server reads no scoped key."""
    others = await other_stores(org, scope)
    if not others:
        return key, None
    moved = disambiguated(key, scope)
    ch = get_client()
    own, *held = await asyncio.gather(
        active_record(org, scope.store, SCHEMA_NAME, moved, ch=ch),
        *(active_record(org, other, SCHEMA_NAME, key, ch=ch) for other in others),
    )
    if own is None and all(h is None for h in held):
        return key, None
    return moved, own


async def revised_keys(org: str, keys: Collection[str], scope: Scope) -> set[str]:
    """The disambiguated forms of `keys` under which the store of `scope` holds a live
    decision while it holds none at the key itself: where a record of that decision
    revises it (`recorded_key`), so a writer that reads a decision before recording it
    (the extractor's placement and its reconcile of a stored row) reads it there. One
    keyed read of the store's newest active records at both forms of every key, whatever
    the request's label scope admits, as `recorded_key` reads them; none for no key or
    while a live server reads no scoped key. A caller whose scope has no other store
    (`other_stores`), as a decision of the whole collection has none, does not call it."""
    if not keys or not await decision_gates.scope_ready():
        return set()
    moved = {disambiguated(key, scope): key for key in keys}
    refs = [(scope.store, SCHEMA_NAME, k) for k in (*moved, *keys)]
    held = {str(r["memory_key"]) for r in await scoped_record_rows(org, refs, for_write=True)}
    return {m for m, key in moved.items() if m in held and key not in held}


__all__ = ["other_stores", "recorded_key", "revised_keys"]
