"""Statements over loom.memory_code_links (a memory's links to the code it is about)
and loom.memory_code_link_queue (the memory writes the link worker reads)."""

from __future__ import annotations

import asyncio
import time
from collections import defaultdict
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import replace
from datetime import datetime
from typing import Any, NamedTuple, TypedDict, cast, get_origin, get_type_hints

from server.code.domain.anchor_rows import FollowRow
from server.core import governance_journal, label_scope, naming, pg, pg_registry, request_work
from server.core.ch import decision_reads
from server.core.ch_params import chunks, chunks_multi, fitting, rendered_width
from server.core.datetimes import naive_utc_now
from server.core.final_reads import keyed_by_index, keys_holding
from server.core.key_range import after_key_params, after_key_sql
from server.core.label_scope import LabelScope
from server.core.repo_base import _CHClient, _default_client, query_all_sliced
from server.core.schema import link_queue_view
from server.core.tombstone_purge import purge_tombstones
from server.identity.domain.read_scope import ReadFilters, scope_and
from server.memory.domain import code_change, sealed_memory
from server.memory.domain.code_link_keys import (
    IDENTITY,
    LINK_KEY,
    LINK_SORT_KEY,
    REF_KEY,
    REF_SORT_KEY,
    QueuePosition,
)
from server.memory.domain.record_kinds import SET_ASIDE_NOTE
from server.memory.domain.temporal_sql import served_status_sql
from server.memory.store import pg_memory
from server.memory.store.rows import IdentityKey
from server.memory.store.sql import FILE_LISTING_VISIBLE, attested_sql
from server.settings import settings

TABLE = "loom.memory_code_links"
# The PR and issue refs (`server.memory.store.event_refs`), which the sweep, the drop of
# erased memories' rows and the queue's heads read too; named here so the two stores stay
# apart.
REFS_TABLE = "loom.memory_event_refs"


class ChangedCallee(TypedDict):
    """A function, method or constant the linked code calls or reads whose own code changed
    since the memory was written, the commit that changed it and when Loom recorded that."""

    path: str
    name: str
    commit: str
    at: datetime


class LinkRow(FollowRow):
    """A row of loom.memory_code_links, read or to write; `memory_id` as text. The follow
    columns are `FollowRow`'s."""

    namespace: str
    memory_id: str
    memory_key: str
    agent: str
    user_id: str
    session_id: str
    inputs_hash: str
    complete: int
    policy_due: int
    suggestion: str
    judged_hash: str
    checked_at: datetime
    changed_at: datetime  # when the stale mark was made (`code_change.marked_at`)
    deps_changed: list[ChangedCallee]  # the newest; `deps_more` counts the rest
    deps_more: int
    deps_checked_commit: str  # the commit the two were computed at; '' for not computed
    tombstoned_at: datetime | None


# a link, its changed callees and how many more there are
type DepsWrite = tuple[LinkRow, list[ChangedCallee], int]


# the columns whose default is not their type's empty value
_DEFAULTS: dict[str, Any] = {
    "user_id": "-",
    "session_id": "-",
    "complete": 1,
    "state": "fresh",
    "changed_at": code_change.NO_MARK,
}


def _empty(hint: Any) -> Any:
    return [] if get_origin(hint) is list else {str: "", int: 0}.get(hint)


LINK_COLS: dict[str, Any] = {
    name: _DEFAULTS.get(name, _empty(hint)) for name, hint in get_type_hints(LinkRow).items()
}


class PendingLink(LinkRow):
    expired: int  # older than the days `pending` was asked for


def _links(rows: list[dict[str, Any]]) -> list[LinkRow]:
    """Link rows read back, `memory_id` (a UUID) as text."""
    for r in rows:
        r["memory_id"] = str(r["memory_id"])
    return cast(list[LinkRow], rows)


_LIVE = f"FROM {TABLE} FINAL WHERE tombstoned_at IS NULL"


def link_row(base: LinkRow | None = None, *, follows: int | None = None, **fields: Any) -> LinkRow:
    """A full link row: `base` (a row read back) with `fields` over it, a fresh version;
    with `follows`, the version right after that one, so any write made since it wins.
    `changed_at`, unless given, is `code_change.mark_time`'s: a mark with no stored time
    keeps the check it reads as before `checked_at` moves."""
    if unknown := fields.keys() - LINK_COLS.keys():
        raise TypeError(f"no such link column: {', '.join(sorted(unknown))}")
    read: Mapping[str, object] = base or {}
    was = {k: read.get(k, d) for k, d in LINK_COLS.items()}
    row = was | fields
    now = naive_utc_now()
    if "changed_at" not in fields:
        row["changed_at"] = code_change.mark_time(was, row, now)
    row["checked_at"] = row["checked_at"] or now
    row["version"] = time.time_ns() if follows is None else follows + 1
    return cast(LinkRow, row)


async def insert(rows: list[LinkRow], *, ch: _CHClient | None = None) -> None:
    """Write `rows`; where an org had a recent erasure, delete those of gone memories again."""
    if not rows:
        return
    ch = ch or _default_client()
    await ch.insert(TABLE, cast(list[dict[str, Any]], rows))
    await drop_rows_of_erased(ch, TABLE, cast(list[Mapping[str, Any]], rows))


async def drop_rows_of_erased(ch: _CHClient, table: str, rows: Sequence[Mapping[str, Any]]) -> None:
    """Delete the rows of `table` (keyed by org and memory_id) just written for memories
    that are gone, in the orgs with a recent erasure: a writer that read before it would
    bring back what it removed. `sweep_page` retries what this misses."""
    by_org: dict[str, set[str]] = defaultdict(set)
    for r in rows:
        by_org[r["org"]].add(r["memory_id"])
    erasing = await erasing_orgs(ch, sorted(by_org))
    with governance_journal.not_journalled("erasure.fence"):
        await _drop_unlinkable(
            ch, {org: ids for org, ids in by_org.items() if org in erasing}, table=table
        )


async def erasing_orgs(ch: _CHClient, orgs: list[str]) -> set[str]:
    """The orgs among `orgs` with an erasure not finished, or finished in the last day; a
    failed one that is never retried stops counting a day after it ended. A session saga
    does not count: it removes no memory a link or an instruction ref points at. A
    decision statement."""
    with decision_reads():
        rows = await ch.query_all(
            "SELECT DISTINCT org FROM loom.erasure_requests FINAL "
            "WHERE org IN {orgs:Array(String)} "
            "AND (completed_at IS NULL OR completed_at > now() - INTERVAL 1 DAY) "
            "AND scope_type != 'session'",
            params={"orgs": orgs},
        )
    return {str(r["org"]) for r in rows}


# A page of links in key order starts after a place and memory (`LINK_KEY`): its cursor
# names no writer.
_KEY_COLUMNS = LINK_KEY
_KEY = ", ".join(LINK_KEY)


def _key_types(key: Sequence[str]) -> tuple[str, ...]:
    """The ClickHouse types of a sort key's columns: `memory_id` a UUID, the rest text."""
    return tuple("UUID" if c == "memory_id" else "String" for c in key)


_KEY_TYPES = _key_types(LINK_KEY)


# rows a sweep page reads per memory write a pass links: a key-only read
SWEEP_ROWS_PER_WRITE = 10
# each table the sweep pages through: the key its cursor names, and its sort key
_SWEPT = {TABLE: (LINK_KEY, LINK_SORT_KEY), REFS_TABLE: (REF_KEY, REF_SORT_KEY)}


async def sweep_page(
    after: tuple[str, ...] | None,
    limit: int,
    *,
    table: str = TABLE,
    ch: _CHClient | None = None,
) -> tuple[tuple[str, ...] | None, int]:
    """Drop unlinkable memories' rows and old tombstones among the next `limit` ×
    `SWEEP_ROWS_PER_WRITE` rows of `table` (the links, or the PR and issue refs) after
    `after`, in the order of its sort key, less those of the last place and memory
    (`_whole_places`); returns the next page's start (None at the table's end) and the
    memories. The tombstones are judged by the whole sort key: a row of each stored
    memory is its own."""
    ch = ch or _default_client()
    rows_per_page = int(limit) * SWEEP_ROWS_PER_WRITE
    key, sort_key = _SWEPT[table]
    columns = ", ".join(key)
    since = f"WHERE {after_key_sql(key, _key_types(key))}" if after else ""
    read = await ch.query_all(
        # memory_id as stored: an alias of that name would be what WHERE and ORDER BY
        # read, a String against the cursor's UUID
        f"SELECT {', '.join(sort_key)} FROM {table} {since} "
        f"ORDER BY {columns} LIMIT {{lim:UInt32}}",
        params={"lim": rows_per_page, **after_key_params(after or ())},
    )
    rows, last = _whole_places(read, rows_per_page, key)
    by_org: dict[str, set[str]] = defaultdict(set)
    for r in rows:
        by_org[str(r["org"])].add(str(r["memory_id"]))
    with governance_journal.not_journalled("store.derived"):
        dropped = await _drop_unlinkable(ch, by_org, table=table)
        keys = [tuple(r[c] for c in sort_key) for r in rows]
        typed = tuple(zip(sort_key, _key_types(sort_key), strict=True))
        await purge_tombstones(ch, table, typed, keys)
    return last, dropped


async def _drop_unlinkable(
    ch: _CHClient, by_org: dict[str, set[str]], *, table: str = TABLE
) -> int:
    """Delete the rows of `table` (the links unless given) older than this read of the
    memories in `by_org` that are unlinkable: gone, tombstoned, or a raw tool observation
    (a key that starts `obs:`); returns how many memories that was. Under Postgres the
    heads are read there, for every org at once (`_drop_unlinkable_pg`)."""
    if pg.enabled():
        return await _drop_unlinkable_pg(ch, by_org, table=table)
    dropped = 0
    for org, ids in by_org.items():
        before = time.time_ns()
        linkable = await query_all_sliced(
            ch,
            "SELECT DISTINCT toString(memory_id) AS mid FROM loom.memory FINAL "
            "WHERE org = {org:String} AND memory_id IN {ids:Array(UUID)} "
            "AND tombstoned_at IS NULL AND NOT startsWith(memory_key, 'obs:')",
            {"org": org, "ids": sorted(ids)},
            "ids",
        )
        unlinkable = sorted(ids - {str(r["mid"]) for r in linkable})
        for part in chunks(unlinkable):
            await ch.execute(
                f"DELETE FROM {table} WHERE org = {{org:String}} "
                "AND memory_id IN {ids:Array(UUID)} AND version < {before:UInt64} "
                "SETTINGS lightweight_deletes_sync = 2",
                params={"org": org, "ids": part, "before": before},
            )
        dropped += len(unlinkable)
    return dropped


async def _drop_unlinkable_pg(ch: _CHClient, by_org: dict[str, set[str]], *, table: str) -> int:
    """`_drop_unlinkable` from the Postgres heads: one durable read of every org's
    memories and one DELETE of the unlinkable ones, under one version bound taken before
    the read. A link made from a committed head stays while its row is still to be
    published to ClickHouse."""
    before = time.time_ns()
    ids = [(org, mid) for org, mids in by_org.items() for mid in mids]
    unlinkable = sorted(set(ids) - await pg_memory.linkable_ids(ids))
    for part in chunks(unlinkable):
        await ch.execute(
            f"DELETE FROM {table} WHERE (org, memory_id) IN {{ids:Array(Tuple(String, UUID))}} "
            "AND version < {before:UInt64} SETTINGS lightweight_deletes_sync = 2",
            params={"ids": part, "before": before},
        )
    return len(unlinkable)


def tombstones(rows: Sequence[LinkRow]) -> list[LinkRow]:
    """`rows` deleted, each one version above the row read (`link_row`): a write made
    since it was read is newer and stays. A tombstone keeps no suggestion, a rewrite of
    the memory's text, and no changed callee."""
    now = naive_utc_now()
    return [
        link_row(
            r,
            follows=r["version"],
            tombstoned_at=now,
            checked_at=now,
            suggestion="",
            judged_hash="",
            deps_changed=[],
            deps_more=0,
        )
        for r in rows
    ]


def _by_index(filters: str) -> str:
    """The filter clause of a read of the live links by columns the sort key's prefix
    does not reach (`final_reads.keyed_by_index`)."""
    return keyed_by_index(TABLE, _KEY, filters)


async def for_memories(
    org: str, memory_ids: Sequence[str], *, ch: _CHClient | None = None
) -> list[LinkRow]:
    """Live links of these memories."""
    if not memory_ids:
        return []
    rows = await query_all_sliced(
        ch or _default_client(),
        f"SELECT * {_LIVE}" + _by_index("org = {org:String} AND memory_id IN {ids:Array(UUID)}"),
        {"org": org, "ids": sorted({str(i) for i in memory_ids})},
        "ids",
    )
    return _links(rows)


async def for_memories_in(
    memories: Sequence[tuple[str, str]], *, ch: _CHClient | None = None
) -> list[LinkRow]:
    """`for_memories` for (org, memory_id) pairs of any number of orgs, in one read."""
    if not memories:
        return []
    rows = await query_all_sliced(
        ch or _default_client(),
        f"SELECT * {_LIVE}" + _by_index("(org, memory_id) IN {ids:Array(Tuple(String, UUID))}"),
        {"ids": sorted(set(memories))},
        "ids",
    )
    return _links(rows)


async def for_paths(
    org: str,
    code_namespaces: Sequence[str] | None,
    paths: Sequence[str],
    *,
    include_former: bool = False,
    namespaces: Sequence[str] | None = None,
    states: Sequence[str] | None = None,
    ch: _CHClient | None = None,
) -> list[LinkRow]:
    """Live links of `code_namespaces` (None: every one) on `paths`; with
    `include_former`, also those that were there before a move or were made there. Only
    those of the memory `namespaces` and in `states`, when given."""
    ch = ch or _default_client()
    columns = ("path", "former_paths", "anchored_path") if include_former else ("path",)
    narrow = {"namespace": namespaces, "state": states}
    # one read per column, each narrowed by its own index: an OR of them by none
    reads = await asyncio.gather(
        *(_for_code(ch, org, code_namespaces, {column: paths, **narrow}) for column in columns)
    )
    return list({key_of(r): r for rows in reads for r in rows}.values())


async def in_code_namespace(
    org: str, code_namespace: str, *, ch: _CHClient | None = None
) -> list[LinkRow]:
    """Every live link of `code_namespace`."""
    return await _for_code(ch or _default_client(), org, [code_namespace], {})


async def _path_hint_rows(sql: str, params: dict[str, Any], until: float) -> list[dict[str, Any]]:
    remaining = until - time.monotonic()
    if remaining <= 0:
        return []
    limit = settings.code_result_path_hint_rows
    rows = await _default_client().query_all(
        sql,
        params | {"lim": limit + 1},
        settings={
            "max_execution_time": remaining,
            "timeout_before_checking_execution_speed": 0,
            "timeout_overflow_mode": "throw",
        },
    )
    return rows if len(rows) <= limit else []


async def path_hint_links(
    org: str,
    namespaces: Sequence[str],
    trunk: str,
    revisions: list[tuple[str, str]],
    *,
    until: float,
) -> list[dict[str, Any]]:
    """Current-revision metadata of the links at a definition in the files of one source
    response, with what `code_change.standing` reads, of the memories of `namespaces`, the
    names their rows live in (a shadow row's links carry the shadow's), each with where its
    row is stored (`stored_at`)."""
    if not revisions or fitting(revisions) != revisions:
        return []
    return await _path_hint_rows(
        f"""
        SELECT path, qualified_name, namespace, agent, user_id, session_id, memory_key,
               toString(memory_id) AS mid, inputs_hash,
               checked_commit, start_line, end_line, state, changed_at, checked_at,
               deps_changed, deps_more
        {_LIVE} AND org = {{org:String}} AND code_namespace = {{trunk:String}}
          AND path IN {{paths:Array(String)}}
          AND (path, checked_commit) IN {{revisions:Array(Tuple(String, String))}}
          AND namespace IN {{nss:Array(String)}}
          AND complete AND qualified_name != '' AND state IN {{located:Array(String)}}
        LIMIT {{lim:UInt32}}
        """,
        {
            "org": org,
            "trunk": trunk,
            "paths": [path for path, _ in revisions],
            "revisions": revisions,
            "nss": list(namespaces),
            "located": list(code_change.LOCATED),
        },
        until,
    )


async def _held_heads_scope(org: str, stored: Iterable[str]) -> LabelScope:
    """The request's label scope of a read of memory heads at identities stored under the
    names `stored`: that of those names' targets with no requested version. The request
    holds its store figures back by that scope and the org first
    (`request_work.withhold_store_parts_under`), whatever the read finds."""
    label = label_scope.without_requested(
        await label_scope.scope(org, {naming.target_of(n) for n in stored})
    )
    await request_work.withhold_store_parts_under(org, label)
    return label


async def _held_heads_condition(params: dict[str, Any], org: str, stored: Iterable[str]) -> str:
    """The request's label condition of a read of memory heads at identities stored under
    the names `stored`, its values bound in `params`: the scope of those names' targets
    with no requested version (`_held_heads_scope`), as `label_scope.where_stored` renders
    it with `requested` False. The read prunes by the names, and the condition drops a row
    it does not admit after the merge, so a version of another label set at an identity of
    the shadow is read with any granule the read takes for a row it may admit, and a
    granule at the edge of a target's rows can hold rows of a shadow sorted beside it: the
    rows and bytes it reads grow with them, which is why the scope is held first."""
    label = await _held_heads_scope(org, stored)
    return label_scope.namespaces_sql(label, params, table="loom.memory")


async def path_hint_heads(
    org: str, candidates: list[StoredAt], *, until: float
) -> list[dict[str, Any]]:
    """Eligible memory heads for the hint, without reading their values: those stored at
    `candidates` (`stored_at`, under the name each row lives in) that the request's label
    scope of their targets serves on loom.memory (a shadow row the caller wrote included),
    no version an open publication request lets in among them, as the lesson read beside
    the code answer reads them, holding the request's store figures back by that scope
    first (`_held_heads_condition`). The candidates are bound a slice at a time, each
    under the field cap (`chunks`): a stored row of user and session ids renders in about
    170 bytes, so the links a source response may serve can pass one field. No heads when
    the time runs out before a slice. Under Postgres they are the authority's heads at
    the candidates under the same scope, held back the same way (`_path_hint_heads_pg`)."""
    if not candidates:
        return []
    if pg.enabled():
        return await _path_hint_heads_pg(org, candidates, until)
    params: dict[str, Any] = {"org": org}
    names = await _held_heads_condition(params, org, [c.namespace for c in candidates])
    sql = f"""
        SELECT namespace, agent, user_id, session_id, memory_key, toString(memory_id) AS mid,
               toString(content_sha256) AS sha, tags, files,
               confirmed_at, verified_by, verified_at, verified_sha256
        FROM loom.memory FINAL
        WHERE org = {{org:String}} AND {names}
          AND (namespace, agent, user_id, session_id, memory_key, memory_id)
              IN {{candidates:Array(Tuple(String, String, String, String, String, UUID))}}
          AND ({FILE_LISTING_VISIBLE}) AND {served_status_sql()}
        LIMIT {{lim:UInt32}}
        """
    heads: list[dict[str, Any]] = []
    for part in chunks(candidates):
        if until <= time.monotonic():
            return []
        heads += await _path_hint_rows(sql, params | {"candidates": part}, until)
    return heads


# The columns of the hint's head read, as a Postgres head holds them (`_pg_head`).
_PATH_HINT_FIELDS = (
    "namespace", "agent", "user_id", "session_id", "memory_key", "mid", "sha", "tags", "files",
    "confirmed_at", "verified_by", "verified_at", "verified_sha256",
)  # fmt: skip


async def _path_hint_heads_pg(
    org: str, candidates: list[StoredAt], until: float
) -> list[dict[str, Any]]:
    """`path_hint_heads` under Postgres: the authority's heads stored at `candidates`, each
    while it holds the id named there, that a file listing shows
    (`pg_memory.listed_heads_holding_at`, which opens no sealed content), under the scope
    the ClickHouse read holds first (`_held_heads_scope`), in the hint's columns. One
    statement names every candidate: Postgres binds its arrays whole, under no field cap,
    and answers one head at most for each, so the read takes no row bound beside the one
    the links were read under (`path_hint_links`). As `_path_hint_rows`: nothing once the
    deadline `until` has passed. The statement takes no timer of its own: the request
    cuts the hint at that deadline (`enrich.bounded`)."""
    label = await _held_heads_scope(org, [c.namespace for c in candidates])
    if until <= time.monotonic():
        return []
    heads = await pg_memory.listed_heads_holding_at(org, candidates, label=label)
    return [{c: h[c] for c in _PATH_HINT_FIELDS} for h in map(_pg_head, heads)]


async def for_commits(
    org: str, code_namespaces: Sequence[str], commits: Sequence[str], *, ch: _CHClient | None = None
) -> list[LinkRow]:
    """Live links of `code_namespaces` last checked at one of `commits`."""
    narrow: dict[str, Sequence[str] | None] = {"checked_commit": commits}
    return await _for_code(ch or _default_client(), org, code_namespaces, narrow)


def key_of(r: LinkRow) -> tuple[str, ...]:
    """The table's sort key of link `r`: its place, its memory's name and id, and the
    writer of the row it was made from."""
    row = cast(Mapping[str, str], r)
    return tuple(row[c] for c in LINK_SORT_KEY)


def _whole_places[R: Mapping[str, Any]](
    rows: list[R], limit: int, key: Sequence[str]
) -> tuple[list[R], tuple[str, ...] | None]:
    """The rows of a page read `limit` rows in `key` order, less those of its last place
    and memory, which the next page reads whole, and where that page starts (None at the
    table's end). The rows of one place and memory, one per writer, share the key a page
    starts after, so a page that ended among them would pass over the rest. A page of one
    place and memory alone keeps its rows, and the next starts after it, passing over any
    more of them until the next round. `LIMIT n WITH TIES` would end a page after them
    instead, but ClickHouse stops a read in key order early only at a plain `LIMIT`: with
    ties it reads on toward the table's end."""
    if len(rows) < int(limit):
        return rows, None
    last = tuple(str(rows[-1][c]) for c in key)
    cut = len(rows)
    while cut and tuple(str(rows[cut - 1][c]) for c in key) == last:
        cut -= 1
    if cut == 0:
        return rows, last
    return rows[:cut], tuple(str(rows[cut - 1][c]) for c in key)


# Columns a read narrows by a bloom filter alone: none is in the sort key.
_OFF_KEY = frozenset({"former_paths", "anchored_path"})


async def _for_code(
    ch: _CHClient,
    org: str,
    code_namespaces: Sequence[str] | None,
    narrow: dict[str, Sequence[str] | None],
) -> list[LinkRow]:
    """Live links of `code_namespaces` with each column of `narrow` in its values (None:
    any); the one long list, a pass's changed paths or its commits, bound in slices."""
    where = ["org = {org:String}"]
    params: dict[str, Any] = {"org": org}
    long = ""
    for column, values in {"code_namespace": code_namespaces, **narrow}.items():
        if values is not None:
            bound = f"{{{column}:Array(String)}}"
            # an array column holds any of them
            where.append(
                f"hasAny(former.path, {bound})"
                if column == "former_paths"
                else f"{column} IN {bound}"
            )
            params[column] = list(values)
            if column in ("path", "former_paths", "anchored_path", "checked_commit"):
                long = column
    filters = " AND ".join(where)
    off_key = _OFF_KEY.intersection(narrow)
    sql = f"SELECT * {_LIVE}" + (_by_index(filters) if off_key else f" AND {filters}")
    return _links(
        await query_all_sliced(ch, sql, params, long) if long else await ch.query_all(sql, params)
    )


_UNCOVERED = (
    "{_LIVE} AND org = {{org:String}} AND code_namespace = {{cns:String}} "
    "AND state != 'pending' AND NOT covered AND checked_commit != {{head:String}}"
)


async def uncovered(
    org: str,
    code_namespace: str,
    head: str,
    *,
    after: tuple[str, ...] | None,
    limit: int,
    ch: _CHClient | None = None,
) -> tuple[list[LinkRow], tuple[str, ...] | None]:
    """Up to `limit` live links no pass has covered and not checked at `head`, in key
    order after `after`, less those of the last place and memory (`_whole_places`), and
    the next page's start (None at the end)."""
    past = f"AND {after_key_sql(_KEY_COLUMNS, _KEY_TYPES)} " if after else ""
    rows = _links(
        await (ch or _default_client()).query_all(
            "SELECT * "
            + _UNCOVERED.format(_LIVE=_LIVE)
            + f" {past}ORDER BY {_KEY} LIMIT {{lim:UInt32}}",
            params={
                "org": org,
                "cns": code_namespace,
                "head": head,
                "lim": int(limit),
                **after_key_params(after or ()),
            },
        )
    )
    return _whole_places(rows, limit, _KEY_COLUMNS)


async def deps_unchecked(
    org: str, code_namespace: str, *, after: str, limit: int, ch: _CHClient | None = None
) -> list[LinkRow]:
    """The live links at a definition whose changed callees are not computed: never yet,
    dropped by a build without their columns, or no longer known. `limit` of them in path
    order after the path `after`, and the rest of those on the last path, so that a path
    resumes the read."""
    return _links(
        await (ch or _default_client()).query_all(
            f"SELECT * {_LIVE} AND org = {{org:String}} AND code_namespace = {{cns:String}} "
            "AND path > {after:String} AND qualified_name != '' "
            "AND state IN {located:Array(String)} AND deps_checked_commit = '' "
            "ORDER BY path LIMIT {lim:UInt32} WITH TIES",
            params={
                "org": org,
                "cns": code_namespace,
                "after": after,
                "located": list(code_change.LOCATED),
                "lim": int(limit),
            },
        )
    )


async def write_deps(links: Sequence[DepsWrite], commit: str) -> None:
    """`links` as computed at `commit`, each right above the version read: a write made
    since wins."""
    await insert(
        [
            link_row(
                a,
                follows=a["version"],
                deps_changed=callees,
                deps_more=more,
                deps_checked_commit=commit,
            )
            for a, callees, more in links
        ]
    )


async def stale_fingerprints(
    org: str,
    code_namespace: str,
    version: str,
    *,
    after: tuple[str, ...] | None,
    limit: int,
    ch: _CHClient | None = None,
) -> tuple[list[LinkRow], tuple[str, ...] | None]:
    """Up to `limit` live links of the namespace fingerprinted under another `version`,
    in key order after `after`, less those of the last place and memory
    (`_whole_places`), and the next page's start (None at the end)."""
    since = f"AND {after_key_sql(_KEY_COLUMNS, _KEY_TYPES)} " if after else ""
    rows = _links(
        await (ch or _default_client()).query_all(
            f"SELECT * {_LIVE} AND org = {{org:String}} AND code_namespace = {{cns:String}} "
            f"AND state != 'pending' AND fingerprint_version != {{v:String}} {since}"
            f"ORDER BY {_KEY} LIMIT {{lim:UInt32}}",
            params={
                "org": org,
                "cns": code_namespace,
                "v": version,
                "lim": int(limit),
                **after_key_params(after or ()),
            },
        )
    )
    return _whole_places(rows, limit, _KEY_COLUMNS)


async def pending(
    org: str,
    code_namespace: str,
    *,
    days: int,
    after: tuple[int, str] | None,
    before: int,
    limit: int,
    ch: _CHClient | None = None,
) -> tuple[list[PendingLink], tuple[int, str] | None]:
    """Read pending names and pre-index markers from the current scan cycle."""
    since = ""
    params: dict[str, Any] = {
        "org": org,
        "cns": code_namespace,
        "days": int(days),
        "before": before,
        "lim": int(limit),
    }
    if after:
        since = "AND (version, scan_digest) > ({after_version:UInt64}, {after_digest:String}) "
        params.update(after_version=after[0], after_digest=after[1])
    # Relinking can give several rows one version. Break ties without persisting
    # the original link key in a cursor that can outlive the memory; the rows of one
    # place and memory at one version, one per writer, end a page together.
    rows = await (ch or _default_client()).query_all(
        "SELECT *, checked_at < toDateTime(fromUnixTimestamp64Nano(toInt64({before:UInt64}))) "
        "- INTERVAL {days:UInt32} DAY AS expired, "
        "hex(sipHash128(path, qualified_name, namespace, memory_id)) AS scan_digest "
        f"{_LIVE} AND org = {{org:String}} AND code_namespace = {{cns:String}} "
        "AND state = 'pending' AND version < {before:UInt64} "
        f"{since}ORDER BY version, scan_digest LIMIT {{lim:UInt32}} WITH TIES "
        "SETTINGS optimize_move_to_prewhere_if_final = 0",
        params=params,
    )
    nxt = (
        (int(rows[-1]["version"]), str(rows[-1]["scan_digest"]))
        if len(rows) >= int(limit)
        else None
    )
    for row in rows:
        row.pop("scan_digest")
    return cast(list[PendingLink], _links(rows)), nxt


async def lost(
    org: str, code_namespace: str, *, days: int, ch: _CHClient | None = None
) -> list[LinkRow]:
    """The namespace's unresolved and missing links that entered that state at most
    `days` ago."""
    rows = await (ch or _default_client()).query_all(
        f"SELECT * {_LIVE} AND org = {{org:String}} AND code_namespace = {{cns:String}} "
        "AND state IN ('unresolved', 'missing') "
        "AND checked_at > now() - INTERVAL {days:UInt32} DAY",
        params={"org": org, "cns": code_namespace, "days": int(days)},
    )
    return _links(rows)


async def policy_due(
    org: str, code_namespace: str, version: str, *, limit: int, ch: _CHClient | None = None
) -> list[str]:
    """Up to `limit` memories with a link of `code_namespace` hashed under rules `version`
    whose policy has yet to run, the longest unchecked first."""
    rows = await (ch or _default_client()).query_all(
        f"SELECT toString(memory_id) AS mid, max(checked_at) AS last_checked {_LIVE} "
        "AND org = {org:String} AND code_namespace = {cns:String} AND policy_due = 1 "
        "AND fingerprint_version = {version:String} "
        "GROUP BY memory_id ORDER BY last_checked, mid LIMIT {lim:UInt32}",
        params={"org": org, "cns": code_namespace, "version": version, "lim": int(limit)},
    )
    return [str(r["mid"]) for r in rows]


async def code_namespaces(
    among: Sequence[tuple[str, str]] | None = None, *, ch: _CHClient | None = None
) -> list[tuple[str, str]]:
    """Every (org, code namespace) holding a live link, and maybe one whose links were
    all tombstoned since: read without FINAL. With `among`, only those of them, read by
    the sort key's prefix."""
    within = (
        "AND (org, code_namespace) IN {among:Array(Tuple(String, String))} "
        if among is not None
        else ""
    )
    rows = await (ch or _default_client()).query_all(
        f"SELECT DISTINCT org, code_namespace FROM {TABLE} WHERE tombstoned_at IS NULL "
        f"{within}ORDER BY org, code_namespace",
        params={"among": sorted(among)} if among is not None else None,
    )
    return [(str(r["org"]), str(r["code_namespace"])) for r in rows]


_HEAD_COLUMNS = """
SELECT org, namespace, agent, user_id, session_id, memory_key, actor,
       toString(memory_id) AS mid, value, tags, files,
       toString(content_sha256) AS sha,
       CAST(status AS String) AS status, tombstoned_at,
       pinned, lock_mode, lock_until, verified_by, verified_sha256, verified_at,
       confirmed_at, sensitivity, updated_at, memory_type, valid_to, invalid_at, temporal_anchor"""
_HEADS = _HEAD_COLUMNS + "\nFROM loom.memory FINAL\n"
# The `_HEADS` columns a stored row holds under the same name.
_HEAD_FIELDS = (
    "org", "namespace", "agent", "user_id", "session_id", "memory_key", "actor", "value",
    "tags", "files", "tombstoned_at", "pinned", "lock_mode", "lock_until", "verified_by",
    "verified_sha256", "verified_at", "confirmed_at", "sensitivity", "updated_at", "memory_type",
    "valid_to", "invalid_at", "temporal_anchor",
)  # fmt: skip
# `_HEADS` with what tells the tombstone a move leaves from a delete's (`source_trace`,
# `labels.left_by_a_move`) and the removal entries that can hide a row of a target from a
# reader of its shadow (`reach_removed`), which decide whether a row takes copies of its
# id's links (`code_links._moved`). The other reads built on `_HEADS` do not select them.
# Each statement names its table, so the label census sees what it reads
# (`tests/unit/label_reads.py`).
_TRACED_HEADS = _HEAD_COLUMNS + ",\n       source_trace, reach_removed\nFROM loom.memory FINAL\n"
_TRACED_FIELDS = (*_HEAD_FIELDS, "source_trace", "reach_removed")


def _pg_head(row: Mapping[str, Any], fields: Sequence[str] = _HEAD_FIELDS) -> dict[str, Any]:
    """A Postgres head (`pg_memory.decode_head`) in `_HEADS`' columns, or in those `fields`
    name (`_TRACED_FIELDS`)."""
    head = {c: row.get(c) for c in fields}
    head["mid"] = str(row["memory_id"])
    head["sha"] = str(row["content_sha256"])
    head["status"] = str(row["status"])
    return head


# What a hit's code state reads of its memory's head: the identity, the id, what its links
# and a person's hold are judged by, and its clear times (`code_change.clear_times`). No `value`.
_SERVED_HEADS = """
SELECT namespace, agent, user_id, session_id, memory_key, toString(memory_id) AS mid,
       tags, files, toString(content_sha256) AS sha,
       pinned, lock_mode, lock_until, verified_by, verified_sha256, verified_at, confirmed_at
FROM loom.memory FINAL
"""
# The `_SERVED_HEADS` columns, as a Postgres head holds them (`_pg_head`).
_SERVED_FIELDS = (
    "namespace", "agent", "user_id", "session_id", "memory_key", "mid", "tags", "files", "sha",
    "pinned", "lock_mode", "lock_until", "verified_by", "verified_sha256", "verified_at",
    "confirmed_at",
)  # fmt: skip


async def served_heads(
    org: str,
    idents: Sequence[tuple[str, str, str, str, str]],
    *,
    scope: ReadFilters,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """The served memories at these (namespace, agent, user_id, session_id, memory_key)
    that lie inside the read scope `scope`, in `_SERVED_HEADS`' columns: read by the
    identity, the table's sort key, a slice of the list at a time, under the request's
    label scope of the targets of the names they are stored under, the caller's own rows
    of a set it reads on its own rows alone included and no version an open publication
    request lets in, holding the request's store figures back by that scope first
    (`_held_heads_condition`). Under Postgres they are the authority's heads under the same
    two scopes (`pg_memory.served_heads_at`, which opens no sealed content), held back the
    same way."""
    if not idents:
        return []
    wanted = sorted(set(idents))
    if pg.enabled():
        label = await _held_heads_scope(org, [i[0] for i in wanted])
        heads = await pg_memory.served_heads_at(org, wanted, label=label, scope=scope)
        return [{c: h[c] for c in _SERVED_FIELDS} for h in map(_pg_head, heads)]
    params: dict[str, Any] = {"org": org, "idents": wanted}
    names = await _held_heads_condition(params, org, [i[0] for i in wanted])
    return await query_all_sliced(
        ch or _default_client(),
        _SERVED_HEADS + f"WHERE org = {{org:String}} AND {names} "
        "AND (namespace, agent, user_id, session_id, memory_key) "
        "IN {idents:Array(Tuple(String, String, String, String, String))} "
        "AND tombstoned_at IS NULL AND status IN ('active', 'conflicted')"
        + scope_and(scope, params),
        params,
        "idents",
    )


_QUEUE_KEY = f"(toUnixTimestamp64Micro(queued_at), version, {', '.join(IDENTITY)})"
_POSITION = "Tuple(Int64, UInt64, String, String, String, String, String, String)"


# loom.memory_code_link_queue's TTL: a cursor older than this may have missed writes.
QUEUE_TTL_DAYS = 7


async def queued_memories(
    after: QueuePosition | None,
    limit: int,
    code_namespaces: Sequence[str],
    *,
    lag_s: int,
    ch: _CHClient | None = None,
) -> tuple[list[dict[str, Any]], list[QueuePosition], QueuePosition]:
    """(heads, positions, cutoff) of the writes queued after `after` and `lag_s` before
    now, in queue order, each head with its `pos`. Only heads of memories that may name
    code, except under Postgres, where every head comes back (`_heads`)."""
    ch = ch or _default_client()
    now = await ch.query_one(
        "SELECT toUnixTimestamp64Micro(now64(6) - toIntervalSecond({lag:UInt32})) AS t",
        params={"lag": int(lag_s)},
    )
    cutoff: QueuePosition = (int((now or {})["t"]), 0, "", "", "", "", "", "")
    since = (
        f"AND queued_at >= fromUnixTimestamp64Micro(toInt64({int(after[0])})) "
        f"AND {_QUEUE_KEY} > {{after:{_POSITION}}}"
        if after
        else ""
    )
    entries = await ch.query_all(
        f"""
        SELECT {_QUEUE_KEY} AS pos
        FROM loom.memory_code_link_queue
        WHERE queued_at < fromUnixTimestamp64Micro(toInt64({{cut:Int64}})) {since}
        ORDER BY {_QUEUE_KEY}
        LIMIT {{lim:UInt32}}
        """,
        params={"after": tuple(after) if after else (), "cut": cutoff[0], "lim": int(limit)},
    )
    positions: list[QueuePosition] = [tuple(e["pos"]) for e in entries]
    newest: dict[tuple[str, ...], QueuePosition] = {}
    for p in positions:
        newest[tuple(str(v) for v in p[2:])] = p
    heads = await _heads(ch, list(newest), code_namespaces)
    for h in heads:
        h["pos"] = newest[tuple(str(h[c]) for c in IDENTITY)]
    return heads, positions, cutoff


async def queue_horizon(*, ch: _CHClient | None = None) -> int:
    """The queue time (µs) before which the queue's TTL may have dropped writes."""
    row = await (ch or _default_client()).query_one(
        f"SELECT toUnixTimestamp64Micro(now64(6) - INTERVAL {QUEUE_TTL_DAYS} DAY) AS t"
    )
    return int((row or {})["t"])


async def queue_tail(*, ch: _CHClient | None = None) -> QueuePosition | None:
    """The position of the newest queued write; None when the queue is empty."""
    row = await (ch or _default_client()).query_one(
        f"SELECT {_QUEUE_KEY} AS pos FROM loom.memory_code_link_queue "
        f"ORDER BY {_QUEUE_KEY} DESC LIMIT 1"
    )
    return tuple(row["pos"]) if row else None


async def backfill_page(
    after: tuple[str, ...] | None,
    limit: int,
    code_namespaces: Sequence[str],
    *,
    ch: _CHClient | None = None,
) -> tuple[list[tuple[str, ...]], list[dict[str, Any]]]:
    """A page, in identity order after `after`, of the memories that may name code
    (tagged `repo:`, or written in one of `code_namespaces`) or hold links: the backfill
    of what the queue did not deliver. Returns the page's identities and the head rows
    of those still stored."""
    ch = ch or _default_client()
    params = {"cns": list(code_namespaces), "lim": int(limit), **after_key_params(after or ())}
    # the bound is loom.memory's sort key, so a page starts at the cursor; each leg's own
    # order and limit stop it one page on
    since = f" AND {after_key_sql(IDENTITY, ('String',) * 6)}" if after else ""
    keys = await ch.query_all(
        f"""
        SELECT org, namespace, agent, user_id, session_id, memory_key
        FROM (
            SELECT DISTINCT org, namespace, agent, user_id, session_id, memory_key
            FROM loom.memory
            WHERE tombstoned_at IS NULL
              AND (arrayExists(t -> startsWith(t, 'repo:'), tags)
                   OR namespace IN {{cns:Array(String)}}){since}
            ORDER BY org, namespace, agent, user_id, session_id, memory_key
            LIMIT {{lim:UInt32}}
            UNION DISTINCT
            SELECT DISTINCT org, namespace, agent, user_id, session_id, memory_key
            {_LIVE}{since}
            ORDER BY org, namespace, agent, user_id, session_id, memory_key
            LIMIT {{lim:UInt32}}
        )
        ORDER BY org, namespace, agent, user_id, session_id, memory_key
        LIMIT {{lim:UInt32}}
        """,
        params=params,
    )
    idents = [tuple(str(k[c]) for c in IDENTITY) for k in keys]
    return idents, await _heads(ch, idents)


async def rescan_page(
    ranges: Sequence[tuple[str, str]],
    after: tuple[str, ...] | None,
    limit: int,
    code_namespaces: Sequence[str],
    *,
    ch: _CHClient | None = None,
) -> tuple[list[tuple[str, ...]], list[dict[str, Any]]]:
    """`backfill_page` within `ranges` of loom.memory's sort key, each (org, namespace), or
    (org, '') for a whole org, after `after`; Postgres mode's rescan of repositioned ranges,
    one statement for any number of them. Beside `backfill_page`'s legs it reads the
    identities that hold live PR and issue refs, which lose them once they name no
    repository. Run under `ch.sequential_reads()`: it must see every row published before
    the caller's watermark read."""
    ch = ch or _default_client()
    start = after or (*min(ranges), "", "", "", "")
    params: dict[str, Any] = {
        "orgs": sorted({o for o, ns in ranges if not ns}),
        "pairs": sorted((o, ns) for o, ns in ranges if ns),
        "cns": list(code_namespaces),
        "lim": int(limit),
    }
    params |= after_key_params(start)
    within = (
        "(org IN {orgs:Array(String)} OR (org, namespace) IN {pairs:Array(Tuple(String, String))})"
        f" AND {after_key_sql(IDENTITY, ('String',) * 6)}"
    )
    order = "ORDER BY org, namespace, agent, user_id, session_id, memory_key"
    keys = await ch.query_all(
        f"""
        SELECT org, namespace, agent, user_id, session_id, memory_key
        FROM (
            SELECT DISTINCT org, namespace, agent, user_id, session_id, memory_key
            FROM loom.memory
            WHERE {within} AND tombstoned_at IS NULL
              AND (arrayExists(t -> startsWith(t, 'repo:'), tags)
                   OR namespace IN {{cns:Array(String)}})
            {order} LIMIT {{lim:UInt32}}
            UNION DISTINCT
            SELECT DISTINCT org, namespace, agent, user_id, session_id, memory_key
            {_LIVE} AND {within}
            {order} LIMIT {{lim:UInt32}}
            UNION DISTINCT
            SELECT DISTINCT org, namespace, agent, user_id, session_id, memory_key
            FROM {REFS_TABLE} WHERE {within} AND tombstoned_at IS NULL
            {order} LIMIT {{lim:UInt32}}
        )
        {order} LIMIT {{lim:UInt32}}
        """,
        params=params,
    )
    idents = [tuple(str(k[c]) for c in IDENTITY) for k in keys]
    return idents, await _heads(ch, idents)


async def queue_namespaces(since_us: int, *, ch: _CHClient | None = None) -> list[tuple[str, str]]:
    """The (org, namespace) of every write queued at or after `since_us` (µs), by the
    queue's sort key: the namespaces Postgres mode's first pass rescans for the writes the
    queue's reader had not linked. Run under `ch.sequential_reads()`."""
    rows = await (ch or _default_client()).query_all(
        "SELECT DISTINCT org, namespace FROM loom.memory_code_link_queue "
        "WHERE queued_at >= fromUnixTimestamp64Micro(toInt64({since:Int64}))",
        params={"since": int(since_us)},
    )
    return sorted((str(r["org"]), str(r["namespace"])) for r in rows)


async def queue_view_listed(*, ch: _CHClient | None = None) -> bool:
    """Whether `system.tables` lists the view that queues every loom.memory insert; under
    Postgres it is dropped once the link worker's first pass has run (`link_queue_view`)."""
    row = await (ch or _default_client()).query_one(
        link_queue_view.LISTED_SQL, params={"view": link_queue_view.VIEW}
    )
    return bool(row and int(row["n"]))


_IDENTS = "Array(Tuple(String, String, String, String, String, String))"
# The bytes one memory id adds to a bound list of them (`rendered_width`).
_ID_WIDTH = rendered_width("00000000-0000-0000-0000-000000000000")
# A link at one of the bound (namespace, agent, user_id, session_id, memory_key).
_AT_IDENTITIES = (
    "(namespace, agent, user_id, session_id, memory_key) "
    "IN {ids:Array(Tuple(String, String, String, String, String))}"
)


async def for_identities(
    idents: Sequence[tuple[str, ...]], *, ch: _CHClient | None = None
) -> list[LinkRow]:
    """Live links of these memory identities (`IDENTITY`)."""
    if not idents:
        return []
    rows = await query_all_sliced(
        ch or _default_client(),
        f"SELECT * {_LIVE} AND ({', '.join(IDENTITY)}) IN {{ids:{_IDENTS}}}",
        {"ids": sorted(set(idents))},
        "ids",
    )
    return _links(rows)


async def _heads(
    ch: _CHClient, idents: list[tuple[str, ...]], code_namespaces: Sequence[str] | None = None
) -> list[dict[str, Any]]:
    """The head rows of `idents`; with `code_namespaces`, only of those that may name code:
    tagged `repo:`, written in one of them, linked (an untagged one loses its links) or
    holding PR and issue refs (one of no repository any more loses them). The refs are
    read without FINAL: an extra head costs one extract. Under Postgres the heads are read
    there by key, every one of them: `code_links.may_name_code` filters them with the
    links and refs it reads for linking, and the refs leg drops the refs of a head of no
    repository itself (`event_refs._plan_org`)."""
    if not idents:
        return []
    if pg.enabled():
        keys = cast(list[IdentityKey], idents)
        heads = await pg_memory.heads_by_keys(keys, include_tombstoned=True, durable=True)
        return [_pg_head(h) for h in heads.values()]
    may_name_code = ""
    params: dict[str, Any] = {"ident": idents}
    if code_namespaces is not None:
        identity = ", ".join(IDENTITY)
        may_name_code = (
            " AND (arrayExists(t -> startsWith(t, 'repo:'), tags) "
            "OR namespace IN {cns:Array(String)} "
            f"OR memory_id IN (SELECT memory_id FROM {TABLE} WHERE org IN {{orgs:Array(String)}} "
            f"AND ({identity}) IN {{ident:{_IDENTS}}}) "
            f"OR memory_id IN (SELECT memory_id FROM {REFS_TABLE} "
            "WHERE org IN {orgs:Array(String)} AND tombstoned_at IS NULL "
            f"AND ({identity}) IN {{ident:{_IDENTS}}}))"
        )
        params |= {"cns": list(code_namespaces), "orgs": sorted({i[0] for i in idents})}
    return await query_all_sliced(
        ch,
        _HEADS + f"WHERE ({', '.join(IDENTITY)}) IN {{ident:{_IDENTS}}}" + may_name_code,
        params,
        "ident",
    )


async def memory_heads(
    org: str, memory_ids: Sequence[str], *, ch: _CHClient | None = None
) -> list[dict[str, Any]]:
    """The head rows of these memories, in the shape `queued_memories` returns with the
    trace and removal entries each stores (`_TRACED_HEADS`): every head that holds one, a
    deleted one included, so a move's tombstone is told from a delete's. Under Postgres,
    its heads, read durably: the link worker writes ClickHouse links from them. Under
    ClickHouse the ids go through the `memory_id` skip index without FINAL and FINAL reads
    only the keys they sit at: with a plain `memory_id IN` it reads most of the table
    (`final_reads.keyed_by_index`)."""
    if not memory_ids:
        return []
    if pg.enabled():
        heads = await pg_memory.heads_holding_ids(org, memory_ids)
        return [_pg_head(h, _TRACED_FIELDS) for h in heads]
    held = keyed_by_index(
        "loom.memory", ", ".join(IDENTITY), "org = {org:String} AND memory_id IN {ids:Array(UUID)}"
    )
    return await query_all_sliced(
        ch or _default_client(),
        _TRACED_HEADS + "WHERE 1" + held,
        {"org": org, "ids": sorted(set(memory_ids))},
        "ids",
    )


async def memory_heads_in(ids: Sequence[tuple[str, str, str]]) -> list[dict[str, Any]]:
    """Under Postgres, `memory_heads` for (org, namespace, memory_id) triples of any number
    of orgs, in one durable read: every head of each triple's namespace that holds its
    id."""
    return [_pg_head(h, _TRACED_FIELDS) for h in await pg_memory.heads_holding_ids_in(ids)]


async def revision_page(shares: Sequence[pg_memory.LinkShare]) -> pg_memory.LinkPage:
    """Under Postgres, a page of committed revisions and their heads
    (`pg_memory.link_page`), the heads in `_HEADS`' columns."""
    page = await pg_memory.link_page(shares)
    return replace(page, heads=[_pg_head(h) for h in page.heads])


class StoredAt(NamedTuple):
    """The stored memory row a link or a ref was made from, as the sort keys of the links
    and the refs tell it apart: the name it is stored under, its writer, then its id. A
    person's kept version in the derived shadow and a copy restored into the namespace
    under another agent keep the memory's id, and each holds links and refs of its own.
    Bound as a tuple in that order."""

    namespace: str
    agent: str
    user_id: str
    session_id: str
    memory_key: str
    memory_id: str


def stored_at(row: Mapping[str, Any]) -> StoredAt:
    """Where a link or a ref (its `memory_id`), or a stored row (its `mid`, else its
    `memory_id`), is stored."""
    return StoredAt(
        str(row["namespace"]),
        str(row["agent"]),
        str(row["user_id"]),
        str(row["session_id"]),
        str(row["memory_key"]),
        str(row["mid"] if "mid" in row else row["memory_id"]),
    )


def by_stored[R: Mapping[str, Any]](rows: Iterable[R]) -> dict[StoredAt, list[R]]:
    """`rows` by where they are stored (`stored_at`)."""
    out: dict[StoredAt, list[R]] = defaultdict(list)
    for r in rows:
        out[stored_at(r)].append(r)
    return out


def other_name(at: StoredAt) -> StoredAt:
    """The same writer and id under the other name of its namespace: a target's derived
    shadow, or a shadow's target."""
    return at._replace(namespace=naming.other_key_name(at.namespace))


async def heads_by_identity(
    org: str,
    memories: Sequence[StoredAt],
    *,
    scope: ReadFilters,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """The head rows of these memories that lie inside the read scope `scope`, each named
    by its identity without the org and then its memory_id, as `memory_heads` returns
    them: read by the identity, the table's sort key, under the request's label scope of
    the targets of the names they are stored under (the caller's own rows of a set it
    reads on its own rows alone included, no version an open publication request lets in),
    and kept only while it still holds that memory_id. The request's store figures are
    held back by that scope first (`_held_heads_condition`). Under Postgres they are the
    authority's heads under the same two scopes, opened (`pg_memory.heads_holding_at`) and
    held back the same way."""
    if not memories:
        return []
    if pg.enabled():
        label = await _held_heads_scope(org, [m.namespace for m in memories])
        heads = await pg_memory.heads_holding_at(org, memories, label=label, scope=scope)
        return [_pg_head(h) for h in heads]
    params: dict[str, Any] = {"org": org, "memories": sorted(set(memories))}
    names = await _held_heads_condition(params, org, [m.namespace for m in memories])
    return await query_all_sliced(
        ch or _default_client(),
        _HEADS + f"WHERE org = {{org:String}} AND {names} "
        "AND (namespace, agent, user_id, session_id, memory_key, memory_id) "
        "IN {memories:Array(Tuple(String, String, String, String, String, UUID))}"
        + scope_and(scope, params),
        params,
        "memories",
    )


async def code_change_policies(
    org: str, namespaces: Sequence[str], *, ch: _CHClient | None = None
) -> dict[str, str]:
    """namespace -> its `code_change_policy` as stored ('' = the default)."""
    if not namespaces:
        return {}
    if pg.enabled():
        rows = await pg_registry.select(
            ("namespace", "code_change_policy"),
            "org = $1 AND namespace = ANY($2::text[])",
            org,
            sorted(set(namespaces)),
        )
    else:
        rows = await (ch or _default_client()).query_all(
            """
            SELECT namespace, code_change_policy FROM loom.namespaces FINAL
            WHERE org = {org:String} AND namespace IN {nss:Array(String)}
            """,
            params={"org": org, "nss": sorted(set(namespaces))},
        )
    return {str(r["namespace"]): str(r["code_change_policy"] or "") for r in rows}


def inputs_hash_sql(sha: str, files: str, cns: str, user_id: str) -> str:
    """`code_link_reads.inputs_hash` in SQL, over these expressions."""
    joined = f"arrayConcat([{sha}], arraySort({files}), [{cns}, {user_id}])"
    return f"lower(hex(SHA256(arrayStringConcat({joined}, char(0)))))"


def _as_redacted(row: dict[str, Any]) -> dict[str, Any]:
    """`row` as a redaction leaves it: each field a redaction clears that the row holds at
    the value it leaves there (`sealed_memory.SCRUBBED`), and its `tags` without a
    set-aside note, free text a person wrote (`redaction._NOTE_DROPPED`)."""
    left = {f: v for f, v in sealed_memory.SCRUBBED.items() if f in row}
    if "tags" in row:
        left["tags"] = [t for t in row["tags"] if not t.startswith(SET_ASIDE_NOTE)]
    return row | left


class ListedRowsLeft(RuntimeError):
    """Every row a report listed has left the authority's heads: none is left to count,
    and none of their memories is known to be gone."""


async def _served_as_read(
    org: str, namespace: str, rows: list[dict[str, Any]], *, stored: str, counted: bool = False
) -> list[dict[str, Any]]:
    """Those of `rows`, which a report of `namespace` read in ClickHouse with each memory's
    identity, its `version` and the name it is stored under (column `stored`), that the
    authority still serves as read: under Postgres ClickHouse's copy can trail, so a row is kept
    only while the head of its key is served at that version under the report's label scope
    (`pg_memory.served_versions_at`, one statement for the rows), and a memory deleted since, or
    whose head took a newer version, leaves the list. A redaction keeps its head's version: a
    kept row whose head is redacted reads as the redaction leaves it (`_as_redacted`), whether
    or not ClickHouse has applied it. Under ClickHouse every row is kept as read. With
    `counted`, for a caller that reports a count of the rows, a read whose rows all left
    raises `ListedRowsLeft`: any newer version takes a row off the list, that of a write
    that changes nothing the report reads too, so a count of none would say that no such
    memory is there."""
    if not rows or not pg.enabled():
        return rows
    label = label_scope.without_requested(await label_scope.scope(org, [namespace]))

    def at(row: Mapping[str, Any]) -> tuple[str, str, str, str, str]:
        return (
            str(row[stored]),
            str(row["agent"]),
            str(row["user_id"]),
            str(row["session_id"]),
            str(row["memory_key"]),
        )

    served = await pg_memory.served_versions_at(org, sorted({at(r) for r in rows}), label)
    kept: list[dict[str, Any]] = []
    for row in rows:
        version, redacted = served.get(at(row), (None, False))
        if version == int(row["version"]):
            kept.append(_as_redacted(row) if redacted else row)
    if counted and not kept:
        raise ListedRowsLeft(f"{len(rows)} listed, none served as read")
    return kept


async def stale_of_served(
    org: str,
    namespace: str,
    states: Sequence[str],
    memory_keys: Sequence[str] | None = None,
    *,
    trunk: str,
    tag_namespaces: Sequence[tuple[str, str]],
    readable: Sequence[str],
    limit: int,
    counted: bool = False,
    on_read: Callable[[int], None] | None = None,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """Up to `limit` (at least one) of the namespace's live links in `states` made from
    their served memory as it is now (under `memory_keys` when given), into `readable`
    code, the newest checked of each memory, newest first; `total` counts their memories.
    A stale mark is left out once cleared: `code_change.standing`'s rule in SQL.
    A memory's code namespace is `trunk`, else that of the first (repo tag, namespace) of
    `tag_namespaces` it is tagged. A report of the namespace's rows: the caller's own are
    read (`own`), and no version an open publication request lets in
    (`label_scope.without_requested`). Under Postgres a link is listed only while the
    authority serves its memory at the version read (`_served_as_read`): any newer version
    takes a row off the list, that of a write that changes no link input too, so a memory
    that left can still be stale. `total` rides the rows and stays ClickHouse's count. A
    read whose rows all left answers no link; with `counted`, for a caller that reports a
    count of them, it raises `ListedRowsLeft` instead, so the only count of none is
    ClickHouse's own. `on_read` is told how many links ClickHouse answered, before any
    leaves: with `limit` of them the read was full, however few are listed."""
    keys = "AND memory_key IN {mks:Array(String)}" if memory_keys is not None else ""
    params: dict[str, Any] = {
        "org": org,
        "states": list(states),
        "stale": list(code_change.STALE),
        "mks": list(memory_keys or []),
        "trunk": trunk,
        "repo_tags": [t for t, _ in tag_namespaces],
        "tag_cns": [c for _, c in tag_namespaces],
        "readable": sorted(readable),
        "lim": max(int(limit), 1),
    }
    # The links hold no label column: they are read by the namespace's names, and each
    # is served only with its memory, whose read takes the whole condition after FINAL.
    names, key = await label_scope.terms(
        params, org=org, targets=[namespace], table="loom.memory", requested=False
    )
    narrow = f"org = {{org:String}} AND {key} AND state IN {{states:Array(String)}} {keys}"
    cns_now = (
        "if({trunk:String} != '', {trunk:String}, arrayElement({tag_cns:Array(String)}, "
        "arrayFirstIndex(t -> has(tags, t), {repo_tags:Array(String)})))"
    )
    rows = await (ch or _default_client()).query_all(
        f"""
        SELECT l.memory_key AS memory_key, toString(l.memory_id) AS memory_id,
               m.agent AS agent, m.user_id AS user_id, m.session_id AS session_id,
               m.version AS version, m.namespace AS stored_namespace,
               l.code_namespace AS code_namespace,
               l.path AS path, l.qualified_name AS qualified_name, l.state AS state,
               l.changed_since AS changed_since, l.checked_at AS checked_at,
               uniqExact(l.memory_id) OVER () AS total
        FROM (
            SELECT memory_id, memory_key, namespace, agent, user_id, session_id,
                   code_namespace, path, qualified_name, state,
                   changed_since, checked_at, changed_at, inputs_hash
            {_LIVE} AND {narrow} AND code_namespace IN {{readable:Array(String)}}
        ) AS l
        INNER JOIN (
            SELECT memory_id, memory_key, namespace, agent, user_id, session_id, version,
                   {inputs_hash_sql("toString(content_sha256)", "files", cns_now, "user_id")}
                   AS inputs_now,
                   greatest(ifNull(confirmed_at, toDateTime(0)),
                            if({attested_sql()}, ifNull(verified_at, toDateTime(0)),
                               toDateTime(0))) AS cleared_until
            FROM loom.memory FINAL
            WHERE org = {{org:String}} AND {names}
              AND memory_id IN (SELECT memory_id FROM {TABLE} WHERE {narrow})
              AND tombstoned_at IS NULL AND status IN ('active', 'conflicted')
        ) AS m ON m.memory_id = l.memory_id AND m.memory_key = l.memory_key
            AND m.namespace = l.namespace AND m.agent = l.agent
            AND m.user_id = l.user_id AND m.session_id = l.session_id
        WHERE l.inputs_hash = m.inputs_now
          AND (l.state NOT IN {{stale:Array(String)}}
               OR if(l.changed_at > toDateTime(0), l.changed_at, l.checked_at) > m.cleared_until)
        ORDER BY l.checked_at DESC, l.memory_key, l.path, l.qualified_name, l.code_namespace,
            l.namespace, l.agent, l.user_id, l.session_id, l.memory_id
        LIMIT 1 BY l.memory_id
        LIMIT {{lim:UInt32}}
        """,
        params=params,
    )
    if on_read is not None:
        on_read(len(rows))
    return await _served_as_read(org, namespace, rows, stored="stored_namespace", counted=counted)


async def linkable_of_namespace(
    org: str,
    namespace: str,
    memory_keys: Sequence[str] | None = None,
    *,
    limit: int,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """Up to `limit` of the namespace's served memories the link pass may link (no raw
    tool observation: a key that starts `obs:`), those under `memory_keys` when given,
    the last written first: each one's identity, `mid`, value, tags, files, `sha` and
    version. A report of the namespace's rows: the caller's own are read (`own`), and no
    version an open publication request lets in (`label_scope.without_requested`). Under
    Postgres a memory is listed only while the authority serves it at the version read,
    with the value and the tags a redaction leaves once the authority holds one
    (`_served_as_read`), and a read whose memories all left raises `ListedRowsLeft`: its
    caller counts them."""
    keys = "AND memory_key IN {mks:Array(String)} " if memory_keys is not None else ""
    params: dict[str, Any] = {"org": org, "mks": list(memory_keys or []), "lim": int(limit)}
    names = await label_scope.where(
        params, org=org, targets=[namespace], table="loom.memory", requested=False
    )
    rows = await (ch or _default_client()).query_all(
        "SELECT namespace, agent, user_id, session_id, memory_key, "
        "toString(memory_id) AS mid, value, tags, files, "
        "toString(content_sha256) AS sha, version "
        f"FROM loom.memory FINAL WHERE org = {{org:String}} AND {names} "
        f"{keys}AND tombstoned_at IS NULL AND status IN ('active', 'conflicted') "
        "AND NOT startsWith(memory_key, 'obs:') ORDER BY version DESC LIMIT {lim:UInt32}",
        params=params,
    )
    return await _served_as_read(org, namespace, rows, stored="namespace", counted=True)


async def link_states(
    org: str,
    namespaces: Sequence[str],
    memory_ids: Sequence[str],
    *,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """The live links of these memories of `namespaces`, the names their rows live in (a
    shadow row's links carry the shadow's), each with where its row is stored
    (`stored_at`: its namespace, writer and `mid`), code_namespace, qualified_name, state
    and inputs_hash."""
    if not memory_ids:
        return []
    return await query_all_sliced(
        ch or _default_client(),
        # `mid`, not `memory_id`: an alias of that name would shadow the column below
        "SELECT namespace, agent, user_id, session_id, memory_key, "
        "toString(memory_id) AS mid, code_namespace, qualified_name, "
        f"CAST(state AS String) AS state, inputs_hash {_LIVE}"
        + _by_index(
            "org = {org:String} AND namespace IN {ns:Array(String)}"
            " AND memory_id IN {ids:Array(UUID)}"
        ),
        {"org": org, "ns": sorted(set(namespaces)), "ids": sorted(set(memory_ids))},
        "ids",
    )


async def live_links(
    org: str, idents: Sequence[tuple[str, str, str, str, str]], *, ch: _CHClient | None = None
) -> list[LinkRow]:
    """Live links of the memories served at these (namespace, agent, user_id,
    session_id, memory_key), a slice of the list at a time: the memories' ids are read
    from loom.memory by its sort key, under the request's label scope of the identities'
    targets, then their links through the memory_id index. The read takes the link of
    another namespace's memory stored under the same key only when that memory shares the
    id or links code beside a link it reads, and its rows and bytes grow with such rows:
    a shadow's kept version and a copy restored into another namespace keep the memory
    id, so the index finds their links before the identities narrow them; and the link
    table sorts by repository and path before the namespace, so a granule it reads for a
    link holds the links of every namespace to the code beside it. The ids read can also
    take a neighbouring namespace's or a derived shadow's memory rows in a granule at the
    edge of a target's rows. So the request holds its store figures back by that scope
    and the org first (`_held_heads_condition`), whatever the read finds; in an org that
    holds no labelled row that keeps nothing back. Under Postgres the ids are the
    authority's (`_live_links_pg`)."""
    if not idents:
        return []
    client = ch or _default_client()
    wanted = sorted(set(idents))
    if pg.enabled():
        return _links(await _live_links_pg(client, org, wanted))
    params: dict[str, Any] = {"org": org, "ids": wanted}
    names = await _held_heads_condition(params, org, [i[0] for i in wanted])
    served = (
        f"SELECT memory_id FROM loom.memory FINAL WHERE org = {{org:String}} AND {names} "
        f"AND {_AT_IDENTITIES} AND tombstoned_at IS NULL AND status IN ('active', 'conflicted')"
    )
    # memory_id is in the sort key, so every version of a key the index finds holds it
    held = keys_holding(TABLE, _KEY, f"org = {{org:String}} AND memory_id IN ({served})")
    rows = await query_all_sliced(
        client, f"SELECT * {_LIVE} AND {_AT_IDENTITIES} AND {held}", params, "ids"
    )
    return _links(rows)


async def _live_links_pg(
    ch: _CHClient, org: str, idents: list[tuple[str, str, str, str, str]]
) -> list[dict[str, Any]]:
    """`live_links` under Postgres: the ids of the memories served at `idents` are those of
    the authority's heads under the same scope, held first as the ClickHouse read holds
    it (`_held_heads_scope`, `pg_memory.served_ids_at`), and ClickHouse is asked for the
    links of those ids at the identities, a slice of the identities at a time. A slice
    holds at most one served memory for each identity, so it is cut where either list
    fills its parameter."""
    label = await _held_heads_scope(org, [i[0] for i in idents])
    held = keys_holding(TABLE, _KEY, "org = {org:String} AND memory_id IN {mids:Array(UUID)}")
    rows: list[dict[str, Any]] = []
    for part in chunks_multi(idents, widths=lambda i: (rendered_width(i), _ID_WIDTH)):
        mids = await pg_memory.served_ids_at(org, part, label)
        if mids:
            rows += await ch.query_all(
                f"SELECT * {_LIVE} AND {_AT_IDENTITIES} AND {held}",
                {"org": org, "ids": part, "mids": mids},
            )
    return rows
