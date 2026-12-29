"""Every content read (`Operation.returns_content`) takes `audience` and echoes it, from
the one pair of fields in `server.core.read_envelope`, and no other op does, so an op
that answers content cannot skip the audience by declaring a field of its own."""

from __future__ import annotations

from server.core.read_envelope import AudienceEcho, AudienceInput
from server.operations.content import field_key, returns_content
from server.operations.registry import ALL_OPERATIONS

_INPUT = "server.core.read_envelope:AudienceInput.audience"
_ECHO = "server.core.read_envelope:AudienceEcho.audience"
# Ops whose own `audience` field is for another purpose.
_OWN_FIELD = {
    "help.get": "the documentation's reader: a person or an agent",
    "knowledge.access.explain": "the group audience a bot's read is explained under",
    "tracker.source.set_audience": "the audience values a restricted tracker serves",
    "ops.capabilities": "whether this server enforces the audience",
}


def test_every_content_read_takes_and_echoes_the_audience() -> None:
    for op in ALL_OPERATIONS:
        if not returns_content(op):
            continue
        assert issubclass(op.input_model, AudienceInput), op.name
        assert issubclass(op.output_model, AudienceEcho), op.name
        assert field_key(op.input_model, "audience") == _INPUT, op.name
        assert field_key(op.output_model, "audience") == _ECHO, op.name


def test_no_other_op_takes_the_audience() -> None:
    others = {
        op.name
        for op in ALL_OPERATIONS
        if not returns_content(op)
        and (
            "audience" in op.input_model.model_fields or "audience" in op.output_model.model_fields
        )
    }
    assert others == set(_OWN_FIELD)


def test_the_echo_is_left_out_when_no_audience_was_sent() -> None:
    assert AudienceEcho().model_dump() == {}
    assert AudienceEcho(audience="group:g").model_dump() == {"audience": "group:g"}
