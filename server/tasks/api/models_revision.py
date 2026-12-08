"""Wire models of `run.revision_runs`: the revisions of one item that reads were served."""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field


class RunRevisionRunsInput(BaseModel):
    """The revisions of one memory, document or skill that reads were served in a window,
    with the reads, runs and readers of each.

    Read from the read record alone: an item that was never served and one that does
    not exist answer alike."""

    org: str
    # The namespace that holds the item.
    namespace: str
    # What `key` names.
    kind: Literal["memory", "document", "skill"] = "memory"
    # The memory key, the document's source URI or the skill's name.
    key: str = Field(min_length=1, max_length=4096)
    # Start of the window; unset = 30 days before `until`. A window spans at most 190
    # days, as long as a read receipt is kept.
    since: datetime | None = None
    # End of the window, exclusive; unset or later than now = now.
    until: datetime | None = None
    # Revisions listed, the most recently served first (1–50).
    limit: int = Field(default=10, ge=1, le=50)


class RunRevisionRunsRevision(BaseModel):
    # The stored versions of the content, ascending, as decimal text. Empty: the record
    # holds the revision by its content alone, or this is the unrecorded entry.
    versions: list[str] = Field(default_factory=list)
    # When a memory revision was written, ISO UTC: the time its lowest version encodes.
    # Null when that version is no write time, and for a document or a skill, whose
    # versions are revision numbers.
    written_at: str | None = None
    # True when the revision has a version, so a comparison can name it.
    comparable: bool
    # False for the one entry that holds the reads whose revision was not recorded.
    revision_recorded: bool
    # The oldest and the newest read of the revision in the window, ISO UTC.
    first_served_at: str
    last_served_at: str
    # Reads of the revision in the window. Reads made by an inspecting client (the
    # dashboard, the assistant, the inspecting command line) are not counted, here or in
    # any other count.
    receipts: int
    # Those reads that named no run.
    unlabelled_receipts: int
    # Distinct run labels the reads carried, an MCP session's own run left out.
    runs: int
    # Distinct MCP sessions that read the revision under the session's own run, which
    # holds no grade.
    session_runs: int
    # Distinct readers: the user a read ran as, else the token's subject.
    readers: int
    # The same facts in sentences.
    statement: str


class RunRevisionRunsOutput(BaseModel):
    # False when the record holds no served read of the item in the window, whether or
    # not the item exists; `revisions` is then empty.
    found: bool
    kind: str
    key: str
    # The window read, ISO UTC: `until` is exclusive.
    since: str
    until: str
    # One entry per revision served, the most recently served first, at most `limit`.
    # Reads whose revision was not recorded are one entry.
    revisions: list[RunRevisionRunsRevision] = Field(default_factory=list)
    # The number of entries the window holds; null when the item has more than 512
    # served (version, content) pairs in the window, so the total is not known.
    revisions_total: int | None = 0
    # True when the pairs were cut at 512 (the oldest served are left out), or when
    # there are more entries than `limit`.
    truncated: bool = False
    # The same facts in sentences.
    statement: str
