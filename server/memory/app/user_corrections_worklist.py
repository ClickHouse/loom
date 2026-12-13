"""The worklist's `user_contradicted` kind: the memories two or more people said are
wrong in sessions that were served them, at the revision they still hold, with nobody's
correction dismissed since. One entry per key; it holds no text of the memory or of the
corrections."""

from __future__ import annotations

from datetime import datetime

from server.memory.domain.worklist import Caller, Entry
from server.memory.store import reads
from server.memory.store import user_corrections as store

KIND = "user_contradicted"
# Q8 answers at most this many rows: past it, the count is a floor.
_CONTRADICTED_ROWS = 2000


async def contradicted_by_users(
    org: str, namespace: str, limit: int, caller: Caller
) -> tuple[int, bool, list[Entry]]:
    """The keys whose live row holds the revision two or more authors contradicted, the
    newest correction first: their count, whether the read stopped at its cap, and at
    most `limit` entries, each waiting since its first correction."""
    rows = await store.contradicted(org, namespace)
    authors: dict[tuple[str, str], set[str]] = {}
    first: dict[tuple[str, str], datetime] = {}
    for r in rows:
        said = (str(r["memory_key"]), str(r["memory_sha256"]))
        authors.setdefault(said, set()).add(str(r["author"]))
        first[said] = min(first.get(said, r["first_at"]), r["first_at"])
    wanted = [said for said, who in authors.items() if len(who) >= 2]
    if not wanted:
        return 0, len(rows) >= _CONTRADICTED_ROWS, []
    live = {
        (str(h["memory_key"]), str(h["content_sha256"])): h
        for h in await reads.rows_at_keys(org, namespace, [key for key, _ in wanted])
        if h["tombstoned_at"] is None
    }
    held = [said for said in wanted if said in live]
    entries = [
        Entry(
            kind=KIND,
            target_kind="memory",
            target_key=key,
            agent=str(live[(key, sha)]["agent"]),
            ref=str(live[(key, sha)]["memory_id"]),
            revision=None,
            state="open",
            label=key,
            waiting_since=first[(key, sha)],
        )
        for key, sha in held[:limit]
    ]
    return len(held), len(rows) >= _CONTRADICTED_ROWS, entries
