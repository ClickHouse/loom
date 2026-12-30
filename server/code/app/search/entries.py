"""Package entry files for search ranking.

A broad question about where a repository starts is answered from the entry
files its package.json names. Ordinary prose search gives those files, and one
hop of relative re-exports when the fan-out is small, a modest lift. The lists
are cached per namespace and commit: a search does not re-read every manifest.
"""

from __future__ import annotations

import logging
from typing import Any

from server.code.domain.extract.lang_typescript_imports import (
    BARREL_MAX_FANOUT,
    import_candidates,
    reexport_specs,
)
from server.code.domain.index.package_entries import ordered_lead_groups
from server.code.domain.units import CodeUnit, unit_from_chunk
from server.core.ttl_cache import TtlCache
from server.embedding.embedder import served_model_label
from server.settings import settings

log = logging.getLogger(__name__)

_CACHE: TtlCache[tuple[str, str, str, str], tuple[tuple[str, ...], tuple[str, ...]]] = TtlCache(
    900.0, name="code.entry_paths", maxsize=64
)
_MANIFESTS = 40
_HOPS = 12


def _repo_name(org: str, ns: str) -> str:
    """The repository name of this namespace's entry.

    The process-wide scalar can be empty, or name a different repository, when
    several entries are configured. The lead matches the package directory to
    the entry being searched."""
    try:
        from server.code.domain.index.repos import configured_repos

        entries = configured_repos()
    except Exception as e:  # noqa: BLE001 — a missing registry leaves the lead unnamed
        log.debug("entry repo name skipped: %s", e)
        return ""
    for cfg in entries:
        if cfg.org == org and cfg.namespace == ns and cfg.repo:
            return str(cfg.repo).rsplit("/", 1)[-1]
    return ""


def lead_manifest_paths(listed: list[str], preferred: str) -> list[str]:
    """The root manifest and the package named like the repository, then `listed`.

    A path-ordered page of package.json files can be full of `apps/` before
    either of those. Manifests under `node_modules` are not entries."""
    named: list[str] = []
    if preferred and "/" not in preferred and preferred not in (".", ".."):
        named = [
            f"{preferred}/package.json",
            f"packages/{preferred}/package.json",
            f"apps/{preferred}/package.json",
            f"libs/{preferred}/package.json",
        ]
    out: list[str] = []
    seen: set[str] = set()
    for path in ("package.json", *named, *listed):
        if not path or path in seen or "/node_modules/" in f"/{path}":
            continue
        seen.add(path)
        out.append(path)
    return out


def lead_units(paths: list[str], ranked: list[CodeUnit]) -> list[CodeUnit]:
    """One unit per entry path, the best already ranked or none, ahead of the rest."""
    if not paths or not ranked:
        return ranked
    by_path: dict[str, CodeUnit] = {}
    for unit in ranked:
        by_path.setdefault(unit.path, unit)
    lead: list[CodeUnit] = []
    seen: set[str] = set()
    for path in paths:
        found = by_path.get(path)
        if found is None or path in seen:
            continue
        seen.add(path)
        lead.append(found)
    if not lead:
        return ranked
    top = max(unit.score for unit in ranked)
    for i, unit in enumerate(lead):
        unit.score = max(unit.score, top) + (len(lead) - i) * 1e-4
    lead_ids = {id(unit) for unit in lead}
    return lead + [unit for unit in ranked if id(unit) not in lead_ids]


async def entry_path_set(repo: Any, org: str, ns: str) -> frozenset[str]:
    """Entry files and their small re-export targets, or empty when the read fails."""
    try:
        entries, hops = await indexed_entries(repo, org, ns)
    except Exception as e:  # noqa: BLE001 — a rank prior never fails the search
        log.debug("entry paths skipped: %s", e)
        return frozenset()
    return frozenset(entries) | frozenset(hops)


async def lead_with_entries(repo: Any, org: str, ns: str, ranked: list[CodeUnit]) -> list[CodeUnit]:
    """Prepend an indexed unit for each package entry the pool did not already hold."""
    try:
        entries, _hops = await indexed_entries(repo, org, ns)
    except Exception as e:  # noqa: BLE001 — orientation falls back to the fused order
        log.debug("entry lead skipped: %s", e)
        return ranked
    if not entries:
        return ranked
    present = {unit.path for unit in ranked}
    missing = [path for path in entries if path not in present]
    extra = await _units_for(repo, org, ns, missing) if missing else []
    return lead_units(list(entries), extra + ranked)


async def indexed_entries(repo: Any, org: str, ns: str) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """`(entry paths, one-hop paths)` present in the index, cached by commit."""
    model = served_model_label(settings.embedding_model)
    head = str(await repo.get_state(org, ns, "git_head") or "")
    key = (org, ns, model, head)
    cached = _CACHE.get(key)
    if isinstance(cached, tuple):
        return cached
    loaded = await _load(repo, org, ns, model)
    _CACHE.put(key, loaded)
    return loaded


async def _load(
    repo: Any, org: str, ns: str, model: str
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    files, _total = await repo.list_files(org, ns, glob_re=r"(^|/)package\.json$", limit=_MANIFESTS)
    preferred = _repo_name(org, ns)
    listed = [str(row.get("path") or "") for row in files]
    manifests: list[tuple[str, str]] = []
    for path in lead_manifest_paths(listed, preferred):
        text = await _manifest_text(repo, org, ns, path)
        if text:
            manifests.append((path, text))
    groups = ordered_lead_groups(manifests, preferred=preferred)
    flat = [cand for _path, cands in groups for cand in cands]
    found = await _existing(repo, org, ns, model, flat)
    entries: list[str] = []
    for _path, cands in groups:
        hit = next((cand for cand in cands if cand in found), "")
        if hit and hit not in entries:
            entries.append(hit)
    hops = await _hops(repo, org, ns, model, entries)
    return tuple(entries), tuple(hops)


async def _manifest_text(repo: Any, org: str, ns: str, path: str) -> str:
    rows = await repo.chunks_of_path(org, ns, path, limit=8)
    parts = [str(row.get("content") or "") for row in rows if row.get("content")]
    for text in ("\n".join(parts), *parts):
        if text.startswith("{") and text.rstrip().endswith("}"):
            return text
    return ""


async def _existing(repo: Any, org: str, ns: str, model: str, paths: list[str]) -> set[str]:
    found: set[str] = set()
    for start in range(0, len(paths), 50):
        rows = await repo.chunks_for_paths(org, ns, model, paths[start : start + 50], per_path=1)
        found.update(str(row.get("path") or "") for row in rows)
    return found


async def _units_for(repo: Any, org: str, ns: str, paths: list[str]) -> list[CodeUnit]:
    model = served_model_label(settings.embedding_model)
    rows = await repo.chunks_for_paths(org, ns, model, paths[:50], per_path=1)
    return [unit_from_chunk(row, score=0.0) for row in rows]


async def _hops(repo: Any, org: str, ns: str, model: str, entries: list[str]) -> list[str]:
    out: list[str] = []
    for path in entries:
        if len(out) >= _HOPS:
            break
        rows = await repo.chunks_of_path(org, ns, path, limit=40)
        text = "\n".join(str(row.get("content") or "") for row in rows)
        specs = [spec for spec in reexport_specs(text) if spec.startswith(".")]
        if not specs or len(specs) > BARREL_MAX_FANOUT:
            continue
        cands: list[str] = []
        for spec in specs:
            cands.extend(cand for cand in import_candidates(path, spec) if cand not in cands)
        found = await _existing(repo, org, ns, model, cands)
        for spec in specs:
            hit = next((cand for cand in import_candidates(path, spec) if cand in found), "")
            if hit and hit not in entries and hit not in out:
                out.append(hit)
            if len(out) >= _HOPS:
                break
    return out
