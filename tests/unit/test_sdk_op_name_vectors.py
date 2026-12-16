"""The shared op name vectors: `Agent.call` posts each name the table marks as sent to
`/v1/<op>` and refuses every other name with the row's text before anything reaches the
transport. `call_with_meta`, an Agent that runs the mentor brief and `ReferenceClient.call`
refuse the same way, a value that is not a text is refused, and every op the server
registers is a name the client sends."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest
from loom import Agent, _address
from loom.reference_client import ReferenceClient
from loom.transport import CallResult as WireResult

from server.core.paths import REPO_ROOT
from server.operations.registry import OPERATIONS_BY_NAME

# A missing file fails the suite: every client's check is held to this one file.
_FILE = REPO_ROOT / "sdk/testdata/op_name_vectors.json"
_VECTORS: list[dict[str, Any]] = json.loads(_FILE.read_text())["vectors"]
_BY_NAME = {vector["name"]: vector for vector in _VECTORS}
_NOT_REPEATED = "the op name given: not an op name a request can carry"


class _FakeTransport:
    """Records the path of every call that reaches it."""

    def __init__(self) -> None:
        self.paths: list[str] = []
        self.before_post = None

    async def post(
        self,
        op_path: str,
        payload: dict[str, Any],
        idempotency_key: str | None = None,
        *,
        timeout_s: float | None = None,
    ) -> dict[str, Any]:
        self.paths.append(op_path)
        return {}

    async def post_with_meta(
        self,
        op_path: str,
        payload: dict[str, Any],
        idempotency_key: str | None = None,
        *,
        timeout_s: float | None = None,
        retry: Any = None,
    ) -> WireResult:
        self.paths.append(op_path)
        return WireResult({}, 200, "rid", "", None, None, 1)

    async def aclose(self) -> None:
        return None

    async def close(self) -> None:
        return None

    def token_claims(self) -> None:
        return None


def _agent(**options: Any) -> tuple[Agent, _FakeTransport]:
    agent = Agent("acme", "support", "assistant", base_url="http://x", api_key="k", **options)
    transport = _FakeTransport()
    agent.transport = transport  # type: ignore[assignment]
    return agent, transport


def _refusal(error: BaseException, text: str) -> str | None:
    """What is wrong with `error` as the refusal of an op name, or None."""
    if type(error) is not ValueError:
        return f"raised {type(error).__name__}"
    if str(error) != text:
        return f"said {str(error)!r}"
    if error.__cause__ is not None or error.__context__ is not None:
        return "has a cause"
    return None


def test_the_table_has_the_form_every_reader_expects() -> None:
    assert len(_BY_NAME) == len(_VECTORS)
    for vector in _VECTORS:
        assert isinstance(vector["op"], str), vector["name"]
        assert set(vector) == (
            {"name", "op", "sent"} if vector["sent"] else {"name", "op", "sent", "text"}
        )
    # A table without rows of both outcomes would pass every reader's loop.
    assert {vector["sent"] for vector in _VECTORS} == {True, False}


async def test_agent_call_gives_each_vector_its_outcome() -> None:
    failures: list[str] = []
    for vector in _VECTORS:
        agent, transport = _agent()
        try:
            await agent.call(vector["op"], {})
        except Exception as e:  # noqa: BLE001 — a row's failure is named, the rest still run
            wrong = "raised" if vector["sent"] else _refusal(e, vector["text"])
            if wrong is None and transport.paths:
                wrong = "reached the transport"
        else:
            if not vector["sent"]:
                wrong = "was sent"
            else:
                wrong = None if transport.paths == ["/v1/" + vector["op"]] else "went elsewhere"
        if wrong is not None:
            failures.append(f"{vector['name']}: {wrong}")
    assert failures == []


async def test_call_with_meta_refuses_a_name_as_call_does() -> None:
    vector = _BY_NAME["space"]
    agent, transport = _agent()
    with pytest.raises(ValueError) as refused:
        await agent.call_with_meta(vector["op"], {})
    assert _refusal(refused.value, vector["text"]) is None
    assert transport.paths == []


async def test_a_refused_name_starts_no_mentor_brief() -> None:
    vector = _BY_NAME["slash"]
    agent, transport = _agent(mentor_brief=True)
    with pytest.raises(ValueError) as refused:
        await agent.call(vector["op"], {})
    assert _refusal(refused.value, vector["text"]) is None
    # A brief that had started would post from a task: give one its turns.
    for _ in range(3):
        await asyncio.sleep(0)
    assert agent._mentor_brief_task is None
    assert transport.paths == []


@pytest.mark.parametrize("value", [None, 7, b"memory.get"], ids=["none", "number", "bytes"])
async def test_a_value_that_is_not_a_text_is_refused(value: Any) -> None:
    for method in ("call", "call_with_meta"):
        agent, transport = _agent()
        with pytest.raises(ValueError) as refused:
            await getattr(agent, method)(value, {})
        assert _refusal(refused.value, _NOT_REPEATED) is None, method
        assert transport.paths == [], method


async def test_reference_client_answers_a_refused_name_as_a_failed_call() -> None:
    vector = _BY_NAME["slash"]
    transport = _FakeTransport()
    client = ReferenceClient("o", "ns", consumer="c", agent="ag", transport=transport)
    result = await client.call(vector["op"])
    assert (result.ok, result.code, result.error) == (False, "ValueError", vector["text"])
    assert result.op == vector["op"]
    assert client.failures_by_code == {"ValueError": 1}
    assert client.attempts == 1
    assert transport.paths == []


async def test_reference_client_raises_the_refusal_when_it_does_not_fail_soft() -> None:
    vector = _BY_NAME["slash"]
    transport = _FakeTransport()
    client = ReferenceClient(
        "o", "ns", consumer="c", agent="ag", transport=transport, fail_soft=False
    )
    with pytest.raises(ValueError) as refused:
        await client.call(vector["op"])
    assert _refusal(refused.value, vector["text"]) is None
    assert transport.paths == []


async def test_reference_client_sends_a_name_the_table_marks_as_sent() -> None:
    vector = _BY_NAME["not-in-the-generated-table"]
    transport = _FakeTransport()
    client = ReferenceClient("o", "ns", consumer="c", agent="ag", transport=transport)
    result = await client.call(vector["op"])
    assert result.ok
    assert transport.paths == ["/v1/" + vector["op"]]


def test_every_registered_op_is_a_name_the_client_sends() -> None:
    assert OPERATIONS_BY_NAME
    for name in OPERATIONS_BY_NAME:
        assert _address.op_path(name) == "/v1/" + name
