"""`knowledge.get` of an entity address, `entity:<kind>/<key>`: the entity record the
reader may read there, its identity alone, the items that mention it in `graph`, and its
kind's live binding as the call that reads its current state, which the read never runs
(docs/features/knowledge.md#reading-an-entity).

The record is the one `entity_read.describe` serves: the one last changed among the
namespaces of its kind the reader may read. Its namespace, when the call names another,
passes the gate of a namespace a reference names before it is served
(`fetch_items.Admitted`), which leaves a restricted namespace's audit row and judges the
call by that namespace's rules, and it is noted as a namespace the reply serves from. An
address no such record answers, one of a kind no namespace registers and a key no entity
address can hold (a contact, for which nothing is read) all answer as a missing document
does, so no answer tells an unreadable record from none. The read writes nothing: no read
receipt, since the record is no document, and no row.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Final

from server.core import request_work
from server.core.errors import ValidationError
from server.knowledge.api.models_knowledge import EntityOut, KnowledgeGetInput, KnowledgeGetOutput
from server.knowledge.api.models_links import LinksRequest
from server.knowledge.app import (
    document_reads,
    fetch_items,
    field_masking,
    item_labels,
    item_links_read,
)
from server.knowledge.domain.addresses import EntityRef, entity_address
from server.memory.app import entity_read
from server.memory.app.entity_read import RecordView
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
    input: KnowledgeGetInput, ref: EntityRef, keep: frozenset[str] | None, *, item: bool = False
) -> KnowledgeGetOutput:
    """The answer of a read of the entity address `ref` parses `input.source_uri` to,
    projected to `keep`: the record in `entity`, labelled by its namespace, and with
    `graph` the links `input.links` names, else the items that mention the record
    (`_mentions`). A field of a document's read is refused before anything is read (422
    `entity_option`). An `item` of a call of several answers its record alone: the call
    refused the item's own fields before reading any, its other fields are meant for its
    documents, and its one graph holds the links. With `fresh`, `fresh_unavailable` is
    `unavailable`: no read runs the live call."""
    if not item:
        refuse_document_fields(input)
    view = await _record(input, ref)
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
    if input.fresh:
        out.fresh_unavailable = "unavailable"
        metrics.record_fetch_fresh(outcome="unavailable")
    out._projection = keep  # before the graph is measured
    if not item:
        await _mentions(input, view, out)
    metrics.record_entity_fetch("found")
    return out


async def _record(input: KnowledgeGetInput, ref: EntityRef) -> RecordView | None:
    """The record a read of the address serves the reader, where the call may serve from
    its namespace (`fetch_items.Admitted`); None for a key no entity address holds, which
    no record is stored under, so nothing is read for it."""
    try:
        address = entity_address(ref.kind, ref.key)
    except ValueError:
        return None
    view = await entity_read.describe(input.org, address)
    if view is None:
        return None
    admitted = input._admitted or fetch_items.Admitted(input.org, input.namespace)
    return view if view.namespace in await admitted.among([view.namespace]) else None


def _entity_out(view: RecordView) -> EntityOut:
    return EntityOut(
        address=view.address,
        kind=view.kind,
        key=view.key,
        namespace=view.namespace,
        names=list(view.names),
        attributes=dict(view.attributes),
        state="retired" if view.state == "retired" else "live",
        retired_at=view.retired_at,
        first_seen=view.first_seen,
        last_seen=view.last_seen,
        origin=view.origin,
        joined=list(view.joined),
        live=item_links_read.entity_live(view.live),
    )


async def _mentions(input: KnowledgeGetInput, view: RecordView, out: KnowledgeGetOutput) -> None:
    """`out.graph`: the links `input.links` asks for, else the items that mention the
    record, strong and lead alike, since every stored mention under the seed relation is
    a lead. Walked from the record as from an item read (`item_links_read.read_links`),
    the record's node carrying its live call, fitted to what the reply budget leaves
    beside the rest of the answer and masked by each node's own item. Priced as a read of
    one document with links."""
    links = input.links or LinksRequest(relations=["mentions"], direction="in", authority="all")
    read = input.model_copy(update={"links": links})
    seed = item_links_read.entity_seed(view.address, view.namespace, input.namespace)
    walk = await item_links_read.read_links(read, seed, call=fetch_items.carried_arguments(input))
    note_costlier_budget_shape("knowledge.get", item_links_read.budget_shape(walk))
    assert out.entity is not None
    for node in walk.seeds:
        node.live = out.entity.live
    item_links_read.note_walk(out, walk, read)
    room = document_reads.graph_room(out, input)
    only = item_links_read.graph_only(input.fields)
    out.graph = item_links_read.answer_graph(walk, room, graph_only=only)
    await field_masking.mask_graph(input.org, out)
