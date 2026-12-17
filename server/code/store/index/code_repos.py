"""Statements over loom.code_repos, the self-service repository registry: the rows the
snapshot is read from, a namespace's row, whether a namespace or which namespaces of an
org are repositories, the count an org's cap is checked against, a new version row, and
the deactivation that mirrors a row with `active = false`; and over loom.code_stores,
the registry of multi-branch repositories and their members.
"""

from __future__ import annotations

import time
from typing import Any

from server.code.domain.index.stores import MEMBERS_TABLE
from server.code.store.index.base import CodeRepoBase
from server.core.ch import sequential_reads


class CodeReposMixin(CodeRepoBase):
    """The self-service repository registry."""

    async def registry_rows(self) -> list[dict[str, Any]]:
        """The rows the registry snapshot is read from, in one statement: every active
        row, the columns a `RepoConfig` is built from, and the removed page rows (a branch
        a member added, or an operator entry a maintainer retired), which an operator
        entry is never listed for (`repos._with_registry`)."""
        rows: list[dict[str, Any]] = await self._ch.query_all(
            """
            -- A removed row's repository, remote, branch, paths, token, git proxy
            -- identity and base namespace read empty.
            SELECT org, namespace, if(active, repo, '') AS repo,
                   if(active, git_remote, '') AS git_remote,
                   if(active, git_branch, '') AS git_branch,
                   if(active, path_prefixes, []) AS path_prefixes,
                   if(active, exclude, []) AS exclude,
                   if(active, embed_exclude, []) AS embed_exclude,
                   toString(classification) AS classification,
                   toString(join_policy) AS join_policy,
                   if(active, github_token_enc, '') AS github_token_enc,
                   if(active, git_proxy_identity, '') AS git_proxy_identity,
                   if(active, base_namespace, '') AS base_namespace,
                   exclude_generated, toString(scip_producer) AS scip_producer,
                   if(active, toString(forge), '') AS forge,
                   if(active, depends_on, []) AS depends_on,
                   if(active, scip_extra_producers, []) AS scip_extra_producers,
                   if(active, scip_ts_projects, []) AS scip_ts_projects,
                   include_contrib, if(active, include_contrib_paths, []) AS include_contrib_paths,
                   ignore_file, store_member, row_kind, active
            FROM loom.code_repos FINAL
            WHERE active OR row_kind = 'page'
            ORDER BY org, namespace
            """
        )
        return rows

    async def own_rows_in_step(self, org: str, ns: str) -> bool:
        """Whether what `ns` reads from the chunk rows of its own namespace is what its
        member rows name: the live (path, content hash, lines, kind, doc lines, commit) of
        one are the live ones of the other, by set. The chunk id is no part of it: a member's reads
        show the content and its lines, and a branch brought into a store by the upgrade
        backfill keeps ids of its own while its member rows name the store's."""
        cols = "path, content_hash, start_line, end_line, kind, doc_lines, indexed_commit"
        own = (
            f"SELECT DISTINCT {cols} FROM loom.code_chunks FINAL WHERE org = {{org:String}} "
            "AND namespace = {ns:String} AND tombstoned_at IS NULL"
        )
        named = (
            f"SELECT DISTINCT {cols} FROM {MEMBERS_TABLE} FINAL WHERE org = {{org:String}} "
            "AND namespace = {ns:String} AND tombstoned_at IS NULL"
        )
        with sequential_reads():
            row = await self._ch.query_one(
                f"SELECT (SELECT count() FROM ({own} EXCEPT DISTINCT {named})) AS own_only, "
                f"(SELECT count() FROM ({named} EXCEPT DISTINCT {own})) AS named_only",
                {"org": org, "ns": ns},
            )
        return row is not None and not int(row["own_only"]) and not int(row["named_only"])

    async def active_code_repo_count(self, org: str) -> int:
        row = await self._ch.query_one(
            # An operator entry's access row is not a repository the org added.
            "SELECT count() AS n FROM loom.code_repos FINAL"
            " WHERE org = {org:String} AND active AND row_kind != 'access'",
            params={"org": org},
        )
        return int((row or {}).get("n") or 0)

    async def code_repo_row(self, org: str, ns: str) -> dict[str, Any] | None:
        """The namespace's registry row, every column (a new version mirrors it whole)."""
        row: dict[str, Any] | None = await self._ch.query_one(
            "SELECT * FROM loom.code_repos FINAL "
            "WHERE org = {org:String} AND namespace = {ns:String}",
            {"org": org, "ns": ns},
        )
        return row

    async def is_registered_repository(self, org: str, ns: str) -> bool:
        """Whether the namespace holds an active registry row that is not a maintainer's
        access row, one point read. An access row refines an operator entry and names no
        repository of its own: once the entry is gone, the configured entries drop it too
        (`repos._with_registry`), so `code_entry` names none."""
        row: dict[str, Any] | None = await self._ch.query_one(
            "SELECT active, row_kind FROM loom.code_repos FINAL "
            "WHERE org = {org:String} AND namespace = {ns:String} LIMIT 1",
            {"org": org, "ns": ns},
        )
        return bool(row and row.get("active") and row.get("row_kind") != "access")

    async def registered_repository_namespaces(self, org: str) -> frozenset[str]:
        """The namespaces of `org` that `is_registered_repository` answers True for, in
        one statement. No LIMIT: a namespace a cut list left out would read as no
        repository. It reads every registry row of the org, removed repositories and
        access rows included; the org's repository cap (`code_self_service_max_repos`)
        bounds only the list it returns."""
        rows: list[dict[str, Any]] = await self._ch.query_all(
            "SELECT namespace FROM loom.code_repos FINAL"
            " WHERE org = {org:String} AND active AND row_kind != 'access'",
            {"org": org},
        )
        return frozenset(str(r["namespace"]) for r in rows)

    async def insert_code_repo_row(self, row: dict[str, Any]) -> None:
        await self._ch.insert("loom.code_repos", [row])

    async def set_store_member_flag(self, org: str, ns: str, flag: bool) -> bool:
        """The active row → a new version with `store_member` set to `flag`, every other
        column mirrored; False when the namespace has no active row (an operator entry
        never carries the flag). Filtered in a subquery, as `deactivate_code_repo`."""
        row = await self._ch.query_one(
            """
            SELECT count() AS n FROM loom.code_repos FINAL
            WHERE org = {org:String} AND namespace = {ns:String} AND active
            """,
            {"org": org, "ns": ns},
        )
        if not row or not int(row.get("n") or 0):
            return False
        await self._ch.execute(
            """
            INSERT INTO loom.code_repos
            SELECT * REPLACE ({flag:UInt8} AS store_member, now() AS updated_at,
                              toUInt64({v:UInt64}) AS version)
            FROM (
                SELECT * FROM loom.code_repos FINAL
                WHERE org = {org:String} AND namespace = {ns:String} AND active
            )
            """,
            {"org": org, "ns": ns, "flag": int(flag), "v": time.time_ns()},
        )
        return True

    async def deactivate_code_repo(self, org: str, ns: str) -> bool:
        """The active row → a new version with `active = false`, every column mirrored
        (RMT); False when the namespace has no active row. The live row is filtered in a
        subquery: a REPLACE alias is visible to the WHERE of its own SELECT, so
        `... REPLACE (false AS active) ... WHERE active` would test `false` and write
        nothing."""
        row = await self._ch.query_one(
            """
            SELECT count() AS n FROM loom.code_repos FINAL
            WHERE org = {org:String} AND namespace = {ns:String} AND active
            """,
            {"org": org, "ns": ns},
        )
        if not row or not int(row.get("n") or 0):
            return False
        await self._ch.execute(
            """
            INSERT INTO loom.code_repos
            SELECT * REPLACE (false AS active, now() AS updated_at, toUInt64({v:UInt64}) AS version)
            FROM (
                SELECT * FROM loom.code_repos FINAL
                WHERE org = {org:String} AND namespace = {ns:String} AND active
            )
            """,
            {"org": org, "ns": ns, "v": time.time_ns()},
        )
        return True
