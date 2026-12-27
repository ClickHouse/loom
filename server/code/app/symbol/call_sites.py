"""Check which invocation a compiler correction describes before following a caller."""

from __future__ import annotations

import re
from collections import defaultdict
from typing import Any

from server.code.domain.anchor import bare_name
from server.code.store.index import CodeRepo
from server.code.store.index.symbol_rank import call_ranges
from server.core.errors import BackendUnavailableError, OverloadedError
from server.observability import degradations

_Row = dict[str, Any]


def _method(target: str) -> tuple[str, str, str] | None:
    """The two member spellings are module::Type.method and module::Type::method."""
    prefix, sep, last = target.rpartition("::")
    if not sep:
        return None
    if "." in last:
        module, (owner, _, member) = prefix, last.rpartition(".")
    else:
        module, _, owner = prefix.rpartition("::")
        member = last
    if not module or not owner.isidentifier() or not member.isidentifier():
        return None
    return module, owner, member


def _redirected(row: _Row, peers: list[_Row], frontier: set[str]) -> bool:
    """Require every invocation in the parser row to resolve to one other receiver."""
    target = _method(row["to_qualified_name"])
    if not target:
        return False
    wanted = call_ranges(row)
    covered: set[tuple[int, int]] = set()
    targets = set()
    for peer in peers:
        observed = call_ranges(peer)
        if not observed:
            if bare_name(peer["to_qualified_name"]) == target[2]:
                return False
            continue
        overlap = observed & wanted
        if not overlap:
            continue
        other = _method(peer["to_qualified_name"])
        if (
            not other
            or other[0] != target[0]
            or other[1] == target[1]
            or other[2] != target[2]
            or peer.get("indexed_commit") != row["indexed_commit"]
            or peer["from_qualified_name"].replace("::", ".")
            != row["from_qualified_name"].replace("::", ".")
            or not peer.get("to_symbol_id")
            or peer["to_symbol_id"] in frontier
            or peer["confidence"] != 1.0
        ):
            return False
        targets.add((peer["from_symbol_id"], peer["to_symbol_id"], other))
        covered.update(overlap)
    return len(targets) == 1 and covered == wanted


async def reconcile_callers(
    repo: CodeRepo, org: str, ns: str, rows: list[_Row], incoming: list[str]
) -> list[_Row]:
    """An inbound id filter can hide a compiler edge to a different receiver."""
    candidates = {
        i: r
        for i, r in enumerate(rows)
        if r["tier"] == "treesitter"
        and r["edge_kind"] == "calls"
        and r["line"] > 0
        and r["from_qualified_name"]
        and _method(r["to_qualified_name"])
        and re.fullmatch("[0-9a-f]{40}", r.get("indexed_commit") or "")
        and call_ranges(r)
    }
    if not candidates:
        return rows
    sites = sorted({(r["path"], r["line"]) for r in candidates.values()})
    ids = set(incoming)
    peers: dict[tuple[str, int], list[_Row]] = defaultdict(list)
    try:
        for peer in await repo.compiler_calls_at_sites(org, ns, sites):
            if peer["tier"] == "scip" and peer["edge_kind"] == "calls":
                peers[peer["path"], peer["line"]].append(peer)
        blocked = {
            i: r["path"]
            for i, r in candidates.items()
            if _redirected(r, peers[r["path"], r["line"]], ids)
        }
        if not blocked:
            return rows
        stale = await repo.scip_stale_paths(org, ns, sorted(set(blocked.values())))
    except (TimeoutError, BackendUnavailableError, OverloadedError) as exc:
        degradations.partial("code_index", "caller_site_check_unavailable", exc)
        return rows
    return [r for i, r in enumerate(rows) if i not in blocked or blocked[i] in stale]
