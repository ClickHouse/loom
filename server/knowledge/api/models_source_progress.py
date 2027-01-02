"""How far a document source's listing has come and its last good passes, as
`knowledge.source.list`, `knowledge.source.inspect` and `knowledge.catalog` answer them
(docs/features/knowledge.md, Coverage: passes and backfill progress)."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

# The days back a source's last good pass is read from (`source_passes.GOOD_WINDOW`).
GOOD_WINDOW_DAYS = 7  # not a setting: `last_good_pass`'s wire description states it
PROGRESS_DESCRIPTION = (
    "How far the source's current listing has come, as the caller may see it; null from a "
    "build that does not report it."
)
LAST_GOOD_DESCRIPTION = (
    f"The source's newest pass that ended ok in the last {GOOD_WINDOW_DAYS} days, one per "
    "engine, to a caller shown its `sync`, from its home namespace's records. Every count 0 "
    "where `progress.scope` is `admitted`; [] before one, and to a caller not shown the "
    "source's `sync`."
)


class KnowledgeSourceProgress(BaseModel):
    """The source's current listing: a full one while it backfills. Its documents and
    pages only rise within one listing, unless a claim fails to fold a lapsed worker
    turn's counts into it and the new turn commits before a later claim folds them: they
    then fall by that turn's. `loom.source.pass_records` counts each failed fold as
    `unfolded`, not each lost turn. Its items are as its last turn left them, so
    `items_done` can fall, as when a finished channel's walk starts again, and
    `rate_per_hour` covers the last hour. A source whose counts not every reader of its
    namespace may see shows anyone only the documents they may read (`scope: admitted`),
    and a source whose copies live in the namespace, a source worker's registration
    included, shows a caller whose labels may hide a document of it no figure, since a pass
    and the catalogue's rows count every document."""

    engine: str = Field(
        ..., description="How the source is read: native, worker, mapped, table, push or crawl."
    )
    scope: Literal["all", "admitted"] = Field(
        "all",
        description="`all`: the listing's own figures, of a source with a shared connection or "
        "assigned to a worker subject whose copies every reader of the namespace reads; "
        "`admitted`: of any other source (mirrored, connected, crawl or a source worker's "
        "registration), only the documents the caller may read, and every other figure null; "
        "of a source whose copies live in the namespace, a registration's included, where "
        "your labels may hide a document of the namespace, or could not be read, every "
        "figure null.",
    )
    pages_listed: int | None = Field(
        None,
        description="Pages the listing's worker turns committed; null for a listing the "
        "server's own sync reads, which counts no pages, and once a turn of the listing came "
        "from a worker that counts none.",
    )
    documents_done: int | None = Field(
        None, description="Documents the listing has read so far; null before its first turn."
    )
    documents_total_estimate: int | None = Field(
        None, description="The upstream's estimate of the documents to list; null when unknown."
    )
    rate_per_hour: int | None = Field(
        None,
        description="Documents the source's passes wrote in the last hour; null with no pass "
        "in it.",
    )
    items_done: int | None = Field(
        None,
        description="Items the current listing read whole, of those the caller may see; null "
        "for a kind that lists no items.",
    )
    items_total: int | None = Field(
        None, description="Items the caller may see; null for a kind that lists no items."
    )
    listing_started_at: str = Field(
        "", description="When the listing's first turn started, ISO UTC; '' before one."
    )
    listing_ended_at: str = Field(
        "", description="When the listing reached its end, ISO UTC; '' while it runs."
    )


class KnowledgeSourcePass(BaseModel):
    """One pass of the source that ended ok: its counts are documents."""

    engine: str = Field(..., description="How the pass read the source, as `progress.engine`.")
    pass_id: str = Field(..., description="The pass's id.")
    trigger: str = Field(
        ..., description="What started it: schedule, request, hint, qualify or full."
    )
    full: bool = Field(..., description="Whether it listed every document.")
    started_at: str = Field(..., description="When it started, ISO UTC.")
    ended_at: str = Field(..., description="When it ended, ISO UTC.")
    listed: int = Field(0, description="Documents its listing named.")
    written: int = Field(0, description="Documents it wrote: new or changed.")
    unchanged: int = Field(0, description="Documents already stored as listed.")
    retired: int = Field(0, description="Copies it retired.")
    failed: int = Field(0, description="Documents it could not read or store.")
    withheld: int = Field(
        0, description="Documents it kept back: past the source's limit or with no usable list."
    )
