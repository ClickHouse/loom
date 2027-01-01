"""Optional relevance from calls among the definitions a question names."""

from __future__ import annotations

import asyncio
import re
import time
from collections import Counter
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass, field
from itertools import pairwise
from typing import Any, Literal

from starlette.exceptions import HTTPException

from server.code.api.models_common import _safe_path
from server.code.app import fan_in, shipments
from server.code.app.index.denylist import default_denylist, denylist_for, takes_path
from server.code.app.search.priors import (
    _QUERY_STOPWORDS,
    asks_for_tests,
    is_generated_file,
    query_names_file,
)
from server.code.app.search.state import _SearchState
from server.code.app.spans import code_span
from server.code.app.symbol.resolve import _indexed_commit
from server.code.domain.connectivity import (
    Neighborhood,
    blend,
    connections,
    personalized,
    support,
    unique_interior,
)
from server.code.domain.extract import bounded_parse
from server.code.domain.extract.tokenize import _subtokens, code_tokens
from server.code.domain.index.compiler_tiers import TIERS, owns_path
from server.code.domain.index.graph_stamp import STAMP_KEYS
from server.code.domain.index.repos import repo_for_namespace
from server.code.domain.index.state import REPAIR_KEYS, IndexState
from server.code.domain.index.test_gate import is_test_path
from server.code.domain.units import CodeUnit, unit_from_chunk
from server.code.store.index import CodeRepo
from server.core import ch
from server.core.background import gather_or_cancel
from server.core.errors import BackendUnavailableError, LoomServerError, OverloadedError
from server.observability import degradations

_Row = dict[str, Any]
_Order = tuple[list[CodeUnit], frozenset[str]]
_Build = Callable[[IndexState], Awaitable[_Order]]
# Bounds on one query's connection walk. Past one the walk starts from fewer seeds, ranks
# on sampled neighbors or keeps the baseline ranking, so none is a capacity to raise.
_MAX_SEEDS = 8  # not a setting: a bound on one query's walk, the same on every deployment
_MAX_NODES = 256  # not a setting: the same bound, in definitions
_MAX_SITES = 1024  # not a setting: the same bound, in call sites read
_MAX_NEIGHBORS = 32  # not a setting: the same bound, in calls of one definition
_MAX_READS = 16  # not a setting: the same bound, in read attempts
_MAX_SECONDS = 0.15  # not a setting: the same bound, in time
# The named call verifies the source and revision of each definition after following it.
_HELPER_SECONDS = 0.35  # not a setting: one short path, including source verification
_PAGE_RESERVE_MS = 50  # not a setting: the time the page needs after the walk


# Why a walk stopped short, in Loom's own words: the result's `connectivity_gap` quotes
# it, so `_bounded_ranking` reads `_Gap.reason`, never `str(exc)`.
_GapReason = Literal[
    "deadline",
    "edge limit",
    "incomplete graph",
    "index changed",
    "node limit",
    "repair pending",
    "read limit",
    "stale call",
    "stale compiler index",
    "stale definition",
    "stale seed",
    "unknown index head",
    "unavailable",
]


class _Gap(Exception):
    """The walk cannot establish a complete neighborhood; `reason` says why."""

    def __init__(self, reason: _GapReason) -> None:
        super().__init__(reason)
        self.reason: _GapReason = reason


def _eligible(org: str, ns: str, prefix: str, query: str) -> Callable[[str], bool]:
    entry = repo_for_namespace(org, ns)
    prefixes = entry.path_prefixes if entry else ()
    denylist = denylist_for(entry) if entry else default_denylist()
    tests = asks_for_tests(query)
    generated = "generated" in code_tokens(query)

    def allowed(path: str) -> bool:
        return (
            _safe_path(path)
            and path.startswith(prefix)
            and takes_path(prefixes, denylist, path, declared=generated)
            and (tests or not is_test_path(path))
            and (generated or not is_generated_file(path))
        )

    return allowed


def _leaf(name: str) -> str:
    return name.rsplit("::", 1)[-1].rsplit(".", 1)[-1]


def _named_skeletons(
    query: str,
    whole: set[str],
    ranked: list[CodeUnit],
    ids: dict[str, str],
    allowed: Callable[[str], bool],
) -> set[str]:
    # A skeleton can represent a type, a constant or a macro. Prefer the literal
    # spelling to a phrase, then use the fused order to break ties.
    hits: dict[str, tuple[bool, str]] = {}
    for unit in ranked[:_MAX_SEEDS]:
        if unit.kind != "class_skeleton" or unit.unit_id not in ids or not allowed(unit.path):
            continue
        name = _leaf(unit.symbol)
        if len(name.replace("_", "")) > len(query):
            continue
        parts = _subtokens(name)
        if len(parts) < 2 or "".join(parts) != name.replace("_", ""):
            continue
        phrase = r"\s*".join(map(re.escape, parts))
        literal = name.lower() in whole
        if literal or re.search(rf"\b{phrase}\b", query, re.IGNORECASE):
            key = "".join(parts).lower()
            if key not in hits or literal and not hits[key][0]:
                hits[key] = literal, unit.unit_id
    return {uid for _, uid in hits.values()}


def _roots(
    query: str, ranked: list[CodeUnit], ids: dict[str, str], allowed: Callable[[str], bool]
) -> tuple[dict[str, CodeUnit], set[str], bool]:
    # A compound identifier contributes one concept, even when several definitions
    # match its parts. Two overloads of a spelling cannot start a walk.
    terms = [word for word in re.findall(r"[A-Za-z_]\w+", query) if len(word) >= 3]
    # A subtoken can belong to several terms. An exact match may have already
    # claimed one of them when a partial name needs the other.
    concepts: dict[str, list[str]] = {}
    for word in sorted(set(terms), key=lambda w: (len(w), w)):
        for token in code_tokens(word):
            if token not in _QUERY_STOPWORDS:
                concepts.setdefault(token, []).append(word.lower())
    whole = {word.lower() for word in terms}
    exact = _named_skeletons(query, whole, ranked, ids, allowed)
    used: set[str] = set()
    names: set[str] = set()
    seeds: dict[str, CodeUnit] = {}
    # Reserve an explicit name before a leading partial match can spend its concept.
    literal: list[tuple[str, str, CodeUnit]] = []
    partial: list[tuple[str, str, CodeUnit]] = []
    for unit in ranked:
        name = _leaf(unit.symbol)
        named = name.lower() in whole
        sid = ids.get(unit.unit_id)
        if sid and unit.kind == "function":
            (literal if named else partial).append((name, sid, unit))
    for name, sid, unit in literal + partial:
        if len(used) == len(whole):
            break
        if sid in seeds or name.lower() in names or not allowed(unit.path):
            continue
        concept = (
            name.lower()
            if name.lower() in whole
            else next(
                (
                    term
                    for token in code_tokens(name)
                    for term in concepts.get(token, [])
                    if term not in used
                ),
                "",
            )
        )
        if concept and concept not in used:
            # A full batch is partial only if another eligible concept was omitted.
            if len(seeds) == _MAX_SEEDS:
                return seeds, exact, True
            seeds[sid] = unit
            # A prose word can also name unrelated classes, methods and test fixtures.
            # Only the selected whole-name match earns a slot for this concept.
            if name.lower() in whole:
                exact.add(unit.unit_id)
            else:
                # A shared part cannot establish a second match, even when two
                # different identifiers in the question both contain it.
                for token in code_tokens(name):
                    concepts.pop(token, None)
            used.add(concept)
            names.add(name.lower())
    return seeds, exact, False


async def _edges(
    repo: CodeRepo,
    org: str,
    ns: str,
    frontier: list[str],
    remaining: int,
    *,
    sampled: set[str] | None = None,
) -> list[_Row]:
    per_symbol = _MAX_NEIGHBORS + 1

    async def fetch(direction: str, key: str, room: int) -> list[_Row]:
        # One spare site makes a truncated read distinguishable from a complete one.
        batch = await repo.edges_for_symbols(
            org,
            ns,
            frontier,
            direction=direction,
            edge_kinds=["calls"],
            with_revision=True,
            min_confidence=0.8,
            per_match=per_symbol,
            limit=room + 1,
        )
        if len(batch) > room:
            raise _Gap("edge limit")
        # Keep the seed reads complete. On the last hop the store's stable
        # ordering bounds each hub separately, so even its sample can be checked.
        for sid, count in Counter(r[key] for r in batch).items():
            if count > _MAX_NEIGHBORS:
                if sampled is None:
                    raise _Gap("edge limit")
                sampled.add(sid)
        return batch

    # Only overlap reads when even both per-symbol limits fit. On a wide
    # frontier the first read decides how much room remains for the second.
    if len(frontier) * per_symbol * 2 <= remaining:
        room = len(frontier) * per_symbol
        incoming, outgoing = await gather_or_cancel(
            fetch("callers", "to_symbol_id", room),
            fetch("callees", "from_symbol_id", room),
        )
    else:
        incoming = await fetch("callers", "to_symbol_id", remaining)
        outgoing = await fetch("callees", "from_symbol_id", remaining - len(incoming))
    return incoming + outgoing


async def _definitions(
    repo: CodeRepo, org: str, ns: str, ids: list[str], allowed: Callable[[str], bool]
) -> dict[str, _Row]:
    # A compiler row can be a point. Require the parser's owning extent for either tier.
    rows = await repo.symbol_spans_by_ids(org, ns, ids, source_only=True)
    counts = Counter(r["symbol_id"] for r in rows)
    return {r["symbol_id"]: r for r in rows if counts[r["symbol_id"]] == 1 and allowed(r["path"])}


async def _verify_files(
    repo: CodeRepo, org: str, ns: str, nodes: dict[str, _Row]
) -> dict[str, _Row]:
    # Both hops can land in the same file. Check every extent against one live
    # row for that path, including definitions that sampling removed from the graph.
    files = await repo.file_rows_for_paths(org, ns, sorted({r["path"] for r in nodes.values()}))
    for row in nodes.values():
        file = files.get(row["path"])
        if (
            not file
            or file["index_error"]
            or not file["indexed_commit"]
            or _indexed_commit(row["extent_commit"]) != file["indexed_commit"]
            or not 1 <= row["start_line"] <= row["end_line"] <= file["loc"]
        ):
            raise _Gap("stale definition")
    return files


@dataclass
class _RouteEvidence:
    request: DirectedRequest
    pin: IndexState
    compiler_seen: bool = False
    outgoing: set[str] = field(default_factory=set)
    skipped: set[tuple[str, str]] = field(default_factory=set)
    sites: dict[tuple[str, int, str], dict[str, set[str]]] = field(default_factory=dict)

    def conflicts(
        self, route: tuple[str, ...], calls: dict[tuple[str, str], str], nodes: dict[str, _Row]
    ) -> bool:
        hops = dict(pairwise(route))
        # An inbound read selects one target. It cannot show that the compiler
        # bound the same call to a different definition.
        for owner, target in hops.items():
            if owner in self.outgoing or calls[owner, target] == "scip":
                continue
            if self.compiler_seen or any(
                self.pin.get(t.watermark_key, {}).get("value")
                and owns_path(t.producer, nodes[owner]["path"])
                for t in TIERS
            ):
                return True
        # A line can call several functions. For one bare name the tiers must
        # agree on the set of targets if the route uses any of them.
        for (owner, _, _), tiers in self.sites.items():
            if owner in hops and len(tiers) == 2:
                parser, compiler = tiers["treesitter"], tiers["scip"]
                if parser != compiler and hops[owner] in parser | compiler:
                    return True
        return False


def _record(
    rows: list[_Row],
    nodes: dict[str, _Row],
    calls: dict[tuple[str, str], str],
    evidence: _RouteEvidence | None,
) -> None:
    for edge in rows:
        u, v = edge["from_symbol_id"], edge["to_symbol_id"]
        if u == v and evidence is None:
            continue
        owner, target = nodes.get(u), nodes.get(v)
        tier = edge["tier"]
        if (
            owner is None
            or target is None
            or tier not in {"treesitter", "scip"}
            or edge["edge_kind"] != "calls"
            or edge["confidence"] < 0.8
            or edge["path"] != owner["path"]
            or edge["from_qualified_name"] != owner["qualified_name"]
            or edge["to_qualified_name"] != target["qualified_name"]
            or not owner["start_line"] <= edge["line"] <= owner["end_line"]
        ):
            if evidence is not None and u != v:
                evidence.skipped.add((u, v))
            continue
        if _indexed_commit(edge["indexed_commit"]) != _indexed_commit(owner["extent_commit"]):
            if u == v:
                continue
            raise _Gap("stale call")
        if evidence is not None:
            site = (u, edge["line"], _leaf(target["qualified_name"]))
            evidence.sites.setdefault(site, {}).setdefault(tier, set()).add(v)
        # A recursive call can contradict the parser at this site but adds no link.
        if u != v and (tier == "scip" or (u, v) not in calls):
            calls[u, v] = tier


async def _walk(
    repo: CodeRepo,
    org: str,
    ns: str,
    seeds: dict[str, CodeUnit],
    allowed: Callable[[str], bool],
    evidence: _RouteEvidence | None,
) -> tuple[dict[str, _Row], dict[tuple[str, str], str], Neighborhood]:
    frontier = list(seeds)
    nodes: dict[str, _Row] = {}
    calls: dict[tuple[str, str], str] = {}
    seen: set[str] = set()
    remaining = _MAX_SITES
    sampled: set[str] = set()
    for hop in range(2):
        rows = await _edges(repo, org, ns, frontier, remaining, sampled=sampled if hop else None)
        if evidence is not None:
            evidence.outgoing.update(frontier)
            # Even a recursive call excluded from the graph reveals a mixed index.
            evidence.compiler_seen |= any(e["tier"] == "scip" for e in rows)
        remaining -= len(rows)
        # An absent, ambiguous or out-of-scope symbol counts toward the node
        # limit but cannot become a candidate on a second read of this walk.
        new = set(frontier) | {
            e[k] for e in rows for k in ("from_symbol_id", "to_symbol_id") if e[k]
        }
        new -= seen
        seen.update(new)
        if len(seen) > _MAX_NODES:
            raise _Gap("node limit")
        if new:
            nodes.update(await _definitions(repo, org, ns, sorted(new), allowed))
        try:
            _record(rows, nodes, calls, evidence)
        except _Gap:
            # A revision mismatch can mean the owner itself is stale.
            # Check it against the file before attributing the gap to a call.
            await _verify_files(repo, org, ns, nodes)
            raise
        graph = connections(list(seeds), calls, limit=_MAX_NEIGHBORS)
        # Several sites may describe one neighbor. A cut still needs disclosure.
        graph.partial |= bool(sampled)
        frontier = sorted(new.intersection(graph.adjacent) - seeds.keys())
        if not frontier:
            break
    await _verify_files(repo, org, ns, nodes)
    compiler = sorted(
        {nodes[sid]["path"] for pair, tier in calls.items() if tier == "scip" for sid in pair}
    )
    if compiler and await repo.scip_stale_paths(org, ns, compiler):
        raise _Gap("stale compiler index")
    if graph.partial:
        calls = {
            pair: tier for pair, tier in calls.items() if pair[1] in graph.adjacent.get(pair[0], {})
        }
    return nodes, calls, graph


async def _decorated_starts(
    repo: CodeRepo,
    org: str,
    ns: str,
    model: str,
    nodes: dict[str, _Row],
    units: Iterable[tuple[str, CodeUnit]],
) -> None:
    """Confirm an earlier chunk start without changing the parser's call-site extent."""
    keys: dict[tuple[str, str, int], _Row] = {}
    for sid, unit in units:
        node = nodes.get(sid)
        if (
            node
            and unit.kind == "function"
            and unit.path.lower().endswith((".py", ".pyi", ".pyw"))
            and node["path"] == unit.path
            and node["qualified_name"] == unit.symbol
            and 0 < unit.start_line < node["start_line"] <= unit.end_line <= node["end_line"]
        ):
            keys[unit.path, sid, node["start_line"]] = node
    if keys:
        # The chunker attaches decorators to the function by syntax. A matching name
        # on the next line alone cannot distinguish a moved definition.
        starts = await repo.function_chunk_starts(
            org,
            ns,
            model,
            list(keys),
            revisions={
                path: _indexed_commit(node["extent_commit"]) for (path, _, _), node in keys.items()
            },
        )
        for key, node in keys.items():
            if 0 < (start := starts.get(key, 0)) < node["start_line"]:
                nodes[key[1]] = {**node, "decorated_start": start}


def _owns(node: _Row, unit: CodeUnit, *, first: bool = False) -> bool:
    start = node["start_line"]
    return bool(
        node["path"] == unit.path
        and node["qualified_name"] == unit.symbol
        and (
            unit.start_line == start
            or (not first and unit.start_line > start)
            or (unit.kind == "function" and unit.start_line == node.get("decorated_start"))
        )
        and max(start, unit.start_line) <= unit.end_line <= node["end_line"]
    )


@dataclass(frozen=True)
class DirectedRequest:
    source: str
    target: str


def directed_request(query: str, candidates: list[CodeUnit]) -> DirectedRequest | None:
    """Take direction from an explicit question, never from retrieval order."""
    text = " ".join(query.split()).rstrip("?.")
    name = r"([A-Za-z_]\w*)(?:\(\))?"
    match = re.fullmatch(rf"how (?:does|can) {name} (?:reach|call) {name}", text, re.I)
    if not match:
        match = re.fullmatch(
            rf"(?:trace|follow) (?:(?:the )?call path )?(?:from )?{name} to {name}", text, re.I
        )
    if not match or match[1].lower() == match[2].lower():
        return None
    # The ordinary walk chooses one spelling in rank order. It need not be unique.
    for endpoint in match.groups():
        hits = [u for u in candidates if _leaf(u.symbol).lower() == endpoint.lower()]
        if len(hits) != 1 or hits[0].kind != "function" or _leaf(hits[0].symbol) != endpoint:
            return None
    return DirectedRequest(match[1], match[2])


def _helpers(
    evidence: _RouteEvidence | None,
    graph: Neighborhood,
    calls: dict[tuple[str, str], str],
    nodes: dict[str, _Row],
    seeds: dict[str, CodeUnit],
    exact: set[str],
    scores: dict[str, float],
) -> tuple[str, ...]:
    if evidence is None or len(seeds) != 2 or exact != {u.unit_id for u in seeds.values()}:
        return ()

    request = evidence.request
    by_name = {_leaf(u.symbol): sid for sid, u in seeds.items()}
    counts = Counter(_leaf(n["qualified_name"]).lower() for n in nodes.values())
    for name in (request.source, request.target):
        if name not in by_name or counts[name.lower()] != 1:
            return ()
        sid = by_name[name]
        if not _owns(nodes[sid], seeds[sid], first=True):
            return ()
    source, target = by_name[request.source], by_name[request.target]
    # Either directed half of the walk could have lost a rival. An unrelated
    # caller of the source or callee of the target cannot hide a shorter route.
    if any(
        u == source or (source, u) in calls or v == target or (v, target) in calls
        for u, v in evidence.skipped
        if (u, v) not in calls
    ):
        return ()
    path = unique_interior(graph, calls, source, target)
    # A retrieved step can rank below unrelated callers if only one seed
    # reaches it. Keep the ordinary blend when every step has graph support.
    if all(s in scores for s in path):
        return ()
    if evidence.conflicts((source, *path, target), calls, nodes):
        return ()
    return path


async def annotate_added(repo: CodeRepo, org: str, ns: str, added: dict[str, CodeUnit]) -> None:
    # Keep this read inside the walk so a failed or capped read drops the graph.
    if added:
        stats = await fan_in.stats_for(repo, org, ns, list(added))
        await fan_in.annotate_units(
            repo,
            org,
            ns,
            list(added.values()),
            {unit.unit_id: [sid] for sid, unit in added.items()},
            stats=stats,
        )


async def _candidates(
    repo: CodeRepo,
    org: str,
    ns: str,
    model: str,
    nodes: dict[str, _Row],
    scores: dict[str, float],
    ranked: list[CodeUnit],
    ids: dict[str, str],
    path: tuple[str, ...],
) -> dict[str, CodeUnit]:
    # Prefer the chunk search already ranked. A graph-only unit must still be the live
    # definition carrying that id, not an overload with the same name.
    known: dict[str, CodeUnit] = {}
    for unit in ranked:
        sid = ids.get(unit.unit_id)
        if sid is not None and (sid in scores or sid in path) and _owns(nodes[sid], unit):
            known.setdefault(sid, unit)
    # Extend an existing lookup only. A route never opens a batch of its own.
    needed = scores.keys() - known.keys()
    if needed:
        missing = sorted(needed | (set(path) - known.keys()))
        rows = await repo.definition_chunks(
            org, ns, model, [(nodes[s]["path"], nodes[s]["qualified_name"]) for s in missing]
        )
        candidates = [
            (symbols[0], unit_from_chunk(row))
            for row in rows
            if len(symbols := row.get("symbol_ids") or []) == 1
            and symbols[0] in missing
            and row["kind"] == "function"
        ]
        await _decorated_starts(
            repo, org, ns, model, nodes, ((s, u) for s, u in candidates if s in needed)
        )
        for sid, unit in candidates:
            if _owns(nodes[sid], unit, first=True):
                unit.via = "connectivity"
                known[sid] = unit
        if not needed.intersection(known) or not set(path).issubset(known):
            known = {sid: unit for sid, unit in known.items() if sid in scores}
        added = {sid: known[sid] for sid in missing if sid in known}
        await annotate_added(repo, org, ns, added)
    return known


def _complete(
    path: tuple[str, ...],
    nodes: dict[str, _Row],
    seeds: dict[str, CodeUnit],
    units: dict[str, CodeUnit],
    exclude_unit_ids: list[str] | None,
) -> list[str]:
    if not path or any(s not in units for s in path):
        return []
    if any(units[s].kind != "function" or not _owns(nodes[s], units[s], first=True) for s in path):
        return []
    # Per-symbol diversity must leave the group intact.
    group = [*seeds.values(), *(units[s] for s in path)]
    if len({(u.path, u.symbol) for u in group}) != len(group):
        return []
    ids = {u.unit_id for u in group if u.unit_id}
    if len(ids) != len(group) or (exclude_unit_ids and not ids.isdisjoint(exclude_unit_ids)):
        return []
    return [units[s].unit_id for s in path]


async def rank_connected(
    repo: CodeRepo,
    org: str,
    ns: str,
    st: _SearchState,
    ranked: list[CodeUnit],
    symbol_ids: dict[str, list[str]],
    *,
    query: str,
    method: str,
    path_prefix: str,
    request: DirectedRequest | None = None,
    exclude_unit_ids: list[str] | None = None,
) -> list[CodeUnit]:
    """One optional walk after calibration. No exact lookup, abstention or reranker changes."""
    result, work = st.result, st.work
    if (
        not ranked
        or st.shape == "symbol"
        or st.constrained
        or st.reranked
        or result.pick_confidence  # An empty pick still describes the first unit.
        or result.abstain
        or result.partial
        or query_names_file(query)
    ):
        return ranked
    allowed = _eligible(org, ns, path_prefix, query)
    ids = {key: values[0] for key, values in symbol_ids.items() if len(values) == 1}
    seeds, exact, clipped = _roots(query, ranked, ids, allowed)
    if len(seeds) < 2:
        return ranked
    exact.update(str(row["chunk_id"]) for row in st.definition_rows)
    work["connectivity_seeds"] = len(seeds)

    async def build(pin: IndexState) -> _Order:
        evidence = _RouteEvidence(request, pin) if request else None
        nodes, calls, graph = await _walk(repo, org, ns, seeds, allowed, evidence)
        await _decorated_starts(
            repo,
            org,
            ns,
            st.model,
            nodes,
            ((ids[u.unit_id], u) for u in ranked if u.unit_id in ids),
        )
        if any(sid not in nodes or not _owns(nodes[sid], seed) for sid, seed in seeds.items()):
            raise _Gap("stale seed")
        if graph.partial:
            work["connectivity_sampled"] = 1
        work.update(
            connectivity_nodes=len(graph.adjacent),
            connectivity_edges=len(calls),
            connectivity_compiler=sum(t == "scip" for t in calls.values()),
        )
        scores = support(graph)
        if scores and method != "support":
            walk = personalized(graph, weighted=method == "weighted")
            scores = {u: walk[u] for u in scores}
        path = _helpers(evidence, graph, calls, nodes, seeds, exact, scores)
        units = await _candidates(repo, org, ns, st.model, nodes, scores, ranked, ids, path)
        values = {
            u.unit_id: scores[s] for s, u in units.items() if s in scores and u.unit_id not in exact
        }
        if not values:
            return ranked, frozenset()
        by_id = {u.unit_id: u for u in ranked}
        order = blend(list(by_id), exact, values, {})
        helpers = _complete(path, nodes, seeds, units, exclude_unit_ids)
        if helpers:
            # Keep the shared connector first, then fill in the missing steps in
            # call order. A continuation may replay with a different page budget.
            helpers.sort(key=lambda key: key not in values)
            order = (
                order[: len(exact)] + helpers + [u for u in order[len(exact) :] if u not in helpers]
            )
        by_id.update(
            {u.unit_id: u for sid, u in units.items() if sid in scores or u.unit_id in helpers}
        )
        work["connectivity_candidates"] = len(values.keys() | set(helpers))
        return [by_id[u] for u in order], frozenset(exact.union(values, helpers))

    return await _bounded_ranking(repo, org, ns, st, ranked, method, build, seeds_clipped=clipped)


def _pin(state: IndexState | None) -> IndexState:
    if not state or not state.get("git_head", {}).get("value"):
        raise _Gap("unknown index head")
    if any(state.get(k, {}).get("value", "") not in ("", "0") for k in REPAIR_KEYS):
        raise _Gap("repair pending")
    # Include the row versions. A repair can restore the same value in the same second.
    return {key: state[key] for key in STAMP_KEYS if key in state}


async def _stable_walk(repo: CodeRepo, org: str, ns: str, build: _Build) -> _Order:
    """A moved publication needs new search matches. Never retry just the walk."""
    rnd = await shipments.begin(repo, org, [ns]) if shipments.external(org, ns) else None
    if rnd is not None:
        before = rnd.before[ns]
        if rnd.watch(ns).unfinished:
            raise _Gap("incomplete graph")
    else:
        before = (await repo.state_with_clock(org, [ns]))[0].get(ns)
    pin = _pin(before)
    with degradations.scoped() as noted:
        order = await build(pin)
        kept = degradations.keepable()
    if not kept:
        degradations.restore(noted)
        raise _Gap("incomplete graph")
    if rnd is not None:
        await rnd.settle([ns])
        after = rnd.after[ns]
        if rnd.watch(ns).moved(shipments.watch_of(after)):
            raise _Gap("index changed")
    else:
        after = (await repo.state_with_clock(org, [ns]))[0].get(ns)
    if _pin(after) != pin:
        raise _Gap("index changed")
    return order


def walk_budget_ms(
    remaining_ms: int | None, *, metric: Literal["connectivity", "called_helpers"]
) -> float:
    """Time for graph ranking after leaving room to render the search page."""
    limit = (_HELPER_SECONDS if metric == "called_helpers" else _MAX_SECONDS) * 1000
    if remaining_ms is None:
        return limit
    return min(limit, max(0.0, remaining_ms - _PAGE_RESERVE_MS))


async def bounded_walk(
    repo: CodeRepo,
    org: str,
    ns: str,
    st: _SearchState,
    build: _Build,
    *,
    metric: Literal["connectivity", "called_helpers"],
) -> _Order:
    """Bound reads, elapsed time and index movement for either kind of call lookup."""
    result, work = st.result, st.work
    read_key = f"{metric}_reads"
    remaining = result.budget.left_ms() if result.budget is not None else None
    seconds = walk_budget_ms(remaining, metric=metric) / 1000
    started = time.monotonic()
    # A source check in a worker thread must stop waiting when this walk expires.
    parent = bounded_parse.LOCK_WAIT.get()
    wait = bounded_parse.LockWait(seconds)
    token = bounded_parse.LOCK_WAIT.set(
        parent if parent and parent.deadline < wait.deadline else wait
    )

    def check() -> None:
        if work.get(read_key, 0) >= _MAX_READS:
            raise _Gap("read limit")
        work[read_key] = work.get(read_key, 0) + 1

    try:
        if seconds <= 0:
            raise TimeoutError
        with (
            code_span(f"search.{metric}"),
            ch.stops_when_cut(),
            ch.sequential_reads(),
            ch.checked_read_attempts(check),
            ch.statement_timeout(seconds),
            ch.statement_ceilings(
                max_rows_to_read=250_000,
                max_bytes_to_read=32_000_000,
                max_result_bytes=2_000_000,
                max_result_rows=1025,
            ),
        ):
            async with asyncio.timeout(seconds):
                order, protected = await _stable_walk(repo, org, ns, build)
        if time.monotonic() - started >= seconds:
            raise _Gap("deadline")
        return order, protected
    except _Gap:
        raise
    except TimeoutError as exc:
        raise _Gap("deadline") from exc
    except Exception as exc:
        # An unavailable optional graph keeps the baseline. A refusal must reach the caller.
        if isinstance(exc, (PermissionError, HTTPException, LoomServerError)) and not isinstance(
            exc, (BackendUnavailableError, OverloadedError)
        ):
            raise
        degradations.partial("code_index", f"{metric}_unavailable", exc)
        raise _Gap("unavailable") from exc
    finally:
        bounded_parse.LOCK_WAIT.reset(token)
        work[f"{metric}_ms"] = int((time.monotonic() - started) * 1000)


async def _bounded_ranking(
    repo: CodeRepo,
    org: str,
    ns: str,
    st: _SearchState,
    ranked: list[CodeUnit],
    method: str,
    build: _Build,
    *,
    seeds_clipped: bool,
) -> list[CodeUnit]:
    result, work = st.result, st.work
    try:
        order, protected = await bounded_walk(repo, org, ns, st, build, metric="connectivity")
        # File saturation re-sorts by fusion score. A graph-only hit has no such score.
        st.reranked = protected
        work[f"connectivity_{method}"] = 1
        if work.get("connectivity_sampled"):
            reason = "seed limit, neighbors sampled" if seeds_clipped else "neighbors sampled"
        elif seeds_clipped:
            reason = "seed limit"
        else:
            return order
        ranked = order
    except _Gap as exc:
        reason = exc.reason
    result.epistemic = "partial"
    result.connectivity_gap = f"connectivity: {reason}"
    work["connectivity_partial"] = 1
    return ranked
