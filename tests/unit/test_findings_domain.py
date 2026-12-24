"""The pure half of agent findings (`server.knowledge.domain.findings`): a schema's link
declaration and its refusals in order, its stored form, the record's address, the title
its node shows and the endpoint token a relation check reads."""

from __future__ import annotations

from datetime import datetime

import pytest

from server.identity.domain import relations
from server.identity.domain.relations import AttributeDef, RelationDef
from server.knowledge.domain.addresses import canonical
from server.knowledge.domain.findings import (
    RECORD_END,
    TITLE_CHARS,
    FieldSpec,
    FindingRef,
    LinkRefusal,
    SchemaLink,
    dropped,
    endpoint_token,
    finding_address,
    finding_title,
    link_relation,
    loads_link,
    parse_finding_address,
    parse_link,
    same_triple,
)
from server.knowledge.domain.item_links import (
    Authority,
    Basis,
    LinkAssertion,
    LiveRow,
    WriteCounts,
)

IX = relations.index(
    [
        RelationDef(
            "suspected_cause", inverse="suspects", from_types=("item",), to_types=("item:record",)
        ),
        RelationDef("old_cause", status="tombstoned"),
        RelationDef("blocks", from_types=("item:issue",), to_types=("item:issue",)),
        RelationDef("traced", derived='{"path":[{"relation":"references"}]}'),
        RelationDef(
            "graded_cause",
            to_types=("item:record",),
            attributes=(
                AttributeDef("note", "keyword"),
                AttributeDef("severity", "keyword", required=True),
            ),
        ),
        RelationDef("noted_cause", attributes=(AttributeDef("note", "keyword"),)),
    ]
)
FIELDS = [
    FieldSpec("item", "string", identity=True, required=True),
    FieldSpec("score", "number", identity=False, required=True),
    FieldSpec("note", "string", identity=False, required=False),
    FieldSpec("summary", "string", identity=False, required=True),
]
KINDS = frozenset({"decision"})


def parse(
    relation: str = "suspected_cause",
    address_field: str = "item",
    title_field: str | None = None,
    *,
    fields: list[FieldSpec] = FIELDS,
    schema: str = "finding",
) -> SchemaLink | LinkRefusal:
    return parse_link(
        relation, address_field, title_field, fields, IX, schema_name=schema, kind_schemas=KINDS
    )


# --- the record's address ----------------------------------------------------------------


@pytest.mark.parametrize(
    "memory_key", ["k1", "a/b", "what?", "x#y", "50%", "two words", "café", "finding:3f9a"]
)
def test_a_finding_address_round_trips_any_key_and_is_canonical(memory_key: str) -> None:
    address = finding_address("eng", "finding", memory_key)

    assert parse_finding_address(address) == FindingRef("eng", "finding", memory_key)
    assert canonical(address) == address
    assert address.count("/") == 2


def test_a_key_is_percent_encoded_in_one_spelling() -> None:
    assert finding_address("eng", "finding", "finding:3f9a") == "record:eng/finding/finding%3A3f9a"


@pytest.mark.parametrize(
    "address",
    [
        "record:eng/finding",
        "record:eng/finding/k/extra",
        "record:eng//k",
        "record:/finding/k",
        "record:eng/finding/",
        "record:eng/finding/a%2fb",
        "record:eng/finding/%ZZ",
        "item:eng/finding/k",
        "issue://example/app/2",
    ],
)
def test_any_other_spelling_is_no_finding_address(address: str) -> None:
    assert parse_finding_address(address) is None


def test_the_key_a_head_read_takes() -> None:
    assert FindingRef("eng", "finding", "k").key == ("eng", "finding", "k")


def test_each_end_has_its_endpoint_token() -> None:
    assert endpoint_token("issue://example/app/2") == "item"
    assert endpoint_token("record:eng/finding/k") == RECORD_END
    assert endpoint_token("entity:service/billing") == "entity:service"


# --- a link declaration ------------------------------------------------------------------


def test_a_declaration_stores_the_folded_relation_and_the_first_required_string_title() -> None:
    assert parse("Suspected Cause") == SchemaLink("suspected_cause", "item", "summary")


def test_a_sent_title_field_is_kept() -> None:
    assert parse(title_field="note") == SchemaLink("suspected_cause", "item", "note")


def test_with_no_other_required_string_field_the_node_is_titled_by_its_key() -> None:
    fields = [FieldSpec("item", "string", identity=True, required=True)]
    assert parse(fields=fields) == SchemaLink("suspected_cause", "item", "")


def test_an_inverse_spelling_is_accepted_under_its_own_spelling() -> None:
    """The write normalises it again, so the stored link reads the inverse way round."""
    assert parse("suspects") == SchemaLink("suspects", "item", "summary")


def test_refusals_come_in_order() -> None:
    """The address field first, then a built-in kind, then the title field, then the
    relation: a request wrong in every way answers the first."""
    assert parse("nope", "missing", "missing", schema="decision") == LinkRefusal(
        "invalid_link",
        "link.address_field",
        "Not registered: link.address_field names no field of this schema: missing.",
    )
    assert parse("nope", "item", "missing", schema="decision") == LinkRefusal(
        "invalid_link",
        "link",
        "Not registered: decision is a built-in record kind whose records are each writer's "
        "own; declare link on a schema of your own.",
    )
    assert parse("nope", "item", "missing") == LinkRefusal(
        "invalid_link",
        "link.title_field",
        "Not registered: link.title_field must name another string field of this schema: missing.",
    )
    assert parse("nope") == LinkRefusal(
        "relation_unknown",
        "link.relation",
        "Not registered: link.relation nope: this namespace has not registered it.",
    )


@pytest.mark.parametrize("address_field", ["score", "note"])
def test_the_address_field_is_a_string_identity_field(address_field: str) -> None:
    assert parse(address_field=address_field) == LinkRefusal(
        "invalid_link",
        "link.address_field",
        "Not registered: link.address_field must be a string identity field, so each finding "
        f"names one item and has one key: {address_field}.",
    )


@pytest.mark.parametrize("title_field", ["item", "score", "missing"])
def test_the_title_field_is_another_string_field(title_field: str) -> None:
    refused = parse(title_field=title_field)
    assert isinstance(refused, LinkRefusal)
    assert (refused.reason, refused.field) == ("invalid_link", "link.title_field")


@pytest.mark.parametrize(
    ("relation", "reason", "sentence"),
    [
        ("old_cause", "relation_retired", "this namespace retired it"),
        ("blocks", "endpoint_type", "it does not link an item to a record"),
        (
            "traced",
            "derived_relation",
            "it is derived; a finding asserts a relation, it does not derive one",
        ),
        (
            "graded_cause",
            "attribute_missing",
            "it requires an attribute, which a finding does not carry",
        ),
    ],
)
def test_a_relation_the_namespace_refuses_answers_its_reason(
    relation: str, reason: str, sentence: str
) -> None:
    assert parse(relation) == LinkRefusal(
        reason, "link.relation", f"Not registered: link.relation {relation}: {sentence}."
    )


def test_a_relation_with_only_optional_attributes_links_a_finding() -> None:
    assert parse("noted_cause") == SchemaLink("noted_cause", "item", "summary")


def test_the_link_of_a_write_is_checked_as_its_declaration() -> None:
    """The write and the confirmation check the relation as register did: an inverse
    spelling swaps the ends, and a required attribute refuses it."""
    item, record = "issue://example/app/2", "record:eng/finding/k"

    n = link_relation(IX, "suspects", item, record)
    assert isinstance(n, relations.Normalised)
    assert (n.relation, n.from_address, n.to_address) == ("suspected_cause", record, item)
    refused = link_relation(IX, "graded_cause", item, record)
    assert isinstance(refused, relations.Refusal)
    assert (refused.reason, refused.detail) == ("attribute_missing", "severity")


@pytest.mark.parametrize(
    ("counts", "reason"),
    [
        (WriteCounts(written=1), None),
        (WriteCounts(reasons={"signature_stripped": 1}), None),
        (
            WriteCounts.of({"relation_retired": 1}, written=0, retracted=0, capped=0),
            "relation_retired",
        ),
        (
            WriteCounts.of({"attribute_missing": 1}, written=0, retracted=1, capped=0),
            "attribute_missing",
        ),
        (WriteCounts(capped=1), "capped"),
    ],
)
def test_a_link_the_store_did_not_take_names_why(counts: WriteCounts, reason: str | None) -> None:
    """A write that stored the link, or found it stored, names nothing; one the registry
    refused, found invalid or cut at the item's cap names its reason."""
    assert dropped(counts) == reason


# --- the stored form ---------------------------------------------------------------------


def test_the_stored_form_reads_back() -> None:
    link = SchemaLink("suspected_cause", "item", "summary")
    assert link.json() == (
        '{"address_field":"item","relation":"suspected_cause","title_field":"summary"}'
    )
    assert loads_link(link.json()) == link


def test_a_stored_form_without_a_title_field_reads() -> None:
    assert loads_link('{"relation":"r","address_field":"a"}') == SchemaLink("r", "a", "")


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "{",
        "[]",
        '"x"',
        '{"relation":"r"}',
        '{"address_field":"a"}',
        '{"relation":"","address_field":"a"}',
        '{"relation":"r","address_field":""}',
        '{"relation":1,"address_field":"a"}',
        '{"relation":"r","address_field":"a","title_field":2}',
    ],
)
def test_a_stored_form_this_build_cannot_read_declares_no_link(raw: str) -> None:
    assert loads_link(raw) is None


# --- the record node's title -------------------------------------------------------------

LINK = SchemaLink("suspected_cause", "item", "summary")


def test_the_title_is_the_title_fields_text_with_whitespace_collapsed() -> None:
    record = {"summary": "  The retry loop\n\tdrops   the last page. "}
    assert finding_title(record, LINK, "finding", "k") == "The retry loop drops the last page."


def test_the_title_is_cut_to_its_bound() -> None:
    title = finding_title({"summary": "x" * 500}, LINK, "finding", "k")
    assert title == "x" * TITLE_CHARS


@pytest.mark.parametrize(
    ("record", "link"),
    [
        ({}, LINK),
        ({"summary": ""}, LINK),
        ({"summary": "   "}, LINK),
        ({"summary": 7}, LINK),
        ({"summary": "text"}, SchemaLink("suspected_cause", "item", "")),
        ({"summary": "text"}, None),
    ],
)
def test_without_a_title_the_node_is_titled_by_schema_and_key(
    record: dict[str, object], link: SchemaLink | None
) -> None:
    assert finding_title(record, link, "finding", "finding:3f9a") == "finding/finding:3f9a"


# --- a stored row --------------------------------------------------------------------------


def test_a_row_and_an_assertion_are_the_same_link_by_relation_and_ends() -> None:
    a = LinkAssertion(
        "suspected_cause",
        "issue://example/app/2",
        "record:eng/finding/k",
        Basis.INFERRED,
        Authority.LEAD,
        "agent:process:bot",
    )
    at = datetime(2026, 1, 2)
    row = LiveRow(
        "person:ana@example.com", "suspected_cause", "issue://example/app/2",
        "record:eng/finding/k", 1, 2, "decided", "strong", "", {}, at, at, 0, at, 0, at,
        "-", "-", "-", "human:ana@example.com", "asserted", 1,
    )  # fmt: skip

    assert same_triple(row, a)
    assert not same_triple(row._replace(from_address="issue://example/app/3"), a)
    assert not same_triple(row._replace(relation="references"), a)
