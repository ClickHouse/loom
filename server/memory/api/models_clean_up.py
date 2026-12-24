"""memory.clean_up's wire models: the memories that misled agents, that agents were served
and never reported as used, and that were not served. The rules, the reads and the paging
live in `server.memory.domain.clean_up` and `server.memory.app.clean_up`."""

from __future__ import annotations

from typing import Annotated

from pydantic import BaseModel, Field

from server.core.content_tag import CONTENT
from server.core.read_envelope import AudienceEcho, AudienceInput
from server.memory.domain.clean_up import Group
from server.operations.arguments import PerItemInput
from server.operations.reply_shape import ReplyResume


class MemoryCleanUpInput(ReplyResume, PerItemInput, AudienceInput):
    """The memories of a namespace to consider removing, and why; it changes nothing.

    Three groups: `misleading` (reported as misleading at least twice and more often than
    used), `unused` (served on 10 or more of the last 90 days to agents that report what
    they use, and never used) and `not_served` (written more than 90 days ago and not
    served for 90 days). Pinned, locked, verified and highly sensitive memories are never
    listed, and one with file rules only under `misleading`."""

    org: str
    namespace: str
    # The group whose rows to list; unset, the totals of all three and no rows.
    group: Group | None = None
    # Rows per page, 1 to 200 (default 50).
    limit: int = Field(default=50, ge=1, le=200)
    # The `next_cursor` of the previous page of the same group; unset, its first page.
    cursor: str | None = None


class CleanUpGroup(BaseModel):
    group: Group
    # The memories in the group that you may read; for a token narrowed to one user or
    # session, those among the first 1,000 of the namespace's group. A page counts out those
    # that left the group since the report was made, at most 10 minutes before.
    total: int


class CleanUpRow(BaseModel):
    memory_key: str
    memory_id: str
    # The version now, as decimal text: send it with the key in `target.rows` of
    # memory.apply, under the row's `agent`, `user_id` and `session_id`.
    version_text: str
    agent: str
    user_id: str
    session_id: str
    # Why it is listed, such as "Misled 3 times, used once".
    reason: str
    # How often it was reported as misleading and as used since its text last changed;
    # 0 outside `misleading`.
    misled: int = 0
    used: int = 0
    # The days of the last 90 it was served on to agents that report what they use; 0
    # outside `unused`.
    served_days: int = 0
    # The last UTC day an agent was served it, such as `2026-11-03`; "" when none was.
    last_served_on: str = ""
    # What the memory was written from (its `source_trace`, text its writer sent); "" when
    # it names nothing.
    source_ref: Annotated[str, CONTENT] = ""
    # `imported` or `external` when the memory was copied from outside Loom, `imported`
    # when it names no class, else "": over MCP a copied row's `source_ref` is fenced.
    source_class: str = ""


class MemoryCleanUpOutput(AudienceEcho):
    # The groups asked for: the named one, or all three.
    groups: list[CleanUpGroup] = Field(default_factory=list)
    # One page of the named group, the strongest case first. A report lists the first
    # 1,000 memories of a group, so `total` can be more than its pages hold.
    rows: list[CleanUpRow] = Field(default_factory=list)
    # Send as `cursor` for the next page; null on the last.
    next_cursor: str | None = None
    # Whether a memory expired here can be restored: false in a namespace that removes
    # memories by age, where lowering the confidence (`demote`) is what is left.
    may_expire: bool = True
    # Why `may_expire` is false; "" when it is true.
    why_not: str = ""
    # The UTC day since when Loom keeps the org's reads, when that is less than 90 days ago;
    # "" when it keeps none, null when it keeps 90 days. Unless null, `unused` and
    # `not_served` cannot be judged and are empty.
    receipts_since: str | None = None
    # `memory.clean_up: <group>_unread` for each group that could not be read, which is then
    # empty; ask again after a minute. Left out when none failed.
    degraded: list[str] = Field(default_factory=list)
