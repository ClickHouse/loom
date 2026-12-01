"""The Linear provider of the team's tracker feed: one team's issues and comments."""

from __future__ import annotations

from typing import Any

from server.clients import linear_feed as client
from server.tracker.domain import github_feed as feed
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
    # A trashed issue or deleted comment is written too, without its text, so the copy
    # follows it.
    if stream == "comments":
        comments = [domain.comment_row(node, team_id) for node in batch.items]
        return len(batch.items), {"feed_comments": comments}, cursor
    issues = [domain.item_row(row["repository"], node) for node in batch.items]
    # A trashed issue's stored comments lose their text with it, whether or not a comment
    # scan sees them again.
    trashed = zip(issues, batch.items, strict=True)
    retracted = [{"number": issue["number"]} for issue, node in trashed if node.get("trashed")]
    return len(batch.items), {"feed_issues": issues, feed.RETRACTED: retracted}, cursor
