"""The server-side copy of a base namespace's live rows into a new branch namespace
(`server.code.app.index.seed`): one `INSERT … SELECT` per table, the namespace and the
version rewritten, filtered in an inner query; the count that checks each copy; the
base's write mark that tells whether anything wrote to it during the copy; and the
tombstones that discard a copy.
"""

from __future__ import annotations

from dataclasses import dataclass

from server.code.store.index.base import CodeRepoBase, _fenced
from server.code.store.index.rows import version_now
from server.code.store.index.sql import _batched
from server.core.ch import sequential_reads

# not a setting: a server takes a bound parameter up to a size (128 KiB where the HTTP
# interface sets one), and a path of a source tree is some 60 bytes
_PATHS_PER_STATEMENT = 500


@dataclass(frozen=True)
class SeedTable:
    """One table a build from a base copies: its name, the extra filter of its rows (the
    fast tier only, where the compiler tier shares the table) and whether a file's rows are
    derived against the names other files hold (`bound`)."""

    table: str
    where: str = ""
    bound: bool = False


# The manifest first: it says which files the content and the graph are copied for. The
# chunk tables (one per vector table) are added by `seed_tables`.
MANIFEST = SeedTable("loom.code_files")
GRAPH: tuple[SeedTable, ...] = (
    SeedTable("loom.code_symbols", where="tier = 'treesitter'"),
    SeedTable("loom.code_edges", where="tier = 'treesitter'", bound=True),
    SeedTable("loom.code_call_sites_unresolved", bound=True),
    SeedTable("loom.code_caller_guards", bound=True),
    SeedTable("loom.code_test_facets"),
    SeedTable("loom.code_contract_facets"),
)


def chunk_tables() -> list[str]:
    """The chunk table of every vector table: the served one and each configured
    second-model or prefix twin table."""
    from server.core.vectors.code_tables import DEFAULT_TABLE, mapping

    tables = [DEFAULT_TABLE]
    for table, _dim in mapping().values():
        if table not in tables:
            tables.append(table)
    return tables


def seed_tables() -> list[SeedTable]:
    """Every table a build from a base copies, in copy order: the manifest, the chunk
    rows of every vector table (`chunk_tables`), then the fast-tier graph."""
    return [MANIFEST, *(SeedTable(t) for t in chunk_tables()), *GRAPH]


_TARGET = "org = {org:String} AND namespace = {target:String} AND tombstoned_at IS NULL"
_BASE = "org = {org:String} AND namespace = {base:String} AND tombstoned_at IS NULL"
# The files the branch's manifest holds.
_HELD = f"SELECT path FROM {MANIFEST.table} FINAL WHERE {_TARGET}"


def _named(scope: str) -> str:
    """What an edge may name of a namespace: its symbols, and its files, which an `includes`
    edge names by their own id (`treesitter.file_symbol_id`)."""
    return (
        f"SELECT symbol_id FROM loom.code_symbols FINAL WHERE {scope} AND tier = 'treesitter'"
        " UNION ALL SELECT substring(lower(hex(SHA256(concat('file:', path)))), 1, 32)"
        f" FROM {MANIFEST.table} FINAL WHERE {scope}"
    )


# The copied files with an edge to a file that stays out: the base holds what it names and the
# branch does not. What neither holds is outside the repository, a system header.
_UNBOUND = (
    f"SELECT DISTINCT path FROM loom.code_edges FINAL WHERE {_BASE} AND tier = 'treesitter'"
    f" AND path IN ({_HELD}) AND to_symbol_id IN ({_named(_BASE)})"
    f" AND to_symbol_id NOT IN ({_named(_TARGET)})"
)


def _owned(t: SeedTable) -> str:
    """The filter that keeps a statement to the rows a build from a base writes: the fast tier
    of a table the compiler tier shares."""
    return f" AND {t.where}" if t.where else ""


def _live_rows_sql(t: SeedTable) -> str:
    """The base's live rows of `t` the copy takes: the newest version of each key, not
    tombstoned, and not newer than the `ceiling` (the base's write mark of `t` at the start
    of the try: a path written since is left out, not copied under the branch).

    The manifest names its files, a batch at a time, and leaves out one whose last ingest
    recorded an error (the branch tries it again, as a full build would). Every other table
    takes the files the branch's manifest then holds, and a `bound` one leaves out the files
    with an edge to a file that stays out (`_UNBOUND`)."""
    where = [
        "org = {org:String}",
        "namespace = {base:String}",
        "tombstoned_at IS NULL",
        "version <= {ceiling:UInt64}",
    ]
    if t.where:
        where.append(t.where)
    if t == MANIFEST:
        where.append("path IN {paths:Array(String)} AND index_error = ''")
    else:
        where.append(f"path IN ({_HELD})")
    if t.bound:
        where.append(f"path NOT IN ({_UNBOUND})")
    return f"SELECT * FROM {t.table} FINAL WHERE " + " AND ".join(where)


class SeedCopyMixin(CodeRepoBase):
    """The copy of a base's live rows, its check, the base's write mark and the
    discard of a copy."""

    async def seed_copy_table(
        self,
        t: SeedTable,
        org: str,
        base: str,
        target: str,
        head: str,
        paths: list[str],
        ceiling: int,
        version: int,
    ) -> int:
        """Copy the base's live rows of `t` for `paths` into `target`, every row under
        `version` (the same for every table of a try, so that no table's rows are newer than
        the manifest's) and at `head`, where the file holds the same bytes and was not written
        to the base after `ceiling`. Returns the rows copied; raises `SeedCopyMismatch` when
        the rows that landed under that version are not the rows the base held (a write to
        the base between the count and the copy)."""
        inner = _live_rows_sql(t)
        expected = 0
        # The target's manifest, just written, says which files the other tables take.
        with sequential_reads():
            for batch in _batched(paths, _PATHS_PER_STATEMENT) if t == MANIFEST else [[]]:
                params = {
                    "org": org,
                    "base": base,
                    "target": target,
                    "v": version,
                    "head": head,
                    "paths": batch,
                    "ceiling": ceiling,
                }
                row = await self._ch.query_one(f"SELECT count() AS n FROM ({inner})", params)
                if not (n := int(row["n"]) if row else 0):
                    continue
                expected += n
                # The inner query filters; the outer SELECT only rewrites the three columns
                # (a REPLACE alias in a WHERE would filter on the new value).
                with _fenced():
                    await self._ch.execute(
                        f"INSERT INTO {t.table} SELECT * REPLACE "
                        "({target:String} AS namespace, {v:UInt64} AS version,"
                        " toFixedString({head:String}, 40) AS indexed_commit) "
                        f"FROM ({inner})",
                        params,
                    )
            landed = await self._ch.query_one(
                f"SELECT count() AS n FROM {t.table} WHERE org = {{org:String}}"
                " AND namespace = {target:String} AND version = {v:UInt64}",
                {"org": org, "target": target, "v": version},
            )
        copied = int(landed["n"]) if landed else 0
        if copied != expected:
            raise SeedCopyMismatch(t.table, expected, copied)
        return copied

    async def seed_unbound_paths(self, org: str, base: str, target: str) -> list[str]:
        """The files copied from `base` without their edges, declined sites and guards, since
        one of the edges names a file that stays out (`_UNBOUND`). Sorted."""
        with sequential_reads():
            rows = await self._ch.query_all(
                _UNBOUND + " ORDER BY path", {"org": org, "base": base, "target": target}
            )
        return [str(r["path"]) for r in rows]

    async def seed_unsettled(self, org: str, base: str, embedding_model: str) -> set[str]:
        """The files of `base` whose payload is newer than their manifest row and of another
        commit, or a symbol row is: a write that stopped before its `code_files` insert (the
        reconcile's heal of the CLI), whose chunks and symbols are not the manifest's. A chunk
        an edit left alone keeps its commit, and one the embedding recovery rewrote keeps it
        too: only a chunk of another commit, or one the write retired, says so."""
        from server.core.vectors.code_tables import code_vector_table

        files = f"SELECT path, version, indexed_commit FROM loom.code_files FINAL WHERE {_BASE}"
        with sequential_reads():
            rows = await self._ch.query_all(
                f"SELECT DISTINCT f.path AS path FROM ({files}) AS f INNER JOIN"
                " (SELECT path, version, indexed_commit, tombstoned_at FROM"
                f" {code_vector_table(embedding_model)} FINAL WHERE org = {{org:String}}"
                " AND namespace = {base:String}) AS c USING path"
                " WHERE c.version > f.version AND"
                " (c.indexed_commit != f.indexed_commit OR c.tombstoned_at IS NOT NULL)"
                f" UNION DISTINCT SELECT f.path AS path FROM ({files}) AS f INNER JOIN"
                " (SELECT path, version FROM loom.code_symbols FINAL WHERE org = {org:String}"
                " AND namespace = {base:String} AND tier = 'treesitter') AS s USING path"
                " WHERE s.version > f.version",
                {"org": org, "base": base},
            )
        return {str(r["path"]) for r in rows}

    async def seed_displaced(
        self, org: str, base: str, embedding_model: str
    ) -> list[tuple[str, str]]:
        """(path, owner) for each file of `base` with a chunk that holds a symbol whose one live
        row (the key has no path) names another file, the owner, or none ('') when the symbol
        has no live row, its last owner's file deleted, and for a file with symbols and no chunk,
        whose ownership the copy cannot tell. The chunks are the model's, in the
        table `LOOM_CODE_VECTOR_TABLES` routes its content rows to."""
        from server.core.vectors.code_tables import code_vector_table

        with sequential_reads():
            rows = await self._ch.query_all(
                "SELECT DISTINCT c.path AS path, s.path AS owner FROM"
                f" (SELECT path, arrayJoin(symbol_ids) AS symbol_id FROM"
                f" {code_vector_table(embedding_model)} FINAL"
                f" WHERE {_BASE}) AS c LEFT JOIN"
                f" (SELECT symbol_id, path FROM loom.code_symbols FINAL"
                f" WHERE {_BASE} AND tier = 'treesitter') AS s USING symbol_id"
                " WHERE c.path != s.path"
                " UNION ALL SELECT path, '' AS owner FROM loom.code_files FINAL"
                f" WHERE {_BASE} AND symbol_count > 0 AND path NOT IN"
                f" (SELECT path FROM {code_vector_table(embedding_model)} FINAL WHERE {_BASE})",
                {"org": org, "base": base},
            )
        return [(str(r["path"]), str(r["owner"])) for r in rows]

    async def seed_write_mark(self, org: str, ns: str) -> tuple[int, ...]:
        """The newest row version of `ns` in every table a build from it copies. Every
        writer stamps its rows with the time it writes them, so a mark that moved means
        something wrote to the namespace: a commit, a heal, a re-chunk, a dependents
        drain, a summary."""
        out: list[int] = []
        with sequential_reads():
            for t in seed_tables():
                row = await self._ch.query_one(
                    f"SELECT max(version) AS v FROM {t.table}"
                    " WHERE org = {org:String} AND namespace = {ns:String}",
                    {"org": org, "ns": ns},
                )
                out.append(int(row["v"] or 0) if row else 0)
        return tuple(out)

    async def seed_discard(self, org: str, ns: str) -> int:
        """Tombstone every live row of `ns` in the tables a build from a base copies:
        a copy that did not hold is discarded before the next one, so no row the base
        dropped in between stays live. Returns the rows tombstoned."""
        total = 0
        with sequential_reads():
            for t in seed_tables():
                params: dict[str, object] = {"org": org, "ns": ns, "v": version_now()}
                inner = (
                    f"SELECT * FROM {t.table} FINAL WHERE org = {{org:String}}"
                    " AND namespace = {ns:String} AND tombstoned_at IS NULL" + _owned(t)
                )
                row = await self._ch.query_one(f"SELECT count() AS n FROM ({inner})", params)
                n = int(row["n"]) if row else 0
                if n:
                    with _fenced():
                        await self._ch.execute(
                            f"INSERT INTO {t.table} SELECT * REPLACE "
                            "(now() AS tombstoned_at, {v:UInt64} AS version) "
                            f"FROM ({inner})",
                            params,
                        )
                total += n
        return total

    async def seed_target_rows(self, org: str, ns: str) -> int:
        """Live content and graph rows `ns` holds (the manifest, the served chunk table,
        the fast-tier symbols): a build from a base starts only on an empty target."""
        n = 0
        with sequential_reads():
            for t in seed_tables():
                if t.table not in ("loom.code_files", "loom.code_chunks", "loom.code_symbols"):
                    continue
                row = await self._ch.query_one(
                    f"SELECT count() AS n FROM {t.table} FINAL WHERE org = {{org:String}}"
                    " AND namespace = {ns:String} AND tombstoned_at IS NULL" + _owned(t),
                    {"org": org, "ns": ns},
                )
                n += int(row["n"]) if row else 0
        return n


class SeedCopyMismatch(Exception):
    """The rows a copy landed are not the rows the base held when it was counted."""

    def __init__(self, table: str, expected: int, copied: int) -> None:
        super().__init__(f"{table}: {copied} rows copied, the base held {expected}")
        self.table = table
        self.expected = expected
        self.copied = copied
