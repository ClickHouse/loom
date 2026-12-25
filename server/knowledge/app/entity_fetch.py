"""`knowledge.get` of an entity address, `entity:<kind>/<key>`: the entity record the
reader may read there, its identity alone, the items that mention it in `graph`, and its
kind's live binding as the call that reads its current state, which only a read with
`fresh` runs (docs/features/knowledge.md#reading-an-entity).

The record is the one `entity_read.served_records` serves: the one last changed among
the namespaces of its kind the reader may read. Its namespace, when the call names
another, passes the gate of a namespace a reference names before it is served
(`fetch_items.NamespaceGate`), which leaves a restricted namespace's audit row and judges
the call by that namespace's rules, and it is noted as a namespace the reply serves
from. A call of several items reads and judges the records of all its entity items
before it reads any item (`gated_records`). An address no such record answers, one of a
kind no namespace registers and a key no entity address can hold (a contact, for which
nothing is read) all answer as a missing document does, so no answer tells an unreadable
record from none, and run no live call. The read stores nothing of the record: no row,
cache entry or read receipt, since the record is no document; only a restricted
namespace's gate leaves its audit row. With `fresh`, the live call is run once
(`entity_fresh`), and its leg's audit row is the one record of it.
"""

from __future__ import annotations

import bisect
from collections.abc import Iterable, Sequence
from itertools import batched
from typing import Final

from server.auth.context import current_auth
from server.core import request_work
from server.core.errors import ValidationError
from server.knowledge.api.models_knowledge import EntityOut, KnowledgeGetInput, KnowledgeGetOutput
from server.knowledge.api.models_links import LinksRequest
from server.knowledge.app import (
    document_reads,
    entity_fresh,
    fetch_items,
    field_masking,
    fresh_reads,
    item_labels,
    item_links_read,
)
from server.knowledge.app.item_links_read import LinkWalk
from server.live.app import broker
from server.memory.app import entity_read
from server.memory.app.entity_read import RecordView, Served
from server.memory.domain.entity_kinds import parse_address
from server.observability import metrics
from server.observability.budget_shape import note_costlier_budget_shape

# The fields of a read of a document's text, its past, its drafts, its turns or its
# hidden text: an entity record has none of them.
ENTITY_REFUSED: Final = (
    "lines",
    "chars",
    "revision",
    "known_as_of",
    "include_superseded",
    "include_turns",
    "turns_cursor",
    "draft",
    "draft_id",
    "include_hidden",
    "explain",
)
# Those an item of a call of several names itself; the call's own are meant for its
# documents.
ITEM_REFUSED: Final = ("lines", "chars")


def refuse_document_fields(input: KnowledgeGetInput, names: Sequence[str] = ENTITY_REFUSED) -> None:
    """ValidationError 422 `entity_option` naming each field of `names` that `input`, a
    read of an entity address, sends."""
    if sent := [name for name in names if getattr(input, name) not in (None, False)]:
        raise ValidationError(
            f"an entity address has no text or revisions; send {', '.join(sent)} on a "
            "document address",
            reason="entity_option",
            fields=sent,
        )


async def fetch_entity(
    input: KnowledgeGetInput, keep: frozenset[str] | None, *, item: bool = False
) -> KnowledgeGetOutput:
    """The answer of a read of the entity address `input.source_uri`, projected to
    `keep`: the record in `entity`, labelled by its namespace, with `fresh` what its live
    call reads now (`_fresh`), and with `graph` the links `input.links` names, else the
    items that mention the record (`_mentions`), in what the reply budget leaves beside
    the rest. A field of a document's read is refused before anything is read (422
    `entity_option`). An `item` of a call of several answers its record alone: the call
    refused the item's own fields before reading any, its other fields are meant for its
    documents, and its one graph holds the links."""
    if not item:
        refuse_document_fields(input)
    view = await _record(input)
    if view is None:
        metrics.record_entity_fetch("missing")
        out = document_reads.missing_answer(input.source_uri)
        out._projection = keep
        return out
    request_work.note_served(view.namespace)
    out = KnowledgeGetOutput(
        found=True, source_uri=view.address, namespace=view.namespace, entity=_entity_out(view)
    )
    await item_labels.label_answer(input.org, out, view.namespace)
    out._projection = keep  # before the fresh rows and the graph are measured
    walk = None if item else await _mentions(input, view, out)
    if input.fresh:
        await _fresh(input, view, out, walk)
    if walk is not None:
        await _graph(input, out, walk)
    metrics.record_entity_fetch("found")
    return out


async def gated_records(
    org: str, addresses: Iterable[str], gate: fetch_items.NamespaceGate
) -> dict[str, Served]:
    """Each entity address among `addresses`, as sent -> the record a read of it serves
    the reader (`entity_read.served_records`, MAX_ADDRESSES at a time), where `gate` lets
    the call serve from the record's namespace. An address no readable record answers,
    one whose record's namespace `gate` refuses and one no entity address can hold (a
    contact, for which nothing is read) are absent, as a missing document is."""
    named = dict.fromkeys(a for a in addresses if parse_address(a) is not None)
    served: dict[str, Served] = {}
    for part in batched(named, entity_read.MAX_ADDRESSES):
        served |= await entity_read.served_records(org, part)
    allowed = await gate.among({s.record.namespace for s in served.values()})
    return {a: s for a, s in served.items() if s.record.namespace in allowed}


async def _record(input: KnowledgeGetInput) -> RecordView | None:
    """The record a read of the address serves the reader, where the call may serve from
    its namespace (`gated_records`): for an item of a call of several, among the records
    the call found and judged before it read any item; else found and judged for this
    read alone."""
    records = input._entity_records
    if records is None:
        gate = fetch_items.NamespaceGate(input.org, input.namespace)
        records = await gated_records(input.org, [input.source_uri], gate)
    served = records.get(input.source_uri)
    return None if served is None else await entity_read.describe_served(input.org, served)


async def _fresh(
    input: KnowledgeGetInput, view: RecordView, out: KnowledgeGetOutput, walk: LinkWalk | None
) -> None:
    """`out.fresh`: the rows the live call of the record's kind reads now
    (`entity_fresh`), for the request's live reach and until the fetch's fresh deadline,
    the leading ones that fit the reply budget beside the rest of `out` and the least
    graph `walk` serves (`_fits`), `rows_cut` set when any is left out; or why it read
    none, in `fresh_unavailable`. Rows make the answer's `source_class` `external`: its
    label says so, and over MCP they are fenced."""
    reach = broker.request_reach(current_auth())
    got = await entity_fresh.run_entity_fresh(
        input.org, view, reach, deadline=fresh_reads.fresh_deadline()
    )
    out._fresh_leg = got.leg
    metrics.record_fetch_fresh(outcome=got.outcome)
    read = got.fresh
    if read is None or read.rows is None:
        out.fresh_unavailable = got.unavailable
        return
    out.source_class = "external"
    rows = read.rows

    def fits(n: int) -> bool:
        out.fresh = read.model_copy(
            update={"rows": rows[:n], "rows_cut": read.rows_cut or n < len(rows)}
        )
        return _fits(input, out, walk)

    if not fits(len(rows)):
        over = bisect.bisect_left(range(len(rows)), True, key=lambda n: not fits(n))
        fits(max(over - 1, 0))


def _fits(input: KnowledgeGetInput, out: KnowledgeGetOutput, walk: LinkWalk | None) -> bool:
    """Whether `out` fits the reply budget beside the least graph `walk` serves, as
    `item_links_read.answer_graph` would cut it, or alone with no walk. True with no
    budget."""
    if walk is None:
        left = document_reads.room_left(out)
        return left is None or left >= 0
    room = document_reads.graph_room(out, input)
    least = min(int(item_links_read.graph_only(input.fields)), len(walk.served))
    return room is None or room.fits(walk.graph(least, room.reason))


def _entity_out(view: RecordView) -> EntityOut:
    return EntityOut(
        address=view.address,
        kind=view.kind,
        key=view.key,
        namespace=view.namespace,
        names=list(view.names),
        attributes=dict(view.attributes),
        state=view.state,
        retired_at=view.retired_at,
        first_seen=view.first_seen,
        last_seen=view.last_seen,
        origin=view.origin,
        joined=list(view.joined),
        live=item_links_read.entity_live(view.live),
    )


async def _mentions(
    input: KnowledgeGetInput, view: RecordView, out: KnowledgeGetOutput
) -> LinkWalk:
    """The walk of the links `input.links` asks for, else of the items that mention the
    record, strong and lead alike, since every stored mention under the seed relation is
    a lead: from the record as from an item read (`item_links_read.read_links`), the
    record's node carrying its live call, and noted on `out` before anything is measured
    beside it. Priced as a read of one document with links."""
    links = input.links or LinksRequest(relations=["mentions"], direction="in", authority="all")
    read = input.model_copy(update={"links": links})
    seed = item_links_read.entity_seed(view.address, view.namespace, input.namespace)
    walk = await item_links_read.read_links(read, seed, call=fetch_items.carried_arguments(input))
    note_costlier_budget_shape("knowledge.get", item_links_read.budget_shape(walk))
    for node in walk.seeds:
        node.live = item_links_read.entity_live(view.live)
    item_links_read.note_walk(out, walk, read)
    return walk


async def _graph(input: KnowledgeGetInput, out: KnowledgeGetOutput, walk: LinkWalk) -> None:
    """`out.graph`: `walk` fitted to what the reply budget leaves beside the rest of the
    answer, and masked by each node's own item."""
    room = document_reads.graph_room(out, input)
    only = item_links_read.graph_only(input.fields)
    out.graph = item_links_read.answer_graph(walk, room, graph_only=only)
    await field_masking.mask_graph(input.org, out)
