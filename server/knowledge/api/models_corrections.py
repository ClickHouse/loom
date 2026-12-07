"""Wire models of `knowledge.corrections.*`."""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field, field_validator, model_validator

from server.core.naming import named
from server.knowledge.domain.corrections import ID_PATTERN

CorrectionStateWire = Literal["open", "closed", "cancelled"]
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
