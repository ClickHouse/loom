"""Statements over loom.memory_user_corrections: the user turns session captures examined
and the user corrections found in them (`server.memory.app.user_corrections`). Every row
is inserted through the refusal fence (`refusals.insert_content_rows`), which holds the
erasure lease, so no row lands after an erasure of its scope."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from server.core.repo_base import _CHClient, _default_client
from server.memory.store import refusals

TABLE = "loom.memory_user_corrections"

# Every column, with the value a row that does not set it holds.
COLS: dict[str, Any] = {
    "org": "",
    "namespace": "",
    "agent": "-",
    "user_id": "-",
    "session_id": "-",
    "run_id": "",
    "kind": "turn",
    "author": "",
    "group_key": "",
    "event_id": "",
    "observed_at": None,
    "subject": "",
    "claim": "",
    "instruction": "",
    "excerpt": "",
    "msg_id": "",
    "evidence_id": "",
    "memory_key": "",
    "memory_sha256": "",
    "served": 0,
    "stated_key": "",
    "repo_tag": "",
    "actor": "",
    "source_class": "derived",
    "dismissed": 0,
    "dismissed_by": "",
    "version": 0,
}


def event_row(**fields: Any) -> dict[str, Any]:
    """A full row: every column, `fields` over the defaults."""
    if unknown := fields.keys() - COLS.keys():
        raise TypeError(f"no such user-correction column: {', '.join(sorted(unknown))}")
    return COLS | fields


async def insert(rows: list[dict[str, Any]], *, ch: _CHClient | None = None) -> None:
    """The table's one write path."""
    if rows:
        await refusals.insert_content_rows(ch or _default_client(), TABLE, rows)


async def corrections(
    org: str,
    namespace: str,
    *,
    author: str | None,
    since: datetime,
    include_dismissed: bool,
    limit: int,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """The namespace's corrections observed since `since`, newest first, at most `limit`:
    `author`'s, or every author's for None."""
    by_author = "AND author = {author:String}" if author is not None else ""
    return await (ch or _default_client()).query_all(
        f"""
        SELECT event_id, observed_at, session_id, author, subject, claim, instruction,
               excerpt, memory_key, served, stated_key, msg_id, dismissed, group_key
        FROM {TABLE} FINAL
        WHERE org = {{org:String}} AND namespace = {{ns:String}} AND kind = 'correction'
          {by_author}
          AND observed_at >= {{since:DateTime64(3)}}
          AND (dismissed = 0 OR {{with_dismissed:UInt8}} = 1)
        ORDER BY observed_at DESC
        LIMIT {{n:UInt32}}
        """,
        params={
            "org": org,
            "ns": namespace,
            "author": author or "",
            "since": since,
            "with_dismissed": int(include_dismissed),
            "n": limit,
        },
    )


async def weekly_counts(
    org: str, namespace: str, since: datetime, *, ch: _CHClient | None = None
) -> list[dict[str, Any]]:
    """Per ISO week since `since` (a Monday, 00:00 UTC), oldest first: the user turns
    examined, the sessions they came from and the corrections not dismissed. A week with
    no turn has no row."""
    return await (ch or _default_client()).query_all(
        f"""
        SELECT toMonday(toDate(observed_at, 'UTC')) AS week,
               countIf(kind = 'turn') AS turns,
               uniqExactIf(session_id, kind = 'turn') AS sessions,
               countIf(kind = 'correction' AND dismissed = 0) AS corrections
        FROM {TABLE} FINAL
        WHERE org = {{org:String}} AND namespace = {{ns:String}} AND kind IN ('turn', 'correction')
          AND observed_at >= {{since:DateTime64(3)}}
        GROUP BY week
        ORDER BY week
        LIMIT 12
        """,
        params={"org": org, "ns": namespace, "since": since},
    )
