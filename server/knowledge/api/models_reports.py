"""Wire models of `knowledge.reports.*`."""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field, field_validator, model_validator

from server.core.naming import named
from server.memory.api.models_common import IdentityName

ReportKindWire = Literal["missing", "incorrect", "outdated"]
ReportStateWire = Literal["open", "taken", "needs_evidence", "resolved", "dismissed"]
TargetKindWire = Literal["", "memory", "document"]
ReportActionWire = Literal["take", "release", "request_evidence", "resolve", "dismiss", "reopen"]
# What a resolved report with no target names: a memory row stored under no user, the
# namespace's shared copy of a key, or the namespace's own document; empty for none.
ResolutionKindWire = Literal["", "memory", "shared", "document"]

_EVIDENCE_HELP = (
    "References only, never copied text: gap:<id>, reflection:<id>, run:<id> or"
    " schema_check:<result id>."
)


class KnowledgeReportsSubmitInput(BaseModel):
    """Report that a memory claim or a document passage is incorrect or outdated, or that
    knowledge is missing. A report never edits its target: a maintainer reviews it and
    resolves it with the revision that fixed the target, or dismisses it with a reason.
    A retry with the same Idempotency-Key returns the same report."""

    org: str
    namespace: str
    agent: str = "-"
    user_id: IdentityName = "-"
    session_id: IdentityName = "-"
    run_id: str = Field(
        default="",
        max_length=128,
        description="The run that hit the problem; '-' and the empty string both mean no run.",
    )
    kind: ReportKindWire
    target_kind: TargetKindWire = Field(
        default="", description="memory or document; empty for a missing-knowledge report."
    )
    target_key: str = Field(
        default="", max_length=512, description="The memory key, or the document's source URI."
    )
    # The column is UInt64: a larger number must fail here, not at the insert. A decimal
    # string is accepted, as memory.delete_version's version: a memory version is a
    # nanosecond timestamp above 2^53, which a JavaScript number rounds.
    target_version: int | str = Field(
        default=0,
        description="The memory version or document revision you read; a decimal string"
        " keeps a memory version exact in JavaScript.",
    )
    target_sha256: str = Field(
        default="",
        pattern=r"^([0-9a-f]{64})?$",
        description="The content_sha256 an op returned for the target, empty when you have"
        " none: memory.get's for a memory, the document row's for a document.",
    )
    target_doc_id: str = Field(
        default="",
        max_length=64,
        description="For a document: the doc_id knowledge.get returned for the copy you read;"
        " required for a document.",
    )
    problem: str = Field(min_length=1, max_length=2000, description="What is wrong or missing.")
    suggested_correction: str = Field(default="", max_length=4000)
    evidence: list[str] = Field(default_factory=list, description=_EVIDENCE_HELP)
    related: list[str] = Field(
        default_factory=list, description="Other report ids about the same problem."
    )

    @field_validator("run_id")
    @classmethod
    def _no_run(cls, v: str) -> str:
        # The SDKs send "-" on a call that names no run: stored and checked as none.
        return named(v) or ""

    @field_validator("target_version")
    @classmethod
    def _decimal(cls, v: int | str) -> int:
        if isinstance(v, str):
            if not (v.isascii() and v.isdigit()):
                raise ValueError("`target_version` is a version number")
            v = int(v)
        if not 0 <= v < 2**64:
            raise ValueError("`target_version` is a version number")
        return v


class KnowledgeReportsSubmitOutput(BaseModel):
    report_id: str
    state: ReportStateWire
    version: int


class KnowledgeReportsGetInput(BaseModel):
    """One report, with the problem, the suggested correction and the evidence, when you
    can read its target. A mirrored document's words need the revision it reports."""

    org: str
    namespace: str
    report_id: str = Field(min_length=1, max_length=64)


class KnowledgeReport(BaseModel):
    report_id: str
    version: int
    kind: ReportKindWire
    state: ReportStateWire
    target_kind: TargetKindWire = ""
    target_key: str = ""
    target_version: int = 0
    # The same version as a decimal string, exact for a JavaScript caller (a memory
    # version is above 2^53, which JSON.parse rounds). Set from `target_version`.
    target_version_text: str = ""
    reporter: str
    assignee: str = ""
    created_at: datetime
    updated_at: datetime

    @model_validator(mode="after")
    def _target_version_text(self) -> KnowledgeReport:
        self.target_version_text = str(self.target_version)
        return self


class KnowledgeReportDetail(KnowledgeReport):
    # True when the target changed or was deleted since the report was filed.
    target_changed: bool = False
    problem: str
    suggested_correction: str = ""
    run_id: str = ""
    evidence: list[str] = Field(default_factory=list)
    related: list[str] = Field(default_factory=list)
    reason: str = ""
    resolution_revision: str = Field(
        default="",
        description="The revision the report was resolved with: the target's, or the one"
        " the server read at the reference below.",
    )
    resolution_kind: ResolutionKindWire = Field(
        default="",
        description="For a resolved report with no target: what holds the knowledge now,"
        " memory, shared or document; empty otherwise.",
    )
    resolution_key: str = Field(
        default="", description="That memory's key or that document's source URI."
    )
    resolution_agent: str = Field(
        default="", description="For kind memory: the agent the row is stored under."
    )
    # False when the caller cannot read the target now, or it is gone: a maintainer then
    # sees the report without its words, as for a mirrored copy that changed since.
    target_readable: bool = True
    filed_by_me: bool = Field(
        default=False, description="True when the person behind your token filed this report."
    )
    target_agent: str = Field(
        default="",
        description="The agent of the memory row the report is about; empty for a document,"
        " no target, or a row you cannot read now.",
    )
    target_user_id: str = Field(
        default="", description="The user_id of that memory row; empty as target_agent is."
    )
    target_session_id: str = Field(
        default="", description="The session_id of that memory row; empty as target_agent is."
    )


class KnowledgeReportsGetOutput(BaseModel):
    found: bool
    report: KnowledgeReportDetail | None = None


class KnowledgeReportsListInput(BaseModel):
    """The namespace's report queue, newest change first: every report for an admin, the
    reports you filed for anyone else. Rows carry no problem text, correction or target
    state: open one with knowledge.reports.get."""

    org: str
    namespace: str
    states: list[ReportStateWire] = Field(default_factory=list)
    kinds: list[ReportKindWire] = Field(default_factory=list)
    target_kind: TargetKindWire = ""
    target_key: str = Field(default="", max_length=512)
    assignee: str = Field(default="", max_length=256)
    reporter: str = Field(default="", max_length=256)
    assigned_to_me: bool = Field(
        default=False,
        description="Only reports whose assignee is the person behind your token; not"
        " accepted beside `assignee`.",
    )
    filed_by_me: bool = Field(
        default=False,
        description="Only reports the person behind your token filed; not accepted beside"
        " `reporter`.",
    )
    limit: int = Field(default=50, ge=1, le=200)

    @model_validator(mode="after")
    def _one_person_filter_each(self) -> KnowledgeReportsListInput:
        # The server folds the token onto the stored person; a name beside it would be a
        # second, possibly different, person for the same column.
        if self.assigned_to_me and self.assignee:
            raise ValueError("send `assigned_to_me` or `assignee`, not both")
        if self.filed_by_me and self.reporter:
            raise ValueError("send `filed_by_me` or `reporter`, not both")
        return self


class KnowledgeReportsListOutput(BaseModel):
    reports: list[KnowledgeReport] = Field(default_factory=list)
    truncated: bool = Field(
        default=False,
        description="True when more reports match than `limit`; narrow the filters to see"
        " the rest.",
    )


class KnowledgeReportsUpdateInput(BaseModel):
    """A maintainer takes, releases, asks for evidence on, resolves, dismisses or reopens
    a report, or links related reports. dismiss, request_evidence and reopen need a
    reason. resolve names the published revision that corrected the target; a report with
    no target is resolved by naming the memory or document that now holds the knowledge."""

    org: str
    namespace: str
    report_id: str = Field(min_length=1, max_length=64)
    action: ReportActionWire | None = None
    reason: str = Field(default="", max_length=2000)
    resolution_revision: str = Field(
        default="",
        max_length=128,
        description="For a report about a memory or document: the revision that corrected"
        " it. Send none with resolution_kind: the server reads that revision.",
    )
    resolution_kind: ResolutionKindWire = Field(
        default="",
        description="For a report with no target: what holds the knowledge now, memory (a"
        " row stored under no user), shared (the namespace's shared copy) or document.",
    )
    resolution_key: str = Field(
        default="",
        max_length=512,
        description="With resolution_kind: the memory key, or the document's source URI.",
    )
    resolution_agent: str = Field(
        default="",
        max_length=256,
        description="With resolution_kind memory: the agent the row is stored under.",
    )
    related: list[str] = Field(default_factory=list, description="Report ids to link.")
    expected_version: int | None = Field(
        default=None, ge=1, description="Refuse when the report changed since this version."
    )


class KnowledgeReportsUpdateOutput(BaseModel):
    report_id: str
    state: ReportStateWire
    version: int


class KnowledgeReportsEvidenceInput(BaseModel):
    """The reporter adds evidence to their own report, for example after a maintainer
    asked for it. The report goes back to its maintainer, or to the queue."""

    org: str
    namespace: str
    report_id: str = Field(min_length=1, max_length=64)
    evidence: list[str] = Field(min_length=1, description=_EVIDENCE_HELP)


class KnowledgeReportsEvidenceOutput(BaseModel):
    report_id: str
    state: ReportStateWire
    version: int
