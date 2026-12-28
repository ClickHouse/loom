"""The turns one `loom ingest-transcript` run wrote, found by their `metadata.import_batch`,
and their tombstoning one page at a time (`conversation.undo_import`).

`loom.conversations` is a plain MergeTree, so its reads take no `FINAL`. Each page is
tombstoned with one `ALTER TABLE … UPDATE` the call waits for: the next call reads the
next page, and an unfinished mutation would hand it the same turns again. The title of a
thread a page empties is blanked after the mutation; `left_titled_threads` finds those a
call that stopped in between left titled.

Under the Postgres authority a page's tombstones are heads the call publishes before it
answers (`server.knowledge.app.state_tombstones`), and every read takes the projection's
tombstones of the batch's own threads (`turn_liveness`).

A batch's turns are read and tombstoned under both names of its namespace
(`naming.key_names`): its derived shadow holds the turns an import drew from per-item
reads. A thread's title is its namespace's, so whether a thread was emptied is judged on
the namespace's turns. In the shadow a turn's vector row is reconciled only for the label
set of the caller's copy (`PageKey`): another reader's copy under the same msg_id keeps the
row it holds. Under the Postgres authority every copy of a key there shares one head, so a
key that holds a live copy of a label set none of the caller's copies in the batch has is
left out of it (`_shared_heads`): its head's tombstone would remove that copy too.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime
from itertools import groupby
from operator import itemgetter
from typing import Any

from server.core import naming, pg
from server.core.ch_params import fitting
from server.core.repo_base import _CHClient, _default_client
from server.knowledge.domain import turn_liveness, turn_saves
from server.knowledge.domain.conversations import TITLE_REFUSED
from server.knowledge.store.conversations import (
    TITLED_ROW,
    tombstone_embeddings,
    untitle_emptied_threads,
)

# The batch's rows, live or not, under both names.
_BATCH = (
    "org = {org:String} AND namespace IN {nss:Array(String)}"
    " AND writer IN {writers:Array(String)}"
    " AND JSONExtractString(metadata, 'import_batch') = {batch:String}"
)
# A page row's label set: in the derived shadow its copy's own, 0 in the namespace, where a
# turn's every copy is addressed (`TurnHome.label_sets`).
_COPY_SET = "if(namespace = {ns:String}, 0, label_set_id) AS copy_set"
# The projection's rows of the batch's own threads, a primary-key range of it.
_BATCH_THREADS = (
    "org = {org:String} AND namespace IN {nss:Array(String)}"
    " AND thread_id IN (SELECT thread_id FROM loom.conversations WHERE " + _BATCH + ")"
)


def _shared_heads() -> str:
    """Under the Postgres authority one head is every copy's of a key in the derived shadow:
    a row of the shadow is in the batch only while every live copy of its key has a label
    set of the caller's copies in the batch, so its tombstone removes no other copy. A
    copy's own stamp is enough here: a key whose head is tombstoned is out of the batch
    already (`_live`)."""
    return (
        "(namespace = {ns:String} OR (agent, thread_id, msg_id) NOT IN ("
        "SELECT agent, thread_id, msg_id FROM loom.conversations"
        " WHERE org = {org:String} AND namespace IN {nss:Array(String)}"
        f" AND namespace != {{ns:String}} AND {turn_liveness.stamp_sql()} AND thread_id IN"
        f" (SELECT thread_id FROM loom.conversations WHERE {_BATCH})"
        " GROUP BY agent, thread_id, msg_id"
        " HAVING NOT hasAll(groupUniqArrayIf(label_set_id, writer IN {writers:Array(String)}"
        " AND JSONExtractString(metadata, 'import_batch') = {batch:String}),"
        " groupUniqArray(label_set_id))))"
    )


def _live() -> str:
    return turn_liveness.live_sql(_BATCH_THREADS, heads=pg.enabled())


def _batch_where() -> str:
    """The caller's live, unsaved turns of one batch: the reads and the mutation share it,
    so a turn saved or tombstoned after the read stays as it is. Under the Postgres
    authority a turn is saved by its latest version in the projection (`turn_saves`), and a
    shadow key whose head another live copy shares is left out (`_shared_heads`)."""
    saved = turn_saves.saved_sql(_BATCH_THREADS, heads=pg.enabled())
    shared = f" AND {_shared_heads()}" if pg.enabled() else ""
    return f"""
    org = {{org:String}} AND namespace IN {{nss:Array(String)}}
    AND writer IN {{writers:Array(String)}}
    AND {_live()} AND NOT {saved}{shared}
    AND JSONExtractString(metadata, 'import_batch') = {{batch:String}}
"""


def _page_sql() -> str:
    """The next keys of the batch, each with the name that holds it and its copy's label
    set there (`_COPY_SET`). Under the Postgres authority each carries the newest `ts` of
    its rows, which its head takes; the tombstone filter comes before the LIMIT, since undo
    has no cursor and each call reads from the start."""
    if pg.enabled():
        return (
            f"SELECT namespace, agent, thread_id, msg_id, {_COPY_SET}, max(ts) AS last_ts"
            " FROM loom.conversations WHERE"
            + _batch_where()
            + "GROUP BY namespace, agent, thread_id, msg_id, copy_set"
            " ORDER BY agent, thread_id, msg_id, namespace, copy_set LIMIT {turns:UInt32}"
        )
    return (
        f"SELECT DISTINCT namespace, agent, thread_id, msg_id, {_COPY_SET}"
        " FROM loom.conversations WHERE"
        + _batch_where()
        + "ORDER BY agent, thread_id, msg_id, namespace, copy_set LIMIT {turns:UInt32}"
    )


def _size_sql() -> str:
    return (
        "SELECT uniqExact(agent, thread_id, msg_id) AS turns,"
        " uniqExact(agent, thread_id) AS threads FROM loom.conversations WHERE" + _batch_where()
    )


_TOMBSTONE_PAGE_SQL = """
ALTER TABLE loom.conversations
UPDATE tombstoned_at = {now:DateTime}
WHERE org = {org:String} AND namespace IN {nss:Array(String)}
  AND thread_id IN {tids:Array(String)}
  AND (agent, thread_id, msg_id) IN {keys:Array(Tuple(String, String, String))}
  AND writer IN {writers:Array(String)}
  AND JSONExtractString(metadata, 'import_batch') = {batch:String}
  AND tombstoned_at IS NULL AND NOT is_saved
SETTINGS mutations_sync = 2
"""

# Threads holding the caller's tombstoned turns of the batch, under either name, and no
# live turn of any agent in the namespace, whose metadata row still shows the titler's
# work. The batch is scanned once; the turns of its threads are read by key.
_LEFT_TITLED_SQL = (
    """
SELECT thread_id FROM loom.conversations
WHERE org = {org:String} AND namespace = {ns:String}
  AND thread_id IN (
      SELECT thread_id FROM loom.conversations
      WHERE org = {org:String} AND namespace IN {nss:Array(String)}
        AND writer IN {writers:Array(String)}
        AND tombstoned_at IS NOT NULL
        AND JSONExtractString(metadata, 'import_batch') = {batch:String}
  )
  AND thread_id IN (
      SELECT thread_id FROM loom.conversation_threads FINAL
      WHERE org = {org:String} AND namespace = {ns:String} AND tombstoned_at IS NULL
        AND """
    + TITLED_ROW
    + """
  )
GROUP BY thread_id
HAVING countIf(tombstoned_at IS NULL) = 0
ORDER BY thread_id LIMIT {threads:UInt32}
"""
)


def _left_titled_or_pending_sql() -> str:
    """`_LEFT_TITLED_SQL` under the Postgres authority, where the projection may trail the
    heads: a thread of a publish job not yet run is a candidate too, and a second
    statement goes on past the first's last thread. The turns' tombstones are read from
    the projection too, over the batch's threads."""
    removed = turn_liveness.tombstoned_sql(_BATCH_THREADS, heads=True)
    return (
        f"""
SELECT thread_id FROM loom.conversations
WHERE org = {{org:String}} AND namespace = {{ns:String}} AND thread_id > {{after:String}}
  AND thread_id IN (
      SELECT thread_id FROM loom.conversations
      WHERE org = {{org:String}} AND namespace IN {{nss:Array(String)}}
        AND writer IN {{writers:Array(String)}}
        AND {removed}
        AND JSONExtractString(metadata, 'import_batch') = {{batch:String}}
  )
  AND (thread_id IN (
      SELECT thread_id FROM loom.conversation_threads FINAL
      WHERE org = {{org:String}} AND namespace = {{ns:String}} AND tombstoned_at IS NULL
        AND """
        + TITLED_ROW
        + f"""
  ) OR thread_id IN {{pending:Array(String)}})
GROUP BY thread_id
HAVING countIf({turn_liveness.live_sql(_BATCH_THREADS, heads=True)}) = 0
ORDER BY thread_id LIMIT {{threads:UInt32}}
"""
    )


# A page's key: the name that holds a thread's turns, the thread (agent, thread_id), and the
# label set of the caller's copies under that name (`_COPY_SET`).
type PageKey = tuple[str, str, str, int]


def _params(org: str, namespace: str, writers: Sequence[str], batch: str) -> dict[str, Any]:
    return {
        "org": org,
        "ns": namespace,
        "nss": naming.key_names(namespace),
        "writers": list(writers),
        "batch": batch,
    }


async def batch_page(
    org: str,
    namespace: str,
    writers: Sequence[str],
    batch: str,
    *,
    turns: int,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """The next `turns` distinct `{namespace, agent, thread_id, msg_id, copy_set}` of the
    batch, in key order."""
    ch = ch or _default_client()
    params = {**_params(org, namespace, writers, batch), "turns": turns}
    return await ch.query_all(_page_sql(), params=params)


async def batch_size(
    org: str, namespace: str, writers: Sequence[str], batch: str, *, ch: _CHClient | None = None
) -> dict[str, int]:
    """`{"turns", "threads"}` the batch still holds; a duplicated row counts once."""
    ch = ch or _default_client()
    rows = await ch.query_all(_size_sql(), params=_params(org, namespace, writers, batch))
    row = rows[0] if rows else {}
    return {"turns": int(row.get("turns") or 0), "threads": int(row.get("threads") or 0)}


def page_of(
    rows: Sequence[Mapping[str, Any]], *, complete: bool, max_threads: int, max_keys: int
) -> dict[PageKey, list[str]]:
    """The leading turns of `rows`, grouped by `PageKey`: a thread's turns under each name
    that holds them, by their copies' label set. A turn is taken with all its rows, so its
    copies' embeddings are reconciled in the call that tombstones them; the page stops
    before a turn whose rows do not all fit one bound parameter, the last turn of a read
    that hit its limit (not `complete`), whose rows may be cut, one of a thread (agent,
    thread_id) past `max_threads`, or one that adds a page key past `max_keys`, since each
    page key's embeddings are reconciled apart. A first turn is taken whatever it holds.
    The page read orders by (agent, thread_id, msg_id, namespace, copy_set), so a turn's
    rows, and a thread's, are contiguous."""
    keys = [
        (
            str(r["agent"]),
            str(r["thread_id"]),
            str(r["msg_id"]),
            str(r["namespace"]),
            int(r["copy_set"]),
        )
        for r in rows
    ]
    fit = len(fitting(keys))
    cut = None if complete or not keys else keys[-1][:3]
    page: dict[PageKey, list[str]] = {}
    threads: set[tuple[str, str]] = set()
    read = 0
    for (agent, tid, mid), turn in groupby(keys, key=itemgetter(0, 1, 2)):
        held = [(name, agent, tid, copy_set) for *_, name, copy_set in turn]
        read += len(held)
        if page and (
            read > fit
            or (agent, tid, mid) == cut
            or ((agent, tid) not in threads and len(threads) == max_threads)
            or len(page.keys() | set(held)) > max_keys
        ):
            break
        threads.add((agent, tid))
        for key in held:
            page.setdefault(key, []).append(mid)
    return page


def page_turns(page: Mapping[PageKey, Sequence[str]]) -> list[tuple[str, str, str]]:
    """The (agent, thread_id, msg_id) of each turn of `page`, once whichever names hold it."""
    return sorted({(agent, tid, mid) for (_, agent, tid, _), ids in page.items() for mid in ids})


async def tombstone_page_embeddings(
    org: str, page: Mapping[PageKey, Sequence[str]], *, when: datetime, ch: _CHClient | None = None
) -> None:
    """Reconcile the embeddings of each page key's turns under the name that holds them
    (`tombstone_embeddings`); in the derived shadow only the rows of the caller's copies'
    label set, so another reader's copy under the same msg_id keeps the row it holds."""
    for (name, agent, tid, copy_set), ids in page.items():
        await tombstone_embeddings(
            org,
            name,
            agent,
            tid,
            msg_ids=list(ids),
            when=when,
            label_sets=(copy_set,) if naming.is_shadow(name) else None,
            ch=ch,
        )


async def tombstone_batch_page(
    org: str,
    namespace: str,
    writers: Sequence[str],
    batch: str,
    page: Mapping[PageKey, Sequence[str]],
    *,
    when: datetime,
    ch: _CHClient | None = None,
) -> None:
    """Tombstone one page: each page key's embeddings (`tombstone_page_embeddings`), the
    turns in one waited mutation, the title of each thread it emptied, then the embeddings
    again for a hand-off that landed meanwhile (the order of `tombstone_messages`)."""
    if not page:
        return
    ch = ch or _default_client()
    tids = sorted({tid for _, _, tid, _ in page})
    await tombstone_page_embeddings(org, page, when=when, ch=ch)
    await ch.execute(
        _TOMBSTONE_PAGE_SQL,
        params={
            **_params(org, namespace, writers, batch),
            "now": when,
            "tids": tids,
            "keys": page_turns(page),
        },
    )
    await untitle_emptied_threads(org, namespace, tids, when=when, ch=ch)
    await tombstone_page_embeddings(org, page, when=when, ch=ch)


async def left_titled_threads(
    org: str,
    namespace: str,
    writers: Sequence[str],
    batch: str,
    *,
    threads: int,
    ch: _CHClient | None = None,
) -> list[str]:
    """Up to `threads` ids of threads the batch's tombstoned turns emptied whose title, or
    the titler's refusal mark, is still set: a call that stopped between its mutation and
    the titles left them, and no later page reaches them."""
    ch = ch or _default_client()
    params = {
        **_params(org, namespace, writers, batch),
        "threads": threads,
        "refused": TITLE_REFUSED,
    }
    return [str(r["thread_id"]) for r in await ch.query_all(_LEFT_TITLED_SQL, params=params)]


async def left_titled_or_pending(
    org: str,
    namespace: str,
    writers: Sequence[str],
    batch: str,
    *,
    pending: Sequence[str],
    after: str,
    threads: int,
    ch: _CHClient | None = None,
) -> list[str]:
    """`left_titled_threads` under the Postgres authority, past thread `after`: the threads
    the projection shows titled, and those of `pending`, whose publication may not have
    reached it. Which still show the titler's work is the heads' to say."""
    ch = ch or _default_client()
    params = {
        **_params(org, namespace, writers, batch),
        "threads": threads,
        "refused": TITLE_REFUSED,
        "pending": list(pending),
        "after": after,
    }
    rows = await ch.query_all(_left_titled_or_pending_sql(), params=params)
    return [str(r["thread_id"]) for r in rows]
