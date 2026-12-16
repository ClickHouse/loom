"""Operations over the wire models in `server.memory.api.models_kinds`: the record ops of
the kinds of development knowledge other than a decision (`decision.record`)."""

from __future__ import annotations

from server.memory.api.models_kinds import (
    HypothesisRecordInput,
    HypothesisRecordOutput,
    RequirementRecordInput,
    RequirementRecordOutput,
)
from server.memory.app.kind_records import handle_hypothesis_record, handle_requirement_record
from server.operations.base import Operation, Role

hypothesis_record = Operation(
    name="hypothesis.record",
    maturity="experimental",
    input_model=HypothesisRecordInput,
    output_model=HypothesisRecordOutput,
    handler=handle_hypothesis_record,
    # The same key restates the writer's record; the record plane is versioned.
    idempotent=True,
    required_role=Role.WRITER,
    audit=True,
    # A coding plugin records what its person stated in the session, as decision.record.
    session_content=True,
)

requirement_record = Operation(
    name="requirement.record",
    maturity="experimental",
    input_model=RequirementRecordInput,
    output_model=RequirementRecordOutput,
    handler=handle_requirement_record,
    idempotent=True,
    required_role=Role.WRITER,
    audit=True,
    session_content=True,
)

OPERATIONS: list[Operation] = [hypothesis_record, requirement_record]
