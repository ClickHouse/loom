"""Contract facts (loom.code_contract_facets): each file's live rows, which the per-file
key-diff compares a parse with and `tombstone_file` retires with a deleted file."""

from __future__ import annotations

from typing import Any

from server.code.store.index.base import CodeRepoBase
from server.code.store.index.sql import _batched


class ContractsMixin(CodeRepoBase):
    """Contract facts."""

    async def live_contracts_for_path(self, org: str, ns: str, path: str) -> list[dict[str, Any]]:
        """One path's live contract rows (`live_contracts_for_paths` for one path)."""
        return (await self.live_contracts_for_paths(org, ns, [path]))[path]

    async def live_contracts_for_paths(
        self, org: str, ns: str, paths: list[str]
    ) -> dict[str, list[dict[str, Any]]]:
        """The live contract rows of each path, every column (so a key-diff can mirror a
        vanished row into its tombstone), one statement per 100 paths; every requested
        path is present, with an empty list for one with no live row.

        The table is sorted by (facet_kind, name) under the namespace, so a read by path
        rides the path bloom filter. Exact mode is off: `path` is a sort-key column, so
        every version of a key carries the same path and a granule the filter skips holds
        no version of a key this read returns (the argument `GREP_FINAL_SETTINGS` makes
        for `code_chunks`)."""
        out: dict[str, list[dict[str, Any]]] = {str(p): [] for p in paths}
        for batch in _batched(sorted(out), 100):
            rows = await self._ch.query_all(
                """
                SELECT org, namespace, facet_kind, name, path, ordinal, line, confidence,
                       indexed_commit, tombstoned_at, created_at, version
                FROM loom.code_contract_facets FINAL
                WHERE org = {org:String} AND namespace = {ns:String}
                  AND path IN {paths:Array(String)} AND tombstoned_at IS NULL
                SETTINGS use_skip_indexes_if_final_exact_mode = 0
                """,
                {"org": org, "ns": ns, "paths": batch},
            )
            for r in rows:
                out.setdefault(str(r["path"]), []).append(r)
        return out
