"""The wire shapes of reading an item's links: the `links` request field and the `graph`
an answer carries (docs/features/knowledge.md#reading-an-items-links), a search's
`expand` field and the `linked` items each hit then carries
(docs/features/knowledge.md#expanding-hits-with-links), and a search's link filters,
`linked_to` and `not_linked` (docs/features/knowledge.md#link-filters).

`LinksRequest` declares every field and bound a links read takes, so no build refuses a
value another build serves: a field this build does not serve yet is named in
`ignored_args`. A graph lists each logical link once as an edge and each linked item
once as a node; an optional node or edge field is left out of the answer when unset.
"""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Any, Final, Literal

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    PrivateAttr,
    SerializerFunctionWrapHandler,
    model_serializer,
    model_validator,
)

from server.core.content_tag import CONTENT
from server.core.input_bounds import ClosedModel
from server.core.read_envelope import NextCall
from server.identity.domain.relations import ADDRESS_CHARS
from server.knowledge.domain.addresses import ADDRESS_CHARS_MAX
from server.knowledge.domain.item_links import (
    CURSOR_CHARS_MAX,
    LINKS_DEPTH_WIRE_MAX,
    LINKS_LIMIT_WIRE_MAX,
    RelationName,
)
from server.operations.base import MCP_HIDDEN
from server.settings.catalog import LINKS_EXPAND_CEILING, RELATION_ATTRIBUTES_CEILING

# The one relations rule of a links read: 1 to `RELATIONS_MAX` names; unset follows every
# relation.
RELATIONS_MAX: Final = 16  # not a setting: the wire bound
RelationNames = Annotated[list[RelationName], Field(min_length=1, max_length=RELATIONS_MAX)]
EdgeBasis = Literal["declared", "stated", "inferred", "decided"]
NodeState = Literal["live", "revised", "gone", "unresolved"]
# A link attribute a filter matches: its name, as long as any name a link carries (a
# family's member, `field.<id>`, included), and its text, as long as the longest an
# attribute holds (an address's), or a list of texts, any one of which matches.
ATTRIBUTE_NAME_CHARS: Final = 256  # not a setting: the wire bound
ATTRIBUTE_VALUES_MAX: Final = 100  # not a setting: the wire bound
AttributeName = Annotated[str, Field(min_length=1, max_length=ATTRIBUTE_NAME_CHARS)]
AttributeText = Annotated[str, Field(min_length=1, max_length=ADDRESS_CHARS)]
AttributeMatch = (
    AttributeText
    | Annotated[list[AttributeText], Field(min_length=1, max_length=ATTRIBUTE_VALUES_MAX)]
)


class LinksRequest(ClosedModel):
    """Which of an item's links to read into the answer's `graph`."""

    # Relations to follow, by name, inverse name or upstream spelling; unset follows
    # every relation.
    relations: RelationNames | None = None
    # out: links from this item; in: links to it; both (default).
    direction: Literal["out", "in", "both"] = "both"
    # strong (default): strong links only; all adds leads, each marked.
    authority: Literal["strong", "all"] = Field(default="strong", json_schema_extra=MCP_HIDDEN)
    # Hops to walk from the item; a value past knowledge_links_traverse_max_hops is
    # walked at that depth and named in `applied`.
    depth: int = Field(default=1, ge=1, le=LINKS_DEPTH_WIRE_MAX)
    # Links per node at most; unset serves every link up to the node cap
    # (knowledge_links_traverse_max_nodes).
    limit: int | None = Field(default=None, ge=1, le=LINKS_LIMIT_WIRE_MAX)
    # The links as they stood at this time: asserted by then, not retracted by then, and
    # holding then.
    as_of: AwareDatetime | None = Field(default=None, json_schema_extra=MCP_HIDDEN)
    # Add links computed at read from this namespace's derived rules (`derived: true` on
    # each edge, with `via` and projected facet values). Off by default.
    derived: bool = Field(default=False, json_schema_extra=MCP_HIDDEN)
    # The cursor a cut's `next` carried; send the other fields as first sent.
    cursor: str | None = Field(default=None, min_length=1, max_length=CURSOR_CHARS_MAX)


class ExpandLinks(ClosedModel):
    """Which of each knowledge hit's links to serve under its `linked`."""

    # Relations to follow, by name, inverse name or upstream spelling, as each hit's
    # namespace registers them: a hit whose namespace lacks one carries none. Unset
    # follows every relation.
    relations: RelationNames | None = None
    # strong (default): strong links only; all adds leads, each marked.
    authority: Literal["strong", "all"] = Field(default="strong", json_schema_extra=MCP_HIDDEN)
    # Linked items per hit at most; unset or larger is served at
    # knowledge_links_expand_max, a larger value named in `applied`.
    limit: int | None = Field(default=None, ge=1, le=LINKS_EXPAND_CEILING)


class ExpandRequest(ClosedModel):
    """What to add to each knowledge hit after ranking, which no addition changes."""

    # Each knowledge hit's readable links, both directions, under `linked`.
    links: ExpandLinks | None = None


class LinkedTo(ClosedModel):
    """Keep only documents with a link to the item or board at `address`."""

    # The item's address, or a board's, as a search hit or a graph node names it.
    address: str = Field(min_length=1, max_length=ADDRESS_CHARS_MAX)
    # The namespace that holds the item (`@me`: your personal collection), as a search
    # hit or a graph node names it; unset is the namespace the search addresses.
    namespace: str | None = Field(default=None, min_length=1, max_length=256)
    # Relations to follow, by name, inverse name or upstream spelling; unset follows
    # every relation.
    relations: RelationNames | None = None
    # Read from the address's side. out: links from it; in: links to it; both (default).
    direction: Literal["out", "in", "both"] = "both"
    # strong (default): strong links only; all adds leads.
    authority: Literal["strong", "all"] = Field(default="strong", json_schema_extra=MCP_HIDDEN)
    # Only links whose attributes, as a links read serves them, hold each value named
    # exactly, or one value of a list; needs `relations`, one of which declares each name.
    # At most knowledge_relation_attributes_max names. Unset = any link.
    attributes: dict[AttributeName, AttributeMatch] | None = Field(
        default=None,
        min_length=1,
        max_length=RELATION_ATTRIBUTES_CEILING,
        fail_fast=True,
        # Left out of a dump when unset, so a cursor digests a filter that sends none as a
        # build without the field does.
        exclude_if=lambda value: value is None,
    )

    @model_validator(mode="after")
    def _attributes_of_relations(self) -> LinkedTo:
        if self.attributes is not None and self.relations is None:
            raise ValueError(
                "linked_to.attributes needs relations: name the relations whose attributes "
                "these are"
            )
        return self


class NotLinked(ClosedModel):
    """Keep only documents with no link of these relations."""

    # Relations, by name, inverse name or upstream spelling.
    relations: RelationNames
    # Read from the document's side. out: links from it; in: links to it; both.
    direction: Literal["out", "in", "both"]
    # strong (default): only a strong link counts; all counts leads too.
    authority: Literal["strong", "all"] = Field(default="strong", json_schema_extra=MCP_HIDDEN)


class _Sparse(BaseModel):
    """A graph part that leaves its unset optional fields out of the answer."""

    @model_serializer(mode="wrap")
    def _without_nulls(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        return {k: v for k, v in handler(self).items() if v is not None}


class Validity(_Sparse):
    """When a link holds; an unset end is open."""

    model_config = ConfigDict(populate_by_name=True, serialize_by_alias=True)

    # When it starts holding.
    from_: datetime | None = Field(default=None, alias="from")
    # When it stops holding.
    to: datetime | None = None


class EntityResolution(_Sparse):
    """How a link to an entity address resolves for the caller."""

    # The record addresses the link resolves to, at most 10.
    targets: list[str] = Field(default_factory=list, max_length=10)
    # strong: one record, or the records of one verified key, answers; lead: several
    # candidates, none chosen; unset when no record answers.
    strength: Literal["strong", "lead"] | None = None
    # exact (by key or alias), verified (by a verified key), tied, suggested (a name only,
    # with suggestions waiting for a namespace admin) or unresolved.
    outcome: Literal["exact", "verified", "suggested", "tied", "unresolved"]
    # The rule that chose the target: context:<attribute>, recency:<seconds> or
    # decision:<id>. For leads, the tie rules that removed a record from them,
    # comma-separated (context:<attribute>,recency:<seconds>); unset when none did.
    rule: str | None = None


class EntityLive(BaseModel):
    """How to read an entity record's current state: this operation of this live source,
    with these parameters, as `live.query` runs it. Only a fetch of the entity with
    `fresh` runs it; no other read that serves it does."""

    # The live source in the record's namespace: `live.query` names the operation as
    # <namespace>/<registration>/<operation>, with `entity_record.namespace`.
    registration: str
    # Its approved operation that reads one record.
    operation: str
    # The operation's parameters: the record's key under the parameter its kind binds.
    params: dict[str, str]


class GraphEdge(_Sparse):
    """One logical link, however many rows assert it."""

    model_config = ConfigDict(populate_by_name=True, serialize_by_alias=True)

    # The address of the node the link is from.
    from_: str = Field(alias="from")
    # The address of the node the link is to.
    to: str
    # The relation as the node it is listed under reads it: its inverse name for a link
    # to that node.
    relation: str
    # out: from the node it is listed under; in: to it.
    direction: Literal["out", "in"]
    # strong, or lead (a link worth following that no trusted rule stated).
    authority: Literal["strong", "lead"]
    # How it was stated: declared (a field), stated (in text), inferred or decided.
    basis: EdgeBasis
    # Who asserts it at the served authority: field:<name>, stated:text,
    # extractor:<source>/<id>@<version>, person:<principal>, ...
    asserters: list[str]
    # The link's typed attributes, as text.
    attributes: Annotated[dict[str, str], CONTENT] = Field(default_factory=dict)
    # When the link holds.
    validity: Validity = Field(default_factory=Validity)
    # Hops from the item read.
    hop: int = Field(ge=1)
    # For a link to an entity address: how it resolves for the caller; left out
    # otherwise.
    entity: EntityResolution | None = None
    # True: computed at read from a derived rule, never stored; left out otherwise.
    derived: bool | None = None
    # A derived link: the addresses of the items its path passes through, in order.
    via: list[str] | None = None
    # A derived link: the rule's facet field and the linked item's values of it.
    projected: Annotated[dict[str, list[str]], CONTENT] | None = None
    # Where the item `projected` was read from is stored: its field-class masking reads
    # that item's values, not those of the item the link is from (`field_masking`).
    _projected_from: tuple[str, str] | None = PrivateAttr(default=None)
    # Where the items whose values mask the link's attributes are stored: its two ends,
    # every other item the link found at the address of either end, and every item that
    # asserts it, one of which stored them (`field_masking`). Empty for a derived link,
    # which carries no attribute.
    _masked_under: tuple[tuple[str, str], ...] = PrivateAttr(default=())


class DerivedWarning(BaseModel):
    """Why a derived rule answered fewer links than it could."""

    # The derived rule.
    rule: str
    # relation_retired (a relation of its path is not accepted), nodes (the node cap),
    # seeds (too many items at one step), hub (an item past the hub degree was not
    # walked through), rules_capped (more rules than one read evaluates),
    # rule_unreadable (stored in a form this server cannot read) or rule_too_long (its
    # path is longer than knowledge_derived_rule_max_path).
    reason: Literal[
        "relation_retired",
        "nodes",
        "seeds",
        "hub",
        "rules_capped",
        "rule_unreadable",
        "rule_too_long",
    ]
    # relation_retired: the relation that is not accepted; '' otherwise.
    relation: str = ""


class NodeCut(_Sparse):
    """A node whose links were not all served, and the call that serves the rest."""

    # limit: past the request's `limit`, or past the links an item read serves sorted;
    # hub: more links than a walk expands (knowledge_links_hub_degree), so not walked
    # through. reply_budget: a search hit's linked items, which a reply budget left out
    # before any hit.
    reason: Literal["limit", "hub", "reply_budget"]
    # Links not yet served; left out when the read stopped before counting them all.
    remaining: int | None = Field(default=None, ge=0)
    # The call that serves the rest.
    next: NextCall


class GraphCut(BaseModel):
    """A graph cut short, and the call that serves the rest."""

    # nodes: past the node cap (knowledge_links_traverse_max_nodes); reply_budget or
    # transport_ceiling: past what the reply budget leaves beside the rest of the answer,
    # as a text cut names it.
    reason: Literal["nodes", "reply_budget", "transport_ceiling"]
    # The call that serves the rest.
    next: NextCall


class GraphNode(_Sparse):
    """One linked item, listed once however many links reach it."""

    # Its address: knowledge.get with `namespace` and this `source_uri` reads it (except
    # kind `record`: memory.record.query reads an agent's finding; and kind `decision`:
    # the decision reads serve a mined decision, titled with its outcome).
    address: str
    # Its title; '' for an entity.
    title: Annotated[str, CONTENT] = ""
    # The kind of source that wrote it, `document` for an item no source wrote, `record`
    # for an agent's finding (a typed record), `decision` for a mined decision or one of
    # its versions, or an entity's kind.
    kind: str
    # The namespace to read it in; '' for an entity.
    namespace: str = ""
    # Where its text came from, as a document read names it (`asserted`, `derived`,
    # `external`, `imported`); left out for an entity and an item that names none, which
    # take the answer's.
    source_class: str | None = None
    # live (an entity: one record, or one verified key's records, answers it); revised
    # (changed since the link named a revision); gone (deleted); or unresolved (an entity
    # no record answers strongly).
    state: NodeState
    # Hops from the item read: 0 for the item itself.
    hop: int = Field(ge=0)
    # The address a link named, when the item has moved from it since.
    moved_from: str | None = None
    # Whether the node has more links than a walk expands.
    hub: bool | None = None
    # The node's links counted, every one the reader may read; left out of a page that
    # continues past the node's first 20,001 links, which counts from its position.
    degree: int | None = Field(default=None, ge=0)
    # True: the node has at least `degree` links; the count stops at that bound.
    degree_bounded: bool | None = None
    # True: not every link of the node was served.
    truncated: bool | None = None
    # Why its links were cut, and the call that serves the rest.
    cut: NodeCut | None = None
    # A live entity that resolves to one record whose kind binds a live operation: the
    # call that reads its current state, never run by the read; left out otherwise. The
    # node names no namespace: `live.query` needs the record's, which `knowledge.get` of
    # the node's address answers in `entity_record.namespace`.
    live: EntityLive | None = None
    # `per_item` on a decision mined from a per-item source: only the people the list of
    # the item it governs from admits read it, and `namespace` names its collection. Left
    # out on every other node.
    access: str | None = None
    # Where the item is stored, a mirror's name and a copy's suffix kept: its field-class
    # masking reads the values stored there (`field_masking`). None for an entity.
    _stored_at: tuple[str, str] | None = PrivateAttr(default=None)


class Graph(_Sparse):
    """An item's links: the item and each item linked to it, and each link once."""

    # The item read first (hop 0), then each linked item.
    nodes: list[GraphNode]
    # Each logical link once.
    edges: list[GraphEdge]
    # True: a node or the graph was cut.
    truncated: bool = False
    # Where the graph was cut, and the call that serves the rest.
    cut: GraphCut | None = None
    # With `links.derived`: why a derived rule answered fewer links, [] when none did;
    # left out otherwise.
    derived_warnings: list[DerivedWarning] | None = None


class LinkedItem(BaseModel):
    """One link of a search hit and the item at its other end.

    Both are built as `knowledge.get` with `links` serves them for the hit's document."""

    # The link, listed under the hit's document.
    edge: GraphEdge
    # The item at its other end.
    node: GraphNode
