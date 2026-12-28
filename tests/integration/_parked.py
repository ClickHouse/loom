"""A parked page of a cut reply, as `loom.context_blobs` stores it: the row a page handle
names, and that row expired in place, for the integration tests of a page past its
lifetime."""

from __future__ import annotations

from typing import Any


def parked_row(ch_client: Any, org: str, ns: str, handle: str) -> dict[str, Any]:
    """The row of the list a page handle names, as stored."""
    [row] = ch_client.query(
        "SELECT * FROM loom.context_blobs FINAL WHERE org = {org:String}"
        " AND namespace = {ns:String} AND blob_key = {key:String}",
        parameters={"org": org, "ns": ns, "key": handle.rpartition("@")[0]},
    ).named_results()
    return dict(row)


def expire_page(ch_client: Any, row: dict[str, Any]) -> None:
    """Expire the page `row` holds: a row of the same key at a later version and a past
    expiry."""
    ch_client.insert(
        "loom.context_blobs",
        [[*{**row, "version": row["version"] + 1, "expires_at": row["created_at"]}.values()]],
        column_names=list(row),
    )
