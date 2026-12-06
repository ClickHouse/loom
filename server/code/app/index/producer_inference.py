"""Which compiler tiers a repository entry runs.

An entry runs the tiers it names and the tiers its tree calls for. The tree's rule is
the languages' own build manifests, read from the namespace's live paths (one
membership read of a handful of basenames), never a guess from file counts:

  go.mod                                    → go
  tsconfig.json / jsconfig.json / package.json → typescript (scip-typescript
                                              reads JavaScript through a tsconfig)
  CMakeLists.txt at the root                → clang
  pyproject.toml / setup.py / requirements.txt → python

A tree with several manifests calls for several tiers, and each worker answers only for
its own. `scip_producer` names the primary tier and its checkout, `scip_extra_producers`
adds a tier the tree does not call for, and `scip_excluded_producers` drops a tier the
tree calls for. A tier the entry names runs even when it also excludes it.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable
from typing import TYPE_CHECKING

from server.code.app.ttl_cache import TtlCache
from server.code.domain.index.compiler_tiers import state_value
from server.observability import degradations
from server.settings import settings

if TYPE_CHECKING:
    from server.code.domain.index.repos import RepoConfig

logger = logging.getLogger(__name__)

# (org, namespace, git_head) -> `tree_producers`: polls at one indexed head read it once,
# and a new head reads it again
_trees: TtlCache[tuple[str, str, str], list[str]] = TtlCache(lambda: settings.code_status_ttl_s)

MARKERS: dict[str, tuple[str, ...]] = {
    "go": ("go.mod",),
    "typescript": ("tsconfig.json", "jsconfig.json", "package.json"),
    "clang": ("CMakeLists.txt",),
    "python": ("pyproject.toml", "setup.py", "requirements.txt"),
}
PRODUCERS: tuple[str, ...] = tuple(MARKERS)
# `tier_rules`' value for a tier the tree calls for and the entry drops
EXCLUDED = "scip_excluded_producers"
ALL_MARKERS: tuple[str, ...] = tuple(m for ms in MARKERS.values() for m in ms)


def infer_producers(paths: Iterable[str], *, root_only_clang: bool = True) -> list[str]:
    """The producers whose manifests the paths carry, in MARKERS order. A
    `CMakeLists.txt` counts only at the repository root (a vendored library's
    own CMake file is not a C++ project) unless `root_only_clang` is off."""
    names = set()
    for p in paths:
        base = p.rsplit("/", 1)[-1]
        if base == "CMakeLists.txt" and root_only_clang and "/" in p:
            continue
        names.add(base)
    return [prod for prod, marks in MARKERS.items() if any(m in names for m in marks)]


def selected_by(cfg: RepoConfig, producer: str, tree: Iterable[str]) -> str:
    """The rule that runs `producer` on the entry: `scip_producer`, `scip_extra_producers`
    or `tree` (the tree calls for it and the entry does not exclude it). '' when no rule
    does."""
    if producer == cfg.scip_producer:
        return "scip_producer"
    if producer in cfg.scip_extra_producers:
        return "scip_extra_producers"
    if producer in cfg.scip_excluded_producers:
        return ""
    return "tree" if producer in set(tree) else ""


def tier_rules(cfg: RepoConfig, tree: Iterable[str]) -> dict[str, str]:
    """The rule behind each tier the entry names or its tree calls for, as
    `code.index_status` reports it: `selected_by`, or `EXCLUDED` for a tier the tree calls
    for and the entry drops, which does not run."""
    called_for = list(tree)
    named = (cfg.scip_producer, *cfg.scip_extra_producers)
    producers = dict.fromkeys(p for p in (*named, *called_for) if p)
    return {p: selected_by(cfg, p, called_for) or EXCLUDED for p in producers}


def runnable_producers(cfg: RepoConfig, tree: Iterable[str] | None = None) -> tuple[str, ...]:
    """The tiers the entry runs when its tree calls for the producers in `tree`: the ones
    it names, then each other one `selected_by` picks. With the tree unknown (None), every
    tier it may run, since its tree can come to call for any of them."""
    named = tuple(p for p in (cfg.scip_producer, *cfg.scip_extra_producers) if p)
    called_for = PRODUCERS if tree is None else tuple(tree)
    return (*named, *(p for p in PRODUCERS if p not in named and selected_by(cfg, p, called_for)))


async def tree_producers(repo: object, org: str, ns: str) -> list[str]:
    """The producers the namespace's live tree calls for: the manifests at the
    repository root (one membership read) plus any `go.mod` below it (a Go monorepo has
    none at the root)."""
    present = await repo.live_paths_present(org, ns, list(ALL_MARKERS))  # type: ignore[attr-defined]
    paths = list(present)
    if "go.mod" not in present:
        below = await repo.live_paths_named(org, ns, "go.mod", limit=1)  # type: ignore[attr-defined]
        paths.extend(below)
    return infer_producers(paths)


async def read_tree(repo: object, cfg: RepoConfig, head: str) -> list[str] | None:
    """`tree_producers` of the entry while its indexed head (`git_head`) is `head`, read at
    most once per status TTL and head (the workers read their own), so a tier the next head
    calls for is waited on from that head's first answer. None when the read fails or the
    head moved while it ran, since what it saw may be the next head's tree: a status or
    coverage answer then waits on every tier the entry may run, so it never makes a commit
    ready early."""
    key = (cfg.org, cfg.namespace, head)
    if (tree := _trees.get(key)) is not None:
        return tree
    try:
        tree = await tree_producers(repo, cfg.org, cfg.namespace)
        state = await repo.all_state(cfg.org, cfg.namespace)  # type: ignore[attr-defined]
    except Exception as e:  # noqa: BLE001 — a status or coverage answer must not fail on it
        degradations.partial("code_index", "compiler_inference_unread", e)
        logger.debug("compiler inference unavailable for %s: %s", cfg.namespace, e)
        return None
    if state_value(state, "git_head") != head:
        return None
    _trees.put(key, tree)
    return tree


async def worker_owns(
    repo: object,
    cfg: RepoConfig,
    worker_producer: str,
) -> bool:
    """The compiler-tier worker's ownership test: the entry names the tier, or its tree
    calls for it and the entry does not exclude it."""
    if selected_by(cfg, worker_producer, ()):
        return True  # named: no tree read
    if worker_producer in cfg.scip_excluded_producers:
        return False
    tree = await tree_producers(repo, cfg.org, cfg.namespace)
    return bool(selected_by(cfg, worker_producer, tree))


__all__ = [
    "ALL_MARKERS",
    "EXCLUDED",
    "MARKERS",
    "PRODUCERS",
    "infer_producers",
    "read_tree",
    "runnable_producers",
    "selected_by",
    "tier_rules",
    "tree_producers",
    "worker_owns",
]
