"""Revalidate the definitions and complete outgoing call lists behind a returned path."""

from __future__ import annotations

from collections import Counter, defaultdict
from copy import deepcopy
from operator import itemgetter

from server.code.app.symbol.edit_reads import _revision
from server.code.app.symbol.resolve import definition_key
from server.code.domain.flow import MAX_HOPS, MAX_NODES, Row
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

    async def definition_stop(self, ids: list[str]) -> str:
        # A new compiler binding can introduce an ID the original walk never saw.
        # Re-read by file and compare membership at each selected span.
        selected = [row for sid in ids for row in self.definitions[sid]]
        paths = sorted({r["path"] for r in selected})
        if not paths or len(paths) > MAX_HOPS + 1:
            return "node_limit"
        limit = MAX_NODES * (MAX_HOPS + 1)
        rows = await self.repo.functions_for_paths(
            self.org,
            self.ns,
            paths,
            collapse=False,
            with_revision=True,
            limit=limit,
        )
        if len(rows) >= limit:
            return "node_limit"

        spans: dict[tuple[str, str], list[tuple[int, int]]] = defaultdict(list)
        for r in selected:
            spans[r["path"], definition_key(r)].append((r["start_line"], r["end_line"]))

        def members(batch: list[Row]) -> Counter[tuple[object, ...]]:
            return Counter(
                (
                    r["symbol_id"],
                    r["tier"],
                    r["qualified_name"],
                    r["kind"],
                    r["path"],
                    r["start_line"],
                    r["end_line"],
                    r.get("signature"),
                    _revision(r),
                )
                for r in batch
                if any(
                    r["start_line"] <= end and start <= r["end_line"]
                    for start, end in spans.get((r["path"], definition_key(r)), ())
                )
            )

        held = [r for group in self.definitions.values() for r in group]
        return "" if members(rows) == members(held) else "index_changed"

    async def calls_stop(self, ids: list[str], limit: int) -> str:
        if not ids:
            return ""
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
        return "" if sorted(rows, key=itemgetter("from_symbol_id")) == saved else "index_changed"

    async def freshness_stop(self, paths: set[str], stale: set[str]) -> str:
        if not paths:
            return ""
        current = await self.repo.scip_stale_paths(self.org, self.ns, sorted(paths))
        return "" if current == stale else "index_changed"

    async def check(
        self,
        flow: Row,
        aliases: dict[str, str],
        checked: set[str],
        stale: set[str],
        remaining: int,
    ) -> str:
        if flow.get("status") not in {"found", "same_endpoint"}:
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
        stops = await gather_or_cancel(
            self.definition_stop(ids),
            self.calls_stop(callers, limit),
            self.freshness_stop(checked, stale),
        )
        return next((s for s in stops if s), "")
