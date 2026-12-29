"""Statements over loom.code_repos, the self-service repository registry: the rows the
snapshot is read from, a namespace's row, whether a namespace or which namespaces of an
org are repositories, the count an org's cap is checked against, a new version row, a
branch's inheritance decided once, and the deactivation that mirrors a row with
`active = false`. Under the Postgres authority each
reads and writes the Postgres head (`server.core.pg_code_repos`), whose ClickHouse table is
its mirror without the sealed token.
"""

from __future__ import annotations

import time
from collections.abc import Mapping, Sequence
from typing import Any

from server.code.domain.inheritance import UNDECIDED
from server.code.store.index.base import CodeRepoBase, _fenced
from server.core import governance_journal, pg, pg_code_repos
from server.core.cell_ch import WHOLE_SQL
from server.core.ch import decision_reads, own_write_reads


def _param_type(column: str) -> str:
    """The ClickHouse query-parameter type of a registry column (a LowCardinality column
    is bound as its plain type)."""
    t = pg_code_repos.TYPES[column]
    return t[len("LowCardinality(") : -1] if t.startswith("LowCardinality(") else t


class CodeReposMixin(CodeRepoBase):
    """The self-service repository registry."""

    async def registry_rows(self) -> list[dict[str, Any]]:
        """The rows the registry snapshot is read from, in one statement: every active
        row, the columns a `RepoConfig` is built from, and the removed page rows (a branch
        a member added, or an operator entry a maintainer retired), which an operator
        entry is never listed for (`repos._with_registry`). A decision statement for every
        caller: the snapshot answers the authorization gate and lists the retired
        repositories, and a host's sweeps remove what the listing leaves out."""
        if pg.enabled():
            return await pg_code_repos.registry_rows()
        with decision_reads():
            rows: list[dict[str, Any]] = await self._ch.query_all(
                """
                -- A removed row's repository, remote, branch, paths, token, git proxy
                -- identity, base namespace, content store, name stem and extra branches read empty.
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
                       if(active, content_store, '') AS content_store,
                       pinned,
                       if(active, name_stem, '') AS name_stem,
                       exclude_generated, toString(scip_producer) AS scip_producer,
                       if(active, toString(forge), '') AS forge,
                       if(active, depends_on, []) AS depends_on,
                       if(active, scip_extra_producers, []) AS scip_extra_producers,
                       if(active, scip_ts_projects, []) AS scip_ts_projects,
                       include_contrib,
                       if(active, include_contrib_paths, []) AS include_contrib_paths,
                       ignore_file, indexer, row_kind, active, inherits_trunk_access,
                       created_at, updated_at,
                       org_readable, if(active, git_extra_branches, '') AS git_extra_branches,
                       git_fetch_pr_heads, trunk
                FROM loom.code_repos FINAL
                WHERE active OR row_kind = 'page'
                ORDER BY org, namespace
                """
                # A partial snapshot could let an add register the same branch twice.
                + WHOLE_SQL
            )
        return rows

    async def active_code_repo_count(self, org: str) -> int:
        return (await self.active_code_repo_counts([org]))[org]

    async def active_code_repo_counts(self, orgs: Sequence[str]) -> dict[str, int]:
        """The active repositories of each of `orgs`, in one statement: 0 for one with
        none, and no read for no org."""
        counts = dict.fromkeys(orgs, 0)
        if not counts:
            return counts
        if pg.enabled():
            counts.update(await pg_code_repos.active_counts(list(counts)))
            return counts
        rows = await self._ch.query_all(
            # An operator entry's access row is not a repository the org added.
            "SELECT org, count() AS n FROM loom.code_repos FINAL"
            " WHERE org IN {orgs:Array(String)} AND active AND row_kind != 'access'"
            " GROUP BY org",
            params={"orgs": list(counts)},
        )
        counts.update({str(r["org"]): int(r["n"]) for r in rows})
        return counts

    async def code_repo_row(self, org: str, ns: str) -> dict[str, Any] | None:
        """The namespace's registry row, every column (a new version mirrors it whole)."""
        if pg.enabled():
            return await pg_code_repos.row(org, ns)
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
        if pg.enabled():
            return await pg_code_repos.is_registered(org, ns)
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
        if pg.enabled():
            return await pg_code_repos.registered_namespaces(org)
        rows: list[dict[str, Any]] = await self._ch.query_all(
            "SELECT namespace FROM loom.code_repos FINAL"
            " WHERE org = {org:String} AND active AND row_kind != 'access'",
            {"org": org},
        )
        return frozenset(str(r["namespace"]) for r in rows)

    async def content_store_of(self, org: str, ns: str) -> str:
        """The store the active registry row of `ns` names, '' for none, read now."""
        if pg.enabled():
            row = await pg_code_repos.row(org, ns)
        else:
            row = await self._ch.query_one(
                "SELECT content_store, active FROM loom.code_repos FINAL"
                " WHERE org = {org:String} AND namespace = {ns:String}",
                {"org": org, "ns": ns},
            )
        return str(row["content_store"] or "") if row and row["active"] else ""

    async def insert_code_repo_row(self, row: dict[str, Any]) -> None:
        """Write a new version row. Under Postgres a row the head cannot store is refused
        before the governance journal reads or records anything. An operation that holds an
        entry's lease sends no attempt once it is lost (`base.write_fence`)."""
        if pg.enabled():
            pg_code_repos.refuse(row)

        async def write() -> None:
            with _fenced():
                if pg.enabled():
                    await pg_code_repos.put(row)
                else:
                    await self._ch.insert("loom.code_repos", [row])

        await governance_journal.governed_write("loom.code_repos", [row], write)

    async def decide_inheritance(self, row: Mapping[str, Any], value: int) -> bool:
        """`row`, a namespace's registry row read undecided, written again with
        `inherits_trunk_access` set to `value` under a new `version`, every other column
        as stored, `updated_at` among them: the registrar orders it against the directory
        row's to tell which row holds the newer access, and a decision changes no access.
        False when the namespace holds no undecided row by then, which writes nothing and
        records no widening.
        The caller holds the account claim every writer of the whole row holds
        (`account_change`) and read `row` under it with sequential reads, so the journal
        compares that row."""
        org, ns = str(row["org"]), str(row["namespace"])
        return await governance_journal.governed_write(
            "loom.code_repos",
            [{"org": org, "namespace": ns}],
            lambda: self._decide_inheritance(org, ns, value),
            stored=[row],
            sets={"inherits_trunk_access": value},
            wrote=bool,
        )

    async def _decide_inheritance(self, org: str, ns: str, value: int) -> bool:
        if pg.enabled():
            return await pg_code_repos.decide_inheritance(org, ns, value)
        params = {"org": org, "ns": ns, "undecided": UNDECIDED, "value": value, "v": time.time_ns()}
        # Filtered in a subquery: a REPLACE alias is visible to the WHERE of its own
        # SELECT, which would then test the new value.
        await self._ch.execute(
            """
            INSERT INTO loom.code_repos
            SELECT * REPLACE (toUInt8({value:UInt8}) AS inherits_trunk_access,
                              toUInt64({v:UInt64}) AS version)
            FROM (
                SELECT * FROM loom.code_repos FINAL
                WHERE org = {org:String} AND namespace = {ns:String}
                  AND inherits_trunk_access = {undecided:UInt8}
            )
            """,
            params,
        )
        # The insert answers no row count, and a retry of it lands once: it wrote when its
        # version is there.
        with own_write_reads():
            landed = await self._ch.query_one(
                """
                SELECT count() AS n FROM loom.code_repos
                WHERE org = {org:String} AND namespace = {ns:String} AND version = {v:UInt64}
                """,
                params,
            )
        return bool(landed and int(landed.get("n") or 0))

    async def change_code_repo_fields(
        self, row: Mapping[str, Any], changes: Mapping[str, Any]
    ) -> bool:
        """`changes` (column -> value) written onto `row`, an active repository's registry
        row read under the account claim every writer of the whole row holds
        (`account_change`) with sequential reads, every other column as stored,
        `updated_at` among them: the registrar orders it against the directory row's
        (`decide_inheritance`), and these changes set no classification or join rule. False
        when the namespace holds no row of that version by then (it changed, or was removed,
        since `row` was read). A stale write leaves the registry unchanged and records no
        widening. The journal records restrictions before the write. Under Postgres the
        head refuses values it cannot store before the journal reads or records anything."""
        org, ns = str(row["org"]), str(row["namespace"])
        if pg.enabled():
            pg_code_repos.refuse({"org": org, "namespace": ns, **changes})
        return await governance_journal.governed_write(
            "loom.code_repos",
            [{"org": org, "namespace": ns}],
            lambda: self._change_fields(row, changes),
            stored=[row],
            sets={c: v for c, v in changes.items() if c != pg_code_repos.TOKEN},
            wrote=bool,
        )

    async def _change_fields(self, row: Mapping[str, Any], changes: Mapping[str, Any]) -> bool:
        org, ns, seen = str(row["org"]), str(row["namespace"]), int(row["version"])
        if pg.enabled():
            return await pg_code_repos.change_fields(org, ns, changes, version=seen)

        # The version of the namespace's active row; 0 when it has none.
        version = """
            SELECT max(version) AS v FROM loom.code_repos FINAL
            WHERE org = {org:String} AND namespace = {ns:String}
              AND active AND row_kind != 'access'
        """
        key = {"org": org, "ns": ns}
        with decision_reads():
            # Read, write, read back, under the claim: the version stored before decides
            # whether the row is still the one read, and after, the version with the values
            # written, whether the write landed (chDB's driver reports no written rows).
            # The version alone does not say: another writer's can be the same number.
            before = await self._ch.query_one(version, key)
            if int((before or {}).get("v") or 0) != seen:
                return False
            # Above the version read, so the new version wins even when this clock trails
            # the writer of `row`.
            now = max(time.time_ns(), seen + 1)
            params: dict[str, Any] = {"org": org, "ns": ns, "seen": seen, "v": now, **changes}
            replaced = ", ".join(f"{{{c}:{_param_type(c)}}} AS {c}" for c in changes)
            # The insert copies the stored row only while it is the version read, as the
            # Postgres UPDATE's `version = $3` decides. Filtered in a subquery: a REPLACE
            # alias is visible to the WHERE of its own SELECT. No deduplication token: a
            # retry selects again.
            await self._ch.execute(
                f"""
                INSERT INTO loom.code_repos
                SELECT * REPLACE ({replaced}, toUInt64({{v:UInt64}}) AS version)
                FROM (
                    SELECT * FROM loom.code_repos FINAL
                    WHERE org = {{org:String}} AND namespace = {{ns:String}}
                      AND version = {{seen:UInt64}} AND active AND row_kind != 'access'
                )
                """,
                params,
                dedup=False,
            )
            wanted = " AND ".join(f"{c} = {{{c}:{_param_type(c)}}}" for c in changes)
            landed = await self._ch.query_one(
                f"""
                SELECT count() AS n FROM loom.code_repos FINAL
                WHERE org = {{org:String}} AND namespace = {{ns:String}}
                  AND active AND row_kind != 'access' AND version = {{v:UInt64}} AND {wanted}
                """,
                params,
            )
            return bool(int((landed or {}).get("n") or 0))

    async def deactivate_code_repo(self, org: str, ns: str) -> bool:
        """The active row → a new version with `active = false`, every column but the
        fetch token mirrored (RMT); False when the namespace has no active row. The live
        row is filtered in a subquery: a REPLACE alias is visible to the WHERE of its own
        SELECT, so `... REPLACE (false AS active) ... WHERE active` would test `false` and
        write nothing. No attempt is sent once a lease the removal holds is lost, as for
        `insert_code_repo_row`."""

        async def write() -> bool:
            with _fenced():
                return await self._deactivate(org, ns)

        return await governance_journal.governed_write(
            "loom.code_repos",
            [{"org": org, "namespace": ns}],
            write,
            sets={"active": False, "github_token_enc": ""},
        )

    async def _deactivate(self, org: str, ns: str) -> bool:
        if pg.enabled():
            return await pg_code_repos.deactivate(org, ns)
        # Decision statements: a live row either one misses stays listed, while the
        # removal goes on to erase its namespace.
        with decision_reads():
            row = await self._ch.query_one(
                """
                SELECT count() AS n FROM loom.code_repos FINAL
                WHERE org = {org:String} AND namespace = {ns:String} AND active
                """,
                {"org": org, "ns": ns},
            )
            if not row or not int(row.get("n") or 0):
                return False
            # No read returns a removed row's fetch token, so the row keeps none: a sealed
            # copy would outlive the repository.
            await self._ch.execute(
                """
                INSERT INTO loom.code_repos
                SELECT * REPLACE (false AS active, '' AS github_token_enc, now() AS updated_at,
                                  toUInt64({v:UInt64}) AS version)
                FROM (
                    SELECT * FROM loom.code_repos FINAL
                    WHERE org = {org:String} AND namespace = {ns:String} AND active
                )
                """,
                {"org": org, "ns": ns, "v": time.time_ns()},
            )
        return True
