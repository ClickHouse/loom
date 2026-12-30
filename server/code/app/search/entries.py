"""The package entries a tour starts at and the files those entries re-export."""

from __future__ import annotations

import asyncio
import logging
from collections import defaultdict
from collections.abc import Sequence
from typing import NamedTuple

from server.code.app import stable_head
from server.code.app.search.priors import asks_for_implementation, is_orientation_query
from server.code.app.search.state import _SearchState
from server.code.domain.extract.lang_typescript import IMPORT_EXTS
from server.code.domain.extract.lang_typescript_imports import (
    BARREL_MAX_FANOUT,
    reexport_specs,
    resolve_imports,
    wanted_paths,
)
from server.code.domain.index.package_entries import ordered_lead_groups
from server.code.domain.index.repos import repo_for_namespace
from server.code.domain.symbol_body import CONTINUED_LINE_PREFIX, has_continuation_note
from server.code.domain.units import CodeUnit, unit_from_chunk
from server.code.store.index import CodeRepo
from server.core.ttl_cache import TtlCache
from server.observability import degradations

log = logging.getLogger(__name__)


class EntryPrior(NamedTuple):
    paths: frozenset[str] = frozenset()
    lead: tuple[str, ...] = ()
    extra: tuple[CodeUnit, ...] = ()


type _Paths = tuple[tuple[str, ...], frozenset[str]]

_CACHE: TtlCache[tuple[str, str, str, str], _Paths] = TtlCache(
    900.0, name="code.entry_paths", maxsize=64
)
_MANIFESTS = 40  # Leave room for the root and name matches in one 50-path read.
_HOPS = 12
# not a setting: the part of the call's own budget left to the steps after this read
_PAGE_RESERVE_MS = 50


def repository_name(org: str, ns: str) -> str:
    cfg = repo_for_namespace(org, ns)
    return cfg.repo.rsplit("/", 1)[-1] if cfg else ""


def lead_manifest_paths(listed: list[str], preferred: str) -> list[str]:
    """The named package can fall beyond the first page in a large workspace."""
    paths = ["package.json"]
    if preferred and "/" not in preferred and preferred not in (".", ".."):
        paths.extend(
            f"{prefix}{preferred}/package.json" for prefix in ("", "packages/", "apps/", "libs/")
        )
    return list(dict.fromkeys(p for p in paths + listed if "/node_modules/" not in f"/{p}"))


def lead_units(paths: Sequence[str], ranked: list[CodeUnit]) -> list[CodeUnit]:
    """Put the highest ranked unit from each entry ahead of the rest."""
    if not paths or not ranked:
        return ranked
    by_path = {unit.path: unit for unit in reversed(ranked)}
    lead = [by_path[p] for p in paths if p in by_path]
    if not lead:
        return ranked
    top = max(unit.score for unit in ranked)
    for i, unit in enumerate(lead):
        unit.score = top + (len(lead) - i) * 1e-4
    lead_ids = {id(unit) for unit in lead}
    return lead + [unit for unit in ranked if id(unit) not in lead_ids]


async def entry_prior(
    repo: CodeRepo, org: str, ns: str, st: _SearchState, query: str, ranked: list[CodeUnit]
) -> EntryPrior:
    """Read ranking hints once. Only a repository tour can add units to the pool. A read
    the deadline cut is left in `st.entries_cut`: the search names it once it has ranked,
    since a partial answer turns off steps that need nothing of this read."""
    if not asks_for_implementation(query) or st.result.partial or not st.model:
        return EntryPrior()
    tour = is_orientation_query(query)
    if not tour and not any(unit.path.endswith(IMPORT_EXTS) for unit in ranked):
        return EntryPrior()
    budget = st.result.budget
    seconds = None if budget is None else (budget.left_ms() - _PAGE_RESERVE_MS) / 1000
    if seconds is not None and seconds <= 0:
        st.entries_cut = "package entries skipped"
        return EntryPrior()
    bound = asyncio.timeout(seconds)
    try:
        async with bound:
            entries, paths = await _indexed_entries(repo, org, ns, st.model)
            if not entries or not tour:
                return EntryPrior(paths)
            present = {unit.path for unit in ranked}
            missing = [p for p in entries if p not in present]
            if not missing:
                return EntryPrior(paths, entries)
            rows = await repo.chunks_for_paths(org, ns, st.model, missing, per_path=1)
            return EntryPrior(paths, entries, tuple(unit_from_chunk(r, score=0.0) for r in rows))
    except Exception as e:  # noqa: BLE001 — an optional prior never fails the search
        if bound.expired():
            st.entries_cut = "package entries cut at the deadline"
        else:
            degradations.partial("code_index", "entry_prior_dropped", e)
        log.debug("entry paths skipped: %s", type(e).__name__)
        return EntryPrior()


async def _indexed_entries(repo: CodeRepo, org: str, ns: str, model: str) -> _Paths:
    head = await stable_head.indexed_head(repo, org, ns)
    if not head:
        return (), frozenset()
    key = (org, ns, model, stable_head.kept_under(org, ns, head))
    cached = _CACHE.get(key)
    if cached is not None:
        return cached
    generation = _CACHE.generation
    loaded = await _load(repo, org, ns, model)
    if await stable_head.indexed_head(repo, org, ns) != head:
        return (), frozenset()
    _CACHE.put(key, loaded, generation=generation)
    return loaded


async def _load(repo: CodeRepo, org: str, ns: str, model: str) -> _Paths:
    entries = await declared_entries(repo, org, ns, model)
    if not entries:
        return (), frozenset()
    hops = await _hops(repo, org, ns, model, entries)
    return tuple(entries), frozenset(entries).union(hops)


async def declared_entries(repo: CodeRepo, org: str, ns: str, model: str) -> list[str]:
    """Resolve source entries inside the caller's stable-head read."""
    listed = await repo.live_paths_named(org, ns, "package.json", limit=_MANIFESTS)
    if not listed:
        return []
    preferred = repository_name(org, ns)
    paths = lead_manifest_paths(listed, preferred)
    rows = await repo.chunks_for_paths(org, ns, model, paths, per_path=8)
    parts: dict[str, list[str]] = defaultdict(list)
    for row in rows:
        text = row["content"]
        if has_continuation_note(row, text):
            text = text.rpartition(CONTINUED_LINE_PREFIX)[0]
        parts[row["path"]].append(text)
    manifests = [(path, "\n".join(text)) for path, text in parts.items()]
    groups = ordered_lead_groups(manifests, preferred=preferred)
    if not groups:
        return []
    candidates = [path for _, group in groups for path in group]
    present = await repo.live_paths_present(org, ns, candidates)
    entries: list[str] = []
    for _, group in groups:
        match = next((path for path in group if path in present), None)
        if match and match not in entries:
            entries.append(match)
    return entries


async def _hops(repo: CodeRepo, org: str, ns: str, model: str, entries: list[str]) -> list[str]:
    rows = await repo.chunks_for_paths(org, ns, model, entries, per_path=40)
    parts: dict[str, list[str]] = defaultdict(list)
    for row in rows:
        parts[row["path"]].append(row["content"])
    imports = {}
    for path, lines in parts.items():
        specs = [s for s in reexport_specs("\n".join(lines)) if s.startswith(".")]
        if 0 < len(specs) <= BARREL_MAX_FANOUT:
            imports[path] = specs
    candidates = [p for path, specs in imports.items() for p in wanted_paths(path, specs)]
    found: set[str] = set()
    for start in range(0, len(candidates), 500):
        found.update(await repo.live_paths_present(org, ns, candidates[start : start + 500]))
    hops = [p for path, specs in imports.items() for p in resolve_imports(path, specs, found)]
    return list(dict.fromkeys(hops))[:_HOPS]
