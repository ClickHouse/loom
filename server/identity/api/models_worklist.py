"""Wire models for the namespace worklist: what waits for a person's decision in one
namespace, by kind. A live memory row is an item, with the retrieval reads its key was
served in; anything else that waits is an entry."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated

from pydantic import BaseModel, Field


class NamespaceWorklistInput(BaseModel):
    """List what waits for a person's decision in one namespace, by kind.

    An item names one memory row and carries no memory value; an entry names one waiting
    thing that is not a memory row. A kind says why its rows wait, and which operation
    and role settle them."""

    org: str
    namespace: str
    # Served reads are counted over this many UTC days, today included.
    window_days: int = Field(default=30, ge=1, le=90)
    # At most this many items or entries of each listed kind.
    limit: int = Field(default=10, ge=1, le=100)
    # The kinds whose items or entries are listed, by name: every kind when omitted, none
    # for an empty list. Every kind is counted either way. A name the server does not
    # know is skipped and returned in `unknown_kinds`.
    kinds: list[Annotated[str, Field(max_length=64)]] | None = Field(default=None, max_length=20)


class WorklistKind(BaseModel):
    kind: str
    # Everything of the kind that waits, listed or not.
    total: int
    # True when the kind holds more than `limit` lists.
    truncated: bool
    # Why a row of this kind waits.
    reason: str
    # The operation that settles a row of this kind, and the role it takes.
    settle_op: str
    settle_role: str
    # The lowest role that may list the kind: `viewer`, `writer` or `admin`.
    listing_role: str = "viewer"
    # True when the kind's read stopped at a scan cap: `total` is a floor.
    capped: bool = False


class WorklistItem(BaseModel):
    """One waiting row under one kind. A key with several live copies lists each copy."""

    kind: str
    memory_key: str
    memory_id: str
    version: int
    # The rest of the row's identity: with the key it addresses the row exactly.
    agent: str
    user_id: str
    session_id: str
    source_class: str
    sensitivity: str
    updated_at: datetime
    # Retrieval reads over the window that returned any live copy of the row's key in the
    # namespace; the copies of a key share the count.
    served_count: int
    # Distinct agents among those reads.
    served_agents: int
    # The newest of those reads; None when there is none.
    last_served_at: datetime | None
    # The row's own all-time totals, not its key's: the times an agent reported using
    # it, and the times one reported harm from it.
    used_count: int
    harm_count: int
    # Who verified the row, as `human:<subject>` or `process:<subject>`; '' when nobody
    # did, or the verification was revoked.
    verified_by: str = ""
    # When that verification was made; None when there is none.
    verified_at: datetime | None = None


class WorklistEntry(BaseModel):
    """One waiting thing that is not a memory row. It carries no count and no value or
    text of the thing it names."""

    kind: str
    # What waits: `memory`, `document`, `definition`, `skill`, `report` or `correction`.
    target_kind: str
    target_key: str
    # The target's agent; '-' when it has none.
    agent: str
    # The id the settling operation takes; '' when the target's key is the address.
    ref: str
    # The revision that waits, for a target with numbered revisions; None otherwise. It
    # is never a memory version.
    revision: int | None
    # The kind's own state word.
    state: str
    # The short name a list shows.
    label: str
    # Since when it waits, in UTC.
    waiting_since: datetime


class WorklistNotListed(BaseModel):
    """A kind that was not read for the caller. It has no total: nothing here says
    whether anything of the kind waits."""

    kind: str
    # `role`: the kind's `listing_role` is above the caller's role on the namespace.
    # `unavailable`: the kind's read failed.
    cause: str
    listing_role: str
    # The error code of the failed read; '' when the cause is `role`.
    code: str


class NamespaceWorklistOutput(BaseModel):
    org: str
    namespace: str
    # When the reads started.
    computed_at: datetime
    # The UTC days, today included, the served reads were counted over.
    window_days: int
    # One per kind read for the caller, in a fixed order, present with a total of 0
    # when nothing waits.
    kinds: list[WorklistKind]
    # The listed memory rows: kinds in the order of `kinds`; inside a kind the most
    # served key first, then the oldest write.
    items: list[WorklistItem]
    # The listed things that are not memory rows: kinds in the order of `kinds`.
    entries: list[WorklistEntry] = Field(default_factory=list)
    # The kinds that were not read for the caller, in the fixed order, each with its
    # cause.
    not_listed: list[WorklistNotListed] = Field(default_factory=list)
    # The names the call gave in `kinds` that the server does not know.
    unknown_kinds: list[str] = Field(default_factory=list)
    # False when the namespace recorded no served read in the window: every count is 0
    # and the order is by last write.
    served_recorded: bool
    # What the served count holds and what it leaves out.
    served_covers: str
