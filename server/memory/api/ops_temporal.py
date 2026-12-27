"""Operations over the wire models in `server.memory.api.models_temporal`."""

from __future__ import annotations

from server.memory.api.models_temporal import (
    MemoryBacklinksInput,
    MemoryBacklinksOutput,
    MemoryChangesInput,
    MemoryChangesOutput,
    MemoryDigestsInput,
    MemoryDigestsOutput,
    MemoryHistoryInput,
    MemoryHistoryOutput,
    MemoryOutcomeInput,
    MemoryOutcomeOutput,
    MemoryOutcomeRunInput,
    MemoryOutcomeRunOutput,
    MemoryOutlineInput,
    MemoryOutlineOutput,
    MemoryRecallInput,
    MemoryRecallOutput,
    MemoryTimelineInput,
    MemoryTimelineOutput,
)
from server.memory.app.changes import handle_memory_changes
from server.memory.app.curation import (
    handle_memory_backlinks,
    handle_memory_digests,
    handle_memory_history,
    handle_memory_outline,
    handle_memory_timeline,
    history_resume,
)
from server.memory.app.ops import (
    handle_memory_outcome,
    handle_memory_outcome_run,
)
from server.memory.app.read_receipts import history_items, records_receipts, timeline_items
from server.memory.app.recall import handle_memory_recall
from server.memory.domain.read_receipts import RECEIPT_COVERAGE_MIGRATION
from server.operations.base import Operation, Role
from server.operations.reply_shape import TEXT_FIELDS, ReplyShape

# ============================================================
# Operation declarations
# ============================================================

memory_digests = Operation(
    name="memory.digests",
    input_model=MemoryDigestsInput,
    output_model=MemoryDigestsOutput,
    handler=handle_memory_digests,
    idempotent=True,
    required_role=Role.VIEWER,
    audit=False,
)

memory_outline = Operation(
    name="memory.outline",
    maturity="experimental",
    input_model=MemoryOutlineInput,
    output_model=MemoryOutlineOutput,
    handler=handle_memory_outline,
    idempotent=True,
    required_role=Role.VIEWER,
    audit=False,
)

memory_backlinks = Operation(
    name="memory.backlinks",
    maturity="experimental",
    input_model=MemoryBacklinksInput,
    output_model=MemoryBacklinksOutput,
    handler=handle_memory_backlinks,
    idempotent=True,
    required_role=Role.VIEWER,
    audit=False,
)

memory_history = Operation(
    name="memory.history",
    maturity="experimental",
    input_model=MemoryHistoryInput,
    output_model=MemoryHistoryOutput,
    handler=records_receipts(history_items, required_from=RECEIPT_COVERAGE_MIGRATION)(
        handle_memory_history
    ),
    idempotent=True,
    required_role=Role.VIEWER,
    audit=False,
    # Past its budget the oldest rows are cut first, then a decision's newest versions:
    # only the first page lists the versions, and a version too long alone is clipped in
    # its statement. The continuation, and `next_cursor`, read on below the last row kept,
    # or read the rows from the newest when the cut kept none. `limit` narrows the rows.
    reply_shape=ReplyShape(
        kind="items",
        paths=("decision_versions", "rows"),
        narrow=("limit",),
        resume=history_resume,
        clip=(*TEXT_FIELDS, "statement"),
        resume_field=("next_cursor", "cursor"),
    ),
)

memory_changes = Operation(
    name="memory.changes",
    maturity="experimental",
    input_model=MemoryChangesInput,
    output_model=MemoryChangesOutput,
    handler=handle_memory_changes,
    idempotent=True,
    required_role=Role.VIEWER,
    audit=False,
)


memory_recall = Operation(
    name="memory.recall",
    input_model=MemoryRecallInput,
    output_model=MemoryRecallOutput,
    handler=handle_memory_recall,
    idempotent=True,
    required_role=Role.VIEWER,
)


memory_timeline = Operation(
    name="memory.timeline",
    maturity="experimental",
    input_model=MemoryTimelineInput,
    output_model=MemoryTimelineOutput,
    handler=records_receipts(timeline_items, required_from=RECEIPT_COVERAGE_MIGRATION)(
        handle_memory_timeline
    ),
    idempotent=True,
    required_role=Role.VIEWER,
    audit=False,
)

memory_outcome = Operation(
    name="memory.outcome",
    maturity="experimental",
    input_model=MemoryOutcomeInput,
    output_model=MemoryOutcomeOutput,
    handler=handle_memory_outcome,
    idempotent=False,
    required_role=Role.WRITER,
    audit=True,
)

memory_outcome_run = Operation(
    name="memory.outcome_run",
    input_model=MemoryOutcomeRunInput,
    output_model=MemoryOutcomeRunOutput,
    handler=handle_memory_outcome_run,
    idempotent=False,
    required_role=Role.WRITER,
    audit=True,
)
