"""Wire models of `knowledge.corrections.*`."""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field, field_validator, model_validator

from server.core.naming import named
from server.knowledge.domain.corrections import ID_PATTERN, MAX_REPORT_ID_CHARS

CorrectionStateWire = Literal["open", "closed", "cancelled"]
CorrectionPlanStateWire = Literal[
    "awaiting_review", "partly_applied", "applied", "rejected", "stale"
]
CorrectionRefKindWire = Literal["report", "memory", "document", "gap", "run", "reflection"]

_INPUTS_HELP = (
    "References only, never copied text: report:<report_id>, memory:<memory_id>,"
    " document:<source URI>, gap:<id>, run:<id> or reflection:<id>."
)


class CorrectionLimits(BaseModel):
    max_stages: int = Field(default=20, ge=1, le=20, description="Stages the host may record.")
    max_refs: int = Field(
        default=50, ge=1, le=50, description="References the host's stages may cite in all."
    )
    max_usd: float = Field(
        default=0, ge=0, le=1000, description="The spend in US dollars the host may report."
    )
    max_idle_s: int = Field(
        default=3600,
        ge=60,
        le=86400,
        description="Seconds without a write after which an open correction reads as interrupted.",
    )


class KnowledgeCorrectionsOpenInput(BaseModel):
    """Open a correction: the record of one investigation of doubtful shared knowledge,
    with the revision of each input as you read it now. You must be able to read every
    input: a report, as its filer or an admin of the namespace; a gap, as an admin; any
    other kind, as whoever reads the record. Opening the same inputs again returns your
    open correction with `resumed: true`. A correction changes no memory."""

    org: str
    namespace: str
    agent: str = "-"
    user_id: str = "-"
    session_id: str = "-"
    inputs: list[str] = Field(min_length=1, max_length=10, description=_INPUTS_HELP)
    limits: CorrectionLimits = Field(default_factory=CorrectionLimits)
    run_id: str = Field(
        default="",
        max_length=128,
        description="The run that investigates; '-' and the empty string both mean no run.",
    )

    @field_validator("run_id")
    @classmethod
    def _no_run(cls, v: str) -> str:
        # The SDKs send "-" on a call that names no run: stored as none.
        return named(v) or ""


class CorrectionInput(BaseModel):
    ref: str = Field(
        description="The reference as it was opened; empty when you cannot read the input now."
    )
    kind: CorrectionRefKindWire
    revision: int = Field(
        default=0,
        description="The report or memory version, or the document revision, read at the"
        " open; 0 for a kind with no revision.",
    )
    # The same number as a decimal string, exact for a JavaScript caller (a memory version
    # is above 2^53, which JSON.parse rounds). Set from `revision`.
    revision_text: str = ""
    sha256: str = Field(
        default="", description="The content_sha256 read at the open, where the kind has one."
    )

    @model_validator(mode="after")
    def _revision_text(self) -> CorrectionInput:
        self.revision_text = str(self.revision)
        return self


class Correction(BaseModel):
    correction_id: str
    version: int
    namespace: str
    agent: str
    user_id: str
    session_id: str
    opened_by: str
    attempt: int
    run_id: str = ""
    state: CorrectionStateWire
    result: str = ""
    reason: str = ""
    decided_by: str = Field(
        default="",
        description="The person who cancelled the correction, or the cancelling token's own"
        " subject when no person stands behind it; '-' with no token, empty while nobody has.",
    )
    cost_usd: float = 0
    limits: CorrectionLimits
    inputs: list[CorrectionInput] = Field(default_factory=list)
    interrupted: bool = Field(
        default=False,
        description="True when the correction is open and has had no write for longer than"
        " its max_idle_s: its host stopped. Open the same inputs again to resume it.",
    )
    actions: list[str] = Field(
        default_factory=list,
        description="The review calls you may make on this correction now, each named by its"
        " op's last word.",
    )
    action_reasons: dict[str, str] = Field(
        default_factory=dict,
        description="For each review call not offered, one reason code.",
    )
    opened_at: datetime
    updated_at: datetime


class KnowledgeCorrectionsOpenOutput(BaseModel):
    correction: Correction
    resumed: bool = Field(
        description="True when this answer is the correction an earlier open stored."
    )


class KnowledgeCorrectionsGetInput(BaseModel):
    """One correction, for its opener or an admin of the namespace; anyone else is answered
    as for an id that does not exist. An input you cannot read now is served with its kind
    alone."""

    org: str
    namespace: str
    correction_id: str = Field(pattern=ID_PATTERN, max_length=32)


class KnowledgeCorrectionsGetOutput(BaseModel):
    found: bool
    correction: Correction | None = None


class KnowledgeCorrectionsListInput(BaseModel):
    """The namespace's corrections, newest change first: all of them for an admin of the
    namespace, your own for anyone else. Each filter narrows the list, and a page holds
    `limit` rows while more match. Pass `next_cursor` back as `cursor` for the next page."""

    org: str
    namespace: str
    states: list[CorrectionStateWire] | None = Field(
        default=None,
        max_length=3,
        description="Only corrections in one of these states; empty means any.",
    )
    plan_states: list[CorrectionPlanStateWire] | None = Field(
        default=None,
        max_length=5,
        description="Only corrections whose change plan is in one of these states; empty"
        " means any.",
    )
    interrupted: bool | None = Field(
        default=None,
        description="true: only open corrections with no write for longer than their"
        " max_idle_s. false: only the others. Omitted: both.",
    )
    report_id: str = Field(
        default="",
        max_length=MAX_REPORT_ID_CHARS,
        description="Only corrections opened on this knowledge report.",
    )
    limit: int = Field(default=50, ge=1, le=100, description="Rows in one page.")
    cursor: str = Field(
        default="",
        max_length=512,
        description="The next_cursor of the page before, for the same org and namespace.",
    )


class CorrectionListItem(BaseModel):
    correction_id: str
    version: int
    state: CorrectionStateWire
    result: str = ""
    plan_state: str = Field(
        default="", description="The state of the correction's change plan; empty with no plan."
    )
    plan_items: int = Field(default=0, description="Changes in the plan; 0 with no plan.")
    applied_items: int = Field(default=0, description="Changes of the plan that are applied.")
    opened_by: str
    report_ids: list[str] = Field(default_factory=list)
    attempt: int
    cost_usd: float = 0
    interrupted: bool = Field(
        default=False,
        description="True when the correction is open and has had no write for longer than"
        " its max_idle_s, by the store's clock.",
    )
    opened_at: datetime
    updated_at: datetime


class KnowledgeCorrectionsListOutput(BaseModel):
    items: list[CorrectionListItem] = Field(default_factory=list)
    next_cursor: str = Field(
        default="", description="Pass as `cursor` for the next page; empty on the last page."
    )


class KnowledgeCorrectionsCancelInput(BaseModel):
    """End an open correction, as its opener or an admin of the namespace; anyone else is
    answered as for an id that does not exist. Cancelling a cancelled correction answers
    it as stored, and a closed one is refused. The next open of the same inputs is a new
    attempt."""

    org: str
    namespace: str
    correction_id: str = Field(pattern=ID_PATTERN, max_length=32)
    reason: str = Field(
        max_length=2000,
        description="Why, stored with the correction: 1 to 500 characters once trimmed, with"
        " no credential, card or identity number or PIN.",
    )


class KnowledgeCorrectionsCancelOutput(BaseModel):
    correction: Correction
