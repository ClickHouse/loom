"""Wire models for `curator.status`: what in a namespace needs a person. The proposal
queue's counts, the accepted facts that were reported harmful or failed graded runs, the
facts whose linked code or source document changed, the startup budget the guide and the
pinned facts spend, and the facts to pin or unpin, each finding with the write that
applies it; and whether the curator's scheduled pass runs in the namespace, with its
newest pass. Nothing is stored and no model is called."""

from __future__ import annotations

from pydantic import BaseModel, Field

from server.identity.api.models_namespace_tune import TuneApply
from server.memory.domain.curator import Section, State


class CuratorStatusInput(BaseModel):
    """Report what in a namespace needs a person and what its sessions start with.
    The proposal queue, the facts that need a second look, the startup budget and the
    facts to pin or unpin, and whether the curator's scheduled pass runs there. Read-only,
    for a namespace admin: nothing is changed, and each finding names the write that
    applies it for a person to run."""

    org: str
    namespace: str
    # The sections to compute: `proposals`, `flagged`, `stale`, `primer`, `pin`, `unpin`;
    # empty (the default) computes all of them.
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


class CuratorPrimer(BaseModel):
    """What every session of the namespace starts with, against its startup budgets.
    The guide and the pinned facts in estimated tokens, each against the startup
    context's budget for it. It names no write: a person edits the guide with
    `namespace.guide_set`, and the `unpin` section lists the pins to lift."""

    # The namespace's guide as the startup context shows it; 0 when it has none.
    guide_tokens: int
    # The startup context's budget for the guide.
    guide_budget_tokens: int
    # The served facts that are pinned.
    pinned: int
    # Their values, each as the startup context prints it.
    pinned_tokens: int
    # The startup context's budget for its memories section, which the pinned facts lead.
    pinned_budget_tokens: int
    # True when the guide or the pinned facts are over their budget.
    over: bool
    # `too_large` when the namespace holds more pinned facts than the section reads:
    # `pinned` and `pinned_tokens` are then 0, not computed, and `over` is true, since
    # that many pins are over their budget. "" when the section was computed.
    unavailable: str = ""


class CuratorFinding(BaseModel):
    """One fact that needs a second look, and the write that applies the finding."""

    # The fact's stable id, the one `memory.update_by_id` is addressed by.
    memory_id: str
    # The fact's key.
    memory_key: str
    # Why the fact is listed: `harm_reported`, `graded_fails`, `stale_link`,
    # `source_changed`, `served_often`, `unused_pin` or `over_budget_pin`.
    code: str
    # The code in words, the same on every surface.
    title: str
    # How many reports or failed runs the fact has, the days it was served on
    # (`served_often`) or its `used` labels of the last 30 days (`over_budget_pin`); 0
    # for a code that counts nothing.
    count: int = 0
    # What the finding points at: for `stale_link` the linked file and definition.
    ref: str = ""
    # The write that applies the finding. For a flagged or stale fact and for a pin
    # candidate it carries the content hash memory.get serves for the fact, and leaves
    # the value to the person. Null for such a fact whose hash a report does not cite: a
    # high-sensitivity fact, or a value over `namespace_report_hash_max_bytes`. An unpin
    # carries no hash and is complete.
    apply: TuneApply | None = None


class CuratorFindings(BaseModel):
    """One section's findings, or why it has none to show."""

    items: list[CuratorFinding] = Field(default_factory=list)
    # `too_large` when a read behind the section reached its scan cap: `items` is empty
    # because a cut list would read as complete. `no_usage_labels` for the `unpin`
    # section of a namespace where no fact has a `used` label: a pin without one is not
    # known to be unused there. "" when the section was computed.
    unavailable: str = ""


class CuratorLastPass(BaseModel):
    """The namespace's newest scheduled pass, from its row of the run ledger."""

    # The pass row's id, the one `run.get` and `run.list` serve it under.
    run_id: str
    # When the pass started, as the run ledger serves it.
    started_at: str
    # The row's status: `active` while the pass runs, then `completed` or `failed`.
    status: str
    # How the pass ended: `ok`, `time_bound`, `mode_changed`, `erasure`, `error` or
    # `abandoned`; '' while it runs, and for a row whose metadata cannot be read.
    outcome: str
    # Milliseconds from the pass's start to the write that closed its row; 0 while it runs.
    duration_ms: int
    # The mode the pass ran in; '' for a row whose metadata cannot be read.
    mode: str
    # What the pass counted, by section; a section it did not count has no entry.
    counts: dict[str, int] = Field(default_factory=dict)


class CuratorStatusOutput(BaseModel):
    """Whether the curator's scheduled pass runs in the namespace, with its newest pass,
    and each section asked for; a section not asked for is null."""

    # The curator mode the namespace's registry row holds, `off` for a namespace that set
    # none or takes none; '' from a build that does not state it.
    mode: str = ""
    # Whether the scheduled pass runs in the namespace, the first that holds: `off` (the
    # mode is `off`), `deployment_off` (the mode is on, and the deployment's switch is off
    # or a replica is below the mode's migration), `waiting` (on, with no pass yet),
    # `overdue` (the next pass is more than 600 s late), `failed` (the newest pass
    # failed), `ok`. Null from a build that does not state it.
    state: State | None = None
    # When the next pass is due: the newest pass's start plus the cadence, or the time of
    # the call for a namespace with no pass. Null when the state is `off` or
    # `deployment_off`.
    next_due_at: str | None = None
    # The newest pass, whatever the mode is now; null when the namespace has none.
    last_pass: CuratorLastPass | None = None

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
    # The tokens the guide and the pinned facts spend of the startup context's budgets.
    primer: CuratorPrimer | None = None
    # Served facts that are not pinned and were served on at least 3 of the last 7 days,
    # most days first.
    pin: CuratorFindings | None = None
    # Pinned facts with no `used` label in 30 days, then, while the other pins are over
    # the budget, the least used of them first.
    unpin: CuratorFindings | None = None
