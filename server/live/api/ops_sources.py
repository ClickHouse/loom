"""A namespace admin's live source registration; no credential is returned."""

from server.live.api.models_sources import (
    LiveSourceAddInput,
    LiveSourceCheckInput,
    LiveSourceListInput,
    LiveSourceListOutput,
    LiveSourceRemoveInput,
    LiveSourceRemoveOutput,
    LiveSourceRotateInput,
    LiveSourceRow,
)
from server.live.app.sources import (
    audit_subject,
    handle_add,
    handle_check,
    handle_list,
    handle_remove,
    handle_rotate,
)
from server.operations.base import Operation, Role

live_source_add = Operation(
    name="live.source.add",
    maturity="experimental",
    input_model=LiveSourceAddInput,
    output_model=LiveSourceRow,
    handler=handle_add,
    idempotent=False,
    writes=True,
    required_role=Role.ADMIN,
    audit=True,
    audit_subject=audit_subject,
    # The checklist runs within `sources.CHECKLIST_S` (40 s), below this.
    client_timeout_s=60,
)
live_source_rotate = Operation(
    name="live.source.rotate",
    maturity="experimental",
    input_model=LiveSourceRotateInput,
    output_model=LiveSourceRow,
    handler=handle_rotate,
    idempotent=False,
    writes=True,
    required_role=Role.ADMIN,
    audit=True,
    audit_subject=audit_subject,
    client_timeout_s=60,
)
live_source_remove = Operation(
    name="live.source.remove",
    maturity="experimental",
    input_model=LiveSourceRemoveInput,
    output_model=LiveSourceRemoveOutput,
    handler=handle_remove,
    idempotent=False,
    writes=True,
    destructive=True,
    required_role=Role.ADMIN,
    audit=True,
    audit_subject=audit_subject,
)
live_source_list = Operation(
    name="live.source.list",
    maturity="experimental",
    input_model=LiveSourceListInput,
    output_model=LiveSourceListOutput,
    handler=handle_list,
    idempotent=True,
    required_role=Role.VIEWER,
)
live_source_check = Operation(
    name="live.source.check",
    maturity="experimental",
    input_model=LiveSourceCheckInput,
    output_model=LiveSourceRow,
    handler=handle_check,
    idempotent=False,
    # It writes the verdict: the check state, the items and when they ran.
    writes=True,
    required_role=Role.ADMIN,
    audit=True,
    audit_subject=audit_subject,
    client_timeout_s=60,
)
OPERATIONS = [
    live_source_add,
    live_source_rotate,
    live_source_remove,
    live_source_list,
    live_source_check,
]
