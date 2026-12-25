"""The Python SDK sends and parses every field of every op with a contract.

`sdk/testdata/stable_op_vectors.json` holds, per pinned op, one request per input field and
one answer holding every output field (`scripts/codegen/contract_vectors.py`). Each request
goes through the generated `agent.client.<group>.<method>` and must reach the server as
the body beside the Agent's identity, and the answer must come back as sent. The
TypeScript, Ruby, Rust and Go suites read the same file.
"""

from __future__ import annotations

import functools
import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from loom import Agent
from loom.ops import OPS

from scripts.codegen.contract_vectors import TARGET, build

VECTORS = Path(__file__).resolve().parents[2] / "sdk" / "testdata" / "stable_op_vectors.json"
# The identity and session keys the Agent adds to every call.
STAMPED = frozenset({"org", "namespace", "agent", "user_id", "session_id", "run_id", "consumer"})


def _ops() -> list[dict[str, Any]]:
    return list(json.loads(VECTORS.read_text(encoding="utf-8"))["ops"])


def test_the_file_is_current() -> None:
    assert TARGET.is_current(build()), "run python scripts/codegen/contract_vectors.py"


def test_the_file_holds_every_pinned_op_of_the_sdk() -> None:
    ops = {vector["op"]: vector["contract"] for vector in _ops()}
    assert ops == {name: spec.contract for name, spec in OPS.items() if spec.contract}


def _method(agent: Agent, op: str) -> Any:
    group, _, method = op.partition(".")
    return getattr(getattr(agent.client, group), method.replace(".", "_"))


@pytest.mark.parametrize("vector", _ops(), ids=lambda vector: str(vector["op"]))
async def test_each_request_is_sent_and_the_answer_parsed(
    monkeypatch: pytest.MonkeyPatch, vector: dict[str, Any]
) -> None:
    sent: list[dict[str, Any]] = []

    def handle(request: httpx.Request) -> httpx.Response:
        sent.append(json.loads(request.content))
        return httpx.Response(200, json=vector["response"])

    transport = httpx.MockTransport(handle)
    monkeypatch.setattr(
        httpx, "AsyncClient", functools.partial(httpx.AsyncClient, transport=transport)
    )
    async with Agent("acme", "team", "vectors", base_url="http://loom.test", api_key="k") as agent:
        call = _method(agent, vector["op"])
        for request in vector["requests"]:
            answer = await call(dict(request["body"]))
            body = {k: v for k, v in sent[-1].items() if k not in STAMPED}
            assert body == request["body"], (vector["op"], request["field"])
            assert answer == vector["response"], (vector["op"], request["field"])
    assert len(sent) == len(vector["requests"])
