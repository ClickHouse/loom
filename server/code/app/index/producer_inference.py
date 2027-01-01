"""Which compiler tiers a repository entry runs.

An entry runs the tiers it names and the tiers its tree calls for. The tree's rule is
the languages' own build manifests, read from the namespace's live paths (one
membership read of a handful of basenames), never a guess from file counts:

  go.mod                                    → go
  tsconfig.json / jsconfig.json / package.json → typescript (scip-typescript
                                              reads JavaScript through a tsconfig)
  CMakeLists.txt at the root                → clang
  pyproject.toml / setup.py / requirements.txt → python
  pom.xml / settings.gradle(.kts) / build.gradle(.kts) / build.sbt at the root → jvm

A tree with several manifests calls for several tiers, and each worker answers only for
its own. `scip_producer` names the primary tier and its checkout, `scip_extra_producers`
adds a tier the tree does not call for, and `scip_excluded_producers` drops a tier the
tree calls for. A tier the entry names runs even when it also excludes it.

Every writer of `git_head` for an entry this deployment indexes (the commit walk, a
bootstrap's last slice, a watermark reset, `loom code backfill`, `code.reindex`) publishes
the tiers the new head's tree calls for under the entry's scope before it moves the head
(`publish_tree`). The row keeps the entry
of the head it replaces, so status and coverage answers (`published_tree`) and the
compiler tiers' workers find the tree of the head they read on either side of the move. A
compiler tier's worker also takes a tier the mirror's branch tip calls for, the commit it
indexes next (`worker_owns`).
"""

from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import Iterable
from typing import TYPE_CHECKING

from server.code.domain.index.compiler_tiers import TIERS, normalize_producer, state_value
from server.code.domain.index.repos import externally_indexed
from server.core.ch import own_write_reads
from server.observability import degradations

if TYPE_CHECKING:
    from server.code.domain.index.repos import RepoConfig
    from server.code.domain.index.state import IndexState

logger = logging.getLogger(__name__)

# `<sha>:<scope>:<producer>,...`: the tiers the tree of commit `sha` calls for under the
# entry's `tree_scope`, then `;` and the same for the head the commit replaced
TREE_KEY = "tree_producers"
# The head and the tree published with it, read together so one judges the other
HEAD_KEYS: tuple[str, ...] = ("git_head", TREE_KEY)

MARKERS: dict[str, tuple[str, ...]] = {
    "go": ("go.mod",),
    "typescript": ("tsconfig.json", "jsconfig.json", "package.json"),
    "clang": ("CMakeLists.txt",),
    "python": ("pyproject.toml", "setup.py", "requirements.txt"),
    "jvm": (
        "pom.xml",
        "settings.gradle",
        "settings.gradle.kts",
        "build.gradle",
        "build.gradle.kts",
        "build.sbt",
    ),
}
PRODUCERS: tuple[str, ...] = tuple(MARKERS)
# `tier_rules`' value for a tier the tree calls for and the entry drops
EXCLUDED = "scip_excluded_producers"
# ... and for one the tree calls for while `scip_producer` names no tier
OPTED_OUT = "scip_producer_none"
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


def infers_tiers(cfg: RepoConfig) -> bool:
    """False for an entry whose `scip_producer` names no tier, such as `none`: that opts it
    out of the tiers its tree calls for, as it did before they ran beside a named one."""
    return not cfg.scip_producer or normalize_producer(cfg.scip_producer) in MARKERS


def selected_by(cfg: RepoConfig, producer: str, tree: Iterable[str]) -> str:
    """The rule that runs `producer` on the entry: `scip_producer`, `scip_extra_producers`
    or `tree` (the tree calls for it, the entry does not exclude it and `infers_tiers`).
    '' when no rule does."""
    if producer == cfg.scip_producer:
        return "scip_producer"
    if producer in cfg.scip_extra_producers:
        return "scip_extra_producers"
    if producer in cfg.scip_excluded_producers or not infers_tiers(cfg):
        return ""
    return "tree" if producer in set(tree) else ""


def tier_rules(cfg: RepoConfig, tree: Iterable[str]) -> dict[str, str]:
    """The rule behind each tier the entry names or its tree calls for, as
    `code.index_status` reports it: `selected_by` for a tier that runs, `EXCLUDED` for one
    the tree calls for and the entry drops, or `OPTED_OUT` for one a `scip_producer` that
    names no tier turns off. Neither of the last two runs."""
    called_for = list(tree)
    named = (cfg.scip_producer, *cfg.scip_extra_producers)
    producers = dict.fromkeys(p for p in (*named, *called_for) if p)
    off = EXCLUDED if infers_tiers(cfg) else OPTED_OUT
    return {p: selected_by(cfg, p, called_for) or off for p in producers}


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


def tree_scope(cfg: RepoConfig) -> str:
    """A digest of the entry settings that decide which paths `commit_producers` reads: its
    prefixes, its ignore file's name and what its denylist refuses a path by, before a
    commit's own files add to it."""
    from server.code.app.index.denylist import PATH_FIELDS, denylist_for, ignore_name

    rules = denylist_for(cfg)
    scope = [list(cfg.path_prefixes), ignore_name(cfg), *(getattr(rules, f) for f in PATH_FIELDS)]
    return hashlib.sha256(json.dumps(scope).encode()).hexdigest()[:16]


def _tree_row(value: str) -> tuple[str, str, str]:
    """A `TREE_KEY` value's commit, scope and tiers; blanks for a value in another shape."""
    parts = value.split(":", 2)
    return (parts[0], parts[1], parts[2]) if len(parts) == 3 else ("", "", "")


def _tree_rows(value: str) -> list[tuple[str, str, str]]:
    """A `TREE_KEY` value's entries, newest first, each as `_tree_row` reads it; an entry
    with no commit is left out."""
    return [row for row in map(_tree_row, value.split(";")) if row[0]]


def published_tree(state: IndexState, cfg: RepoConfig) -> list[str] | None:
    """The tiers the tree of the indexed head (`git_head`) calls for, from the entry the
    row holds for that commit, read from one state snapshot and never from the live file
    rows, which a writer of the next commit may already have changed. None when no entry
    names the head under the entry's scope: none was published yet, the publish failed, a
    previous build moved the head, or the entry's prefixes or exclusions changed since. A
    status or coverage answer then waits on every tier the entry may run, so it never makes
    a commit ready early."""
    head, scope = state_value(state, "git_head"), tree_scope(cfg)
    for sha, row_scope, tiers in _tree_rows(state_value(state, TREE_KEY)):
        if sha == head and row_scope == scope:
            return [p for p in tiers.split(",") if p in MARKERS]
    return None


def watermarked_producers(state: IndexState) -> tuple[str, ...]:
    """The tiers `state` carries a watermark for, in TIERS order."""
    return tuple(t.producer for t in TIERS if state_value(state, t.watermark_key))


def judged_producers(cfg: RepoConfig, state: IndexState) -> tuple[str, ...]:
    """The tiers a status or coverage answer judges the entry on: the ones it runs over the
    tree published with its head. This deployment runs no tier for an entry another Loom
    instance indexes and publishes no tree for it, so that entry is judged on the tiers its
    index carries a watermark for."""
    if externally_indexed(cfg):
        return watermarked_producers(state)
    return runnable_producers(cfg, published_tree(state, cfg))


def judged_primary(cfg: RepoConfig, state: IndexState) -> str:
    """The tier a status or coverage answer leads with: the entry's `scip_producer`, or ''
    for an entry another Loom instance indexes when its index carries no watermark for that
    tier, so the first tier it does carry leads and no answer waits on a run of this one."""
    if externally_indexed(cfg) and normalize_producer(cfg.scip_producer) not in judged_producers(
        cfg, state
    ):
        return ""
    return cfg.scip_producer


# A diff past this many paths lists the commit's tree instead of carrying the tiers over
# not a setting: any limit gives the same tiers, since past it the tree is read
_DIFF_LIMIT = 2000


async def commit_producers(cfg: RepoConfig, sha: str) -> list[str]:
    """`tree_producers` of commit `sha` itself, read from the entry's mirror: the same build
    files among the paths the entry indexes (under its prefixes, less what its denylist
    refuses at `sha`), so a build file the index has not reached yet counts too. A failed
    read of the ignore file raises rather than reading as no patterns, and so does a blob
    the tree lists that the mirror cannot read (`gitrepo.file_at`)."""
    from server.code.app.index import gitrepo
    from server.code.app.index.denylist import load_denylist

    paths = await gitrepo.ls_tree(cfg.git_dir, sha, cfg.path_prefixes)
    rules = await load_denylist(cfg, sha, gitrepo.file_at, strict=True)
    root = [p for p in paths if p in ALL_MARKERS and not rules.reason(p)]
    below = next((p for p in paths if p.endswith("/go.mod") and not rules.reason(p)), None)
    return infer_producers([*root, *([below] if below else [])])


async def _tree_inputs_changed(cfg: RepoConfig, base: str, sha: str) -> bool:
    """Whether `base..sha` touches a build file, the ignore file or `.gitattributes`."""
    from server.code.app.index import gitrepo
    from server.code.app.index.denylist import GITATTRIBUTES, ignore_name

    paths = await gitrepo.diff_name_only(cfg.git_dir, base, sha, limit=_DIFF_LIMIT)
    inputs = {ignore_name(cfg), GITATTRIBUTES}
    names = set(ALL_MARKERS)
    return len(paths) >= _DIFF_LIMIT or any(
        p in inputs or p.rsplit("/", 1)[-1] in names for p in paths
    )


async def publish_tree(
    repo: object, cfg: RepoConfig, sha: str, *, base: str = "", only_if_missing: bool = False
) -> None:
    """Publish the tiers commit `sha`'s tree calls for (`commit_producers`) under the entry's
    scope. A writer of `git_head` calls it before it moves the head to `sha`. The row keeps
    the entry of the head it replaces, so a reader on either side of that move finds the
    tree of the head it reads. With `base`, the commit before `sha`, whose entry the row
    holds under the same scope, a diff that touches no build or ignore file carries its
    tiers over. With `only_if_missing` a row that holds `sha` under the scope is kept. Soft:
    when the read or the write fails the row keeps its entries, and a head moved to `sha`
    reads as unknown."""
    org, ns = cfg.org, cfg.namespace
    try:
        scope = tree_scope(cfg)
        with own_write_reads():  # a head another replica still shows would drop this one's tree
            state = await repo.get_states(org, ns, list(HEAD_KEYS))  # type: ignore[attr-defined]
        head, rows = state.get("git_head", ""), _tree_rows(state.get(TREE_KEY, ""))
        if only_if_missing and any((s, sc) == (sha, scope) for s, sc, _ in rows):
            return
        tiers = next((t for s, sc, t in rows if base and (s, sc) == (base, scope)), None)
        if tiers is None or await _tree_inputs_changed(cfg, base, sha):
            tiers = ",".join(await commit_producers(cfg, sha))
        kept = [r for r in rows if r[0] == head and r[0] != sha][:1]
        value = ";".join(":".join(r) for r in [(sha, scope, tiers), *kept])
        await repo.set_state(org, ns, TREE_KEY, value)  # type: ignore[attr-defined]
    except Exception as e:  # noqa: BLE001 — the commit landed; readers wait on every tier
        degradations.partial("code_index", "compiler_inference_unpublished", e)
        logger.warning("compiler inference not published for %s@%s: %s", ns, sha[:12], e)


def may_run(cfg: RepoConfig, producer: str) -> bool:
    """False when the entry's configuration alone rules `producer` out, whatever its tree:
    not named, and excluded or opted out with a `scip_producer` that names no tier."""
    if selected_by(cfg, producer, ()):
        return True
    return producer not in cfg.scip_excluded_producers and infers_tiers(cfg)


async def worker_owns(
    repo: object,
    cfg: RepoConfig,
    worker_producer: str,
    *,
    at_head: bool = False,
    rows: dict[str, str] | None = None,
    target: str = "",
) -> bool:
    """The compiler-tier worker's ownership test. The entry names the tier, or a tree calls
    for it and the entry does not exclude it and names a tier or none. That tree is the one
    published with its head (any tier it may run while that is unknown), which coverage
    waits on, so a watch never waits on a tier no worker runs. Unless `at_head`, it is also
    the tree of the branch tip in the mirror, which a compiler tier indexes next
    (`compiler_target`), so a parser backlog does not hold a new tier back. An entry
    another Loom instance indexes publishes no tree and is tested on its live file rows.
    `rows`, the caller's own read of `HEAD_KEYS`, judges the head the caller builds from
    the state it builds. `target`, the commit a tier's run read to build (`compiler_target`),
    is judged in place of a second read of the branch tip."""
    if selected_by(cfg, worker_producer, ()):
        return True  # named: no tree read
    if not may_run(cfg, worker_producer):
        return False
    if externally_indexed(cfg):
        live = await tree_producers(repo, cfg.org, cfg.namespace)
        return worker_producer in runnable_producers(cfg, live)
    if rows is None:
        rows = await repo.get_states(cfg.org, cfg.namespace, list(HEAD_KEYS))  # type: ignore[attr-defined]
    tree = published_tree({k: {"value": v} for k, v in rows.items()}, cfg)
    if worker_producer in runnable_producers(cfg, tree):
        return True
    head = str(rows.get("git_head") or "")
    if at_head:
        tip = ""
    elif target:
        tip = target if target != head else ""
    else:
        tip = await _branch_tip(cfg, head)
    return bool(tip) and worker_producer in runnable_producers(
        cfg, await commit_producers(cfg, tip)
    )


async def _branch_tip(cfg: RepoConfig, head: str) -> str:
    """The commit `compiler_target` hands a compiler tier when it is not `head`, else ''.
    The same fallbacks: no head or branch, or a mirror that cannot answer, mean `head`."""
    from server.code.app.index import gitrepo

    if not head or not cfg.git_branch:
        return ""
    try:
        tip = await gitrepo.head_sha(cfg.git_dir, cfg.git_branch)
    except (gitrepo.GitError, OSError):
        return ""
    return tip if tip and tip != head else ""


__all__ = [
    "ALL_MARKERS",
    "EXCLUDED",
    "HEAD_KEYS",
    "MARKERS",
    "OPTED_OUT",
    "PRODUCERS",
    "TREE_KEY",
    "commit_producers",
    "infer_producers",
    "infers_tiers",
    "judged_primary",
    "judged_producers",
    "may_run",
    "publish_tree",
    "published_tree",
    "runnable_producers",
    "selected_by",
    "tier_rules",
    "tree_producers",
    "tree_scope",
    "watermarked_producers",
    "worker_owns",
]
