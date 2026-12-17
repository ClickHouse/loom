"""The statements that publish a pinned member into its repository's store.

A pinned member keeps chunk rows of its own. Publishing copies, inside ClickHouse and one
`INSERT … SELECT` per table, what the store lacks of them (every chunk table: the served
one, the prefix twin and each model's vector table, vectors included, so nothing is
embedded again), then writes the member rows that name the member's live chunks and
tombstones the ones it no longer holds. Every statement is bounded to a batch of paths
and run under the store's lease by `server.code.app.index.store_publish` (`publish_member_rows`,
`publish_store_rows`, `publish_gaps`).
"""

from __future__ import annotations

from typing import Any

from server.code.domain.index.stores import MEMBERS_TABLE
from server.code.store.index.base import CodeRepoBase
from server.core.ch import sequential_reads

# The member's live rows on a batch of paths.
_OWN_LIVE = (
    "org = {org:String} AND namespace = {ns:String} AND tombstoned_at IS NULL"
    " AND path IN {paths:Array(String)}"
)


Remap = tuple[list[str], list[str]]


def _own_source(table: str, remap: Remap | None) -> str:
    """The member's rows of `table`, FINAL. With a `remap` (own id -> the store's id, for a
    member whose ids were numbered with another seed) every row carries the store's id."""
    if remap is None:
        return f"{table} FINAL"
    return (
        "(SELECT * REPLACE (toUUID(transform(toString(chunk_id), {old:Array(String)},"
        " {new:Array(String)}, toString(chunk_id))) AS chunk_id)"
        f" FROM {table} FINAL WHERE org = {{org:String}} AND namespace = {{ns:String}}"
        " AND path IN {paths:Array(String)})"
    )


def _remap_params(remap: Remap | None) -> dict[str, Any]:
    return {} if remap is None else {"old": remap[0], "new": remap[1]}


def _store_holds(table: str) -> str:
    """The store's live rows of `table` on the batch's paths that the member may rely on
    as they stand: one above the open generation's mark, or one the member's own member
    row already names. A marked row nobody names is treated as absent and written fresh,
    above the mark (`store_sweep.adoptable`)."""
    return f"""
SELECT embedding_model, path, chunk_id FROM {table} FINAL
WHERE org = {{org:String}} AND namespace = {{store:String}} AND tombstoned_at IS NULL
  AND path IN {{paths:Array(String)}}
  AND (version > {{floor:UInt64}} OR chunk_id IN (
    SELECT chunk_id FROM {MEMBERS_TABLE} FINAL
    WHERE org = {{org:String}} AND namespace = {{ns:String}} AND store = {{store:String}}
      AND tombstoned_at IS NULL))
"""


# The store's live rows on the batch's paths.
_STORE_LIVE = (
    "org = {org:String} AND namespace = {store:String} AND tombstoned_at IS NULL"
    " AND path IN {paths:Array(String)}"
)


def _store_vectors(table: str) -> str:
    """The keys of the store's live rows of `table` on the batch's paths that hold a vector."""
    return (
        f"SELECT embedding_model, path, chunk_id FROM {table} FINAL"
        f" WHERE {_STORE_LIVE} AND embedding_dim > 0"
    )


_MEMBER_LIVE = (
    f"FROM {MEMBERS_TABLE} FINAL WHERE org = {{org:String}} AND namespace = {{ns:String}}"
    " AND store = {store:String} AND tombstoned_at IS NULL AND path IN {paths:Array(String)}"
)


class StorePublishMixin(CodeRepoBase):
    """Reads and writes of a pinned member's publish into its store."""

    async def publish_changed_paths(
        self, org: str, ns: str, since: int, tables: list[str]
    ) -> list[str]:
        """The paths of every chunk row of `ns` (live or tombstone, any table) written
        after version `since`, in `tables`: what a commit, a heal or an embed pass touched since the
        last publish."""
        paths: set[str] = set()
        with sequential_reads():
            for table in tables:
                rows = await self._ch.query_all(
                    f"SELECT DISTINCT path FROM {table} WHERE org = {{org:String}}"
                    " AND namespace = {ns:String} AND version > {since:UInt64}",
                    {"org": org, "ns": ns, "since": int(since)},
                )
                paths.update(str(r["path"]) for r in rows)
        return sorted(paths)

    async def own_top_version(self, org: str, ns: str, tables: list[str]) -> int:
        """The newest version of any chunk row of `ns` (live or tombstone) in `tables`: what a
        publication must have covered for the member to be published as it stands."""
        top = 0
        with sequential_reads():
            for table in tables:
                row = await self._ch.query_one(
                    f"SELECT max(version) AS v FROM {table} WHERE org = {{org:String}}"
                    " AND namespace = {ns:String}",
                    {"org": org, "ns": ns},
                )
                top = max(top, int((row or {}).get("v") or 0))
        return top

    async def own_chunk_identities(
        self, org: str, ns: str, paths: list[str], served: str
    ) -> list[dict[str, Any]]:
        """`(path, scope, content_hash, chunk_id)` of the member's live chunk rows on `paths`:
        what a chunk id is computed from (`chunk_id.chunk_id_for`)."""
        rows: list[dict[str, Any]] = await self._ch.query_all(
            "SELECT path, scope, toString(content_hash) AS content_hash, chunk_id"
            f" FROM {served} FINAL WHERE {_OWN_LIVE} GROUP BY path, scope, content_hash, chunk_id",
            {"org": org, "ns": ns, "paths": paths},
        )
        return rows

    async def publish_store_rows(
        self,
        org: str,
        ns: str,
        store: str,
        paths: list[str],
        table: str,
        *,
        floor: int,
        version: int,
        remap: Remap | None = None,
    ) -> int:
        """Copy `ns`'s live rows of `table` on `paths` that the store lacks into the
        store's namespace under `version`: the same row (vector and all), namespace and
        version rewritten, its id the store's (`remap`). A row that holds a vector is never
        replaced by one that does not: the store's own row is rewritten above the mark in
        place of the member's stub. Returns the rows written."""
        params = {
            "org": org,
            "ns": ns,
            "store": store,
            "paths": paths,
            "floor": int(floor),
            "v": int(version),
            **_remap_params(remap),
        }
        inner = (
            f"SELECT * FROM {_own_source(table, remap)} WHERE {_OWN_LIVE}"
            f" AND (embedding_model, path, chunk_id) NOT IN ({_store_holds(table)})"
        )
        # A row with a vector is never replaced by one without. Where the member's row has
        # no vector (not embedded yet) and the store's row has one, the store's own row is
        # written fresh above the mark in its place: the same chunk, its id the content's.
        rows = (
            "SELECT * REPLACE ({store:String} AS namespace, {v:UInt64} AS version)"
            f" FROM (SELECT * FROM ({inner}) WHERE NOT (embedding_dim = 0 AND"
            f" (embedding_model, path, chunk_id) IN ({_store_vectors(table)})))"
            " UNION ALL "
            f"SELECT * REPLACE ({{v:UInt64}} AS version) FROM {table} FINAL"
            f" WHERE {_STORE_LIVE} AND embedding_dim > 0 AND"
            " (embedding_model, path, chunk_id) IN (SELECT embedding_model, path, chunk_id"
            f" FROM ({inner}) WHERE embedding_dim = 0)"
        )
        row = await self._ch.query_one(f"SELECT count() AS n FROM ({rows})", params)
        n = int((row or {}).get("n") or 0)
        if n:
            await self._ch.execute(f"INSERT INTO {table} SELECT * FROM ({rows})", params)
        return n

    async def publish_member_rows(
        self,
        org: str,
        ns: str,
        store: str,
        paths: list[str],
        served: str,
        *,
        version: int,
        remap: Remap | None = None,
    ) -> int:
        """One live member row per chunk `ns` holds on `paths` (its served table's rows,
        one per chunk id whatever the labels), with its own lines, kind and commit.
        Returns the rows written."""
        params = {
            "org": org,
            "ns": ns,
            "store": store,
            "paths": paths,
            "v": int(version),
            **_remap_params(remap),
        }
        live = (
            f"FROM {_own_source(served, remap)} WHERE {_OWN_LIVE}"
            " GROUP BY org, namespace, path, chunk_id"
        )
        row = await self._ch.query_one(
            f"SELECT count() AS n FROM (SELECT path, chunk_id {live})", params
        )
        n = int((row or {}).get("n") or 0)
        if n:
            await self._ch.execute(
                f"INSERT INTO {MEMBERS_TABLE} (org, namespace, store, path, chunk_id, "
                "content_hash, start_line, end_line, kind, doc_lines, indexed_commit, "
                "tombstoned_at, version) "
                "SELECT org, namespace, {store:String}, path, chunk_id, any(content_hash), "
                "any(start_line), any(end_line), any(kind), any(doc_lines), any(indexed_commit), "
                "CAST(NULL AS Nullable(DateTime)), {v:UInt64} " + live,
                params,
            )
        return n

    async def publish_member_tombstones(
        self,
        org: str,
        ns: str,
        store: str,
        paths: list[str],
        served: str,
        *,
        version: int,
        remap: Remap | None = None,
    ) -> int:
        """Tombstone the member rows on `paths` whose chunk `ns` no longer holds. Returns
        the rows tombstoned."""
        params = {
            "org": org,
            "ns": ns,
            "store": store,
            "paths": paths,
            "v": int(version),
            **_remap_params(remap),
        }
        inner = (
            f"SELECT * {_MEMBER_LIVE} AND (path, chunk_id) NOT IN ("
            f"SELECT path, chunk_id FROM {_own_source(served, remap)} WHERE {_OWN_LIVE})"
        )
        row = await self._ch.query_one(f"SELECT count() AS n FROM ({inner})", params)
        n = int((row or {}).get("n") or 0)
        if n:
            await self._ch.execute(
                f"INSERT INTO {MEMBERS_TABLE} SELECT * REPLACE "
                f"(now() AS tombstoned_at, {{v:UInt64}} AS version) FROM ({inner})",
                params,
            )
        return n

    async def publish_gaps(
        self,
        org: str,
        ns: str,
        store: str,
        paths: list[str],
        served: str,
        remap: Remap | None = None,
        tables: list[str] | None = None,
    ) -> dict[str, int]:
        """What is still unpublished on `paths`, read with sequential consistency: the
        member's live rows the store lacks in any of `tables` (the served table alone
        when none are named), its live chunks no live member row names, and the live
        member rows naming a chunk it no longer holds. All three are 0 once a publish has
        run on a member nothing else is writing."""
        params: dict[str, Any] = {
            "org": org,
            "ns": ns,
            "store": store,
            "paths": paths,
            **_remap_params(remap),
        }
        source = _own_source(served, remap)
        own = f"SELECT path, chunk_id FROM {source} WHERE {_OWN_LIVE}"
        named = f"SELECT path, chunk_id {_MEMBER_LIVE}"

        def lacks(table: str) -> str:
            return (
                f"SELECT embedding_model, path, chunk_id FROM {_own_source(table, remap)}"
                f" WHERE {_OWN_LIVE} AND (embedding_model, path, chunk_id) NOT IN"
                f" (SELECT embedding_model, path, chunk_id FROM {table} FINAL WHERE {_STORE_LIVE})"
            )

        sqls = {f"store_lacks:{t}": lacks(t) for t in dict.fromkeys(tables or [served])}
        sqls |= {"unnamed": f"{own} EXCEPT {named}", "stale": f"{named} EXCEPT {own}"}
        out: dict[str, int] = {"store_lacks": 0, "unnamed": 0, "stale": 0}
        with sequential_reads():
            for key, sql in sqls.items():
                row = await self._ch.query_one(f"SELECT count() AS n FROM ({sql})", params)
                n = int((row or {}).get("n") or 0)
                out["store_lacks" if key.startswith("store_lacks:") else key] += n
        return out
