"""A call sends a finite Float32 value in a field a handler stores as sent in a Float32
column (`server.core.numbers.WireFloat`): the confidence of `memory.set`, of `memory.pin`
and of a `memory.bulk_set` entry, the weight of `memory.link`, and the confidence and
temporal confidence of each row a `namespace.restore` takes. A transport refuses an
infinity, a NaN or a finite number past a Float32's range there as it refuses any argument
that fails its op's model, before authorization, the idempotency replay and the handler. A
model the server builds itself takes the number it is given."""

from __future__ import annotations

import asyncio
import json
import math
import uuid
from typing import Any

import httpx
import pytest
from pydantic import BaseModel, ValidationError

from server.core.numbers import FLOAT32_MAX, FROM_THE_WIRE
from server.identity.api.models import _SnapshotLabelledRow, _SnapshotMemoryRow
from server.memory.api.models_bulk import _BulkSetEntry
from server.memory.api.models_crud import MemorySetInput
from server.memory.api.models_graph import MemoryLinkInput
from server.operations.base import Operation
from server.operations.registry import OPERATIONS_BY_NAME
from server.transport._common import validation_errors
from tests.unit.nesting_transports import IDENT, Transports, probe, wire

_NOT_FINITE = {"inf": math.inf, "-inf": -math.inf, "nan": math.nan}
# What a caller sends for one: a bare token or a literal past a float's range, which
# Python's JSON parser reads as the number, and the text pydantic reads as a float.
_SENT_NOT_FINITE = ["1e999", "-1e999", "Infinity", "-Infinity", "NaN", '"NaN"', '"Infinity"']
_REFUSED = {"type": "finite_number", "msg": "Input should be a finite number"}
# Finite numbers a Float32 column does not hold, as a caller sends them, and their refusal.
_PAST_FLOAT32 = {"1e39": 1e39, "-3.5e38": -3.5e38, "1e300": 1e300}
_REFUSED_RANGE = {"type": "float32_number", "msg": "Input should be a number a Float32 holds"}


def _row(**fields: Any) -> dict[str, Any]:
    """One memory row of a snapshot payload, with its required fields."""
    return {
        "memory_id": str(uuid.UUID(int=1)),
        "agent": "a",
        "user_id": "-",
        "session_id": "-",
        "run_id": "-",
        "memory_key": "k",
        "memory_type": "semantic",
        "value": '"v"',
        "confidence": 1.0,
        "source_trace": "",
        "pinned": False,
        **fields,
    }


def _restore(rows: str, **fields: Any) -> dict[str, Any]:
    """A `namespace.restore` of a snapshot holding one memory row under `rows`."""
    payload = {
        "snapshot_id": str(uuid.UUID(int=2)),
        "org": "o",
        "source_namespace": "n",
        "created_at": "2001-01-01T00:00:00",
        "memory_count": 1,
        "type_count": 0,
        "grant_count": 0,
        "audit_tail_count": 0,
        "include_embeddings": False,
        "memories": [],
        "types": [],
        "grants": [],
        "audit_tail": [],
        rows: [_row(**fields)],
    }
    return {"org": "o", "target_namespace": "t", "payload": payload}


# Each field: the op, the body that sends `number` in it, and where a refusal names it.
_FIELDS: dict[str, tuple[str, Any, list[str | int]]] = {
    "memory.set confidence": (
        "memory.set",
        lambda number: {**IDENT, "memory_key": "k", "value": "v", "confidence": number},
        ["confidence"],
    ),
    "memory.pin confidence": (
        "memory.pin",
        lambda number: {**IDENT, "memory_key": "k", "value": "v", "confidence": number},
        ["confidence"],
    ),
    "memory.bulk_set entry confidence": (
        "memory.bulk_set",
        lambda number: {
            **IDENT,
            "entries": [
                {"memory_key": "first", "value": "v"},
                {"memory_key": "second", "value": "v", "confidence": number},
            ],
        },
        ["entries", 1, "confidence"],
    ),
    "memory.link weight": (
        "memory.link",
        lambda number: {
            "org": "o",
            "namespace": "n",
            "from_key": "a",
            "to_key": "b",
            "weight": number,
        },
        ["weight"],
    ),
    "namespace.restore row confidence": (
        "namespace.restore",
        lambda number: _restore("memories", confidence=number),
        ["payload", "memories", 0, "confidence"],
    ),
    "namespace.restore row temporal_confidence": (
        "namespace.restore",
        lambda number: _restore("memories", temporal_confidence=number),
        ["payload", "memories", 0, "temporal_confidence"],
    ),
    "namespace.restore labelled row confidence": (
        "namespace.restore",
        lambda number: _restore("labelled_memories", confidence=number),
        ["payload", "labelled_memories", 0, "confidence"],
    ),
    "namespace.restore labelled row temporal_confidence": (
        "namespace.restore",
        lambda number: _restore("labelled_memories", temporal_confidence=number),
        ["payload", "labelled_memories", 0, "temporal_confidence"],
    ),
}


def _sent(body: dict[str, Any], loc: list[str | int]) -> Any:
    """The value `body` holds at `loc`."""
    value: Any = body
    for part in loc:
        value = value[part]
    return value


def _read(model: BaseModel, loc: list[str | int]) -> Any:
    """The value the validated `model` holds at `loc`."""
    value: Any = model
    for part in loc:
        value = value[part] if isinstance(part, int) else getattr(value, part)
    return value


@pytest.mark.parametrize("number", sorted(_NOT_FINITE))
@pytest.mark.parametrize("field", sorted(_FIELDS))
def test_a_calls_body_with_a_number_that_is_not_finite_fails_its_ops_model(
    field: str, number: str
) -> None:
    """Fails when an op's input model, validated as a transport validates a call's body,
    takes an infinity or a NaN in the field, or refuses it with another error than the
    one that names the field."""
    name, body, loc = _FIELDS[field]
    with pytest.raises(ValidationError) as refused:
        OPERATIONS_BY_NAME[name].input_model.model_validate(
            body(_NOT_FINITE[number]), context=FROM_THE_WIRE
        )
    assert validation_errors(refused.value) == [{**_REFUSED, "loc": loc}]


@pytest.mark.parametrize("number", sorted(_PAST_FLOAT32))
@pytest.mark.parametrize("field", sorted(_FIELDS))
def test_a_calls_body_with_a_number_past_a_float32s_range_fails_its_ops_model(
    field: str, number: str
) -> None:
    """Fails when an op's input model, validated as a transport validates a call's body,
    takes a finite number a Float32 column does not hold in the field, or refuses it with
    another error than the one that names the field."""
    name, body, loc = _FIELDS[field]
    with pytest.raises(ValidationError) as refused:
        OPERATIONS_BY_NAME[name].input_model.model_validate(
            body(_PAST_FLOAT32[number]), context=FROM_THE_WIRE
        )
    assert validation_errors(refused.value) == [{**_REFUSED_RANGE, "loc": loc}]


@pytest.mark.parametrize("number", [0, 1, 0.5, 7.5, -3.0, FLOAT32_MAX, -FLOAT32_MAX])
@pytest.mark.parametrize("field", sorted(_FIELDS))
def test_a_calls_body_with_a_finite_number_is_taken(field: str, number: float) -> None:
    """Fails when the field refuses a finite number a Float32 holds, the largest one
    included. One outside 0 to 1 is taken as one inside it is: whether a write refuses
    such a number is not decided here."""
    name, body, loc = _FIELDS[field]
    sent = body(number)
    taken = OPERATIONS_BY_NAME[name].input_model.model_validate(sent, context=FROM_THE_WIRE)
    assert _read(taken, loc) == _sent(sent, loc) == number


@pytest.mark.parametrize("number", sorted({**_NOT_FINITE, **_PAST_FLOAT32}))
def test_a_model_the_server_builds_takes_the_number_it_is_given(number: str) -> None:
    """Fails when the refusal is a constraint of the field, which every validation runs:
    a move, a revision and a snapshot build these models from a stored row, and carry
    the row's number as the row holds it."""
    given = {**_NOT_FINITE, **_PAST_FLOAT32}[number]

    def same(held: float) -> bool:
        return math.isnan(held) if math.isnan(given) else held == given

    built = MemorySetInput(**IDENT, memory_key="k", value="v", confidence=given)
    assert same(built.confidence)
    assert same(_BulkSetEntry(memory_key="k", value="v", confidence=given).confidence)
    link = MemoryLinkInput(org="o", namespace="n", from_key="a", to_key="b", weight=given)
    assert same(link.weight)
    for row in (_SnapshotMemoryRow, _SnapshotLabelledRow):
        served = row(**_row(confidence=given, temporal_confidence=given))
        assert same(served.confidence) and same(served.temporal_confidence)
    for name, body, loc in _FIELDS.values():
        assert same(_read(OPERATIONS_BY_NAME[name].input_model.model_validate(body(given)), loc))


class _Ran(BaseModel):
    ran: bool = True


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """`memory.set`'s input model behind both transports, with a handler that records
    the confidence it is handed."""
    handed: list[float] = []

    async def _run(inp: Any) -> _Ran:
        handed.append(inp.confidence)
        return _Ran()

    op = probe("test.wire_float_set", OPERATIONS_BY_NAME["memory.set"].input_model, _Ran, _run)
    return {"op": op, "handed": handed, "wired": wire(monkeypatch, [op])}


def _body(confidence: str) -> bytes:
    """A `memory.set` body with `confidence` written as the JSON text given."""
    rest = json.dumps({**IDENT, "memory_key": "k", "value": "v"})
    return f'{rest[:-1]}, "confidence": {confidence}}}'.encode()


def _mcp_frame(wired: Transports, op: Operation, body: bytes) -> dict[str, Any]:
    """The tool result of `POST /mcp` for a call whose arguments are `body`, sent as
    the bytes given."""
    frame = (
        b'{"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "loom_'
        + op.name.replace(".", "_").encode()
        + b'", "arguments": '
        + body
        + b"}}"
    )

    async def _post() -> httpx.Response:
        transport = httpx.ASGITransport(app=wired.app)
        async with httpx.AsyncClient(transport=transport) as client:
            return await client.post(
                "http://test/mcp", content=frame, headers={"Content-Type": "application/json"}
            )

    answered = asyncio.run(_post())
    assert answered.status_code == 200, answered.text
    return answered.json()["result"]  # type: ignore[no-any-return]


def _refused_by_both(env: dict[str, Any], confidence: str, refused: dict[str, str]) -> None:
    """`memory.set` over HTTP and over MCP answers `confidence` with the validation
    refusal `refused` naming the field: nothing ran and no idempotency hash was taken."""
    op, wired = env["op"], env["wired"]
    errors = [{**refused, "loc": ["confidence"]}]
    over_http = wired.post(op, _body(confidence), "refused-http")
    assert over_http.status_code == 422, over_http.text
    detail = over_http.json()["detail"]
    assert detail["code"] == "VALIDATION_FAILED" and detail["errors"] == errors, detail
    over_mcp = _mcp_frame(wired, op, _body(confidence))
    assert over_mcp["isError"] is True, over_mcp
    told = over_mcp["structuredContent"]
    assert told["code"] == "VALIDATION_FAILED" and told["errors"] == errors, told
    assert env["handed"] == [] and wired.hashed == []


@pytest.mark.parametrize("confidence", _SENT_NOT_FINITE)
def test_both_transports_refuse_a_confidence_that_is_not_finite_before_the_handler(
    env: dict[str, Any], confidence: str
) -> None:
    """Fails when `memory.set` over HTTP or MCP hands its handler a confidence sent as a
    literal past a float's range, a bare `Infinity` or `NaN`, or the text of one, or
    answers it with anything but the validation refusal that names the field."""
    _refused_by_both(env, confidence, _REFUSED)


@pytest.mark.parametrize("confidence", [*sorted(_PAST_FLOAT32), '"1e39"'])
def test_both_transports_refuse_a_confidence_past_a_float32s_range_before_the_handler(
    env: dict[str, Any], confidence: str
) -> None:
    """Fails when `memory.set` over HTTP or MCP hands its handler a finite confidence a
    Float32 column does not hold, sent as a number or as the text of one, or answers it
    with anything but the validation refusal that names the field."""
    _refused_by_both(env, confidence, _REFUSED_RANGE)


@pytest.mark.parametrize("confidence", ["0", "1", "0.5", "7.5"])
def test_both_transports_hand_the_handler_a_finite_confidence(
    env: dict[str, Any], confidence: str
) -> None:
    """Fails when a finite confidence, one above 1 included, does not reach the handler
    as sent over HTTP or MCP."""
    op, wired = env["op"], env["wired"]
    over_http = wired.post(op, _body(confidence))
    assert over_http.status_code == 200, over_http.text
    over_mcp = _mcp_frame(wired, op, _body(confidence))
    assert over_mcp["isError"] is False, over_mcp
    assert env["handed"] == [float(confidence), float(confidence)]
