"""Wire models of `knowledge.source.locate`: where Loom stands on links or stored
addresses, as a namespace admin checks them (docs/architecture/document-sources.md,
Check a link)."""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel, Field, StringConstraints

from server.core.hashing import valid_unicode
from server.knowledge.domain.source_locate import (
    ENTRY_MAX_CHARS,
    LOCATE_MAX_ENTRIES,
    MATCHES_MAX,
    LocateState,
)


def _encodable(entry: str) -> str:
    # No stored address or link holds a lone surrogate, and no statement can bind one.
    if not valid_unicode(entry):
        raise ValueError(
            "an entry holds a lone surrogate (half of a UTF-16 pair), which UTF-8 cannot encode"
        )
    return entry


# A link or stored address as the op takes it; `resolve_entry` takes one by the same rules.
LocateEntry = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=ENTRY_MAX_CHARS),
    AfterValidator(_encodable),
]


class KnowledgeSourceLocateInput(BaseModel):
    """Where Loom stands on links or stored addresses: every document each names, with its
    source, state and address, read from stored state alone, with no upstream call. A
    namespace admin may."""

    org: str = Field(..., description="The org.")
    namespace: str = Field(..., description="The namespace whose sources to look in.")
    entries: list[LocateEntry] = Field(
        ...,
        min_length=1,
        max_length=LOCATE_MAX_ENTRIES,
        description=f"Links or stored addresses, 1 to {LOCATE_MAX_ENTRIES}; answered in this "
        "order.",
    )
    source: str = Field(
        default="", description="Look only at this source of the namespace; '' for all."
    )


class KnowledgeSourceLocateHolder(BaseModel):
    """A person erasure's active entry that holds the match's address."""

    entry_id: str = Field(..., description="The keep-out entry's id.")
    created_at: str = Field(..., description="When the entry was made, ISO UTC.")
    whole: bool = Field(
        ...,
        description="The entry keeps the document out whole; false when it keeps out only "
        "the person's turns of a document that stays stored.",
    )


class KnowledgeSourceLocateMatch(BaseModel):
    """One document an entry names. A document read per item that the caller's access
    does not admit answers its source, kind and `listing_state` alone, the rest empty."""

    source: str = Field(default="", description="The source's name; '' when none is known.")
    kind: str = Field(default="", description="The source kind.")
    state: LocateState | Literal[""] = Field(
        default="",
        description="indexed, excluded, retired, pending, withheld or not_seen; '' for an "
        "item the caller is not admitted to.",
    )
    address: str = Field(default="", description="The document's address as Loom stores it.")
    reason: str = Field(
        default="",
        description="Why the state holds: `person` (kept out by a person erasure), an unread "
        "reason, `acl_stale`, `unverified_copy` or `stale_copy` (a copy no worker verified in "
        "time), `deletion` (its source's deletion clock is past its bound), a removal's cause "
        "or `not_listed`; '' when indexed.",
    )
    rule_id: str = Field(default="", description="The rule that keeps it out, when one does.")
    holders: list[KnowledgeSourceLocateHolder] = Field(
        default_factory=list,
        description="Every active keep-out entry that holds the address, oldest first.",
    )
    listing_state: str = Field(
        default="",
        description="fresh, stale or unknown: how current the source's listing is, for an "
        "item the caller is not admitted to; '' otherwise.",
    )
    seen_at: str = Field(
        default="", description="When the source's listing recorded it unread, ISO UTC."
    )


class KnowledgeSourceLocateUnrecognised(BaseModel):
    """An entry no link form, link pattern, stored link or address names."""

    state: Literal["unrecognised"] = "unrecognised"
    message: str = Field(..., description="What to give instead.")
    kinds_not_reading: list[str] = Field(
        default_factory=list,
        description="The source kinds whose host the link is on and whose link forms do "
        "not read it.",
    )
    sources_without_pattern: list[str] = Field(
        default_factory=list,
        description="Of the sources looked in, those that run a spec and read no link "
        "pattern from it, sorted: a spec that declares none, or one whose fixture check of it "
        "has not passed.",
    )


class KnowledgeSourceLocateEntry(BaseModel):
    entry: str = Field(..., description="The entry as given.")
    matches: list[KnowledgeSourceLocateMatch] = Field(
        default_factory=list,
        description=f"Each distinct document the entry names, at most {MATCHES_MAX}.",
    )
    more: bool = Field(default=False, description=f"More than {MATCHES_MAX} documents match.")
    unrecognised: KnowledgeSourceLocateUnrecognised | None = Field(
        default=None, description="Set when the entry names no document."
    )


class KnowledgeSourceLocateOutput(BaseModel):
    entries: list[KnowledgeSourceLocateEntry] = Field(
        default_factory=list, description="One answer per entry, in the order given."
    )
