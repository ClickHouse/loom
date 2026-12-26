"""Decisions as link ends (docs/architecture/links.md, Decision lineage): what a links read
shows of each decision address its reader may read, at the seam where a links read
resolves the ends and owners no document head answers (`item_links_read.resolve`).

A decision is the extractor's mined decision at the address's key, in the namespace the
address names: it is read only in a namespace the reader reads, only by a request that
reads whole namespaces, since a mined decision is keyed with no user, and only while its
row is served (not deleted, tombstoned or marked wrong) and it holds an active record its
label scope admits. A version address also needs that version held, active or
superseded. A decision whose row is `high` is shown with no title, as the review queue
shows its outcome: its words are read only by id, audited. A decision whose rows live in
a mirror resolves nothing, since its namespace is never the address's: a link that names
it is left out with no count. Each read is a decision statement: what it answers decides
which links are served. When the decisions cannot be read, none resolves: a links read
drops their links, still answers and names `knowledge: decisions_unread` in
`degraded`."""

from __future__ import annotations

import asyncio
import logging
from collections import defaultdict
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass
from typing import Any, Final

from server.core.ch import decision_reads
from server.identity.app.request_scope import request_narrowed
from server.knowledge.domain.addresses import DecisionRef, parse_decision_address
from server.memory.app.decisions import parse_record_json
from server.memory.domain.lineage import DECIDABLE_STATUSES, EXTRACTOR_WRITER
from server.memory.domain.provenance import fenced_class
from server.memory.store import active_decision_records, decision_record_versions
from server.memory.store.reads import guidance_heads
from server.memory.store.records import DecisionRecord
from server.observability import degradations

log = logging.getLogger(__name__)

# not a setting: a decision node's title, its outcome cut to this many characters
TITLE_CHARS: Final = 120


@dataclass(frozen=True, slots=True)
class DecisionEnd:
    """A decision or version as a links read shows it: the namespace that stores and
    shows it, its title, the outcome of the version it names (the current one for the
    decision; '' for a `high` decision), and the class of that text as its record stores
    it (`fenced_class`: `imported` for a record that stores none)."""

    namespace: str
    title: str
    source_class: str


def _title(record_json: str) -> str:
    return str(parse_record_json(record_json).get("outcome") or "")[:TITLE_CHARS]


def _served(head: Mapping[str, Any]) -> bool:
    """The extractor's row of the decision is served: not tombstoned, and in a status a
    reader is served (not deleted or marked wrong)."""
    return head.get("tombstoned_at") is None and head.get("status") in DECIDABLE_STATUSES


async def _versions(org: str, namespace: str, named: list[tuple[str, str]]) -> list[DecisionRecord]:
    return await decision_record_versions(org, namespace, named) if named else []


async def _of_namespace(
    org: str, namespace: str, refs: Mapping[str, DecisionRef]
) -> dict[str, DecisionEnd]:
    """The decisions and versions `refs` (address -> its parts) name in `namespace` that
    stand: a keyed record read, a keyed read of the extractor's rows, and a version read
    when a version is named, gathered."""
    keys = sorted({r.memory_key for r in refs.values()})
    named = sorted({(r.memory_key, r.version) for r in refs.values() if r.version})
    records, heads, held = await asyncio.gather(
        active_decision_records(org, namespace, keys),
        guidance_heads([(org, namespace, *EXTRACTOR_WRITER, k) for k in keys]),
        _versions(org, namespace, named),
    )
    shown = {ident[-1]: h for ident, h in heads.items() if _served(h)}
    current = {
        r.memory_key: r for r in records if r.identity == EXTRACTOR_WRITER and r.memory_key in shown
    }
    versions = {(v.memory_key, v.record_id): v for v in held if v.identity == EXTRACTOR_WRITER}
    out: dict[str, DecisionEnd] = {}
    for address, ref in refs.items():
        if (head := current.get(ref.memory_key)) is None:
            continue
        record = versions.get((ref.memory_key, ref.version)) if ref.version else head
        if record is not None:
            high = shown[ref.memory_key].get("sensitivity") == "high"
            title = "" if high else _title(record.record_json)
            out[address] = DecisionEnd(namespace, title, fenced_class(record.source_class))
    return out


async def resolve(
    org: str, namespaces: Collection[str], addresses: Iterable[str]
) -> dict[str, DecisionEnd | None]:
    """Each decision address of `addresses`, by address: what it names, or None when the
    reader sees nothing there or the decisions cannot be read. `namespaces` are those the
    reader reads whole; a read per namespace named, gathered, and none without a decision
    address."""
    refs = {a: r for a in addresses if (r := parse_decision_address(a)) is not None}
    out: dict[str, DecisionEnd | None] = dict.fromkeys(refs)
    readable: dict[str, dict[str, DecisionRef]] = defaultdict(dict)
    for a, r in refs.items():
        if r.namespace in namespaces:
            readable[r.namespace][a] = r
    if not readable or request_narrowed():
        return out
    try:
        with decision_reads():
            found = await asyncio.gather(
                *(_of_namespace(org, ns, of_ns) for ns, of_ns in sorted(readable.items()))
            )
    except Exception as e:  # noqa: BLE001 — a links read answers without the decisions it cannot read
        log.warning("decisions unread, their links dropped: %s", type(e).__name__)
        degradations.partial("knowledge", "decisions_unread", e)
        return out
    for of_ns in found:
        out.update(of_ns)
    return out


__all__ = ["TITLE_CHARS", "DecisionEnd", "resolve"]
