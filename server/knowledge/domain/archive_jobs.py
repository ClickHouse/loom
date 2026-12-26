"""A chat source's archive import jobs (`loom.knowledge_source_archive_imports`,
docs/architecture/document-sources.md#archive-import): the job and decision rows, and the
one rule that reads a job's state from them. Pure: no I/O.

A job row is written by the dry run and then by the sync worker alone; each decision a
person makes (`DECISION_KINDS`) is a row of its own, so neither writer replaces the
other's row. The stored state is what the worker last wrote; `effective_state` folds in
the decisions it has not acted on yet and the stall rule. A state this build does not know
(a later build's) counts as active, open and holding its parts until it stalls, so the
caps and the part hold fail closed while builds of two versions serve.

An undo follows a job that ended (`ENDED`): its preview's count and its own figures stay
on the job's rows (`undo_documents`, `UndoCounts`) beside the import's, which it never
overwrites.

`ARCHIVE_WORDS` words every code a job answers, the same on every surface that shows one.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Final

from server.knowledge.domain.source_controls import utc_instant
from server.knowledge.domain.sources import json_object

# The migration that creates the table; tests/unit/test_archive_jobs.py ties it to the
# file. The op and the sync leg write nothing until every live process runs it.
ARCHIVE_IMPORT_MIGRATION: Final = 280
ROW_KINDS: Final = ("job", "preview", "confirm", "cancel", "undo_preview", "undo", "index")
DECISION_KINDS: Final = ("preview", "confirm", "cancel", "undo_preview", "undo")
# 'index' is the cross-day thread index of the channel an import reads, written by the
# sync worker: neither the job row nor a decision, and no JobView holds it.
JOB_STATES: Final = (
    "previewing",
    "previewed",
    "refused",
    "running",
    "done",
    "failed",
    "cancelled",
    "undoing",
    "undone",
)
# The stored states an import ends in, which an undo can follow; read as effective
# states, the jobs an undo may be asked of.
ENDED: Final = frozenset({"done", "cancelled", "failed", "undone"})
JOB_STALL: Final = timedelta(days=7)  # not a setting: an open job unchanged this long ends
LEG_FAILURES_MAX: Final = 5  # not a setting: failing turns in a row before a job ends failed
# Not a setting: how long a previewed import takes a confirm, from the preview's end. A
# large preview takes many turns and its confirm often comes hours later; the job holds its
# parts meanwhile, and the run reports the channels that changed since the preview.
ARCHIVE_PREVIEW_TTL: Final = timedelta(hours=24)
# Counted toward the org's job cap (`is_active`).
ACTIVE: Final = frozenset({"previewing", "queued", "running", "undo_queued", "undoing"})
# A source holds at most one job in these (`is_open`).
OPEN: Final = ACTIVE | {"cancelling"}
# An undo the worker has yet to end, which nothing stops.
UNDOING: Final = frozenset({"undo_queued", "undoing"})
# The states a cancel stops; any other is answered as it is.
STOPPABLE: Final = frozenset({"previewing", "previewed", "queued", "running"})
# The states whose upload parts the blob sweep keeps.
HOLDING: Final = frozenset({"previewing", "previewed", "queued", "running", "cancelling"})
# The states that read `stalled` once the job is unchanged for JOB_STALL.
STALLS: Final = frozenset(
    {"previewing", "queued", "running", "cancelling", "undo_queued", "undoing"}
)
KNOWN: Final = frozenset(
    {*JOB_STATES, "queued", "expired", "superseded", "cancelling", "undo_queued", "stalled"}
)
JOB_ID: Final = re.compile(r"ai_[0-9a-f]{24}")
# The cancel a source's removal writes: no turn of a removed source runs again.
SOURCE_REMOVED: Final = "source_removed"

_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)

_RESUMES = "it resumes on its own"
# What a person reads for each code a job answers: its effective state, a skip reason,
# the live status of a channel the source does not read live, the error it ended on and
# that error's reason, why it waits, and how an undo that gave the job back its state
# ended. Every failure says what happened, then after "; " what to do; the
# `archive_unreadable` error alone is completed by its reason's words. No entry names an
# operation or a code. The dashboard holds a copy (frontend/src/lib/archiveImportWords.json,
# kept equal by tests/unit/test_archive_import_words.py), and the command line prints the
# same words.
ARCHIVE_WORDS: Final[Mapping[str, Mapping[str, str]]] = {
    "states": {
        "previewing": "Previewing",
        "previewed": "Preview ready, waiting for confirmation",
        "queued": "Confirmed, starts in the source's next sync turn",
        "running": "Importing",
        "cancelling": "Stopping",
        "done": "Imported",
        "failed": "Failed",
        "cancelled": "Stopped",
        "refused": "Refused",
        "expired": "Preview expired",
        "superseded": "Replaced by a newer preview",
        "stalled": f"Stopped after {JOB_STALL.days} days without progress",
        "undo_queued": "Undo queued",
        "undoing": "Undoing",
        "undone": "Undone",
    },
    "skip": {
        "live_window": "Already read by live sync",
        "exists_live": "Already stored by live sync",
        "already_imported": "Already imported by an earlier import",
        "outside_request": "Outside the channels or dates this import asked for",
        "not_read_live": "The source does not read this channel live",
        "channel_private": "Private channel, never read",
        "channel_external": "Channel shared with another workspace, never read",
        "channel_not_found": "The channel no longer exists",
        "archived": "Archived channel, not read",
        "not_in_channel": (
            "The app is not in this channel; add it to the channel, then import again"
        ),
        "channel_public": "Public channel, never read by a source of private channels",
        "not_a_channel": "Group direct message, never read by a source of private channels",
        "state_unreadable": "The channel's state could not be read; import again later",
        "conversation_not_read": "Direct or group conversation, never read",
        "excluded": "On the source's exclusion list",
        "rule": "Left out by one of the source's exclusion rules",
        "opted_out": "Opted out with the source's opt-out reaction",
        "retention": "Older than the source's retention keeps",
        "answer_app_post": "Posted by the assistant app, never stored",
        "bot_thread": "A thread no person wrote in, left out by the source's bot thread rule",
        "secret_refused": "Refused by secret screening",
        "member_too_large": "A day file over the size limit, not read",
        "too_large": "A thread or day with more messages than one document holds, not written",
        "root_not_in_archive": "A reply whose thread starts outside the export",
        "source_full": (
            "The source reached its document limit; ask an operator to raise it, then import again"
        ),
        "org_full": (
            "The org reached its document limit; ask an operator to raise it, then import again"
        ),
        "write_refused": "Refused when written",
        "excluded: person": (
            "Kept out after an erasure, stored at most as a placeholder that names no one"
        ),
    },
    "live_status": {
        "not_held": "Not one of the source's channels; add it to the source, then import again",
        "pending_notice": (
            "Waiting for the channel's notice to be confirmed; import again once it is"
        ),
        "reading": (
            "The source has just started reading this channel; import again after its next sync"
        ),
        "stopped": (
            "The source stopped following this channel; follow it again, then import again"
        ),
        "follow_capped": "Over the source's channel limit; free a channel, then import again",
        "overlap": "Another source reads this channel; import through that source",
        "proposed": (
            "Offered to the source, waiting for an admin to confirm it; confirm it, then import "
            "again"
        ),
        "awaiting_member": (
            "Confirmed, waiting for a person to add the app or for a place under the source's "
            "channel limit; import again once the source reads it"
        ),
    },
    "errors": {
        "archive_wrong_workspace": (
            "This export is from another workspace; export the source's own workspace"
        ),
        "archive_unreadable": "The file could not be read as a workspace export",
        "archive_parts_missing": (
            "Part of the uploaded file is no longer stored; upload the export again"
        ),
        "job_stalled": f"No progress for {JOB_STALL.days} days; start a new preview",
        "leg_failed": (
            f"Failed in {LEG_FAILURES_MAX} sync turns in a row; start a new preview, and tell an "
            "operator if it fails again"
        ),
    },
    "error_reasons": {
        "part_not_found": "Part of the uploaded file is no longer stored; upload the export again",
        "part_unreadable": (
            "Part of the uploaded file could not be read back; upload the export again"
        ),
        "part_too_large": (
            "A part of the upload is over the size limit; upload the export again in smaller parts"
        ),
        "bad_zip": "The file is damaged; export it again and upload the new file",
        "duplicate_member": "The file holds an entry twice; export the workspace again",
        "encrypted": "The export is password-protected; export it without a password",
        "method_unsupported": (
            "The file is compressed in a way that cannot be read; export the workspace again"
        ),
        "members_overlap": "The file's entries overlap; export the workspace again",
        "ratio_too_high": (
            "An entry expands far past its compressed size; export the workspace again"
        ),
        "no_end_record": "The file is incomplete; upload the whole export again",
        "zip64_locator_missing": "The file's index is incomplete; upload the whole export again",
        "multi_disk": "The export is split into several volumes; export it as one file",
        "too_many_members": "The export holds too many files; export a shorter date range",
        "directory_misplaced": (
            "The file has data before its contents; upload the export as it was downloaded"
        ),
        "no_channels_json": (
            "The file holds no channel list, so it is not a workspace export; export the "
            "workspace again"
        ),
        "no_users_json": (
            "The file holds no member list, so it is not a workspace export; export the "
            "workspace again"
        ),
        "list_too_large": (
            "The export's channel or member list is over the size limit; tell an operator"
        ),
        "channels_not_a_list": "The channel list is not in the export format; export it again",
        "users_not_a_list": "The member list is not in the export format; export it again",
        "day_not_a_list": "A day's messages are not in the export format; export it again",
    },
    "paused": {
        "screen_unavailable": f"Waiting for secret screening to be available; {_RESUMES}",
        "participants_unreadable": (
            f"Waiting to read the messages' authors from the workspace; {_RESUMES}"
        ),
        "state_unreadable": (
            f"Waiting to read the state of the channel the import stopped in; {_RESUMES}"
        ),
        "publication_pending": f"Waiting for recent changes to be published; {_RESUMES}",
    },
    "undo_outcomes": {
        "failed": (
            f"The last undo failed in {LEG_FAILURES_MAX} sync turns in a row; undo again, and "
            "tell an operator if it fails again"
        ),
        "stalled": (
            f"The last undo stopped after {JOB_STALL.days} days without progress; undo again"
        ),
    },
}
# The setting behind a count, which the command line and the guide name as its remedy; the
# dashboard asks for an operator instead. `org_full`'s is the default an org's own limit
# replaces (docs/architecture/org-quotas.md).
ARCHIVE_SETTINGS: Final[Mapping[str, str]] = {
    "source_full": "knowledge_source_max_documents",
    "org_full": "org_default_max_documents",
}


@dataclass(frozen=True, slots=True)
class JobRow:
    """A job row; every time is aware UTC at millisecond precision."""

    org: str
    namespace: str
    source_name: str
    source_id: str
    job_id: str
    state: str
    created_at: datetime
    changed_at: datetime
    error: str = ""
    paused_reason: str = ""
    upload_ids: tuple[str, ...] = ()
    part_sha256: tuple[str, ...] = ()
    archive_bytes: int = 0
    channels: tuple[str, ...] = ()
    since: datetime | None = None
    until: datetime | None = None
    team_id: str = ""
    preview: str = "{}"
    preview_sha256: str = ""
    expires_at: datetime | None = None
    counts: str = "{}"
    checkpoint: str = "{}"
    started_at: datetime | None = None
    ended_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class DecisionRow:
    """A decision row. `decided_by` is the deciding token's principal; `created_at` is set
    by the deciding call, and a user erasure's blank of `decided_by` keeps it."""

    org: str
    namespace: str
    source_name: str
    source_id: str
    job_id: str
    row_kind: str  # one of DECISION_KINDS
    decided_by: str
    created_at: datetime
    decided_sha256: str = ""
    reason: str = ""
    # undo_preview rows: the counts, their hash and the hash's expiry
    preview: str = "{}"
    preview_sha256: str = ""
    expires_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class JobView:
    """A job row and its decisions by row kind."""

    job: JobRow
    decisions: Mapping[str, DecisionRow]


def new_job_id() -> str:
    return "ai_" + uuid.uuid4().hex[:24]


def last_change(view: JobView) -> datetime:
    """When the job last moved: its row, or a confirm or an undo. An undo dry run, a
    cancel and a user erasure's blank of a decision never make a stalled job live again."""
    moved = [view.decisions[k].created_at for k in ("confirm", "undo") if k in view.decisions]
    return max([view.job.changed_at, *moved])


def undo_pending(view: JobView) -> bool:
    """An undo row newer than the undo the worker last took up (`checkpoint["undo_of"]`,
    absent before the first). By `created_at`, never by version: a user erasure rewrites
    the row at a new version, which must not revive a finished undo."""
    undo = view.decisions.get("undo")
    if undo is None:
        return False
    taken = json_object(view.job.checkpoint).get("undo_of")
    try:
        since = utc_instant(datetime.fromisoformat(taken)) if isinstance(taken, str) else _EPOCH
    except ValueError:
        since = _EPOCH
    return undo.created_at > since


def live_state(view: JobView, now: datetime) -> str:
    """The job's state before the stall rule, which the worker reads to tell how a stalled
    job stalled; every other reader takes `effective_state`."""
    s, d = view.job.state, view.decisions
    if s == "refused":
        return s
    cancel = d.get("cancel")
    removed = cancel is not None and cancel.reason == SOURCE_REMOVED
    if s in ENDED:
        return "undo_queued" if undo_pending(view) and not removed else s
    if s == "previewed":
        if cancel is not None:
            return "superseded" if cancel.reason == "superseded" else "cancelled"
        if "confirm" not in d:
            expires = view.job.expires_at
            return "previewed" if expires is not None and expires > now else "expired"
        return "queued"
    if s in ("previewing", "running"):
        if removed:
            return "cancelled"
        return "cancelling" if cancel is not None else s
    if s == "undoing" and removed:  # the ended state the undo started from
        before = json_object(view.job.checkpoint).get("undo_from")
        return before if isinstance(before, str) and before in ENDED else "cancelled"
    return s  # undoing, or a state a later build writes


def effective_state(view: JobView, now: datetime) -> str:
    """The job's state: `live_state`, read `stalled` once a state that waits on the worker
    has not moved for JOB_STALL."""
    s = live_state(view, now)
    stalls = s in STALLS or s not in KNOWN
    return "stalled" if stalls and now - last_change(view) >= JOB_STALL else s


def is_active(state: str) -> bool:
    """Whether a job in `state` (an effective state) counts toward the org's job cap: one
    of ACTIVE, or a state this build does not know."""
    return state in ACTIVE or state not in KNOWN


def is_open(state: str) -> bool:
    """Whether a job in `state` (an effective state) keeps its source from taking another
    dry run, confirm or undo: one of OPEN, or a state this build does not know."""
    return state in OPEN or state not in KNOWN


def holds_parts(state: str) -> bool:
    """Whether a job in `state` (an effective state) keeps its upload parts from the sweep:
    one of HOLDING, or a state this build does not know."""
    return state in HOLDING or state not in KNOWN


@dataclass(slots=True)
class UndoCounts:
    """An undo's figures, kept under the job row's `counts["undo"]` beside the import's
    own: the documents its confirm counted, those removed while it ran, those a legal hold
    kept, those rewritten since the count or removed before the undo started, and how it
    ended: `undone`, or `failed` or `stalled` when it gave the job back the state it ended
    in before; '' while it runs."""

    documents: int = 0
    removed: int = 0
    held: int = 0
    rewritten: int = 0
    outcome: str = ""

    def to_json(self) -> dict[str, int | str]:
        return asdict(self)

    @classmethod
    def of(cls, counts: Mapping[str, Any]) -> UndoCounts | None:
        """The figures under `counts["undo"]`; None when the job has none, 0 for a figure
        that is not a whole number and '' for an outcome that is not text."""
        raw = counts.get("undo")
        if not isinstance(raw, Mapping):
            return None
        outcome = raw.get("outcome")
        return cls(
            documents=_whole(raw.get("documents")),
            removed=_whole(raw.get("removed")),
            held=_whole(raw.get("held")),
            rewritten=_whole(raw.get("rewritten")),
            outcome=outcome if isinstance(outcome, str) else "",
        )


def _whole(value: Any) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def undo_values(job_id: str, source_id: str) -> dict[str, str]:
    """What an undo's preview hash covers besides the addresses it counted."""
    return {"op": "archive_undo", "job_id": job_id, "source_id": source_id}


def undo_balance(documents: int, removed: int, held: int) -> int:
    """The counted documents an undo neither removed nor found held: rewritten since the
    count by live sync or another path, or removed before the undo started; never below 0."""
    return max(documents - removed - held, 0)


def undo_documents(row: DecisionRow) -> int:
    """The documents an undo preview counted, as its row (and the undo that confirmed it,
    which copies it) holds them; 0 for a row that holds none."""
    return _whole(json_object(row.preview).get("documents"))
