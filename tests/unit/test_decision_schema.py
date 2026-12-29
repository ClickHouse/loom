"""The decision predicates: which rows are decisions, which are read whole, and which text
is a decision key or a per-item decision's key."""

from __future__ import annotations

import pytest

from server.knowledge.domain.addresses import decision_address
from server.memory.domain import decision_schema as schema
from server.memory.domain.decision_scope import Scope, decision_key, disambiguated, item_key

# memory_type, tags, is_decision, is_whole_row
ROWS = [
    pytest.param("decision", [], True, True, id="type-only"),
    pytest.param("fact", ["decision"], True, True, id="tag-only"),
    pytest.param("decision", ["decision"], True, True, id="type-and-tag"),
    pytest.param("fact", ["constraint"], False, True, id="constraint-tag-only"),
    pytest.param("decision", ["constraint"], True, True, id="type-and-constraint-tag"),
    pytest.param("fact", [], False, False, id="neither"),
    pytest.param("", [], False, False, id="empty-type"),
    pytest.param("fact", ["deploy", "source-changed"], False, False, id="other-tags"),
    # A tag counts only when it is the marker itself: the outcome and stage tags a
    # decision row also carries start with the marker and are not it.
    pytest.param("fact", ["decision:success"], False, False, id="look-alike-success"),
    pytest.param("fact", ["decision:failure"], False, False, id="look-alike-failure"),
    pytest.param("fact", ["decision:outcome-known"], False, False, id="look-alike-outcome"),
    pytest.param("fact", ["decision:proposed"], False, False, id="look-alike-proposed"),
    pytest.param("fact", ["constraint:diet"], False, False, id="look-alike-constraint"),
    # Neither the type nor a tag matches in another case or as part of a longer word.
    pytest.param("Decision", ["Decision", "Constraint"], False, False, id="other-case"),
    pytest.param("decisions", ["decisions", "constraints"], False, False, id="plural"),
]


@pytest.mark.parametrize(("memory_type", "tags", "decision", "whole"), ROWS)
def test_a_row_is_a_decision_by_its_type_or_its_tag_and_whole_as_one_or_a_constraint(
    memory_type: str, tags: list[str], decision: bool, whole: bool
) -> None:
    assert schema.is_decision(memory_type, tags) is decision
    assert schema.is_whole_row(memory_type, tags) is whole


@pytest.mark.parametrize("collection", [list, tuple, set, frozenset])
def test_the_tags_are_read_from_any_collection(collection: type) -> None:
    assert schema.is_decision("fact", collection(["deploy", "decision"]))
    assert schema.is_whole_row("fact", collection(["deploy", "constraint"]))
    assert not schema.is_whole_row("fact", collection(["deploy", "decision:success"]))


def test_the_look_alike_tags_are_the_ones_a_decision_row_carries() -> None:
    # The table above spells the tags out; this ties them to the module's constants.
    assert (schema.SCHEMA_NAME, schema.DECISION_TAG, schema.CONSTRAINT_TAG) == (
        "decision",
        "decision",
        "constraint",
    )
    assert {
        schema.SUCCESS_TAG,
        schema.FAILURE_TAG,
        schema.OUTCOME_KNOWN_TAG,
        schema.PROPOSED_TAG,
    } == {"decision:success", "decision:failure", "decision:outcome-known", "decision:proposed"}


@pytest.mark.parametrize(
    ("text", "key"),
    [
        pytest.param("decision:3f9a0c2e7b1d4a55", True, id="key"),
        pytest.param("decision:3F9A0C2E7B1D4A55", False, id="upper-hex"),
        pytest.param("decision:3f9a0c2e7b1d4a5", False, id="15-hex"),
        pytest.param("decision:3f9a0c2e7b1d4a55a", False, id="17-hex"),
        pytest.param(" decision:3f9a0c2e7b1d4a55", False, id="leading-space"),
        pytest.param("decision:3f9a0c2e7b1d4a55\n", False, id="trailing-newline"),
        pytest.param("team/decision:3f9a0c2e7b1d4a55", False, id="qualified"),
        pytest.param("fact:3f9a0c2e7b1d4a55", False, id="other-schema"),
    ],
)
def test_is_decision_key(text: str, key: bool) -> None:
    assert schema.is_decision_key(text) is key


def test_a_written_decision_key_is_a_decision_key() -> None:
    assert schema.is_decision_key(decision_key("deploy", "How releases roll out"))


def test_a_per_item_key_carries_its_list_origin() -> None:
    """Fails when a namespace decision's key, or a disambiguated one, reads as a per-item
    decision's, or a per-item key, disambiguated or not, does not."""
    base = decision_key("deploy", "How releases roll out")
    item = item_key("deploy", "How releases roll out", "drive:folder-1")
    scope = Scope(namespace="team", list_origin="drive:folder-1", store="mirror")
    assert schema.is_item_key(item)
    assert schema.is_item_key(disambiguated(item, scope))
    assert not schema.is_item_key(base)
    assert not schema.is_item_key(disambiguated(base, scope))
    assert not schema.is_item_key(f"note:{'b' * 16}~{'b' * 16}")
    assert not schema.is_item_key(f" {item}")


def test_a_text_names_a_per_item_key_whole_or_within() -> None:
    """Fails when a per-item key, alone, disambiguated, in a decision's address (its `:`
    and its `~` percent-encoded, in either case), in a citation or in a sentence, does
    not read as naming one, or a namespace decision's key, its address or a key in upper
    case does."""
    base = decision_key("deploy", "How releases roll out")
    item = item_key("deploy", "How releases roll out", "drive:folder-1")
    scope = Scope(namespace="team", list_origin="drive:folder-1", store="mirror")
    address = decision_address("team", item)
    for text in (
        item,
        disambiguated(item, scope),
        address,
        address.replace("%3A", "%3a"),
        address.replace("~", "%7E"),
        address.replace("~", "%7e"),
        decision_address("team", item, "v1"),
        f"memory:team/{item}",
        f"what did {item} decide",
    ):
        assert schema.names_item_key(text), text
    for text in (
        base,
        disambiguated(base, scope),
        decision_address("team", base),
        item.upper(),
    ):
        assert not schema.names_item_key(text), text


# The people fields and the version keys a decision record holds, in the schema's order.
LINEAGE_KEYS = (
    "decision_maker_basis",
    "decision_maker_ref",
    "owner",
    "owner_basis",
    "owner_ref",
    "due",
    "due_basis",
    "due_text",
    "scope",
    "origin_item",
    "source_gone",
    "rederived_from",
    "scrubbed",
    "revision",
)


def test_every_lineage_key_is_an_optional_scalar_field_after_the_question() -> None:
    names = [f["name"] for f in schema.SCHEMA_FIELDS]
    after = names[names.index("question_id") + 1 :]
    assert tuple(after) == LINEAGE_KEYS
    for spec in schema.SCHEMA_FIELDS[-len(LINEAGE_KEYS) :]:
        assert not spec.get("required") and not spec.get("identity"), spec["name"]
        assert spec["type"] in ("string", "boolean", "integer"), spec["name"]
    bases = {f["name"]: f.get("enum_values") for f in schema.SCHEMA_FIELDS}
    assert bases["decision_maker_basis"] == list(schema.BASES)
    assert "self" not in bases["owner_basis"] and "self" not in bases["due_basis"]


def test_record_fields_writes_each_lineage_key_as_a_value() -> None:
    from server.memory.app.decisions import record_fields

    payload = {
        "decision_maker_basis": "stated",
        "decision_maker_ref": '{"group":"","keys":["k1"],"name":"Ana"}',
        "owner": "Ana",
        "owner_basis": "field",
        "owner_ref": '{"group":"","keys":[],"name":"Ana"}',
        "due": "2031-04-02",
        "due_basis": "stated",
        "due_text": "by April 2",
        "scope": "list-1",
        "origin_item": "item:42",
        "source_gone": True,
        "rederived_from": "docs:a.md",
        "scrubbed": False,
        "revision": 3,
    }
    fields = record_fields(payload)
    assert {k: fields[k] for k in LINEAGE_KEYS} == {
        k: {"value": v, "state": "value"} for k, v in payload.items()
    }
    # Unset, each is written absent.
    empty = record_fields({})
    assert all(empty[k] == {"state": "absent"} for k in LINEAGE_KEYS)


def test_the_people_prefixes_are_distinct_from_the_decision_tags() -> None:
    assert schema.PEOPLE_FAMILY == ("decision:owner:", "decision:maker:")
    for tag in (schema.PROPOSED_TAG, schema.OUTCOME_KNOWN_TAG, schema.SUCCESS_TAG):
        assert not tag.startswith(schema.PEOPLE_FAMILY)
