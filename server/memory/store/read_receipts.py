"""loom.read_receipts and loom.read_receipts_private: one row per item an agent read's
answer carried, with the revision the read held. Identifiers and a hash only: no content
and no query text."""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from server.core.ch import without_quota_key
from server.core.ch_writes import async_insert_settings, quorum_async_insert_settings
from server.core.datetimes import naive_utc_now_seconds
from server.core.naming import SENTINEL, named
from server.core.repo_base import _CHClient
from server.insights.domain.audit_chain import MarkRemoved
from server.memory.domain.read_receipts import DOCUMENT, LIST_ENTRY, SOURCE_COPY, Item, Noted
from server.settings import settings

TABLE = "loom.read_receipts"
# The receipts of an answer that read a mirror or ran as private work, and of each item
# under a reserved name: filed under each item's namespace, as in TABLE, which refuses
# those names.
PRIVATE_TABLE = "loom.read_receipts_private"

# The migration that creates TABLE (tests/unit/test_read_receipts.py ties it to the file).
MIGRATION = 122
# The migration that adds the reader, source and leg columns and creates PRIVATE_TABLE.
# Every receipt write waits until each live replica is at it: an older replica's erasure
# knows neither the private table nor the person and audience a row names.
MIGRATION_V2 = 276  # tests/unit/test_read_receipts.py ties it to the file


@dataclass(frozen=True)
class Reader:
    """Who read, and in which request and run: the same on every row of one answer."""

    org: str
    operation: str
    request_id: str = ""
    run_id: str = ""
    actor: str = ""
    token_id: str = ""
    agent: str = ""
    user_id: str = ""
    session_id: str = ""
    # The client the request named, '' when it named none: a label, not an identity.
    consumer: str = ""
    # The record time of a read that carried a time field, in epoch nanoseconds; 0 for
    # a read of today's state.
    as_of_ns: int = 0
    # The bot behind the read, by its bare name (`server.auth.agents.bot_of`); '' for none.
    bot: str = ""
    # The person the read was made for: the unmapped person a trusted caller named
    # (`unmapped:<id>`), else the person the request's reach reads as or for; '' for none.
    person: str = ""
    # The one principal the answer was addressed to (`Audience.wire`: `user:<handle>`,
    # `group:<id>`, `everyone` or `public`); () when the caller read for itself.
    audience: tuple[str, ...] = ()


def build_rows(
    reader: Reader, served: Sequence[tuple[Item, Noted]], *, private: bool = False
) -> list[dict[str, Any]]:
    """The rows of one answer: each item under the namespace that holds it, each with an
    id of its own. A private row keeps no content hash: the private store holds which item
    was read, never a value that could confirm what it says."""
    now = naive_utc_now_seconds()
    audience = list(reader.audience)
    return [
        {
            "receipt_id": uuid.uuid4(),
            "ts": now,
            "org": reader.org,
            "namespace": item.namespace,
            "kind": item.kind,
            "item_key": item.key,
            "version": int(noted.version),
            "content_sha256": "" if private else noted.sha256,
            "doc_version": int(noted.doc_version),
            "chunk_idx": int(item.chunk_idx),
            "operation": reader.operation,
            "request_id": reader.request_id,
            "run_id": reader.run_id or SENTINEL,
            "actor": reader.actor,
            "token_id": reader.token_id,
            "agent": named(reader.agent, wildcard=True) or SENTINEL,
            "user_id": reader.user_id or SENTINEL,
            "session_id": reader.session_id or SENTINEL,
            "consumer": reader.consumer,
            "as_of_ns": int(reader.as_of_ns),
            "bot": reader.bot,
            "person": reader.person,
            "audience": audience,
            "source_id": item.source_id,
            "leg": item.leg,
            "credential_mode": item.credential_mode,
            "op_digest": item.op_digest,
            "rows": int(item.rows),
            "bytes": int(item.bytes),
        }
        for item, noted in served
    ]


async def delete_for_source(
    org: str, namespace: str, source_id: str, *, mark: MarkRemoved, ch: _CHClient | None = None
) -> None:
    """Delete the receipts of both stores that name one source's items in `namespace`: a
    lightweight delete on the namespace's key prefix, filtered by the source id's bloom
    index, waited for on every replica, so a repeat deletes nothing more. Each store's
    delete runs once `mark` has written the audit chain's markers of the receipts it takes,
    and not at all when it raises."""
    from server.core.repo_base import _default_client

    client = ch or _default_client()
    where = "org = {org:String} AND namespace = {ns:String} AND source_id = {source_id:String}"
    params = {"org": org, "ns": namespace, "source_id": source_id}
    for table in (TABLE, PRIVATE_TABLE):
        await mark(table, where, params, client)
        await client.execute(
            f"DELETE FROM {table} WHERE {where} SETTINGS lightweight_deletes_sync = 2", params
        )


async def delete_for_addresses(
    org: str,
    namespace: str,
    uris: Sequence[str],
    *,
    mark: MarkRemoved,
    recalled_only: bool = False,
    ch: _CHClient | None = None,
) -> None:
    """Delete the receipts of both stores in `namespace` whose item is a document at one
    of `uris`, whatever source id they carry (a recalled document's carries none): a
    recalled document's, a source's copy a fetch served and an entry `knowledge.list`
    listed (a `memory.list` entry's key is a memory key); with `recalled_only`, a recalled
    document's alone. A lightweight delete on the ordinary store's key and the private
    store's address index, waited for on every replica, so a repeat deletes nothing
    more. Each store's delete runs once `mark` has written the audit chain's markers of
    the receipts it takes, and not at all when it raises."""
    if not uris:
        return
    from server.core.repo_base import _default_client

    params: dict[str, Any] = {"org": org, "ns": namespace, "uris": list(uris), "doc": DOCUMENT}
    if recalled_only:
        items = "kind = {doc:String}"
    else:
        items = (
            "(kind IN ({doc:String}, {copy:String})"
            " OR (kind = {listed:String} AND operation = {op:String}))"
        )
        params |= {"copy": SOURCE_COPY, "listed": LIST_ENTRY, "op": "knowledge.list"}
    client = ch or _default_client()
    where = (
        "org = {org:String} AND namespace = {ns:String}"
        f" AND item_key IN {{uris:Array(String)}} AND {items}"
    )
    for table in (TABLE, PRIVATE_TABLE):
        await mark(table, where, params, client)
        await client.execute(
            f"DELETE FROM {table} WHERE {where} SETTINGS lightweight_deletes_sync = 2", params
        )


async def insert(
    rows: list[dict[str, Any]], *, table: str = TABLE, ch: _CHClient | None = None
) -> None:
    """Write the read batch's rows to `table` (TABLE or PRIVATE_TABLE) in the background
    window: no read waits on them."""
    from server.core.repo_base import _default_client

    await (ch or _default_client()).insert(
        table, rows, settings=async_insert_settings(background=True)
    )


async def insert_committed(
    table: str, rows: list[dict[str, Any]], *, ch: _CHClient | None = None
) -> None:
    """Write a read's rows to `table` (TABLE or PRIVATE_TABLE) before its reply: one waited
    async insert whose buffer every process's such reads into the table share, written
    within `audit_receipt_commit_ms` and answered once a majority of the table's replicas
    hold it. It sends no caller's quota key, which would give each caller a buffer of its
    own (`without_quota_key`). Raises what the client raises."""
    from server.core.repo_base import _default_client

    with without_quota_key():
        await (ch or _default_client()).insert(
            table, rows, settings=quorum_async_insert_settings(settings.audit_receipt_commit_ms)
        )


async def insert_cursor(rows: list[dict[str, Any]], *, ch: _CHClient | None = None) -> None:
    """Write a position's receipt and wait for it: the caller answers that it is kept, and
    reads it back on the next call. A request waits on it, so it takes the request window
    (`async_insert_settings()`), not the read batch's background one."""
    from server.core.repo_base import _default_client

    await (ch or _default_client()).insert(TABLE, rows, settings=async_insert_settings())


async def cursor_watermark(
    org: str, namespace: str, kind: str, item_key: str, actor: str, *, ch: _CHClient | None = None
) -> int:
    """The highest version of `actor`'s receipts of one item inside the receipt retention
    (`retention_read_receipts_days`): the newest position kept for it, 0 for none. A read
    bound by it holds exactly the rows retention keeps, whatever whole monthly parts still
    hold past it. One range of the sort key."""
    from server.core.repo_base import _default_client

    row = await (ch or _default_client()).query_one(
        """
        SELECT max(version) AS watermark
        FROM loom.read_receipts
        WHERE org = {org:String} AND namespace = {ns:String} AND kind = {kind:String}
          AND item_key = {key:String} AND actor = {actor:String}
          AND ts >= now() - toIntervalDay({ttl:UInt32})
        """,
        {
            "org": org,
            "ns": namespace,
            "kind": kind,
            "key": item_key,
            "actor": actor,
            "ttl": settings.retention_read_receipts_days,
        },
    )
    return int((row or {}).get("watermark") or 0)


# The most items one request match names: the hits of a report's search reference.
MATCH_ITEMS = 20  # not a setting: the bound the report's wire field states


async def request_items(
    org: str,
    namespace: str,
    request_id: str,
    actor: str,
    items: Sequence[tuple[str, str]],
    *,
    ch: _CHClient | None = None,
) -> set[tuple[str, str]]:
    """The `(kind, item_key)` pairs among the first `MATCH_ITEMS` of `items` that a read
    of the last day served in the namespace under `request_id` to `actor`. Each pair is
    one prefix of the sort key cut to a day. The version is not compared: a receipt
    holds the version of the row the answer's text came from, which can differ from the
    one on the wire. No item, no statement."""
    from server.core.repo_base import _default_client

    pairs = list(dict.fromkeys((str(kind), str(key)) for kind, key in items))[:MATCH_ITEMS]
    if not pairs:
        return set()
    rows = await (ch or _default_client()).query_all(
        """
        SELECT kind, item_key
        FROM loom.read_receipts
        WHERE org = {org:String} AND namespace = {ns:String}
          AND (kind, item_key) IN {items:Array(Tuple(String, String))}
          AND ts >= now() - INTERVAL 1 DAY
          AND request_id = {rid:String} AND actor = {actor:String}
        LIMIT 1 BY kind, item_key
        LIMIT {n:UInt32}
        """,
        params={
            "org": org,
            "ns": namespace,
            "items": pairs,
            "rid": request_id,
            "actor": actor,
            "n": MATCH_ITEMS,
        },
    )
    return {(str(r["kind"]), str(r["item_key"])) for r in rows}


async def card_reads(
    org: str,
    cards: Sequence[tuple[str, str]],
    *,
    kind: str,
    actor: str,
    bot: str,
    person: str,
    audience: Sequence[str],
    days: int,
    ch: _CHClient | None = None,
) -> dict[tuple[str, str], int]:
    """How many receipts of `kind` each of `cards`, `(namespace, item_key)`, has in `org`
    from the last `days` days that name exactly `actor`, `bot`, `person` and `audience`;
    a card with none is left out. A receipt filed for an end user is of a read made for
    another party, and is not counted. Each card is one prefix of the sort key cut to the
    window. No card, no statement."""
    from server.core.repo_base import _default_client

    pairs = list(dict.fromkeys((str(ns), str(key)) for ns, key in cards))
    if not pairs:
        return {}
    rows = await (ch or _default_client()).query_all(
        """
        SELECT namespace, item_key, count() AS reads
        FROM loom.read_receipts
        WHERE org = {org:String} AND kind = {kind:String}
          AND (namespace, item_key) IN {cards:Array(Tuple(String, String))}
          AND actor = {actor:String} AND user_id = {no_user:String}
          AND bot = {bot:String} AND person = {person:String}
          AND audience = {audience:Array(String)}
          AND ts >= now() - toIntervalDay({days:UInt16})
        GROUP BY namespace, item_key
        LIMIT {n:UInt32}
        """,
        params={
            "org": org,
            "kind": kind,
            "cards": pairs,
            "actor": actor,
            "no_user": SENTINEL,
            "bot": bot,
            "person": person,
            "audience": list(audience),
            "days": days,
            "n": len(pairs),
        },
    )
    return {(str(r["namespace"]), str(r["item_key"])): int(r["reads"]) for r in rows}


async def keys_served_to_run(
    org: str, namespace: str, run_id: str, since: datetime, n: int, *, ch: _CHClient | None = None
) -> list[str]:
    """The memory keys reads labelled with `run_id` served in the namespace since `since`,
    newest first, at most `n`: what a session's start pack, prompt recalls and file
    context showed it. By `run_id` alone (`run_id_bloom_idx`): an `OR session_id` would
    read the namespace's receipts of the whole month."""
    from server.core.repo_base import _default_client

    rows = await (ch or _default_client()).query_all(
        """
        SELECT item_key, max(ts) AS last_ts
        FROM loom.read_receipts
        WHERE org = {org:String} AND namespace = {ns:String} AND kind = 'memory'
          AND run_id = {run:String} AND ts >= {since:DateTime}
        GROUP BY item_key
        ORDER BY last_ts DESC
        LIMIT {n:UInt32}
        """,
        params={"org": org, "ns": namespace, "run": run_id, "since": since, "n": n},
    )
    return [str(r["item_key"]) for r in rows]


async def keys_read_in_session(
    org: str,
    namespace: str,
    keys: Sequence[str],
    since: datetime,
    *,
    session_id: str,
    run_id: str,
    ch: _CHClient | None = None,
) -> set[str]:
    """Those of `keys` (at most `MATCH_ITEMS`) a read served in the namespace since `since`
    under the session or its run. Only a named id matches: a read that named no session or
    run is stored under `'-'`, which is no one's. No key or no named id, no statement."""
    from server.core.repo_base import _default_client

    wanted = list(dict.fromkeys(keys))[:MATCH_ITEMS]
    ids = {col: v for col, v in (("session_id", named(session_id)), ("run_id", named(run_id))) if v}
    if not wanted or not ids:
        return set()
    # The column names are the literals above; the ids are bound.
    either = " OR ".join(f"{col} = {{{col}:String}}" for col in ids)
    rows = await (ch or _default_client()).query_all(
        f"""
        SELECT DISTINCT item_key FROM loom.read_receipts
        WHERE org = {{org:String}} AND namespace = {{ns:String}} AND kind = 'memory'
          AND item_key IN {{keys:Array(String)}} AND ts >= {{since:DateTime}}
          AND ({either})
        LIMIT {{n:UInt32}}
        """,
        params={"org": org, "ns": namespace, "keys": wanted, "since": since, "n": len(wanted)}
        | ids,
    )
    return {str(r["item_key"]) for r in rows}
