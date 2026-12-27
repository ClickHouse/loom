"""A path an operator configures is read one way. Git and the kernel follow a link before
the `..` after it, `abspath` and a shell's `cd` fold the two as text, and `$(...)` drops a
newline at the end. Each job here gets one directory by a path that reads as another one
too, does its work, and must have worked in the first and left the second as it was."""

from __future__ import annotations

import ast
import asyncio
import contextlib
import json
import os
import re
import subprocess
import time
from collections.abc import AsyncIterator, Callable
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from server.code.app.index import (
    bootstrap,
    compiler_tier,
    entry_paths,
    gitrepo,
    mirrors,
    retire,
    sandbox,
    scip_full,
    tier_caches,
    tier_checkout,
)
from server.code.app.index.tier_health import ToolOutputError
from server.code.domain.index import repos
from server.code.domain.index.compiler_tiers import TIER_PRODUCERS
from server.code.domain.index.repos import (
    RepoConfig,
    checkout_for,
    default_checkout_dir,
    sibling_checkout,
)
from server.settings import settings
from tests.unit.code_fixtures import repo_config

# Each spelling of a directory `d`; `link` leads to `real/sub`, `linked` to `real`.
SPELLINGS = {
    "plain": "real/d",
    "up-from-a-link": "link/../d",
    "a-link-on-the-way": "linked/d",
    "a-link": "named",
    "trailing-slash": "real/d/",
    "newline-at-the-end": "real/d\n",
    "newline-inside": "real/d\nd",
    "another-case": "REAL/D",
}
OLD_S = 30 * 86400


def _old(path: Path) -> Path:
    path.mkdir(parents=True)
    (path / "kept.txt").write_text("edited\n")
    os.utime(path, (time.time() - OLD_S,) * 2)
    return path


@pytest.fixture(params=SPELLINGS)
def spelled(request: Any, tmp_path: Path) -> SimpleNamespace:
    """`given` names the directory `at`; `others` are the ones a reader of its text finds."""
    (tmp_path / "real" / "sub").mkdir(parents=True)
    (tmp_path / "real" / "d").mkdir()
    (tmp_path / "link").symlink_to("real/sub", target_is_directory=True)
    (tmp_path / "linked").symlink_to("real", target_is_directory=True)
    (tmp_path / "named").symlink_to("real/d", target_is_directory=True)
    if request.param == "another-case" and not (tmp_path / "REAL").exists():
        pytest.skip("this volume tells upper case from lower case")
    given = f"{tmp_path}/{SPELLINGS[request.param]}"
    os.makedirs(given, exist_ok=True)
    texts = {os.path.normpath(given), given.rstrip("\n")}
    others = [Path(t) for t in texts if not os.path.exists(t) or not os.path.samefile(t, given)]
    for other in others:
        other.mkdir(exist_ok=True)
    return SimpleNamespace(given=given, at=Path(os.path.realpath(given)), others=others)


def _reads_as(path: str | os.PathLike[str]) -> Path:
    """The directory a job finds at `path` once the sandbox has mounted it by its text."""
    return Path(os.path.realpath(os.path.normpath(path)))


def _entries(monkeypatch: pytest.MonkeyPatch, *cfgs: Any) -> None:
    monkeypatch.setattr(repos, "configured_repos", lambda: list(cfgs))


def test_the_mirror_sweep_removes_from_the_root_it_locked(spelled, monkeypatch) -> None:
    async def named() -> tuple[set[str], set[str]]:
        return set(), {f"{spelled.given}/checkout-code-cfg"}

    for root in (spelled.at, *spelled.others):
        for name in ("checkout-code-cfg", "checkout-old", "o__old.git"):
            _old(root / name)
    monkeypatch.setattr(settings, "code_repos_root", spelled.given)
    monkeypatch.setattr(settings, "code_self_service_enabled", True)
    monkeypatch.setattr(mirrors, "_named_paths", named)

    removed = asyncio.run(mirrors.sweep())

    assert {_reads_as(p) for p in removed} == {
        spelled.at / "checkout-old",
        spelled.at / "o__old.git",
    }
    assert (spelled.at / "checkout-code-cfg" / "kept.txt").exists()
    for other in spelled.others:
        assert len(list(other.glob("*/kept.txt"))) == 3
        assert not (other / ".sweep-lock").exists()


def test_a_removed_entry_takes_the_mirror_under_the_root(spelled, monkeypatch) -> None:
    for root in (spelled.at, *spelled.others):
        _old(root / "x.git")
    monkeypatch.setattr(settings, "code_repos_root", spelled.given)
    cfg = repo_config(git_dir=f"{spelled.given}/x.git")
    assert asyncio.run(retire.remove_mirror_if_orphaned(cfg, []))
    assert not (spelled.at / "x.git").exists()
    for other in spelled.others:
        # an operator's mirror, which only the text of its path puts under the root
        assert (other / "x.git" / "kept.txt").exists()
        assert not asyncio.run(
            retire.remove_mirror_if_orphaned(repo_config(git_dir=f"{other}/x.git"), [])
        )
        assert (other / "x.git" / "kept.txt").exists()


def test_a_removed_entry_leaves_a_mirror_a_link_under_the_root_leads_to(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`<root>/team` leads out of the root, so `<root>/team/x.git` is the operator's."""
    theirs = _old(tmp_path / "theirs" / "x.git")
    (tmp_path / "root").mkdir()
    (tmp_path / "root" / "team").symlink_to(theirs.parent, target_is_directory=True)
    monkeypatch.setattr(settings, "code_repos_root", str(tmp_path / "root"))
    cfg = repo_config(git_dir=str(tmp_path / "root" / "team" / "x.git"))
    assert not asyncio.run(retire.remove_mirror_if_orphaned(cfg, []))
    assert (theirs / "kept.txt").exists()


def _clone(monkeypatch: pytest.MonkeyPatch, git_dir: str) -> Path:
    """`clone_mirror` with a job that only notes the directory it may write."""
    seen: list[Path] = []

    async def job(argv: list[str], *, writable: list[Path], **_: Any) -> SimpleNamespace:
        seen.extend(writable)
        assert argv[-1] == str(writable[0])
        return SimpleNamespace(returncode=0, stderr=b"")

    async def access(*_a: Any, **_k: Any) -> dict[str, Any]:
        return {}

    monkeypatch.setattr(sandbox, "run_job", job)
    monkeypatch.setattr(gitrepo, "job_access", access)
    _entries(monkeypatch)
    assert asyncio.run(bootstrap.clone_mirror(repo_config(git_dir=git_dir))) == ""
    return seen[0]


def test_a_clone_is_written_beside_the_mirror_it_becomes(spelled, monkeypatch) -> None:
    for root in (spelled.at, *spelled.others):
        _old(root / "x.git.partial-1-2")
    tmp = _clone(monkeypatch, f"{spelled.given}/x.git/")
    assert _reads_as(tmp.parent) == spelled.at
    assert sorted(p.name for p in spelled.at.iterdir()) == ["x.git", "x.git.clone-lock"]
    for other in spelled.others:
        assert [p.name for p in other.iterdir()] == ["x.git.partial-1-2"]


def test_a_clone_makes_a_missing_root_where_its_path_leads(tmp_path: Path, monkeypatch) -> None:
    (tmp_path / "real" / "sub").mkdir(parents=True)
    (tmp_path / "link").symlink_to("real/sub", target_is_directory=True)
    _clone(monkeypatch, f"{tmp_path}/link/../d/x.git")
    assert (tmp_path / "real" / "d" / "x.git").is_dir()
    assert not (tmp_path / "d").exists()


def test_a_git_job_gets_the_mirror_that_was_locked(spelled, monkeypatch) -> None:
    seen: list[str] = []

    async def job(argv: list[str], _label: str, git_dir: str, *_: Any) -> tuple[int, bytes, bytes]:
        seen.extend((git_dir, argv[argv.index("--git-dir") + 1]))
        return 0, b"", b""

    monkeypatch.setattr(gitrepo, "_network_git", job)
    remote = "https://github.com/o/r.git"
    asyncio.run(gitrepo._git(spelled.given, "fetch", remote, remote=remote))
    assert {_reads_as(p) for p in seen} == {spelled.at}


def test_a_git_job_reads_a_local_remote_as_git_does(spelled) -> None:
    assert _reads_as(gitrepo.job_remote(spelled.given)) == spelled.at


def test_the_cache_sweep_removes_from_the_root_it_locked(spelled, monkeypatch) -> None:
    async def none() -> Any:
        return set()

    async def no_paths() -> Any:
        return set(), set()

    for root in (spelled.at, *spelled.others):
        entry = _old(root / "o" / "gone")
        tier_caches.write_marker(entry, tier_caches.MARKER, "jvm", "a test cache")
        os.utime(entry, (time.time() - OLD_S,) * 2)
    monkeypatch.setattr(settings, "code_scip_go_modcache", "")
    monkeypatch.setattr(settings, "code_scip_jvm_cache", spelled.given)
    monkeypatch.setattr(mirrors, "_named_entries", none)
    monkeypatch.setattr(mirrors, "_named_paths", no_paths)
    assert [_reads_as(p) for p in asyncio.run(mirrors.sweep_caches())] == [
        spelled.at / "o" / "gone"
    ]
    for other in spelled.others:
        assert (other / "o" / "gone" / "kept.txt").exists()


def test_a_full_run_works_and_tidies_in_one_work_directory(spelled, monkeypatch) -> None:
    for root in (spelled.at, *spelled.others):
        _old(root / "scip_full_old")
    monkeypatch.setattr(settings, "code_scip_work_dir", spelled.given)
    _entries(monkeypatch)
    assert _reads_as(scip_full.work_dir() or "") == spelled.at
    assert not (spelled.at / "scip_full_old").exists()
    for other in spelled.others:
        assert (other / "scip_full_old" / "kept.txt").exists()


HANDED_ON: dict[str, Callable[[str], str | os.PathLike[str]]] = {
    "a tier's checkout": lambda given: compiler_tier.tier_tree(
        repo_config(scip_checkout_dir=given, scip_producer="go"), "go"
    ),
    "a tier's cache": lambda given: tier_caches.entry_dir(given, repo_config()).parents[1],
    "the fetch lock's mirror": lambda given: mirrors.fetch_lock_path(given)[: -len(".fetch-lock")],
}


@pytest.mark.parametrize("what", HANDED_ON)
def test_a_job_mounts_the_directory_that_was_judged(spelled, what: str) -> None:
    assert _reads_as(HANDED_ON[what](spelled.given)) == spelled.at


def test_what_a_job_must_not_read_and_what_evaluate_makes_are_under_the_root(
    spelled, monkeypatch
) -> None:
    from server.cli import evaluate

    monkeypatch.setattr(settings, "code_repos_root", spelled.given)
    assert _reads_as(sandbox._data_paths()[0]) == spelled.at
    monkeypatch.setattr(evaluate, "_commit", lambda *_: pytest.fail("made"))
    run: Any = SimpleNamespace(code="demo")
    with pytest.raises(pytest.fail.Exception):
        evaluate._code_changed(run)
    assert _reads_as(run.checkout) == spelled.at / "demo"


def test_an_empty_root_is_no_directory(tmp_path: Path, monkeypatch) -> None:
    """`LOOM_CODE_REPOS_ROOT=` names nothing, not the working directory: nothing in that is
    swept or removed, and no harness gets it as the mirror."""

    async def named() -> tuple[set[str], set[str]]:
        return set(), set()

    old = _old(tmp_path / "checkout-old"), _old(tmp_path / "x.git")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(settings, "code_repos_root", "")
    monkeypatch.setattr(settings, "code_self_service_enabled", True)
    monkeypatch.setattr(mirrors, "_named_paths", named)
    assert entry_paths.physical("") == ""
    assert asyncio.run(mirrors.sweep()) == []
    cfg = repo_config(git_dir=str(tmp_path / "x.git"))
    assert not asyncio.run(retire.remove_mirror_if_orphaned(cfg, []))
    assert all((path / "kept.txt").exists() for path in old)
    assert mirrors._disk_of("").total == mirrors._disk_of(str(tmp_path)).total


@pytest.fixture(
    params=[
        *("file/../d", "missing/../d", "linked/../d", "by-file", "by-missing"),
        *("up-file/d", "up-missing/d", "two/d", "loop/../d"),
    ]
)
def astray(request: Any, tmp_path: Path) -> SimpleNamespace:
    """`given` goes up from a file, from nothing or from a link to nothing, in its own text or
    in a link's target, which git and the kernel refuse. `beside` is the directory its text
    folds to."""
    (tmp_path / "file").write_text("")
    for name, target in {
        "linked": "gone",
        "by-file": "file/../d",
        "by-missing": "missing/../d",
        "up-file": "file/..",
        "up-missing": "missing/..",
        "two": "up-file",
        "loop": "loop",
    }.items():
        (tmp_path / name).symlink_to(target, target_is_directory=True)
    beside = tmp_path / "d"
    beside.mkdir()
    return SimpleNamespace(given=f"{tmp_path}/{request.param}", beside=beside, tmp=tmp_path)


def _names(tmp: Path) -> list[str]:
    return sorted(p.name for p in tmp.iterdir())


def test_a_path_that_leads_nowhere_is_not_read_as_the_one_beside_it(astray, monkeypatch) -> None:
    async def none() -> Any:
        return set()

    async def no_paths() -> Any:
        return set(), set()

    before = _names(astray.tmp)
    for name in ("checkout-old", "x.git", "x.git.partial-1-2", "scip_full_old", "o/gone"):
        _old(astray.beside / name)
    tier_caches.write_marker(astray.beside / "o" / "gone", tier_caches.MARKER, "jvm", "a cache")
    os.utime(astray.beside / "o" / "gone", (time.time() - OLD_S,) * 2)
    kept = sorted(astray.beside.rglob("kept.txt"))
    monkeypatch.setattr(settings, "code_repos_root", astray.given)
    monkeypatch.setattr(settings, "code_self_service_enabled", True)
    monkeypatch.setattr(settings, "code_scip_go_modcache", "")
    monkeypatch.setattr(settings, "code_scip_jvm_cache", astray.given)
    monkeypatch.setattr(settings, "code_scip_work_dir", astray.given)
    monkeypatch.setattr(mirrors, "_named_entries", none)
    monkeypatch.setattr(mirrors, "_named_paths", no_paths)
    _entries(monkeypatch)

    assert asyncio.run(mirrors.sweep()) == []
    assert mirrors._sweep_root(astray.given, set(), set()) == []
    assert asyncio.run(mirrors.sweep_caches()) == []
    assert tier_caches.unsafe_root(astray.given)
    for git_dir in (f"{astray.given}/x.git", f"{astray.beside}/x.git"):
        cfg = repo_config(git_dir=git_dir)
        assert not asyncio.run(retire.remove_mirror_if_orphaned(cfg, []))
    clone = repo_config(git_dir=f"{astray.given}/x.git")
    assert asyncio.run(bootstrap.clone_mirror(clone)).startswith("clone failed")
    with pytest.raises(OSError):
        scip_full.work_dir()
    assert sorted(astray.beside.rglob("kept.txt")) == kept
    assert _names(astray.tmp) == before


@pytest.mark.parametrize("given", ["/", "//", "/usr/..", "up/..", "root"])
def test_the_sweep_never_locks_the_filesystem_root(given: str, tmp_path, monkeypatch) -> None:
    """`up` leads to `/usr` and `root` to `/`. The stub lets no sweep in, so one that asks for
    the lock removes nothing here."""
    asked: list[str] = []

    @contextlib.asynccontextmanager
    async def refused(path: str) -> AsyncIterator[bool]:
        asked.append(path)
        yield False

    (tmp_path / "up").symlink_to("/usr", target_is_directory=True)
    (tmp_path / "root").symlink_to("/", target_is_directory=True)
    monkeypatch.setattr(mirrors, "_host_lock", refused)
    monkeypatch.setattr(settings, "code_self_service_enabled", True)
    monkeypatch.setattr(settings, "code_repos_root", os.path.join(tmp_path, given))
    assert asyncio.run(mirrors.sweep()) == [] and asked == []
    monkeypatch.setattr(settings, "code_repos_root", str(tmp_path))
    assert asyncio.run(mirrors.sweep()) == [] and asked == [f"{tmp_path}/.sweep-lock"]


def test_a_tier_takes_no_checkout_its_path_does_not_lead_to(astray, monkeypatch) -> None:
    """Nor may its text make the tree beside it one the JVM tier derives, and so cleans."""
    subprocess.run(["git", "init", "-q", str(astray.beside)], check=True)
    before = _names(astray.tmp)
    for primary in ("clang", "go", "python", "typescript", "jvm"):
        cfg = repo_config(
            scip_checkout_dir=astray.given, scip_producer=primary, git_dir=str(astray.beside)
        )
        _entries(monkeypatch, cfg)
        for producer in {primary, "go"}:
            assert str(compiler_tier.tier_tree(cfg, producer)).startswith(astray.given)
            assert "leads nowhere" in compiler_tier.shared_tree(cfg, producer)
            assert "leads nowhere" in (compiler_tier.resolve_checkout(cfg, producer)[2] or "")
    monkeypatch.setattr(settings, "code_scip_checkout_dir", astray.given)
    assert not tier_checkout.derived_checkout(repo_config(), astray.beside, "jvm")
    assert _names(astray.tmp) == before


@pytest.mark.parametrize("given", ["/", "//", "/usr/..", ""])
@pytest.mark.parametrize("primary", ["clang", "go", "jvm"])
def test_no_tier_works_in_the_filesystem_root_or_in_an_unset_checkout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, given: str, primary: str
) -> None:
    """The process runs inside a clone, which `/` with its separators stripped would name."""
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(settings, "code_scip_checkout_dir", given)
    cfg = repo_config(scip_checkout_dir=given, scip_producer=primary, git_dir=str(tmp_path))
    _entries(monkeypatch, cfg)
    for producer in TIER_PRODUCERS:
        tree = compiler_tier.tier_tree(cfg, producer)
        assert compiler_tier.shared_tree(cfg, producer)
        assert compiler_tier.resolve_checkout(cfg, producer)[2]
        if given:
            assert os.path.realpath(checkout_for(cfg, producer)) == os.path.realpath(tree)
            assert not tree.resolve().is_relative_to(tmp_path.resolve())
    assert [p.name for p in tmp_path.iterdir()] == [".git"]


@pytest.mark.parametrize("given", ["app/.", "app/sub/..", "app/sub/../"])
def test_a_checkout_that_ends_in_a_dot_gets_no_tier_beside_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, given: str
) -> None:
    """`app/..jvm` lies in the checkout and not beside it: the primary tier's clean would
    remove it."""
    (tmp_path / "app" / "sub").mkdir(parents=True)
    cfg = repo_config(scip_checkout_dir=f"{tmp_path}/{given}", scip_producer="clang")
    _entries(monkeypatch, cfg)
    assert not compiler_tier.shared_tree(cfg, "clang")
    assert "ends in a dot" in compiler_tier.shared_tree(cfg, "jvm")


def test_a_name_beside_the_filesystem_root_stays_absolute() -> None:
    assert default_checkout_dir("/", "code-x") == "/checkout-code-x"
    assert default_checkout_dir("/srv/checkout/", "code-x") == "/srv/checkout-code-x"
    assert default_checkout_dir("checkout", "code-x") == "./checkout-code-x"
    assert sibling_checkout("/", "go") == "/.go"
    assert sibling_checkout("/srv/checkout/", "go") == "/srv/checkout.go"


@pytest.mark.parametrize("full", [True, False], ids=["full", "window"])
@pytest.mark.parametrize("inner", ["tree", "work/tree", "m2"])
def test_a_jvm_pass_clears_no_cache_that_holds_an_entry_s_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, full: bool, inner: str
) -> None:
    """Another entry works in the cache directory: in the entry's own, in `work`, which every
    pass makes new, or behind a link where the pass makes a directory."""
    from server.code.workers import scip_jvm_delta

    cache = tmp_path / "cache"
    held, other = cache / "o" / "held", tmp_path / "other"
    held.mkdir(parents=True)
    tier_caches.write_marker(held, tier_caches.MARKER, "jvm", "a test cache")
    (held / "dep.jar").write_text("x")
    _old(other)
    if inner == "m2":
        (held / inner).symlink_to(other, target_is_directory=True)
    else:
        _old(held / inner)
    monkeypatch.setattr(settings, "code_scip_jvm_cache", str(cache))
    cfg = repo_config(org="o", namespace="held", scip_producer="go")
    _entries(monkeypatch, cfg, repo_config(namespace="b", scip_checkout_dir=str(held / inner)))
    if full or inner != "tree":
        with pytest.raises(ToolOutputError, match="holds the checkout or the mirror of an entry"):
            scip_jvm_delta.prepare_jvm_dirs(cfg, full=full)
    else:
        scip_jvm_delta.prepare_jvm_dirs(cfg, full=full)
    assert (held / inner / "kept.txt").read_text() == "edited\n"
    assert (held / "dep.jar").exists()


def test_a_link_a_build_left_in_its_cache_is_unlinked_and_not_followed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No entry's path goes through the link: unlinking it takes nothing from the checkout it
    leads to, and refusing it would let a build stop its own tier."""
    theirs, cache = _old(tmp_path / "theirs"), tmp_path / "cache"
    cache.mkdir()
    _entries(monkeypatch, repo_config(scip_checkout_dir=str(theirs)))
    (cache / "m2").symlink_to(theirs, target_is_directory=True)
    tier_caches.ensure_dir(cache / "m2")
    assert (cache / "m2").is_dir() and not (cache / "m2").is_symlink()
    assert (theirs / "kept.txt").read_text() == "edited\n"


@pytest.mark.parametrize("producer", TIER_PRODUCERS)
def test_an_entry_s_own_checkout_that_holds_another_one_s_is_not_moved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, producer: str
) -> None:
    app, bare = tmp_path / "app", tmp_path / "x.git"
    for tree in (app, app / "sub", bare):
        subprocess.run(["git", "init", "-q", str(tree)], check=True)
    cfg = repo_config(git_dir=str(bare), scip_checkout_dir=str(app), scip_producer=producer)
    inner = repo_config(namespace="b", git_dir=str(bare), scip_checkout_dir=str(app / "sub"))
    _entries(monkeypatch, cfg)
    assert compiler_tier.resolve_checkout(cfg, producer)[2] is None
    _entries(monkeypatch, cfg, inner)
    why = compiler_tier.resolve_checkout(cfg, producer)[2] or ""
    assert "holds the checkout or the mirror of an entry" in why
    assert compiler_tier.others_tree(cfg, producer, app)
    # Loom's repository tracks nothing under its `var/`, where a source install keeps them
    monkeypatch.setattr(compiler_tier, "REPO_ROOT", app.resolve())
    inner = repo_config(namespace="b", git_dir=str(bare), scip_checkout_dir=f"{app}/var/b")
    _entries(monkeypatch, cfg, inner)
    assert compiler_tier.resolve_checkout(cfg, producer)[2] is None


def test_physical_keeps_a_last_link_and_a_path_without_dots(tmp_path: Path, monkeypatch) -> None:
    (tmp_path / "real" / "sub").mkdir(parents=True)
    (tmp_path / "link").symlink_to("real/sub", target_is_directory=True)
    monkeypatch.chdir(tmp_path)
    for given, want in {
        "link": f"{tmp_path}/link",
        "link/": f"{tmp_path}/link",
        "missing/x.git": f"{tmp_path}/missing/x.git",
        "link/../sub": f"{os.path.realpath(tmp_path)}/real/sub",
        "link/../../link": f"{os.path.realpath(tmp_path)}/link",
        "link/..": f"{os.path.realpath(tmp_path)}/real",
    }.items():
        assert entry_paths.physical(given) == want


ROOT = Path(__file__).resolve().parents[2]
CODE = (
    *("server/code/app/index/*.py", "server/code/workers/*.py", "server/code/domain/index/*.py"),
    *("server/cli/code*.py", "server/cli/evaluate.py"),
)
# (file, function) of each call that reads a path as text, and why no configured directory
# is judged, removed or mounted by its answer alone.
AS_TEXT: dict[tuple[str, str], str] = {
    ("entry_paths.py", "physical"): "the one reading; the text it folds holds no `..`",
    ("entry_paths.py", "_walk"): "one name at a time, its parent resolved",
    ("sandbox.py", "_spellings"): "one of three spellings, the resolved one among them",
    ("sandbox.py", "_inside"): "as `_spellings`",
    ("sandbox.py", "_readonly_paths"): "a toolchain, read-only",
    ("sandbox.py", "mount_refusal"): "a toolchain, read-only",
    ("sandbox.py", "_var_and_home"): "Loom's own directories, not configured",
    ("sandbox.py", "hidden_places"): "an entry added by path, compared as written",
    ("gitrepo.py", "listed_root"): "an entry added by path, compared as written",
    ("gitrepo.py", "mount_fault"): "an entry added by path, compared as written",
    ("local_paths.py", "admit"): "an entry added by path: one with `..` is refused first",
    ("local_paths.py", "_git_file_refusal"): "the text of a refusal",
    ("compiler_tier.py", "resolve_binary"): "an executable",
    ("scip_jvm_delta.py", "_bin_dirs"): "a directory of executables, read-only",
    ("scip_jvm_delta.py", "_scip_java"): "an executable",
    ("evaluate.py", "_not_beside_the_server"): "asks whether the root is writable",
}


def _reads_text(node: ast.AST) -> bool:
    return isinstance(node, ast.Attribute) and (
        node.attr == "absolute" or ast.unparse(node) in ("os.path.abspath", "os.path.normpath")
    )


def test_every_text_reading_of_a_path_is_listed() -> None:
    """A new `abspath`, `normpath` or `absolute()` in the code index: use
    `entry_paths.physical` for a configured path, or list the call with its reason."""
    found = set()
    for path in (p for pattern in CODE for p in ROOT.glob(pattern)):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) and any(
                _reads_text(n) for n in ast.walk(node)
            ):
                found.add((path.name, node.name))
    assert not found - set(AS_TEXT), "use entry_paths.physical or list the call"


def test_no_harness_captures_a_checkout_s_path_from_a_command() -> None:
    """`$(dirname ...)`, `$(basename ...)`, `$(pwd)` and `$(realpath ...)` drop a newline at
    the end of a name: `absolute_dir` and `git_path` set a variable instead."""
    captured = re.compile(r"\$\([^\n]*\b(dirname|basename|pwd|realpath)\b")
    named = re.compile(r"\$\{?[12]\b|CHECKOUT|BARE|\.git\b|\babspath\b|git rev-parse")
    for script in sorted((ROOT / "scripts" / "scip_harness").glob("*.sh")):
        lines = script.read_text(encoding="utf-8").splitlines()
        assert [n for n in lines if captured.search(n) and named.search(n)] == [], script.name
        assert not any("os.path.abspath" in n for n in lines), script.name


# (file, function) of each call that removes a tree or force checks one out, and what keeps
# an entry's checkout or mirror, the filesystem root and a neighbour out of it.
REMOVES: dict[tuple[str, str], str] = {
    ("entry_paths.py", "remove_dir"): "`keeps`; every tree found by its name goes through it",
    ("tier_caches.py", "remove_tree"): "`keeps`; every removal in a cache goes through it",
    ("bootstrap.py", "clone_mirror"): "the temp tree this clone made",
    ("sandbox.py", "_probe_seatbelt"): "the temp directory it made",
    ("sandbox.py", "_probe_job"): "the temp directory it made",
    ("sandbox.py", "run_sandboxed"): "the temp directory it made",
    ("evaluate.py", "remove"): "the checkout this run made",
    ("tier_checkout.py", "move_checkout"): "`own_checkout`, asked by the JVM worker before",
    ("compiler_tier.py", "checkout_lead_steps"): "`shared_tree`, `others_tree` for a named tree",
    ("scip_go_delta.py", "_run_repo"): "`shared_tree` in `resolve_checkout`",
    ("scip_py_delta.py", "_run_repo"): "`shared_tree` in `resolve_checkout`",
    ("scip_ts_delta.py", "_run_repo"): "`shared_tree` in `resolve_checkout`",
}


def test_every_removal_of_a_tree_is_listed() -> None:
    """A new `rmtree`, forced checkout or clean in the code index: remove through
    `entry_paths.remove_dir`, or list the call with what guards it."""
    found = set()
    for path in (p for pattern in CODE for p in ROOT.glob(pattern)):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) and any(
                (isinstance(n, ast.Attribute) and n.attr == "rmtree")
                or (isinstance(n, ast.Constant) and n.value in ("--force", "-ffdxq"))
                for n in ast.walk(node)
            ):
                found.add((path.name, node.name))
    assert not found - set(REMOVES), "use entry_paths.remove_dir or list the call"


@pytest.mark.parametrize("given", ["new", "new/deep", "named/new", "to-new", "link/../new"])
def test_a_checkout_that_is_not_there_yet_is_made_where_its_path_leads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, given: str
) -> None:
    (tmp_path / "real" / "sub").mkdir(parents=True)
    (tmp_path / "named").symlink_to("real", target_is_directory=True)
    (tmp_path / "link").symlink_to("real/sub", target_is_directory=True)
    (tmp_path / "to-new").symlink_to("real/later", target_is_directory=True)
    path = f"{tmp_path}/{given}"
    assert entry_paths.no_directory(path) == ""
    cfg = repo_config(scip_checkout_dir=path, scip_producer="clang", git_dir=f"{path}.git")
    _entries(monkeypatch, cfg)
    assert compiler_tier.shared_tree(cfg, "clang") == ""
    assert compiler_tier.shared_tree(cfg, "go") == ""


def _operator(monkeypatch: pytest.MonkeyPatch, *entries: dict[str, Any]) -> None:
    """The entries as the loader reads them from the operator's JSON."""
    monkeypatch.setattr(settings, "code_repos_json", json.dumps(entries))
    monkeypatch.setattr(settings, "code_self_service_enabled", False)


# What makes the loader skip an entry, beside the paths it names.
SKIPPED: dict[str, dict[str, Any]] = {
    "credential": {"git_remote": "https://user:pw@example.com/o/b.git"},
    "indexer": {"indexer": "nobody"},
    "namespace": {"namespace": "a.b"},
    "no-namespace": {"namespace": ""},
    "duplicate": {"namespace": "held"},
}


@pytest.fixture(params=SKIPPED)
def skipped(request: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    """The entry `held` runs the JVM tier; the loader skips the one beside it, which works in
    `checkout` with its mirror at `mirror`."""

    def enter(checkout: Path, mirror: Path) -> RepoConfig:
        monkeypatch.setattr(settings, "code_scip_jvm_cache", str(tmp_path / "cache"))
        own = {"org": "o", "repo": "o/held", "namespace": "held", "scip_producer": "jvm"}
        own |= {"scip_checkout_dir": f"{tmp_path}/held", "git_dir": f"{tmp_path}/held.git"}
        broken = {"org": "o", "repo": "o/b", "namespace": "b"}
        broken |= {"scip_checkout_dir": str(checkout), "git_dir": str(mirror)}
        _operator(monkeypatch, own, broken | SKIPPED[request.param])
        (cfg,) = repos.configured_repos()
        assert repos.config_error_count() == 1
        return cfg

    return enter


def _cache(tmp_path: Path) -> Path:
    held = tmp_path / "cache" / "o" / "held"
    held.mkdir(parents=True)
    tier_caches.write_marker(held, tier_caches.MARKER, "jvm", "a test cache")
    return held


@pytest.mark.parametrize("inner", ["tree", "work/tree", "m2/x.git"])
def test_a_jvm_pass_keeps_the_directories_of_an_entry_the_loader_skipped(
    tmp_path: Path, skipped: Any, inner: str
) -> None:
    from server.code.workers import scip_jvm_delta

    held = _cache(tmp_path)
    _old(held / inner)
    at, away = held / inner, tmp_path / "away"
    cfg = skipped(*((away, at) if inner.endswith(".git") else (at, away)))
    with pytest.raises(ToolOutputError, match="holds the checkout or the mirror of an entry"):
        scip_jvm_delta.prepare_jvm_dirs(cfg, full=True)
    assert (at / "kept.txt").read_text() == "edited\n"


def test_a_skipped_entry_elsewhere_stops_no_tier_and_no_clean_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, skipped: Any
) -> None:
    from server.code.workers import scip_jvm_delta

    held = _cache(tmp_path)
    (held / "dep.jar").write_text("x")
    cfg = skipped(tmp_path / "b", tmp_path / "b.git")
    for full in (False, True):
        dirs = scip_jvm_delta.prepare_jvm_dirs(cfg, full=full)
        tier_caches.remove_tree(dirs.work)
    assert not (held / "dep.jar").exists()
    for producer in TIER_PRODUCERS:
        assert compiler_tier.shared_tree(cfg, producer) == ""
    left = _old(tmp_path / "held.git.partial-1-2")
    bootstrap._drop_stale_clones(cfg.git_dir)
    assert not left.exists()


def test_no_job_takes_a_tree_of_an_entry_the_loader_skipped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, skipped: Any
) -> None:
    for name in ("held/sub", "held.go", "held.git.partial-1-2", "scip_old", "theirs/x.git"):
        _old(tmp_path / name)
    cfg = skipped(tmp_path / "held" / "sub", tmp_path / "away")
    assert "holds the checkout" in compiler_tier.shared_tree(cfg, "jvm")
    with pytest.raises(ToolOutputError, match="holds the checkout"):
        tier_checkout.own_checkout(cfg, tmp_path / "held", "jvm", fresh=True)
    cfg = skipped(tmp_path / "held.go", tmp_path / "away")
    assert "another entry's checkout" in compiler_tier.shared_tree(cfg, "go")
    assert compiler_tier.others_tree(cfg, "clang", tmp_path / "held.go")
    cfg = skipped(tmp_path / "scip_old", tmp_path / "held.git.partial-1-2")
    bootstrap._drop_stale_clones(cfg.git_dir)
    monkeypatch.setattr(settings, "code_scip_work_dir", str(tmp_path))
    scip_full.work_dir()
    monkeypatch.setattr(settings, "code_repos_root", str(tmp_path / "theirs"))
    cfg = skipped(tmp_path / "away", tmp_path / "theirs" / "x.git")
    monkeypatch.setattr(settings, "code_self_service_enabled", True)
    monkeypatch.setattr(repos, "_registry_loaded", True)
    gone = repo_config(namespace="gone", git_dir=f"{tmp_path}/theirs/x.git")
    assert not asyncio.run(retire.remove_mirror_if_orphaned(gone, [cfg]))
    for name in ("held.git.partial-1-2", "scip_old", "theirs/x.git"):
        assert (tmp_path / name / "kept.txt").exists(), name


def _with_broken(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, broken: dict[str, Any], **healthy: Any
) -> RepoConfig:
    """The healthy entry `app` beside one the loader skips, both beside the scalar checkout."""
    monkeypatch.setattr(settings, "code_scip_checkout_dir", f"{tmp_path}/checkout")
    app = {"org": "o", "repo": "o/app", "namespace": "app", "git_dir": f"{tmp_path}/app.git"}
    _operator(monkeypatch, app | healthy, {"org": "o", "repo": "o/b"} | broken)
    (cfg,) = repos.configured_repos()
    assert repos.config_error_count() == 1
    return cfg


@pytest.mark.parametrize("namespace", ["app/web", "app.go", "app.jvm", "../app", ""])
def test_a_namespace_the_loader_refuses_claims_no_directory_by_its_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, namespace: str
) -> None:
    """`checkout-app/web` would lie in the checkout of `app` and `checkout-app.go` is its Go
    tier's. A directory such an entry names stays its own."""
    cfg = _with_broken(monkeypatch, tmp_path, {"namespace": namespace, "repo": ""})
    assert cfg.scip_checkout_dir == f"{tmp_path}/checkout-app"
    for producer in TIER_PRODUCERS:
        assert compiler_tier.shared_tree(cfg, producer) == "", producer
    scalar = replace(cfg, namespace="", scip_checkout_dir="")
    assert compiler_tier.others_tree(scalar, "clang", tmp_path / "checkout") == ""
    named = {"namespace": namespace, "scip_checkout_dir": f"{cfg.scip_checkout_dir}/web"}
    cfg = _with_broken(monkeypatch, tmp_path, named)
    assert "holds the checkout" in compiler_tier.shared_tree(cfg, "clang")


@pytest.mark.parametrize("field", ["git_dir", "scip_checkout_dir"])
@pytest.mark.parametrize("loaded", [False, True], ids=["skipped", "loaded"])
@pytest.mark.parametrize("name", ["x\0y", "x\ud800y"], ids=["nul", "surrogate"])
def test_a_path_no_directory_can_have_stops_no_healthy_entry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, field: str, name: str, loaded: bool
) -> None:
    """Of an entry the loader skipped, and of one it read."""
    cfg = _with_broken(monkeypatch, tmp_path, {"namespace": "b.c", field: f"{tmp_path}/{name}"})
    if loaded:
        dirs = {"scip_checkout_dir": f"{tmp_path}/b", field: f"{tmp_path}/{name}"}
        theirs = replace(cfg, namespace="b", **dirs)
        _entries(monkeypatch, theirs, cfg)
        assert field == "git_dir" or "no directory" in compiler_tier.shared_tree(theirs, "go")
    for producer in TIER_PRODUCERS:
        assert compiler_tier.shared_tree(cfg, producer) == ""
    assert compiler_tier.others_tree(cfg, "clang", tmp_path / "own") == ""
    assert entry_paths.remove_dir(str(_old(tmp_path / "left")))


def test_a_second_entry_of_one_namespace_takes_nothing_from_the_first(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The loader skips the second. The first may still name its own checkout by hand, and
    not the one only the second names."""
    app = tmp_path / "checkout-app"
    subprocess.run(["git", "init", "-q", str(app)], check=True)
    second = {"namespace": "app", "git_dir": f"{tmp_path}/other.git"}
    cfg = _with_broken(monkeypatch, tmp_path, second)
    assert compiler_tier.others_tree(cfg, "clang", app) == ""
    for producer in TIER_PRODUCERS:
        assert compiler_tier.shared_tree(cfg, producer) == ""
    theirs = tmp_path / "theirs"
    cfg = _with_broken(monkeypatch, tmp_path, second | {"scip_checkout_dir": str(theirs)})
    assert "skipped" in compiler_tier.others_tree(cfg, "clang", theirs)


def test_an_operator_entry_whose_namespace_a_page_row_took_keeps_its_checkout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The entry is still in the operator's JSON, so its directories are. A mirror two such
    entries shared goes with the last of them."""
    root = tmp_path / "repos"
    mirror = _old(root / "x.git")
    monkeypatch.setattr(settings, "code_repos_root", str(root))
    inner = {"org": "o", "repo": "o/in", "scip_checkout_dir": f"{tmp_path}/out/in"}
    inner["git_dir"] = str(mirror)
    outer = {"org": "o", "repo": "o/out", "namespace": "out", "git_dir": f"{tmp_path}/out.git"}
    outer["scip_checkout_dir"] = f"{tmp_path}/out"
    both = [inner | {"namespace": "in"}, inner | {"namespace": "in2"}]
    _operator(monkeypatch, outer, *both)
    gone = [c for c in repos.configured_repos() if c.namespace != "out"]
    monkeypatch.setattr(settings, "code_self_service_enabled", True)
    monkeypatch.setattr(repos, "_registry_loaded", True)
    monkeypatch.setattr(repos, "_page_namespaces", frozenset({("o", "in"), ("o", "in2")}))
    (cfg,) = repos.configured_repos()
    assert "holds the checkout" in compiler_tier.shared_tree(cfg, "clang")
    assert asyncio.run(retire.remove_mirror_if_orphaned(gone[0], [cfg]))
    assert not mirror.exists()


def test_a_removal_asks_for_the_skipped_entries_once_and_off_the_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked: list[bool] = []
    read = repos._operator_derivation

    def counted() -> Any:
        try:
            asyncio.get_running_loop()
            asked.append(True)
        except RuntimeError:
            asked.append(False)
        return read()

    _operator(monkeypatch)
    for n in range(4):
        _old(tmp_path / "work" / f"scip_{n}")
    mirror = _old(tmp_path / "repos" / "x.git")
    monkeypatch.setattr(settings, "code_scip_work_dir", str(tmp_path / "work"))
    monkeypatch.setattr(settings, "code_repos_root", str(tmp_path / "repos"))
    kept = entry_paths.configured_paths()
    monkeypatch.setattr(repos, "_operator_derivation", counted)
    entry_paths.configured_paths()
    once = len(asked)
    scip_full.work_dir()
    assert len(asked) == 2 * once and not list((tmp_path / "work").iterdir())
    assert entry_paths.keeps(str(mirror), kept) == "" and len(asked) == 2 * once
    asyncio.run(retire.remove_mirror_if_orphaned(repo_config(git_dir=str(mirror)), []))
    assert not mirror.exists() and True not in asked


def test_nothing_is_taken_or_removed_while_the_entries_do_not_parse(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The scalar entry stands in for the array, and no directory is known to be nobody's."""
    left = _old(tmp_path / "held.git.partial-1-2")
    cfg = repo_config(scip_checkout_dir=f"{tmp_path}/app", git_dir=f"{tmp_path}/held.git")
    _entries(monkeypatch, cfg)
    monkeypatch.setattr(settings, "code_repos_json", "[{")
    assert "not a JSON array" in compiler_tier.shared_tree(cfg, "clang")
    assert "not a JSON array" in compiler_tier.others_tree(cfg, "clang", tmp_path / "x")
    bootstrap._drop_stale_clones(cfg.git_dir)
    assert left.exists()
    mirror = _old(tmp_path / "repos" / "x.git")
    monkeypatch.setattr(settings, "code_repos_root", str(tmp_path / "repos"))
    gone = repo_config(namespace="gone", git_dir=str(mirror))
    assert not asyncio.run(retire.remove_mirror_if_orphaned(gone, [cfg]))
    assert mirror.exists()


def test_two_entries_on_one_checkout_never_share_a_tier_beside_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each worker holds its own entry's lock, so two forced checkouts could meet in
    `app.go`. The first entry that may run the tier keeps it."""
    app = f"{tmp_path}/app"
    first = repo_config(namespace="a", scip_checkout_dir=app, scip_producer="clang")
    second = repo_config(namespace="b", scip_checkout_dir=app, scip_producer="clang")
    _entries(monkeypatch, first, second)
    assert compiler_tier.shared_tree(first, "go") == ""
    assert "another entry's go tier" in compiler_tier.shared_tree(second, "go")
    assert compiler_tier.shared_tree(second, "clang") == ""  # as with one tier each
    first = replace(first, scip_excluded_producers=("go",))
    _entries(monkeypatch, first, second)
    assert compiler_tier.shared_tree(second, "go") == ""
