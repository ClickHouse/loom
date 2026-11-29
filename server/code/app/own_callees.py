"""The callee rows whose target the repository defines.

The compiler tier writes a `calls` edge for every reference it resolves, so the callees
it lists for a function lead with built-ins and library methods (`builtins::getattr`,
`typing::MutableMapping::setdefault`): true edges to names the index holds no definition
of, and nowhere an agent can go. The parser tier writes an edge only when it binds the
call to a definition. The callee slice of code.search's risk block, its precomputed row
and the callees of the neighbours block all read through here.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from server.code.store.index import CodeRepo


async def own_callees(
    repo: CodeRepo, org: str, ns: str, rows: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """`rows` (callee edges of both tiers, the read's order kept) after the compiler
    preference, without the compiler rows whose target has no live definition in the
    namespace. The preference runs first: where the compiler bound a call site to a
    library, the parser's guess at the same site stays out. One keyed read per 500
    distinct compiler targets, none for rows of the parser tier alone."""
    from server.code.store.index import prefer_scip_edges
    from server.code.store.index.sql import _batched

    kept = prefer_scip_edges(rows)
    targets = list(dict.fromkeys(str(r["to_symbol_id"]) for r in kept if str(r["tier"]) == "scip"))
    defined: set[str] = set()
    for batch in _batched(targets, 500):
        defined |= {str(s["symbol_id"]) for s in await repo.symbol_spans_by_ids(org, ns, batch)}
    return [r for r in kept if str(r["tier"]) != "scip" or str(r["to_symbol_id"]) in defined]
