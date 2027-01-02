"""What the index can vouch for under a structural answer: scip coverage and
staleness of the seed paths, declined call sites, unindexed paths, and whether
constructor call edges were ingested (process cache).
"""

from __future__ import annotations

import asyncio
import logging
from collections import Counter
from typing import TYPE_CHECKING, Any

from server.code.app import shipments
from server.code.app.symbol.dispatch import PROBE_ERROR_TTL_S
from server.code.domain.extract.edges_treesitter import is_constructor_name
from server.code.domain.extract.treesitter import lang_for_path
from server.code.domain.index.compiler_tiers import state_value
from server.code.domain.index.epistemic import Envelope, RepairGap, scip_coverage_from_rows
from server.code.domain.index.state import REPAIR_KEYS, IndexState
from server.code.domain.index.verdicts import GRAPHED_LANGS as _GRAPHED_LANGS
from server.code.store.index import CodeRepo
from server.core.ch import shared_work
from server.core.errors import caller_text
from server.core.ttl_cache import TtlCache
from server.observability import degradations

if TYPE_CHECKING:
    from server.code.app.index.pr_overlay import PrOverlay

logger = logging.getLogger(__name__)


def _replaced(overlay: PrOverlay | None) -> frozenset[str]:
    """The files an open PR's sent text answers for in place of their index rows. The
    compiler tier covers none of them: it never saw that text."""
    return overlay.replaced if overlay is not None else frozenset()


async def _declined_safe(
    repo: CodeRepo, org: str, ns: str, seeds: list[dict[str, Any]], overlay: PrOverlay | None = None
) -> tuple[int, int]:
    """_declined_calls_for, fail-open: a disclosure lookup never fails the answer."""
    try:
        return await _declined_calls_for(repo, org, ns, seeds, overlay)
    except Exception as e:  # noqa: BLE001 — a disclosure lookup never fails the answer
        logger.debug("declined-call lookup skipped: %s", e)
        degradations.partial("code_index", "declined_calls_uncounted", e)
        return 0, 0


async def _declined_outgoing_safe(
    repo: CodeRepo, org: str, ns: str, seeds: list[dict[str, Any]], overlay: PrOverlay | None = None
) -> tuple[int, int]:
    """(unresolved, ambiguous) declined call sites INSIDE the seeds — what a callees walk
    cannot see the target of — from the seed paths' live declined rows, or from the sent
    text of a file `overlay` replaces. Fail-open like `_declined_safe`: a disclosure lookup
    never fails the answer."""
    from server.code.app.candidates import _inside_seed, _sent_sites_of

    paths = dict.fromkeys(str(s.get("path") or "") for s in seeds if s.get("path"))
    rows: list[dict[str, Any]] = []
    if overlay is not None:
        sent = [p for p in paths if p in overlay.replaced]
        rows = [r for p in sent for r in _sent_sites_of(overlay, seeds, p)]
    if indexed := [p for p in paths if p not in _replaced(overlay)]:
        try:
            by_path = await repo.live_call_misses_for_paths(org, ns, indexed)
            rows += [
                r for p, of_path in by_path.items() for r in of_path if _inside_seed(r, seeds, p)
            ]
        except Exception as e:  # noqa: BLE001 — a disclosure read; the walk stands
            logger.debug("outgoing declined-call lookup skipped: %s", e)
            degradations.partial("code_index", "declined_calls_uncounted", e)
    unresolved = sum(str(r.get("disposition") or "") == "unresolved" for r in rows)
    return unresolved, len(rows) - unresolved


async def _scip_coverage(
    repo: CodeRepo, org: str, ns: str, paths: list[str], rows: list[dict[str, Any]]
) -> set[str]:
    """Seed paths the compiler tier covers. Proven first from symbol rows
    already in hand (a scip row in the path), the remainder read once from
    the live symbol table. Fail-open to UNPROVEN: a failed read can only
    make the answer a lower bound, never claim exact."""
    covered = scip_coverage_from_rows(rows)
    remaining = [p for p in dict.fromkeys(paths) if p and p not in covered]
    if remaining:
        try:
            covered |= await repo.scip_covered_paths(org, ns, remaining)
        except Exception as e:  # noqa: BLE001 — the answer stays a lower bound
            logger.debug("scip coverage read skipped: %s", e)
            degradations.partial("code_index", "compiler_coverage_unread", e)
    return covered


async def _scip_stale(
    repo: CodeRepo, org: str, ns: str, edges: list[Any], seed_paths: list[str]
) -> set[str]:
    """Served compiler-tier edge paths, and seed paths, the compiler tier has not seen
    since they changed. The seed's own path counts with no edge served from it: a seed
    that gained its first call (or its first caller in its file) in a revision the tier
    skipped has none. Fail-open to UNPROVEN: a failed read counts every one of them
    stale, so the answer can only fall to a lower bound, never claim exact."""
    edge_paths = (e.path for e in edges if e.tier == "scip")
    paths = list(dict.fromkeys([*edge_paths, *(p for p in seed_paths if p)]))
    if not paths:
        return set()
    try:
        return await repo.scip_stale_paths(org, ns, paths)
    except Exception as e:  # noqa: BLE001 — a freshness read must not fail the walk
        logger.debug("scip staleness read skipped: %s", e)
        degradations.partial("code_index", "compiler_freshness_unread", e)
        return set(paths)


# Stands for the namespace's marks when their read failed: the answer falls to a lower
# bound, and the note says the marks were not read.
MARKS_UNREAD = "(stale marks unread)"
# Stands, the same way, for the files of the symbols a callees walk expanded when the read
# of where they are defined failed.
EXPANDED_UNREAD = "(expanded files unread)"


async def _marked_stale(repo: CodeRepo, org: str, ns: str) -> set[str]:
    """Files any compiler tier holds marked stale in the namespace: a delta skipped
    their document, the Go watermark moved past a change to them without applying it, or
    a build found their fast-tier row indexed past its commit with other bytes, or could
    not tie it to its commit, or an apply its move did not follow wrote them (its tier's
    `applying_key` names the apply: `UNMOVED_APPLY`), so each may hold a call no edge
    shows, to a seed neither it nor any served edge path names. An incoming answer
    (callers, an impact radius, the tests linked through callers) is not exact while one
    is. Two bounded reads per query (the tiers' keys, then a sample of the marked files,
    enough to say whether any is and to name a few), never cached: a delta may mark a
    file at any time. Fail-open to UNPROVEN: a failed read counts as a mark and is named
    in `degraded`."""
    try:
        return await repo.scip_stale_sample(org, ns)
    except Exception as e:  # noqa: BLE001 — a freshness read must not fail the answer
        logger.debug("scip stale-marks read skipped: %s", e)
        degradations.partial("code_index", "stale_marks_unread", e)
        return {MARKS_UNREAD}


async def repair_state(
    repo: CodeRepo, org: str, ns: str, *, with_head: bool
) -> tuple[str, RepairGap]:
    """A target can change while the caller and the indexed commit stay the same."""
    keys = [*REPAIR_KEYS, "git_head"] if with_head else list(REPAIR_KEYS)
    try:
        state = await repo.get_states(org, ns, keys)
    except Exception as e:  # noqa: BLE001 — withhold proof when freshness is unknown
        degradations.partial("code_index", "repair_state_unread", e)
        return "", "repair_state_unread"
    return _publication(state)


def shipment_publication(state: IndexState) -> tuple[str, RepairGap]:
    """The shipment read includes the head and every pending repair key."""
    return _publication({key: state_value(state, key) for key in (*REPAIR_KEYS, "git_head")})


def _publication(state: dict[str, str]) -> tuple[str, RepairGap]:
    pending = any(state.get(k, "") not in ("", "0") for k in REPAIR_KEYS)
    return state.get("git_head", ""), "repair_pending" if pending else ""


async def repair_gap(repo: CodeRepo, org: str, ns: str) -> RepairGap:
    _, gap = await repair_state(repo, org, ns, with_head=False)
    return gap


async def _coverage_and_marks(
    repo: CodeRepo, org: str, ns: str, paths: list[str], rows: list[dict[str, Any]]
) -> tuple[set[str], set[str], RepairGap]:
    """Compiler coverage, skipped documents and pending repairs for an incoming answer."""
    return await asyncio.gather(
        _scip_coverage(repo, org, ns, paths, rows),
        _marked_stale(repo, org, ns),
        repair_gap(repo, org, ns),
    )


async def _compiler_evidence(
    repo: CodeRepo,
    org: str,
    ns: str,
    paths: list[str],
    rows: list[dict[str, Any]],
    edges: list[Any],
) -> tuple[set[str], set[str]]:
    """Only a served compiler edge or a compiler-covered seed can be stale here."""
    served = {e.path for e in edges if e.tier == "scip"}
    coverage = _scip_coverage(repo, org, ns, paths, rows)
    if served or scip_coverage_from_rows(rows):
        # At least one file needs the watermark. Overlap the two reads.
        covered, stale = await asyncio.gather(coverage, _scip_stale(repo, org, ns, edges, paths))
        return covered, stale & (covered | served)
    # A parser seed can still have compiler symbols elsewhere in the file.
    # With no proof, the parser-only cause already withholds an exact answer.
    covered = await coverage
    if not covered:
        return covered, set()
    return covered, await _scip_stale(repo, org, ns, [], sorted(covered))


async def _coverage_marks_and_stale(
    repo: CodeRepo, org: str, ns: str, paths: list[str], rows: list[dict[str, Any]]
) -> tuple[set[str], set[str], RepairGap]:
    """Compiler coverage, all stale marks and pending repairs for an incoming answer."""
    (covered, stale), marked, gap = await asyncio.gather(
        _compiler_evidence(repo, org, ns, paths, rows, []),
        _marked_stale(repo, org, ns),
        repair_gap(repo, org, ns),
    )
    return covered, marked | stale, gap


async def _expanded_stale(repo: CodeRepo, org: str, ns: str, symbol_ids: list[str]) -> set[str]:
    """Stale, compiler-covered files defining the symbols a callees walk expanded past its
    seeds, by every row of theirs. The walk lists their calls, and a callees edge is served
    from the caller's file, so no served compiler-tier edge need name one of them. No other
    cause looks at these files, so each failed read counts them: a failed read of where the
    symbols are defined is `EXPANDED_UNREAD`, a failed freshness read counts every file
    (`_scip_stale`), and a failed coverage read keeps the file. Each is named in
    `degraded`."""
    if not symbol_ids:
        return set()
    try:
        rows = await repo.symbol_spans_by_ids(org, ns, symbol_ids, collapse=False)
    except Exception as e:  # noqa: BLE001 — a freshness read must not fail the walk
        logger.debug("expanded-symbol paths read skipped: %s", e)
        degradations.partial("code_index", "compiler_freshness_unread", e)
        return {EXPANDED_UNREAD}
    paths = {str(r["path"]) for r in rows if r.get("path")}
    unproven = paths - scip_coverage_from_rows(rows)
    if unproven:
        try:
            # A parser-only file needs no compiler watermark. Unlike a seed, an
            # expanded file has no other coverage cause. Keep it if the read fails.
            covered = await repo.scip_covered_paths(org, ns, sorted(unproven))
            paths -= unproven - covered
        except Exception as e:  # noqa: BLE001 — the unproven files stay counted
            logger.debug("scip coverage read skipped: %s", e)
            degradations.partial("code_index", "compiler_coverage_unread", e)
    return await _scip_stale(repo, org, ns, [], sorted(paths))


def _graph_paths(paths: list[str], rows: list[dict[str, Any]]) -> tuple[list[str], list[str]]:
    """(paths with a symbol row, graphed-language paths without one). Test
    files are leaves of the call graph and a .md or .sql defines nothing
    callable: neither is a seed of the verdict, whatever the walk seeds."""
    from server.code.domain.index.test_gate import is_test_path

    with_rows = {str(r.get("path") or "") for r in rows}
    known: list[str] = []
    bare: list[str] = []
    for p in dict.fromkeys(paths):
        if not p or is_test_path(p):
            continue
        if p in with_rows:
            known.append(p)
        elif lang_for_path(p) in _GRAPHED_LANGS:
            bare.append(p)
    return known, bare


async def _unindexed_paths(repo: CodeRepo, org: str, ns: str, bare: list[str]) -> set[str]:
    """Which symbol-less graphed-language seed paths the index does not hold
    at all — their callers are external to the graph. One held but without
    symbols (a header of constants) defines nothing to call and is no
    cause. Fail-open to 'unindexed': a failed read may only lower the
    verdict, never raise it."""
    if not bare:
        return set()
    try:
        return set(bare) - await repo.live_paths_present(org, ns, bare)
    except Exception as e:  # noqa: BLE001 — a failed read only lowers the verdict
        logger.debug("indexed-paths read skipped: %s", e)
        degradations.partial("code_index", "indexed_paths_unread", e)
        return set(bare)


def _env_fields(env: Envelope) -> dict[str, Any]:
    return {"epistemic": env.epistemic, "causes": env.causes}


async def _declined_calls_for(
    repo: CodeRepo, org: str, ns: str, seeds: list[dict[str, Any]], overlay: PrOverlay | None
) -> tuple[int, int]:
    """(unresolved, ambiguous) declined call sites named like any seed, those of a file
    `overlay` replaces as its sent text has them."""
    from server.code.app.candidates import bare_names

    bare = bare_names(seeds)
    if not bare:
        return 0, 0
    n: Counter[str] = Counter()
    for counts in (await repo.call_misses_for_names(org, ns, bare)).values():
        n.update(counts)
    if overlay is not None and overlay.replaced:
        # `-=` keeps no count below zero, which an ingest between the two reads could give
        n -= await repo.call_misses_in_paths(org, ns, bare, overlay.replaced)
        named = set(bare)
        n.update(m.disposition for ms in overlay.misses.values() for m in ms if m.name in named)
    return n["unresolved"], n["ambiguous"]


# (compiler tier, parser tier, the failed read's kind or ""), for entries this deployment
# indexes
_CTOR_CACHE: TtlCache[tuple[str, str], tuple[bool, bool, str]] = TtlCache(
    3600.0, name="code.ctor_coverage"
)


async def _ctor_edge_coverage(repo: CodeRepo, org: str, ns: str) -> tuple[bool, bool]:
    """(compiler tier, parser tier): does each carry constructor calls through factories?
    The compiler tier says so while a full index converted with its source claims it
    (`scip_ctor_calls`, which a later C++ full run without the claim withdraws), no C++
    file is marked stale (the `clang` tier's marks: the constructor scan is the C++
    converter's), and the C++ tier's `applying_key` names no apply its move did not
    follow (`UNMOVED_APPLY`): a file whose document a run skipped, or whose rows no
    watermark vouches for, may hold the only factory call and have no edge to show it.
    When the cached probe saw the claim, the claim's row and then the C++ tier's key, and
    its marks while the key names none, are read on every call, outside the cache: a full
    run may withdraw the claim and a delta may mark a file at any time, and a cached yes
    would outlive either. A cached no only lowers an answer, so it is kept the hour. The
    reads are every request's, so they run outside a best-effort block, as `_ctor_state`
    does: a full lane would otherwise refuse them and report incomplete coverage for a
    namespace that claims it. A failed read of any says no, for that call only, and is
    named in `degraded`; a failed state read in `_ctor_state` says no to both and is
    named in `degraded` on every answer that serves it."""
    from server.code.app.index.scip_delta import STATE_SCIP_CTOR_CALLS

    cached_claim, ts_ok = await _ctor_state(repo, org, ns)
    if not cached_claim:
        return False, ts_ok
    try:
        with shared_work():
            if await repo.get_state(org, ns, STATE_SCIP_CTOR_CALLS) != "1":
                return False, ts_ok  # withdrawn since the probe was cached
            marked = await repo.scip_stale_sample(org, ns, "clang", limit=1)
    except Exception as e:  # noqa: BLE001 — fail closed: an error can only lower an answer
        logger.debug("constructor claim or scip stale-marks read skipped: %s", e)
        degradations.partial("code_index", "constructor_coverage_unread", e)
        return False, ts_ok
    return not marked, ts_ok


async def _ctor_state(repo: CodeRepo, org: str, ns: str) -> tuple[bool, bool]:
    """(`scip_ctor_calls` is "1", parser tier carries constructor calls): one
    code_index_state read, cached 1 h per namespace like the `overrides` probe. The
    parser tier carries them when the namespace's edge stage has converged on the
    running extractor stamp (or was indexed by it). Fail closed to (False, False): an
    error can only lower an answer, and that answer is kept only PROBE_ERROR_TTL_S,
    named in `degraded` on every answer that serves it. The read is every request's, so it
    runs outside a best-effort block.

    An entry another Loom instance indexes reads the rows of the call's state reads
    (`shipments.Round`) and is kept for no other call: a complete snapshot can move its
    recorded stamps either way. Its parser tier still needs the running edge stamp, since
    the constructor edges are what the running parser emits."""
    if shipments.external(org, ns):
        rnd = await shipments.begin(repo, org, [ns])
        state = rnd.latest(ns) if rnd is not None else None
        if state is None:
            degradations.partial("code_index", "constructor_coverage_unread", "index state unread")
            return False, False
        return _ctor_of(state)
    hit = _CTOR_CACHE.get((org, ns))
    if hit is None:
        ttl: float | None = None
        try:
            with shared_work():
                state = await repo.all_state(org, ns)
            hit = (*_ctor_of(state), "")
        except Exception as e:  # noqa: BLE001 — fail closed: an error can only lower an answer
            hit, ttl = (False, False, caller_text(e)), PROBE_ERROR_TTL_S
        _CTOR_CACHE.put((org, ns), hit, ttl_s=ttl)
    if hit[2]:
        degradations.partial("code_index", "constructor_coverage_unread", hit[2])
    return hit[0], hit[1]


def _ctor_of(state: dict[str, Any]) -> tuple[bool, bool]:
    """(`scip_ctor_calls` is "1", the edge stage's recorded stamp is the running one)."""
    from server.code.app.index.scip_delta import STATE_SCIP_CTOR_CALLS
    from server.code.domain.extract.extractor_stamp import stage_stamps

    edge_stamp = state_value(state, "extractor_stamp_edge")
    scip_ok = state_value(state, STATE_SCIP_CTOR_CALLS) == "1"
    return scip_ok, bool(edge_stamp) and edge_stamp == stage_stamps()["edge"]


def _has_ctor_seed(rows: list[dict[str, Any]]) -> bool:
    return any(is_constructor_name(str(r.get("qualified_name") or "")) for r in rows)


async def _ctor_edges_absent(
    repo: CodeRepo, org: str, ns: str, seed_paths: list[str], scip_paths: set[str]
) -> bool:
    """For the tier that answers for these seed paths (the compiler tier where it covers
    them, the parser tier otherwise), are constructor calls through factories missing
    from the index? Mixed coverage needs both. When the compiler tier covers none of
    the seed paths, only the cached parser-tier probe is read, not the compiler tier's
    claim and marks."""
    covered = [p in scip_paths for p in seed_paths if p]
    if covered and not any(covered):
        _, ts_ok = await _ctor_state(repo, org, ns)
        return not ts_ok
    scip_ok, ts_ok = await _ctor_edge_coverage(repo, org, ns)
    if covered and all(covered):
        return not scip_ok
    return not (scip_ok and ts_ok)


_CTOR_NOTE = (
    "seed is a constructor and the index answering for it may lack constructor calls "
    "through factories (std::make_shared<T>, std::make_unique<T>): "
    "the class may be constructed where no edge says so — grep the class name"
)
