"""The Go compiler-tier worker reads its window from a real checkout: the
module directories (every go.mod) and the paths the window changed. Both
name files verbatim, so a module under a non-ASCII or spaced directory is
indexed, and a base the checkout lacks is BaseUnknown (the next run is
full), never an empty window."""

from __future__ import annotations

import asyncio
import os
import subprocess
from pathlib import Path

import pytest

from server.code.app.index.compiler_tier import BaseUnknown
from server.code.workers import scip_go_delta as w


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout.strip()


@pytest.fixture(autouse=True)
def _no_user_git_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    empty = tmp_path / "gitconfig"
    empty.write_text("")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(empty))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")


@pytest.fixture
def checkout(tmp_path: Path) -> tuple[Path, str, str]:
    co = tmp_path / "co"
    co.mkdir()
    _git(co, "init", "-q", "-b", "main")
    _git(co, "config", "user.email", "t@example.invalid")
    _git(co, "config", "user.name", "t")
    for d in ("", "svc/api", "svc/café", "tools/my tool"):
        (co / d).mkdir(parents=True, exist_ok=True)
        (co / d / "go.mod").write_text("module m\n")
    (co / "svc/api/main.go").write_text("package main\n")
    _git(co, "add", ".")
    _git(co, "commit", "-q", "-m", "base")
    base = _git(co, "rev-parse", "HEAD")
    (co / "svc/café/handler.go").write_text("package café\n")
    (co / "tools/my tool/run.go").write_text("package main\n")
    (co / "svc/api/main.go").unlink()
    _git(co, "add", "-A")
    _git(co, "commit", "-q", "-m", "window")
    return co, base, _git(co, "rev-parse", "HEAD")


def test_module_dirs_name_every_go_mod_verbatim(checkout: tuple[Path, str, str]) -> None:
    co, _base, _head = checkout
    assert asyncio.run(w._module_dirs(co)) == ["", "svc/api", "svc/café", "tools/my tool"]


def test_a_failed_module_dir_that_is_not_utf8_names_no_listed_module(
    checkout: tuple[Path, str, str],
) -> None:
    """The retry map keeps only modules the worker selected from its own listing, which is
    UTF-8 text. A failure line naming a dir that is not UTF-8 keeps its bytes, so it is
    none of them: no tier holds a row under such a name."""
    from server.code.domain.index.tier_health import failed_dir

    co, _base, _head = checkout
    raw = b"svc/n\xff"
    odd = co / os.fsdecode(raw)
    odd.mkdir(parents=True)
    (odd / "go.mod").write_text("module m\n")
    _git(co, "add", "-A")
    _git(co, "commit", "-q", "-m", "odd")
    named = failed_dir("svc/n%FF: go mod download failed: x")
    assert named == os.fsdecode(raw)
    assert named not in asyncio.run(w._module_dirs(co))


def test_the_window_names_its_changed_paths_verbatim(checkout: tuple[Path, str, str]) -> None:
    co, base, head = checkout
    changed = asyncio.run(w._changed_paths(co, base, head))
    assert sorted(changed) == ["svc/api/main.go", "svc/café/handler.go", "tools/my tool/run.go"]
    modules = w.modules_for_window(changed, asyncio.run(w._module_dirs(co)))
    assert sorted(modules) == ["svc/api", "svc/café", "tools/my tool"]


def test_a_go_work_a_window_adds_or_deletes_selects_every_module_below_it(tmp_path: Path) -> None:
    """Module `a` replaces `example.com/dep` with `../v1`. The window adds only a root
    `go.work` that uses `./a` and `./b` and replaces the dependency with `./v2`: `a`'s
    import of it now resolves in `v2`, and no file of a module changed. The go command
    reads the `go.work` for each module below it, so every one runs, as they do for the
    window that deletes it again."""
    co = tmp_path / "ws"
    co.mkdir()
    _git(co, "init", "-q", "-b", "main")
    _git(co, "config", "user.email", "t@example.invalid")
    _git(co, "config", "user.name", "t")
    files = {
        "a/go.mod": "module example.com/a\n\ngo 1.22\n\nrequire example.com/dep v0.0.0\n\n"
        "replace example.com/dep => ../v1\n",
        "a/x.go": 'package a\n\nimport "example.com/dep"\n\nfunc X() { dep.F() }\n',
        "b/go.mod": "module example.com/b\n\ngo 1.22\n",
        "b/y.go": "package b\n",
        "v1/go.mod": "module example.com/dep\n\ngo 1.22\n",
        "v1/dep.go": "package dep\n\nfunc F() {}\n",
        "v2/go.mod": "module example.com/dep\n\ngo 1.22\n",
        "v2/dep.go": "package dep\n\nfunc F() {}\n",
    }
    for path, text in files.items():
        (co / path).parent.mkdir(parents=True, exist_ok=True)
        (co / path).write_text(text)
    _git(co, "add", ".")
    _git(co, "commit", "-q", "-m", "modules")
    base = _git(co, "rev-parse", "HEAD")
    (co / "go.work").write_text(
        "go 1.22\n\nuse (\n\t./a\n\t./b\n)\n\nreplace example.com/dep => ./v2\n"
    )
    _git(co, "add", ".")
    _git(co, "commit", "-q", "-m", "workspace")
    added = _git(co, "rev-parse", "HEAD")
    _git(co, "rm", "-q", "go.work")
    _git(co, "commit", "-q", "-m", "no workspace")
    deleted = _git(co, "rev-parse", "HEAD")
    dirs = asyncio.run(w._module_dirs(co))
    for window in ((base, added), (added, deleted)):
        changed = asyncio.run(w._changed_paths(co, *window))
        assert changed == ["go.work"]
        assert w.modules_for_window(changed, dirs) == ["a", "b", "v1", "v2"]


def test_a_base_the_checkout_lacks_is_base_unknown(checkout: tuple[Path, str, str]) -> None:
    co, _base, head = checkout
    with pytest.raises(BaseUnknown):
        asyncio.run(w._changed_paths(co, "0" * 40, head))


def test_an_option_shaped_base_is_a_revision_not_an_option(
    checkout: tuple[Path, str, str], tmp_path: Path
) -> None:
    co, _base, head = checkout
    target = tmp_path / "written"
    with pytest.raises(BaseUnknown):
        asyncio.run(w._changed_paths(co, f"--output={target}", head))
    assert not target.exists()
