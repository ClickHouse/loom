"""What `loom code ship` reads on the indexer instance: whether the entry's index is
settled, which shipment the serving entry needs (a complete snapshot or a delta from its
head), and the records of that shipment, built from this instance's own rows.

The serving entry is read through `code.paths_status` without a batch id: its published
head, the stamps and row-shaping settings its rows were recorded at, its shape, the
format version the deployment reads and its newest batch. `server/cli/code_ship.py`
sends the shipment and follows it.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from server import __version__
from server.code.app.index import gitrepo
from server.code.app.index.denylist import scope_at
from server.code.app.index.round_reads import TIER
from server.code.domain.extract.extractor_stamp import (
    extractor_stamp,
    language_stamps,
    stage_stamps,
)
from server.code.domain.index import path_snapshot
from server.code.domain.index.compiler_tiers import state_value
from server.code.domain.index.path_snapshot import PathSnapshot
from server.code.domain.index.repos import RepoConfig
from server.code.domain.index.state import (
    IndexState,
    heal_recorded,
    language_stamp_key,
    stage_stamp_key,
)

# How many paths one round of row reads covers.
PATHS_PER_READ = 100  # not a setting: the store's batched reads take 100 paths a statement

# What sets each key of an entry's shape: on the serving entry the field of
# `code.repo.add`, on this instance's the key of its entry, with the setting that fills it
# when an entry of LOOM_CODE_REPOS_JSON names none.
_SET_BY: dict[str, tuple[str, str]] = {
    "repo": ("repo", "repo and git_remote"),
    "namespace": ("index_namespace", "namespace"),
    "git_branch": ("branch", "git_branch"),
    "path_prefixes": ("path_prefixes", "path_prefixes"),
    "exclude": ("exclude", "exclude, else LOOM_CODE_INGEST_EXCLUDE"),
    "embed_exclude": ("embed_exclude", "embed_exclude, else LOOM_CODE_EMBED_EXCLUDE"),
    "include_contrib": ("include_contrib", "include_contrib"),
    "include_contrib_paths": ("include_contrib_paths", "include_contrib_paths"),
    "exclude_generated": ("exclude_generated", "exclude_generated"),
    "ignore_file": ("ignore_file", "ignore_file, else LOOM_CODE_INGEST_IGNORE_FILE"),
}


def shape_differences(serving: Mapping[str, Any], cfg: RepoConfig) -> list[str]:
    """One line for each thing the serving entry (`serving`, a `code.paths_status`
    answer) and this instance's entry `cfg` differ in, with both values and what sets
    each: the format version, then each key of the shape. Empty when a shipment fits."""
    lines = []
    theirs = int(serving.get("format_version") or 0)
    if theirs != path_snapshot.FORMAT_VERSION:
        lines.append(
            f"format_version: this instance writes {path_snapshot.FORMAT_VERSION} and the "
            f"serving deployment reads {theirs}; run Loom builds that share a format version"
        )
    ours, held = path_snapshot.shape_of(cfg), dict(serving.get("shape") or {})
    for key in sorted({*ours, *held}):
        if ours.get(key) == held.get(key):
            continue
        add_field, entry_key = _SET_BY.get(key, (key, key))
        lines.append(
            f"shape.{key}: this instance's entry has {ours.get(key, '(unset)')} ({entry_key}), "
            f"the serving entry has {held.get(key, '(unset)')} (code.repo.add {add_field})"
        )
    return lines


def unsettled(state: IndexState) -> str:
    """Why this instance's index of the entry, as `state` describes it, is not one to
    ship now; '' when it is: it has a published head, and its rows are at this process's
    extractor stamps with no re-extraction recorded over them."""
    if not state_value(state, "git_head"):
        return "this instance has not indexed the entry yet"
    held = {"extractor_stamp": extractor_stamp()}
    held |= {stage_stamp_key(s): v for s, v in stage_stamps().items()}
    held |= {language_stamp_key(f): v for f, v in language_stamps().items()}
    if heal_recorded(state) or any(state_value(state, k) != v for k, v in held.items()):
        return "this instance is re-extracting the entry's rows at its own extractor stamps"
    return ""


def _set(values: Any) -> dict[str, str]:
    return {str(k): str(v) for k, v in dict(values or {}).items() if v}


def stamps_differ(serving: Mapping[str, Any]) -> bool:
    """Whether the serving entry's rows were recorded at other extractor stamps or
    row-shaping settings than this process builds with. A delta applies only at the
    recorded ones; a stage or family the serving deployment lists with no stamp is one
    the last complete snapshot did not record."""
    return (
        str(serving.get("extractor_stamp") or "") != extractor_stamp()
        or _set(serving.get("stage_stamps")) != _set(stage_stamps())
        or _set(serving.get("language_stamps")) != _set(language_stamps())
        or dict(serving.get("settings") or {}) != path_snapshot.row_settings()
    )


def complete_reason(serving: Mapping[str, Any], *, forced: bool) -> str:
    """Why the serving entry needs a complete snapshot, read from its status alone; ''
    when a delta from its head may do (`plan` then asks the mirror)."""
    if forced:
        return "a complete snapshot was asked for"
    if not serving.get("git_head"):
        return "the serving entry has no index yet"
    if stamps_differ(serving):
        return "the serving entry's rows are at other extractor stamps or row-shaping settings"
    if serving.get("status") == "failed":
        return f"the serving entry's newest shipment failed: {serving.get('error') or 'unknown'}"
    return ""


@dataclass(frozen=True)
class Plan:
    """A shipment to build: a complete snapshot, or a delta of `paths` from `base`."""

    complete: bool
    base: str = ""
    paths: tuple[str, ...] = ()
    why: str = ""


async def plan(
    repo: Any,
    cfg: RepoConfig,
    model: str,
    git_dir: str,
    head: str,
    serving: Mapping[str, Any],
    *,
    forced: bool,
    since: int | None,
    listed: Sequence[str] = (),
) -> Plan | None:
    """The shipment the serving entry needs to reach this instance's `head`; None when it is
    there and nothing changed since. `since` is the row version that the rows of the batch
    the serving entry applied last were read after, so the serving entry holds every row
    written before it; None when that batch is not one the sender records.

    A delta holds the paths `git diff` names between the serving head and `head` and the
    `listed` paths, each within the entry's scope, and every path with a row written after
    `since`, in scope or not: the indexer also rewrites rows of paths no commit names (a
    dependent re-extracted, a path its rules now refuse retired, a heal). With equal heads
    it is a delta at the same commit."""
    if why := complete_reason(serving, forced=forced):
        return Plan(complete=True, why=why)
    if since is None:
        why = "the spool does not record the batch the serving entry applied last"
        return Plan(complete=True, why=why)
    base = str(serving["git_head"])
    if not await gitrepo.first_parent_ancestor(git_dir, base, head):
        why = f"the serving head {base[:12]} is not on this instance's history of {head[:12]}"
        return Plan(complete=True, why=why)
    changed = set(listed)
    if base != head:
        changed.update(e.path for e in await gitrepo.diff_files(git_dir, base, head))
    paths = set(await repo.paths_written_since(cfg.org, cfg.namespace, since, model, TIER))
    if changed:
        in_scope = await scope_at(cfg, head)
        paths.update(p for p in changed if in_scope(p))
    if base == head and not paths:
        return None
    return Plan(complete=False, base=base, paths=tuple(sorted(paths)))


async def records(repo: Any, cfg: RepoConfig, model: str, paths: list[str]) -> list[PathSnapshot]:
    """The record of each of `paths` from this instance's live rows, in that order: the
    path's snapshot, or a deleted path when it holds no live file row. The chunks are the
    ones under the label `model` embeds; symbols and edges are the parser tier's."""
    org, ns = cfg.org, cfg.namespace
    files = await repo.live_files_for_paths(org, ns, paths)
    chunks = await repo.live_chunks_for_paths(org, ns, paths, model)
    symbols = await repo.live_symbols_for_paths(org, ns, paths, TIER)
    edges = await repo.live_edges_for_paths(org, ns, paths, TIER)
    misses = await repo.live_call_misses_for_paths(org, ns, paths)
    guards = await repo.live_call_guards_for_paths(org, ns, paths)
    facets = await repo.live_facets_for_paths(org, ns, paths)
    contracts = await repo.live_contracts_for_paths(org, ns, paths)
    out = []
    for path in paths:
        if not files.get(path):
            out.append(path_snapshot.deleted_record(path))
            continue
        out.append(
            path_snapshot.record_of(
                path,
                files[path][0],
                chunks.get(path, []),
                symbols.get(path, []),
                edges.get(path, []),
                misses.get(path, []),
                guards.get(path, []),
                facets.get(path, []),
                contracts.get(path, []),
            )
        )
    return out


async def live_paths(repo: Any, cfg: RepoConfig) -> AsyncIterator[list[str]]:
    """Every live path of this instance's index of the entry, `PATHS_PER_READ` at a
    time, in order."""
    after = ""
    while page := await repo.live_paths_page(cfg.org, cfg.namespace, after, PATHS_PER_READ):
        yield page
        after = page[-1]


async def header_fields(
    cfg: RepoConfig, git_dir: str, state: IndexState, head: str, plan: Plan
) -> dict[str, Any]:
    """A shipment's header but its part and path counts: the commit, the base of a
    delta, this process's build, extractor stamps and row-shaping settings, the entry's
    shape, and from the mirror the fetched tip, how far the head is behind it and the
    head's first-parent chain. A tip or a chain git cannot read is left out."""
    clone = state.get("clone_head") or {}
    tip = str(clone.get("value") or "") if clone.get("detail") == cfg.git_branch else ""
    try:
        ahead = await gitrepo.commit_count_between(git_dir, head, tip) if tip else -1
    except (gitrepo.GitError, ValueError):
        ahead = -1
    chain: list[tuple[str, int]] = []
    try:
        chain = await gitrepo.first_parent_times(git_dir, head, path_snapshot.CHAIN_MAX)
    except (gitrepo.GitError, ValueError):
        pass
    return {
        "format_version": path_snapshot.FORMAT_VERSION,
        "commit_sha": head,
        "base_sha": plan.base,
        "complete": plan.complete,
        "build": __version__,
        "extractor_stamp": extractor_stamp(),
        "stage_stamps": stage_stamps(),
        "language_stamps": language_stamps(),
        "shape": path_snapshot.shape_of(cfg),
        "settings": path_snapshot.row_settings(),
        "remote_head": tip if ahead >= 0 else "",
        "ahead": ahead,
        "chain": chain,
    }
