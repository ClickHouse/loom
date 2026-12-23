"""A pinned memory guards its key, whatever agent or session writes it: a memory.set or
memory.bulk_set that does not pin, an update, a copy and a restore are refused beside a
pinned row of the same key and scope (`fact_scope.scope_id`), the user's own or a shared one."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from fastapi import HTTPException

from server.memory.app.set_commit import _peer_in_read_scope
from server.memory.domain import fact_scope
from server.memory.domain.conflicts import pinned_key_text
from server.memory.domain.temporal_sql import LIVE_STATUSES
from server.memory.store import conflict_candidates
from server.memory.store.conflict_candidates import PinnedHolder
from server.memory.store.rows import Identity, MemoryRow, row_field, served_now


def pinned_refusal(memory_key: str, blocker_id: str) -> HTTPException:
    """The 409 of a write to a key a pinned row holds; `blocker_id` names the row, "" for
    one the writer may not read."""
    return HTTPException(
        status_code=409,
        detail={
            "code": "PINNED_CONFLICT",
            "message": pinned_key_text(memory_key),
            "pinned_blocker_id": blocker_id,
            "peer_ids": [blocker_id] if blocker_id else [],
            "memory_key": memory_key,
        },
    )


def blocker_id(holder: PinnedHolder) -> str:
    """The id a refusal names: "" for a row the writer may not read."""
    return holder.memory_id if _readable(holder) else ""


def refuses(
    holder: PinnedHolder, sha: str, head: MemoryRow | Mapping[str, Any] | None = None
) -> bool:
    """Whether `holder` refuses an unpinned row of the text `sha` in its key and scope.
    `head` is the live row the write replaces, None for one the writer may not read: a text
    it serves in that scope already stays.
    The holder's own text passes, except over the holder itself, which would lose its pin,
    and for a writer who may not read it, whom it would tell the text."""
    return not _keeps_text(head, sha, holder.scope_id) and (
        holder.own or holder.content_sha256 != sha or not _readable(holder)
    )


async def refuse_beside_pin(
    row: Mapping[str, Any], *, ch: Any, head: MemoryRow | None = None
) -> None:
    """Refuse (409 PINNED_CONFLICT) the version row `row`, about to be written over `head`,
    where a pinned row holds its key and scope. One that pins, a proposal or a retired row
    passes, and so does one that keeps the text of `head`, unless it brings that text back
    to reads: none of them asks."""
    sha, scope_id = str(row["content_sha256"]), fact_scope.scope_id(row["tags"], row["session_id"])
    if row["pinned"] or row["status"] not in LIVE_STATUSES or _keeps_text(head, sha, scope_id, row):
        return
    key = str(row["memory_key"])
    writer = Identity(**{field: row[field] for field in Identity.model_fields})
    holders = await conflict_candidates.pinned_key_holders(ch, writer, [key], [scope_id])
    holder = holders.get((key, scope_id))
    if holder is not None and refuses(holder, sha):
        raise pinned_refusal(key, blocker_id(holder))


async def refuse_new_text(head: MemoryRow, sha: str, tags: Sequence[str], *, ch: Any) -> bool:
    """Refuse (409 PINNED_CONFLICT) a new text, of the hash `sha` and with `tags`, for the live
    row `head` beside a pinned row, before it is embedded: no status its conflict check gives
    it changes the answer. False for a revision not asked about: one that keeps the text or
    is over a row that is not live is for `refuse_beside_pin`, once it has its status."""
    if sha == head.content_sha256 or head.status not in LIVE_STATUSES:
        return False
    await refuse_beside_pin(dict(head) | {"content_sha256": sha, "tags": tags}, ch=ch, head=head)
    return True


def _readable(holder: PinnedHolder) -> bool:
    """Whether the writer may read `holder`: inside its read scope and its label scope."""
    return not holder.hidden and _peer_in_read_scope(holder)


def _keeps_text(
    head: MemoryRow | Mapping[str, Any] | None,
    sha: str,
    scope_id: str,
    row: Mapping[str, Any] | None = None,
) -> bool:
    """Whether a write of the text `sha` over `head` shows the reads of `scope_id` nothing
    new: `head` holds that text there, and reads serve it now or will not serve `row`, the
    version written, either."""
    return (
        head is not None
        and row_field(head, "content_sha256") == sha
        and fact_scope.scope_id(row_field(head, "tags"), row_field(head, "session_id")) == scope_id
        and (served_now(head) or (row is not None and not served_now(row)))
    )
