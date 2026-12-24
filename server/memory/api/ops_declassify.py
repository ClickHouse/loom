"""Operations over the wire models in `server.memory.api.models_declassify`."""

from __future__ import annotations

from server.memory.api.models_declassify import (
    GovernanceDeclassifyInput,
    GovernanceDeclassifyOutput,
    GovernanceLabelledListInput,
    GovernanceLabelledListOutput,
)
from server.memory.app.declassify import handle_governance_declassify
from server.memory.app.labelled_list import handle_governance_labelled_list
from server.operations.base import Operation, Role

# A person's decision on the dashboard or the CLI. The transport checks viewer on the
# target; the handler checks the declassify role of each dropped namespace and writes
# its own audit row for the rows it rewrote, also when a later row fails.
governance_declassify = Operation(
    name="governance.declassify",
    maturity="experimental",
    input_model=GovernanceDeclassifyInput,
    output_model=GovernanceDeclassifyOutput,
    handler=handle_governance_declassify,
    idempotent=False,
    required_role=Role.VIEWER,
    audit=False,
    writes=True,
    client_timeout_s=120,
)

governance_labelled_list = Operation(
    name="governance.labelled_list",
    maturity="experimental",
    input_model=GovernanceLabelledListInput,
    output_model=GovernanceLabelledListOutput,
    handler=handle_governance_labelled_list,
    idempotent=True,
    required_role=Role.VIEWER,
    audit=False,
)

OPERATIONS: list[Operation] = [governance_declassify, governance_labelled_list]
