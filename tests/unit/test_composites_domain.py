"""The pure rules of a composite read declaration (`server.knowledge.domain.composites`):
each refusal of `parse` with its reason and detail, the digest, the waves, the
placeholders a declaration check fills, the column-bound errors it leaves to the run,
the texts the card lint reads, and the parameter schema a card shows."""

from __future__ import annotations

import copy
import json
from typing import Any

import jsonschema
import pytest

from server.core.errors import ValidationError
from server.knowledge.domain import composites as dom
from server.knowledge.domain import mark_notes
from tests.fixtures.composite_decl import WAVES, composite_decl


def _raw(**changes: Any) -> dict[str, Any]:
    return {**composite_decl(), **changes}


def _refused(raw: dict[str, Any], *, max_parts: int = 16) -> dict[str, Any]:
    with pytest.raises(ValidationError) as refused:
        dom.parse(raw, max_parts=max_parts)
    return {"message": refused.value.message, **refused.value.extra}


def _part(raw: dict[str, Any], part_id: str) -> dict[str, Any]:
    return next(p for p in raw["parts"] if p["id"] == part_id)


def test_the_fixture_parses_in_order() -> None:
    decl = dom.parse(composite_decl(cross_namespace=True, live=True), max_parts=16)
    assert [p.id for p in decl.parts] == [
        "blockers",
        "branches",
        "fixes",
        "lines",
        "ops_target",
        "status",
    ]
    assert [p.name for p in decl.params] == ["topic"]
    assert decl.parts[2].bindings == (
        dom.Binding(path="items[].source_uri", part="blockers", select="addresses"),
    )


def test_more_parts_than_the_setting_names_the_limit_and_the_setting() -> None:
    raw = composite_decl()
    got = _refused(raw, max_parts=3)
    assert got["reason"] == "too_many_parts"
    assert (got["limit"], got["sent"], got["setting"]) == (3, 4, "knowledge_composite_max_parts")
    assert got["message"] == mark_notes.refusal_text("composite_too_many_parts", sent=4, limit=3)
    assert "knowledge_composite_max_parts" in got["message"]


def test_a_part_id_twice_is_refused() -> None:
    raw = composite_decl()
    raw["parts"][1]["id"] = "blockers"
    got = _refused(raw)
    assert (got["reason"], got["part"], got["field"]) == ("invalid_part", "blockers", "id")


def test_a_parameter_name_twice_is_refused() -> None:
    raw = composite_decl()
    raw["params"].append(dict(raw["params"][0]))
    got = _refused(raw)
    assert (got["reason"], got["field"]) == ("invalid_part", "params.1.name")


@pytest.mark.parametrize("key", ["org", "deadline_ms", "include_per_item"])
def test_a_request_key_each_call_supplies_is_refused(key: str) -> None:
    raw = composite_decl()
    _part(raw, "branches")["request"][key] = "x"
    got = _refused(raw)
    assert (got["reason"], got["part"], got["field"]) == (
        "invalid_part",
        "branches",
        f"request.{key}",
    )


def test_a_search_part_reads_one_namespace() -> None:
    raw = composite_decl()
    _part(raw, "blockers")["request"]["namespace_scope"] = "all_mine"
    got = _refused(raw)
    assert (got["reason"], got["field"]) == ("invalid_part", "request.namespace_scope")
    _part(raw, "blockers")["request"]["namespace_scope"] = "this"
    _part(raw, "blockers")["request"]["namespaces"] = ["eng", "ops", "hr"]
    got = _refused(raw)
    assert (got["reason"], got["part"], got["field"]) == (
        "invalid_part",
        "blockers",
        "request.namespaces",
    )
    # One other namespace is still one: the part reads it, and the list shows it.
    del _part(raw, "blockers")["request"]["namespaces"]
    _part(raw, "blockers")["request"]["namespace"] = "ops"
    decl = dom.parse(raw, max_parts=16)
    assert dom.part_namespace("search", decl.parts[0].request, "eng") == "ops"


@pytest.mark.parametrize(
    ("part_id", "path"),
    [
        ("blockers", "namespace"),
        ("blockers", "namespace_scope"),
        ("blockers", "namespaces"),
        ("branches", "namespace"),
    ],
)
def test_a_binding_never_picks_the_namespace_a_part_reads(part_id: str, path: str) -> None:
    raw = composite_decl()
    _part(raw, part_id)["bindings"] = [{"path": path, "param": "topic"}]
    got = _refused(raw)
    assert (got["reason"], got["part"], got["field"]) == (
        "invalid_part",
        part_id,
        "bindings.0.path",
    )


def test_a_fetch_part_reads_its_items_in_its_own_namespace() -> None:
    raw = composite_decl()
    _part(raw, "fixes")["bindings"].append({"path": "items[].namespace", "param": "topic"})
    got = _refused(raw)
    assert (got["reason"], got["part"], got["field"]) == (
        "invalid_part",
        "fixes",
        "bindings.1.path",
    )
    raw = composite_decl()
    fixes = _part(raw, "fixes")
    fixes["bindings"] = []
    fixes["request"]["items"] = [
        {"source_uri": "doc://acme/a"},
        {"source_uri": "doc://acme/b", "namespace": "hr"},
    ]
    got = _refused(raw)
    assert (got["reason"], got["part"], got["field"]) == (
        "invalid_part",
        "fixes",
        "request.items.1.namespace",
    )
    # The part's own namespace reads every item there, and the list shows it.
    del fixes["request"]["items"][1]["namespace"]
    fixes["request"]["namespace"] = "hr"
    decl = dom.parse(raw, max_parts=16)
    assert dom.part_namespace("fetch", decl.parts[2].request, "eng") == "hr"


@pytest.mark.parametrize("path", ["estimate_only", "format", "reduce.rows", "id"])
def test_a_live_part_binds_only_its_call_fields(path: str) -> None:
    raw = composite_decl(live=True)
    _part(raw, "status")["bindings"] = [{"path": path, "param": "topic"}]
    got = _refused(raw)
    assert (got["reason"], got["part"], got["field"]) == (
        "invalid_part",
        "status",
        "bindings.0.path",
    )
    _part(raw, "status")["bindings"] = [{"path": "params.topic", "param": "topic"}]
    dom.parse(raw, max_parts=16)


def test_a_live_part_takes_no_ad_hoc_statement() -> None:
    raw = composite_decl(live=True)
    _part(raw, "status")["request"]["sql"] = "SELECT 1"
    got = _refused(raw)
    assert (got["reason"], got["part"], got["field"]) == ("invalid_part", "status", "request.sql")
    assert got["message"].startswith("Part status sets 'request.sql'; a live part takes only ")


@pytest.mark.parametrize(
    ("key", "written", "field"),
    [
        ("sq\u202el", "'request.sq\\u202el'", "request.sq\u202el"),
        ("\ud800", "(name not shown)", "request"),
    ],
)
def test_a_live_parts_key_is_written_escaped(key: str, written: str, field: str) -> None:
    """Fails when the refusal of a live part's key outside its call fields writes the key
    raw, such as a bidirectional override that reorders the sentence, or names in `field`
    a key no answer can show."""
    raw = composite_decl(live=True)
    _part(raw, "status")["request"][key] = 1
    got = _refused(raw)
    assert got["message"].startswith(f"Part status sets {written}; ")
    assert key not in got["message"] and got["field"] == field


@pytest.mark.parametrize("op", ["eng/docs", "eng//recent", "", None])
def test_a_live_op_has_three_segments(op: str | None) -> None:
    raw = composite_decl(live=True)
    _part(raw, "status")["request"]["op"] = op
    got = _refused(raw)
    assert (got["reason"], got["field"]) == ("invalid_part", "request.op")


def test_a_live_part_never_calls_a_composite() -> None:
    raw = composite_decl(live=True)
    _part(raw, "status")["request"]["op"] = "eng/composite/other"
    got = _refused(raw)
    assert (got["reason"], got["part"]) == ("nested_composite", "status")
    assert got["message"] == mark_notes.refusal_text("composite_nested", part="status")


def test_an_undeclared_parameter_names_the_part_and_the_binding() -> None:
    raw = composite_decl()
    _part(raw, "fixes")["bindings"].append({"path": "query", "param": "since"})
    got = _refused(raw)
    assert got["reason"] == "undeclared_parameter"
    assert (got["part"], got["binding"], got["param"]) == ("fixes", 1, "since")
    assert "part fixes, bindings[1], binds parameter since" in got["message"]


def test_an_undeclared_part_is_refused() -> None:
    raw = composite_decl()
    _part(raw, "fixes")["bindings"][0]["part"] = "nowhere"
    got = _refused(raw)
    assert (got["reason"], got["part"], got["binding"], got["names"]) == (
        "unknown_part",
        "fixes",
        0,
        "nowhere",
    )
    assert "part fixes, bindings[0], reads part nowhere" in got["message"]


@pytest.mark.parametrize("names", ["fixes", "lines"])
def test_a_binding_reads_only_an_earlier_part(names: str) -> None:
    raw = composite_decl()
    _part(raw, "fixes")["bindings"][0]["part"] = names
    got = _refused(raw)
    assert (got["reason"], got["part"], got["names"]) == ("forward_reference", "fixes", names)
    assert "which is this part or a later one" in got["message"]


def test_addresses_come_from_items_and_columns_from_rows() -> None:
    raw = composite_decl()
    _part(raw, "fixes")["bindings"][0]["part"] = "branches"
    got = _refused(raw)
    assert (got["reason"], got["field"]) == ("invalid_part", "bindings.0.select")
    raw = composite_decl()
    _part(raw, "fixes")["bindings"][0]["select"] = "column:uri"
    assert _refused(raw)["field"] == "bindings.0.select"


def test_a_path_maps_at_most_one_list() -> None:
    raw = composite_decl()
    _part(raw, "fixes")["bindings"][0]["path"] = "items[].refs[].source_uri"
    got = _refused(raw)
    assert (got["reason"], got["field"]) == ("invalid_part", "bindings.0.path")


@pytest.mark.parametrize("path", ["audience", "include_per_item"])
def test_a_path_never_binds_a_field_each_call_supplies(path: str) -> None:
    raw = composite_decl()
    _part(raw, "fixes")["bindings"][0]["path"] = path
    got = _refused(raw)
    assert (got["reason"], got["part"], got["field"]) == (
        "invalid_part",
        "fixes",
        "bindings.0.path",
    )


def test_a_bound_path_the_request_sets_or_another_binding_binds_is_refused() -> None:
    raw = composite_decl()
    _part(raw, "fixes")["request"]["items"] = [{"source_uri": "doc://x"}]
    got = _refused(raw)
    assert (got["reason"], got["part"], got["field"]) == (
        "invalid_part",
        "fixes",
        "bindings.0.path",
    )
    raw = composite_decl()
    _part(raw, "blockers")["bindings"].append({"path": "query", "param": "topic"})
    assert _refused(raw)["field"] == "bindings.1.path"


def test_the_digest_is_stable_under_key_order_and_names_the_version() -> None:
    raw = composite_decl()
    base = dom.digest(dom.parse(raw, max_parts=16))
    reordered = copy.deepcopy(raw)
    reordered["parts"][1]["request"] = dict(reversed(list(raw["parts"][1]["request"].items())))
    assert dom.digest(dom.parse(reordered, max_parts=16)) == base
    renamed = {**raw, "name": "other_name", "namespace": "ops"}
    assert dom.digest(dom.parse(renamed, max_parts=16)) == base
    described = {**raw, "description": raw["description"] + " More."}
    swapped = copy.deepcopy(raw)
    swapped["parts"][0], swapped["parts"][1] = swapped["parts"][1], swapped["parts"][0]
    rebound = copy.deepcopy(raw)
    rebound["parts"][3]["bindings"][0]["part"] = "blockers"
    for changed in (described, swapped, rebound):
        assert dom.digest(dom.parse(changed, max_parts=16)) != base


def test_a_stored_declaration_reads_back_as_set() -> None:
    decl = dom.parse(composite_decl(live=True), max_parts=16)
    back = dom.from_json(decl.name, decl.description, dom.declaration_json(decl))
    assert back == decl and dom.digest(back) == dom.digest(decl)
    assert dom.from_json(decl.name, decl.description, "{not json") is None
    assert dom.from_json(decl.name, decl.description, '{"params": [], "parts": [{}]}') is None
    stored = json.loads(dom.declaration_json(decl))
    _part(stored, "blockers")["request"]["include_per_item"] = True
    assert dom.from_json(decl.name, decl.description, json.dumps(stored)) is None


def test_the_fixtures_waves() -> None:
    assert dom.waves(dom.parse(composite_decl(), max_parts=16)) == WAVES
    extra = dom.parse(composite_decl(cross_namespace=True, live=True), max_parts=16)
    assert dom.waves(extra) == [[*WAVES[0], "ops_target", "status"], *WAVES[1:]]


def test_a_placeholder_maps_addresses_into_objects() -> None:
    decl = dom.parse(composite_decl(), max_parts=16)
    fixes = decl.parts[2]
    assert dom.placeholder_request(decl, fixes) == {
        "links": {"relations": ["fixed_by"], "direction": "out", "depth": 1},
        "items": [{"source_uri": dom.PLACEHOLDER_ADDRESS}],
    }
    assert dom.placeholder_request(decl, decl.parts[0])["query"] == "x"
    # The request itself is never changed.
    assert "items" not in fixes.request


def test_a_parameters_default_is_its_placeholder() -> None:
    raw = composite_decl()
    raw["params"][0] |= {"required": False, "default": "outage"}
    decl = dom.parse(raw, max_parts=16)
    assert dom.placeholder_request(decl, decl.parts[0])["query"] == "outage"
    assert dom.example_params(decl) == {"topic": "outage"}


def test_the_op_payload_of_each_kind() -> None:
    assert dom.op_payload("search", "acme", "eng", "a", {"query": "q"}) == {
        "query": "q",
        "org": "acme",
        "namespace": "eng",
        "namespace_scope": "this",
    }
    assert dom.op_payload("fetch", "acme", "ops", "a", {"source_uri": "u"}) == {
        "source_uri": "u",
        "org": "acme",
        "namespace": "ops",
    }
    assert dom.op_payload("live", "acme", "eng", "s", {"op": "eng/docs/recent"}) == {
        "org": "acme",
        "calls": [{"id": "s", "op": "eng/docs/recent"}],
    }
    assert dom.part_namespace("live", {"op": "ops/docs/recent"}, "eng") == "ops"
    assert dom.part_namespace("fetch", {"namespace": "ops"}, "eng") == "ops"
    assert dom.part_namespace("query", {}, "eng") == "eng"


def test_only_errors_under_a_column_bound_path_are_left_to_the_run() -> None:
    raw = composite_decl(live=True)
    raw["parts"].append(
        {
            "id": "rows",
            "kind": "live",
            "request": {"op": "eng/docs/recent"},
            "bindings": [{"path": "params.day", "part": "status", "select": "column:day"}],
        }
    )
    decl = dom.parse(raw, max_parts=16)
    rows, fixes = decl.parts[-1], decl.parts[2]
    assert dom.column_bound(rows, ("calls", 0, "params", "day", "str"))
    assert not dom.column_bound(rows, ("calls", 0, "max_rows"))
    # An address binding's value exists at declaration: its errors stand.
    assert not dom.column_bound(fixes, ("items", 0, "source_uri"))


def test_a_place_in_the_op_input_is_read_from_the_parts_request() -> None:
    assert dom.request_loc("live", ("calls", 0, "params", "day")) == ["params", "day"]
    assert dom.request_loc("search", ("top_k",)) == ["top_k"]
    # Only a live part's request is a call of its op's input.
    assert dom.request_loc("fetch", ("calls", 0, "x")) == ["calls", 0, "x"]


def _with_param_texts() -> dom.Declaration:
    raw = composite_decl()
    raw["params"] += [
        {"name": "board", "type": "string", "default": "triage"},
        {"name": "labels", "type": "strings", "default": ["p1", "p2"], "description": "Labels."},
        {"name": "limit", "type": "integer", "default": 5},
    ]
    return dom.parse(raw, max_parts=16)


def test_the_card_texts_are_the_description_and_each_parameters_strings() -> None:
    decl = _with_param_texts()
    assert [(field, text) for field, text, _ in dom.card_texts(decl)] == [
        ("description", decl.description),
        ("params.0.description", "Words the blocker issues contain."),
        ("params.1.default", "triage"),
        ("params.2.description", "Labels."),
        ("params.2.default.0", "p1"),
        ("params.2.default.1", "p2"),
    ]
    assert {most for field, _, most in dom.card_texts(decl) if field.startswith("params")} == {
        dom.PARAM_DESCRIPTION_MAX,
        dom.STRING_PARAM_MAX,
    }


def test_a_text_left_out_blanks_its_description_or_drops_its_default() -> None:
    decl = _with_param_texts()
    shown = dom.without_texts(decl, ["description", "params.0.description", "params.2.default.1"])
    assert shown.description == ""
    assert [(p.description, p.default) for p in shown.params] == [
        ("", None),
        ("", "triage"),
        ("Labels.", None),
        ("", 5),
    ]
    assert dom.example_params(shown)["labels"] == ["<labels>"]
    assert dom.without_texts(decl, ["params.1.default"]).params[1].default is None
    assert dom.without_texts(decl, []) == decl


def test_the_parameter_schema_refuses_extra_keys() -> None:
    raw = composite_decl()
    raw["params"].append({"name": "limit", "type": "integer", "default": 5})
    schema = dom.params_schema(dom.parse(raw, max_parts=16))
    assert schema["required"] == ["topic"] and schema["additionalProperties"] is False
    assert schema["properties"]["limit"] == {"type": "integer", "default": 5}
    jsonschema.validate({"topic": "outage", "limit": 3}, schema)
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate({"topic": "outage", "other": 1}, schema)


@pytest.mark.parametrize(
    ("kind", "good", "bad"),
    [
        ("string", "x", 1),
        ("integer", 1, True),
        ("number", 1.5, "1"),
        ("boolean", False, 0),
        ("strings", ["a"], ["a", 1]),
    ],
)
def test_a_default_fits_its_type(kind: dom.ParamType, good: Any, bad: Any) -> None:
    assert dom.default_fits(kind, good) and not dom.default_fits(kind, bad)
