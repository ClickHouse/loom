"""The two keys any answer served over HTTP can carry, as the tests of the SDK's commands
add them to a scripted answer, and the lines a text command prints for them on standard
error."""

from __future__ import annotations

import json
from typing import Any

import pytest

# Names no command sends: a command prints them only as its answer's notes.
NOTED: dict[str, Any] = {"ignored_args": ["zz_field"], "degraded": ["zz_part"]}
NOTES = "not applied by the server: zz_field\ndegraded: zz_part\n"


class _Answer:
    """A handler's answer with more keys, as the wire carries it."""

    def __init__(self, body: dict[str, Any]) -> None:
        self.body = body

    def model_dump_json(self) -> str:
        return json.dumps(self.body)


def noted(
    monkeypatch: pytest.MonkeyPatch,
    handlers: dict[str, Any],
    op: str,
    keys: dict[str, Any] = NOTED,
) -> None:
    """Make the answer of `op` carry `keys` beside its fields. `handlers` is the table a
    test file of the skill commands serves its ops from: the op's model and handler."""
    model, handler = handlers[op]

    async def answered(input: Any) -> _Answer:
        answer = await handler(input)
        return _Answer({**json.loads(answer.model_dump_json()), **keys})

    monkeypatch.setitem(handlers, op, (model, answered))
