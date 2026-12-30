"""A new decision's key, apart from the decision another scope of its collection keeps at
the same key (docs/architecture/decision-lineage.md, Per-item decisions)."""

import asyncio
from collections.abc import Collection

from server.core.ch import get_client
from server.knowledge.app import mirrors
from server.memory.app import decision_gates
from server.memory.domain.decision_schema import SCHEMA_NAME
from server.memory.domain.decision_scope import Scope, disambiguated
from server.memory.store import ActiveRecord, active_record
from server.memory.store.records import scoped_record_rows


async def may_be_disambiguated(org: str, scope: Scope) -> bool:
    """Whether a decision of `scope` may stand at its disambiguated key (`disambiguated`),
    which `recorded_key` and `revised_keys` then read in the scope's own store: a per-item
    one recorded while the collection held its key, and one of the whole collection that
    an earlier build recorded there while a mirror the collection has had, written
    `deleted` or not, held its key (rolling-upgrade rule 1124). No, with no read, while a
    live server reads no scoped key; one read of the registry of the collection's mirrors
    for a decision of the whole collection, which reads none of a mirror's decisions, so a
    writer the mirror's lists refuse learns nothing of them from the key it is answered."""
    if not await decision_gates.scope_ready():
        return False
    return scope.per_item or bool(await mirrors.every_mirror(org, scope.namespace))


async def recorded_key(org: str, key: str, scope: Scope) -> tuple[str, ActiveRecord | None]:
    """Where a decision of `scope` whose store holds no live record at `key` is recorded,
    and the live record there (None for a new decision): `disambiguated(key, scope)` when
    the store holds a live decision under it, or, for a per-item decision, when the
    collection holds a live decision at `key`; else `key`. A per-item decision a widening
    moved into the collection keeps its key, so a new one of the same list origin, category
    and scenario would otherwise share it, and (collection, key) would name two rows; a
    decision of the whole collection an earlier build recorded at its disambiguated key is
    revised there, never doubled at `key`. One gathered round of keyed head reads, the
    disambiguated key in the store and, for a per-item decision, `key` in the collection;
    none while no decision of `scope` may stand at its disambiguated key
    (`may_be_disambiguated`)."""
    if not await may_be_disambiguated(org, scope):
        return key, None
    moved = disambiguated(key, scope)
    others = [scope.namespace] if scope.per_item else []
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
    while a live server reads no scoped key. A caller first asks whether a decision of
    `scope` may stand at a disambiguated key (`may_be_disambiguated`)."""
    if not keys or not await decision_gates.scope_ready():
        return set()
    moved = {disambiguated(key, scope): key for key in keys}
    refs = [(scope.store, SCHEMA_NAME, k) for k in (*moved, *keys)]
    held = {str(r["memory_key"]) for r in await scoped_record_rows(org, refs, for_write=True)}
    return {m for m, key in moved.items() if m in held and key not in held}


__all__ = ["may_be_disambiguated", "recorded_key", "revised_keys"]
