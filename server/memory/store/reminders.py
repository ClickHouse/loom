"""The reminder worker's selection: the namespaces that named a reminder inbox."""

from __future__ import annotations

from server.core.repo_base import _CHClient, _default_client

# Keyset pages over the table's sort key, one row a namespace.
_NAMED_INBOXES_SQL = """
    SELECT org, namespace, reminder_inbox
    FROM loom.namespaces FINAL
    WHERE active AND reminder_inbox != ''
      AND (org, namespace) > ({o:String}, {n:String})
    ORDER BY org, namespace
    LIMIT {lim:UInt32}
"""


async def named_inboxes(
    after: tuple[str, str], limit: int, *, ch: _CHClient | None = None
) -> list[tuple[str, str, str]]:
    """Up to `limit` active namespaces that named a reminder inbox, in every org, after
    the pair `after`, by org and name: each as (org, namespace, inbox). It is the
    worker's selection, the one statement of a pass that names no org."""
    rows = await (ch or _default_client()).query_all(
        _NAMED_INBOXES_SQL, params={"o": after[0], "n": after[1], "lim": limit}
    )
    return [(str(r["org"]), str(r["namespace"]), str(r["reminder_inbox"])) for r in rows]
