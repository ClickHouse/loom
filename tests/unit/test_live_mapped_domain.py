"""A mapped operation as Loom reads it: its parameter schema in the spec's parameter form,
its stored definition with its object as written and what is read of it once, and its
rows placed and made items."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError as ShapeError

from server.live.domain import mapped, spec
from server.live.domain.mapped import MappedItemRoles, Unmapped
from server.live.domain.model import Operation

ROOT = Path(__file__).resolve().parents[2]
FIXTURE: dict[str, Any] = json.loads(
    (ROOT / "source_worker/tests/fixtures/live_op_digest.json").read_text()
)


def _op(**changes: Any) -> dict[str, Any]:
    """The worker's digest fixture operation (a get with an id and a flag), changed."""
    return {**copy.deepcopy(FIXTURE["op"]), **changes}


def _operation(raw: dict[str, Any]) -> Operation:
    """The operation a stored definition of `raw` reads back as."""
    return spec.operation_of(spec.LiveOperationIn.model_validate(mapped.operation_form(raw)))


def _schema(properties: dict[str, Any], required: list[str] | None = None) -> dict[str, Any]:
    return {"type": "object", "properties": properties, "required": required or []}


# ---- the parameter schema


def test_params_of_reads_every_declarable_type() -> None:
    schema = _schema(
        {
            "q": {"type": "string", "maxLength": 80, "description": "Words to match."},
            "state": {"type": "string", "enum": ["open", "closed"]},
            "limit": {"type": "integer", "minimum": 1, "maximum": 50},
            "score": {"type": "number", "minimum": 0},
            "verbose": {"type": "boolean"},
        },
        ["q"],
    )
    assert mapped.params_of(schema) == [
        {
            "name": "q",
            "required": True,
            "type": "string",
            "max_length": 80,
            "description": "Words to match.",
        },
        {"name": "state", "required": False, "type": "enum", "values": ["open", "closed"]},
        {"name": "limit", "required": False, "type": "int", "min": 1, "max": 50},
        {"name": "score", "required": False, "type": "float", "min": 0, "max": None},
        {"name": "verbose", "required": False, "type": "bool"},
    ]


@pytest.mark.parametrize(
    ("prop", "named"),
    [
        ({"type": "string", "pattern": "^[a-z]+$"}, "p"),
        ({"$ref": "#/definitions/x"}, "p"),
        ({"type": "object", "properties": {}}, "p"),
        ({"type": "array", "items": {"type": "string"}}, "p"),
        ({"description": "no type"}, "p"),
        ("string", "p"),
    ],
)
def test_params_of_refuses_what_it_cannot_declare(prop: Any, named: str) -> None:
    with pytest.raises(Unmapped) as e:
        mapped.params_of(_schema({"p": prop}))
    assert e.value.parameter == named


@pytest.mark.parametrize(
    "schema",
    [
        {"type": "array", "properties": {}},
        {"type": "object", "properties": [], "required": []},
        {"type": "object", "properties": {}, "required": "q"},
        {"type": "object", "properties": {}, "$defs": {}},
    ],
)
def test_params_of_refuses_another_schema_shape(schema: dict[str, Any]) -> None:
    with pytest.raises(Unmapped) as e:
        mapped.params_of(schema)
    assert e.value.parameter == ""


# ---- the stored definition


def test_an_operation_keeps_the_object_and_its_own_mode() -> None:
    raw = _op()
    op = _operation(raw)
    assert (op.id, op.kind, op.title) == ("service_status", "get", "service status")
    assert op.credential_mode == "service"
    assert op.columns == (("state", "String"), ("updated_at", "String"), ("incidents", "Int64"))
    assert [(p.name, p.type, p.required) for p in op.params] == [
        ("id", "string", True),
        ("verbose", "bool", False),
    ]
    assert op.golden_params == {"id": "api", "verbose": False}
    assert op.cache_ttl_s is None
    # The object as written, nothing filled in, with its digest, the worker's, read once.
    assert op.body == {"live_op": raw, "sha256": FIXTURE["sha256"], "item": None}
    assert mapped.op_sha256(op.body["live_op"]) == FIXTURE["sha256"]
    # Only the object is stored: the digest and the item roles are read again from it.
    assert spec.canonical_operation(op)["live_op"] == raw
    assert "sha256" not in spec.canonical_operation(op)


def test_an_operation_reads_mode_kind_and_cache() -> None:
    op = _operation(_op(credential_mode="obo", cache_ttl_s=30))
    assert (op.credential_mode, op.cache_ttl_s) == ("obo", 30.0)
    # The mode is the operation's own even when it writes the default.
    assert _operation(_op(credential_mode="service")).credential_mode == "service"


def test_an_operation_without_columns_answers_each_element_as_value() -> None:
    raw = _op()
    del raw["columns"]
    assert _operation(raw).columns == (("value", "String"),)


def test_operation_form_refuses_an_unreadable_object() -> None:
    with pytest.raises(ShapeError):
        mapped.operation_form(_op(name="Bad Name"))
    with pytest.raises(ShapeError):
        mapped.operation_form(_op(credential_mode="admin"))
    with pytest.raises(Unmapped):
        mapped.operation_form(_op(parameters=_schema({"id": {"type": "string", "format": "x"}})))


def test_canonical_is_the_workers_spelling() -> None:
    # UTF-8 as it is, sorted keys, no spaces: a non-English description counts its bytes.
    assert mapped.canonical({"b": "état", "a": [1, 2]}) == '{"a":[1,2],"b":"état"}'
    with pytest.raises(ValueError):
        mapped.canonical({"n": float("nan")})


def test_sends_post() -> None:
    assert not mapped.sends_post(_op())
    assert mapped.sends_post(_op(call={"method": "POST", "path": ["v1", "search"]}))
    assert not mapped.sends_post(_op(call={"tool": "search"}))


def test_item_roles() -> None:
    assert mapped.item_roles(_operation(_op())) is None
    op = _operation(_op(item={"id": "state", "title": "state"}))
    assert mapped.item_roles(op) == MappedItemRoles(id="state", title="state")


# ---- rows


def test_place_keeps_only_declared_values() -> None:
    rows = [["a", "eu"], ["b", "us"], ["c", None], ["d", "eu"]]
    assert mapped.place(rows, 1, frozenset({"eu"})) == ([["a", "eu"], ["d", "eu"]], 2)
    # No placement column: every row is placed.
    assert mapped.place(rows, None, frozenset()) == (rows, 0)
    # A placement column with nothing declared places nothing.
    assert mapped.place(rows, 1, frozenset()) == ([], 4)


def test_items_of_names_rows_by_their_role_columns() -> None:
    columns = [("key", "String"), ("summary", "String"), ("link", "String"), ("n", "Int64")]
    rows = [
        ["T-1", "First", "https://tracker.example.com/T-1", 1],
        ["", "No id", None, 2],
        [7, None, 5, 3],
    ]
    roles = MappedItemRoles(id="key", title="summary", url="link")
    items = mapped.items_of(columns, rows, roles, lambda i: f"live:team/tracker/get/{i}")
    assert [(i.id, i.title, i.url, i.kind, i.locator) for i in items] == [
        ("T-1", "First", "https://tracker.example.com/T-1", "mapped", "live:team/tracker/get/T-1"),
        ("7", "", None, "mapped", "live:team/tracker/get/7"),
    ]
