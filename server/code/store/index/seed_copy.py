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


@dataclass(frozen=True)
class SeedTable:
    """One table a build from a base copies: its name, the extra filter of its rows
    (the fast tier only, where the compiler tier shares the table) and the column
    that names a row's file ('' when the rows are not per file)."""

    table: str
    where: str = ""
    path_column: str = "path"


# The manifest first, then content, then the graph: a content or graph row without its
# file row is healed at the branch head, a file row without its chunks is never
# published. The chunk tables (one per vector table) are added by `seed_tables`.
MANIFEST = SeedTable("loom.code_files")
GRAPH: tuple[SeedTable, ...] = (
    SeedTable("loom.code_symbols", where="tier = 'treesitter'"),
    SeedTable("loom.code_edges", where="tier = 'treesitter'"),
    SeedTable("loom.code_call_sites_unresolved"),
    SeedTable("loom.code_caller_guards"),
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


def served_chunk_tables(served_model: str) -> set[str]:
    """The tables holding the served model's chunk rows: the table its label maps to
    (`code_vector_table`) and its configured prefix twins (a twin mirrors the
    served-label rows, not another model)."""
    from server.code.domain.index.prefix_twin import prefix_twins_for
    from server.core.vectors.code_tables import code_vector_table

    tables = {code_vector_table(served_model)}
    for _label, _dim, table in prefix_twins_for(served_model):
        tables.add(table)
    return tables


def seed_tables() -> list[SeedTable]:
    """Every table a build from a base copies, in copy order: the manifest, the chunk
    rows of every vector table (`chunk_tables`), then the fast-tier graph."""
    return [MANIFEST, *(SeedTable(t) for t in chunk_tables()), *GRAPH]


def _live_rows_sql(t: SeedTable) -> str:
    """The base's live rows of `t`: the newest version of each key, not tombstoned,
    the files whose last ingest recorded an error left out (the branch's heal retries
    them, as a full build would)."""
    where = [
        "org = {org:String}",
        "namespace = {base:String}",
        "tombstoned_at IS NULL",
    ]
    if t.where:
        where.append(t.where)
    if t.path_column:
        where.append(
            f"{t.path_column} NOT IN (SELECT path FROM loom.code_files FINAL"
            " WHERE org = {org:String} AND namespace = {base:String}"
            " AND tombstoned_at IS NULL AND index_error != '')"
        )
    return f"SELECT * FROM {t.table} FINAL WHERE " + " AND ".join(where)


class SeedCopyMixin(CodeRepoBase):
    """The copy of a base's live rows, its check, the base's write mark and the
    discard of a copy."""

    async def seed_copy_table(self, t: SeedTable, org: str, base: str, target: str) -> int:
        """Copy the base's live rows of `t` into `target`, every row under one new
        `version`. Returns the rows copied; raises `SeedCopyMismatch` when the rows that
        landed under that version are not the rows the base held (a write to the base
        between the count and the copy)."""
        inner = _live_rows_sql(t)
        params = {"org": org, "base": base, "target": target, "v": version_now()}
        row = await self._ch.query_one(f"SELECT count() AS n FROM ({inner})", params)
        expected = int(row["n"]) if row else 0
        if expected:
            # The inner query filters; the outer SELECT only rewrites the two columns
            # (a REPLACE alias in a WHERE would filter on the new value).
            with _fenced():
                await self._ch.execute(
                    f"INSERT INTO {t.table} SELECT * REPLACE "
                    "({target:String} AS namespace, {v:UInt64} AS version) "
                    f"FROM ({inner})",
                    params,
                )
        landed = await self._ch.query_one(
            f"SELECT count() AS n FROM {t.table} WHERE org = {{org:String}}"
            " AND namespace = {target:String} AND version = {v:UInt64}",
            params,
        )
        copied = int(landed["n"]) if landed else 0
        if copied != expected:
            raise SeedCopyMismatch(t.table, expected, copied)
        return copied

    async def seed_orphan_paths(self, org: str, ns: str) -> list[str]:
        """The paths `ns` holds live payload for (a row of any table a build from a base
        copies, `seed_tables`) and no live manifest row of: what an ingest that stopped
        after its chunks and symbols and before its `code_files` row leaves, in the base
        the copy took it from or in the branch's own heal. The manifest is the one list of
        what the namespace holds, so such a path is searchable and no reconcile can name
        it: it is gone from the head, or about to be indexed over. Sorted."""
        paths: set[str] = set()
        for t in seed_tables():
            if t.table == MANIFEST.table or not t.path_column:
                continue
            where = [
                "org = {org:String}",
                "namespace = {ns:String}",
                "tombstoned_at IS NULL",
                f"{t.path_column} NOT IN (SELECT path FROM {MANIFEST.table} FINAL"
                " WHERE org = {org:String} AND namespace = {ns:String} AND tombstoned_at IS NULL)",
            ]
            if t.where:
                where.append(t.where)
            rows = await self._ch.query_all(
                f"SELECT DISTINCT {t.path_column} AS p FROM {t.table} FINAL WHERE "
                + " AND ".join(where),
                {"org": org, "ns": ns},
            )
            paths.update(str(r["p"]) for r in rows)
        return sorted(paths)

    async def seed_write_mark(self, org: str, ns: str) -> tuple[int, ...]:
        """The newest row version of `ns` in every table a build from it copies. Every
        writer stamps its rows with the time it writes them, so a mark that moved means
        something wrote to the namespace: a commit, a heal, a re-chunk, a dependents
        drain, a summary."""
        out: list[int] = []
        for t in seed_tables():
            row = await self._ch.query_one(
                f"SELECT max(version) AS v FROM {t.table}"
                " WHERE org = {org:String} AND namespace = {ns:String}",
                {"org": org, "ns": ns},
            )
            out.append(int(row["v"] or 0) if row else 0)
        return tuple(out)

    async def seed_discard(self, org: str, ns: str, *, max_version: int | None = None) -> int:
        """Tombstone every live row of `ns` in the tables a build from a base copies:
        a copy that did not hold is discarded before the next one, so no row the base
        dropped in between stays live. With `max_version` (the version the copy landed
        at) only rows at or below it go: a row a newer build wrote after that mark is
        not the discard's to tombstone, whatever table the loop has reached by then.
        Returns the rows tombstoned."""
        total = 0
        for t in seed_tables():
            params: dict[str, object] = {"org": org, "ns": ns, "v": version_now()}
            inner = (
                f"SELECT * FROM {t.table} FINAL WHERE org = {{org:String}}"
                " AND namespace = {ns:String} AND tombstoned_at IS NULL"
            )
            if max_version is not None:
                inner += " AND version <= {maxv:UInt64}"
                params["maxv"] = int(max_version)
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

    async def seed_retire_chunks(
        self,
        org: str,
        ns: str,
        paths: list[str],
        *,
        max_version: int | None = None,
        include_served: bool = True,
        served_model: str = "",
    ) -> int:
        """Tombstone every live chunk row of `paths` in every chunk table, whatever its
        model: the copy brought each table's rows, and `ingest.tombstone_file` retires
        the served model's rows of the default table alone. With `max_version`, only rows
        at or below it (the copy's mark): the heal's fresh rows of the same paths stay.
        With `include_served` False the served model's table (`served_model`) and its
        prefix twins (the mirrors of the served-label rows) are left to the reconcile: the
        table `code_vector_table(served_model)` and the twins are skipped, and in the
        default table only rows of other labels (`embedding_model != served_model`) are
        retired, so an alternate label stored there still goes with the file.
        Returns the rows tombstoned.
        """
        from server.core.vectors.code_tables import DEFAULT_TABLE

        if not paths:
            return 0
        tables = chunk_tables()
        served = served_chunk_tables(served_model) if not include_served else set()
        if not include_served:
            tables = [t for t in tables if t == DEFAULT_TABLE or t not in served]
        total = 0
        for table in tables:
            params = {"org": org, "ns": ns, "paths": paths, "v": version_now()}
            ceiling = ""
            if max_version is not None:
                ceiling = " AND version <= {max_v:UInt64}"
                params["max_v"] = int(max_version)
            by_model = ""
            if not include_served and table == DEFAULT_TABLE:
                by_model = " AND embedding_model != {served_model:String}"
                params["served_model"] = served_model
            inner = (
                f"SELECT * FROM {table} FINAL WHERE org = {{org:String}}"
                " AND namespace = {ns:String} AND path IN {paths:Array(String)}"
                " AND tombstoned_at IS NULL" + by_model + ceiling
            )
            row = await self._ch.query_one(f"SELECT count() AS n FROM ({inner})", params)
            n = int(row["n"]) if row else 0
            if n:
                with _fenced():
                    await self._ch.execute(
                        f"INSERT INTO {table} SELECT * REPLACE "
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
        for table in ("loom.code_files", "loom.code_chunks", "loom.code_symbols"):
            row = await self._ch.query_one(
                f"SELECT count() AS n FROM {table} FINAL WHERE org = {{org:String}}"
                " AND namespace = {ns:String} AND tombstoned_at IS NULL",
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
