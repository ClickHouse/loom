"""A mapped spec: the live profile's operation objects, read as Loom needs them, an
unattested POST refused, the set an approval parses again and the stored rows that give
it back with the same digest. A ClickHouse spec's definitions do not change."""

from __future__ import annotations

import copy
import json
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from server.core.errors import ValidationError
from server.live.app.engines import ENGINES
from server.live.app.engines import mapped as engine
from server.live.domain import cards, mapped, spec
from server.live.domain.model import Limits, Spec
from server.live.domain.spec import SpecRefusal
from server.live.store import specs as spec_store

ROOT = Path(__file__).resolve().parents[2]
OP: dict[str, Any] = json.loads(
    (ROOT / "source_worker/tests/fixtures/live_op_digest.json").read_text()
)["op"]
EVENTS: dict[str, Any] = json.loads((ROOT / "tests/fixtures/live/spec_events.json").read_text())
NOW = datetime(2026, 12, 17, 12, 0, tzinfo=UTC)


def _op(**changes: Any) -> dict[str, Any]:
    return {**copy.deepcopy(OP), **changes}


_ISSUE_COLUMNS: list[dict[str, Any]] = [
    {"name": "id", "path": "$.key"},
    {"name": "title", "path": "$.summary"},
    {"name": "url", "path": "$.link"},
]


def _search(**changes: Any) -> dict[str, Any]:
    """A search operation over an issue tracker, whose rows are items and search hits."""
    return {
        "name": "find_issues",
        "description": "Issues whose text matches the words.",
        "kind": "search",
        "credential_mode": "connected",
        "call": {"method": "POST", "path": ["v1", "issues", "search"]},
        "parameters": {
            "type": "object",
            "properties": {"query": {"type": "string", "maxLength": 200}},
            "required": ["query"],
        },
        "golden": {"query": "login"},
        "columns": _ISSUE_COLUMNS,
        "item": {"id": "id", "title": "title", "url": "url"},
    } | changes


def _parse(raw: dict[str, Any], **kw: Any) -> Spec | list[SpecRefusal]:
    return engine.parse_spec(
        raw, namespace="team", source_name="status", limits=Limits(), now=NOW, **kw
    )


def _spec(raw: dict[str, Any], **kw: Any) -> Spec:
    parsed = _parse(raw, **kw)
    assert isinstance(parsed, Spec), parsed
    return parsed


def _refusals(raw: dict[str, Any], **kw: Any) -> list[tuple[str, str, str]]:
    parsed = _parse(raw, **kw)
    assert isinstance(parsed, list), "the spec parsed"
    return [(r.field, r.rule, r.detail) for r in parsed]


def test_adapter_parses_with_the_mapped_parser() -> None:
    assert ENGINES["mapped"].parse_spec is engine.parse_spec


def test_a_mapped_spec_parses() -> None:
    parsed = _spec({"live_ops": [OP]})
    assert list(parsed.operations) == ["service_status"]
    op = parsed.operations["service_status"]
    assert op.body["live_op"] == OP and op.credential_mode == "service"
    assert len(parsed.digest) == 64


def test_a_post_needs_the_admins_attestation() -> None:
    raw = {"live_ops": [OP, _search()]}
    with pytest.raises(ValidationError) as e:
        _parse(raw)
    assert e.value.extra["reason"] == "attestation_missing"
    assert e.value.extra["operation"] == "find_issues"
    assert "find_issues sends POST" in e.value.message
    attested = _spec(raw, attest_read_posts=["find_issues"])
    # The attestation is the request's: the stored spec is the same as without one, so
    # an attestation of an operation that sends no POST changes nothing.
    assert "attested" not in spec.canonical(attested)
    plain = _spec({"live_ops": [OP]}, attest_read_posts=["service_status"])
    assert plain == _spec({"live_ops": [OP]})


def test_a_search_operation_joins_a_search() -> None:
    parsed = _spec({"live_ops": [_search()]}, attest_read_posts=["find_issues"])
    assert cards.joins_search(parsed.operations["find_issues"])


_MESSAGE_COLUMNS: list[dict[str, Any]] = [
    {"name": "sender", "path": "$.from"},
    {"name": "subject", "path": "$.subject"},
    {"name": "link", "path": "$.link"},
]


def test_a_search_operation_reads_its_hits_through_its_item_roles() -> None:
    raw = _search(columns=_MESSAGE_COLUMNS, item={"id": "link", "title": "subject", "url": "link"})
    op = _spec({"live_ops": [raw]}, attest_read_posts=["find_issues"]).operations["find_issues"]
    assert cards.hit_columns(op) == ("link", "subject", "link")
    assert cards.joins_search(op)


@pytest.mark.parametrize(
    "raw_op",
    [
        # Its rows link to nothing, so no search hit could serve them.
        _search(columns=_MESSAGE_COLUMNS, item={"id": "link", "title": "subject"}),
        # A search's words alone do not call it.
        _search(
            parameters={
                "type": "object",
                "properties": {"query": {"type": "string"}, "project": {"type": "string"}},
                "required": ["query", "project"],
            },
            golden={"query": "login", "project": "web"},
        ),
    ],
)
def test_a_search_operation_a_search_cannot_call_is_stored_and_joins_none(
    raw_op: dict[str, Any],
) -> None:
    op = _spec({"live_ops": [raw_op]}, attest_read_posts=["find_issues"]).operations["find_issues"]
    assert not cards.joins_search(op)


@pytest.mark.parametrize(
    ("raw_op", "expected"),
    [
        (
            _op(parameters={"type": "object", "properties": {"verbose": {"type": "boolean"}}}),
            ("live_ops[0]", "get_needs_id", "service_status"),
        ),
        (
            _search(parameters={"type": "object", "properties": {"query": {"type": "string"}}}),
            ("live_ops[0]", "search_needs_query_and_item", "find_issues"),
        ),
        (
            _search(item=None),
            ("live_ops[0]", "search_needs_query_and_item", "find_issues"),
        ),
        (
            _search(item={"id": "id", "title": "headline"}),
            ("live_ops[0].item", "shape", "item_roles_not_columns"),
        ),
        (
            _search(item={"id": "", "title": "title", "url": "url"}),
            ("live_ops[0].item", "shape", "item_roles_not_columns"),
        ),
        (
            _op(golden={"id": "x" * 65}),
            ("live_ops[0].golden.id", "golden_params", "id"),
        ),
        (
            _op(golden={"verbose": True}),
            ("live_ops[0].golden.id", "golden_params", "id"),
        ),
        (
            _op(
                parameters={
                    "type": "object",
                    "properties": {"id": {"type": "string", "pattern": "^[a-z]+$"}},
                    "required": ["id"],
                }
            ),
            ("live_ops[0].parameters.properties.id", "parameters", "id"),
        ),
    ],
)
def test_an_operation_loom_cannot_serve_is_refused(
    raw_op: dict[str, Any], expected: tuple[str, str, str]
) -> None:
    found = _parse({"live_ops": [raw_op]}, attest_read_posts=["find_issues"])
    assert isinstance(found, list)
    assert [(r.field, r.rule, r.detail) for r in found] == [expected]
    assert found[0].operation in ("", raw_op["name"])
    assert spec.sentence(found[0]).startswith(expected[0])


_ID: dict[str, Any] = {"id": {"type": "string", "maxLength": 64}}


def _params(**properties: Any) -> dict[str, Any]:
    return {"type": "object", "properties": _ID | properties, "required": ["id"]}


_SCHEMA_SENTENCES: dict[str, str] = {
    "parameter_schema": (
        "live_ops[0].parameters: the parameter schema must be an object of declared "
        "properties, with no keyword but type, properties, required and additionalProperties."
    ),
    "parameters": (
        "live_ops[0].parameters.properties.schema: the parameter schema is not a string, "
        "enum, integer, number or boolean a live operation can declare."
    ),
}


@pytest.mark.parametrize(
    ("parameters", "rule", "at"),
    [
        ({"type": "array", "items": {"type": "string"}}, "parameter_schema", ""),
        (_params() | {"$defs": {}}, "parameter_schema", ""),
        (_params(schema={"type": "string", "pattern": "^a"}), "parameters", ".properties.schema"),
    ],
)
def test_a_schema_loom_cannot_read_reads_apart_from_one_parameter(
    parameters: dict[str, Any], rule: str, at: str
) -> None:
    # A whole schema of the wrong shape, and a property that happens to be named `schema`.
    found = _parse({"live_ops": [_op(parameters=parameters)]})
    assert isinstance(found, list)
    assert [(r.field, r.rule, r.detail) for r in found] == [
        (f"live_ops[0].parameters{at}", rule, "schema")
    ]
    assert spec.sentence(found[0]) == _SCHEMA_SENTENCES[rule]


@pytest.mark.parametrize(
    ("raw_op", "expected"),
    [
        (
            _op(parameters=_params(serviceId={"type": "string"})),
            ("live_ops[0].parameters.properties.serviceId", "string_pattern_mismatch"),
        ),
        (
            _op(parameters=_params(n={"type": "integer", "minimum": "x"})),
            ("live_ops[0].parameters.properties.n.minimum", "float_parsing"),
        ),
        (
            _op(parameters=_params(level={"type": "string", "enum": ["x" * 129]})),
            ("live_ops[0].parameters.properties.level.enum[0]", "string_too_long"),
        ),
        (
            _op(parameters=_params(**{f"p{i}": {"type": "boolean"} for i in range(32)})),
            ("live_ops[0].parameters.properties", "too_long"),
        ),
        (
            _op(golden={"id": "api", "Region": "eu"}),
            ("live_ops[0].golden.Region.[key]", "string_pattern_mismatch"),
        ),
        (_op(name="s"), ("live_ops[0].name", "string_pattern_mismatch")),
    ],
)
def test_a_refusal_names_the_key_the_admin_sent(
    raw_op: dict[str, Any], expected: tuple[str, str]
) -> None:
    # Loom reads an operation into its stored definition; a refusal of that definition
    # still names where in the operation's own object the value was.
    assert _refusals({"live_ops": [raw_op]}) == [(expected[0], "shape", expected[1])]


def test_spec_shape_refusals() -> None:
    assert _refusals({"live_ops": []}) == [("live_ops", "shape", "too_short")]
    assert _refusals({"live_ops": [OP] * 33}) == [("live_ops", "shape", "too_long")]
    assert _refusals({"live_ops": [OP], "description": "x"}) == [
        ("description", "mapped_spec", "description")
    ]
    assert _refusals({"live_ops": {"name": "x"}}) == [("live_ops", "shape", "list_type")]
    assert _refusals({"live_ops": [OP, _op()]}) == [
        ("live_ops[1].name", "duplicate_id", "service_status")
    ]
    assert _refusals({"live_ops": ["service_status"]}) == [("live_ops[0]", "shape", "dict_type")]
    nan = _op(call={"path": ["v1"], "query": {"n": float("nan")}})
    assert _refusals({"live_ops": [nan]}) == [("live_ops", "shape", "finite_number")]


def test_the_size_bound_counts_utf8_bytes() -> None:
    # 60,000 bytes of UTF-8, 180,000 written as escapes: the bound reads the bytes the
    # worker spells.
    wide = _op(call={"path": ["v1"], "query": {"pad": "é" * 30_000}})
    assert isinstance(_parse({"live_ops": [wide]}), Spec)
    big = {"live_ops": [_op(call={"path": ["v1"], "query": {"pad": "é" * 33_000}})]}
    size = len(mapped.canonical(big).encode())
    found = _parse(big)
    assert isinstance(found, list)
    assert found == [SpecRefusal("live_ops", "spec_size", str(size))]
    assert spec.sentence(found[0]) == (
        f"live_ops: a mapped spec holds at most 64 KiB of canonical JSON ({size} bytes)."
    )


def test_a_database_spec_sent_to_a_mapped_source_names_live_ops() -> None:
    found = _parse(EVENTS)
    assert isinstance(found, list)
    assert [(r.field, r.rule) for r in found] == [
        ("cards", "mapped_spec"),
        ("description", "mapped_spec"),
        ("operations", "mapped_spec"),
    ]
    assert spec.sentence(found[-1]) == (
        "operations: a mapped source's spec holds only `live_ops`, the live profile's operations."
    )


def test_an_approval_parses_the_stored_spec_from_its_objects() -> None:
    assert ENGINES["mapped"].spec_input is engine.spec_input
    parsed = _spec({"live_ops": [_search(), OP]}, attest_read_posts=["find_issues"])
    # The stored rows give the same spec back.
    cur = SimpleNamespace(org="acme", namespace="team", source_name="status")
    rows = spec_store.pending_rows(cur, parsed, actor="admin", now=NOW)  # type: ignore[arg-type]
    back = spec_store.spec_of(rows, namespace="team", name="status")
    assert back is not None
    assert (back.digest, back.operations) == (parsed.digest, parsed.operations)
    # The set an approval parses again holds the objects, the stored POSTs attested.
    again, attested = engine.spec_input(back)
    assert again == {"live_ops": [_search(), OP]}
    assert attested == ("find_issues",)
    assert _spec(again, attest_read_posts=attested) == parsed


def test_a_clickhouse_spec_is_unchanged() -> None:
    parsed = spec.parse_spec(EVENTS, namespace="ns", source_name="events", limits=Limits(), now=NOW)
    assert isinstance(parsed, Spec)
    form = spec.canonical(parsed)
    for op in form["operations"]:
        assert "credential_mode" not in op and "live_op" not in op
    assert all(o.credential_mode is None for o in parsed.operations.values())


def test_a_clickhouse_spec_takes_no_mapped_field() -> None:
    raw = copy.deepcopy(EVENTS)
    raw["operations"][0] |= {"credential_mode": "service", "live_op": OP}
    found = spec.parse_spec(raw, namespace="ns", source_name="events", limits=Limits(), now=NOW)
    assert isinstance(found, list)
    assert [(r.field, r.rule, r.detail) for r in found] == [
        ("operations[0].live_op", "attest", "live_op"),
        ("operations[0].credential_mode", "attest", "credential_mode"),
    ]
    assert spec.sentence(found[0]) == "operations[0].live_op: only a mapped source takes live_op."


def test_the_diff_reads_the_mode_and_the_object_first() -> None:
    before = _spec({"live_ops": [OP]})
    after = _spec({"live_ops": [_op(credential_mode="connected", golden={"id": "web"})]})
    [change] = spec.spec_diff(before, after).changes
    assert change.fields[:2] == ("credential_mode", "live_op")


def test_digest_covers_the_object_as_written() -> None:
    first = _spec({"live_ops": [OP]})
    reordered = _spec({"live_ops": [dict(reversed(list(OP.items())))]})
    assert first.digest == reordered.digest
    assert first.digest != _spec({"live_ops": [_op(deadline_s=6)]}).digest
    assert first.operations["service_status"].body["sha256"] == mapped.op_sha256(OP)
