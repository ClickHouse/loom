"""The wire shapes of a live source's entity catalogues: each catalogue's state on a
`live.source.list` row, each catalogue a spec adds, changes or removes in a spec's diff,
and a namespace admin's confirmation of a held partition (`live.catalogue.confirm`)."""

from __future__ import annotations

from typing import Annotated, Any, Literal

from pydantic import BaseModel, Field

from server.core.content_tag import CONTENT
from server.knowledge.domain.catalogue_declaration import CatalogueColumns
from server.live.domain.model import NAME_PATTERN, OPERATION_PATTERN
from server.memory.domain.entity_kinds import PARTITION_CHARS_MAX


class HeldView(BaseModel):
    """A partition the removal guard holds: a refresh returned fewer of its rows than
    the keep ratio of its last accepted count, so its previous records stay current."""

    # The count the partition is held against: its last accepted count, which a
    # confirmation's preview names as `accepted_rows`.
    accepted: int
    # The count the refresh returned, which a confirmation accepts.
    proposed: int
    # ISO 8601 UTC.
    first_held_at: str
    # Later refreshes whose count agreed with `proposed`.
    agreeing_runs: int


class LiveCataloguePartition(BaseModel):
    """One partition's count the last accepted run left."""

    # A value of the partition column, as the upstream answered it.
    name: Annotated[str, CONTENT]
    rows: int
    # ISO 8601 UTC.
    accepted_at: str
    # Set while the removal guard holds the partition.
    held: HeldView | None = None


class LiveCatalogueState(BaseModel):
    """One entity catalogue of a live source. The fields after `failures` are a namespace
    admin's: empty for anyone else."""

    operation: str
    entity_kind: str
    # awaiting_approval (declared only by a spec not approved yet), first_run (approved,
    # no run applied yet), fresh, stale (the last two runs failed), held (a partition
    # shrank past the keep ratio and waits for a confirmation) or removed (no approved spec
    # declares it any more); a string, so a later state never breaks an older client.
    state: str = "first_run"
    # Live records the last accepted run left.
    rows: int = 0
    last_accepted_at: str = ""
    last_run_at: str = ""
    # Failed runs since the last accepted one.
    failures: int = 0
    partitions: list[LiveCataloguePartition] = Field(default_factory=list)
    # The failure code of the last failed run.
    last_error: str = ""
    # What failed and what to change, for `last_error`.
    last_error_text: str = ""
    # Rows and values the last accepted run left out, by reason.
    dropped: dict[str, int] = Field(default_factory=dict)
    # What the catalogue reads, from its declaration.
    columns: CatalogueColumns | None = None
    # '' : the catalogue is one partition.
    partition_column: str = ""


class LiveCatalogueChange(BaseModel):
    """One catalogue a spec declares differently from the active spec."""

    operation: str
    change: Literal["added", "changed", "removed"]
    # entity_kind, columns, partition_column, identity_attributes: those that differ, in
    # that order; all four when added or removed.
    fields: list[str] = Field(default_factory=list)
    # Those keys' active values; the whole declaration when removed; None when added.
    before: dict[str, Any] | None = None
    # Those keys' new values; the whole declaration when added; None when removed.
    after: dict[str, Any] | None = None


class LiveCatalogueConfirmInput(BaseModel):
    """Confirm a held partition of a live source's entity catalogue.

    The removal guard holds a partition when a refresh returns fewer of its rows than
    `knowledge_entity_catalog_partition_keep_ratio` of its last accepted count: its
    previous records stay current. Without `preview_sha256` this is the dry run, which
    answers what confirming accepts and changes nothing; sent with that answer's
    `preview_sha256`, the next refresh applies the partition's new count and retires the
    records it no longer returns."""

    org: str
    namespace: str
    source_name: str = Field(
        pattern=NAME_PATTERN, description="The live source whose spec declares the catalogue."
    )
    operation: str = Field(
        pattern=OPERATION_PATTERN, description="The catalogue's operation in that spec."
    )
    partition: str = Field(
        default="",
        max_length=PARTITION_CHARS_MAX,
        description="The held partition; '' for a catalogue that declares no partition column.",
    )
    preview_sha256: str = Field(
        default="",
        pattern=r"^([0-9a-f]{64})?$",
        description=(
            "The preview_sha256 a dry run of this confirmation answered; without it the call "
            "is that dry run and confirms nothing."
        ),
    )


class LiveCatalogueConfirmOutput(BaseModel):
    # The live source whose spec declares the catalogue.
    source_name: str
    # The catalogue's operation in that spec.
    operation: str
    # The confirmed partition, a value of the catalogue's partition column.
    partition: Annotated[str, CONTENT]
    # The partition's last accepted count, before the confirmation.
    accepted_rows: int
    # The held count the confirmation accepts.
    proposed_rows: int
    # An estimate of the records the next refresh retires; that refresh decides.
    would_retire: int
    # Send this back as `preview_sha256` to confirm; it changes with the proposal or the
    # accepted count.
    preview_sha256: str
    # False for the dry run, which changed nothing.
    confirmed: bool
    # True once confirmed: the catalogue refreshes at the worker's next check.
    refresh_requested: bool
