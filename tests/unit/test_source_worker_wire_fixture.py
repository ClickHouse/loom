"""The wire fixture the worker package's tests read is the turn ops' own schemas, and
the worker waits for a batch as long as its op declares.

The worker package never imports the server, so its tests validate what the sync engine
sends against `source_worker/tests/fixtures/worker_ops.json`: the JSON Schema of each
op's input and output, without titles and descriptions. This test fails when that file
differs from the op models. Regenerate it for an intended change to an op:
``LOOM_UPDATE_WORKER_OPS_FIXTURE=1 python -m pytest tests/unit/test_source_worker_wire_fixture.py``.
"""

from __future__ import annotations

import importlib
import json
import os
from pathlib import Path
from typing import Any

import pytest

from server.knowledge.api.ops_source_worker import (
    OPERATIONS,
    knowledge_source_worker_put_batch,
)

_WORKER = Path(__file__).parents[2] / "source_worker"
_FIXTURE = _WORKER / "tests" / "fixtures" / "worker_ops.json"


def _wire(schema: Any) -> Any:
    """`schema` without its prose: a schema's `title` and `description` are strings, and
    a property of either name is an object."""
    if isinstance(schema, list):
        return [_wire(item) for item in schema]
    if not isinstance(schema, dict):
        return schema
    return {
        key: _wire(value)
        for key, value in schema.items()
        if not (key in ("title", "description") and isinstance(value, str))
    }


def _schemas() -> str:
    schemas = {
        op.name: {
            "input": _wire(op.input_model.model_json_schema()),
            "output": _wire(op.output_model.model_json_schema()),
        }
        for op in OPERATIONS
    }
    return json.dumps(schemas, indent=2, sort_keys=True) + "\n"


def test_the_worker_wire_fixture_is_the_turn_ops_schemas() -> None:
    expected = _schemas()
    if os.environ.get("LOOM_UPDATE_WORKER_OPS_FIXTURE") == "1":
        _FIXTURE.write_text(expected)
    assert _FIXTURE.read_text() == expected, (
        "source_worker/tests/fixtures/worker_ops.json differs from the turn ops' models; "
        "regenerate it with LOOM_UPDATE_WORKER_OPS_FIXTURE=1"
    )


def test_the_worker_waits_for_a_batch_as_long_as_its_op_declares(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the worker's client cuts a put_batch short of the op's own bound: the
    batch would be sent again while its first call still runs, and a batch that always
    takes that long would never be answered."""
    monkeypatch.syspath_prepend(str(_WORKER))
    client = importlib.import_module("loom_source_worker.loom_client")
    assert client.BATCH_TIMEOUT_S == knowledge_source_worker_put_batch.client_timeout_s
