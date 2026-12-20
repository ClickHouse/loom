"""Wire models of `knowledge.source.held`: the credential-shaped values a source's
documents hold aside, listed, released into the text or purged."""

from __future__ import annotations

from datetime import datetime
from typing import Final, Literal

from pydantic import BaseModel, Field

HELD_LIST_MAX: Final = 200  # not a setting: the items one list answer holds


class KnowledgeSourceHeldInput(BaseModel):
    """List the values a source's documents hold aside (`hold` secret policy), or release
    or purge one. A release puts the value back into its document's text, which is then
    embedded and searchable; a purge replaces its placeholder with a mask and deletes the
    document's earlier versions and the sealed value for good. Both need `confirm` equal
    to the item id; without it the answer describes the item and changes nothing.
    Namespace admin; not served on MCP."""

    org: str = Field(..., description="The org.")
    namespace: str = Field(..., description="The namespace the source's documents live in.")
    name: str = Field(..., max_length=200, description="The source name.")
    action: Literal["list", "release", "purge"] = Field(
        default="list",
        description="`list` the held items, or `release` or `purge` the one `item_id` names.",
    )
    item_id: str = Field(
        default="",
        max_length=24,
        pattern=r"^[0-9a-f]{0,24}$",
        description="The held item to release or purge, from a list answer.",
    )
    confirm: str = Field(
        default="",
        max_length=24,
        description="The item id again, to confirm a release or a purge; without it the "
        "answer describes the item and changes nothing.",
    )
    cursor: str = Field(
        default="", max_length=1024, description="`next_cursor` of the previous list answer."
    )


class HeldItemOut(BaseModel):
    item_id: str = Field(..., description="The held item's id.")
    source_uri: str = Field(..., description="The document that holds the value.")
    title: str = Field(default="", description="The document's title.")
    kind: str = Field(..., description="The kind of credential the value reads as.")
    revision: int = Field(..., description="The document revision the item describes.")
    chunk_idx: int = Field(default=0, description="The chunk that holds the placeholder.")
    preview: str = Field(
        default="",
        description="The text around the value: its placeholder, with every other "
        "credential-shaped value masked.",
    )
    held_at: datetime = Field(..., description="When the value was first held.")


class KnowledgeSourceHeldOutput(BaseModel):
    items: list[HeldItemOut] = Field(
        default_factory=list,
        description="A list's held items of the documents' live revisions, at most 200.",
    )
    next_cursor: str = Field(
        default="", description="Send as `cursor` for the next page; '' on the last."
    )
    item_id: str = Field(default="", description="The item a release or a purge acted on.")
    state: Literal["", "released", "purged"] = Field(
        default="", description="The item's state after a release or a purge; '' for a list."
    )
    rewritten: bool = Field(
        default=False,
        description="True when the document was rewritten now; false: its next write "
        "applies the decision.",
    )
    revision: int = Field(
        default=0,
        description="The document revision the decision stands in: the rewrite's, or for "
        "a purge the revision below which every version was deleted; 0 when none was.",
    )
