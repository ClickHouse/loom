"""Where a branch's chunk rows are read from and written to.

A branch with rows of its own (`loom.code_repos.content_store` empty: every branch added
before, a pinned one, a restricted one) reads and writes `loom.code_chunks` as always:
`ChunkSource.bind` returns the statement it was given. Its repository holds it in the store
too once it has a shared branch (`store_fill`), under member rows no read of it uses.

A shared branch holds no chunk rows. Its chunk content lives once in its repository's store,
a namespace of `loom.code_chunks` (`crs-<24 hex>`), and `loom.code_chunk_members` names the
store chunks it holds with its own lines, kind, doc rows and indexed commit. A read of its
chunks (`bind`) is a read of the store limited to its member rows, and answers in the
branch's namespace; a write (`write_chunk_rows`) puts the content in the store and the
branch's lines in its member rows. A write of a shared branch takes its route from the copy
claim the writer holds on the branch (`routed`, entered by `grants`), never from the registry
snapshot, and is refused without one (`NotGranted`).
"""

from __future__ import annotations

import contextlib
import functools
import re
from collections.abc import Collection, Iterator, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from server.code.domain.index import content_stores, repos
from server.code.store.index.rows import build_row
from server.core.ch import mutate_org
from server.core.ch_names import split_table
from server.core.listed_names import quoted_name
from server.core.naming import store_name_sql

# Statement parameters this module adds; no caller's statement uses these names.
STORE_PARAM = "content_store"
MEMBER_PARAM = "content_member"

# The columns of a chunk row that belong to the branch and not to the content.
MEMBER_COLUMNS: tuple[str, ...] = (
    "start_line",
    "end_line",
    "kind",
    "doc_lines",
    "symbol_ids",
    "indexed_commit",
)


@functools.lru_cache(maxsize=8)
def _chunk_table(tables: tuple[str, ...]) -> re.Pattern[str]:
    return re.compile(r"\b(" + "|".join(re.escape(t) for t in tables) + r")\b( FINAL\b)?")


def _chunk_tables() -> tuple[str, ...]:
    """The tables a statement reads chunk rows from: `loom.code_chunks` and the table each
    configured model label maps to (`LOOM_CODE_VECTOR_TABLES`), longest name first."""
    from server.core.vectors.code_tables import DEFAULT_TABLE, mapping

    names = {DEFAULT_TABLE, *(t for t, _ in mapping().values())}
    return tuple(sorted(names, key=lambda t: (-len(t), t)))


# What a branch's own row of a chunk says besides the content: its lines, and whether it
# still holds the chunk, since when, as of which write.
_RETIRED_COLUMNS = ("tombstoned_at", "created_at", "version")
_ROW_COLUMNS = (*MEMBER_COLUMNS, *_RETIRED_COLUMNS)

# A member row names a chunk whatever model the store's rows of it are embedded with: a chunk
# id is made from the text, not the model, so the rows of every label (a second model's, a
# prefix twin's, the ones a re-embed writes) serve every branch that names it. Its
# `embedding_model` is always this.
NO_MODEL = ""


_MEMBERS = (
    "FROM loom.code_chunk_members FINAL WHERE org = {org:String} "
    f"AND namespace = {{{MEMBER_PARAM}:String}}"
)
_LIVE_MEMBERS = f"{_MEMBERS} AND tombstoned_at IS NULL"


@dataclass(frozen=True)
class ChunkSource:
    """How one namespace's chunk statements read. `store` is '' for a namespace with
    rows of its own."""

    org: str
    namespace: str
    store: str = ""

    @property
    def shared(self) -> bool:
        return bool(self.store)

    def params(self) -> dict[str, Any]:
        """The parameters `namespace_sql` and `table_sql` reference ({} when not shared)."""
        if not self.store:
            return {}
        return {"org": self.org, STORE_PARAM: self.store, MEMBER_PARAM: self.namespace}

    def namespace_sql(self, ns_param: str = "ns") -> str:
        """The namespace predicate of a scan of the chunk table itself, for the statements
        whose shape must stay a bare scan (the vector legs, whose codes-first rewrite needs
        one table): `namespace = {ns}` when not shared; the store's partition limited to the
        member's chunks when shared. The rows it returns carry the store's lines
        (`with_member_lines`), of every model: the statement names the one it reads."""
        if not self.store:
            return f"namespace = {{{ns_param}:String}}"
        return (
            f"namespace = {{{STORE_PARAM}:String}} AND chunk_id IN ("
            f"SELECT chunk_id {_LIVE_MEMBERS})"
        )

    def table_sql(self, table: str = "loom.code_chunks", *, final: bool = True) -> str:
        """The FROM source of a statement that reads chunk rows by the member's namespace:
        `<table> FINAL` when not shared; when shared, the store's rows the member names,
        answering in the member's namespace with the member's own row of each chunk (its
        lines, kind, doc rows, commit, tombstone and version), so the statement's
        `namespace = {ns:String}` and every column it reads keep their meaning."""
        if not self.store:
            return f"{table} FINAL" if final else table
        replaced = ", ".join(f"m.{c} AS {c}" for c in _ROW_COLUMNS)
        return (
            f"(SELECT c.* REPLACE ({{{MEMBER_PARAM}:String}} AS namespace, {replaced}) "
            f"FROM {table} AS c{' FINAL' if final else ''} "
            f"INNER JOIN (SELECT chunk_id, {', '.join(_ROW_COLUMNS)} "
            f"{_MEMBERS} ORDER BY version DESC LIMIT 1 BY chunk_id) AS m "
            f"ON c.chunk_id = m.chunk_id "
            f"WHERE c.org = {{org:String}} AND c.namespace = {{{STORE_PARAM}:String}})"
        )

    def bind(self, sql: str, params: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        """`sql` and `params` as this namespace reads them: unchanged when not shared; when
        shared, each chunk table the statement reads becomes the member's view of the
        store (`table_sql`) and the view's parameters are added."""
        if not self.store:
            return sql, params
        bound = _chunk_table(_chunk_tables()).sub(
            lambda m: self.table_sql(m.group(1), final=bool(m.group(2))), sql
        )
        return bound, {**params, **self.params()}


# The route of each branch whose copy claim this process holds, read under that claim
# (`grants.granted`): the store its rows are read from and written to, "" for rows of its own.
# A write of a shared branch takes its route from here, never from the registry snapshot,
# which an operation that started on it may have outlived.
_granted_routes: dict[tuple[str, str], str] = {}


class NotGranted(Exception):
    """A write of a branch's chunk rows with no claim to route it: the branch shares its
    repository's store, or its route is not decided."""


@contextlib.contextmanager
def routed(org: str, namespace: str, store: str) -> Iterator[None]:
    """For the block, `namespace` reads and writes its chunk rows by `store` ("" for rows of
    its own): the route its claim read, held until the claim is given up."""
    key = (org, namespace)
    before = _granted_routes.get(key)
    _granted_routes[key] = store
    try:
        yield
    finally:
        if before is None:
            _granted_routes.pop(key, None)
        else:
            _granted_routes[key] = before


def granted_route(org: str, namespace: str) -> str | None:
    """The route the claim this process holds on `namespace` read; None without one."""
    return _granted_routes.get((org, namespace))


def chunk_ids(
    org: str,
    namespace: str,
    chunks: Sequence[Any],
    signatures: Mapping[tuple[str, str], str],
    prefixes: Mapping[int, str],
) -> list[str]:
    """The id of each of `chunks` as `namespace` writes it (`content_stores.chunk_id_in`): for a
    shared branch made from the store's name, the chunk's signature (`signatures`, the file's
    functions) and its structural prefix (`prefixes`, by position), so that two branches give a
    chunk one id when they embed it from the same text; from the branch's own name otherwise
    (the claim's route, else the registry snapshot; no I/O)."""
    store = chunk_source(org, namespace).store
    if not store:
        return [c.chunk_id(namespace) for c in chunks]
    return [
        content_stores.chunk_id_in(
            store,
            c.path,
            c.scope,
            c.content_hash,
            c.ordinal,
            content_stores.chunk_signature(signatures, c.scope, c.symbol_ids),
            prefixes.get(i, ""),
        )
        for i, c in enumerate(chunks)
    ]


async def store_tables(ch: Any, *, with_text: bool = False) -> list[str]:
    """Every table Loom names that holds, or held, chunk rows: the `code_` tables of Loom's
    database that have an org, a namespace, a chunk id and a model, a prefix twin's among them,
    and the tables the vector mapping names. A mapping that was removed leaves its table here.
    No table is taken by its columns alone: one whose name is no `code_` one and that the
    mapping does not name is not Loom's, nor is one whose engine keeps no newest row (a plain
    copy an operator made), since every chunk table is read `FINAL`. `with_text`: only those
    that hold a chunk's text, which a prefix twin's own table does not; one a twin shares with a
    model whose mapping was removed does."""
    from server.core.vectors.code_tables import DEFAULT_TABLE, mapping

    columns = ["org", "namespace", "chunk_id", "embedding_model", *(["content"] * with_text)]
    rows = await ch.query_all(
        "SELECT table FROM system.columns WHERE database = currentDatabase()"
        " AND table LIKE 'code\\_%' AND table != 'code_chunk_members'"
        " AND name IN {columns:Array(String)}"
        " AND table IN (SELECT name FROM system.tables WHERE database = currentDatabase()"
        " AND engine LIKE '%ReplacingMergeTree')"
        " GROUP BY table HAVING count() = length({columns:Array(String)})",
        {"columns": columns},
    )
    twins = set(twin_labels()) if with_text else set()
    named = {table for label, (table, _dim) in mapping().items() if label not in twins}
    every = [*named, DEFAULT_TABLE, *(f"loom.{r['table']}" for r in rows)]
    # One name for each table: a mapping may spell it under the configured database's name.
    return sorted({split_table(t): t for t in every}.values())


async def holds_own_rows(ch: Any, org: str, ns: str) -> bool:
    """Whether `ns` holds a chunk row of its own, live or not, in any table that holds or held
    chunk rows (`store_tables`): an index with rows of its own, which is read from them, and
    not a branch that is shared or new. A model's rows count while its mapping is removed, so
    the answer is the same when the mapping is back."""
    for table in await store_tables(ch):
        row = await ch.query_one(
            f"SELECT 1 AS found FROM {table} WHERE org = {{org:String}}"
            " AND namespace = {ns:String} LIMIT 1",
            {"org": org, "ns": ns},
        )
        if row:
            return True
    return False


async def holds_member_rows(ch: Any, org: str, ns: str) -> bool:
    """Whether `ns` holds a member row, live or not: a branch its repository's store holds."""
    row = await ch.query_one(
        "SELECT 1 AS found FROM loom.code_chunk_members WHERE org = {org:String}"
        " AND namespace = {ns:String} LIMIT 1",
        {"org": org, "ns": ns},
    )
    return bool(row)


async def member_stores(ch: Any, org: str, ns: str) -> list[str]:
    """The stores that hold the chunks `ns`'s live member rows name: one, since a chunk's id is
    made from its store's name (`content_stores.chunk_id_in`), unless its rows were written
    under two; none while the store holds none of them."""
    found: set[str] = set()
    for table in await store_tables(ch):
        rows = await ch.query_all(
            f"SELECT DISTINCT namespace FROM {table}"
            f" WHERE org = {{org:String}} AND {store_name_sql()} AND chunk_id IN"
            " (SELECT chunk_id FROM loom.code_chunk_members FINAL WHERE org = {org:String}"
            " AND namespace = {ns:String} AND tombstoned_at IS NULL)",
            {"org": org, "ns": ns},
        )
        found |= {str(r["namespace"]) for r in rows}
    return sorted(found)


def twin_labels() -> list[str]:
    """The configured prefix twins' labels: their rows are the served rows' projection, filled
    again from the copy, not copied."""
    from server.core.vectors.code_tables import mapping
    from server.core.vectors.prefix import parse_prefix_label

    return [label for label in mapping() if parse_prefix_label(label) is not None]


async def own_chunk_rows(repo: Any, org: str, ns: str, table: str, store: str) -> int:
    """Write the rows of `ns`'s view of `store` in `table` as rows of its own, versions
    included (the member's, so that a head the branch finished stays finished); the rows
    copied. A stub keeps the marker of the store row as ranked (`ranked_version`)."""
    src = ChunkSource(org, ns, store)
    sql = (  # `table_sql`, since `bind` knows the mapped tables alone
        f"SELECT * FROM {src.table_sql(table)} WHERE org = {{org:String}}"
        " AND namespace = {ns:String}"
        " AND embedding_model NOT IN {twins:Array(String)} AND tombstoned_at IS NULL"
    )
    params = {"org": org, "ns": ns, "twins": twin_labels(), **src.params()}
    from server.code.store.index.base import _fenced

    row = await repo._ch.query_one(f"SELECT count() AS n FROM ({sql})", params)
    if not (n := int(row["n"]) if row else 0):
        return 0
    with _fenced():
        await repo._ch.execute(f"INSERT INTO {table} SELECT * FROM ({sql})", params)
    return n


async def own_tombstones(repo: Any, org: str, ns: str) -> int:
    """Write the retirements `ns`'s member rows hold of a repair that did not finish as chunk
    tombstones of its own, so that the branch reads as unfinished after it is given rows of
    its own too (`rows_after_head`, `has_retired_file_chunks`): those written after its head
    that no receipt of a finished repair settles, and those of a path with no live chunk left.
    They are read as the member rows stand, not
    through the store's content, which the freeing deletes while the retirement stays, and
    keep the member row's `NO_MODEL`: they are read under whatever model is served. The
    tombstones written."""
    members = await repo._ch.query_all(
        "SELECT * REPLACE (toString(indexed_commit) AS indexed_commit)"
        " FROM loom.code_chunk_members FINAL WHERE org = {org:String}"
        " AND namespace = {ns:String} AND tombstoned_at IS NOT NULL"
        " AND ((version > (SELECT max(version) FROM loom.code_index_state"
        " WHERE org = {org:String} AND namespace = {ns:String} AND state_key = 'git_head')"
        " AND (path, toString(chunk_id), version) NOT IN"
        " (SELECT path, row_id, version FROM loom.code_repair_done"
        " WHERE org = {org:String} AND namespace = {ns:String} AND source = 'code_chunks'"
        " AND head = (SELECT argMax(state_value, version) FROM loom.code_index_state"
        " WHERE org = {org:String} AND namespace = {ns:String} AND state_key = 'git_head')))"
        " OR path NOT IN (SELECT path FROM loom.code_chunk_members FINAL"
        " WHERE org = {org:String} AND namespace = {ns:String} AND tombstoned_at IS NULL))",
        {"org": org, "ns": ns},
    )
    keep = ("org", "namespace", "path", *MEMBER_COLUMNS, *_RETIRED_COLUMNS)
    rows = [
        build_row(
            "code_chunks",
            chunk_id=str(m["chunk_id"]),
            embedding_model=NO_MODEL,
            **{c: m[c] for c in keep},
        )
        for m in members
    ]
    await repo.insert_rows("code_chunks", rows)
    return len(rows)


async def drop_chunk_rows(repo: Any, org: str, ns: str, table: str) -> None:
    """Delete the rows of `ns` in `table`: no attempt is sent once a claim is lost."""
    from server.code.store.index.base import _fenced

    with _fenced():
        await mutate_org(
            [org],
            f"DELETE FROM {table} WHERE org = {{org:String}} AND namespace = {{ns:String}}",
            {"org": org, "ns": ns},
            client=repo._ch,
        )


def chunk_source(org: str, namespace: str) -> ChunkSource:
    """The source of `namespace`'s chunk reads and writes: the route of the claim this
    process holds on it, else the registry snapshot's (no I/O)."""
    store = granted_route(org, namespace)
    return ChunkSource(
        org, namespace, repos.content_store_of(org, namespace) if store is None else store
    )


async def with_member_lines(
    ch: Any, src: ChunkSource, rows: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """`rows`, read by `namespace_sql` or from the store (its rows' own lines),
    with the member's lines, kind, doc rows and commit, by one read of its member rows for
    the chunks the rows name. A row the member no longer names is dropped. Unchanged when
    not shared."""
    if not src.store or not rows:
        return rows
    own = await ch.query_all(
        f"SELECT chunk_id, {', '.join(MEMBER_COLUMNS)} {_LIVE_MEMBERS} "
        "AND chunk_id IN {ids:Array(UUID)} "
        "ORDER BY version DESC LIMIT 1 BY chunk_id",
        {
            "org": src.org,
            MEMBER_PARAM: src.namespace,
            "ids": sorted({str(r["chunk_id"]) for r in rows}),
        },
    )
    lines = {str(m["chunk_id"]): m for m in own}
    return [
        {**r, **{c: lines[str(r["chunk_id"])][c] for c in MEMBER_COLUMNS if c in r}}
        for r in rows
        if str(r["chunk_id"]) in lines
    ]


def _member_row(row: dict[str, Any]) -> dict[str, Any]:
    return build_row(
        "code_chunk_members",
        org=row["org"],
        namespace=row["namespace"],
        embedding_model=NO_MODEL,
        path=row["path"],
        chunk_id=row["chunk_id"],
        kind=row["kind"],
        start_line=row["start_line"],
        end_line=row["end_line"],
        doc_lines=list(row["doc_lines"]),
        symbol_ids=list(row["symbol_ids"]),
        indexed_commit=row["indexed_commit"],
        tombstoned_at=row["tombstoned_at"],
        created_at=row["created_at"],
        version=row["version"],
    )


async def write_chunk_rows(
    repo: Any,
    org: str,
    ns: str,
    *,
    new: Sequence[dict[str, Any]] = (),
    moved: Sequence[dict[str, Any]] = (),
    gone: Sequence[dict[str, Any]] = (),
) -> None:
    """Write the chunk rows of one file's reconcile for `ns`: the chunks it gains (`new`), the
    chunks whose lines moved (`moved`) and the chunks it no longer holds (`gone`, tombstones).

    A branch with rows of its own writes them all as `insert_rows("code_chunks", ...)` always
    has. A shared branch writes its member rows for all three, and the store rows of `new`
    alone: the content of a moved chunk is the store's already, and a gone chunk's is left
    for the freeing (`store_sweep`), since another branch may name it.

    The member rows go in before the store rows, and the store row of a new chunk is always
    written, also when the store has it. The freeing (`store_sweep`) deletes the store rows no
    member row names; it reads no clock of a writer. A DELETE changes only the parts that
    exist when it is submitted and reads the members as it runs: a store row it can take was
    inserted before it, so its member row was too; a row a writer inserts after it is not its
    to take. A new chunk's store row is written as it is: a row without a vector never wins over
    one with a vector of the same chunk (`ranked_version`), so no read of the store before the
    write is needed, and none could be protected from a write another branch has buffered."""
    src = _write_source(org, ns)
    if not src.shared:
        await repo.insert_rows("code_chunks", [*new, *moved, *gone])
        return
    members = [_member_row(r) for r in (*new, *moved, *gone)]
    if members:
        await repo.insert_rows("code_chunk_members", members)
    await repo.insert_rows("code_chunks", [{**r, "namespace": src.store} for r in new])


async def write_model_rows(repo: Any, org: str, ns: str, rows: Sequence[dict[str, Any]]) -> None:
    """Write `rows`, the chunks `ns` holds already under another model (a re-embed), without
    changing what it holds: a branch with rows of its own writes them as rows of its own, as
    upstream's re-embed does; a shared branch writes the store rows alone, since its member
    rows name each chunk under every model, and they keep their lines and versions."""
    src = _write_source(org, ns)
    if src.shared:
        rows = [{**r, "namespace": src.store} for r in rows]
    await repo.insert_rows("code_chunks", list(rows))


def _write_source(org: str, ns: str) -> ChunkSource:
    """Where a write of `ns`'s chunk rows goes; `NotGranted` without a claim to route it."""
    src = chunk_source(org, ns)
    if granted_route(org, ns) is None and (src.shared or repos.route_undecided(org, ns)):
        raise NotGranted(f"{quoted_name(ns)}: no claim routes its chunk rows")
    return src


# The bits of a store row's version that rank its rows of one chunk. A clock version is far below
# them (nanoseconds since 1970 are under 2**62): a row with a vector is newer than any row
# without one, and a stub a branch wants embedded is newer than one written with the
# "unembedded by design" marker of a branch that excludes the path, so `FINAL` keeps it.
VECTORED = 1 << 63
WANTED = 1 << 62
CLOCK = WANTED - 1


def ranked_version(row: dict[str, Any]) -> int:
    """The version a row of a store is written under: its clock version, with `VECTORED` set
    when the row holds a vector or is a tombstone, and `WANTED` when it is a stub without the
    marker (`unembedded_by_design`). A chunk id is a content id, so a row of it with a vector
    is never worse than one without, and a stub one branch wants embedded is never replaced by
    the marked stub of a branch that excludes its path: whatever the order of the inserts or
    of the buffering that holds them back, the store holds what some branch wants embedded,
    and the newest of the rows of one rank wins among them."""
    from server.code.domain.extract.lang_reference import unembedded_by_design

    clock = int(row["version"]) & CLOCK
    if int(row.get("embedding_dim") or 0) > 0 or row.get("tombstoned_at") is not None:
        return clock | VECTORED
    return clock if unembedded_by_design(row.get("embed_last_error")) else clock | WANTED


def row_key(row: dict[str, Any]) -> str:
    """The chunk id a member row of a branch names a store row by, whatever its model."""
    return str(row["chunk_id"])


async def naming_branches(
    repo: Any, org: str, rows: Sequence[dict[str, Any]], branches: Collection[str]
) -> dict[str, set[str]]:
    """For each chunk of the store `rows` that a live member row of one of `branches` names
    (`row_key`), the branches that name it: a chunk no branch of `branches` names is no key."""
    from server.core.repo_base import query_all_sliced

    ids = sorted({row_key(r) for r in rows})
    if not ids or not branches:
        return {}
    found = await query_all_sliced(
        repo._ch,
        "SELECT chunk_id, namespace FROM loom.code_chunk_members FINAL "
        "WHERE org = {org:String} AND tombstoned_at IS NULL "
        "AND namespace IN {branches:Array(String)} AND chunk_id IN {ids:Array(UUID)}",
        {"org": org, "branches": sorted(branches), "ids": ids},
        "ids",
    )
    named: dict[str, set[str]] = {}
    for f in found:
        named.setdefault(str(f["chunk_id"]), set()).add(str(f["namespace"]))
    return named


async def retired_member_rows(
    repo: Any, org: str, ns: str, path: str, wanted: Collection[str] = ()
) -> list[dict[str, Any]]:
    """The tombstones of the live member rows of `path` that the file no longer wants
    (`wanted`: chunk ids, which include the ones a reconcile retires already), whether or not
    the store holds their chunk: a write may have put the member row in and not the store
    row, and another branch may have written the store row since. One the file still wants is
    written again as a new chunk, the store row with it. A deleted file's retired chunk
    therefore cannot come back when another branch writes the same content."""
    if not chunk_source(org, ns).shared:
        return []
    rows = await repo.live_member_rows_for_path(org, ns, path)
    return [
        repo.tombstone_of("code_chunk_members", r) for r in rows if str(r["chunk_id"]) not in wanted
    ]
