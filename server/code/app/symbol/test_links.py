"""The tests the index links to a set of touched definitions, and what a coverage run
measured of each: the reverse walk through the call graph, the test files that call the
other definitions of the edited files, and the imported execution evidence.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Any

from server.code.app.coverage_freshness import measured_definitions, partition_coverage_rows
from server.code.app.symbol.edges import _GRAPH_EDGE_KINDS
from server.code.domain.index import coverage_runs as cr
from server.code.store.index import CodeRepo
from server.code.store.index import prefer_scip_edges as _prefer_scip_edges
from server.code.store.index.coverage import COVERAGE_ROW_PATHS

# A Python class call ends at the class symbol: a test that builds the object runs these.
_CONSTRUCTORS = ("__init__", "__new__")
# Coverage rows read for the executed definitions' files.
_COVERAGE_ROWS = 2000


@dataclass
class Links:
    # reverse-edge reach: {symbol_id: {qualified_name, path, hop, tier, roots, [via]}}, where
    # roots is the touched symbol ids the node reaches and via is `constructor`, `enclosing`
    # or `fixture`
    impacted: dict[str, dict[str, Any]] = field(default_factory=dict)
    # True when a hop's read hit its row limit, or the coverage rows read were cut
    capped: bool = False
    # {path, callees}: test files calling other definitions of the edited files
    neighbors: list[dict[str, Any]] = field(default_factory=list)
    # touched symbol_id -> {executed, commit, body}, for the definitions a verified run
    # measured
    measured: dict[str, dict[str, Any]] = field(default_factory=dict)
    # {test_path, roots, confidence}: test files a verified run measured executing touched
    # definitions, with the highest specificity among the map rows that say so
    coverage: list[dict[str, Any]] = field(default_factory=list)


def _seed_roots(
    touched: list[dict[str, Any]], symbol_rows: list[dict[str, Any]]
) -> tuple[dict[str, set[str]], dict[str, str]]:
    """(seed id -> the touched symbol ids it stands for, seed id -> how it stands for a
    definition it is not). Every tier's id of a touched definition seeds it. Two kinds of
    definition have no callers of their own in a call graph, so another definition's
    callers are theirs: the class of a touched `__init__` or `__new__` (`constructor`),
    and every function a touched nested function is defined in (`enclosing`)."""
    roots: dict[str, set[str]] = {}
    for r in touched:
        for sid in r.get("tier_ids") or [r["symbol_id"]]:
            roots.setdefault(str(sid), set()).add(str(r["symbol_id"]))
    own = set(roots)
    by_name: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for row in symbol_rows:
        by_name.setdefault((str(row["path"]), str(row["qualified_name"])), []).append(row)
    stands: dict[str, str] = {}

    def holder(r: dict[str, Any], owner: str) -> dict[str, Any] | None:
        """The row named `owner` that `r` is defined in: of rows that share the name (the
        arms of a conditional definition) the one whose span holds it, else the first."""
        named = by_name.get((str(r["path"]), owner), [])
        line = int(r["start_line"] or 0)
        inside = [n for n in named if int(n["start_line"] or 0) <= line <= int(n["end_line"] or 0)]
        found = inside or named
        return found[0] if found else None

    def alias(row: dict[str, Any], root: str, how: str) -> None:
        for sid in row.get("tier_ids") or [row["symbol_id"]]:
            roots.setdefault(str(sid), set()).add(root)
            if str(sid) not in own:
                stands.setdefault(str(sid), how)

    for r in touched:
        owner, _, name = str(r["qualified_name"]).rpartition("::")
        parent = holder(r, owner)
        if parent is not None and str(parent.get("kind")) == "class":
            if name in _CONSTRUCTORS:
                alias(parent, str(r["symbol_id"]), "constructor")
            continue
        while parent is not None and str(parent.get("kind")) != "class":
            alias(parent, str(r["symbol_id"]), "enclosing")
            owner = owner.rpartition("::")[0]
            parent = holder(r, owner)
    return roots, stands


async def _walk(
    repo: CodeRepo,
    org: str,
    ns: str,
    roots: dict[str, set[str]],
    stands: dict[str, str],
    *,
    depth: int,
    read_limit: int,
) -> tuple[dict[str, dict[str, Any]], bool]:
    """Reverse edges from the seeds, depth <= 3. Every reached node remembers which touched
    symbols it reaches (`roots`), so a test is credited to the definitions it links to.
    Returns (impacted, capped): capped when a hop's read hit `read_limit`."""
    roots_of = {sid: set(ids) for sid, ids in roots.items()}
    impacted: dict[str, dict[str, Any]] = {}
    frontier = list(roots)
    capped = False
    for hop in range(max(1, min(depth, 3))):
        if not frontier:
            break
        rows = await repo.edges_for_symbols(
            org,
            ns,
            frontier,
            direction="callers",
            edge_kinds=_GRAPH_EDGE_KINDS,
            limit=read_limit,
        )
        capped = capped or len(rows) >= read_limit
        nxt: list[str] = []
        for r in _prefer_scip_edges(rows):
            sid, to = str(r["from_symbol_id"]), str(r["to_symbol_id"])
            if sid in roots and sid not in impacted:
                continue  # a seed calling a seed
            if sid not in impacted:
                impacted[sid] = {
                    "qualified_name": str(r["from_qualified_name"]),
                    "path": str(r["path"]),
                    "hop": hop + 1,
                    "tier": str(r["tier"]),
                    "roots": [],
                }
                if str(r.get("edge_kind")) == "fixture_use":
                    impacted[sid]["via"] = "fixture"
                elif to in stands:
                    impacted[sid]["via"] = stands[to]
                nxt.append(sid)
            merged = roots_of.setdefault(sid, set())
            merged |= roots_of.get(to) or set()
            impacted[sid]["roots"] = sorted(merged)
        frontier = nxt
    return impacted, capped


async def _coverage(
    repo: CodeRepo, org: str, ns: str, touched: list[dict[str, Any]]
) -> tuple[dict[str, dict[str, Any]], list[dict[str, Any]], bool]:
    """(what a verified coverage run measured of each touched definition, the test files it
    measured executing them, whether the rows read were cut). The definitions' identity
    and the lines the run is read against are settled by `measured_definitions`; a test
    row also needs its own file at the run's commit."""
    measured = await measured_definitions(repo, org, ns, touched)
    executed: dict[str, list[tuple[str, list[cr.Range]]]] = {}  # path -> (symbol_id, body)
    for r in touched:
        run = measured.get(str(r["symbol_id"]))
        if run and run["executed"]:
            executed.setdefault(str(r["path"]), []).append((str(r["symbol_id"]), run["body"]))
    if not executed:
        return measured, [], False
    rows = await repo.coverage_rows_for(org, ns, list(executed), limit=_COVERAGE_ROWS)
    capped = len(executed) > COVERAGE_ROW_PATHS or len(rows) >= _COVERAGE_ROWS
    current, _ = await partition_coverage_rows(repo, org, ns, rows)
    tests: dict[str, dict[str, Any]] = {}
    for row in current:
        ranges = cr.evidence_ranges(str(row.get("evidence") or ""))
        for sid, body in executed.get(str(row.get("src_path") or ""), ()):
            if any(cr.intersects(ranges, start, end) for start, end in body):
                test = tests.setdefault(
                    str(row.get("test_path") or ""), {"roots": set(), "confidence": 0.0}
                )
                test["roots"].add(sid)
                test["confidence"] = max(test["confidence"], float(row.get("confidence") or 0.0))
    found = [
        {"test_path": tp, "roots": sorted(t["roots"]), "confidence": t["confidence"]}
        for tp, t in tests.items()
        if tp
    ]
    return measured, found, capped


def _other_definitions(
    symbol_rows: list[dict[str, Any]], roots: dict[str, set[str]]
) -> dict[str, str]:
    """Edge target id -> the definition it is an id of, for the definitions of the edited
    files the walk does not seed. A row is one definition, and one both tiers hold carries
    two ids. Ordered by path and line: the neighbour read takes the first ids."""
    out: dict[str, str] = {}
    for r in sorted(symbol_rows, key=lambda r: (str(r["path"]), int(r["start_line"] or 0))):
        for sid in r.get("tier_ids") or [r["symbol_id"]]:
            if str(sid) not in roots:
                out.setdefault(str(sid), str(r["symbol_id"]))
    return out


async def link_tests(
    repo: CodeRepo,
    org: str,
    ns: str,
    touched: list[dict[str, Any]],
    symbol_rows: list[dict[str, Any]],
    *,
    depth: int,
    read_limit: int,
    neighbors: int,
) -> Links:
    """The test links of `touched` (rows of `symbol_rows`, the definitions of the edited
    source files): the walk, at most `neighbors` file neighbours and the measured status,
    read together. A change that touches no definition (module-level lines) still has file
    neighbours."""
    if not symbol_rows:
        return Links()
    roots, stands = _seed_roots(touched, symbol_rows)
    (impacted, capped), near, (measured, coverage, cut) = await asyncio.gather(
        _walk(repo, org, ns, roots, stands, depth=depth, read_limit=read_limit),
        repo.test_files_calling(org, ns, _other_definitions(symbol_rows, roots), limit=neighbors),
        _coverage(repo, org, ns, touched),
    )
    return Links(
        impacted=impacted,
        capped=capped or cut,
        neighbors=[{"path": str(r["path"]), "callees": int(r["callees"])} for r in near],
        measured=measured,
        coverage=coverage,
    )
