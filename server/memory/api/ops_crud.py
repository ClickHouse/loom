"""Operations over the wire models in `server.memory.api.models_crud`."""

from __future__ import annotations

from server.memory.api.models_apply import MemoryApplyInput, MemoryApplyOutput
from server.memory.api.models_clean_up import MemoryCleanUpInput, MemoryCleanUpOutput
from server.memory.api.models_crud import (
    MemoryAmendInput,
    MemoryAmendOutput,
    MemoryApplyEverywhereInput,
    MemoryApplyEverywhereOutput,
    MemoryAutoRetirementsInput,
    MemoryAutoRetirementsOutput,
    MemoryClearInput,
    MemoryClearOutput,
    MemoryDeleteInput,
    MemoryDeleteOutput,
    MemoryDeleteVersionInput,
    MemoryDeleteVersionOutput,
    MemoryGetByIdInput,
    MemoryGetByIdOutput,
    MemoryGetInput,
    MemoryGetOutput,
    MemoryKeysInput,
    MemoryKeysOutput,
    MemoryListInput,
    MemoryListOutput,
    MemoryRedactInput,
    MemoryRedactOutput,
    MemoryRestoreInput,
    MemoryRestoreOutput,
    MemorySetInput,
    MemorySetOutput,
    MemoryStatusesInput,
    MemoryStatusesOutput,
    MemorySweepExpiredInput,
    MemorySweepExpiredOutput,
    MemoryTouchInput,
    MemoryTouchOutput,
    MemoryUnpinInput,
    MemoryUnpinOutput,
    MemoryUpdateByIdInput,
    MemoryUpdateByIdOutput,
    MemoryUpdateInput,
    MemoryUpdateOutput,
    MemoryVerifyInput,
    MemoryVerifyOutput,
)
from server.memory.api.models_labels import disclosure_sent, no_disclosure
from server.memory.api.models_readers import MemoryReadersInput, MemoryReadersOutput
from server.memory.app.amend import amend_audit_subject, handle_memory_amend
from server.memory.app.apply_everywhere import handle_memory_apply_everywhere
from server.memory.app.apply_ops import (
    apply_audit_subject,
    handle_memory_apply,
    handle_memory_sweep_expired,
)
from server.memory.app.auto_resolution import handle_memory_auto_retirements
from server.memory.app.clean_up import handle_memory_clean_up
from server.memory.app.curation import handle_memory_redact
from server.memory.app.handlers import (
    clear_audit_subject,
    delete_audit_subject,
    handle_memory_clear,
    handle_memory_delete_op,
    handle_memory_delete_version,
    handle_memory_get_by_id_op,
    handle_memory_get_op,
    handle_memory_pin_op,
    handle_memory_touch,
    handle_memory_unpin,
)
from server.memory.app.memory_readers import (
    handle_memory_grant,
    handle_memory_revoke,
    readers_audit_subject,
)
from server.memory.app.query import (
    handle_memory_keys,
    handle_memory_list_op,
    handle_memory_statuses,
)
from server.memory.app.read_receipts import (
    memory_list_items,
    records_receipts,
    records_write_check,
)
from server.memory.app.restore import handle_memory_restore
from server.memory.app.update import handle_memory_update, handle_memory_update_by_id
from server.memory.app.verify import handle_memory_verify, verify_audit_subject
from server.memory.app.write import handle_memory_set_op
from server.operations.base import PUBLISHER_WAIT_TIMEOUT_S, Operation, Role
from server.operations.reply_shape import OFFSET, ReplyShape

# ============================================================
# Operation declarations
# ============================================================

memory_get = Operation(
    name="memory.get",
    input_model=MemoryGetInput,
    output_model=MemoryGetOutput,
    handler=records_receipts()(handle_memory_get_op),
    idempotent=True,
    required_role=Role.VIEWER,
    audit=False,
)

memory_set = Operation(
    name="memory.set",
    session_content=True,
    input_model=MemorySetInput,
    output_model=MemorySetOutput,
    handler=records_write_check(handle_memory_set_op),
    idempotent=True,  # idempotent on (identity tuple, memory_key)
    required_role=Role.WRITER,
    stores_content=True,
    contract=2,
    audit=False,
    # A removed field: served and named in `ignored_args`, never refused as a misspelled
    # `wait_for_verdict`.
    discarded_args=frozenset({"await_verdict"}),
    # A disclosure is a person's decision, made in the dashboard.
    person_fields=disclosure_sent,
    # A call that names `disclosure` keeps no stored answer: its handler alone decides a
    # disclosure, so a keyed call sent again is decided again, the preview and the confirm
    # alike. Any other call keeps its answer.
    keeps_answer=no_disclosure,
)

memory_pin = Operation(
    name="memory.pin",
    maturity="experimental",
    input_model=MemorySetInput,  # reuses set's input shape
    output_model=MemorySetOutput,
    handler=records_write_check(handle_memory_pin_op),
    idempotent=True,
    required_role=Role.WRITER,
    stores_content=True,
    audit=False,
    discarded_args=memory_set.discarded_args,
)

memory_unpin = Operation(
    name="memory.unpin",
    maturity="experimental",
    input_model=MemoryUnpinInput,
    output_model=MemoryUnpinOutput,
    handler=handle_memory_unpin,
    idempotent=True,
    # Removing a write-time invariant is the privileged direction, like
    # memory.unlock.
    required_role=Role.ADMIN,
    audit=True,
)

memory_delete = Operation(
    name="memory.delete",
    input_model=MemoryDeleteInput,
    output_model=MemoryDeleteOutput,
    handler=handle_memory_delete_op,
    idempotent=True,
    required_role=Role.WRITER,
    audit=True,  # delete is auditable
    audit_subject=delete_audit_subject,
)

memory_delete_version = Operation(
    name="memory.delete_version",
    maturity="experimental",
    input_model=MemoryDeleteVersionInput,
    output_model=MemoryDeleteVersionOutput,
    handler=handle_memory_delete_version,
    idempotent=True,
    required_role=Role.WRITER,
    audit=True,
)

memory_restore = Operation(
    name="memory.restore",
    input_model=MemoryRestoreInput,
    output_model=MemoryRestoreOutput,
    handler=handle_memory_restore,
    idempotent=True,
    required_role=Role.WRITER,
    audit=True,
)

memory_clear = Operation(
    name="memory.clear",
    input_model=MemoryClearInput,
    output_model=MemoryClearOutput,
    handler=handle_memory_clear,
    idempotent=True,  # second clear on already-tombstoned is a no-op
    required_role=Role.ADMIN,
    audit=True,
    audit_subject=clear_audit_subject,
)

memory_list = Operation(
    name="memory.list",
    input_model=MemoryListInput,
    output_model=MemoryListOutput,
    handler=records_receipts(memory_list_items)(handle_memory_list_op),
    idempotent=True,
    required_role=Role.VIEWER,
    audit=False,
    reply_shape=ReplyShape(
        kind="items",
        paths=("entries",),
        resume=OFFSET,
        spare=("private_entries", "private_total", "private_namespace"),
    ),
)

memory_keys = Operation(
    name="memory.keys",
    maturity="experimental",
    input_model=MemoryKeysInput,
    output_model=MemoryKeysOutput,
    handler=handle_memory_keys,
    idempotent=True,
    required_role=Role.VIEWER,
    audit=False,
)

memory_touch = Operation(
    name="memory.touch",
    maturity="experimental",
    input_model=MemoryTouchInput,
    output_model=MemoryTouchOutput,
    handler=handle_memory_touch,
    idempotent=False,  # writes a new version each call
    required_role=Role.WRITER,
    audit=False,
)


memory_apply = Operation(
    name="memory.apply",
    maturity="experimental",
    input_model=MemoryApplyInput,
    output_model=MemoryApplyOutput,
    handler=handle_memory_apply,
    # An enforcing call names each row at the version its preview showed, so a repeat
    # finds every row moved, gone or already as asked and writes nothing; with the same
    # idempotency key it answers the stored result.
    idempotent=True,
    required_role=Role.WRITER,
    # A wide write is exactly what an audit wants to see: the keys or rows it named
    # and its reason's hash.
    audit=True,
    audit_subject=apply_audit_subject,
)


memory_sweep_expired = Operation(
    name="memory.sweep_expired",
    maturity="experimental",
    input_model=MemorySweepExpiredInput,
    output_model=MemorySweepExpiredOutput,
    handler=handle_memory_sweep_expired,
    idempotent=True,  # a second pass finds nothing left to do
    required_role=Role.ADMIN,
    audit=True,
)

memory_get_by_id = Operation(
    name="memory.get_by_id",
    input_model=MemoryGetByIdInput,
    output_model=MemoryGetByIdOutput,
    handler=records_receipts()(handle_memory_get_by_id_op),
    idempotent=True,
    required_role=Role.VIEWER,
    audit=False,
    row_scoped=True,  # The handler authorizes the row's namespace
)

memory_update_by_id = Operation(
    name="memory.update_by_id",
    input_model=MemoryUpdateByIdInput,
    output_model=MemoryUpdateByIdOutput,
    handler=handle_memory_update_by_id,
    idempotent=True,
    required_role=Role.WRITER,
    audit=False,  # The handler writes the hash-only row, in the row's namespace
    row_scoped=True,  # The handler authorizes the row's namespace
    # A disclosure is a person's decision, made in the dashboard.
    person_fields=disclosure_sent,
    # A call that names `disclosure` keeps no stored answer: its handler alone decides a
    # disclosure, as it alone reads the row for the caller, so a keyed call sent again is
    # decided again, the preview and the confirm alike. Any other call keeps its answer.
    keeps_answer=no_disclosure,
)

memory_apply_everywhere = Operation(
    name="memory.apply_everywhere",
    maturity="experimental",
    input_model=MemoryApplyEverywhereInput,
    output_model=MemoryApplyEverywhereOutput,
    handler=handle_memory_apply_everywhere,
    idempotent=True,  # a repeat answers not_scoped or nothing_to_undo
    required_role=Role.WRITER,
    audit=False,  # The revision writes the hash-only row, in the row's namespace
    row_scoped=True,  # The handler authorizes the row's namespace
)

memory_update = Operation(
    name="memory.update",
    input_model=MemoryUpdateInput,
    output_model=MemoryUpdateOutput,
    handler=handle_memory_update,
    idempotent=False,
    required_role=Role.WRITER,
    audit=False,  # The handler writes the hash-only row
)

memory_amend = Operation(
    name="memory.amend",
    maturity="experimental",
    input_model=MemoryAmendInput,
    output_model=MemoryAmendOutput,
    handler=handle_memory_amend,
    # A repeat writes a second pair of versions.
    idempotent=False,
    required_role=Role.WRITER,
    audit=True,
    # The key, the span, the reason and both versions: never the text.
    audit_subject=amend_audit_subject,
)

memory_redact = Operation(
    name="memory.redact",
    maturity="experimental",
    input_model=MemoryRedactInput,
    output_model=MemoryRedactOutput,
    handler=handle_memory_redact,
    idempotent=True,
    required_role=Role.ADMIN,
    audit=True,
    row_scoped=True,  # The handler authorizes the row's namespace
    client_timeout_s=PUBLISHER_WAIT_TIMEOUT_S,
)


memory_verify = Operation(
    name="memory.verify",
    input_model=MemoryVerifyInput,
    output_model=MemoryVerifyOutput,
    handler=handle_memory_verify,
    idempotent=True,
    required_role=Role.WRITER,
    # An attestation is a statement about truth made by a named actor —
    # the audit row is the record of who said so.
    audit=True,
    audit_subject=verify_audit_subject,
    # A transport may fill `namespace` on a call by memory_id, so the transport
    # authorizes none; the handler authorizes the named namespace for a key and the
    # id's own namespace for an id. `row_scoped` admits a token scoped to namespaces
    # on its best namespace role, which has no namespace to show the transport.
    skip_namespace_authz=True,
    row_scoped=True,
)


memory_statuses = Operation(
    name="memory.statuses",
    maturity="experimental",
    input_model=MemoryStatusesInput,
    output_model=MemoryStatusesOutput,
    handler=handle_memory_statuses,
    idempotent=True,
    required_role=Role.VIEWER,
    audit=False,
)


memory_auto_retirements = Operation(
    name="memory.auto_retirements",
    maturity="experimental",
    input_model=MemoryAutoRetirementsInput,
    output_model=MemoryAutoRetirementsOutput,
    handler=handle_memory_auto_retirements,
    idempotent=True,
    required_role=Role.VIEWER,
    audit=False,
)


memory_grant = Operation(
    name="memory.grant",
    input_model=MemoryReadersInput,
    output_model=MemoryReadersOutput,
    handler=handle_memory_grant,
    idempotent=True,
    required_role=Role.WRITER,
    audit=True,
    audit_subject=readers_audit_subject,
)

memory_revoke = Operation(
    name="memory.revoke",
    input_model=MemoryReadersInput,
    output_model=MemoryReadersOutput,
    handler=handle_memory_revoke,
    idempotent=True,
    required_role=Role.WRITER,
    audit=True,
    audit_subject=readers_audit_subject,
)


memory_clean_up = Operation(
    name="memory.clean_up",
    maturity="experimental",
    input_model=MemoryCleanUpInput,
    output_model=MemoryCleanUpOutput,
    handler=handle_memory_clean_up,
    idempotent=True,
    required_role=Role.VIEWER,
    audit=False,
)
