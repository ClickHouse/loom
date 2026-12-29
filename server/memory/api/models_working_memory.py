"""working_memory.* — small always-resident agent scratchpad."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Any, Literal

from pydantic import BaseModel, Field, PrivateAttr, model_validator

from server.core.content_tag import CONTENT
from server.core.read_envelope import AudienceEcho, AudienceInput
from server.memory.api.models_common import _Identity
from server.memory.api.models_context_offload import (
    DEFAULT_TTL_SECONDS,
    MAX_TTL_SECONDS,
    MIN_TTL_SECONDS,
)
from server.memory.api.models_labels import (
    LabelFields,
    LabelReply,
    PerItemApplied,
    PerItemOutcomeField,
    PerItemRow,
)
from server.operations.arguments import PerItemInput
from server.operations.reply_shape import ReplyResume

DEFAULT_CHAR_LIMIT = 4096
MAX_CHAR_LIMIT = 16384


class WorkingMemorySetInput(_Identity, LabelFields, PerItemOutcomeField):
    """Overwrite one working-memory block."""

    # The block to write, within the caller's (agent, user, session, run) scope.
    block_key: str = Field(default="scratchpad", min_length=1, max_length=80)
    # The block's whole new text, replacing what it held; empty stores an empty block.
    content: str = Field(default="", max_length=MAX_CHAR_LIMIT)
    # The block's size cap in characters; `content` longer than it is refused with 422.
    char_limit: int = Field(default=DEFAULT_CHAR_LIMIT, ge=1, le=MAX_CHAR_LIMIT)


class WorkingMemoryAppendInput(_Identity, LabelFields, PerItemOutcomeField):
    """Append text to a working-memory block, creating it when missing."""

    # The block to append to; a missing block is created with the default size cap.
    block_key: str = Field(default="scratchpad", min_length=1, max_length=80)
    # Text added at the end of the block.
    addition: str = Field(..., min_length=1, max_length=MAX_CHAR_LIMIT)
    # Put between the existing text and `addition`; unused when either is empty.
    separator: str = "\n"
    on_overflow: Literal["error", "compact"] = Field(
        default="error",
        description=(
            "What an append past `char_limit` does: `compact` archives the block's oldest "
            "text, leaves a pointer to it and appends; `error` (the default) refuses it "
            "with 422 `WORKING_MEMORY_LIMIT_EXCEEDED`."
        ),
    )
    compact_summary: str = Field(
        default="",
        max_length=2000,
        description=(
            "One line on the text an overflowing append archives under `on_overflow: "
            "compact`, written after its pointer; empty (the default) takes the start of "
            "that text."
        ),
    )
    ttl_seconds: int = Field(
        default=DEFAULT_TTL_SECONDS,
        ge=MIN_TTL_SECONDS,
        le=MAX_TTL_SECONDS,
        description=(
            "How long the text an overflowing append archives under `on_overflow: compact` "
            f"stays fetchable, in seconds: {MIN_TTL_SECONDS} to {MAX_TTL_SECONDS:,} "
            f"({MAX_TTL_SECONDS // 86_400} days), {DEFAULT_TTL_SECONDS:,} "
            f"({DEFAULT_TTL_SECONDS // 86_400} days) by default."
        ),
    )


class WorkingMemoryReplaceInput(_Identity, LabelFields, PerItemOutcomeField):
    # The block to edit; a missing block is a 404.
    block_key: str = Field(default="scratchpad", min_length=1, max_length=80)
    # Text to find; every occurrence is replaced, and absent text is a 422.
    old: str = Field(..., min_length=1)
    # Replacement text; empty deletes the occurrences of `old`.
    new: str = ""


class WorkingMemoryCompactInput(_Identity, LabelFields):
    """Archive a slice of a working-memory block to `context.offload` and replace it
    with a deterministic pointer bookmark under the block's write lease."""

    # The block to compact; a missing block is a 404.
    block_key: str = Field(default="scratchpad", min_length=1, max_length=80)
    # Archive this many leading characters of the block (mutually exclusive with
    # `target_text` and `keep_tail_chars`).
    replace_prefix_chars: int | None = Field(default=None, ge=1, le=MAX_CHAR_LIMIT)
    # Archive this exact substring of the block (mutually exclusive with
    # `replace_prefix_chars` and `keep_tail_chars`).
    target_text: str | None = Field(default=None, min_length=1, max_length=MAX_CHAR_LIMIT)
    # Keep at most this many trailing characters in the block, archiving the oldest
    # prefix (mutually exclusive with `replace_prefix_chars` and `target_text`).
    keep_tail_chars: int | None = Field(default=None, ge=0, le=MAX_CHAR_LIMIT)
    # Optional one-liner describing the archived slice; empty derives from the archived
    # text. No LLM call is made.
    summary: str = Field(default="", max_length=2000)
    # How long the archived blob stays fetchable, in seconds (1 minute to 90 days).
    ttl_seconds: int = Field(default=DEFAULT_TTL_SECONDS, ge=MIN_TTL_SECONDS, le=MAX_TTL_SECONDS)

    @model_validator(mode="after")
    def _check_slice_selector(self) -> WorkingMemoryCompactInput:
        chosen = sum(
            x is not None
            for x in (self.replace_prefix_chars, self.target_text, self.keep_tail_chars)
        )
        if chosen != 1:
            raise ValueError(
                "specify exactly one of replace_prefix_chars, target_text, or keep_tail_chars"
            )
        return self


class WorkingMemoryGetInput(_Identity, ReplyResume, PerItemInput, AudienceInput):
    # The block to read, within the caller's (agent, user, session, run) scope.
    block_key: str = Field(default="scratchpad", min_length=1, max_length=80)


class WorkingMemoryDeleteInput(_Identity):
    # The block to delete.
    block_key: str = Field(default="scratchpad", min_length=1, max_length=80)


class WorkingMemoryRenderInput(_Identity, ReplyResume, PerItemInput, AudienceInput):
    # Only these blocks (at most 20); empty = every live block in the scope.
    block_keys: list[str] = Field(default_factory=list, max_length=20)
    # `xml` wraps each block in a `<working-memory block=...>` tag;
    # `markdown` puts it under a `## <block_key>` heading.
    format: Literal["xml", "markdown"] = "xml"
    # At most this many blocks, in `block_key` order (1-100).
    limit: int = Field(default=20, ge=1, le=100)


class WorkingMemoryBlock(BaseModel):
    block_key: str
    content: str
    char_limit: int
    version: int
    updated_at: datetime | None = None
    # The stored row the block was read from: a reader whose answer carries the block notes
    # its namespace and label columns for the run's record (`scratchpad.note_served_blocks`).
    # Private, never on the wire.
    _row: dict[str, Any] = PrivateAttr(default_factory=dict)


class WorkingMemoryGetOutput(AudienceEcho):
    # False when the scope holds no live block under this key; the rest is then defaults.
    found: bool
    # Echo of the block's key.
    block_key: str
    # The block's text; empty when not found.
    content: str = ""
    # The block's size cap in characters; a write past it is refused with 422.
    char_limit: int = DEFAULT_CHAR_LIMIT
    # Version of the block's current row (a nanosecond timestamp); 0 when not found.
    version: int = 0
    # When the block was last written; None when not found.
    updated_at: datetime | None = None
    # len(content) / char_limit. The block refuses writes past 1.0 with a
    # 422; this is the number that lets a caller see that coming and trim
    # or summarize first.
    fill_ratio: float = 0.0


class WorkingMemoryMutationOutput(LabelReply, PerItemRow, PerItemApplied):
    # The block that was written.
    block_key: str
    # Version of the row this write created (a nanosecond timestamp).
    version: int
    # The block's size cap in characters after the write.
    char_limit: int
    # Length of the block's content after the write, in characters.
    value_length: int
    # `value_length / char_limit`, to three places; a write that would pass 1.0 is refused.
    fill_ratio: float = 0.0


class WorkingMemoryAppendOutput(WorkingMemoryMutationOutput):
    # When overflow compaction ran, the content-addressed key in `context.offload`.
    archived_blob_key: str | None = None
    # When overflow compaction ran, how many characters were archived.
    archived_chars: int = 0
    # When overflow compaction ran, the archive bookmark without the summary.
    pointer: str | None = None


class WorkingMemoryCompactOutput(BaseModel):
    # The block that was compacted.
    block_key: str
    # Version of the row this compaction created (or existing version when no-op).
    version: int
    # The block's size cap in characters after the compaction.
    char_limit: int
    # Length of the block's content after the compaction, in characters.
    value_length: int
    # `value_length / char_limit`, to three places.
    fill_ratio: float = 0.0
    # Content-addressed key of the archived slice in `context.offload` (empty when no-op).
    archived_blob_key: str = ""
    # Number of characters archived to `context.offload` (0 when no-op).
    archived_chars: int = 0
    # Metadata-only offload bookmark (key and byte/line counts; no user text).
    pointer: str = ""


class WorkingMemoryDeleteOutput(BaseModel):
    # False when the scope held no live block under this key.
    deleted: bool
    # Echo of the input `block_key`.
    block_key: str


class WorkingMemoryRenderOutput(AudienceEcho):
    # The blocks as one text in the chosen `format`; empty when the scope has none.
    rendered: Annotated[str, CONTENT]
    # The rendered blocks with their size caps and versions, in `block_key` order.
    blocks: list[WorkingMemoryBlock] = Field(default_factory=list)
    # How many blocks were rendered.
    block_count: int
    # Sum of the blocks' content lengths, in characters.
    total_chars: int
