"""The wire shapes of a live source's entity catalogues: each catalogue's state on a
`live.source.list` row, and each catalogue a spec adds, changes or removes in a spec's
diff."""

from __future__ import annotations

from typing import Annotated, Any, Literal

from pydantic import BaseModel, Field

from server.core.content_tag import CONTENT
from server.knowledge.domain.catalogue_declaration import CatalogueColumns


class LiveCataloguePartition(BaseModel):
    """One partition's count the last accepted run left."""

    # A value of the partition column, as the upstream answered it.
    name: Annotated[str, CONTENT]
    rows: int
    # ISO 8601 UTC.
    accepted_at: str


class LiveCatalogueState(BaseModel):
    """One entity catalogue of a live source. The fields after `failures` are a namespace
    admin's: empty for anyone else."""

    operation: str
    entity_kind: str
    # awaiting_approval (declared only by a spec not approved yet), first_run (approved,
    # no run applied yet), fresh, stale (the last two runs failed) or removed (no approved
    # spec declares it any more); a string, so a later state never breaks an older client.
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
