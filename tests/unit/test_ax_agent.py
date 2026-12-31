"""The AX example's step note: a write refused for declaring nothing after reading nothing
goes once more with `labels: []`, and a write no server refuses is never sent the field, so
the example runs on any 1.x SDK and server."""

from __future__ import annotations

import asyncio
import importlib.util
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
from loom.errors import ValidationError, from_response

AGENT = Path(__file__).resolve().parents[2] / "integrations" / "ax" / "agent.py"
UNDECLARED = {"code": "VALIDATION_FAILED", "reason": "derivation_required", "namespaces": []}


def _example() -> ModuleType:
    spec = importlib.util.spec_from_file_location("ax_agent", AGENT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _Agent:
    """Refuses each `memory.set` that sends no `labels` with `refusal`, when there is one."""

    def __init__(self, refusal: dict[str, Any] | None) -> None:
        self.refusal = refusal
        self.sent: list[dict[str, Any]] = []

    async def call(self, op: str, body: dict[str, Any]) -> dict[str, Any]:
        assert op == "memory.set"
        self.sent.append(body)
        if self.refusal is not None and "labels" not in body:
            raise from_response({"detail": self.refusal}, 422)
        return {"version": 1}


def test_a_step_note_declares_nothing_to_a_server_that_does_not_refuse_it() -> None:
    agent = _Agent(None)
    assert asyncio.run(_example().step(agent, 3)) is True
    assert agent.sent == [
        {"memory_key": "ax/fix-flaky-test/step-3", "value": "step 3 ran in the AX sandbox"}
    ]


def test_a_step_note_refused_for_declaring_nothing_goes_once_more_with_labels() -> None:
    agent = _Agent(UNDECLARED)
    assert asyncio.run(_example().step(agent, 1)) is False
    assert [body.get("labels") for body in agent.sent] == [None, []]
    assert agent.sent[1]["memory_key"] == "ax/fix-flaky-test/step-1"


@pytest.mark.parametrize(
    "named", [{"namespaces": ["r1"]}, {"setting": "label_person_writes"}], ids=str
)
def test_a_refusal_naming_what_it_rests_on_is_raised(named: dict[str, Any]) -> None:
    agent = _Agent({**UNDECLARED, **named})
    with pytest.raises(ValidationError):
        asyncio.run(_example().step(agent, 1))
    assert len(agent.sent) == 1
