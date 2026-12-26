"""Wire models of `knowledge.source.import_archive`: a chat source's import of its
platform's workspace export, held as upload parts, and the jobs that import it. They carry
ids, counts and hashes, never message text: the sync worker writes the documents."""

from __future__ import annotations

from typing import Annotated, Self
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, Field, StringConstraints, model_validator

from server.knowledge.domain.slack import FOLLOW_STATES
from server.knowledge.domain.slack_archive import BY_CHANNEL_MAX, MAX_ARCHIVE_PARTS

CHANNELS_MAX = 1000  # not a setting: the wire bound on the channels one import names
_ChannelId = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9]{1,32}$")]


class KnowledgeSourceImportArchiveInput(BaseModel):
    """Preview, confirm, cancel or undo a chat source's import of its platform's workspace export.

    One mode per request: `dry_run` with `upload_ids`, `confirm` (the source's name) with
    `preview_sha256`, `cancel_job`, or `undo_job` with `dry_run`, then with `confirm` and the
    `preview_sha256` that dry run answered. A dry run with no `upload_ids` answers the
    server's limits and writes nothing. A confirm whose `preview_sha256` is not the source's
    unexpired preview answers 409 with `reason: "preview_stale"` and the job as it reads
    now: show its counts and confirm its hash. An undo's stale confirm carries the job's new
    count in `undo` only when it counted; run the undo dry run again. Namespace admin; not
    served on MCP."""

    org: str = Field(..., description="The org.")
    namespace: str = Field(..., description="The namespace the source's documents live in.")
    name: str = Field(..., description="The source name.")
    upload_ids: list[UUID] = Field(
        default_factory=list,
        max_length=MAX_ARCHIVE_PARTS,
        description="The export's parts in order, each from POST /v1/knowledge.upload by the "
        "caller in this namespace; needed with dry_run.",
    )
    channels: list[_ChannelId] = Field(
        default_factory=list,
        max_length=CHANNELS_MAX,
        description="Channel ids to import; default every channel the source reads live.",
    )
    since: AwareDatetime | None = Field(
        None,
        description="Import messages (of a thread, its root) at or after this time; default "
        "the export's start.",
    )
    until: AwareDatetime | None = Field(
        None,
        description="Import messages (of a thread, its root) before this time; default the "
        "source's read floor.",
    )
    dry_run: bool = Field(
        False,
        description="With upload_ids, record a previewing job for the export, whose counts, "
        "preview_sha256 and expiry appear once a sync turn has read it; with undo_job, count "
        "the documents an undo of that job would remove and answer their preview_sha256. "
        "Writes no document.",
    )
    confirm: str = Field(
        "",
        max_length=64,
        description="The source's name: with preview_sha256 alone, starts the import of its "
        "previewed job; with undo_job and preview_sha256, starts that job's undo.",
    )
    preview_sha256: str = Field(
        "",
        max_length=64,
        pattern=r"^([0-9a-f]{64})?$",
        description="Sent with confirm: the preview_sha256 of the source's unexpired "
        "previewed job, which the confirm starts, or with undo_job the one the undo's dry "
        "run answered.",
    )
    cancel_job: str = Field(
        "",
        max_length=32,
        pattern=r"^(ai_[0-9a-f]{24})?$",
        description="The id of the source's job to stop; what it wrote stays. Nothing else "
        "may be sent with it.",
    )
    undo_job: str = Field(
        "",
        max_length=32,
        pattern=r"^(ai_[0-9a-f]{24})?$",
        description="The id of the source's ended job whose documents to remove: with "
        "dry_run for their count and its preview_sha256, or with confirm and that "
        "preview_sha256 to start the undo. Importing the archive again writes them back.",
    )

    @model_validator(mode="after")
    def _shape(self) -> Self:
        if len(set(self.upload_ids)) != len(self.upload_ids):
            raise ValueError("upload_ids repeats an id")
        if len(set(self.channels)) != len(self.channels):
            raise ValueError("channels repeats an id")
        if self.since is not None and self.until is not None and self.since >= self.until:
            raise ValueError("since must be before until")
        return self


class ArchiveChannelCountOut(BaseModel):
    channel_id: str = Field(..., description="The channel's id.")
    name: str = Field("", description="The channel's name in the export.")
    reason: str = Field(
        "", description="Why the channel imports nothing (a skip reason); '' when it imports."
    )
    live_status: str = Field(
        "",
        description="For not_read_live: not_held when the source does not hold the channel, "
        f"else the source's follow status of it ({', '.join(FOLLOW_STATES)}); '' otherwise.",
    )
    messages: int = Field(0, description="Messages read in the channel's day files.")
    documents: int = Field(0, description="Documents to write (preview) or written (run).")
    days: int = Field(
        0,
        description="Day files of a channel skipped whole, never read; 0 for a channel the "
        "import read.",
    )


class ArchiveCountsOut(BaseModel):
    channels_found: int = Field(default=0, description="Channels the export lists.")
    channels_importable: int = Field(default=0, description="Channels the import reads.")
    messages: int = Field(
        default=0,
        description="Messages in the day files read: those of the channels the import reads; "
        "a channel skipped whole is counted in not_read.",
    )
    threads: int = Field(default=0, description="Threads among the messages read.")
    documents: int = Field(default=0, description="Documents to write (preview) or written (run).")
    documents_held_live: int = Field(
        default=0, description="Documents whose address live sync already holds."
    )
    days_total: int = Field(
        default=0,
        description="Day files of the export's channels; 0 until the job has read the "
        "export's listing.",
    )
    days_read: int = Field(
        default=0,
        description="Day files the job is past: a channel skipped whole at once, a channel it "
        "reads as its thread index pass reads them; progress only.",
    )
    skipped: dict[str, int] = Field(
        default_factory=dict, description="Messages per skip reason, from the day files read."
    )
    not_read: dict[str, int] = Field(
        default_factory=dict,
        description="Day files per reason that were never read: direct and group "
        "conversations (conversation_not_read), files over the size bound (member_too_large), "
        "and every day file of a channel skipped whole, under that channel's reason.",
    )
    by_channel: list[ArchiveChannelCountOut] = Field(
        default_factory=list,
        description=f"At most {BY_CHANNEL_MAX}, most messages first, then most day files.",
    )
    channels_omitted: int = Field(default=0, description="Channels left out of by_channel.")
    oldest_at: str = Field(
        default="", description="The oldest message counted, ISO UTC; '' for none."
    )
    newest_at: str = Field(
        default="", description="The newest message counted, ISO UTC; '' for none."
    )


class ArchiveUndoOut(BaseModel):
    documents: int = Field(
        default=0,
        description="Documents the newest undo dry run counted: those the job wrote whose "
        "live version still carries the job. A dry run after an undo counts again, so this "
        "can differ from confirmed.",
    )
    confirmed: int = Field(
        default=0,
        description="Documents the last undo was confirmed with, which its removed, held and "
        "rewritten split once it ends; 0 before any undo.",
    )
    removed: int = Field(
        default=0,
        description="Documents of the job removed while the last undo ran, by the undo or by "
        "any other removal; importing the archive again writes them back.",
    )
    held: int = Field(
        default=0,
        description="Documents a legal hold kept from the last undo, still live and still "
        "carrying the job.",
    )
    rewritten: int = Field(
        default=0,
        description="Confirmed documents that live sync or another path rewrote since the "
        "count, or that were removed before the last undo started.",
    )
    outcome: str = Field(
        default="",
        description="How the last undo ended: undone; failed after five failing turns in a "
        "row, or stalled after seven days without progress, both giving the job back the "
        "state it ended in before; '' while it runs or before any undo.",
    )
    preview_sha256: str = Field(
        default="",
        description="The hash an undo confirm sends; '' when the dry run counted nothing, "
        "once a confirm used it, or once it expired.",
    )
    expires_at: str = Field(
        default="",
        description="When preview_sha256 stops being accepted, ISO UTC; '' when there is none.",
    )


class KnowledgeSourceArchiveImport(BaseModel):
    """One archive import job of a source."""

    job_id: str = Field(..., description="The job's id, 'ai_' and 24 hex digits.")
    state: str = Field(
        ...,
        description="previewing, previewed, expired, superseded, refused, queued, running, "
        "cancelling, cancelled, done, failed, stalled, undo_queued, undoing or undone; a "
        "later server may add states.",
    )
    error: str = Field(
        "",
        description="The code the job ended on: archive_wrong_workspace, archive_unreadable, "
        "archive_parts_missing, job_stalled or leg_failed; '' when none.",
    )
    error_reason: str = Field(
        "",
        description="The reason code under error, such as bad_zip, too_many_members or "
        "part_not_found; '' when none.",
    )
    paused_reason: str = Field(
        "",
        description="Why the job waits: screen_unavailable, participants_unreadable, "
        "state_unreadable or publication_pending; '' when it does not.",
    )
    requested_by: str = Field("", description="Who started the job with a dry run.")
    confirmed_by: str = Field("", description="Who confirmed the preview; '' before a confirm.")
    cancelled_by: str = Field("", description="Who cancelled the job; '' when nobody did.")
    undone_by: str = Field(
        "",
        description="Who confirmed the job's newest undo; '' before any undo, or once a "
        "user erasure blanked it.",
    )
    created_at: str = Field("", description="When the dry run recorded the job, ISO UTC.")
    confirmed_at: str = Field(
        "", description="When the preview was confirmed, ISO UTC; '' before a confirm."
    )
    started_at: str = Field("", description="When the job's work started, ISO UTC; '' before.")
    ended_at: str = Field("", description="When the job ended, ISO UTC; '' while it is open.")
    preview: ArchiveCountsOut | None = Field(
        None, description="The dry run's counts; null until the preview is done."
    )
    preview_sha256: str = Field(
        "", description="The hash a confirm of the preview names; '' until the preview is done."
    )
    preview_expires_at: str = Field(
        "", description="When the preview stops taking a confirm, ISO UTC; '' before it is done."
    )
    # Every ArchiveCountsOut field passes default= by keyword: mypy reads no positional
    # default of Field, so only then does it accept the class as a zero-argument
    # default_factory.
    counts: ArchiveCountsOut = Field(
        default_factory=ArchiveCountsOut, description="The job's counts so far."
    )
    changed_channels: list[str] = Field(
        default_factory=list,
        description="Channels whose skip reason at the import's end differs from the "
        "preview's, sorted; set once the import is done.",
    )
    undo: ArchiveUndoOut | None = Field(
        None,
        description="The newest undo dry run's count and hash, and the last undo's count, "
        "figures and outcome; null before the job's first undo dry run.",
    )


class KnowledgeSourceImportArchiveOutput(BaseModel):
    name: str = Field(..., description="The source name.")
    job: KnowledgeSourceArchiveImport = Field(
        ...,
        description="The job the call recorded, confirmed or stopped, or whose undo it "
        "counted or queued.",
    )
    starts_after: str = Field(
        "",
        description="When the source's next turn may start, ISO UTC; '' when none was requested.",
    )
