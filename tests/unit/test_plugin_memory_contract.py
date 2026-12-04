"""The test cost hooks send requests, and read a reply, that the memory wire models serve."""

import json
from pathlib import Path

from server.memory.api.models_crud import MemoryGetInput, MemoryGetOutput, MemorySetInput
from server.memory.domain.provenance import source_class_for
from server.operations import read_projection

_WIRE = (
    Path(__file__).resolve().parents[2]
    / "integrations/claude-code-plugin/tests/fixtures/test-cost-wire.json"
)


def test_test_cost_requests_and_reply_match_the_memory_wire_models():
    """The plugin's tests hold the hooks to the fixture. A field the server renames fails
    here: the hook would get a refusal or an empty field, print no line and store nothing."""
    wire = json.loads(_WIRE.read_text())
    get, put = wire["requests"]["memory.get"], wire["requests"]["memory.set"]
    reply = wire["responses"]["memory.get"]

    assert get.keys() <= MemoryGetInput.model_fields.keys()
    asked = MemoryGetInput.model_validate(get)
    # The projection the handler resolves: a field name the reply does not have is refused.
    served = read_projection.resolve(
        MemoryGetOutput, asked.fields, always=read_projection.GET_ALWAYS
    )
    assert served is not None and reply.keys() <= served
    row = MemoryGetOutput.model_validate(reply)
    assert row.found and row.value == put["value"]

    assert put.keys() <= MemorySetInput.model_fields.keys()
    stored = MemorySetInput.model_validate(put)
    # The row names no file to the server: an empty list, where an unset one is detected.
    assert stored.files == []
    # A class a request body may declare.
    assert source_class_for(default="asserted", requested=stored.source_class) == "external"
