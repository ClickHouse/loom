"""Wire models for `curator.status`: what in a namespace needs a person. The proposal
queue's counts, the accepted facts that were reported harmful or failed graded runs, and
the facts whose linked code or source document changed, each with the write that fixes
it. Nothing is stored and no model is called."""

from __future__ import annotations

from pydantic import BaseModel, Field

from server.identity.api.models_namespace_tune import TuneApply
from server.memory.domain.curator import Section


class CuratorStatusInput(BaseModel):
    """Report a namespace's proposal queue and the facts that need a second look.
    Read-only, for a namespace admin: nothing is changed, and each finding names the
    write that fixes it for a person to run."""

    org: str
    namespace: str
    # The sections to compute: `proposals`, `flagged`, `stale`; empty (the default)
    # computes all of them.
    sections: list[Section] = Field(default_factory=list)
    # Findings returned per section, 1 to 50 (default 20).
    limit: int = Field(default=20, ge=1, le=50)


class CuratorProposals(BaseModel):
    """The proposal queue in counts; no proposal's value is read."""

    # Proposals waiting for a decision.
    pending: int = 0
    # Days the oldest pending proposal has waited; 0 when none is pending.
    oldest_days: int = 0
    # Facts first written as a proposal in the last 7 days, whatever was decided since.
    filed_7d: int = 0
    # Proposals accepted or rejected in the last 7 days.
    decided_7d: int = 0
    # True when `pending` is over the most proposals memory.proposals reads for one
    # listing (`memory_proposals_scan_cap`): the listing shows the newest of them.
    over_scan_cap: bool = False
    # Why the section could not be computed, or "".
    unavailable: str = ""


class CuratorFinding(BaseModel):
    """One fact that needs a second look, and the write that fixes it."""

    # The fact's stable id, the one its write is addressed by.
    memory_id: str
    # The fact's key.
    memory_key: str
    # Why the fact is listed: `harm_reported`, `graded_fails`, `stale_link` or
    # `source_changed`.
    code: str
    # The code in words, the same on every surface.
    title: str
    # How many reports or failed runs the fact has; 0 for a code that counts nothing.
    count: int = 0
    # What the finding points at: for `stale_link` the linked file and definition.
    ref: str = ""
    # The write that fixes the fact, with its id and the content hash memory.get serves for
    # it filled in and the new value left to the person. Null for a fact whose hash a
    # report does not cite: a high-sensitivity fact, or a value over
    # `namespace_report_hash_max_bytes`.
    apply: TuneApply | None = None


class CuratorFindings(BaseModel):
    """One section's findings, or why it has none to show."""

    items: list[CuratorFinding] = Field(default_factory=list)
    # `too_large` when a read behind the section reached its scan cap: `items` is empty
    # because a cut list would read as complete. "" when the section was computed.
    unavailable: str = ""


class CuratorStatusOutput(BaseModel):
    """Each section asked for; a section not asked for is null."""

    # The proposal queue in counts: how many wait, how long the oldest has waited, and how
    # many were filed and decided in the last 7 days.
    proposals: CuratorProposals | None = None
    # Accepted facts with a harm report, most reports first, then those that runs graded
    # `fail` relied on, most failed runs first. A conflicted fact is left to the
    # conflicts list.
    flagged: CuratorFindings | None = None
    # Served facts with a stale code link, newest check first, then those tagged
    # `source-changed`, newest write first.
    stale: CuratorFindings | None = None
