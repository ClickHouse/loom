"""A card example's expected call and property as the card stores them: the arguments a
call may not set and its bounds, the ops it may name, the stored bytes of an example
that sets neither, the lenient read of a key a later build adds, and the scope fields of
every op a call may name."""

from __future__ import annotations

import json
import re
from typing import Any

import pytest
from pydantic import ValidationError as ModelError

from server.knowledge.app.catalog_probe import CALL_INPUTS
from server.knowledge.domain.catalog_card import (
    ARGUMENTS_MAX_BYTES,
    ARGUMENTS_MAX_DEPTH,
    ARGUMENTS_MAX_KEYS,
    EXPECTED_CALL_OPS,
    RESERVED_ARGUMENTS,
    CardExample,
    ExpectedCall,
    ExpectedProperty,
    example_texts,
    examples_json,
    parse_examples,
)
from server.operations.registry import OPERATIONS_BY_NAME


def _refusal(**call: Any) -> str:
    with pytest.raises(ModelError) as caught:
        CardExample(query="Who is on call?", expected_call=call)
    return str(caught.value)


@pytest.mark.parametrize("key", sorted(RESERVED_ARGUMENTS))
def test_each_reserved_argument_is_refused(key: str) -> None:
    """Fails when a call may widen the probe's read past the card's namespace or set an
    identity the probe sets itself."""
    said = _refusal(op="knowledge.search", arguments={key: "x"})
    assert f"arguments may not set {key}" in said
    assert "reads the card's namespace as a plain reader" in said


def test_arguments_past_the_byte_bound_are_refused() -> None:
    # {"query":"<text>"} as compact JSON: 12 bytes around the text.
    fits = {"query": "x" * (ARGUMENTS_MAX_BYTES - 12)}
    assert ExpectedCall(op="knowledge.search", arguments=fits).arguments == fits
    said = _refusal(op="knowledge.search", arguments={"query": "x" * (ARGUMENTS_MAX_BYTES - 11)})
    assert f"arguments are {ARGUMENTS_MAX_BYTES + 1} bytes as JSON" in said


def test_arguments_nested_past_the_depth_bound_are_refused_without_recursing() -> None:
    """Fails when a deep nest within the byte bound reaches the texts' walk, which recurses
    once a level, and fails there as a server error rather than the input's refusal."""
    fits = {"live_sources": [[[["a"]]]], "tags": ["a"]}
    assert ExpectedCall(op="knowledge.search", arguments=fits).arguments == fits
    deeper = json.loads('{"tags":' + "[" * (ARGUMENTS_MAX_DEPTH + 1) + "]" * 5 + "}")
    said = _refusal(op="knowledge.search", arguments=deeper)
    assert f"an argument nests 5 levels of lists and objects; at most {ARGUMENTS_MAX_DEPTH}" in said
    # Deeper than the interpreter's recursion limit, and still within the byte bound.
    nest = 1_900
    said = _refusal(op="knowledge.search", arguments={"tags": json.loads("[" * nest + "]" * nest)})
    assert f"an argument nests {nest} levels" in said


def test_more_arguments_than_the_bound_are_refused() -> None:
    many = {f"k{i}": i for i in range(ARGUMENTS_MAX_KEYS + 1)}
    assert "at most 16 items" in _refusal(op="knowledge.search", arguments=many)


def test_a_call_names_one_of_the_four_reads() -> None:
    """Fails when a call may name a write, or any op past the four plain reads."""
    assert "memory.set" in _refusal(op="memory.set", arguments={})
    assert EXPECTED_CALL_OPS == (
        "search.query",
        "knowledge.search",
        "knowledge.get",
        "knowledge.list",
    )


def test_a_property_holds_its_bounds() -> None:
    assert ExpectedProperty() == ExpectedProperty(min_hits=1, from_source=True, contains=None)
    for bad in ({"min_hits": 0}, {"min_hits": 51}, {"contains": ""}, {"contains": "x" * 201}):
        with pytest.raises(ModelError):
            ExpectedProperty(**bad)
    with pytest.raises(ModelError, match="extra"):
        ExpectedProperty(min_hit=2)  # type: ignore[call-arg]


def test_an_example_without_the_new_fields_keeps_its_stored_bytes() -> None:
    """Fails when an example an earlier build wrote is stored again in other bytes, which
    changes the card row on every write."""
    earlier = '[{"query":"open incidents","tags":["state:open"],"fields":["severity"]}]'
    assert examples_json(parse_examples(earlier)) == earlier


def test_an_example_with_both_fields_reads_back_whole() -> None:
    example = CardExample(
        query="Where is the refund policy?",
        expected_call=ExpectedCall(
            op="knowledge.get", arguments={"source_uri": "https://a.example"}
        ),
        expected_property=ExpectedProperty(contains="refund"),
    )
    stored = examples_json([example])
    assert json.loads(stored)[0]["expected_property"] == {
        "min_hits": 1,
        "from_source": True,
        "contains": "refund",
    }
    assert parse_examples(stored) == [example]


def test_a_key_a_later_build_adds_is_left_out_of_the_read() -> None:
    """A stored entry with a key this build does not know reads as its known part."""
    later = [
        {"query": "open incidents", "expected_call": {"op": "knowledge.search"}, "judge": {"x": 1}}
    ]
    [read] = parse_examples(json.dumps(later))
    assert read.query == "open incidents"
    assert read.expected_call == ExpectedCall(op="knowledge.search")


def test_a_key_a_later_build_adds_inside_the_call_or_property_is_left_out_too() -> None:
    """Fails when a key a later build adds to the expected call or property makes this
    build skip the whole example, so it is neither shown nor probed."""
    call = {"op": "knowledge.get", "arguments": {"source_uri": "a.md"}, "timeout_s": 5}
    later = [{"query": "q", "expected_call": call, "expected_property": {"max_hits": 3}}]
    [read] = parse_examples(json.dumps(later))
    assert read.expected_call == ExpectedCall(op="knowledge.get", arguments={"source_uri": "a.md"})
    assert read.expected_property == ExpectedProperty()


def test_an_examples_texts_are_its_question_its_argument_strings_and_its_property_text() -> None:
    """Fails when a string the card shows readers escapes the lint: nested in a list or an
    object, or the text the property looks for."""
    example = CardExample(
        query="q",
        expected_call=ExpectedCall(
            op="knowledge.list",
            arguments={"limit": 3, "tags": ["a"], "property_equals": {"team": "ops"}},
        ),
        expected_property=ExpectedProperty(contains="zz"),
    )
    assert example_texts(example, "examples[1]") == [
        ("examples[1].query", "q", 200),
        ("examples[1].expected_call.arguments.tags[0]", "a", 300),
        ("examples[1].expected_call.arguments.property_equals.team", "team", 300),
        ("examples[1].expected_call.arguments.property_equals.team", "ops", 300),
        ("examples[1].expected_property.contains", "zz", 200),
    ]


# A field that names where a read goes or whom it reads as, or that shows hidden text.
_SCOPE = re.compile(r"namespace|^org$|scope|session|agent|user_id|run_id|hidden")
# Fields the pattern matches that keep a read within what a plain reader reads:
# `knowledge.list`'s filters to the documents holding hidden text, or not checked for it.
_NOT_SCOPE = frozenset({"query", "holds_hidden_text", "hidden_not_checked"})


@pytest.mark.parametrize("op", EXPECTED_CALL_OPS)
def test_every_scope_field_of_the_four_reads_is_reserved(op: str) -> None:
    """Fails when one of the reads grows a field that sets its scope or identity and an
    example may send it."""
    model = OPERATIONS_BY_NAME[op].input_model
    scoped = {f for f in model.model_fields if _SCOPE.search(f)} - _NOT_SCOPE
    assert scoped <= RESERVED_ARGUMENTS, sorted(scoped - RESERVED_ARGUMENTS)


def test_the_probe_reads_through_each_ops_own_input_model() -> None:
    """Fails when the probe's reads drift from the ops a call may name."""
    assert tuple(CALL_INPUTS) == EXPECTED_CALL_OPS
    for op, model in CALL_INPUTS.items():
        assert OPERATIONS_BY_NAME[op].input_model is model, op
