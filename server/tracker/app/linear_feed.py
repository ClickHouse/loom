"""The Linear provider of the team's tracker feed: one team's issues and comments."""

from __future__ import annotations

from typing import Any

from server.clients import linear_feed as client
from server.tracker.domain import linear_feed as domain

STREAMS = tuple(client.STREAMS)


async def observe(repo: str, api_key: str) -> tuple[int, bool, str]:
    """(folded team id, private, team id). A workspace team is never public."""
    _workspace, key = domain.repository(repo).split("/")
    ident, team_id = domain.team_identity(repo, await client.team(api_key, key))
    return ident, True, team_id


async def fetch(
    row: dict[str, Any], stream: str, state: Any, api_key: str, team_id: str
) -> tuple[int, dict[str, list[dict[str, Any]]], dict[str, str] | None]:
    """(rows read, records by table, the stream's next state or None to keep it)."""
    since, until = domain.window(state)
    batch = await client.pages(api_key, stream, team_id, since, until, max_pages=row["max_pages"])
    cursor = domain.next_window(state, batch.items, complete=batch.complete)
    records: list[dict[str, Any]] = []
    for node in batch.items:
        # Trashed issues, comments on them and archived comments (a deleted one may be kept
        # archived) are skipped; copies made earlier stay until the team erases them.
        if stream == "items":
            if not node.get("trashed"):
                records.append(domain.item_row(row["repository"], node))
        else:
            issue = node.get("issue")
            if isinstance(issue, dict) and not issue.get("trashed") and not node.get("archivedAt"):
                records.append(domain.comment_row(node, team_id))
    table = "feed_issues" if stream == "items" else "feed_comments"
    return len(batch.items), {table: records} if records else {}, cursor
