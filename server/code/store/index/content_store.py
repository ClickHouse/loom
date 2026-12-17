"""Where a code namespace's chunk content is read from.

A namespace that holds its own chunk rows (one no store holds, and a pinned member of a
store) reads every statement here as today's text unchanged. An unpinned member of a
repository's store holds none; its chunk content lives once in the store, and its own rows in
loom.code_chunk_members name the store chunks it holds, with its own lines, kind and
indexed commit. A member's chunk statement reads the store's partition, filtered to the
chunk ids its member rows name, and takes lines from its member rows.

The store's name never leaves this module: a caller passes the member's namespace and
gets back a statement fragment and its parameters. Every reader of a store's members is
an org-rule reader (org-readable, unrestricted, no grant admitting anyone else), so a
member is checked on every read: one that no longer qualifies answers `INDEXING` until
it is moved out to content of its own. The check keeps its read of the namespace's grants
for a few seconds (`org_rule_readers.kept_outside_grant`): a grant written in this
process closes the next read, one written elsewhere within the grant watermark's poll.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any

from server.code.domain.index import stores
from server.code.domain.index.repos import store_member_marker
from server.core import ch as ch_core
from server.core.errors import IndexingError

# Statement parameters this module adds; no caller's statement uses these names.
STORE_PARAM = "content_store"
MEMBER_PARAM = "content_member"

# The member's own columns of a chunk row; a store row's are its first writer's.
MEMBER_COLUMNS: tuple[str, ...] = ("start_line", "end_line", "kind", "doc_lines", "indexed_commit")
# What a read of the member rows selects: the commit as text, as a statement that
# selects it returns it (a FixedString column reads back as bytes).
_MEMBER_SELECT = (
    "chunk_id, start_line, end_line, kind, doc_lines, toString(indexed_commit) AS indexed_commit"
)

# A chunk table a statement reads, FINAL or not: the primary table, its prefix twin, a
# model's vector table.
_CHUNK_TABLE = re.compile(r"\b(loom\.code_chunks(?:_[a-z0-9_]+)?)\b( FINAL\b)?")

# A statement that names a member column, or selects every column, reads the member's
# lines; the rest never sees them. `count(*)` selects no column.
_MEMBER_COLUMN = re.compile(r"\b(?:" + "|".join(MEMBER_COLUMNS) + r")\b")
_COUNT_STAR = re.compile(r"\bcount\(\s*\*\s*\)", re.IGNORECASE)

# The most member rows one prefetch reads; a member with more is read by the ids a
# statement returns.
_PREFETCH_ROWS = 20_000  # not a setting: the prefetch's read size; past it the ids are read


# The namespaces whose own build is running in this task: the ingest pass, the bootstrap
# and the heal of an entry read that entry's rows to write its next ones.
_building: ContextVar[frozenset[tuple[str, str]]] = ContextVar(
    "code_content_store_building", default=frozenset()
)


@contextmanager
def own_build(org: str, namespace: str) -> Iterator[None]:
    """Inside the block, `chunk_source` of (org, namespace) does not ask the share rule:
    the entry's own build (its commits, its seed and heal, its walk) reads the rows it is
    writing, and a member that is being moved, or that an outside grant has just reached,
    must still be able to finish them. Only the entry's own namespace is released, in
    the task that builds it: a reader never runs here, and another namespace's content
    (an embedding reuse source) is read as any reader reads it."""
    token = _building.set(_building.get() | {(org, namespace)})
    try:
        yield
    finally:
        _building.reset(token)


def is_building(org: str, namespace: str) -> bool:
    """Whether the current task is the own build of (org, namespace) (`own_build`)."""
    return (org, namespace) in _building.get()


@dataclass(frozen=True)
class ChunkSource:
    """How one namespace's chunk statements read. `store` is '' for a namespace that
    holds its own chunk rows, which reads exactly as before."""

    org: str
    namespace: str
    store: str = ""

    @property
    def shared(self) -> bool:
        return bool(self.store)

    def params(self) -> dict[str, Any]:
        """The parameters `filter_sql` and `table_sql` reference ({} when not shared)."""
        if not self.store:
            return {}
        return {STORE_PARAM: self.store, MEMBER_PARAM: self.namespace}

    def namespace_sql(self, ns_param: str = "ns", alias: str = "") -> str:
        """The namespace predicate of a scan of the chunk table itself, for the
        statements whose shape must stay a bare scan (the vector legs, whose
        codes-first rewrite needs one table): `namespace = {ns}` when not shared;
        the store's partition filtered to the member's chunk ids when shared."""
        col = f"{alias}." if alias else ""
        if not self.store:
            return f"{col}namespace = {{{ns_param}:String}}"
        return (
            f"{col}namespace = {{{STORE_PARAM}:String}} AND {col}chunk_id IN ("
            f"SELECT chunk_id FROM loom.code_chunk_members FINAL "
            f"WHERE org = {{org:String}} AND namespace = {{{MEMBER_PARAM}:String}} "
            f"AND tombstoned_at IS NULL)"
        )

    def table_sql(
        self, table: str = "loom.code_chunks", *, final: bool = True, member_lines: bool = True
    ) -> str:
        """The FROM source of a statement that reads chunk rows by the member's own
        namespace: `<table> FINAL` when not shared; when shared, the store's rows the
        member names, with the member's namespace, so the caller's `namespace =
        {ns:String}` predicate and every column it reads keep their meaning. With
        `member_lines` the rows carry the member's lines, kind and commit, by a join to
        its member rows. Without, the member rows only filter (`chunk_id IN`, no join to
        hash, and the store's text index plan stays whole) and the lines are the store
        first writer's: for a statement that reads none of them, or whose caller takes
        them from `with_member_lines`. With `final` False the store's rows are read
        without FINAL, for a statement that picks each key's newest version itself
        (code.grep's scans)."""
        if not self.store:
            return f"{table} FINAL" if final else table
        if not member_lines:
            return (
                f"(SELECT c.* REPLACE ({{{MEMBER_PARAM}:String}} AS namespace) "
                f"FROM {table} AS c{' FINAL' if final else ''} "
                f"WHERE c.org = {{org:String}} AND {self.namespace_sql(alias='c')})"
            )
        replaced = ", ".join(f"m.{c} AS {c}" for c in MEMBER_COLUMNS)
        return (
            f"(SELECT c.* REPLACE ({{{MEMBER_PARAM}:String}} AS namespace, {replaced}) "
            f"FROM {table} AS c{' FINAL' if final else ''} "
            f"INNER JOIN (SELECT chunk_id, {', '.join(MEMBER_COLUMNS)} "
            f"FROM loom.code_chunk_members FINAL "
            f"WHERE org = {{org:String}} AND namespace = {{{MEMBER_PARAM}:String}} "
            f"AND tombstoned_at IS NULL) AS m ON c.chunk_id = m.chunk_id "
            f"WHERE c.org = {{org:String}} AND c.namespace = {{{STORE_PARAM}:String}})"
        )

    def bind(
        self, sql: str, params: dict[str, Any], *, member_lines: bool | None = None
    ) -> tuple[str, dict[str, Any]]:
        """`sql` and `params` as this namespace reads them: unchanged when not shared;
        when shared, each chunk table read `FINAL` (`loom.code_chunks`, its prefix twin,
        a model's vector table) becomes the member's view of the store over that table
        (`table_sql`), and the view's parameters are added. The statement keeps its own
        namespace predicate, by `{ns:String}` or by key tuple: the view answers the
        member's namespace.

        `member_lines` None: the view carries the member's lines only for a statement
        that reads them (`reads_member_lines`); one that does not reads the semi-join
        view. True: always. False: never; for a caller that takes the lines from
        `with_member_lines` and keeps `chunk_id` in its rows."""
        if not self.store:
            return sql, params
        lines = reads_member_lines(sql) if member_lines is None else member_lines
        bound = _CHUNK_TABLE.sub(
            lambda m: self.table_sql(m.group(1), final=bool(m.group(2)), member_lines=lines), sql
        )
        return bound, {**params, "org": self.org, **self.params()}

    def stats_namespace(self) -> str:
        """The namespace whose corpus statistics score this namespace's lexical leg:
        the store's for a member (a member has no statistics rows of its own)."""
        return self.store or self.namespace


def reads_member_lines(sql: str) -> bool:
    """Whether `sql` reads a column the member's own rows replace (`MEMBER_COLUMNS`), or
    selects every column. Conservative: a name that only looks like one counts."""
    bare = _COUNT_STAR.sub("", sql)
    return "*" in bare or _MEMBER_COLUMN.search(sql) is not None


_Lines = dict[str, dict[str, Any]]
# The member-line reads in flight, one per member: the legs of a request that start
# together share it.
_lines_reading: dict[tuple[str, str], asyncio.Future[_Lines]] = {}


def prefetch_member_lines(ch: Any, src: ChunkSource) -> asyncio.Future[_Lines] | None:
    """Start reading the member's lines, kind and commit for every chunk it names, to
    run beside the caller's main read (`with_member_lines` takes the result, so the
    overlay costs no round trip after it). None when not shared. A member that names
    more than `_PREFETCH_ROWS` chunks reads none here: its lines are read by the ids
    the main read returns. The read is shared by every caller that asks while it runs, so
    it runs in a context of its own: the first caller's request is not the
    one every other leg reads under, and a read nobody's request owns still keeps the
    protections of one: the read-only reader, the caller-shaped ceilings and the org's quota
    bucket (`ch.shared_read_context`). A read that overruns a ceiling fails, and the
    point read of `with_member_lines` answers instead."""
    if not src.store:
        return None
    key = (src.org, src.namespace)
    reading = _lines_reading.get(key)
    if reading is not None:
        return reading

    async def load() -> _Lines:
        own = await ch.query_all(
            f"""
            SELECT {_MEMBER_SELECT}
            FROM loom.code_chunk_members FINAL
            WHERE org = {{org:String}} AND namespace = {{{MEMBER_PARAM}:String}}
              AND tombstoned_at IS NULL
            LIMIT {_PREFETCH_ROWS + 1}
            """,
            {"org": src.org, MEMBER_PARAM: src.namespace},
        )
        return {} if len(own) > _PREFETCH_ROWS else {str(m["chunk_id"]): m for m in own}

    task: asyncio.Future[_Lines] = asyncio.get_running_loop().create_task(
        load(), context=ch_core.shared_read_context(src.org, "code.prefetch_member_lines")
    )
    _lines_reading[key] = task
    task.add_done_callback(lambda t: _lines_read(key, t))
    return task


def _lines_read(key: tuple[str, str], task: asyncio.Future[_Lines]) -> None:
    if _lines_reading.get(key) is task:
        del _lines_reading[key]
    if not task.cancelled():
        task.exception()  # read here: a failure nobody awaited is not "never retrieved"


async def with_member_lines(
    ch: Any,
    src: ChunkSource,
    rows: list[dict[str, Any]],
    prefetch: asyncio.Future[_Lines] | None = None,
) -> list[dict[str, Any]]:
    """`rows` read by `namespace_sql` or a `member_lines=False` view (store rows, the
    first writer's lines) with the member's own lines, kind and commit. They come from
    `prefetch` (`prefetch_member_lines`, started beside the read that returned `rows`),
    and by one point read of the member's rows for the chunks it did not hold: a prefetch
    that failed or overflowed holds none, one that began before a member row was written
    lacks that row. A hit whose member row is gone is dropped, never returned with the
    store's lines. Unchanged when not shared."""
    if not src.store or not rows:
        return rows
    lines: _Lines = {}
    if prefetch is not None:
        try:
            lines = await asyncio.shield(prefetch)
        except Exception:  # noqa: BLE001 — the point read below answers instead
            lines = {}
    absent = sorted({str(r["chunk_id"]) for r in rows} - lines.keys())
    if absent:
        own = await ch.query_all(
            f"""
            SELECT {_MEMBER_SELECT}
            FROM loom.code_chunk_members FINAL
            WHERE org = {{org:String}} AND namespace = {{{MEMBER_PARAM}:String}}
              AND chunk_id IN {{ids:Array(UUID)}} AND tombstoned_at IS NULL
            """,
            {"org": src.org, MEMBER_PARAM: src.namespace, "ids": absent},
        )
        lines = {**lines, **{str(m["chunk_id"]): m for m in own}}
    out: list[dict[str, Any]] = []
    for r in rows:
        m = lines.get(str(r["chunk_id"]))
        if m is None:
            continue
        out.append({**r, **{c: m[c] for c in MEMBER_COLUMNS if c in r}})
    return out


async def chunk_source(org: str, namespace: str) -> ChunkSource:
    """The source of `namespace`'s chunk reads, by the store registry alone: a member of a
    store that is not pinned reads through the store, any other namespace (none a store
    holds, a pinned member, a member with content of its own) reads its own rows. The
    `store_member` column of the namespace's repos row is a marker for a build that reads
    no store and is never what a read decides by: a copy of it written beside a toggle
    cannot turn a member into one that reads its own empty partition. RegistryUnread until
    the store registry is read. An unpinned member raises IndexingError when it is no
    longer eligible to share its store, unless this task is the namespace's own build
    (`own_build`). A namespace whose marker says it is a member that this process cannot
    name (the marker reached it before the membership did) raises IndexingError too, never
    a plain source over rows the member does not hold."""
    store = stores.store_of(org, namespace)
    if not store:
        if store_member_marker(org, namespace) and stores.member(org, namespace) is None:
            raise IndexingError(
                f"{namespace} shares its chunks with other branches of its repository through "
                "a code store this process cannot name yet; retry shortly",
                retry_after_s=60,
            )
        return ChunkSource(org=org, namespace=namespace)
    if not is_building(org, namespace) and not await member_eligible(org, namespace):
        raise IndexingError(
            "this branch may not read through its repository's store now: it is not "
            "org-readable, or a grant outside the org rule reaches it. It reads again "
            "once it holds content of its own (the sweep moves it out); retry shortly"
        )
    return ChunkSource(org=org, namespace=namespace, store=store)


async def member_eligible(org: str, namespace: str) -> bool:
    """A member shares its store only while every reader of it is an org-rule reader:
    the namespace is org-readable and unrestricted, and no grant on it admits a
    subject the org rule does not. The identity domain answers it
    (`server.identity.app.org_rule_readers`), through the seam `server.wiring` fills.
    Unwired, or anything unknown, answers False (fail closed)."""
    if _eligibility is None:
        return False
    try:
        return await _eligibility(org, namespace)
    except Exception:  # noqa: BLE001 — an unread condition never shares content
        return False


# Whether every reader of a namespace is an org-rule reader; `server.wiring` installs it.
_eligibility: Callable[[str, str], Awaitable[bool]] | None = None


def use_eligibility(
    check: Callable[[str, str], Awaitable[bool]] | None,
) -> Callable[[str, str], Awaitable[bool]] | None:
    """Install `check` and return the one it replaced (None: unwired), so a caller that
    borrows the seam for one test puts back the session wiring it found instead of
    leaving the process answering fail-closed."""
    global _eligibility
    previous = _eligibility
    _eligibility = check
    return previous
