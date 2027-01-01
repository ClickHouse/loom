"""Wire models of `memory.publish_request` and `memory.publish_decline`: a person whose row
was kept asks the people who could disclose it to publish it to a target, and one of them
declines (docs/architecture/labels.md, "Publication requests")."""

from __future__ import annotations

from datetime import datetime
from typing import Literal, Self

from pydantic import BaseModel, Field, model_validator

from server.core.naming import NAMESPACE_MAX_LEN

RequestState = Literal["open", "declined", "published", "withdrawn", "gone"]


class PublicationRequestView(BaseModel):
    """A publication request of a row as its person reads it."""

    request_id: str = Field(..., description="The request.")
    state: RequestState = Field(
        ...,
        description="open; declined by a holder; published to its target; withdrawn, as the "
        "memory changed after it; or gone, as the memory was deleted, moved or erased.",
    )
    target: str = Field(..., description="The namespace the row is asked to be published to.")
    opened_at: datetime = Field(..., description="When it was opened.")
    closed_at: datetime | None = Field(default=None, description="When it closed; null while open.")
    holders: list[str] = Field(
        default_factory=list, description="The people it asked, who could publish the row."
    )


class MemoryPublishRequestInput(BaseModel):
    """Ask the people who could publish your kept memory to publish it to a namespace you name.
    Only the row's person asks, on their own call: an agent's tool connection or a bot acting
    for them is refused. A row kept for anyone else is answered as a missing row."""

    org: str = Field(..., description="The org.")
    memory_id: str = Field(..., max_length=64, description="The kept row.")
    target: str | None = Field(
        default=None,
        min_length=1,
        max_length=NAMESPACE_MAX_LEN,
        description="The namespace to publish it to; only a dry run may leave it out, to read "
        "the row's last request.",
    )
    dry_run: bool = Field(
        default=False,
        description="Set true to read the request and eligible publishers without writing, "
        "even if an existing request has no eligible publisher left (default false).",
    )

    @model_validator(mode="after")
    def _target_or_dry_run(self) -> Self:
        if self.target is None and not self.dry_run:
            raise ValueError("Name the target to publish to; only a dry run may leave it out.")
        return self


class MemoryPublishRequestOutput(BaseModel):
    found: bool = Field(
        default=True, description="False when no row kept for you has this id; nothing else set."
    )
    dry_run: bool = Field(default=False, description="True when nothing was stored.")
    requested: bool = Field(
        default=False,
        description="True when this call opened the request; false for a dry run, and when an "
        "open request of the row to the target naming the same people was there already.",
    )
    holders: list[str] = Field(
        default_factory=list,
        description="Who could publish the row to `target`: the declassify role on each item's "
        "collection, a place on every item's list, writer on the target and a place on the "
        "row's other label entries. With no target, who could publish it to the target of "
        "the row's open request; empty when none is open.",
    )
    request: PublicationRequestView | None = Field(
        default=None,
        description="The row's open or last request to `target`, or to any target when the dry "
        "run names none; null for none.",
    )


class MemoryPublishDeclineInput(BaseModel):
    """Decline a publication request that names you; its person sees it declined."""

    org: str = Field(..., description="The org.")
    request_id: str = Field(..., min_length=1, max_length=64, description="The open request.")


class MemoryPublishDeclineOutput(BaseModel):
    declined: bool = Field(
        ...,
        description="True when the request was open and names you; false, with nothing "
        "changed, for one that does not, is closed, or is not there.",
    )


__all__ = [
    "MemoryPublishDeclineInput",
    "MemoryPublishDeclineOutput",
    "MemoryPublishRequestInput",
    "MemoryPublishRequestOutput",
    "PublicationRequestView",
    "RequestState",
]
