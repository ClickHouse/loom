"""Statements over a multi-branch repository's store: the writers' pins, the mark
generations the sweep and the release reclaim under, the version-bounded deletes of
store rows no member names, the store's recomputed statistics, and its scan factor.

A store row is live while a live member row naming the store names its chunk id, or
while an intent younger than the grace pins its path. Liveness reads
loom.code_chunk_members and loom.code_store_intents alone, never the registry, so a
member whose rows land before its registry row is visible still keeps them live.

Every reclaiming delete is bounded by `version <= mark_version` and re-evaluates both
liveness conditions in its own statement: a retried delete never takes a row written
after the mark, and an adopter that pinned the path after the mark keeps its rows. The
generation (`store_mark`) is a state row of the store's own namespace, read with
sequential consistency; the marked set itself is never stored.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from server.code.domain.index.stores import MEMBERS_TABLE
from server.code.store.index.base import CodeRepoBase
from server.code.store.index.rows import version_now
from server.code.store.index.store_control import PATH_NOT_PINNED_BY_INTENT
from server.code.store.index.store_stats import TERM_DF_TABLE, store_term_stats
from server.core.ch import sequential_reads
from server.core.datetimes import naive_utc_now

logger = logging.getLogger(__name__)

_TERM_DF_COLUMNS = "org, namespace, term, df, avgdl, refreshed_at, generation"
# State rows of a store's namespace (loom.code_index_state).
MARK_KEY = "store_mark"
RHO_KEY = "store_rho"
STATS_KEY = "store_stats"

# The chunk tables a store's rows live in, read from the live schema like the purge's
# table scan: loom.code_chunks, its prefix twin and each model's vector table (every
# `code_chunks*` table with a chunk id and a version). loom.code_chunk_members is
# `code_chunk_`, not `code_chunks`, and is never reclaimed here.
_CHUNK_TABLES_SQL = """
SELECT table
FROM system.columns
WHERE database = currentDatabase() AND table LIKE 'code\\_chunks%'
  AND table IN (
    SELECT name FROM system.tables
    WHERE database = currentDatabase() AND engine NOT LIKE '%View%'
  )
GROUP BY table
HAVING hasAll(groupUniqArray(name), ['org', 'namespace', 'path', 'chunk_id', 'version'])
ORDER BY table = 'code_chunks' DESC, table
"""

# A store row no live member row names, on a path no intent younger than the grace
# pins, written at or before the mark.
_UNREFERENCED = f"""
org = {{org:String}} AND namespace = {{store:String}}
AND version <= {{mark_version:UInt64}}
AND chunk_id NOT IN (
    SELECT chunk_id FROM {MEMBERS_TABLE} FINAL
    WHERE org = {{org:String}} AND store = {{store:String}} AND tombstoned_at IS NULL)
AND {PATH_NOT_PINNED_BY_INTENT}
"""

# The store rows the statistics count: live rows with lexemes that an eligible member's
# live member row names, one per chunk id (a row per model label holds the same text).
_COUNTED = f"""
SELECT chunk_id, any(lexemes) AS lx
FROM loom.code_chunks FINAL
WHERE org = {{org:String}} AND namespace = {{store:String}}
  AND tombstoned_at IS NULL AND lexemes != ''
  AND chunk_id IN (
    SELECT chunk_id FROM {MEMBERS_TABLE} FINAL
    WHERE org = {{org:String}} AND store = {{store:String}}
      AND namespace IN {{members:Array(String)}} AND tombstoned_at IS NULL)
GROUP BY chunk_id
"""


class StoreRowsRemain(RuntimeError):
    """A delete reported done and rows it was to remove are still there: ClickHouse skips a
    mutation or a lightweight delete silently on parts a restore brought back (issue
    122940). The reclaim or purge that raised it has not finished, so it is not recorded
    as done and runs again."""

    def __init__(self, tables: list[str]) -> None:
        self.tables = tables
        super().__init__(f"rows remain after the delete in {', '.join(tables)}")


@dataclass(frozen=True)
class Mark:
    """A store's mark generation: rows at or below `mark_version` that nothing names
    are reclaimable while it is `open`."""

    generation: int = 0
    mark_version: int = 0
    open: bool = False

    def as_state(self) -> str:
        return json.dumps(
            {"generation": self.generation, "mark_version": self.mark_version, "open": self.open}
        )


def parse_mark(raw: str) -> Mark:
    """A `store_mark` state value; an absent or unreadable one is no generation yet."""
    try:
        d = json.loads(raw) if raw else {}
        return Mark(
            generation=int(d.get("generation") or 0),
            mark_version=int(d.get("mark_version") or 0),
            open=bool(d.get("open")),
        )
    except (ValueError, TypeError, AttributeError):
        return Mark()


class StoreReclaimMixin(CodeRepoBase):
    """The store's pins, marks, reclaiming deletes, statistics and scan factor."""

    async def store_chunk_tables(self) -> list[str]:
        """The tables a store's chunk rows live in, primary table first."""
        rows = await self._ch.query_all(_CHUNK_TABLES_SQL)
        return [f"loom.{r['table']}" for r in rows]

    async def _require_gone(self, checks: list[tuple[str, str, dict[str, Any]]]) -> None:
        """Recount, per `(table, WHERE, params)`, the rows a delete was to remove: any left
        is a delete that did not take, so the step fails (and is retried) with the table
        names logged, and is never recorded as done over rows that stay."""
        left: list[str] = []
        with sequential_reads():
            for table, where, params in checks:
                row = await self._ch.query_one(
                    f"SELECT count() AS n FROM {table} WHERE {where}", params
                )
                if int((row or {}).get("n") or 0):
                    left.append(table)
        if left:
            logger.warning("store delete left rows in %s; the step will run again", left)
            raise StoreRowsRemain(left)

    async def store_row_versions(
        self, org: str, store: str, path: str, model: str, ids: list[str]
    ) -> dict[str, int]:
        """chunk id -> version of the live store rows of `path` under `model` among
        `ids`, read with sequential consistency (what an adopter decides on)."""
        if not ids:
            return {}
        with sequential_reads():
            rows = await self._ch.query_all(
                """
                SELECT chunk_id, version FROM loom.code_chunks FINAL
                WHERE org = {org:String} AND namespace = {store:String}
                  AND embedding_model = {model:String} AND path = {path:String}
                  AND chunk_id IN {ids:Array(UUID)} AND tombstoned_at IS NULL
                """,
                {"org": org, "store": store, "model": model, "path": path, "ids": ids},
            )
        return {str(r["chunk_id"]): int(r["version"]) for r in rows}

    async def member_paths(self, org: str, ns: str) -> list[str]:
        """The paths a member's live member rows name."""
        with sequential_reads():
            rows = await self._ch.query_all(
                f"SELECT DISTINCT path FROM {MEMBERS_TABLE} FINAL WHERE org = {{org:String}}"
                " AND namespace = {ns:String} AND tombstoned_at IS NULL",
                {"org": org, "ns": ns},
            )
        return [str(r["path"]) for r in rows]

    async def copy_member_out(self, org: str, ns: str, store: str, table: str) -> tuple[int, int]:
        """Copy the store rows of `table` that member `ns` names into `ns`'s own
        namespace, with the member's lines, kind and commit and ids unchanged, all under
        one new version: (rows the member's view held, rows landed under that version).
        The view is the member's read of the store (`content_store.table_sql`)."""
        from server.code.store.index.content_store import ChunkSource

        src = ChunkSource(org=org, namespace=ns, store=store)
        view = f"SELECT * FROM {src.table_sql(table)} WHERE tombstoned_at IS NULL"
        params = {"org": org, "ns": ns, "v": version_now(), **src.params()}
        with sequential_reads():
            row = await self._ch.query_one(f"SELECT count() AS n FROM ({view})", params)
            expected = int((row or {}).get("n") or 0)
            if expected:
                await self._ch.execute(
                    f"INSERT INTO {table} SELECT * REPLACE ({{v:UInt64}} AS version) FROM ({view})",
                    params,
                )
            landed = await self._ch.query_one(
                f"SELECT count() AS n FROM {table} WHERE org = {{org:String}}"
                " AND namespace = {ns:String} AND version = {v:UInt64}",
                params,
            )
        return expected, int((landed or {}).get("n") or 0)

    async def drop_own_chunk_rows(self, org: str, ns: str) -> None:
        """Delete the rows `ns` holds in its own namespace in every chunk table, and the
        statistics rows the insert-fed views wrote for them (an unpinned member reads the
        store's, not its own)."""
        where = "org = {org:String} AND namespace = {ns:String}"
        params = {"org": org, "ns": ns}
        tables = await self.store_chunk_tables()
        for table in tables:
            await self._ch.execute(f"DELETE FROM {table} WHERE {where}", params)
        await self._require_gone([(table, where, params) for table in tables])
        await self.delete_store_view_stats(org, ns)

    async def drop_member_rows(self, org: str, ns: str) -> None:
        """Drop a member's rows: a keyed delete, the table leading its sort key with
        (org, namespace) and holding every tenant's rows in the same parts."""
        where = "org = {org:String} AND namespace = {ns:String}"
        params = {"org": org, "ns": ns}
        await self._ch.execute(f"DELETE FROM {MEMBERS_TABLE} WHERE {where}", params)
        await self._require_gone([(MEMBERS_TABLE, where, params)])

    async def drop_store_member_rows(self, org: str, store: str) -> None:
        """Drop every member row that binds a chunk to `store`, whichever namespace holds
        it: a store no registry row names has no member to keep them for."""
        where = "org = {org:String} AND store = {store:String}"
        params = {"org": org, "store": store}
        await self._ch.execute(f"DELETE FROM {MEMBERS_TABLE} WHERE {where}", params)
        await self._require_gone([(MEMBERS_TABLE, where, params)])

    async def drop_store_content(self, org: str, store: str) -> dict[str, int]:
        """Delete every row `store` holds in each chunk table and every member row that
        binds a chunk to it: the erasure of the store's last member, when no member names a
        row, so none is live and no mark, grace or intent is waited for. Returns the rows
        deleted per chunk table."""
        params = {"org": org, "store": store}
        out: dict[str, int] = {}
        with sequential_reads():
            for table in await self.store_chunk_tables():
                row = await self._ch.query_one(
                    f"SELECT count() AS n FROM {table} "
                    "WHERE org = {org:String} AND namespace = {store:String}",
                    params,
                )
                out[table] = int((row or {}).get("n") or 0)
                if out[table]:
                    await self._ch.execute(
                        f"DELETE FROM {table} "
                        "WHERE org = {org:String} AND namespace = {store:String}",
                        params,
                    )
        await self._require_gone(
            [
                (table, "org = {org:String} AND namespace = {store:String}", params)
                for table, n in out.items()
                if n
            ]
        )
        await self.drop_store_member_rows(org, store)
        return out

    async def store_mark(self, org: str, store: str) -> Mark:
        """The store's mark generation, read with sequential consistency."""
        with sequential_reads():
            return parse_mark(await self.get_state(org, store, MARK_KEY))

    async def set_store_mark(self, org: str, store: str, mark: Mark) -> None:
        await self.set_state(org, store, MARK_KEY, mark.as_state())

    async def sweep_written_at(self) -> datetime | None:
        """When the sweep last wrote a store's mark or statistics — the line's own clock,
        for the worker's first-pass check; None while no pass has run. The sweep is the
        only writer of both keys, so the newest row is the last pass that touched a
        store, and `FINAL` is the row's last version."""
        row = await self._ch.query_one(
            "SELECT max(updated_at) AS at FROM loom.code_index_state FINAL "
            "WHERE state_key IN ({a:String}, {b:String})",
            {"a": MARK_KEY, "b": STATS_KEY},
        )
        at = (row or {}).get("at")
        return at if isinstance(at, datetime) else None

    async def store_unreferenced(
        self, org: str, store: str, mark_version: int, grace_s: float
    ) -> dict[str, int]:
        """Per chunk table, the store rows no live member names and no young intent
        pins, written at or before `mark_version` (what a reclaim would delete now)."""
        params = _params(org, store, mark_version, grace_s)
        out: dict[str, int] = {}
        with sequential_reads():
            for table in await self.store_chunk_tables():
                row = await self._ch.query_one(
                    f"SELECT count() AS n FROM {table} WHERE {_UNREFERENCED}", params
                )
                out[table] = int((row or {}).get("n") or 0)
        return out

    async def reclaim_store_rows(
        self, org: str, store: str, mark_version: int, grace_s: float
    ) -> dict[str, int]:
        """Delete, per chunk table, the store rows `store_unreferenced` counts: one
        lightweight DELETE per table that holds any, each re-evaluating liveness in its
        own statement and bounded by `mark_version`, so a retry is safe per table. Then
        recounts the same rows per table: any left raises `StoreRowsRemain`. Returns the
        rows counted per table before the delete."""
        params = _params(org, store, mark_version, grace_s)
        counted = await self.store_unreferenced(org, store, mark_version, grace_s)
        with sequential_reads():
            for table, n in counted.items():
                if n:
                    await self._ch.execute(f"DELETE FROM {table} WHERE {_UNREFERENCED}", params)
        await self._require_gone(
            [(table, _UNREFERENCED, params) for table, n in counted.items() if n]
        )
        return counted

    async def delete_store_view_stats(self, org: str, store: str) -> None:
        """The rows the insert-fed views wrote under the store's namespace
        (loom.code_term_freq, loom.code_doc_stats): they never subtract, so a released
        member's terms would stay there. Nothing reads them for a store."""
        where = "org = {org:String} AND namespace = {store:String}"
        params = {"org": org, "store": store}
        tables = ("loom.code_term_freq", "loom.code_doc_stats")
        for table in tables:
            await self._ch.execute(f"DELETE FROM {table} WHERE {where}", params)
        await self._require_gone([(table, where, params) for table in tables])

    async def delete_store_state(self, org: str, store: str) -> int:
        """Every state row of the store's namespace — the sweep's mark, scan factor and
        statistics (`loom.code_index_state`), and the store's term table: written only by
        the sweep, and read by nothing once no member names the store. Returns the state
        rows deleted."""
        params = {"org": org, "store": store}
        with sequential_reads():
            row = await self._ch.query_one(
                "SELECT count() AS n FROM loom.code_index_state "
                "WHERE org = {org:String} AND namespace = {store:String}",
                params,
            )
        n = int((row or {}).get("n") or 0)
        where = "org = {org:String} AND namespace = {store:String}"
        if n:
            await self._ch.execute(f"DELETE FROM loom.code_index_state WHERE {where}", params)
        await self._ch.execute(f"DELETE FROM loom.code_store_term_df WHERE {where}", params)
        await self._require_gone(
            [("loom.code_index_state", where, params), ("loom.code_store_term_df", where, params)]
        )
        return n

    async def recompute_store_stats(self, org: str, store: str, members: list[str]) -> int:
        """Recount the store's lexical statistics over the chunks `members` name, into
        loom.code_store_term_df as a new generation: every term's df, then the `''` row
        (N in `df`, avgdl), then the older generations deleted. Returns N."""
        generation = version_now()
        params = {
            "org": org,
            "store": store,
            "members": sorted(set(members)),
            "generation": generation,
        }
        with sequential_reads():
            await self._ch.execute(
                f"""
                INSERT INTO {TERM_DF_TABLE} ({_TERM_DF_COLUMNS})
                SELECT {{org:String}}, {{store:String}}, term, toUInt32(count()), 0, now(),
                       {{generation:UInt64}}
                FROM ({_COUNTED})
                ARRAY JOIN arrayDistinct(arrayFilter(t -> length(t) >= 2, splitByChar(' ', lx)))
                    AS term
                GROUP BY term
                """,
                params,
            )
            await self._ch.execute(
                f"""
                INSERT INTO {TERM_DF_TABLE} ({_TERM_DF_COLUMNS})
                SELECT {{org:String}}, {{store:String}}, '', toUInt32(count()),
                       toFloat32(avgOrDefault(length(splitByChar(' ', lx)))), now(),
                       {{generation:UInt64}}
                FROM ({_COUNTED})
                """,
                params,
            )
            await self._ch.execute(
                f"DELETE FROM {TERM_DF_TABLE} WHERE org = {{org:String}} "
                "AND namespace = {store:String} AND generation < {generation:UInt64}",
                params,
            )
            row = await self._ch.query_one(
                f"SELECT df FROM {TERM_DF_TABLE} WHERE org = {{org:String}} "
                "AND namespace = {store:String} AND term = '' AND generation = {generation:UInt64}",
                params,
            )
        await self.set_state(
            org,
            store,
            STATS_KEY,
            json.dumps({"generation": generation, "members": params["members"]}),
        )
        return int((row or {}).get("df") or 0)

    async def store_term_stats(
        self, org: str, store: str, tokens: list[str]
    ) -> tuple[dict[str, int], int, float] | None:
        """`store_term_stats` on this repository's client."""
        return await store_term_stats(self._ch, org, store, tokens)

    async def store_stats_record(self, org: str, store: str) -> tuple[list[str], int] | None:
        """(the members the store's last recompute counted, its generation); None
        before the first recompute."""
        with sequential_reads():
            raw = await self.get_state_or_none(org, store, STATS_KEY)
        if raw is None:
            return None
        try:
            d = json.loads(raw)
            return sorted(str(m) for m in d.get("members") or []), int(d.get("generation") or 0)
        except (ValueError, TypeError, AttributeError):
            return None

    async def store_shape(self, org: str, store: str) -> tuple[int, dict[str, int], dict[str, int]]:
        """(the store's distinct chunk ids, chunk ids per member, and per member the
        chunk ids another member also names): what the scan factor and the eviction
        choice read. Read with sequential consistency."""
        params = {"org": org, "store": store}
        with sequential_reads():
            total = await self._ch.query_one(
                "SELECT toUInt64(uniqExact(chunk_id)) AS n FROM loom.code_chunks "
                "WHERE org = {org:String} AND namespace = {store:String}",
                params,
            )
            rows = await self._ch.query_all(
                f"""
                SELECT namespace,
                       toUInt64(count()) AS held,
                       toUInt64(countIf(chunk_id IN (
                           SELECT chunk_id FROM {MEMBERS_TABLE} FINAL
                           WHERE org = {{org:String}} AND store = {{store:String}}
                             AND tombstoned_at IS NULL
                           GROUP BY chunk_id HAVING uniqExact(namespace) > 1))) AS shared
                FROM {MEMBERS_TABLE} FINAL
                WHERE org = {{org:String}} AND store = {{store:String}} AND tombstoned_at IS NULL
                GROUP BY namespace
                """,
                params,
            )
        held = {str(r["namespace"]): int(r["held"]) for r in rows}
        shared = {str(r["namespace"]): int(r["shared"]) for r in rows}
        return int((total or {}).get("n") or 0), held, shared

    async def record_store_rho(self, org: str, store: str, record: dict[str, Any]) -> None:
        """The sweep's last reading of the store's scan factor and members."""
        await self.set_state(org, store, RHO_KEY, json.dumps(record, sort_keys=True))

    async def store_rows_unnamed_before(
        self, org: str, store: str, before_version: int, grace_s: float
    ) -> int:
        """Store rows written at or before `before_version` that no live member row names
        and no intent younger than the grace pins: exactly the rows a reclaim
        (`reclaim_store_rows`, same predicate) would have taken, so a release that has
        run its delete finds none. A row on a path a younger intent pins is live by the
        store's own rule (an adopter may name it at any moment), so it is not the
        release's to take; the sweep reclaims it once the intent ages out."""
        with sequential_reads():
            row = await self._ch.query_one(
                f"""
                SELECT count() AS n FROM loom.code_chunks
                WHERE org = {{org:String}} AND namespace = {{store:String}}
                  AND version <= {{before:UInt64}}
                  AND chunk_id NOT IN (
                    SELECT chunk_id FROM {MEMBERS_TABLE} FINAL
                    WHERE org = {{org:String}} AND store = {{store:String}}
                      AND tombstoned_at IS NULL)
                  AND {PATH_NOT_PINNED_BY_INTENT}
                """,
                {
                    "org": org,
                    "store": store,
                    "before": int(before_version),
                    "pinned_after": naive_utc_now() - timedelta(seconds=float(grace_s)),
                },
            )
        return int((row or {}).get("n") or 0)


def _params(org: str, store: str, mark_version: int, grace_s: float) -> dict[str, Any]:
    return {
        "org": org,
        "store": store,
        "mark_version": int(mark_version),
        "pinned_after": naive_utc_now() - timedelta(seconds=float(grace_s)),
    }


def mark_now(previous: Mark) -> Mark:
    """The next open generation after `previous`, marked at the current version."""
    return Mark(generation=previous.generation + 1, mark_version=version_now(), open=True)


def version_of(at: datetime) -> int:
    """A `version` value (nanoseconds since the epoch, UTC) for a naive UTC time."""
    from datetime import UTC

    stamp = at if at.tzinfo is not None else at.replace(tzinfo=UTC)
    return int(stamp.timestamp() * 1_000_000_000)
