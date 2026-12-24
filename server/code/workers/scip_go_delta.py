"""Per-merge compiler-tier freshness for Go.

`code_scip_delta` keeps the C++ compiler tier current, `code_scip_ts_delta`
 the TypeScript one. This worker is the Go row: for every
repository entry whose `scip_producer` is "go" it compares `git_head` with
`scip_commit_go`, moves the configured checkout to `git_head` (fetching from
the LOCAL bare clone code_ingest already advanced — never the network),
works out which Go modules the window touched (the nearest `go.mod` above
every changed `.go` / `go.mod` / `go.sum`, and each module in the directory of a
changed `go.work` or `go.work.sum` or below it, or of any `go.work` where a `go.mod` or
`go.sum` changed, as a workspace can use a module outside its directory, a module or
workspace file that is a link counting as changed where the window changed what it reads,
`_linked_module_files`; the first run with no watermark is every module),
runs `run_go_monorepo_delta.sh` in DELTA_OUT_DIR mode over those modules only
(scip-go per module, repository-relative paths, generated documents dropped) and
applies each module's JSON delta in-process through the same validated apply path the
upload ops use.

scip-go indexes a module whole (a type-checked build), so a window that
touched three of hundreds of modules costs three module builds, not the tree; the
module cache under `code_scip_go_modcache` makes the second build of a
module cheap. A module whose `go mod download` fails (a `replace` onto a
path the checkout lacks) is skipped by the runner and named in the pass
outcome, never fatal to the pass; it fails the tier's health record (kind `module`)
until a run builds again. One that fails only for a dependency this host cannot
fetch (a private repository) is noted instead (state `unavailable`), not failed.
The watermark moves on without either, and without a module whose delta is held; each
such module's changed files that the tier holds rows for are marked stale (every one of
its files with rows in a full run, or when the window changed its own `go.mod` or
`go.sum`, or a `go.work` or `go.work.sum` in its directory or above it) until a delta
of the module applies them, or a later run from the same base builds the module
(`_mark_unbuilt`). A changed file with rows that a module's build
leaves out of its index (a build constraint, this host's platform, a generated file the
entry drops), and in a full run each file with rows that a module it built does not
index, is marked stale as a skipped document is, its rows kept for another producer's
build that may compile it, or retired when git deleted it (`_apply_run`). Each Go file
of the window that no module of the target holds, as when the window removed the
`go.mod` above it, is in no build, and its rows are retired (`_runs`). A removed
module's files that the nearest module above it now holds run with that module as
changed files do (`_handed_on`). A module that failed is kept under
`scip_commit_go_retry` with the base of the window it failed in, written before its
files' unbuilt marks, and every later pass runs it again from that base until it builds,
whether or not the branch moved, or in full once a window removed a module that leaves
it a file that base's run would miss (`_rebuilt_whole`), or once a pass wrote its rows
and stopped before it dropped the module from the key: those rows hold that pass's
build, so the pass owes it from a full run's base in the key before the first apply of
its run (`_owe_whole`), and every later pass keeps that until a run of it builds the
module in full. A pass that read the key before another pass wrote a module there keeps
that entry past its move unless a run of it built the module from the entry's base or
in full, and owes in full a module the two name from different commits; one the key
owes in full where the pass's map did not, as another pass may have written its rows,
has its files with rows marked stale (`_absorb`, `_still_owed`, `_keep_owed_whole`). A
module still owed whose `go.mod` the target lacks leaves the key at the pass's write
after its move (`_owe_after_move`), and each module holding one of its files marked
from the entry's base, or from any base where the entry owes it in full, is owed in
its place from the entry's base, or in full where the pass's map owes the holder from
another commit, whether the pass read the entry or another pass wrote it since
(`_known_retry`, `_absorb`, `_of_checkout`), but for a file the window from the watermark
hands on or deletes with it, which that window's runs answer for. A pass that stops
before its move leaves that window to the next pass, whose target can put the `go.mod`
back, so the key keeps the entry until that write; where a pass stops between its move
and that write, the next pass reads it as an entry no window from the moved watermark
takes out (`_known_retry`). A module whose delta applied is built, whatever line of the
output names it failed. A module noted `unavailable` runs again when a window changes it,
or with a module that failed or was held beside it. A module failure that no retry
key names clears the watermark, so every module runs until a run gets as far as naming
the modules that failed; the commit it clears is kept first (`DELETED_SINCE`), so the
full run, in that pass or a later one, still retires the Go files the branch deleted
since, and so does a pass that finds the watermark set to its target since by another
writer. Each refused delta holds the run it came from (a retry's base, or the window's),
and a pass runs the runs that are not held. A held module is still owed. Every pass
writes the record its own modules give, whatever record it finds (`_record_pass`): a
module that failed to build in it (kind `module`), else a held run (`file_refused`,
whose fix names the cap to raise), else a module it could not fetch (`unavailable`),
else ok. The record names the held and unreachable modules of the pass beside its
kind's own. A pass of one run held whole writes the hold's record the same way. A
`module` record beside a hold keeps the refusal's own line.

House rule: the SERVER never parses protobuf — scip-go and the
conversion run in subprocesses; the worker consumes the JSON deltas.
The worker is enabled by default; entries on a host without the Go toolchain
or scip-go skip cleanly.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import os
import posixpath
import sys
import tempfile
import urllib.parse
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from server.code.app.index import tier_caches
from server.code.app.index.compiler_tier import (
    BaseUnknown,
    TierDegraded,
    Watermark,
    checkout_fetch_args,
    compiler_target,
    fetch_timeout_s,
    git,
    harness_failure,
    open_tier_delta,
    passthrough_env,
    read_watermark,
    refusal_held,
    resolve_checkout,
    restamp_current,
    run_harness,
    run_tier,
    target_stamp,
)
from server.code.app.index.entry_lock import (
    built_from,
    check_unmoved,
    claim_tier_rows,
    give_pass_apply_up,
    pass_move_detail,
)
from server.code.app.index.gitrepo import (
    UNQUOTED_PATHS,
    auth_env,
    communicate_or_kill,
    git_args,
    git_config_env,
    nul_fields,
)
from server.code.app.index.output_mask import Unmasked
from server.code.app.index.sandbox import tool_mounts
from server.code.app.index.tier_health import error_text, note_unavailable
from server.code.app.index.untrusted_files import FileRefused
from server.code.domain.index.compiler_tiers import owns_path, pass_moved
from server.code.domain.index.state import REVISION_MARK, SCIP_STALE_PREFIX
from server.code.domain.index.tier_health import (
    REFUSAL_HELD,
)
from server.core.ch import own_write_reads
from server.core.datetimes import utc_now
from server.core.listed_names import quoted_name
from server.core.paths import SCIP_HARNESS_DIR
from server.settings import settings

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Collection, Iterable
    from datetime import datetime

    from server.code.domain.index.repos import RepoConfig
    from server.code.domain.index.tier_health import TierHealth
    from server.code.store.index import CodeRepo

logger = logging.getLogger("loom.workers.code_scip_go_delta")

_HARNESS = SCIP_HARNESS_DIR / "run_go_monorepo_delta.sh"
PRODUCER = "go"
WATERMARK = "scip_commit_go"
# module dir -> the base of the window it failed in ("" for a full run), as JSON
RETRY = f"{WATERMARK}_retry"
# the commits of the watermarks a module failure cleared, and of an upload's whose window
# the checkout could not read, as a JSON list: the Go files the branch deleted since each
# are still to retire (`_retire_deleted`)
DELETED_SINCE = f"{WATERMARK}_deleted_since"
_MODULE_FILES = ("go.mod", "go.sum")
# The files of a Go workspace. The go command looks for a `go.work` from the directory it
# runs in up, so one is read for each module in its directory or below it
# (`_workspace_changed`).
_WORKSPACE_FILES = ("go.work", "go.work.sum")
# A mark `_mark_unbuilt` writes holds this and the base of the run that did not build the
# file's module; a delta that skips a document marks it with the delta's commit instead.
_UNBUILT = "unbuilt:"
# The harness's marker of a module whose step failed, by its suffix, and the failure it
# reads as when the output no longer holds the module's line (a fetch failure then fails
# the tier: only the line tells a dependency this host cannot fetch).
_FAILED_STEPS = {"download": "go mod download failed", "scip-go": "scip-go failed"}


@dataclass
class CodeScipGoDeltaResult:
    repos_checked: int = 0
    deltas_applied: int = 0
    modules_indexed: int = 0
    skipped: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    # modules the runner could not build (`go mod download` / scip-go failed)
    modules_skipped: list[str] = field(default_factory=list)


async def run_pass() -> CodeScipGoDeltaResult:
    return await run_tier(
        "code_scip_go_delta",
        PRODUCER,
        WATERMARK,
        CodeScipGoDeltaResult(),
        _run_repo,
        gc_checkout=True,
        extras=lambda r: {
            "modules_indexed": r.modules_indexed,
            "modules_skipped": r.modules_skipped[:5],
        },
    )


def _resolve_paths(cfg: RepoConfig) -> tuple[Path, Path, str | None]:
    """(checkout, bare clone, missing), in a thread. The module cache root and the
    toolchain are checked here too: the pass skips, never errors, where
    tier_caches.unsafe_root refuses the root, and on a host without `go` or scip-go."""
    checkout, bare, missing = resolve_checkout(cfg, PRODUCER)
    if missing:
        return checkout, bare, missing
    root = settings.code_scip_go_modcache
    if reason := tier_caches.unsafe_root(root, "code_scip_go_modcache"):
        return checkout, bare, f"code_scip_go_modcache {root}: {reason}"
    if not _which("go", settings.code_scip_go_bin_dir):
        return checkout, bare, "go toolchain not found (code_scip_go_bin_dir)"
    if not _which(settings.code_scip_go_path, settings.code_scip_go_bin_dir):
        return checkout, bare, f"scip-go not found at {settings.code_scip_go_path}"
    return checkout, bare, None


def _which(name: str, extra_dir: str) -> bool:
    p = Path(name)
    if p.is_absolute():
        return p.exists()
    dirs = ([extra_dir] if extra_dir else []) + os.environ.get("PATH", "").split(os.pathsep)
    return any((Path(d) / name).exists() for d in dirs if d)


def modules_for_window(
    changed: list[str], module_dirs: list[str], workspaces: Collection[str] = ()
) -> list[str]:
    """The module directories a window's changed paths fall under: the
    nearest `go.mod` directory above each path (the module index rule, `_nearest`), and
    each module in the directory of a `go.work` or `go.work.sum` the window added, changed
    or deleted, or below it (`_workspace_changed`), and in each of `workspaces`, the
    workspaces a changed `go.mod` or `go.sum` can be in (`_sibling_workspaces`), or below it,
    '.' for the root module; pure, sorted, deduplicated. The go command reads that
    workspace for each such module, whether its `use` directives name the module, which
    then builds against the workspace's modules and `replace` directives, or not, and it
    refuses the module."""
    dirs = {d.strip("/") for d in module_dirs}
    out: set[str] = set()
    for path in changed:
        # the suffix in upper or lower case, as the freshness read assigns a file its tier
        if owns_path("go", path) or posixpath.basename(path) in _MODULE_FILES:
            if module := _nearest(path, dirs):
                out.add(module)
    if workspaces or any(posixpath.basename(p) in _WORKSPACE_FILES for p in changed):
        reach = set(changed)
        out |= {d or "." for d in dirs if _module_file_changed(d or ".", reach, workspaces)}
    return sorted(out)


async def _sibling_workspaces(checkout: Path, changed: Collection[str]) -> set[str]:
    """The directories ('' for the root) of the workspaces a changed `go.mod` or `go.sum`
    among `changed` can be in: where one changed, each `go.work` the checkout tracks at the
    target (`_workspace_dirs`) or `changed` holds (one the window deleted, or added). In
    workspace mode the go command runs MVS over the requirements of every module the
    `go.work` uses and applies their `replace` directives workspace-wide, so the change can
    move the edges of each module of it, and a `go.work` can use a module outside its
    directory (`use ../b`): none is read, as the server's marks read none
    (`scip_apply._reaching`). Every module in that directory or below it stands for those
    that read the `go.work`, as one outside it reads no `go.work` there."""
    named = [p.rpartition("/") for p in changed]
    if not any(name in _MODULE_FILES for _, _, name in named):
        return set()
    found = await _workspace_dirs(checkout)
    return {*found, *(d for d, _, name in named if name == "go.work")}


def module_files(paths: Iterable[str], module_dirs: list[str], modules: set[str]) -> list[str]:
    """The Go files among `paths` whose module (`modules_for_window`'s rule) is one of
    `modules`; pure, sorted, deduplicated. Each path costs its depth (`_by_module`): a
    caller with a pass's every path, or a module's, calls it in a thread."""
    grouped = _by_module(paths, module_dirs)
    return sorted({p for m in modules for p in grouped.get(m, ())})


def removed_modules(changed: Iterable[str], module_dirs: list[str]) -> set[str]:
    """The modules a window removed: the directory of each `go.mod` among its `changed`
    paths that is no module of the target (`module_dirs`), '.' for the root; pure."""
    have = {d.strip("/") or "." for d in module_dirs}
    gone = {posixpath.dirname(p) or "." for p in changed if posixpath.basename(p) == "go.mod"}
    return gone - have


def _by_module(paths: Iterable[str], module_dirs: list[str]) -> dict[str | None, set[str]]:
    """The Go files among `paths` by their module (`modules_for_window`'s rule), under None
    those no module holds."""
    dirs = {d.strip("/") for d in module_dirs}
    out: dict[str | None, set[str]] = {}
    for p in paths:
        if owns_path("go", p):
            out.setdefault(_nearest(p, dirs), set()).add(p)
    return out


def _nearest(path: str, dirs: set[str]) -> str | None:
    """The nearest of the module `dirs` ('' for the root) above `path`, '.' for the root
    module: the path's directories walked up against the set, so a path costs its depth,
    not the number of modules."""
    d = path
    while d:
        d = posixpath.dirname(d)
        if d in dirs:
            return d or "."
    return None


def _module_file_changed(
    module: str, changed: Collection[str], workspaces: Collection[str] = ()
) -> bool:
    """Whether `changed` holds the module's own `go.mod` or `go.sum`, or a `go.work` or
    `go.work.sum` in its directory or one above it (`_workspace_changed`), or the module is
    in one of `workspaces` or below it, those a changed `go.mod` or `go.sum` can be in
    (`_sibling_workspaces`), any of which can move any edge of it: `run_go_monorepo_delta.sh`
    then indexes every file of the module."""
    prefix = "" if module == "." else f"{module}/"
    if any(prefix + name in changed for name in _MODULE_FILES):
        return True
    return _workspace_changed(module, changed) or not set(workspaces).isdisjoint(_dirs_up(module))


def _workspace_changed(module: str, changed: Collection[str]) -> bool:
    """Whether `changed` holds a `go.work` or `go.work.sum` in the module's directory or
    one above it: the go command reads the first `go.work` it finds from the directory it
    runs in, the module's in its build, up, and the workspace's modules and `replace`
    directives can retarget any import of the module with no file of it changed. A nearer
    `go.work` the window left as it was, which the go command finds first, is not looked
    for: the module builds again."""
    return any(
        posixpath.join(d, name) in changed for d in _dirs_up(module) for name in _WORKSPACE_FILES
    )


def _dirs_up(module: str) -> list[str]:
    """The module's directory ('.' or '' for the root) and each above it, '' for the root:
    those a workspace file the go command reads for the module can be in."""
    d = "" if module == "." else module
    out = [d]
    while d:
        d = posixpath.dirname(d)
        out.append(d)
    return out


async def _module_dirs(checkout: Path) -> list[str]:
    """The directories of the `go.mod` files the checkout tracks, '' for the root, but one
    whose name is not UTF-8: the harness's own listing drops it and no tier holds rows
    under it, and read with a replacement character it would be a directory a run named
    could not enter. A git failure raises: an empty answer would place no file in a module,
    so a module that did not build would mark none of its files (`_mark_unbuilt`)."""
    return await _tracked_dirs(checkout, "go.mod")


async def _workspace_dirs(checkout: Path) -> list[str]:
    """The directories of the `go.work` files the checkout tracks, read as `_module_dirs`
    reads those of its `go.mod` files: a git failure raises, as an empty answer would leave
    unbuilt each module of a workspace that a changed `go.mod` can move."""
    return await _tracked_dirs(checkout, "go.work")


async def _tracked_dirs(checkout: Path, name: str) -> list[str]:
    proc = await asyncio.create_subprocess_exec(
        "git",
        *UNQUOTED_PATHS,
        "-C",
        str(checkout),
        "ls-files",
        "-z",
        "--",
        name,
        f"**/{name}",
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        env=auth_env(),
    )
    out, _err = await communicate_or_kill(proc, timeout_s=settings.code_git_timeout_s)
    if proc.returncode != 0:
        raise RuntimeError(f"git ls-files exit {proc.returncode}")
    dirs: set[str] = set()
    for raw in filter(None, out.split(b"\0")):
        with contextlib.suppress(UnicodeDecodeError):
            dirs.add(posixpath.dirname(raw.decode()))
    return sorted(dirs)


async def _linked_module_files(
    checkout: Path, changed: Collection[str], dirs: list[str], base: str
) -> list[str]:
    """The module and workspace files the builds of the checkout's modules `dirs` read
    (each module's `go.mod` and `go.sum`, and each `go.work` and `go.work.sum` in its
    directory or above it) that are links `changed`, the window from `base`, leaves out
    and whose read it can have moved: it changes a name the read passes (`_link_reads`),
    a directory, a link or the file it ends at, or the read passes a directory before
    another name that `base` holds as no directory, or the read leaves the checkout, loops
    or ends at no file, as no diff of the checkout shows what it reads. `a/go.mod` linking
    to `a/module.txt` changes with an edit of `module.txt` alone, which git reports as a
    change of that file only, and so does the build that reads it, as the harness's
    `link_reads` reads it. A directory below which the read passes a link or ends at a
    file the window leaves is one `base` holds too. Each costs a look at the checkout, in
    a thread, and the other directories the reads pass one read of `base`'s tree
    (`_trees_at`); a git failure raises."""
    if not changed:
        return []
    asked = set(changed)

    def walked() -> dict[str, tuple[set[str], set[str]] | None]:
        read = {posixpath.join(m, name) for m in dirs for name in _MODULE_FILES}
        read |= {
            posixpath.join(d, name) for m in dirs for d in _dirs_up(m) for name in _WORKSPACE_FILES
        }
        walks: dict[str, tuple[set[str], set[str]] | None] = {}
        for p in sorted(read - asked):
            if os.path.islink(checkout / p):
                walks[p] = walk = _link_reads(checkout, p)
                if walk:  # a link or the end the window left holds its directories at both ends
                    names, passed = walk
                    held = {d for n in names - passed for d in _dirs_up(n)[1:]}
                    walks[p] = (names, passed - held)
        return walks

    walks = await asyncio.to_thread(walked)
    trees = await _trees_at(checkout, base, {d for walk in walks.values() if walk for d in walk[1]})
    return [
        p
        for p, walk in walks.items()
        if walk is None or not walk[0].isdisjoint(asked) or not walk[1] <= trees
    ]


async def _trees_at(checkout: Path, commit: str, names: Collection[str]) -> set[str]:
    """Those of `names` that `commit` holds as directories, by one `git cat-file
    --batch-check` in the checkout; one no line can name (a newline) is none. A git
    failure raises: read as no directory, each would build its module whole."""
    asked = sorted(n for n in names if "\n" not in n)
    if not asked:
        return set()
    proc = await asyncio.create_subprocess_exec(
        "git",
        "-C",
        str(checkout),
        "cat-file",
        "--batch-check=%(objecttype)",
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        env=auth_env(),
    )
    payload = b"".join(f"{commit}:{n}\n".encode() for n in asked)
    out, _err = await communicate_or_kill(proc, payload, timeout_s=settings.code_git_timeout_s)
    if proc.returncode != 0:
        raise RuntimeError(f"git cat-file exit {proc.returncode}")
    return {n for n, kind in zip(asked, out.split(b"\n"), strict=False) if kind == b"tree"}


def _link_reads(checkout: Path, path: str) -> tuple[set[str], set[str]] | None:
    """The checkout-relative names a read of `path` passes, each name on the way, a
    directory, a link or the file it ends at, and the directories among them it passes
    before another name, walked a name at a time as the kernel walks them, a link's
    target read from the directory that holds the link. A directory counts as a link
    does: `a/go.mod` leading to `config/../module.txt` reads `v1/module.txt` while
    `a/config` links to `../v1/dir`, and `a/module.txt` once a directory replaces that
    link, a window git reports as changes of `a/config` and the files below it, and the
    read stops working once `a/config` is no directory. None where the walk leaves the
    checkout (an absolute target, a `..` past its root), passes more links than the
    kernel follows, passes a name that is no directory before another name, or ends at
    no file."""
    rest = path.split("/")
    at: list[str] = []  # the names walked so far, none of them a link
    names: set[str] = set()
    passed: set[str] = set()
    hops = 0
    while rest:
        name = rest.pop(0)
        if name in ("", "."):
            continue
        if name == "..":
            if not at:
                return None
            at.pop()
            continue
        step = "/".join([*at, name])
        names.add(step)
        if os.path.islink(checkout / step):
            target = os.readlink(checkout / step)
            if os.path.isabs(target) or (hops := hops + 1) > 40:  # the kernel's ELOOP
                return None
            rest = [*target.split("/"), *rest]
            continue
        if rest:
            if not os.path.isdir(checkout / step):  # the kernel's ENOENT or ENOTDIR
                return None
            passed.add(step)
        at.append(name)
    if not os.path.isfile(checkout / "/".join(at)):
        return None
    return names, passed


async def _tracked_files(checkout: Path, modules: set[str]) -> list[str]:
    """The files the checkout tracks under the directories `modules` ('.' for the root),
    each read as written. A git failure raises: an empty answer would mark nothing."""
    proc = await asyncio.create_subprocess_exec(
        "git",
        *UNQUOTED_PATHS,
        "--literal-pathspecs",
        "-C",
        str(checkout),
        "ls-files",
        "-z",
        "--",
        *sorted(modules),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        env=auth_env(),
    )
    out, _err = await communicate_or_kill(proc, timeout_s=settings.code_git_timeout_s)
    if proc.returncode != 0:
        raise RuntimeError(f"git ls-files exit {proc.returncode}")
    return nul_fields(out.decode("utf-8", "replace"))


async def _handed_on(checkout: Path, changed: Iterable[str], module_dirs: list[str]) -> list[str]:
    """The Go files the checkout tracks that a module the window removed held
    (`removed_modules`: of the target's modules and the removed ones, the nearest above the
    file is a removed one). The nearest module of the target above that one holds each
    now, and its run indexes it (`run_go_monorepo_delta.sh`), or no module does. A git
    failure raises."""
    if not (gone := removed_modules(changed, module_dirs)):
        return []
    tracked = await _tracked_files(checkout, gone)
    return await asyncio.to_thread(_of_removed, tracked, gone, module_dirs)


def _of_removed(paths: Iterable[str], gone: set[str], module_dirs: list[str]) -> list[str]:
    """The Go files among `paths` that one of the modules a window removed (`gone`, '.' for
    the root) held: of the target's modules (`module_dirs`) and the removed ones, the
    nearest above the file is a removed one; pure."""
    # a removed root module's directory is the whole tree
    either = [*module_dirs, *("" if d == "." else d for d in gone)]
    return module_files(paths, either, gone)


async def _answered(
    repo: CodeRepo, cfg: RepoConfig, checkout: Path, base: str, target: str, dirs: list[str]
) -> set[str]:
    """The paths a run from `base` to `target` answers for, over the target's modules
    `dirs`: in a window, each it changed, each module or workspace file that is a link
    whose read reaches one of those (`_linked_module_files`), and each a module it removed
    handed on (`_handed_on`); in a full run (`base` ""), each the tier holds a compiler row for, a
    symbol or an edge alone (`live_scip_rowed_paths`), read under the pass's claim on the
    tier's rows (`claim_tier_rows`): a pass that held them before can have written the
    first rows of a file and stopped before its move, at the watermark's own commit (an
    apply no claim marks). A full run reads them once its harness ran (`_apply_run`), so
    the claim lands before its first apply would take it, and the pass then holds the rows
    from this read through its later runs' builds; a held full run reads them after every
    run (`_build`)."""
    if not base:
        await claim_tier_rows(repo, cfg.org, cfg.namespace)
        with own_write_reads():
            return await repo.live_scip_rowed_paths(cfg.org, cfg.namespace)
    changed = await _changed_paths(checkout, base, target)
    changed += await _linked_module_files(checkout, changed, dirs, base)
    return {*changed, *await _handed_on(checkout, changed, dirs)}


async def _answers_of(
    answers: dict[str, set[str]],
    repo: CodeRepo,
    cfg: RepoConfig,
    checkout: Path,
    window: tuple[str, str],
    dirs: list[str],
) -> set[str]:
    """`_answered` for the run over `window` (its base and target), read once a pass:
    `answers` keeps each base's for the pass's later steps (`_apply_run`,
    `_mark_unbuilt`)."""
    base, target = window
    if base not in answers:
        answers[base] = await _answered(repo, cfg, checkout, base, target, dirs)
    return answers[base]


async def _changed_paths(
    repo_dir: Path, base: str, head: str, *, deleted_only: bool = False
) -> list[str]:
    """Paths changed in `base..head` (with `deleted_only`, those it deletes), read in the
    repository at `repo_dir`, the bare clone or a checkout, but one whose name is not
    UTF-8: no tier holds rows under it, and read with a replacement character it can spell
    a live file, whose rows a deletion would retire. A base it cannot resolve is
    `BaseUnknown` (the next run indexes in full); any other git failure raises, so an
    empty answer never advances the watermark past a window."""
    proc = await asyncio.create_subprocess_exec(
        "git",
        *UNQUOTED_PATHS,
        "-C",
        str(repo_dir),
        *git_args("diff"),
        "--name-only",
        "-z",
        "--no-renames",
        *(["--diff-filter=D"] if deleted_only else []),
        "--end-of-options",
        base,
        head,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        env=auth_env(),
    )
    out, _err = await communicate_or_kill(proc, timeout_s=settings.code_git_fetch_timeout_s)
    if proc.returncode != 0:
        if not await _has_commit(repo_dir, base):
            raise BaseUnknown(f"base commit {base[:12]} not in {quoted_name(str(repo_dir))}")
        raise RuntimeError(f"git diff {base[:12]}..{head[:12]} exit {proc.returncode}")
    paths: list[str] = []
    for raw in filter(None, out.split(b"\0")):
        with contextlib.suppress(UnicodeDecodeError):
            paths.append(raw.decode())
    return paths


async def _has_commit(checkout: Path, sha: str) -> bool:
    proc = await asyncio.create_subprocess_exec(
        "git",
        "-C",
        str(checkout),
        "cat-file",
        "-e",
        f"{sha}^{{commit}}",
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
        env=auth_env(),
    )
    await communicate_or_kill(proc, timeout_s=settings.code_git_timeout_s)
    return proc.returncode == 0


async def _kept_when_nothing_built(repo: CodeRepo, cfg: RepoConfig) -> bool:
    """Whether a pass that builds nothing leaves the tier's record as it is: it holds a
    module that would not build (kind `module`) or a module whose dependency cannot be
    fetched (`unavailable`). Any other record such a pass clears."""
    record = await _tier_record(repo, cfg)
    if record is None:
        return False
    return record.state == "unavailable" or (record.failing and record.kind == "module")


async def _tier_record(repo: CodeRepo, cfg: RepoConfig) -> TierHealth | None:
    from server.code.domain.index import tier_health

    raw = await repo.get_state(cfg.org, cfg.namespace, tier_health.state_key(PRODUCER))
    return tier_health.parse(PRODUCER, raw or "")


async def _unnamed_module_failure(repo: CodeRepo, cfg: RepoConfig) -> bool:
    """Whether the tier fails on a module that no retry key names: the record of a
    build that did not keep its failed modules."""
    record = await _tier_record(repo, cfg)
    return record is not None and record.failing and record.kind == "module"


async def _retry(repo: CodeRepo, cfg: RepoConfig) -> dict[str, str]:
    """The modules an earlier pass could not build: module dir -> the base of the
    window it failed in ("" for a full run)."""
    raw = await repo.get_state(cfg.org, cfg.namespace, RETRY)
    try:
        owed = json.loads(raw) if raw else {}
    except ValueError:
        return {}
    return {str(k): str(v) for k, v in owed.items()} if isinstance(owed, dict) else {}


async def _known_retry(
    repo: CodeRepo,
    cfg: RepoConfig,
    dirs: list[str],
    retry: dict[str, str],
    vacated: Collection[str],
) -> dict[str, str]:
    """The stored retry map without the keys that are no `go.mod` dir of the checkout
    (`dirs`), each module of the checkout that holds a file one of them marked owed in its
    place (`_of_checkout`). A build that ran beside this one can have stored a name such
    as `../x`, and every retry pass would select it again. A window can also take out the
    `go.mod` of a module still owed, leaving its files to the module above it, and where
    the module was added after the watermark's commit no window from there names them
    (`_handed_on` reads no `go.mod` change): the run of the module that holds them now ends
    their marks (`_end_unbuilt`, or, for a module owed in full, its run's apply of each
    file, `_apply_run`), or the module stays owed. Where the window from the watermark
    names the removal, it hands each such file on or deletes it (`vacated`, `_runs`),
    and no module is owed for it: the window's run of the module that holds it applies
    or retires it, which ends its mark (`apply_delta`), or leaves the module owed from
    the window's base, whose run answers for the file again, or the module's retry
    answers for it, run in full where its base's run does not (`_rebuilt_whole`). The
    pass's writes of the key, each under its claim (`_put_retry`), keep the dropped keys
    as the key holds them until its move has landed (`_absorb`), and the one after the
    move leaves them out (`_owe_after_move`); the log counts them and does not name them."""
    kept, dropped = await _of_checkout(repo, cfg, dirs, retry, vacated)
    if dropped:
        logger.warning(
            "code_scip_go_delta: %s: %d stored retry keys are not modules of the checkout; "
            "not run, dropped once the move lands",
            cfg.namespace,
            len(dropped),
        )
    return kept


async def _of_checkout(
    repo: CodeRepo,
    cfg: RepoConfig,
    dirs: list[str],
    owed: dict[str, str],
    vacated: Collection[str],
) -> tuple[dict[str, str], dict[str, str]]:
    """`owed`, a retry map, without its keys that are no `go.mod` dir of the checkout
    (`dirs`), and the entries of those. In their place each module of the checkout that
    holds a file under such a key's directory marked from that key's base, or from any
    base for a key owed in full (`_unbuilt_under`), is owed from that key's base, or in
    full where the map owes it from another, as no run from either base ends the other's
    marks, but for a file of `vacated`, one a module the window from the watermark
    removed held, which that window's runs answer for (`_known_retry`)."""
    known = {d or "." for d in dirs}
    kept = {m: base for m, base in owed.items() if m in known}
    dropped = {m: base for m, base in owed.items() if m not in known}
    answered = set(vacated)
    for base in sorted(set(dropped.values())):
        gone = [m for m, at in dropped.items() if at == base]
        left = await _unbuilt_under(repo, cfg, base, gone) - answered
        for module in filter(None, await asyncio.to_thread(_by_module, left, dirs)):
            kept[module] = base if kept.get(module, base) == base else ""
    return kept, dropped


async def _unbuilt_under(repo: CodeRepo, cfg: RepoConfig, base: str, gone: list[str]) -> set[str]:
    """The files under the directories of the modules `gone` marked unbuilt from `base`
    (`_mark_unbuilt`), or from any base where `base` is a full run's "": a module owed in
    full can have been owed from a commit before (`_owe_whole`, `_absorb`,
    `_owe_before_move`), whose marks stand, and a full run of the module that holds such a
    file now applies or retires it, or marks it as a skipped document, in place of that
    mark (`_apply_run`). A skipped document's mark and a revision mark are no unbuilt
    marks, and the read leaves them out; the paths are matched off the event loop, as the
    marks of every module can be many."""
    with own_write_reads():  # a stopped pass can have written them just now
        marked = await repo.scip_stale_marks(  # a base is a whole sha, or "" for every base
            cfg.org, cfg.namespace, PRODUCER, value_prefix=_UNBUILT + base
        )
    return await asyncio.to_thread(
        lambda: {p for p in marked if any(m == "." or p.startswith(f"{m}/") for m in gone)}
    )


async def _absorb(
    repo: CodeRepo,
    cfg: RepoConfig,
    dirs: list[str],
    retry: dict[str, str],
    taken: dict[str, str],
    vacated: Collection[str],
) -> dict[str, str]:
    """Claim the tier's rows (`claim_tier_rows`) and return the retry key as stored then.
    Each entry of a module of the checkout (`dirs`) that another pass wrote to the key
    since this one read it, which `retry`, the pass's map of the key, does not hold, is
    added to `taken` as the key holds it, and owed in `retry`: from the key's base where
    the map does not name the module, as that pass failed it there, or stopped before its
    move, and the module's unbuilt marks from that base stand; from a full run's base ""
    where the map names it from another commit, which answers for the marks of both. The
    key also owes a module from "" once a pass wrote its rows (`_owe_whole`), and when
    that pass stopped before its move, the claim that follows marks those rows only where
    it named its apply (`name_pass_apply`), which an apply of the watermark's commit, as a
    retry's at the branch's head, is not: a "" the pass takes from the key is read as such
    a pass's (`_keep_owed_whole`). Past its move the pass leaves each module of `taken`
    owed unless a run of it built the module from the entry's base or in full
    (`_still_owed`). A pass that another one superseded while it built reads and writes
    nothing: its claim raises (`BuildSuperseded`). An entry of a module the checkout lacks,
    as another pass's whose checkout held it, stands for each module of the checkout that
    holds a file it marked but for a file of `vacated`, which the window from the
    watermark hands on or deletes (`_of_checkout`, as `_known_retry` reads the key the
    pass read). The entry itself goes into `retry` as the key holds it, so the pass's
    writes of the key keep it, and only the one after its move leaves it out
    (`_owe_after_move`): a pass that stops before its move leaves the watermark where it
    was, and the next pass's window from there, to a target that puts the module's
    `go.mod` back, neither hands on nor deletes those files, which the module's run from
    the entry's base then answers for. A pass that stops after its move and before that
    write leaves the entry, which the next pass reads as an entry no window from the
    moved watermark takes out (`_known_retry`)."""
    await claim_tier_rows(repo, cfg.org, cfg.namespace)
    with own_write_reads():
        stored = await _retry(repo, cfg)
    entries, unplaced = await _of_checkout(repo, cfg, dirs, stored, vacated)
    found = {m: base for m, base in entries.items() if m not in retry or retry[m] not in ("", base)}
    retry.update((m, "" if m in retry else base) for m, base in found.items())
    retry.update(unplaced)
    taken.update(found)
    return stored


async def _put_retry(repo: CodeRepo, cfg: RepoConfig, owed: dict[str, str]) -> None:
    """Write `owed` as the retry key. The pass holds the tier's rows by then (`_absorb`,
    `_move_watermark`), so one that another pass superseded while it built writes none."""
    value = json.dumps(owed, sort_keys=True) if owed else ""
    await repo.set_state(cfg.org, cfg.namespace, RETRY, value)


async def _owe_before_move(
    repo: CodeRepo,
    cfg: RepoConfig,
    dirs: list[str],
    retry: dict[str, str],
    still_failing: dict[str, str],
    taken: dict[str, str],
    vacated: Collection[str],
) -> dict[str, str]:
    """The retry map a pass leaves before its move, and before it marks the files of the
    modules it did not build (`_mark_unbuilt`), so a pass that stops between leaves no
    mark that no retry ends: `retry`, its map of the key with each entry another pass
    wrote since (`_absorb`, which adds it to `taken`, `vacated` the files the window from
    the watermark answers for that a module it removed held), with each module still
    failing at the base it ran from, in full where the map owes it from another base or in
    full, written where the key holds another. A pass stopped before its move runs the
    window again, and each module it retried runs again from its base, its unbuilt marks
    in force, or in full once a run of the pass wrote its rows (`_owe_whole`)."""
    stored = await _absorb(repo, cfg, dirs, retry, taken, vacated)
    failing = {m: base if retry.get(m, base) == base else "" for m, base in still_failing.items()}
    owed = {**retry, **failing}
    if owed != stored:
        await _put_retry(repo, cfg, owed)
    return owed


def _still_owed(taken: dict[str, str], built: list[tuple[str, set[str]]]) -> dict[str, str]:
    """The entries of `taken`, which another pass wrote to the key since this one read it
    (`_absorb`), whose module no run of the pass built from the entry's base or in full
    (`built`, each run's base with the modules it built): a run from another base ends
    none of the module's marks from that one (`_end_unbuilt`)."""
    return {
        m: base
        for m, base in taken.items()
        if not any(m in modules and run in ("", base) for run, modules in built)
    }


async def _keep_owed_whole(
    repo: CodeRepo,
    cfg: RepoConfig,
    checkout: Path,
    dirs: list[str],
    answers: dict[str, set[str]],
    target: str,
    left: dict[str, str],
) -> set[str]:
    """The modules `left` owes from a full run's base "", which the key the pass read under
    its claim owed so where the pass's map did not (`_absorb`) and no run of the pass
    built in full (`_still_owed`). Another pass may have written their rows and stopped
    before its move (`_owe_whole`), and this pass's move would vouch for those rows: each
    stays owed in full past the move (`_owe_after_move`), its files with rows are marked
    before it as a full run marks a module it did not build (`_mark_unbuilt`), and the
    move ends none of its marks (`_run_repo`), so a mark that stands, but a revision
    mark, is kept: that pass can have stopped in its apply after it wrote the rows and
    before it ended their marks (`apply_delta`). The files are those the pass read under
    its claim (`_answers_of`), once the other pass's rows landed: those rows can be the
    first of a file. A full run of the module applies each of those files or ends its
    mark (`_end_unbuilt`)."""
    if not (unbuilt := {m for m, base in left.items() if not base}):
        return unbuilt
    reached = await _answers_of(answers, repo, cfg, checkout, ("", target), dirs)
    await _mark_unbuilt(repo, cfg, checkout, dirs, reached, "", unbuilt)
    return unbuilt


async def _owe_after_move(
    repo: CodeRepo, cfg: RepoConfig, owed: dict[str, str], owing: Collection[str]
) -> None:
    """Leave the retry key, which holds `owed`, owing only the modules `owing`, those still
    failing and those another pass wrote to the key that no run of this one built from
    their base or in full (`_still_owed`), each as `owed` owes it, once the move landed and
    the marks of the modules the runs built ended (`_end_unbuilt`). An entry of a module
    the checkout lacks, which `owed` kept until the move (`_absorb`), leaves the key too."""
    if (left := {m: owed[m] for m in owing}) != owed:
        await _put_retry(repo, cfg, left)


async def _uploaded(repo: CodeRepo, cfg: RepoConfig, read: Watermark) -> tuple[bool, bool]:
    """Whether an upload's batch wrote the watermark `_run_repo` read (`read_watermark`: its
    detail names the batch, which no native write of a commit gives it, as a native move
    names its own apply, `pass_moved`), and whether a Go file's fast-tier row is newer
    than that batch's. A Go upload sends a batch per module it builds, and a batch marks
    only the files whose rows it read (`code_scip_apply`), so a file of a module it did
    not build, written after it, can hold a change no build compiled, which no window
    from the watermark's commit lists."""
    if not (read.commit and read.detail) or pass_moved(read.detail):
        return False, False
    key = (cfg.org, cfg.namespace, WATERMARK, PRODUCER)
    return True, bool(await repo.paths_written_after(*key, limit=1))


async def _kept_commits(repo: CodeRepo, cfg: RepoConfig) -> list[str]:
    """The commits `DELETED_SINCE` holds: the bases of the windows whose Go deletions a
    cleared watermark still owes."""
    raw = await repo.get_state(cfg.org, cfg.namespace, DELETED_SINCE)
    try:
        kept = json.loads(raw) if raw else []
    except ValueError:
        return []
    return sorted({str(c) for c in kept if c}) if isinstance(kept, list) else []


async def _clear_for_module_failure(
    repo: CodeRepo, cfg: RepoConfig, scip_commit: str, kept: list[str], past: int
) -> tuple[list[str], int]:
    """Clear the watermark `scip_commit`, whose row the pass read at version `past`, for a
    module failure that no retry key names, so a run that stops before it names a module
    runs in full again, and return the commits `DELETED_SINCE` holds then and the version
    of the watermark's row, which the pass's move writes past (`_move_watermark`). The
    watermark's commit is added there first: a full run lists no deletion, and the one
    from the cleared watermark, in this pass or a later one, still retires those the
    branch made since. A batch that moved the watermark since the pass read it keeps it,
    and the pass clears and builds nothing (`check_unmoved` raises `BuildSuperseded`);
    the clear lands one version past the row read, so one that publishes after that
    check keeps its row too, and the pass's claim finds it."""
    if not scip_commit:
        return kept, past
    await check_unmoved(repo, cfg.org, cfg.namespace)
    kept = sorted({*kept, scip_commit})
    await repo.set_state(cfg.org, cfg.namespace, DELETED_SINCE, json.dumps(kept))
    cleared = await repo.set_state(
        cfg.org, cfg.namespace, WATERMARK, "", detail="module failure", past=past
    )
    built_from(WATERMARK, cfg.org, cfg.namespace, cleared, base="")  # the row it builds from
    return kept, cleared


async def _retire_deleted(repo: CodeRepo, cfg: RepoConfig, base: str, target: str) -> bool:
    """Tombstone the compiler rows of the Go files `base..target` deletes, if `base` is a
    commit before it, read in the entry's bare clone, which holds every commit it fetched
    (the checkout holds the target's history only). A full run lists no deletion
    (`run_go_monorepo_delta.sh` takes them in window mode only), and a pass that runs in
    full from an upload's watermark still owes that window's. False when the clone does
    not hold `base` (a shallow mirror, a history rewritten since): the window stays owed,
    for a worker whose clone holds it."""
    if not base or base == target:
        return True
    try:
        deleted = await _changed_paths(Path(cfg.git_dir), base, target, deleted_only=True)
    except BaseUnknown:
        logger.warning(
            "code_scip_go_delta: %s: base %s unknown; its deletions stay owed",
            cfg.namespace,
            base[:12],
        )
        return False
    await _retire(repo, cfg, target, [p for p in deleted if owns_path(PRODUCER, p)])
    return True


async def _retire(
    repo: CodeRepo,
    cfg: RepoConfig,
    target: str,
    paths: Iterable[str],
    *,
    stale: Iterable[str] = (),
) -> None:
    """Tombstone the compiler rows of `paths` with a delta at `target` that deletes them,
    the apply emptying their marks too, and mark `stale` at `target` as the delta's skipped
    documents, their rows kept (`_left_out`). Nothing is applied for no path."""
    from server.code.app.index.scip_delta import ScipDelta, apply_delta

    gone, kept = sorted(set(paths)), sorted(set(stale))
    if gone or kept:
        delta = ScipDelta(commit=target, deleted_files=gone, skipped_files=kept)
        await apply_delta(repo, cfg.org, cfg.namespace, delta, tier=PRODUCER)


async def _rowed(repo: CodeRepo, cfg: RepoConfig, paths: Iterable[str]) -> set[str]:
    """Those of `paths` the tier holds compiler rows for (`scip_rowed_paths`), read as the
    newest any replica holds (`own_write_reads`): a pass marks or retires the files this
    read finds, or runs a module in full for them (`_left_out`, `_mark_unbuilt`,
    `_rebuilt_whole`), and its move vouches for the rows of the rest."""
    with own_write_reads():  # a row a lagging replica misses would read current past the move
        return set(await repo.scip_rowed_paths(cfg.org, cfg.namespace, sorted(set(paths))))


async def _left_out(
    repo: CodeRepo, cfg: RepoConfig, target: str, paths: set[str]
) -> tuple[list[str], list[str]]:
    """Of `paths`, files a run answers for that its module's output holds no document for,
    those that hold compiler rows (`_rowed`; a vendor tree's files, or one no
    build indexes, hold none), as the ones `target` does not hold, by the entry's bare
    clone, which git deleted and whose rows the run retires, and the ones it holds. Those
    keep their rows, marked stale as a skipped document is until a delta applies the file:
    this host's build left them out (a build constraint, its platform, a generated file the
    entry drops), and another producer's build, with its own platform, tags or flags, may
    compile them. A path a batch read cannot name (a line break) counts as held, as does
    every path when the clone does not hold `target` or a read fails."""
    from server.code.app.index import gitrepo

    if not paths:
        return [], []
    rowed = await _rowed(repo, cfg, paths)
    asked = {p for p in rowed if "\n" not in p and "\r" not in p}
    gone: set[str] = set()
    try:
        if asked and await gitrepo.has_commit(cfg.git_dir, target):
            gone = asked - await gitrepo.blob_paths_at(cfg.git_dir, target, asked)
    except (gitrepo.GitError, OSError) as e:
        logger.warning(
            "code_scip_go_delta: %s: no tree read at %s; left-out files marked: %s",
            cfg.namespace,
            target[:12],
            e,
        )
    return sorted(gone), sorted(rowed - gone)


async def _retire_owed(
    repo: CodeRepo, cfg: RepoConfig, kept: list[str], batch_commit: str, target: str
) -> list[str]:
    """Retire the Go deletions of the window to `target` from each commit `DELETED_SINCE`
    holds (`kept`) and from the watermark of an upload, or of a pass that retries a module
    from a full run (`batch_commit`, "" for none), and return the commits whose window the
    bare clone could not read (`_retire_deleted`). The key is left holding those alone
    (`_keep_owed`) when the watermark moves (`_move_watermark`), or after this when it is
    already at `target` (`_run_repo`): a pass that stops before it retires them again, to
    its own target."""
    return [
        base
        for base in sorted({*kept, batch_commit} - {""})
        if not await _retire_deleted(repo, cfg, base, target)
    ]


async def _owe_first(
    repo: CodeRepo, cfg: RepoConfig, kept: list[str], batch_commit: str
) -> list[str]:
    """The commits whose windows' Go deletions the pass owes, the `kept` ones and an
    upload's or a full run's retry's (`batch_commit`, "" for none), which `DELETED_SINCE`
    holds once this returns. The pass retires them after its builds, just before it moves
    the watermark (`_retire_owed`), so its first build comes before its first apply, which
    claims the tier's rows of the entry (`entry_lock.claim_tier_rows`; a pass of more than
    one run holds them through its later runs' builds). A batch can move the watermark while
    the pass builds, so a pass that stops then still owes the upload's window."""
    owing = sorted({*kept, batch_commit} - {""})
    if set(owing) != set(kept):
        await _keep_owed(repo, cfg, kept, owing)
    return owing


async def _keep_owed(repo: CodeRepo, cfg: RepoConfig, kept: list[str], owed: list[str]) -> None:
    """Leave `DELETED_SINCE`, which held the `kept` commits, holding the `owed` ones
    (`_retire_owed`); empty when there are none."""
    if set(owed) != set(kept):
        value = json.dumps(sorted(owed)) if owed else ""
        await repo.set_state(cfg.org, cfg.namespace, DELETED_SINCE, value)


async def _move_watermark(
    repo: CodeRepo,
    cfg: RepoConfig,
    target: str,
    stamp: datetime,
    kept: list[str],
    owed: list[str],
    past: int,
) -> None:
    """Move the watermark to `target`, stamped `stamp`, then leave `DELETED_SINCE`, which
    held the `kept` commits, holding the `owed` ones: the pass retired the other windows'
    deletions (`_retire_owed`). An owed commit the key did not hold, an upload's, is added
    before the watermark moves past it, so a pass that stops in between still owes it.
    First the files whose fast-tier row the move reads as current and that hold bytes the
    target lacks are marked (`mark_uncovered`: a fast tier whose mirror is ahead of this
    one wrote them); every file row stamped before `stamp` has landed by then (`_target`).
    The move lands one version past `past`, the watermark's row as the pass read it
    before it built (`read_watermark`): a batch that moved the watermark while the pass
    built keeps it, and the next pass runs every module from it. A pass that applied
    nothing claims the tier's rows before it reads the marks (`claim_tier_rows`); one that
    applied gives up the key its apply named once the watermark moved
    (`give_pass_apply_up`), and the watermark's row names that apply beside `target`
    (`pass_move_detail`): a pass that stops before the give-up leaves a key the next claim
    reads as moved, and gives up with no mark. The detail names no batch, so the next pass
    reads the move as a native one (`_uploaded`, `restamp_current`)."""
    from server.code.app.index.scip_delta import mark_uncovered

    org, ns = cfg.org, cfg.namespace
    await claim_tier_rows(repo, org, ns)
    await mark_uncovered(repo, org, ns, PRODUCER, target, until=stamp)
    if set(owed) - set(kept):
        await _keep_owed(repo, cfg, kept, both := sorted({*kept, *owed}))
        kept = both
    detail = pass_move_detail(org, ns)
    await repo.set_state(org, ns, WATERMARK, target, detail=detail, updated_at=stamp, past=past)
    await give_pass_apply_up(repo, org, ns)
    await _keep_owed(repo, cfg, kept, owed)


async def _target(repo: CodeRepo, cfg: RepoConfig, result: CodeScipGoDeltaResult) -> str:
    """The commit the pass builds (`compiler_target`), read after the namespace's file-rows
    fence was taken and given up (`settle_file_rows`; a held fence raises `FileRowsHeld`,
    and `run_tier` skips the entry): every file row stamped before the pass's stamp has
    then landed or can no longer land, so the rows the watermark's move reads current are
    all there to tie to the target (`_move_watermark`). '' with the entry skipped in
    `result` when `git_head` is not seeded."""
    from server.code.app.index.scip_delta import settle_file_rows

    await settle_file_rows(cfg.org, cfg.namespace)
    if not (target := await compiler_target(repo, cfg)):
        result.skipped.append(f"{cfg.namespace}: git_head not seeded")
    return target


async def _bare_clone(cfg: RepoConfig, result: CodeScipGoDeltaResult) -> bool:
    """Whether this host can run the entry: it holds the bare clone and the Go toolchain.
    False with the entry skipped in `result` otherwise."""
    _, _, missing = await asyncio.to_thread(_resolve_paths, cfg)
    if missing:
        result.skipped.append(f"{cfg.namespace}: {missing}")
    return not missing


@contextlib.asynccontextmanager
async def _owing(
    repo: CodeRepo, cfg: RepoConfig, owed: list[str], base: str
) -> AsyncIterator[None]:
    """A `BaseUnknown` raised in the block (the bare clone or the checkout lacks `base`)
    propagates, for a full run (`restart_full`), once `DELETED_SINCE` holds `base` with
    the `owed` commits: the full run lists no deletion, and a worker whose clone holds the
    base still retires the window's."""
    try:
        yield
    except BaseUnknown:
        value = json.dumps(sorted({*owed, base} - {""}))
        await repo.set_state(cfg.org, cfg.namespace, DELETED_SINCE, value)
        raise


async def _checkout_at(cfg: RepoConfig, target: str, result: CodeScipGoDeltaResult) -> Path | None:
    """The entry's checkout at `target`, fetched from the local bare clone, or None (a
    skip) on a host without it or the Go toolchain."""
    checkout, bare, missing = await asyncio.to_thread(_resolve_paths, cfg)
    if missing:
        result.skipped.append(f"{cfg.namespace}: {missing}")
        return None
    fetch_s = fetch_timeout_s()  # one read for both steps
    await git(
        checkout,
        *checkout_fetch_args(bare, target),
        local_remote=bare,
        timeout_s=fetch_s,
    )
    await git(
        checkout,
        "checkout",
        "--force",
        target,
        timeout_s=fetch_s,
    )
    return checkout


async def _run_repo(repo: CodeRepo, cfg: RepoConfig, result: CodeScipGoDeltaResult) -> bool:
    """False when `run_tier` must keep the tier's record: the pass built nothing while a
    module failure or an `unavailable` note stands, it just noted one, or a held run's
    record reads as it should (`_record_pass`; a pass held whole writes it too). True
    otherwise."""
    stamp = target_stamp()  # before the target: a file row written while it builds is stale
    if not (target := await _target(repo, cfg, result)):
        return False
    read = await read_watermark(repo, cfg, WATERMARK)
    scip_commit, past = read.commit, read.version
    retry = await _retry(repo, cfg)
    uploaded, written = await _uploaded(repo, cfg, read)
    kept = await _kept_commits(repo, cfg)
    if not retry and await _unnamed_module_failure(repo, cfg):
        # A module failure kept from before failed modules were retried names no module:
        # every module runs again, whether or not the branch has moved.
        kept, past = await _clear_for_module_failure(repo, cfg, scip_commit, kept, past)
        scip_commit = ""
    elif target == scip_commit and not retry and not written:
        # A batch, or a build one release behind, can have set the watermark to the target
        # after a module failure cleared it: the cleared commit's deletions are still owed,
        # and the watermark stays as its writer set it.
        if kept:
            if not await _bare_clone(cfg, result):
                return False
            await _keep_owed(repo, cfg, kept, await _retire_owed(repo, cfg, kept, "", target))
        # a watermark a batch wrote stays: the batch vouches only for the modules it holds
        await restamp_current(repo, cfg, PRODUCER, WATERMARK, target, stamp)
        return not await _kept_when_nothing_built(repo, cfg)  # compiler tier is current
    elif uploaded:
        # An upload's batch moved the watermark for the modules it holds, and a module it
        # did not build can hold a change no build compiled, now or in a row the fast tier
        # writes later. Once a file was written after it, the branch moved past it, or a
        # module is owed a retry, every module runs, as a first run does, so the watermark
        # this pass writes vouches for the whole target.
        scip_commit = ""
    shape = _delta_shape(cfg)
    # A pass of one run is held whole; one with retries holds each run apart (`_build`).
    if (not scip_commit or not retry) and await refusal_held(
        repo, cfg, WATERMARK, scip_commit, target, result, shape
    ):
        # Held whole: the pass writes the hold's record, as a held run does (`_record_pass`).
        run = f"{scip_commit[:12]}..{target[:12]}" if scip_commit else "full run"
        return await _record_pass(repo, cfg, [], [], [f"{run}: delta refused; {REFUSAL_HELD}"])
    if (checkout := await _checkout_at(cfg, target, result)) is None:
        return False
    dirs = await _module_dirs(checkout)  # the pass's one listing of the checkout's modules
    window = (scip_commit, target)
    runs, unowned, answers, known, vacated = await _runs(
        repo, cfg, checkout, dirs, window, retry, kept
    )
    # A full run lists no deletion: one from an upload's watermark still retires its
    # window's, as does a module's retry from a full run's base "", which no window run
    # names, and so does one from a watermark a module failure cleared (`_retire_owed`).
    batch_commit = read.commit if uploaded or "" in {*retry.values(), *known.values()} else ""
    kept = owing = await _owe_first(repo, cfg, kept, batch_commit)
    if not runs:
        logger.info("code_scip_go_delta: %s no Go change in window", cfg.namespace)
    taken: dict[str, str] = {}  # what other passes wrote to the key since (`_absorb`)
    async with _owing(repo, cfg, owing, scip_commit):  # the harness reads the checkout
        broken, unreachable, held, still_failing, applied, built, owing_retry = await _build(
            repo, cfg, checkout, dirs, answers, runs, target, shape, result, known, taken, vacated
        )
    result.modules_skipped.extend(f"{cfg.namespace}: {line}" for line in broken + unreachable)
    await _retire(repo, cfg, target, unowned)
    owed = await _retire_owed(repo, cfg, kept, batch_commit, target)
    left = _still_owed(taken, built)
    kept_whole = await _keep_owed_whole(repo, cfg, checkout, dirs, answers, target, left)
    await _move_watermark(repo, cfg, target, stamp, kept, owed, past)
    for base, modules in built:
        await _end_unbuilt(repo, cfg, dirs, base, target, modules - kept_whole)
    await _owe_after_move(repo, cfg, owing_retry, {*still_failing, *left})
    if not runs:
        return not await _kept_when_nothing_built(repo, cfg)
    result.deltas_applied += 1
    logger.info(
        "code_scip_go_delta: %s %s..%s: %d module deltas",
        cfg.namespace,
        (scip_commit or "full")[:8],
        target[:8],
        applied,
    )
    return await _record_pass(repo, cfg, broken, unreachable, held)


async def _runs(
    repo: CodeRepo,
    cfg: RepoConfig,
    checkout: Path,
    dirs: list[str],
    window: tuple[str, str],
    stored: dict[str, str],
    kept: list[str],
) -> tuple[dict[str, list[str]], set[str], dict[str, set[str]], dict[str, str], set[str]]:
    """The pass's runs over its `window` (its watermark, "" for a first run, and its
    target), base -> the modules to run from it ([] for every module), the Go files of
    the window that no module of the target (`dirs`) holds, which the pass retires
    (`_retire`) whatever its runs build, the paths the window's run answers for, under
    its base (`_answers_of`), the retry key's map as the pass read it (`stored`) without
    the keys that are no module of the target (`_known_retry`), and the Go files among
    those paths that a module the window removed held, which it hands on (`_handed_on`)
    or deletes (`_of_removed`): the window's runs answer for each, so a retry key of a
    module the target lacks owes no module for one (`_of_checkout`). The retired files
    are each such file the window changed, and each a module it removed handed on with no
    module above that one: no build at the target compiles them, and their rows describe
    a module that is gone. A module still to retry runs from the base it failed at, which
    covers any later window that touched it, but in full when a module the window removed
    leaves it a file that base's run does not answer for (`_rebuilt_whole`). A base the
    window's read cannot resolve leaves `DELETED_SINCE` holding it with the `kept`
    commits (`_owing`)."""
    scip_commit, target = window
    answers: dict[str, set[str]] = {}
    unowned: set[str] = set()
    touched: list[str] = []
    vacated: set[str] = set()
    if not scip_commit or target == scip_commit:
        retry = known = await _known_retry(repo, cfg, dirs, stored, ())
    else:
        async with _owing(repo, cfg, kept, scip_commit):
            changed = await _changed_paths(Path(cfg.git_dir), scip_commit, target)
            changed += await _linked_module_files(checkout, changed, dirs, scip_commit)
            handed = await _handed_on(checkout, changed, dirs)
            answers[scip_commit] = reached = {*changed, *handed}
            if gone := removed_modules(reached, dirs):
                vacated = set(await asyncio.to_thread(_of_removed, reached, gone, dirs))
            known = await _known_retry(repo, cfg, dirs, stored, vacated)
            retry = await _rebuilt_whole(
                repo, cfg, checkout, dirs, window, known, handed, vacated, answers
            )
        siblings = await _sibling_workspaces(checkout, changed)
        touched = [m for m in modules_for_window(changed, dirs, siblings) if m not in retry]
        unowned = (await asyncio.to_thread(_by_module, reached, dirs)).get(None, set())
    if not scip_commit:
        return {"": []}, set(), {}, known, vacated  # first run: the runner walks every go.mod
    runs: dict[str, list[str]] = {}
    for module, base in retry.items():
        runs.setdefault(base, []).append(module)
    if touched:
        runs.setdefault(scip_commit, []).extend(touched)
    return runs, unowned, answers, known, vacated


async def _rebuilt_whole(
    repo: CodeRepo,
    cfg: RepoConfig,
    checkout: Path,
    dirs: list[str],
    window: tuple[str, str],
    retry: dict[str, str],
    handed: list[str],
    vacated: set[str],
    answers: dict[str, set[str]],
) -> dict[str, str]:
    """`retry` with each module that runs again from a base before the `window`'s, and that
    holds a Go file of a module the window removed that its run from that base does not
    answer for (`_answers_of`), retried from a full run's base "" instead. Such a file is
    one the window `handed` on, or one with compiler rows that it deleted with that module
    (`vacated` holds both, `_runs`). A module added after that base and removed again
    holds no `go.mod` in the base's diff, so that run would neither hand its files on,
    whose rows, the removed module's build, would read as current, nor delete the ones the
    window deleted with it, whose rows would stay; the module's full run applies or
    retires each."""
    scip_commit, target = window
    if not vacated or all(base in ("", scip_commit) for base in retry.values()):
        return retry
    deleted = vacated - set(handed)
    if deleted:
        deleted = await _rowed(repo, cfg, deleted)
    held = await asyncio.to_thread(_by_module, {*handed, *deleted}, dirs)
    out = dict(retry)
    for module, base in retry.items():
        if base in ("", scip_commit) or not (files := held.get(module)):
            continue
        if files - await _answers_of(answers, repo, cfg, checkout, (base, target), dirs):
            out[module] = ""
    return out


async def _record_pass(
    repo: CodeRepo, cfg: RepoConfig, broken: list[str], unreachable: list[str], held: list[str]
) -> bool:
    """Write the record this pass's modules give, whatever record it finds, and return
    whether `run_tier` writes ok. First a module that failed to build in this pass: kind
    `module`, whose cause only this pass's output names; once it builds, the next pass
    gives the hold's record. Else a held run: kind `file_refused`, whose fix names the
    cap to raise. Else a module whose dependency cannot be fetched from this host: noted
    `unavailable`, not failed. Else ok. Each record names the held and unreachable
    modules too, the broken last, where the kept tail keeps them."""
    # The refusal's own words name the cap it met: kept while the record carries them.
    record = await _tier_record(repo, cfg) if held else None
    cause = _refusal_cause(record)
    if broken:
        text = "; ".join(unreachable + held + broken)
        raise TierDegraded("\n".join([text, *cause]), kind="module")
    if held:
        error = TierDegraded(
            "\n".join(["; ".join(unreachable + held), *cause]), kind="file_refused"
        )
        if record is None or not _reads_as(record, error):
            raise error
        return False  # it reads so already: a held run ran nothing to count
    if unreachable:
        await note_unavailable(repo, cfg.org, cfg.namespace, PRODUCER, "; ".join(unreachable))
        return False  # the note stands for this run: no success record clears it
    return True


def _refusal_cause(record: TierHealth | None) -> list[str]:
    """The refusal's own lines in a failing record, whatever its kind: the cap its delta met.
    A held pass with a module that would not build writes kind `module` and keeps them."""
    if record is None or not record.failing:
        return []
    return [line for line in record.error.splitlines() if line.startswith("FileRefused: ")]


def _reads_as(record: TierHealth, error: TierDegraded) -> bool:
    """Whether `record` is the failing record `error` writes, but for its counters."""
    from server.code.domain.index import tier_health

    new = tier_health.failed(record, PRODUCER, error_text(error), utc_now(), kind=error.kind)
    return record.failing and (record.kind, record.error) == (new.kind, new.error)


async def _build(
    repo: CodeRepo,
    cfg: RepoConfig,
    checkout: Path,
    dirs: list[str],
    answers: dict[str, set[str]],
    runs: dict[str, list[str]],
    target: str,
    shape: dict[str, object],
    result: CodeScipGoDeltaResult,
    retry: dict[str, str],
    taken: dict[str, str],
    vacated: set[str],
) -> tuple[
    list[str], list[str], list[str], dict[str, str], int, list[tuple[str, set[str]]], dict[str, str]
]:
    """Run the harness once per base in `runs` and apply each module's delta, marking or
    retiring the files a module built leaves out (`_apply_run`), then write the retry key
    the pass leaves before its move (`_owe_before_move`) and mark the files of every
    module no run built (`_mark_unbuilt`), which `_run_repo` needs written before the
    watermark, in that order: a pass that stops between leaves the module owed, its
    files unmarked. The checkout's modules (`dirs`) and each base's answered paths
    (`answers`, `_answers_of`) are read once a pass. Before an apply writes the rows of a
    module the key's map `retry` names from a commit, the module is owed from a full
    run's base instead (`_owe_whole`), and what other passes wrote to the key since is
    added to `taken` (`_absorb`, which reads a module the checkout lacks as `_known_retry`
    does, with the window's `vacated` files, `_runs`). Returns
    the module failure lines (masked, or the failure a module's marker names when the
    output lost its line) that fail the tier, those whose dependency cannot be fetched
    here, a line per module of a held run (`refusal_held`), the modules to run again with
    the base each ran from (their dirs as printed), a module whose delta applied counting
    as built whatever line names it, the number of deltas applied,
    each run's base with the modules it built, whose unbuilt marks from that base
    `_run_repo` ends once its move lands (`_end_unbuilt`), and the map the key holds then
    (`_owe_before_move`)."""
    failed: list[str] = []
    unreachable_lines: list[str] = []
    held: list[str] = []
    still_failing: dict[str, str] = {}
    unfetched: dict[str, str] = {}
    # base -> the modules its run did not build: failed, unreachable, held (`_mark_unbuilt`)
    unbuilt: dict[str, set[str]] = {}
    ended: list[tuple[str, set[str]]] = []  # each run's base and the modules it built
    retry = dict(retry)  # the map the key holds, as the runs' applies change it (`_owe_whole`)
    applied = 0
    for base, modules in sorted(runs.items()):
        if modules and await refusal_held(repo, cfg, WATERMARK, base, target, result, shape):
            still_failing.update(dict.fromkeys(modules, base))  # still owed from that base
            unbuilt[base] = set(modules)
            held.extend(
                f"{_dir_token(m)}: delta refused at {target[:12]}; {REFUSAL_HELD}"
                for m in sorted(modules)
            )
            continue
        with tempfile.TemporaryDirectory(prefix="scip_go_delta_") as tmp:
            out_dir = Path(tmp)
            log = await _run_harness(
                checkout, base or "--full", target, out_dir, sorted(modules), cfg
            )
            # One delta per module the harness ran over (a full run: every go.mod it lists)
            expected = modules or dirs
            # The retry map keys the next pass's builds: only a module this run selected
            # enters it, whatever the output names.
            selected = {d or "." for d in expected}
            broken_dirs, unreachable_dirs = log.module_dirs()
            skipped_dirs = {*broken_dirs, *unreachable_dirs}
            if foreign := len(skipped_dirs - selected):
                logger.warning(
                    "code_scip_go_delta: %s: %d module names in the harness output are not "
                    "modules of this run; not retried",
                    cfg.namespace,
                    foreign,
                )
            paths = await asyncio.to_thread(_deltas, out_dir, len(expected))
            markers = await asyncio.to_thread(_markers, out_dir, selected)
            # A module is built once its delta is read, or once the harness marked it as
            # having nothing to build: a harness that exits 0 has not shown that each delta
            # is there, and its output here holds only the job's last MiB.
            built = markers.pop("skip", set())
            delta_of = await _apply_run(
                repo,
                cfg,
                checkout,
                dirs,
                answers,
                (base, target),
                paths,
                selected,
                built,
                shape,
                result,
                retry,
                taken,
                vacated,
            )
            built |= delta_of
            applied += len(paths)
            # A module whose delta applied is built, whatever line of the output names it:
            # the harness writes no delta of a module whose step failed, and a file path the
            # output prints can spell such a line. The lines are shown masked, and the kind
            # and the dir come from the output as printed: a value it carries can spell part
            # of a line, or withhold it. A dependency this host cannot fetch is noted; it is
            # retried only beside a module that failed (below).
            shown_broken, shown_unreachable = log.module_failures(built=delta_of)
            failed.extend(shown_broken)
            unreachable_lines.extend(shown_unreachable)
            owed = selected - delta_of
            still_failing.update((m, base) for m in broken_dirs if m in owed)
            unfetched.update((m, base) for m in unreachable_dirs if m in owed)
            not_built = skipped_dirs & owed
            # The harness runs each module of the run, named or its own listing's, or fails:
            # one the output accounts for neither way failed, and is owed from this base.
            # One whose line the output lost names the step its marker does.
            for m in sorted(selected - built - not_built):
                why = next(
                    (step for kind, step in _FAILED_STEPS.items() if m in markers.get(kind, ())),
                    "the harness wrote no delta for it",
                )
                failed.append(f"{_dir_token(m)}: {why}")
                still_failing[m] = base
                not_built.add(m)
            if not_built:
                unbuilt[base] = not_built
            ended.append((base, (built & selected) - not_built))
    # A failed or held module's record names the unreachable ones too: they run again
    # with it, so a retry that builds it alone cannot clear their note.
    if held or failed:
        still_failing.update(unfetched)
    owing = await _owe_before_move(repo, cfg, dirs, retry, still_failing, taken, vacated)
    for base, names in sorted(unbuilt.items()):
        reached = await _answers_of(answers, repo, cfg, checkout, (base, target), dirs)
        await _mark_unbuilt(repo, cfg, checkout, dirs, reached, base, names)
    return sorted(failed), sorted(unreachable_lines), held, still_failing, applied, ended, owing


async def _owe_whole(
    repo: CodeRepo,
    cfg: RepoConfig,
    dirs: list[str],
    retry: dict[str, str],
    modules: Collection[str],
    taken: dict[str, str],
    vacated: Collection[str],
) -> dict[str, str]:
    """Owe from a full run's base "" each of `modules` that `retry` (the map the retry key
    holds) names from a commit, once it holds what other passes wrote to the key since
    (`_absorb` with `vacated`, which adds it to `retry` and `taken`), in `retry` and in
    one write of the key under the pass's claim where the key does not owe one of
    `modules` as `retry` then does, and return the commits they were owed from. The key
    is read for every run that writes rows: an entry another pass wrote, or changed, can
    name a module whose rows the run writes. A run calls it before its first apply, with
    the modules whose rows it writes (`_apply_run`): those rows then hold this pass's build,
    which a run from that commit does not answer for (a window that puts back the
    commit's `go.mod` changes nothing from it), and the key keeps the module until the
    pass's move has landed and ended its marks (`_run_repo`), so a pass that stops
    before then, in a later apply or run included, leaves it to run whole. A refused
    delta stops the run, which then owes each module it has not applied from the commit
    the key owed it from again, and a module the pass's map and the key name from
    different commits in full. In a window run one the pass's own map named runs from
    there, a run the refusal holds (`refusal_held`), and one another pass wrote runs
    from that pass's base, which the refusal does not hold; a full run's refusal holds
    the next pass whole."""
    if not modules:
        return {}
    stored = await _absorb(repo, cfg, dirs, retry, taken, vacated)
    ours = {m: retry[m] for m in modules if retry.get(m)}
    retry.update(dict.fromkeys(ours, ""))
    if any(retry.get(m) != stored.get(m) for m in modules):
        await _put_retry(repo, cfg, retry)
    return ours


async def _apply_run(
    repo: CodeRepo,
    cfg: RepoConfig,
    checkout: Path,
    dirs: list[str],
    answers: dict[str, set[str]],
    window: tuple[str, str],
    deltas: list[Path],
    selected: set[str],
    nothing_to_build: set[str],
    shape: dict[str, object],
    result: CodeScipGoDeltaResult,
    retry: dict[str, str],
    taken: dict[str, str],
    vacated: set[str],
) -> set[str]:
    """Apply the module deltas a run from `base` to `target` wrote (`deltas`, of its
    `selected` modules over the checkout's `dirs`) and return the modules they are of,
    owing in full, before the first apply, each module whose rows the run writes that the
    retry key's map `retry` names from a commit (`_owe_whole`, `taken`, `vacated`).
    Each also answers for the files of its module that the run answers for
    (`_answers_of`, read once a pass, and every tracked Go file of a module whose own
    `go.mod` or `go.sum`, or a workspace file above it, or below a `go.work` above it any
    `go.mod` or `go.sum`, the window changed, which the harness builds whole,
    `_module_file_changed`) and that it
    holds no document, skip or deletion for, those with compiler rows (`_left_out`): it
    deletes the ones git deleted at `target`, and lists the others as skipped documents,
    so their rows stay, marked at `target` until a delta applies the file. Their rows
    describe bytes this build did not compile, which the watermark's move, or a run that
    ends their unbuilt marks (`_end_unbuilt`), would read as current.
    A full run answers for every file with rows: those of each module the harness found
    nothing to build in (`nothing_to_build`) go the same way, and those no module holds,
    which no build compiles, are retired."""
    from server.code.app.index.scip_delta import apply_delta

    base, target = window
    if base and not deltas:
        return set()
    reached = await _answers_of(answers, repo, cfg, checkout, window, dirs)
    answered = await asyncio.to_thread(_by_module, reached, dirs)  # a full run's every path
    # only a module this run selected answers for its files, whatever the output names
    asked = {m: answered.get(m, set()) for m in selected}
    siblings = await _sibling_workspaces(checkout, reached) if base else set()
    if base and (whole := {m for m in selected if _module_file_changed(m, reached, siblings)}):
        # a window that changed the module's own go.mod or go.sum, a go.work or
        # go.work.sum above it, or below a go.work above it any go.mod or go.sum, built
        # it whole
        tracked = await _tracked_files(checkout, whole)
        for m, files in (await asyncio.to_thread(_by_module, tracked, dirs)).items():
            if m in whole:
                asked[m] |= files
    built: set[str] = set()
    # the modules whose rows the run writes: those of its deltas, and in a full run each one
    # it found nothing to build in too, whose files it retires or marks (below)
    writes = {_output_module(p, selected) for p in deltas} | (set() if base else nothing_to_build)
    ours = await _owe_whole(repo, cfg, dirs, retry, writes, taken, vacated)
    for path in deltas:
        module = _output_module(path, selected)
        try:
            delta = await open_tier_delta(repo, cfg, WATERMARK, base, target, path, shape)
        except FileRefused:  # the refusal holds the run from its base (`refusal_held`)
            if back := {m: commit for m, commit in ours.items() if m not in built}:
                retry.update(back)
                await _put_retry(repo, cfg, retry)
            raise
        held = {*delta.paths, *delta.skipped_files, *delta.deleted_files}
        gone, stale = await _left_out(repo, cfg, target, asked.pop(module, set()) - held)
        if gone or stale:
            delta.deleted_files = sorted({*delta.deleted_files, *gone})
            delta.skipped_files = sorted({*delta.skipped_files, *stale})
        stats = await apply_delta(repo, cfg.org, cfg.namespace, delta, tier=PRODUCER)
        del delta, held  # free this module's paths before the next one is read
        result.modules_indexed += 1
        built.add(module)
        logger.info(
            "code_scip_go_delta: %s module %s applied %s", cfg.namespace, module, stats.model_dump()
        )
    if not base:  # a window's module with nothing to build has no Go change in it
        rest = {p for m in nothing_to_build for p in asked.get(m, ())}
        gone, stale = await _left_out(repo, cfg, target, rest)
        await _retire(repo, cfg, target, [*gone, *answered.get(None, ())], stale=stale)
    return built


async def _mark_unbuilt(
    repo: CodeRepo,
    cfg: RepoConfig,
    checkout: Path,
    dirs: list[str],
    reached: set[str],
    base: str,
    modules: set[str],
) -> None:
    """Mark stale (`SCIP_STALE_PREFIX`) the Go files of `modules` (of the checkout's
    `dirs`), which the run from `base` did not build, that the tier holds rows for and the
    run answers for (`reached`, `_answered`: the files it changed or a module it removed
    handed on; in a full run, or for a module whose own `go.mod` or `go.sum`, or a
    workspace file above it, or below a `go.work` above it any `go.mod` or `go.sum`, it
    changed, every one, `_module_file_changed`). The
    watermark moves to the target past those changes while the rows still describe the
    module's last build, or the removed module's. A delta of the module
    that applies a file empties its mark (`apply_delta`), and so does a later run from
    `base` that builds the module (`_end_unbuilt`). A file with no rows has no edge to
    read as current. A mark in force
    stands, a skipped document's, which ends only when its file is applied, or an unbuilt
    one from another base, but not a build's for a row it did not compile
    (`REVISION_MARK`): the move ends that mark once the row holds the build's bytes again
    (`end_tied_marks`), while the module's rows still miss a change no build compiled. The
    pass claims the tier's rows first, also when it applied nothing (`claim_tier_rows`)."""
    await claim_tier_rows(repo, cfg.org, cfg.namespace)
    if base:
        paths = await asyncio.to_thread(module_files, reached, dirs, modules)
        siblings = await _sibling_workspaces(checkout, reached)
        if whole := {m for m in modules if _module_file_changed(m, reached, siblings)}:
            tracked = await _tracked_files(checkout, whole)
            paths += await asyncio.to_thread(module_files, tracked, dirs, whole)
        to_mark = await _rowed(repo, cfg, paths)
    else:
        # every path with a compiler row; off the event loop, where the rows lease this
        # pass holds renews
        to_mark = set(await asyncio.to_thread(module_files, reached, dirs, modules))
    if to_mark:
        # a skipped document's mark this read missed would be overwritten with an unbuilt
        # one, which the module's next build ends before any delta applies the file
        with own_write_reads():
            standing = await repo.scip_stale_marks(cfg.org, cfg.namespace, PRODUCER)
            standing -= (await repo.scip_revision_marks(cfg.org, cfg.namespace, PRODUCER)).keys()
        to_mark -= standing
    if to_mark:
        marks = dict.fromkeys(
            (f"{SCIP_STALE_PREFIX}{PRODUCER}:{p}" for p in sorted(to_mark)), _UNBUILT + base
        )
        await repo.set_states(cfg.org, cfg.namespace, marks)


async def _end_unbuilt(
    repo: CodeRepo, cfg: RepoConfig, dirs: list[str], base: str, target: str, built: set[str]
) -> None:
    """Empty the marks `_mark_unbuilt` wrote from `base` for the files of `built` (modules
    of the checkout's `dirs`), which a run from that base has just built at `target`.
    Each marked file this run did not apply holds what it held at `base`, which the
    module's rows describe: a window that reverts a
    change to a module that would not build names none of its files, one that changes the
    module's `go.mod` or `go.sum`, or a `go.work` or `go.work.sum` above it, builds it
    whole and applies every file its index holds
    (`run_go_monorepo_delta.sh`), and the module's delta marked each file the run answers
    for that the build left out (a changed one, or in such a window any of the module's)
    in place of its unbuilt mark, a mark that ends only when a delta applies the file
    (`_apply_run`).
    One whose fast-tier row holds other bytes (`uncovered_of`) is marked as a build marks
    a row it did not compile (`REVISION_MARK`), a mark the unbuilt one may have replaced.
    The pass claims the tier's rows first, also when the run applied nothing
    (`claim_tier_rows`). The pass ends them once its move lands (`_run_repo`): a run that
    found nothing to build applies no delta, so a move that does not follow would leave
    them ended under a watermark that vouches for none of the run's builds."""
    from server.code.app.index import scip_delta

    if not built:
        return
    await claim_tier_rows(repo, cfg.org, cfg.namespace)
    # The run's apply may have just marked a file it skipped over one of these: a read
    # that missed that write would end the skipped document's mark.
    with own_write_reads():
        marked = await repo.scip_stale_marks(
            cfg.org, cfg.namespace, PRODUCER, value=_UNBUILT + base
        )
    if not marked:
        return
    # a full run's marks can hold every file of the module: off the event loop
    ended = await asyncio.to_thread(module_files, marked, dirs, built)
    if ended:
        untied = await scip_delta.uncovered_of(repo, cfg.org, cfg.namespace, target, ended)
        marks = {
            f"{SCIP_STALE_PREFIX}{PRODUCER}:{p}": REVISION_MARK + target if p in untied else ""
            for p in ended
        }
        await repo.set_states(cfg.org, cfg.namespace, marks)


def _bin_dirs() -> list[str]:
    scip_go = Path(settings.code_scip_go_path)
    return [
        d
        for d in (
            settings.code_scip_go_bin_dir,
            str(scip_go.parent) if scip_go.is_absolute() else "",
        )
        if d
    ]


def _cache_dirs(cfg: RepoConfig) -> tuple[Path, Path]:
    """(GOMODCACHE, GOPATH) of this entry alone. A shared cache would let one
    repository's job plant module sources another's reuses: go does not re-check
    the sums of what is already in its cache."""
    entry = tier_caches.entry_dir(settings.code_scip_go_modcache, cfg)
    return entry / "mod", entry / "gopath"


def _make_cache_dirs(cfg: RepoConfig) -> list[Path]:
    """The cache directories, created so the sandbox can mount them writable, in the
    entry directory, 0700 and marked tier=go, which the cache sweep removes once no
    entry names it. An unmarked entry is adopted: this worker made it at that exact
    path before it marked its entries. One another tier marked is refused (kind
    permission). Each is a real directory, 0700 (tier_caches.ensure_dir): a link a job
    left at its path is unlinked, never mounted."""
    tier_caches.ensure_entry(settings.code_scip_go_modcache, cfg, "go", adopt=True)
    return [tier_caches.ensure_dir(d) for d in _cache_dirs(cfg)]


def _delta_shape(cfg: RepoConfig) -> dict[str, object]:
    """What, besides the window, shapes the deltas the harness writes (`refusal_held`)."""
    return {"exclude_generated": cfg.exclude_generated}


def _harness_env(out_dir: Path, modules: list[str], cfg: RepoConfig) -> dict[str, str]:
    """The runner's environment (sync: resolves the binaries' paths). It carries
    none of the entry's credentials: `go mod download` runs the repository's module
    graph, so a private dependency the entry's token could read is not fetched. The
    variables `code_tier_env_passthrough` names reach an operator's entry only."""
    modcache, gopath = _cache_dirs(cfg)
    env = {
        **passthrough_env(cfg),
        **git_config_env(),
        "PATH": ":".join([*_bin_dirs(), os.environ.get("PATH", os.defpath)]),
        "PYTHON": sys.executable,  # converter needs the server's venv (protobuf runtime)
        "DELTA_OUT_DIR": str(out_dir),
        "SCIP_GO": str(Path(settings.code_scip_go_path)),
        "JOBS": str(settings.code_scip_go_jobs),
        "MIN_GO_FILES": "1",
        "EXCLUDE_GENERATED": "1" if cfg.exclude_generated else "0",
        "GOFLAGS": "-mod=mod",
        "GOMODCACHE": str(modcache),
        "GOPATH": str(gopath),
        "HOME": str(Path.home()),
    }
    if settings.code_scip_go_private:
        env["GOPRIVATE"] = settings.code_scip_go_private
        env["GONOSUMDB"] = settings.code_scip_go_private
    if modules:
        # A module directory is a path: one whose name ends in a newline cannot ride a
        # newline-joined variable (the harness would read a truncated `cd` and skip the
        # module while the watermark advanced). The list goes beside the deltas,
        # NUL-separated, so the harness reads every byte of it.
        modules_file = out_dir / "modules"
        modules_file.write_bytes(b"".join(os.fsencode(m) + b"\0" for m in modules))
        env["MODULES_FILE"] = str(modules_file)
    return env


def _deltas(out_dir: Path, most: int) -> list[Path]:
    """The `*.json` deltas the harness wrote, refused past `most`: the listing stops at
    the first delta too many."""
    found: list[Path] = []
    with os.scandir(out_dir) as entries:
        for entry in entries:
            if entry.name.endswith(".json"):  # the root module's is `.json`
                found.append(Path(entry.path))
                if len(found) > most:
                    raise RuntimeError(f"Go harness wrote more deltas than its {most} module(s)")
    return sorted(found)


def _dir_token(module: str) -> str:
    """`module` as the harness prints it (`dir_token`): each byte outside
    `A-Za-z0-9._/+@~-` written `%XX`, so a line naming it holds no line break."""
    return urllib.parse.quote(module, safe="/+@", errors="surrogateescape")


def _markers(out_dir: Path, modules: set[str]) -> dict[str, set[str]]:
    """The modules the harness left an empty marker for, by its suffix: `skip` for one
    with nothing to build, or the step that failed (`_FAILED_STEPS`). A marker is named
    as the module's delta would be (`_output_module`)."""
    found: dict[str, set[str]] = {}
    with os.scandir(out_dir) as entries:
        for entry in entries:
            if (kind := entry.name.rpartition(".")[2]) == "skip" or kind in _FAILED_STEPS:
                found.setdefault(kind, set()).add(_output_module(Path(entry.name), modules))
    return found


def _output_module(path: Path, modules: Iterable[str]) -> str:
    """The module dir whose delta (`<name>.json`) or skip marker (`<name>.skip`) `path` is:
    `run_go_monorepo_delta.sh` names it by the dir with each byte outside
    `A-Za-z0-9._+@~-` written `%XX`, the root module ('.') by no byte; a name too long for a
    file is `=<the dir's SHA-256>`, read back against the run's `modules` ("" for none)."""
    stem = path.name.rpartition(".")[0]
    if stem.startswith("="):
        return next(
            (m for m in modules if hashlib.sha256(os.fsencode(m)).hexdigest() == stem[1:]), ""
        )
    return urllib.parse.unquote(stem, errors="surrogateescape") or "."


async def _run_harness(
    checkout: Path,
    base: str,
    head: str,
    out_dir: Path,
    modules: list[str],
    cfg: RepoConfig,
) -> Unmasked:
    """`run_go_monorepo_delta.sh` in DELTA_OUT_DIR mode over `modules` (every
    module when empty): index, convert, write one JSON delta per module — no
    upload, no watermark read (the worker owns both). Returns its output as printed,
    whose module lines `_run_repo` reads. Module downloads go through the sandbox's
    egress proxy."""
    env = await asyncio.to_thread(_harness_env, out_dir, modules, cfg)
    caches = await asyncio.to_thread(_make_cache_dirs, cfg)
    returncode, text, printed = await run_harness(
        _HARNESS,
        checkout,
        [base, head],
        env,
        out_dir=out_dir,
        timeout_s=settings.code_scip_go_delta_timeout_seconds,
        writable=caches,
        readonly=[mount for d in _bin_dirs() for mount in tool_mounts(Path(d))],
        network=True,
    )
    if returncode != 0:
        # failed outright: a module it skipped earlier is not the cause
        raise harness_failure(returncode, text, printed, without_module_lines=True)
    return printed


__all__ = [
    "PRODUCER",
    "WATERMARK",
    "CodeScipGoDeltaResult",
    "module_files",
    "modules_for_window",
    "removed_modules",
    "run_pass",
]
