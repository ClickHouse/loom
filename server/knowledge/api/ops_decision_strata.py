"""The `knowledge.suites.decision_sample` operation declaration; its wire models are in
`models_decision_strata`."""

from __future__ import annotations

from server.knowledge.api.models_decision_strata import DecisionSampleInput, DecisionSampleOutput
from server.knowledge.app.decision_strata import handle_decision_sample, sample_audit_subject
from server.operations.base import Operation, Role

# Admin, as every suite op that reads a suite back: the measurement owner draws, reads and
# closes the sample.
knowledge_suites_decision_sample = Operation(
    name="knowledge.suites.decision_sample",
    maturity="experimental",
    input_model=DecisionSampleInput,
    output_model=DecisionSampleOutput,
    handler=handle_decision_sample,
    # A repeated draw draws a second task, which is refused while the first is open.
    idempotent=False,
    required_role=Role.ADMIN,
    audit=True,
    audit_subject=sample_audit_subject,
)

OPERATIONS = [knowledge_suites_decision_sample]
