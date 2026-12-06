"""Wire models for the namespace worklist: the live memories that wait for a person's
decision, by kind, with the retrieval reads each key was served in."""

from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, Field


class NamespaceWorklistInput(BaseModel):
    """The live memories of one namespace that wait for a person's decision, by kind,
    the most served key first.

    Each item names one row and carries no memory value. A kind says why its rows wait,
    and which operation and role settle them."""

    org: str
    namespace: str
    # Served reads are counted over this many UTC days, today included.
    window_days: int = Field(default=30, ge=1, le=90)
    # At most this many items of each kind.
    limit: int = Field(default=10, ge=1, le=100)


class WorklistKind(BaseModel):
    kind: str
    # Every waiting row of the kind, listed or not.
    total: int
    # True when the kind holds more rows than `limit` lists.
    truncated: bool
    # Why a row of this kind waits.
    reason: str
    # The operation that settles a row of this kind, and the role it takes.
    settle_op: str
    settle_role: str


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


class NamespaceWorklistOutput(BaseModel):
    org: str
    namespace: str
    # When the reads started.
    computed_at: datetime
    # The UTC days, today included, the served reads were counted over.
    window_days: int
    # One per kind, in a fixed order, present with a total of 0 when nothing waits.
    kinds: list[WorklistKind]
    # The listed rows: kinds in the order of `kinds`; inside a kind the most served key
    # first, then the oldest write.
    items: list[WorklistItem]
    # False when the namespace recorded no served read in the window: every count is 0
    # and the order is by last write.
    served_recorded: bool
    # What the served count holds and what it leaves out.
    served_covers: str
