"""Decisions as link ends (docs/architecture/links.md, Decision lineage): what a links read
shows of each decision address its reader may read, at the seam where a links read
resolves the ends and owners no document head answers (`item_links_read.resolve`).

A decision is the extractor's mined decision at the address's key, in the namespace the
address names: it is read only in a namespace the reader reads, only by a request that
reads whole namespaces, since a mined decision is keyed with no user, and only while its
row is served (not deleted, tombstoned or marked wrong) and it holds an active record its
label scope admits. A version address also needs that version held, active or
superseded. A decision whose row is `high` is shown with no title, as the review queue
shows its outcome: its words are read only by id, audited. A per-item decision, whose rows
live in the mirror of a collection the reader reads, resolves only once the list of the
item it governs from admits the reader now (`decision_mirror.admitted_items`), and is shown
under the collection, at its address there, with `access: per_item`; its links are still
read at its stored address. It carries that item (`DecisionEnd.item`), which an answer
that serves or counts a link of it notes as a read of the item
(`item_links_read.ServedRow`): a links read resolves the owners of its rows before its
owner check drops some of them, and the ends of rows it keeps, which an answer need not
serve, so what its resolution notes stays out of the request
(`item_links_read._held_ends`). Any other decision of a mirror resolves
nothing: a link that names it is left out with no count. Each read is a decision
statement: what it answers decides which links are served. When the decisions cannot be
read, none resolves: a links read drops their links, still answers and names
`knowledge: decisions_unread` in `degraded`. It reads no decision at the end of a row its
owner check drops but a version of the decision that asserts the row, which that
decision's own check reads with it (`item_links_read._read_first`), so no other such note
or log line follows that row."""

from __future__ import annotations

import asyncio
import logging
from collections import defaultdict
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass, replace
from typing import Final

from server.core.ch import decision_reads
from server.identity.app.request_scope import request_narrowed
from server.knowledge.domain.addresses import (
    DecisionRef,
    decision_address,
    parse_decision_address,
)
from server.memory.app.decisions import parse_record_json
from server.memory.domain.lineage import EXTRACTOR_WRITER, is_served
from server.memory.domain.provenance import fenced_class
from server.memory.store import active_decision_records, decision_record_versions
from server.memory.store.reads import guidance_heads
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
    # Where a node shows a per-item decision, whose `namespace` is the mirror: its
    # collection, and its address there; '' for where it is stored.
    shown: str = ""
    shown_address: str = ""
    # `per_item` for a per-item decision; '' otherwise.
    access: str = ""
    # The address in the mirror of the item a per-item decision governs from, whose list
    # admitted the reader, which an answer that serves or counts a link of the decision
    # notes as an item read; '' otherwise.
    item: str = ""


def _title(record_json: str) -> str:
    return str(parse_record_json(record_json).get("outcome") or "")[:TITLE_CHARS]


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
        decision_record_versions(org, namespace, named),
    )
    shown = {
        ident[-1]: h
        for ident, h in heads.items()
        if is_served(h.get("tombstoned_at"), h.get("status"))
    }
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


async def _of_mirror(
    org: str, mirror: str, collection: str, refs: Mapping[str, DecisionRef]
) -> dict[str, DecisionEnd]:
    """The per-item decisions and versions `refs` name in `mirror`, the live mirror of
    `collection`, that the list of the item each governs from admits the reader to now,
    each shown under the collection at its address there, never the mirror's, with the
    item it governs from."""
    from server.memory.app import decision_mirror

    if await decision_mirror.item_mirror(org, collection) != mirror:
        return {}
    keys = sorted({r.memory_key for r in refs.values()})
    items = await decision_mirror.admitted_items(org, collection, mirror, keys)
    if not items:  # a refused decision's end reads nothing past its check
        return {}
    held = await _of_namespace(
        org, mirror, {a: r for a, r in refs.items() if r.memory_key in items}
    )
    out: dict[str, DecisionEnd] = {}
    for a, end in held.items():
        ref = refs[a]
        try:
            shown = decision_address(collection, ref.memory_key, ref.version)
        except ValueError:  # too long under the collection's name: shown nowhere
            continue
        out[a] = replace(
            end,
            shown=collection,
            shown_address=shown,
            access=decision_mirror.PER_ITEM,
            item=items[ref.memory_key],
        )
    return out


async def resolve(
    org: str,
    namespaces: Collection[str],
    addresses: Iterable[str],
    *,
    mirrors: Mapping[str, str] | None = None,
) -> dict[str, DecisionEnd | None]:
    """Each decision address of `addresses`, by address: what it names, or None when the
    reader sees nothing there or the decisions cannot be read. `namespaces` are those the
    reader reads whole, `mirrors` each mirror whose copies the reader is admitted to, to
    the collection it is the mirror of; a read per namespace or mirror named, gathered,
    and none without a decision address."""
    refs = {a: r for a in addresses if (r := parse_decision_address(a)) is not None}
    out: dict[str, DecisionEnd | None] = dict.fromkeys(refs)
    readable: dict[str, dict[str, DecisionRef]] = defaultdict(dict)
    per_item: dict[str, dict[str, DecisionRef]] = defaultdict(dict)
    homes = mirrors or {}
    for a, r in refs.items():
        if r.namespace in namespaces:
            readable[r.namespace][a] = r
        elif homes.get(r.namespace) in namespaces:
            per_item[r.namespace][a] = r
    if not (readable or per_item) or request_narrowed():
        return out
    try:
        with decision_reads():
            found = await asyncio.gather(
                *(_of_namespace(org, ns, of_ns) for ns, of_ns in sorted(readable.items())),
                *(_of_mirror(org, m, homes[m], of_m) for m, of_m in sorted(per_item.items())),
            )
    except Exception as e:  # noqa: BLE001 — a links read answers without the decisions it cannot read
        log.warning("decisions unread, their links dropped: %s", type(e).__name__)
        degradations.partial("knowledge", "decisions_unread", e)
        return out
    for of_ns in found:
        out.update(of_ns)
    return out


__all__ = ["TITLE_CHARS", "DecisionEnd", "resolve"]
