"""Wire models of `knowledge.source.list_org`: every document source of an org, every
live registration with recent legs and every registration of an upstream another one
also reads, in the namespaces the caller's org-wide scope reads, as the dashboard's
Health → Sources lists them (docs/features/knowledge.md, Every source's health)."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Literal, Self, get_args

from pydantic import BaseModel, Field, StringConstraints, model_validator

from server.core.read_envelope import Envelope, NextCall, SourceState
from server.knowledge.api.models_catalog import KnowledgeSourceRate
from server.knowledge.api.models_source_progress import (
    LAST_GOOD_DESCRIPTION,
    PROGRESS_DESCRIPTION,
    KnowledgeSourcePass,
    KnowledgeSourceProgress,
)
from server.knowledge.api.models_sources import (
    DependencyHoldOut,
    FailedCountsOut,
    KnowledgeSourceDisabled,
    KnowledgeSourceRegistration,
    ProbeOut,
)
from server.knowledge.domain.source_containers import CONTAINER_NAME_MAX

# The most rows one page holds.
LIST_ORG_PAGE_MAX = 200  # not a setting: a wire bound clients validate against
# The most kinds one call filters by.
LIST_ORG_KINDS_MAX = 16  # not a setting: a wire bound clients validate against
# Who reads a registration's copies: every reader of its namespace, or each copy's readers.
CopiesRead = Literal["namespace", "mirrored", "observed"]


class SourceListOrgInput(BaseModel):
    """Every source of the org, a page at a time, for an org admin.

    It lists the namespaces you read. A synced row is a document source's sync state, last
    sync, bound and upstream rate; a live row is a live registration's breaker and its
    outcomes over the last day; a duplicates row is a registration of an upstream another
    registration of the org also reads, with the others."""

    org: str = Field(min_length=1, max_length=128)
    # synced: the document sources; live: the live registrations with a leg in the last
    # 24 hours or a breaker change in the last 7 days; duplicates: the registrations of an
    # upstream tenant that another registration also reads, which
    # knowledge.source.consolidate merges into one.
    rows: Literal["synced", "live", "duplicates"] = "synced"
    # Rows a page holds, at most 200.
    page_size: int = Field(default=50, ge=1, le=LIST_ORG_PAGE_MAX)
    # The cursor of the answer's `next`; it reads back only for the same org, rows and
    # filters.
    cursor: str | None = Field(default=None, max_length=1024)
    states: list[SourceState] | None = Field(
        default=None,
        min_length=1,
        max_length=len(get_args(SourceState)),
        description="Synced rows only: list the sources in these states; a page may then "
        "hold fewer rows than page_size, or none, and still carry `next`.",
    )
    kinds: list[Annotated[str, StringConstraints(min_length=1, max_length=64)]] | None = Field(
        default=None,
        min_length=1,
        max_length=LIST_ORG_KINDS_MAX,
        description="Synced rows only: list the sources of these kinds, as rows name them "
        "(gdrive, slack, mcp for a worker's registration, ...).",
    )

    @model_validator(mode="after")
    def _filters_synced_rows(self) -> Self:
        if self.rows != "synced" and (self.states or self.kinds):
            raise ValueError(
                f"states and kinds filter the synced rows; rows={self.rows} takes neither"
            )
        return self


class OrgSourceRow(BaseModel):
    # The namespace the source is registered in.
    namespace: str
    # The source's name, unique in its namespace.
    name: str
    # What it reads, as `knowledge.source.list` names it: gdrive, slack, ...; a worker's
    # registration reads `mcp`.
    kind: str
    # How current its copies are, by the rule a read's coverage and the catalogue card use;
    # a row that shows its rate also reads paused while that budget is paused.
    state: SourceState = "unknown"
    # When its last sync turn ended; null before the first.
    last_synced_at: datetime | None = None
    # The age its copies may reach before it reads as behind; null with none.
    lag_bound_s: int | None = None
    # The last turn's error, as the namespace's readers are shown it; empty for none, and
    # for a source with a shared connection where your labels may hide a document of the
    # namespace or could not be read, as knowledge.source.list withholds it there.
    detail: str = ""
    # Its upstream budget, for an admin of the namespace; null for anyone else, when the
    # budget store did not answer, and for a connected source, whose budget is its owner's
    # account connection's.
    rate: KnowledgeSourceRate | None = None
    # Whether the caller administers the row's namespace.
    can_retry: bool = False
    failed_counts: FailedCountsOut | None = Field(
        default=None,
        description="The source's failed items by class, as knowledge.source.list shows "
        "them; null for a source a worker syncs, a mirrored source, before a turn that read "
        "its waits, and for a source with a shared connection where your labels may hide a "
        "document of the namespace or could not be read.",
    )
    status: str = Field(
        "",
        description="The last turn's sync status, as knowledge.source.list shows it: ok, "
        "failed, rate_limited, upstream_disabled and the others; empty before any turn.",
    )
    disabled: KnowledgeSourceDisabled | None = Field(
        None,
        description="With status upstream_disabled: the reason, the admin action and when "
        "it was recorded.",
    )
    dependency_hold: DependencyHoldOut | None = Field(
        None,
        description="With status dependency_hold: the dependency the sync waits for, as "
        "knowledge.source.list shows it.",
    )
    probe: ProbeOut | None = Field(
        default=None,
        description="The source's last probe, as knowledge.source.list shows it; null "
        "before one, and for a source not shown to every reader of its namespace "
        "(mirrored, connected, crawl or a worker's).",
    )
    last_success_age_s: int | None = Field(
        default=None,
        ge=0,
        description="Seconds since the source's last successful sync pass, or since it was "
        "registered when none has succeeded: a failing source's age runs from its last "
        "successful pass. Null when no time is known.",
    )
    first_full_at: str = Field(
        default="",
        description="When the source's first complete listing ended, ISO UTC, as "
        "knowledge.source.list's `sync.first_full_at` shows it; empty until then, and for a "
        "source whose `sync` the caller is not shown there.",
    )
    last_full_at: str = Field(
        default="",
        description="When a listing of every document last completed, ISO UTC, as "
        "knowledge.source.list's `sync.last_full_at` shows it; empty when none has, for a "
        "source whose `sync` the caller is not shown there, and where that list withholds it.",
    )
    progress: KnowledgeSourceProgress | None = Field(default=None, description=PROGRESS_DESCRIPTION)
    last_good_pass: list[KnowledgeSourcePass] = Field(
        default_factory=list, description=LAST_GOOD_DESCRIPTION
    )
    lagging_container: str = Field(
        default="",
        max_length=CONTAINER_NAME_MAX,
        description="The channel, project, repository or board past the row's bound longest, as "
        "knowledge.source.list's `sync.lagging_container` names it, a Linear project by its "
        "id; empty when none is, for a source whose containers the namespace's readers are "
        "not shown, and for a source with a shared connection where your labels may hide a "
        "document of the namespace or could not be read.",
    )


class OrgSourceTotals(BaseModel):
    """The sources of every page of the caller's scope together, whatever the filters."""

    sources: int = Field(default=0, ge=0, description="The active sources in the caller's scope.")
    failing: int = Field(
        default=0,
        ge=0,
        description="Of those shown to every reader of their namespace, the ones whose last "
        "sync pass failed.",
    )


class OrgLiveRow(BaseModel):
    # The namespace the live source is registered in.
    namespace: str
    # The live source's name, unique in its namespace.
    name: str
    # The engine its legs query, such as clickhouse.
    engine: str
    # open when any live process's breaker is open, half_open when any is probing.
    breaker: Literal["closed", "open", "half_open"]
    # When the earliest open breaker opened; null unless one is open.
    opened_at: datetime | None = None
    # Legs over the last 24 hours by outcome: "<state>" or "<state>:<reason>".
    outcomes_24h: dict[str, int] = Field(default_factory=dict)
    # Live legs the org may run at once across the deployment (live_legs_in_flight_per_org),
    # the same on every row; each process takes a share.
    org_cap: int = 0


class OrgDuplicateOther(KnowledgeSourceRegistration):
    """Another registration of a duplicate's tenant, in a namespace you read."""

    # Why an administrator keeps it beside the others; '' for none.
    duplicate_reason: str = ""


class OrgDuplicateRow(BaseModel):
    """A registration of an upstream tenant that another registration also reads.

    Both stand in active namespaces you read, each holding its own credential and storing
    its own copies."""

    # The namespace the source is registered in.
    namespace: str
    # The source's name, unique in its namespace.
    name: str
    # What it reads, as knowledge.source.list names it: notion or linear.
    kind: str
    # The upstream tenant the registrations read, `<kind>:<tenant id>`: the rows of one
    # tenant are duplicates of one another.
    tenant: str
    # Who reads its copies: namespace (every reader of the namespace), or mirrored or
    # observed (each copy's readers, in the namespace's mirror).
    access: CopiesRead
    # Why an administrator keeps it beside the others (knowledge.source.update's
    # `duplicate_reason`, or a consolidation's `keep_reason`); '' for none.
    duplicate_reason: str = ""
    # The other registrations of its tenant in the active namespaces you read, by
    # namespace and name, each with its reason. A registration in a namespace you do not
    # read is neither named nor counted, and makes no row a duplicate.
    others: list[OrgDuplicateOther] = Field(default_factory=list)


class SourceListOrgOutput(Envelope):
    # The document sources, by namespace and name (rows=synced).
    sources: list[OrgSourceRow] = Field(default_factory=list)
    # The live registrations, by namespace and name (rows=live).
    live: list[OrgLiveRow] = Field(default_factory=list)
    # The registrations an upstream tenant has more than one of, by namespace and name
    # (rows=duplicates).
    duplicates: list[OrgDuplicateRow] = Field(default_factory=list)
    # The call that reads the next page; null on the last.
    next: NextCall | None = None
    totals: OrgSourceTotals | None = Field(
        default=None,
        description="On the first page of synced rows (no cursor): the sources of every page "
        "together; null on any other page, and when they could not be read (noted "
        "totals_unread).",
    )
    # Sync turns run at once on each pod that runs sync turns
    # (knowledge_source_sync_concurrency); null when this server does not report it.
    sync_concurrency: int | None = None
