"""A live operation's keys: its kind, credential mode, columns and bounds, and how its
typed parameters fill a call."""

from __future__ import annotations

import json
from typing import Any

import pytest
from live_fakes import ID_PARAMETERS, http_op
from loom_source_worker.mapping import HttpCall, LiveOp, fill
from loom_source_worker.mapping_read import placeholder_text, request_target


def _load(op: dict[str, Any]) -> LiveOp:
    return LiveOp.model_validate_json(json.dumps(op))


def test_a_typed_parameter_goes_in_as_it_is_and_only_none_drops_it() -> None:
    template = {"limit": {"$param": "limit"}, "flags": [{"$param": "archived"}, {"$param": "q"}]}
    values = {"limit": 0, "archived": False, "q": ""}
    assert fill(template, values, "$param") == {"limit": 0, "flags": [False, ""]}
    assert fill(template, {"limit": None}, "$param") == {"flags": []}
    # A sync call's placeholder still drops an empty value.
    assert fill({"cursor": {"$value": "cursor"}}, {"cursor": ""}) == {}


@pytest.mark.parametrize(
    ("value", "written"),
    [("open", "open"), ("", ""), (0, "0"), (False, "false"), (1.5, "1.5"), (True, "true")],
)
def test_a_parameter_is_written_in_a_path_or_query_as_text(value: Any, written: str) -> None:
    assert placeholder_text(value) == written


def test_a_typed_query_value_goes_in_as_it_is_and_only_none_leaves_it_out() -> None:
    query = {"q": {"$param": "q"}, "n": {"$param": "n"}}
    call = HttpCall.model_validate_json(
        json.dumps({"path": ["v1", {"$param": "id"}], "query": query})
    )
    params = {"id": "a/b", "q": "", "n": 0}
    assert request_target(call, params, "$param") == "/v1/a%2Fb?q=&n=0"
    assert request_target(call, {**params, "q": None}, "$param") == "/v1/a%2Fb?n=0"
    # A sync call's placeholder leaves an empty value out.
    sync = HttpCall.model_validate_json(
        json.dumps({"path": ["v1", "items"], "query": {"cursor": {"$value": "cursor"}}})
    )
    assert request_target(sync, {"cursor": ""}) == "/v1/items"


def test_an_operation_keeps_its_defaults_unless_it_names_others() -> None:
    op = _load(http_op(kind="query", columns=[]))
    assert (op.credential_mode, op.item, op.max_rows, op.max_result_bytes) == (
        "service",
        None,
        100,
        1_048_576,
    )
    named = _load(http_op(credential_mode="none", max_rows=1000, max_result_bytes=4_000_000))
    assert (named.credential_mode, named.max_rows, named.max_result_bytes) == (
        "none",
        1000,
        4_000_000,
    )


_QUERY = {
    "type": "object",
    "properties": {"query": {"type": "string", "maxLength": 200}},
    "required": ["query"],
    "additionalProperties": False,
}
_ITEM = {"id": "id", "title": "state"}


@pytest.mark.parametrize(
    ("keys", "refusal"),
    [
        ({"kind": "lookup"}, "kind"),
        ({"credential_mode": "admin"}, "credential_mode"),
        ({"max_rows": 0}, "max_rows"),
        ({"max_rows": 1001}, "max_rows"),
        ({"max_result_bytes": 1023}, "max_result_bytes"),
        ({"max_result_bytes": 4_000_001}, "max_result_bytes"),
        ({"columns": [{"name": "Id", "path": "$.id"}]}, "columns"),
        ({"columns": [{"name": "id", "path": "$.id", "type": "date"}]}, "columns"),
        ({"columns": [{"name": "id", "path": "$.ids[*]"}]}, "a column reads one value"),
        ({"columns": [{"name": "id", "path": "$.a"}, {"name": "id", "path": "$.b"}]}, "once"),
        ({"item": {"id": "id", "title": "headline"}}, "an item's roles"),
        ({"item": {"id": "id"}}, "title"),
        ({"parameters": {**ID_PARAMETERS, "required": []}, "golden": {}}, "a get operation"),
        ({"call": {"path": ["v1", "items", {"$param": "other"}]}}, "the parameters its schema"),
        ({"call": {"path": ["v1"], "method": "POST", "body": {}}}, "POST is marked a read"),
    ],
)
def test_an_operation_these_do_not_admit_is_refused(keys: dict[str, Any], refusal: str) -> None:
    with pytest.raises(ValueError, match=refusal):
        _load(http_op(**keys))


def test_a_get_takes_a_required_string_id() -> None:
    by_query = {"path": ["v1", "items"], "query": {"q": {"$param": "query"}}}
    with pytest.raises(ValueError, match="a get operation"):
        _load(http_op(call=by_query, parameters=_QUERY, golden={"query": "x"}))
    numbered = {
        "type": "object",
        "properties": {"id": {"type": "integer", "minimum": 0, "maximum": 9}},
        "required": ["id"],
        "additionalProperties": False,
    }
    with pytest.raises(ValueError, match="a get operation"):
        _load(http_op(parameters=numbered, golden={"id": 1}))


def test_a_search_takes_a_required_string_query_and_maps_items() -> None:
    search = {
        "kind": "search",
        "call": {"path": ["v1", "search"], "query": {"q": {"$param": "query"}}},
        "parameters": _QUERY,
        "golden": {"query": "outage"},
    }
    assert _load(http_op(**search, item=_ITEM)).item is not None
    with pytest.raises(ValueError, match="a search operation"):
        _load(http_op(**search))
    with pytest.raises(ValueError, match="a search operation"):
        _load(http_op(**search | {"parameters": {**_QUERY, "required": []}}, item=_ITEM))


def test_a_post_marked_a_read_loads() -> None:
    call = {
        "path": ["v1", "query"],
        "method": "POST",
        "read_post": True,
        "body": {"id": {"$param": "id"}},
    }
    assert _load(http_op(call=call)).call.method == "POST"  # type: ignore[union-attr]
