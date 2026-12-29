"""The memories whose versions a user erasure rewrites the user's name on beyond the acts a
version dates (`MEMORY_ACTS`): as the writer of a version and as who settled a conflict in a
version's trace (`scopes.RESOLVER`). The steps and the censuses of both stores rewrite and
count those versions by the memories read here, so each store reaches the same ones.

A memory is the user's own when its first version and its current version were each written
by the user or by a token they made (`writes_left.tokens_made`), as `memories_written_left`,
which lists it, counts a memory theirs: the erasure keeps their name as its writer on every
version. Every other memory one of whose versions names the user as its writer is another
principal's: one the user took over, such as a decision another writer recorded or the
extractor mined and the user corrected, or one another principal revised after them. The
current version is the head of the authority: under the Postgres authority ClickHouse lags
a commit whose delivery is owed. The first is the lowest version either store holds:
ClickHouse's history, and under the Postgres authority the journal, which holds a revision
whose delivery is owed. Nothing records whose memory an erasure judged it: one left as the
user's own is another principal's once that principal revises it, and only a rewrite run
after that revision (`loom erasure-re-verify --completed-since`, while the ledger holds the
saga) takes it.

Neither the writer nor the trace dates the act: a version that carries the row forward (a
lock, a delete, a status change) keeps both under its own time. With a time bound a memory
is taken when the earliest version naming the user was written before it.
"""

from __future__ import annotations

from collections.abc import Sequence
from contextlib import AsyncExitStack
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from server.core import pg
from server.core.ch import class_timeout_s, statement_timeout
from server.core.ch_params import one_of
from server.core.datetimes import to_naive_utc
from server.core.pg_registry import c_collated, folded
from server.core.repo_base import _CHClient, _default_client
from server.erasure.store import pg_spellings
from server.erasure.store.predicates import (
    RESOLVED_BY_USER,
    pg_names_user,
    resolver_pattern,
)
from server.erasure.store.writes_left import tokens_made
from server.memory.domain.trust import names_user


def _theirs(actor: str) -> str:
    """The writer `actor` (SQL) is the user (`{spellings}`) or a token they made
    (`{tokens}`, as `tokens_made` reads them)."""
    return f"({names_user(actor)} OR has({{tokens:Array(String)}}, lowerUTF8({actor})))"


_WROTE = names_user("actor")
_BY_FIRST = _theirs("argMin(actor, version)")
_BY_HEAD = _theirs("argMax(actor, version)")
# The memories of org `{org}` one of whose versions names the user, and those `{also}` adds
# by id: their first version, whether it and the newest are theirs, and the earliest
# version naming the user as writer and in a marker. Aliased apart from the columns: a
# ClickHouse alias shadows a column of its name.
_HISTORY = (
    "SELECT toString(namespace) AS ns, toString(memory_id) AS mid, "
    f"min(version) AS first, {_BY_FIRST} AS by_first, {_BY_HEAD} AS by_head, "
    f"countIf({_WROTE}) > 0 AS wrote, minIf(updated_at, {_WROTE}) AS wrote_at, "
    f"countIf({RESOLVED_BY_USER}) > 0 AS resolved, "
    f"minIf(updated_at, {RESOLVED_BY_USER}) AS resolved_at "
    "FROM loom.memory_versions WHERE org = {org:String} AND (memory_id IN "
    "(SELECT memory_id FROM loom.memory_versions WHERE org = {org:String} "
    f"AND ({_WROTE} OR {RESOLVED_BY_USER})){{also}}) GROUP BY namespace, memory_id"
)

# Under the Postgres authority: the heads naming the user (`$2`) as their writer; the
# journal's memories naming them as a writer or in a marker (`$3`), with the earliest such
# revision; the first revision the journal holds of each memory of `$3`, and whether the
# user or a token they made (`$4`) wrote it; and the heads of the memories `$2` a token the
# user made (`$3`) wrote. Each writer is folded under "C", the spellings and tokens bound as
# `pg_spellings` widens them; a marker's pattern brackets each case of a letter beyond
# ASCII (`resolver_pattern`), matched against the trace read under "C".
_PG_WROTE = pg_names_user("actor", "$2")
_PG_RESOLVED = c_collated("payload->'row'->>'source_trace'") + " ~ $3"
_PG_AT = "(payload->'row'->>'updated_at')::timestamp"
_PG_HEAD_WROTE = pg_names_user(pg_spellings.HEAD_WRITER, "$2")
_PG_HEADS = (
    "SELECT namespace, memory_id::text AS memory_id FROM loom.memory_current "
    f"WHERE org = $1 AND {_PG_HEAD_WROTE}"
)
_PG_JOURNAL = (
    "SELECT namespace, memory_id::text AS memory_id, "
    f"min({_PG_AT}) FILTER (WHERE {_PG_WROTE}) AS wrote_at, "
    f"min({_PG_AT}) FILTER (WHERE {_PG_RESOLVED}) AS resolved_at "
    f"FROM loom.memory_journal WHERE org = $1 AND ({_PG_WROTE} OR {_PG_RESOLVED}) "
    "GROUP BY namespace, memory_id"
)
_PG_FIRST = (
    "SELECT DISTINCT ON (namespace, memory_id) namespace, memory_id::text AS memory_id, "
    f"version, ({_PG_WROTE} OR {folded('actor')} = ANY($4::text[])) AS by_first "
    "FROM loom.memory_journal WHERE org = $1 AND memory_id = ANY($3::uuid[]) "
    "ORDER BY namespace, memory_id, version"
)
_PG_TOKEN_HEADS = (
    "SELECT namespace, memory_id::text AS memory_id FROM loom.memory_current "
    "WHERE org = $1 AND memory_id = ANY($2::uuid[]) "
    f"AND {folded(pg_spellings.HEAD_WRITER)} = ANY($3::text[])"
)

type Pair = tuple[str, str]


@dataclass(frozen=True, slots=True)
class Named:
    """The memories, by (namespace, memory id) and sorted, whose versions naming the user
    as their writer (`writes`) or in a marker (`resolves`) a user erasure rewrites, and the
    user's own (`own`), whose writers it keeps and finds the same after the rewrite."""

    writes: list[Pair] = field(default_factory=list)
    resolves: list[Pair] = field(default_factory=list)
    own: list[Pair] = field(default_factory=list)


@dataclass(slots=True)
class _Memory:
    first: int | None = None
    by_first: bool = False
    wrote_at: datetime | None = None
    resolved_at: datetime | None = None

    def held(self, version: int, by_first: bool) -> None:
        """A store's lowest version of the memory, and whether the user or a token they made
        wrote it."""
        if self.first is None or version < self.first:
            self.first, self.by_first = version, by_first

    def named(self, wrote_at: datetime | None, resolved_at: datetime | None) -> None:
        self.wrote_at = _earliest(self.wrote_at, wrote_at)
        self.resolved_at = _earliest(self.resolved_at, resolved_at)


def _earliest(a: datetime | None, b: datetime | None) -> datetime | None:
    return b if a is None else a if b is None else min(a, b)


def _taken(at: datetime | None, before: datetime | None) -> bool:
    return at is not None and (before is None or at < before)


async def named_memories(
    org: str,
    spellings: Sequence[str],
    *,
    before: datetime | None = None,
    ch: _CHClient | None = None,
    conn: Any = None,
    wide: Sequence[str] | None = None,
) -> Named:
    """The memories of org `org` whose versions naming the user (`spellings`, lower-cased)
    as their writer or in a marker a user erasure rewrites (see the module), with `before`
    only those whose earliest such version was written before it. Under the Postgres
    authority its heads, journal and tokens are read on `conn`, or on a session of their
    own, and the writers longer in bytes than in characters too, unless the caller read them
    on `conn` (`wide`, of `pg_spellings.MEMORY_WRITERS` or more)."""
    if not spellings:
        return Named()
    ch = ch or _default_client()
    memories: dict[Pair, _Memory] = {}
    names = [s for s in spellings if not pg.unstorable(s)]
    if not pg.enabled():
        tokens = await tokens_made(org, sorted(set(spellings)), ch=ch)
        heads = await _history(org, spellings, tokens, [], memories, ch)
    elif names and not pg.unstorable(org):
        async with AsyncExitStack() as stack:
            if conn is None:
                conn = await stack.enter_async_context(pg.dedicated(session_class="long"))
            heads = await _pg_named(conn, org, spellings, names, memories, ch, wide)
    else:  # Postgres can store neither the org nor a spelling: ClickHouse's history alone
        heads = await _history(org, spellings, [], [], memories, ch)
    cut = to_naive_utc(before)
    writes, resolves, own = [], [], []
    for pair, m in memories.items():
        if m.by_first and pair in heads:
            own.append(pair)
        elif _taken(m.wrote_at, cut):
            writes.append(pair)
        if _taken(m.resolved_at, cut):
            resolves.append(pair)
    return Named(sorted(writes), sorted(resolves), sorted(own))


async def _pg_named(
    conn: Any,
    org: str,
    spellings: Sequence[str],
    names: list[str],
    memories: dict[Pair, _Memory],
    ch: _CHClient,
    wide: Sequence[str] | None,
) -> set[Pair]:
    """Under the Postgres authority, into `memories`: the memories naming the user in the
    journal (by `names`, the storable spellings) or in ClickHouse's history, with the
    earliest version naming them, and the first version either store holds of each of them
    and of each memory whose head names the user. The memories whose head the user or a
    token they made wrote."""
    tokens = await tokens_made(org, names, conn=conn)
    # Postgres's statements match a writer folded under "C": `pg_spellings`.
    if wide is None:
        wide = await pg_spellings.wide_values(conn, org, pg_spellings.MEMORY_WRITERS)
    by_name, by_token = pg_spellings.widened(names, wide), pg_spellings.widened(tokens, wide)
    heads = {(r["namespace"], r["memory_id"]) for r in await conn.fetch(_PG_HEADS, org, by_name)}
    for r in await conn.fetch(_PG_JOURNAL, org, by_name, resolver_pattern(names)):
        memories.setdefault((r["namespace"], r["memory_id"]), _Memory()).named(
            r["wrote_at"], r["resolved_at"]
        )
    # A head a token of the user's wrote names no spelling: the journal's memories, which
    # such a head can make the user's own, are read by id too.
    ids = sorted({mid for _, mid in heads} | {mid for _, mid in memories})
    for r in await conn.fetch(_PG_FIRST, org, by_name, ids, by_token):
        pair = (r["namespace"], r["memory_id"])
        memories.setdefault(pair, _Memory()).held(int(r["version"]), bool(r["by_first"]))
    await _history(org, spellings, tokens, ids, memories, ch)
    # A memory whose first version is theirs and whose head names no spelling of the user
    # is theirs when a token they made wrote that head.
    unnamed = sorted({p[1] for p, m in memories.items() if m.by_first and p not in heads})
    if tokens and unnamed:
        rows = await conn.fetch(_PG_TOKEN_HEADS, org, unnamed, by_token)
        heads |= {(r["namespace"], r["memory_id"]) for r in rows}
    return heads


async def _history(
    org: str,
    spellings: Sequence[str],
    tokens: list[str],
    also: list[str],
    memories: dict[Pair, _Memory],
    ch: _CHClient,
) -> set[Pair]:
    """Into `memories`, ClickHouse's history of the memories naming the user and of the
    memories `also` names by id, whose revision naming the user may not have reached it.
    The memories whose newest version there the user or a token they made (`tokens`)
    wrote. Read under the DDL class's deadline: no sort key orders the rows by a
    principal."""
    also_sql = ""
    bound: dict[str, list[str]] = {}
    if also:
        term, bound = one_of("memory_id", also, "also", of="UUID")
        also_sql = f" OR {term}"
    params = {
        "org": org,
        "spellings": sorted(set(spellings)),
        "tokens": tokens,
        "resolver": resolver_pattern(spellings),
        **bound,
    }
    with statement_timeout(class_timeout_s("ddl")):
        rows = await ch.query_all(_HISTORY.replace("{also}", also_sql), params=params)
    heads: set[Pair] = set()
    for r in rows:
        pair = (str(r["ns"]), str(r["mid"]))
        m = memories.setdefault(pair, _Memory())
        m.held(int(r["first"]), bool(r["by_first"]))
        m.named(
            to_naive_utc(r["wrote_at"]) if r["wrote"] else None,
            to_naive_utc(r["resolved_at"]) if r["resolved"] else None,
        )
        if r["by_head"]:
            heads.add(pair)
    return heads
