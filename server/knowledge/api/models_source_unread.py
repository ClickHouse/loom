"""What a document source's last full listing saw and did not read, as
`knowledge.source.list` and `knowledge.source.inspect` answer it to a namespace admin
(docs/architecture/document-sources.md, What Loom has not read)."""

from __future__ import annotations

from pydantic import BaseModel, Field

UNREAD_DESCRIPTION = (
    "What the source's last complete full listing saw and did not read, by reason, to an "
    "administrator of the namespace: counts on list, and on inspect also a sample of the "
    "items. A platform admin is shown every item; any other administrator is not shown the "
    "items of a private channel or held in the mirror, and of a source whose copies are "
    "mirrored only `private_only`. A Slack source's listing spans many turns, and its "
    "`excluded` counts only what the turn that ended it kept out. Null before a listing was "
    "recorded, when it could not be read (noted in `degraded` as `unread_failed`), and to "
    "anyone else."
)


class UnreadItem(BaseModel):
    """One item the listing did not read, or one keep-out line: `reason` `excluded`,
    `rule_id` `person`, no address, and the entry's id, date and document count."""

    reason: str = Field(..., description="Why the item was not read: one of the reason ids.")
    address: str = Field(
        default="", description="The item's address as its source names it; '' on a keep-out line."
    )
    rule_id: str = Field(
        default="",
        description="The rule that kept the item out: a rule id, `retention`, "
        "`follow_exclude`, or `person` on a keep-out line; '' for a reason no rule gives.",
    )
    item_key: str = Field(
        default="", description="The source item the address belongs to, such as `channel:<id>`."
    )
    seen_at: str = Field(
        default="", description="When the listing saw it, ISO UTC; '' on a keep-out line."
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

    listing_id: str = Field(..., description="The id of the pass that made the listing.")
    at: str = Field(..., description="When the listing was recorded, ISO UTC.")
    counts: dict[str, int] = Field(
        default_factory=dict,
        description="Items not read, by reason: exact, and only of the reasons counted, so "
        "their sum is a total.",
    )
    uncounted: list[str] = Field(
        default_factory=list, description="The reasons whose count could not be read."
    )
    truncated: bool = Field(
        default=False, description="Whether the sample leaves out an item the listing did not read."
    )
    items: list[UnreadItem] = Field(
        default_factory=list,
        description="One keep-out line per person erasure's entry that kept documents out, "
        "oldest first; on inspect then the sampled items, at most 500 a part.",
    )
    private_only: bool = Field(
        default=False,
        description="Whether every item of the source is a private entry, whose record only "
        "platform admins are shown: then `listing_id` and `at` are '' and nothing is counted. "
        "Answered to any other administrator, from the source's configuration alone.",
    )
