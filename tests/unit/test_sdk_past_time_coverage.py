"""A request that asks an op for another time is answered with a coverage block, or the
client raises: a server that did not read the time field served today's state."""

from __future__ import annotations

import asyncio
from typing import Any

import httpx
import pytest
from loom import PastTimeNotAnswered
from loom.ops import PAST_TIME_OPS
from loom.transport import Transport

COVERAGE = {"clock": "record", "complete": True, "summary": "As recorded."}


def _post(op: str, payload: dict[str, Any], answer: dict[str, Any]) -> dict[str, Any]:
    async def call() -> dict[str, Any]:
        t = Transport("http://loom.test", retry={"max_attempts": 1})
        t._client = httpx.AsyncClient(
            transport=httpx.MockTransport(
                lambda _req: httpx.Response(200, json=answer, headers={"X-Request-Id": "rid-1"})
            ),
            base_url="http://loom.test",
        )
        try:
            return await t.post(f"/v1/{op}", payload)
        finally:
            await t.close()

    return asyncio.run(call())


@pytest.mark.parametrize(
    ("op", "field", "value"),
    [
        ("memory.get", "known_as_of", "2030-01-01T00:00:00Z"),
        ("memory.get", "as_of", "2030-01-01T00:00:00Z"),
        ("memory.get", "version", 7),
        ("memory.get_by_id", "known_as_of", "2030-01-01T00:00:00Z"),
        ("memory.bulk_get", "as_of", "2030-01-01T00:00:00Z"),
    ],
)
def test_client_raises_when_coverage_missing(op: str, field: str, value: Any) -> None:
    """An older build serves today's row for a request with a time field and names the
    field in `ignored_args`. The client does not hand that answer to the caller."""
    today = {"found": True, "value": "today's text", "ignored_args": [field]}
    with pytest.raises(PastTimeNotAnswered) as raised:
        _post(op, {"memory_key": "k", field: value}, today)
    assert raised.value.fields == (field,)
    assert raised.value.request_id == "rid-1"
    assert raised.value.retryable is True and raised.value.category == "dependency"
    assert field in str(raised.value) and "coverage" in str(raised.value)


def test_an_answer_with_coverage_is_returned() -> None:
    answer = {"found": False, "verdict": "no_recorded_assertion", "coverage": COVERAGE}
    asked = {"memory_key": "k", "known_as_of": "2030-01-01T00:00:00Z"}
    assert _post("memory.get", asked, answer) == answer


@pytest.mark.parametrize(
    ("op", "payload"),
    [
        # no time field: today's read carries no coverage
        ("memory.get", {"memory_key": "k"}),
        ("memory.get", {"memory_key": "k", "known_as_of": None, "version": None}),
        # an op whose answer has no coverage block keeps its `as_of`
        ("memory.list", {"as_of": "2030-01-01T00:00:00Z"}),
        ("memory.search", {"query": "q", "as_of": "2030-01-01T00:00:00Z"}),
    ],
)
def test_op_without_coverage_does_not_raise(op: str, payload: dict[str, Any]) -> None:
    assert _post(op, payload, {"found": True}) == {"found": True}


def test_the_table_lists_the_ops_whose_answer_carries_the_block() -> None:
    """The block is found by its type: `knowledge.get`, `code.search` and `code.grep`
    answer a field named `coverage` of another type and are not checked."""
    from scripts.codegen.common import past_time_ops

    assert past_time_ops() == PAST_TIME_OPS
    assert PAST_TIME_OPS == {
        "memory.bulk_get": (("known_as_of", "as_of"), "coverage"),
        "memory.get": (("known_as_of", "as_of", "version"), "coverage"),
        "memory.get_by_id": (("known_as_of", "as_of"), "coverage"),
    }
