"""A path an operator configures is read one way. Git and the kernel follow a link before
the `..` after it, `abspath` and a shell's `cd` fold the two as text, and `$(...)` drops a
newline at the end. Each job here gets one directory by a path that reads as another one
too, does its work, and must have worked in the first and left the second as it was."""

from __future__ import annotations

import ast
import asyncio
import os
import re
import time
from collections.abc import Callable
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
    from server.code.domain.index import repos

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
    ("entry_paths.py", "links_of"): "one name at a time, its parent resolved",
    ("sandbox.py", "_binds"): "what a job is handed went through `physical`",
    ("sandbox.py", "_forms"): "as `_binds`, beside the resolved spelling",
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
