"""What a source exposes to every reader of its collection, and the Who reads offers a
dry run answers: the wire models the source and grant ops share."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field


class KnowledgeSourcePathOffer(BaseModel):
    """A permission path a dry run offers: an `access` value the add, or the assignment,
    takes."""

    access: Literal["namespace", "mirrored", "observed"] = Field(
        description="The value to send as `access`: `namespace` (every reader of the "
        "collection), `mirrored` (each copy's upstream list), `observed` (the presenters "
        "whose own account lists the item)."
    )
    needs_ack: bool = Field(
        description="Whether picking it needs collection_wide_ack: the dry run's ack_hash."
    )
    word: str = Field(
        default="", description="The capability word the kind proved for it; '' for none needed."
    )


class KnowledgeSourceExposureRoot(BaseModel):
    """An object at the top of what a source exposes."""

    id: str
    # '' when no read gave it.
    title: str = ""
    # `page`, `database`, `data_source`, `container` for a kind with no page tree, or
    # `mailbox` for a mail source's mailbox, whose id is its address.
    kind: str
    # The items under it, a mailbox's threads; None when not counted.
    items: int | None = None
    # The people the upstream lists as reading it, a mailbox's delegates or members as
    # its worker last listed them in full; None when not reported.
    members: int | None = None


class KnowledgeSourceExposure(BaseModel):
    """What a source exposes to every reader of its collection."""

    # The roots, the largest first, at most 200.
    roots: list[KnowledgeSourceExposureRoot] = Field(default_factory=list)
    # Roots past the 200 named.
    more_roots: int = 0
    # Items under no named root.
    other: int = 0
    # Every item counted, roots included.
    counted: int = 0
    # False when the reading stopped short of everything.
    complete: bool = True
    # `flagged` when the upstream reports roots fewer people open than the source's
    # credential (`flagged` lists them), else `not_reported`.
    narrower: str = "not_reported"
    flagged: list[str] = Field(default_factory=list)
