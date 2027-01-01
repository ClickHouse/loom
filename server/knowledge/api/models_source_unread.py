"""What a document source's last full listing saw and did not read, as
`knowledge.source.list` and `knowledge.source.inspect` answer it to a namespace admin
(docs/architecture/document-sources.md, What Loom has not read)."""

from __future__ import annotations

from pydantic import BaseModel, Field

UNREAD_DESCRIPTION = (
    "What the source's last complete full listing saw and did not read, by reason, for a "
    "namespace admin; null for anyone else, before a listing was recorded, or when it could "
    "not be read (`unread_failed` in `degraded`). Of a source assigned with namespace "
    "access, where your labels may hide a document of the namespace, or could not be read, "
    "the listing alone, with no count or item and every reason in `uncounted`."
)


class UnreadItem(BaseModel):
    """One item the listing did not read, or one keep-out line.

    A keep-out line has `reason` `excluded`, `rule_id` `person`, no address, and the
    entry's id, date and document count."""

    reason: str = Field(
        ...,
        description="Why the item was not read: `excluded`, `not_member`, `pending_notice`, "
        "`acl_stale`, `ignored_label`, `creator_excluded`, `shared_channel`, `over_cap`, "
        "`too_large` or `over_budget`.",
    )
    address: str = Field(
        default="", description="The item's address as its source names it; '' on a keep-out line."
    )
    rule_id: str = Field(
        default="",
        description="The rule that kept the item out: a rule id, `retention`, "
        "`follow_exclude`, `label:<name>` for an ignored label, `creator:<index>` for the "
        "source item at that index that excludes the item's creator, or `person` on a "
        "keep-out line; '' for a reason no rule gives.",
    )
    item_key: str = Field(
        default="", description="The source item the address belongs to, such as `channel:<id>`."
    )
    seen_at: str = Field(
        default="",
        description="When the listing that did not read it was recorded, ISO UTC; '' on a "
        "keep-out line.",
    )
    entry_id: str = Field(default="", description="The keep-out entry's id, on a keep-out line.")
    created_at: str = Field(
        default="",
        description="When the keep-out entry was made, ISO UTC, on a keep-out line; '' when it "
        "could not be read.",
    )
    count: int = Field(
        default=0,
        ge=0,
        description="The documents the keep-out entry kept out whole, on a keep-out line.",
    )


class KnowledgeSourceUnread(BaseModel):
    """The summary of the source's last complete full listing."""

    listing_id: str = Field(
        ...,
        description="The id of the pass that made the listing; '' on a `private_only` answer.",
    )
    at: str = Field(
        ...,
        description="When the listing was recorded, ISO UTC; '' on a `private_only` answer.",
    )
    counts: dict[str, int] = Field(
        default_factory=dict,
        description="Items not read, by reason, only of the reasons counted: exact, except "
        "where a listing spans many turns (a Slack source's, a `notion` workspace's, a "
        "`github` source's), whose counts of items kept out one by one cover only what the "
        "turn that ended the listing kept out.",
    )
    uncounted: list[str] = Field(
        default_factory=list,
        description="The reasons whose count could not be read, or is withheld from you.",
    )
    truncated: bool = Field(
        default=False,
        description="Whether the sample leaves out an address the listing noted, or on inspect "
        "its rows expired; counts with no address never set it.",
    )
    items: list[UnreadItem] = Field(
        default_factory=list,
        description="One keep-out line per person erasure's entry that kept documents out, "
        "oldest first; on inspect then the sampled items, at most 500 a part.",
    )
    private_only: bool = Field(
        default=False,
        description="Whether every item of the source is private, so no one is shown its "
        "record and this answer holds nothing else.",
    )
