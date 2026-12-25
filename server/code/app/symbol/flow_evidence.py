"""Revalidate the definitions and complete outgoing call lists behind a returned path."""

from __future__ import annotations

from collections import defaultdict
from copy import deepcopy
from operator import itemgetter

from server.code.domain.flow import Row
from server.code.store.index import CodeRepo
from server.code.store.index.edges import EDGE_READ_IDS_MAX
from server.core.background import gather_or_cancel


class FlowEvidence:
    """Keep both tiers before joining IDs or choosing a binding at a site."""

    def __init__(self, repo: CodeRepo, org: str, ns: str) -> None:
        self.repo, self.org, self.ns = repo, org, ns
        self.definitions: dict[str, list[Row]] = defaultdict(list)
        self.calls: dict[str, list[Row]] = {}
        self.changed: set[str] = set()

    def remember_definitions(self, rows: list[Row]) -> None:
        for row in rows:
            self.definitions[row["symbol_id"]].append(row.copy())

    def remember_calls(self, ids: list[str], rows: list[Row]) -> None:
        # Each complete query orders calls the same way within a caller.
        groups: dict[str, list[Row]] = {sid: [] for sid in ids}
        for row in rows:
            groups[row["from_symbol_id"]].append(deepcopy(row))
        for sid, group in groups.items():
            if self.calls.setdefault(sid, group) != group:
                self.changed.add(sid)

    async def same_definitions(self, ids: list[str]) -> bool:
        rows = await self.repo.symbols_by_ids(self.org, self.ns, ids, collapse=False)
        saved = [row for sid in ids for row in self.definitions[sid]]
        key = itemgetter("tier", "qualified_name", "symbol_id")
        return sorted(rows, key=key) == sorted(saved, key=key)

    async def same_calls(self, ids: list[str], limit: int) -> bool:
        if not ids:
            return True
        rows = await self.repo.edges_for_symbols(
            self.org,
            self.ns,
            ids,
            direction="callees",
            edge_kinds=["calls"],
            limit=limit,
            with_revision=True,
            with_sites=True,
        )
        # One extra row detects a new competing binding beyond the old result.
        saved = [row for sid in ids for row in self.calls.get(sid, [])]
        return sorted(rows, key=itemgetter("from_symbol_id")) == saved

    async def same_freshness(self, paths: set[str], stale: set[str]) -> bool:
        if not paths:
            return True
        current = await self.repo.scip_stale_paths(self.org, self.ns, sorted(paths))
        return current == stale

    async def check(
        self,
        flow: Row,
        aliases: dict[str, str],
        checked: set[str],
        stale: set[str],
        remaining: int,
    ) -> str:
        if flow["status"] not in {"found", "same_endpoint"}:
            return ""
        symbols = {s["id"] for s in flow["symbols"]}
        owners = {hop["caller"] for hop in flow["hops"]}
        ids = sorted(symbols | {sid for sid, owner in aliases.items() if owner in symbols})
        callers = sorted(owners | {sid for sid, owner in aliases.items() if owner in owners})
        if len(ids) > EDGE_READ_IDS_MAX:
            return "node_limit"
        if self.changed.intersection(callers):
            return "index_changed"
        limit = sum(len(self.calls.get(sid, [])) for sid in callers) + 1
        if callers and limit > remaining:
            return "edge_limit"
        matches = await gather_or_cancel(
            self.same_definitions(ids),
            self.same_calls(callers, limit),
            self.same_freshness(checked, stale),
        )
        return "" if all(matches) else "index_changed"
