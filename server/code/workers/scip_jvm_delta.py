"""JVM compiler-tier deltas per merge.

For a repository entry whose `scip_producer` is "jvm" (explicit, or inferred from a root
pom.xml) this worker compares the branch head with `scip_commit_jvm` and, when it moved,
runs the repository's Maven build as one repository job (`run_jvm_delta.sh` in job mode),
converts the index to a delta bounded to the JVM files the window touched (a first run
indexes the whole tree) and applies it in process. The build runs the repository's own
plugins, so a self-registered entry gets the tier only inside the sandbox. Linux only.

The tier's checkout is force-checked-out and cleaned before every build, so the worker
takes only a tree it created or one at an exact path Loom derives for the entry
(`tier_checkout.own_checkout`), and repacks only such a tree. Everything a pass writes
outside the checkout lives in the entry's directory under `code_scip_jvm_cache`, marked
as the tier's (`tier_caches`), and its `work/` is removed after every pass.

A pass builds only what the entry keeps: the target's paths its prefixes and denylist
take, listed in `work/kept.txt` for the harness (`JVM_KEPT`), which skips a module
holding none of them. The list saves builds; the apply's own keep rules drop every row
of a refused path whatever was built.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple

from server.code.app.index import gitrepo, tier_caches, tier_checkout, tier_health
from server.code.app.index.compiler_tier import (
    checkout_fetch_args,
    compiler_target,
    fetch_timeout_s,
    gc_tier_checkout,
    git,
    gone_documents,
    harness_failure,
    open_tier_delta,
    passthrough_env,
    read_watermark,
    refusal_held,
    resolve_checkout,
    run_harness,
    run_tier,
)
from server.code.app.index.denylist import denylist_for, takes_path
from server.code.app.index.sandbox import tool_mounts
from server.code.domain.index.repos import checkout_for
from server.code.domain.index.state import written_at
from server.core.paths import SCIP_HARNESS_DIR
from server.settings import settings

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from server.code.app.index.scip_delta import ScipApplyStats
    from server.code.domain.index.repos import RepoConfig
    from server.code.domain.index.state import IndexState
    from server.code.store.index import CodeRepo

logger = logging.getLogger("loom.workers.code_scip_jvm_delta")

_HARNESS = SCIP_HARNESS_DIR / "run_jvm_delta.sh"
PRODUCER = "jvm"
WATERMARK = "scip_commit_jvm"
# not a setting: the version run_jvm_delta.sh writes, which no other reader opens
JVM_DELTA_VERSIONS: tuple[int, ...] = (3,)
# not a setting: scip-java 0.13 and later run on Java 17 or newer
_JDK_MIN = 17
# not a setting: `java -version` of a JDK without a release file answers at once
_JAVA_VERSION_TIMEOUT_S = 30
# The JDK's version: release's JAVA_VERSION="21.0.13", or `java -version`'s
# `version "1.8.0_402"`, whose second number is the major of Java 8 and older.
_JAVA_VERSION = re.compile(r'(?:JAVA_VERSION=|version )"(\d+)(?:\.(\d+))?')

# not a setting: the note lines read in run_jvm_delta.sh's output, and the note each gives
NOTHING_BUILT = ">> jvm: no build root builds this tree: "
LEFT_OUT = ">> jvm: sources left out of the build: "
NOTES: tuple[tuple[str, str], ...] = ((NOTHING_BUILT, "jvm_not_built"),)


@dataclass
class CodeScipJvmDeltaResult:
    repos_checked: int = 0
    deltas_applied: int = 0
    skipped: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


class _Tools(NamedTuple):
    scip_java: Path  # the resolved launcher
    java_home: Path  # the JDK _tools checked: the resolved java's bin/..
    path: str  # the job's PATH: <java_home>/bin, then the search path
    mounts: list[Path]  # read-only toolchain mounts


class JvmDirs(NamedTuple):
    """The entry's directory and what one pass writes beneath it, all in `work/`."""

    entry: Path  # <code_scip_jvm_cache>/<org>/<namespace>
    work: Path  # entry/work: removed before and after each pass; the job's out_dir
    home: Path  # work/home
    m2: Path  # work/m2: the pass's Maven local repository
    m2_user: Path  # work/m2-user: MAVEN_USER_HOME


async def run_pass() -> CodeScipJvmDeltaResult:
    # No gc_checkout: a current or skipped pass never asked own_checkout about the tree;
    # _run_repo repacks only a tree it took (_gc_after).
    return await run_tier(
        "code_scip_jvm_delta",
        PRODUCER,
        WATERMARK,
        CodeScipJvmDeltaResult(),
        _run_repo,
        runs_repo_code=True,
    )


def _bin_dirs() -> list[str]:
    """code_scip_jvm_bin_dir, and the directory of an absolute code_scip_java_path."""
    scip_java = Path(settings.code_scip_java_path)
    return [
        str(Path(d).absolute())
        for d in (
            settings.code_scip_jvm_bin_dir,
            str(scip_java.parent) if scip_java.is_absolute() else "",
        )
        if d
    ]


def _search_path() -> str:
    """The bin directories, then the server's PATH without its empty or relative entries,
    which would name the working directory here and the checkout inside the job."""
    server = os.environ.get("PATH", os.defpath).split(os.pathsep)
    return os.pathsep.join([*_bin_dirs(), *(d for d in server if os.path.isabs(d))])


def _scip_java(search: str) -> tuple[Path | None, str]:
    """(the scip-java launcher, why it is missing): a bare name from `search` (the bin
    directories, then the server's PATH); a path as written, made absolute, which must be
    an executable file. compiler_tier.resolve_binary would look a bare name up on the
    server's PATH alone, and miss a launcher only in code_scip_jvm_bin_dir."""
    name = settings.code_scip_java_path
    if os.sep not in name:
        found = shutil.which(name, path=search)
        if found:
            return Path(found).absolute(), ""
        return None, "scip-java missing (scip-java on PATH or in LOOM_CODE_SCIP_JVM_BIN_DIR)"
    path = Path(name).absolute()
    if path.is_file() and os.access(path, os.X_OK):
        return path, ""
    return None, f"scip-java missing at {path}"


def _jdk_major(java_home: Path, java: str) -> int | None:
    """The JDK's major version from its release file, which every JDK 9 and later ships,
    else from `java -version`; None when neither names one."""
    try:
        text = (java_home / "release").read_text(errors="replace")
    except OSError:
        try:
            done = subprocess.run(
                [java, "-version"],
                capture_output=True,
                text=True,
                errors="replace",
                env={},
                timeout=_JAVA_VERSION_TIMEOUT_S,
            )
        except (OSError, subprocess.TimeoutExpired):
            return None
        text = done.stderr
    found = _JAVA_VERSION.search(text)
    if found is None:
        return None
    major, minor = int(found[1]), found[2]
    return int(minor) if major == 1 and minor else major


def _tools() -> tuple[_Tools | None, str]:
    """The toolchain the build runs with, or why the tier skips (sync: it reads the JDK).
    The job's PATH starts with the checked JDK's bin, so every java and javac the build
    finds by name is that JDK's; Maven is required whatever the tree holds."""
    if sys.platform != "linux":
        return None, "the JVM tier runs on Linux only"
    search = _search_path()
    scip_java, missing = _scip_java(search)
    if scip_java is None:
        return None, missing
    java = shutil.which("java", path=search)
    if java is None:
        return None, "java missing (a JDK 17 or newer on PATH or in LOOM_CODE_SCIP_JVM_BIN_DIR)"
    java_home = Path(java).resolve().parent.parent
    javac = java_home / "bin" / "javac"
    if not (javac.is_file() and os.access(javac, os.X_OK)):
        return None, f"no javac beside {java_home}/bin/java: the JVM tier needs a JDK, not a JRE"
    major = _jdk_major(java_home, java)
    if major is None:
        return None, f"no Java version readable at {java_home}"
    if major < _JDK_MIN:
        return None, f"{java_home} is Java {major}; scip-java 0.14.2 needs Java 17 or newer"
    path = f"{java_home / 'bin'}{os.pathsep}{search}"
    mvn = shutil.which("mvn", path=path)
    if mvn is None:
        return None, "mvn missing (Maven on PATH or in LOOM_CODE_SCIP_JVM_BIN_DIR)"
    tool_dirs = (
        *map(Path, _bin_dirs()),
        java_home,
        Path(mvn).resolve().parent.parent,
        scip_java.resolve().parent,
    )
    mounts = [m for d in tool_dirs for m in tool_mounts(d)]
    return _Tools(scip_java, java_home, path, list(dict.fromkeys(mounts))), ""


def _resolve_paths(cfg: RepoConfig) -> tuple[Path, bool, _Tools | None, str]:
    """(checkout, whether it was fresh, tools, why the entry skips), none of which
    writes: freshness is read before resolve_checkout can initialize the tree."""
    checkout = Path(checkout_for(cfg, PRODUCER)).absolute()
    fresh = tier_checkout.fresh_checkout(checkout)
    root = settings.code_scip_jvm_cache
    if reason := tier_caches.unsafe_root(root, "code_scip_jvm_cache"):
        return checkout, fresh, None, f"code_scip_jvm_cache {root}: {reason}"
    tools, missing = _tools()
    return checkout, fresh, tools, missing


def _heap_mb() -> int:
    """code_scip_jvm_heap_mb, capped at three quarters of code_sandbox_memory_mb (each
    process's data memory), which leaves room for metaspace, code cache and stacks."""
    cap = settings.code_sandbox_memory_mb * 3 // 4
    if settings.code_scip_jvm_heap_mb <= cap:
        return settings.code_scip_jvm_heap_mb
    logger.info(
        "code_scip_jvm_delta: heap capped at %d MiB, three quarters of LOOM_CODE_SANDBOX_MEMORY_MB",
        cap,
    )
    return cap


async def _run_repo(repo: CodeRepo, cfg: RepoConfig, result: CodeScipJvmDeltaResult) -> bool | None:
    """One entry's pass. False: a note stands (written by this pass, or found by a pass
    that finds the tier current), and run_tier writes no ok record over it; None:
    run_tier records the pass."""
    state = await repo.all_state(cfg.org, cfg.namespace)
    reached_at = written_at(state.get("git_head"))  # before the target: the watermark's time
    target = await compiler_target(repo, cfg)
    # a git_head the first fast pass wrote after the read above has no time to date the
    # watermark by: the next pass reads both
    if not target or not reached_at:
        result.skipped.append(f"{cfg.namespace}: git_head not seeded")
        return None
    scip_commit, past, _ = await read_watermark(repo, cfg, WATERMARK)
    if target == scip_commit:
        # current: a note stands until a pass leaves nothing out
        return False if _note_stands(state) else None
    if await refusal_held(repo, cfg, WATERMARK, scip_commit, target, result, {}):
        return None
    checkout, fresh, tools, missing = await asyncio.to_thread(_resolve_paths, cfg)
    if tools is None:
        result.skipped.append(f"{cfg.namespace}: {missing}")
        return None
    # a tree the tier did not create is refused before Loom or git touches it, so before
    # _prepare_checkout, which shares the mirror's packs into its .git (kind permission)
    await asyncio.to_thread(tier_checkout.own_checkout, cfg, checkout, PRODUCER, fresh=fresh)
    _, bare, unusable = await asyncio.to_thread(resolve_checkout, cfg, PRODUCER)
    if unusable:
        result.skipped.append(f"{cfg.namespace}: {unusable}")
        return None
    await asyncio.to_thread(tier_checkout.mark_checkout, checkout, PRODUCER)
    async with _gc_after(cfg):
        fetch_s = fetch_timeout_s()  # one read for every git step
        await git(
            checkout, *checkout_fetch_args(bare, target), local_remote=bare, timeout_s=fetch_s
        )
        await tier_checkout.move_checkout(checkout, target, timeout_s=fetch_s)
        dirs = await asyncio.to_thread(prepare_jvm_dirs, cfg, full=not scip_commit)
        try:
            kept = dirs.work / "kept.txt"
            await _write_kept(cfg, bare, target, kept)
            out = await _run_harness(
                checkout, scip_commit or "--full", target, dirs, tools, cfg=cfg, kept=kept
            )
            stats = await _apply(repo, cfg, scip_commit, target, dirs.work / "delta.json")
        finally:
            await asyncio.to_thread(_after_pass, dirs, checkout, cfg)
        await _move_watermark(repo, cfg, target, reached_at, past)
        if stats is not None:
            result.deltas_applied += 1
            logger.info(
                "code_scip_jvm_delta: %s %s..%s applied %s",
                cfg.namespace,
                (scip_commit or "full")[:8],
                target[:8],
                stats.model_dump(),
            )
        if note := _note(out):
            kind, text = note
            await tier_health.note_unavailable(
                repo, cfg.org, cfg.namespace, PRODUCER, text, kind=kind
            )
            return False  # the note stands for this pass: no ok record clears it
        _log_left_out(cfg, out)
    return None


async def _apply(
    repo: CodeRepo, cfg: RepoConfig, scip_commit: str, target: str, path: Path
) -> ScipApplyStats | None:
    """The delta at `path` applied as the tier's; None when the harness wrote none."""
    try:
        delta = await open_tier_delta(
            repo, cfg, WATERMARK, scip_commit, target, path, {}, versions=JVM_DELTA_VERSIONS
        )
    except FileNotFoundError:
        # the harness writes no delta when the window holds no JVM change
        logger.info("code_scip_jvm_delta: %s no JVM changes in window", cfg.namespace)
        return None
    from server.code.app.index.scip_delta import apply_delta

    if not scip_commit:
        # a full run sees the whole tree: a JVM document it does not emit is gone
        delta.deleted_files = gone_documents(
            await repo.live_scip_paths(cfg.org, cfg.namespace), delta, PRODUCER
        )
    return await apply_delta(repo, cfg.org, cfg.namespace, delta, tier=PRODUCER)


@contextlib.asynccontextmanager
async def _gc_after(cfg: RepoConfig) -> AsyncIterator[None]:
    """The tier's checkout repacked when due (`gc_tier_checkout`) once the work in it
    ends, whether the pass applied, noted or failed, so the objects a build that keeps
    failing fetches are packed too. A cancelled or stopped pass (a BaseException) leaves
    the gc to the next one: no gc keeps a pass the supervisor cut running."""
    try:
        yield
    except Exception:
        await gc_tier_checkout(cfg, PRODUCER)
        raise
    await gc_tier_checkout(cfg, PRODUCER)


def prepare_jvm_dirs(cfg: RepoConfig, *, full: bool) -> JvmDirs:
    """The entry's directories for one pass (sync). <root>/<org> and the entry 0700, the
    entry marked tier=jvm; an existing entry whose marker does not name jvm is refused
    (kind permission), never emptied. A full run empties the accepted entry, its marker
    kept. `work/` is made afresh, and a link a job planted at any of these paths is
    unlinked, never followed."""
    entry = tier_caches.ensure_entry(settings.code_scip_jvm_cache, cfg, PRODUCER)
    if full:
        tier_caches.empty_entry(entry)
    work = tier_caches.fresh_dir(entry / "work")
    dirs = JvmDirs(entry, work, work / "home", work / "m2", work / "m2-user")
    for d in (dirs.home, dirs.m2, dirs.m2_user):
        tier_caches.ensure_dir(d)
    return dirs


def _after_pass(dirs: JvmDirs, checkout: Path, cfg: RepoConfig) -> None:
    """Both markers as the tier writes them, whatever the job did to them (a job without
    the sandbox can delete one or put a directory there); then nothing the pass wrote in
    work/ stays: the delta, the per-pass Maven repository and anything else the job left
    there. The build's output in the checkout stays until the next pass's clean."""
    tier_checkout.mark_checkout(checkout, PRODUCER)
    tier_caches.restore_marker(dirs.entry, PRODUCER, cfg)
    tier_caches.remove_tree(dirs.work)


async def _write_kept(cfg: RepoConfig, bare: Path, target: str, path: Path) -> None:
    """The target's paths the entry keeps by its path prefixes and denylist (the rule an
    upload's list follows), NUL-separated in byte order, for the harness's JVM_KEPT.
    Read from the mirror the checkout was just fetched from, which holds the target; a
    mirror that cannot list it raises GitError, before the job. A name that is not UTF-8
    reads with U+FFFD and matches no path the harness lists."""
    deny, prefixes = denylist_for(cfg), tuple(cfg.path_prefixes)
    names = await gitrepo.ls_tree(str(bare), target)
    kept = sorted(p.encode() for p in names if takes_path(prefixes, deny, p, declared=False))
    await asyncio.to_thread(path.write_bytes, b"".join(p + b"\0" for p in kept))


def _harness_env(
    dirs: JvmDirs, tools: _Tools, cfg: RepoConfig, kept: Path | None
) -> dict[str, str]:
    """The harness's environment. No writer token, entry token or LOOM_* setting: the
    build runs the repository's own code. HOME is the pass's own, never the server's,
    which a build would fill with ~/.m2 outside the sandbox. Without `kept` the harness
    keeps every source."""
    return {
        **passthrough_env(cfg),
        **gitrepo.git_config_env(),
        "PATH": tools.path,
        "PYTHON": sys.executable,  # converter needs the server's venv (protobuf runtime)
        "DELTA_OUT": str(dirs.work / "delta.json"),
        "JVM_JOB": "1",
        "JVM_OWN_HOME": "1",  # HOME is the pass's own: work/home, or the sandbox's scratch home
        "SCIP_JAVA": str(tools.scip_java),
        "MAVEN": "mvn",
        "JAVA_HOME": str(tools.java_home),
        "JVM_M2": str(dirs.m2),
        "MAVEN_USER_HOME": str(dirs.m2_user),
        "JVM_HEAP_MB": str(_heap_mb()),
        "HOME": str(dirs.home),  # the sandbox replaces it with its scratch home
        "LANG": "C.UTF-8",
        **({"JVM_KEPT": str(kept)} if kept is not None else {}),
    }


async def _run_harness(
    checkout: Path,
    base: str,
    head: str,
    dirs: JvmDirs,
    tools: _Tools,
    *,
    cfg: RepoConfig,
    kept: Path | None = None,
) -> str:
    """`run_jvm_delta.sh` in job mode as one repository job: the builds run in the
    checkout, the delta goes to work/. Writable: the checkout and work/, never the entry
    directory, which holds the marker. `kept`: the list `_write_kept` wrote; without it
    (the docker smoke) every source is kept. Returns the masked output, whose note lines
    _run_repo reads."""
    env = _harness_env(dirs, tools, cfg, kept)
    returncode, out, printed = await run_harness(
        _HARNESS,
        checkout,
        [base, head],
        env,
        out_dir=dirs.work,
        timeout_s=settings.code_scip_jvm_delta_timeout_seconds,
        readonly=tools.mounts,
        network=True,
    )
    if returncode != 0:
        raise harness_failure(returncode, out, printed)
    return out


def _note(out: str) -> tuple[str, str] | None:
    """(kind, entries) of the last note line the harness printed, None without one."""
    for line in reversed(out.splitlines()):
        for prefix, kind in NOTES:
            if line.startswith(prefix):
                return kind, line.removeprefix(prefix)
    return None


def _log_left_out(cfg: RepoConfig, out: str) -> None:
    """The left-out line at info, while the record reads ok."""
    for line in out.splitlines():
        if line.startswith(LEFT_OUT):
            logger.info(
                "code_scip_jvm_delta: %s sources left out: %s",
                cfg.namespace,
                line.removeprefix(LEFT_OUT),
            )


def _note_stands(state: IndexState) -> bool:
    """Whether the entry's tier_health:jvm record is one of the notes. A pass that finds
    the tier current then returns False, so run_tier writes no ok record over the note
    (record turns any record that is not ok into ok). Read from the state the pass
    already holds."""
    from server.code.domain.index import tier_health as health

    record = health.from_state(state).get(PRODUCER)
    kinds = {kind for _, kind in NOTES}
    return record is not None and record.state == "unavailable" and record.kind in kinds


async def _move_watermark(
    repo: CodeRepo, cfg: RepoConfig, target: str, reached_at: int, past: int
) -> None:
    """scip_commit_jvm at `target`, dated when the fast tier reached git_head as this
    pass began: a fast-tier file rewritten for another commit since then reads as stale
    against it (scip_stale_paths). One version past `past`, the row the pass read before
    it built (`read_watermark`), after the pass's claim, also when it applied nothing: a
    batch that published while it built keeps its watermark (`move_watermark`). The one
    place a freshness model change edits."""
    from server.code.app.index.scip_delta import move_watermark
    from server.code.workers.scip_apply import watermark_time

    stamp = watermark_time(reached_at)
    await move_watermark(repo, cfg.org, cfg.namespace, PRODUCER, target, stamp=stamp, past=past)


__all__ = ["JVM_DELTA_VERSIONS", "PRODUCER", "WATERMARK", "CodeScipJvmDeltaResult", "run_pass"]
