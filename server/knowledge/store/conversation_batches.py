"""The turns one `loom ingest-transcript` run wrote, found by their `metadata.import_batch`,
and their tombstoning one page at a time (`conversation.undo_import`).

`loom.conversations` is a plain MergeTree, so its reads take no `FINAL`. Each page is
tombstoned with one `ALTER TABLE … UPDATE` the call waits for: the next call reads the
next page, and an unfinished mutation would hand it the same turns again.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any

from server.core.ch_params import fitting
from server.core.repo_base import _CHClient, _default_client
from server.knowledge.store.conversations import tombstone_embeddings, tombstone_emptied_threads

# The caller's live, unsaved turns of one batch: the reads and the mutation share it, so a
# turn saved or tombstoned after the read stays as it is.
_BATCH_WHERE = """
    org = {org:String} AND namespace = {ns:String}
    AND writer IN {writers:Array(String)}
    AND tombstoned_at IS NULL AND NOT is_saved
    AND JSONExtractString(metadata, 'import_batch') = {batch:String}
"""

_PAGE_SQL = (
    "SELECT DISTINCT agent, thread_id, msg_id FROM loom.conversations WHERE"
    + _BATCH_WHERE
    + "ORDER BY agent, thread_id, msg_id LIMIT {turns:UInt32}"
)

_SIZE_SQL = (
    "SELECT uniqExact(agent, thread_id, msg_id) AS turns,"
    " uniqExact(agent, thread_id) AS threads FROM loom.conversations WHERE" + _BATCH_WHERE
)

_TOMBSTONE_PAGE_SQL = """
ALTER TABLE loom.conversations
UPDATE tombstoned_at = {now:DateTime}
WHERE org = {org:String} AND namespace = {ns:String}
  AND thread_id IN {tids:Array(String)}
  AND (agent, thread_id, msg_id) IN {keys:Array(Tuple(String, String, String))}
  AND writer IN {writers:Array(String)}
  AND JSONExtractString(metadata, 'import_batch') = {batch:String}
  AND tombstoned_at IS NULL AND NOT is_saved
SETTINGS mutations_sync = 2
"""


def _params(org: str, namespace: str, writers: Sequence[str], batch: str) -> dict[str, Any]:
    return {"org": org, "ns": namespace, "writers": list(writers), "batch": batch}


async def batch_page(
    org: str,
    namespace: str,
    writers: Sequence[str],
    batch: str,
    *,
    turns: int,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """The next `turns` distinct `{agent, thread_id, msg_id}` of the batch, in key order."""
    ch = ch or _default_client()
    params = {**_params(org, namespace, writers, batch), "turns": turns}
    return await ch.query_all(_PAGE_SQL, params=params)


async def batch_size(
    org: str, namespace: str, writers: Sequence[str], batch: str, *, ch: _CHClient | None = None
) -> dict[str, int]:
    """`{"turns", "threads"}` the batch still holds; a duplicated row counts once."""
    ch = ch or _default_client()
    rows = await ch.query_all(_SIZE_SQL, params=_params(org, namespace, writers, batch))
    row = rows[0] if rows else {}
    return {"turns": int(row.get("turns") or 0), "threads": int(row.get("threads") or 0)}


def page_of(
    rows: Sequence[Mapping[str, Any]], *, max_threads: int
) -> dict[tuple[str, str], list[str]]:
    """The leading rows whose keys fit one bound parameter, stopping before a thread past
    `max_threads`, grouped by (agent, thread_id). The page read orders by (agent,
    thread_id, msg_id), so a thread's rows are contiguous."""
    keys = [(str(r["agent"]), str(r["thread_id"]), str(r["msg_id"])) for r in rows]
    page: dict[tuple[str, str], list[str]] = {}
    for agent, tid, mid in fitting(keys):
        if (agent, tid) not in page and len(page) == max_threads:
            break
        page.setdefault((agent, tid), []).append(mid)
    return page


async def tombstone_batch_page(
    org: str,
    namespace: str,
    writers: Sequence[str],
    batch: str,
    page: Mapping[tuple[str, str], Sequence[str]],
    *,
    when: datetime,
    ch: _CHClient | None = None,
) -> None:
    """Tombstone one page: each thread's embeddings, the turns in one waited mutation,
    then the embeddings again for a hand-off that landed meanwhile (the order of
    `tombstone_messages`), and last the metadata row of a thread the page emptied."""
    if not page:
        return
    ch = ch or _default_client()
    tids = sorted({tid for _, tid in page})
    for (agent, tid), ids in page.items():
        await tombstone_embeddings(org, namespace, agent, tid, msg_ids=list(ids), when=when, ch=ch)
    await ch.execute(
        _TOMBSTONE_PAGE_SQL,
        params={
            **_params(org, namespace, writers, batch),
            "now": when,
            "tids": tids,
            "keys": [(agent, tid, mid) for (agent, tid), ids in page.items() for mid in ids],
        },
    )
    for (agent, tid), ids in page.items():
        await tombstone_embeddings(org, namespace, agent, tid, msg_ids=list(ids), when=when, ch=ch)
    await tombstone_emptied_threads(org, namespace, tids, when=when, ch=ch)
