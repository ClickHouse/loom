"""The `run.revision_runs` operation declaration; its wire models are in `models_revision`."""

from __future__ import annotations

from server.operations.base import Operation, Role
from server.tasks.api.models_revision import RunRevisionRunsInput, RunRevisionRunsOutput
from server.tasks.app.revision_runs import handle_run_revision_runs

run_revision_runs = Operation(
    name="run.revision_runs",
    maturity="experimental",
    input_model=RunRevisionRunsInput,
    output_model=RunRevisionRunsOutput,
    handler=handle_run_revision_runs,
    idempotent=True,
    required_role=Role.VIEWER,
    audit=False,
)

OPERATIONS: list[Operation] = [run_revision_runs]
