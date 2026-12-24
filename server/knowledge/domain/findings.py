"""An agent's finding written as a typed record and read as a link
(docs/features/memory/writing.md#findings-as-links).

A record schema may declare `link`: each active record of it reads as one lead link from
the item its address field names to the record itself, `record:<namespace>/<schema>/<key>`.
This module holds what that needs without I/O: the declaration's checks and its stored
form, the record's address, the title its node shows and the endpoint tokens a relation
check reads.

Pure: no I/O.
"""

from __future__ import annotations

import json
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final, NamedTuple
from urllib.parse import quote, unquote

from server.identity.domain import relations
from server.identity.domain.relations import RelationIndex
from server.knowledge.domain.addresses import parse_entity
from server.knowledge.domain.item_links import (
    INVALIDS,
    REFUSALS,
    LinkAssertion,
    LiveRow,
    WriteCounts,
)

# The migration that adds `memory_schemas.link_json`
# (schemas/migrations/389_memory_schema_link.sql): a link is declared once every live
# replica stores it.
FINDINGS_MIGRATION: Final = 389
RECORD_SCHEME: Final = "record:"
# A finding's endpoint token, as a relation's endpoint types name a record.
RECORD_END: Final = "item:record"
# not a setting: the bound of a link node's title
TITLE_CHARS: Final = 200
_PROBE: Final = ("probe:a", "probe:b")

# How a link refusal ends, after the relation it names.
RELATION_SENTENCES: Final[Mapping[str, str]] = {
    "relation_unknown": "this namespace has not registered it",
    "relation_retired": "this namespace retired it",
    "endpoint_type": "it does not link an item to a record",
    "derived_relation": "it is derived; a finding asserts a relation, it does not derive one",
    "self_link": "it would link the record to itself",
    "attribute_missing": "it requires an attribute, which a finding does not carry",
}


class FieldSpec(NamedTuple):
    """A schema field as a link declaration checks it."""

    name: str
    type: str
    identity: bool
    required: bool


@dataclass(frozen=True, slots=True)
class SchemaLink:
    """A record schema's declared link: the relation under its folded spelling, the
    string identity field that holds the item's address, and the string field whose
    value titles the record's node ('' titles it `<schema>/<key>`)."""

    relation: str
    address_field: str
    title_field: str = ""

    def json(self) -> str:
        """The stored form, `memory_schemas.link_json`."""
        return json.dumps(
            {
                "address_field": self.address_field,
                "relation": self.relation,
                "title_field": self.title_field,
            },
            sort_keys=True,
            separators=(",", ":"),
        )


class LinkRefusal(NamedTuple):
    """Why a link cannot be declared: the reason, the request field and the text."""

    reason: str
    field: str
    message: str


class FindingRef(NamedTuple):
    """The record a finding address names."""

    namespace: str
    schema: str
    memory_key: str

    @property
    def key(self) -> tuple[str, str, str]:
        """The record's key as a head read takes it: (namespace, schema, memory_key)."""
        return (self.namespace, self.schema, self.memory_key)


def relation_sentence(reason: str) -> str:
    """The end of a refusal of a link's relation for `reason`."""
    return RELATION_SENTENCES.get(reason, "it cannot link an item to a record")


def link_relation(
    ix: RelationIndex, relation: str, item: str, record: str
) -> relations.Normalised | relations.Refusal:
    """The link from `item` to the finding `record` under `relation`, as the link store
    keeps it, or why the namespace refuses it: a refusal of `normalise`, or
    `attribute_missing` for a relation that requires an attribute, which a finding never
    carries."""
    n = relations.normalise(ix, relation, endpoint_token(item), RECORD_END, item, record)
    if isinstance(n, relations.Refusal):
        return n
    attributes = relations.check_attributes(n.definition, {})
    return attributes if isinstance(attributes, relations.Refusal) else n


def dropped(counts: WriteCounts) -> str | None:
    """Why a write of one link stored nothing of it: the registry's refusal, an invalid
    part or the item's cap (`capped`); None when it is stored, or was already."""
    reason = next((r for r in counts.reasons if r in REFUSALS or r in INVALIDS), None)
    return reason or ("capped" if counts.capped else None)


def parse_link(
    relation: str,
    address_field: str,
    title_field: str | None,
    fields: Sequence[FieldSpec],
    ix: RelationIndex,
    *,
    schema_name: str,
    kind_schemas: Collection[str],
) -> SchemaLink | LinkRefusal:
    """The link a schema of `fields` declares, or its first refusal: the address field
    (a string identity field, so each finding names one item and has a key), the schema
    (never a built-in record kind's), the title field (another string field), then the
    relation (an accepted, stored relation from an item to a record that requires no
    attribute, `link_relation`). With no title field sent, the first required string field
    that is no identity field titles the node."""
    by_name = {f.name: f for f in fields}
    address = by_name.get(address_field)
    if address is None:
        return LinkRefusal(
            "invalid_link",
            "link.address_field",
            f"Not registered: link.address_field names no field of this schema: {address_field}.",
        )
    if address.type != "string" or not address.identity:
        return LinkRefusal(
            "invalid_link",
            "link.address_field",
            "Not registered: link.address_field must be a string identity field, so each "
            f"finding names one item and has one key: {address_field}.",
        )
    if schema_name in kind_schemas:
        return LinkRefusal(
            "invalid_link",
            "link",
            f"Not registered: {schema_name} is a built-in record kind whose records are each "
            "writer's own; declare link on a schema of your own.",
        )
    if title_field is not None:
        titled = by_name.get(title_field)
        if titled is None or titled.type != "string" or title_field == address_field:
            return LinkRefusal(
                "invalid_link",
                "link.title_field",
                "Not registered: link.title_field must name another string field of this "
                f"schema: {title_field}.",
            )
    n = link_relation(ix, relation, *_PROBE)
    if isinstance(n, relations.Refusal):
        return LinkRefusal(
            n.reason,
            "link.relation",
            f"Not registered: link.relation {relation}: {relation_sentence(n.reason)}.",
        )
    if title_field is None:
        title_field = next(
            (f.name for f in fields if f.type == "string" and f.required and not f.identity), ""
        )
    return SchemaLink(relations.fold(relation), address_field, title_field)


def loads_link(raw: str) -> SchemaLink | None:
    """The link `link_json` holds; None for '' and for anything this build cannot read,
    which asserts nothing. Never raises."""
    if not raw:
        return None
    try:
        value = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(value, dict):
        return None
    relation, address_field = value.get("relation"), value.get("address_field")
    title_field = value.get("title_field", "")
    if not (isinstance(relation, str) and relation and isinstance(address_field, str)):
        return None
    if not address_field or not isinstance(title_field, str):
        return None
    return SchemaLink(relation, address_field, title_field)


def finding_title(
    record: Mapping[str, Any], link: SchemaLink | None, schema: str, memory_key: str
) -> str:
    """The title of a finding's node: its title field's text, each run of whitespace one
    space, else `<schema>/<key>`; at most TITLE_CHARS characters."""
    value = record.get(link.title_field) if link is not None and link.title_field else None
    text = " ".join(value.split()) if isinstance(value, str) else ""
    return (text or f"{schema}/{memory_key}")[:TITLE_CHARS]


def finding_address(namespace: str, schema: str, memory_key: str) -> str:
    """`record:<namespace>/<schema>/<key>`, each part percent-encoded, so an address has
    one spelling whatever its key holds."""
    return RECORD_SCHEME + "/".join(quote(p, safe="") for p in (namespace, schema, memory_key))


def parse_finding_address(address: str) -> FindingRef | None:
    """The record a finding address names; None for any other address and for a spelling
    `finding_address` would not write (an empty part, a lower-case escape)."""
    if not address.startswith(RECORD_SCHEME):
        return None
    parts = address[len(RECORD_SCHEME) :].split("/")
    if len(parts) != 3:
        return None
    try:
        ref = FindingRef(*(unquote(p, errors="strict") for p in parts))
    except UnicodeDecodeError:
        return None
    return ref if all(ref) and finding_address(*ref) == address else None


def endpoint_token(address: str) -> str:
    """An end's endpoint token for a relation check: `entity:<kind>` for an entity,
    RECORD_END for a finding, `item` for an item of unknown kind."""
    if (ref := parse_entity(address)) is not None:
        return f"entity:{ref.kind}"
    return RECORD_END if address.startswith(RECORD_SCHEME) else "item"


def same_triple(row: LiveRow, a: LinkAssertion) -> bool:
    """Whether a stored row and an assertion link the same two addresses by the same
    relation; both sides are canonical as stored."""
    return (row.relation, row.from_address, row.to_address) == (
        a.relation,
        a.from_address,
        a.to_address,
    )
