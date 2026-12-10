"""Wire models of `run.revision_runs`: the revisions of one item that reads were served."""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field, model_validator

from server.knowledge.api.models_knowledge import NamedNamespaces


class RunRevisionRunsInput(BaseModel):
    """The revisions of one memory, document or skill that reads were served in a window,
    with the reads and readers of each and the runs that read it, by grade and by reliance.

    The item is named by `kind` and `key`, or by `report_id`, the problem report that is
    about it. The revisions come from the read record alone: an item that was never
    served and one that does not exist answer alike. The runs come from the run rows of
    `namespace` and of `run_namespaces`. A namespace admin also reads how many problem
    reports name each revision."""

    org: str
    # The namespace that holds the item.
    namespace: str
    # What `key` names; not sent with `report_id`.
    kind: Literal["memory", "document", "skill"] = "memory"
    # The memory key, the document's source URI or the skill's name; sent unless
    # `report_id` is, and never with it.
    key: str = Field(default="", max_length=4096)
    # The id of a problem report (`knowledge.reports.submit`), sent instead of `kind` and
    # `key`: the answer is the one for the memory key or document the report is about.
    report_id: str = Field(default="", max_length=64)
    # Start of the window; unset = 30 days before `until`. A window spans at most 190
    # days, as long as a read receipt is kept.
    since: datetime | None = None
    # End of the window, exclusive; unset or later than now = now.
    until: datetime | None = None
    # Revisions listed, the most recently served first (1–50).
    limit: int = Field(default=10, ge=1, le=50)
    # Also read run rows in these namespaces (`@me` is the end user's personal
    # collection). Each must be one the caller may read as a viewer, else the call is
    # refused (403). Empty: the item's namespace alone.
    run_namespaces: NamedNamespaces = Field(default_factory=list)

    @model_validator(mode="after")
    def _one_way_to_name_the_item(self) -> RunRevisionRunsInput:
        if self.report_id and (self.key or "kind" in self.model_fields_set):
            raise ValueError("name the item by kind and key, or a report by report_id, not both")
        if not self.report_id and not self.key:
            raise ValueError("name the item by key, or a report by report_id")
        return self


class RunRevisionRunsFlag(BaseModel):
    # `repeated_failures`: two or more readable runs of the revision were graded fail.
    # `problem_reported`: a problem report names the revision; set for a namespace admin.
    code: str
    # The flag in words.
    title: str


class RunRevisionRunsReports(BaseModel):
    # Problem reports that name the revision and are open, taken or awaiting evidence.
    open: int
    # Problem reports that name the revision and are resolved or dismissed.
    closed: int
    # The ids of up to 20 of those reports, newest filed first.
    ids: list[str] = Field(default_factory=list)


class RunRevisionRunsReport(BaseModel):
    # The problem report the call named.
    report_id: str
    # The report's state: open, taken, needs_evidence, resolved or dismissed.
    state: str
    # The version of the item the report named, as decimal text; empty when it named
    # none or the answer lists no revision.
    target_version: str = ""
    # The version that resolved the report, as decimal text; empty while it is
    # unresolved or the answer lists no revision.
    resolution_revision: str = ""


class RunRevisionRunsListedRun(BaseModel):
    # The namespace that holds the run's row.
    namespace: str
    run_id: str
    status: str
    # `pass`, `fail` or another stored grade; empty when the run is not graded.
    grade: str
    # Who graded the run; empty when it is not graded.
    grade_source: str
    # When the run was graded, ISO UTC; empty when it is not graded.
    graded_at: str
    duration_ms: int
    # For a memory and a run stored in the item's namespace, whether the run's report
    # (`memories_used`) names the key. Null otherwise.
    reported: bool | None = None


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
    # `runs_readable + runs_elsewhere + runs_ambiguous` equals it.
    runs: int
    # Runs whose row is held by exactly one of the namespaces read. Grades are read
    # when the call is made.
    runs_readable: int = 0
    # The readable runs by grade, under exactly the keys `pass`, `fail` and `ungraded`
    # (not graded, or a stored grade that is neither); they sum to `runs_readable`.
    grades: dict[str, int] = Field(default_factory=dict)
    # For a memory, the readable runs stored in the item's namespace whose report
    # (`memories_used`) names the key, and those whose report does not; with
    # `reliance_unknown` they sum to `runs_readable`. Null for a document and a skill.
    reported: int | None = None
    retrieved_only: int | None = None
    # For a memory, the readable runs stored in another namespace: a report names keys
    # of its run's own namespace, so such a run cannot report the item. Null for a
    # document and a skill.
    reliance_unknown: int | None = None
    # Runs with no row in the namespaces read: stored in a namespace the call did not
    # name, erased, or never opened. The count is all the answer holds of them.
    runs_elsewhere: int = 0
    # Run labels that rows of two or more of the namespaces read hold; none takes a grade.
    runs_ambiguous: int = 0
    # The problem reports that name this revision, by the content hash or the version
    # each report stored. Null unless the caller is an admin of the namespace, and
    # null for a skill and for the entry whose revision was not recorded.
    reports: RunRevisionRunsReports | None = None
    # The ids of up to 20 problem reports this revision resolved, newest filed first.
    # Null where `reports` is null.
    resolved_reports: list[str] | None = None
    # What the counts warrant a look at.
    flags: list[RunRevisionRunsFlag] = Field(default_factory=list)
    # The 50 readable runs served the revision most recently, newest first.
    runs_listed: list[RunRevisionRunsListedRun] = Field(default_factory=list)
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
    # The item's kind and key; both empty when `reason` is set.
    kind: str
    key: str
    # The problem report the call named by `report_id`; null when the call named none,
    # or the caller may not read the report or the address of what it is about.
    report: RunRevisionRunsReport | None = None
    # Why a call that named a report lists no revision: `report_not_found`,
    # `report_names_no_item` or `report_names_a_mirrored_copy`; empty otherwise.
    reason: str = ""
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
    # Problem reports on the item that name no revision listed here: one outside the
    # window or past `limit`, a version two listed revisions hold, or no revision.
    # Null unless the caller is an admin of the namespace, and null for a skill.
    reports_on_other_revisions: int | None = None
    # True when the item has more than 500 problem reports: the counts cover the 500
    # filed most recently.
    reports_truncated: bool = False
    # The same facts in sentences.
    statement: str
