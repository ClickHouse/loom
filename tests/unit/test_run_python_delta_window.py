"""run_python_delta.sh narrows a delta with a base to its window: scip-python reads a
scip-pyrightconfig.json that is the checkout's pyrightconfig.json with `include` set to the
window's changed .py and .pyi files, and the file is gone when the pass ends, failed or not.
A first run reads the whole tree, as does a delta whose checkout has a config that selects the
files itself, and a window that changes the root config or while that config is a link. The window keeps the checkout's exclude, and leaves out a changed file in a virtual
environment when that config names no exclude, as pyright does as it walks the tree. A
window config a killed pass left behind is removed before the next pass indexes."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

_HARNESS = Path(__file__).resolve().parents[2] / "scripts" / "scip_harness"
_WINDOW_CONFIG = "scip-pyrightconfig.json"

# the stub indexer keeps the window config it was given and writes an empty index
_INDEXER = """#!/usr/bin/env bash
echo ran >>"$CALLS"
if [[ -f scip-pyrightconfig.json ]]; then cp scip-pyrightconfig.json "$SEEN"; fi
while [[ $# -gt 0 ]]; do [[ "$1" == "--output" ]] && : >"$2"; shift; done
exit "${INDEXER_EXIT:-0}"
"""


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


def _commit(repo: Path, msg: str) -> str:
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", msg)
    return _git(repo, "rev-parse", "HEAD")


def _window_config(text: str) -> dict:
    """The window config as pyright reads it: the harness's comment line, then JSON."""
    first, _, rest = text.partition("\n")
    assert first.startswith("//")
    return json.loads(rest)


class _Tree:
    """A checkout with src/a.py, src/b.py and src/c.py, the harness in the worker's mode
    and the stub indexer."""

    def __init__(self, tmp_path: Path, files: dict[str, str] | None = None) -> None:
        self.tmp = tmp_path
        self.repo = tmp_path / "repo"
        (self.repo / "src").mkdir(parents=True)
        for name in ("a", "b", "c"):
            (self.repo / "src" / f"{name}.py").write_text(f"x_{name} = 1\n")
        for rel, text in (files or {}).items():
            (self.repo / rel).write_text(text)
        _git(tmp_path, "init", "-q", str(self.repo))
        self.base = _commit(self.repo, "init")
        indexer = tmp_path / "scip-python"
        indexer.write_text(_INDEXER)
        indexer.chmod(0o755)
        self.calls = tmp_path / "calls"
        self.seen = tmp_path / "seen.json"
        self.delta = tmp_path / "delta.json"
        self.env = {
            **os.environ,
            "CALLS": str(self.calls),
            "SEEN": str(self.seen),
            "DELTA_OUT": str(self.delta),
            "PYTHON": sys.executable,
            "SCIP_PYTHON": str(indexer),
        }

    def run(self, base: str, head: str, **env: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["bash", str(_HARNESS / "run_python_delta.sh"), str(self.repo), base, head],
            env={**self.env, **env},
            capture_output=True,
            text=True,
            check=False,
        )

    @property
    def indexed(self) -> bool:
        return self.calls.exists()

    @property
    def left_behind(self) -> bool:
        return (self.repo / _WINDOW_CONFIG).exists()


@pytest.mark.parametrize(
    "own",
    [None, '{"exclude": ["build"], "extraPaths": ["lib"]}'],
    ids=["harness's pyrightconfig", "checkout's pyrightconfig"],
)
def test_a_delta_reads_the_windows_changed_files_and_removes_the_config(
    tmp_path: Path, own: str | None
) -> None:
    t = _Tree(tmp_path, {"pyrightconfig.json": own} if own else None)
    (t.repo / "src" / "a.py").write_text("x_a = 2\n")
    (t.repo / "src" / "d.py").write_text("from src.a import x_a\n")
    (t.repo / "src" / "c.py").unlink()
    (t.repo / "README.md").write_text("docs\n")
    done = t.run(t.base, _commit(t.repo, "edit a, add d, delete c"))
    assert done.returncode == 0, done.stdout + done.stderr
    assert t.indexed and t.seen.exists()
    # every setting of the config scip-python would read, `include` the window's .py files
    pyright = json.loads((t.repo / "pyrightconfig.json").read_text())
    assert "include" not in pyright
    assert _window_config(t.seen.read_text()) == {**pyright, "include": ["src/a.py", "src/d.py"]}
    assert not t.left_behind
    delta = json.loads(t.delta.read_text())
    # the stub's index is empty: a changed file it holds no document for is retired too
    assert delta["base"] == t.base
    assert delta["deleted_files"] == ["src/a.py", "src/c.py", "src/d.py"]


def test_a_window_that_changes_the_root_config_reads_the_whole_tree(tmp_path: Path) -> None:
    """The config says which files the index holds, so a window that changes it can move
    any file: the pass writes no window config and converts the whole index."""
    t = _Tree(tmp_path, {"pyrightconfig.json": '{"exclude": ["build"]}'})
    (t.repo / "pyrightconfig.json").write_text('{"exclude": ["src/b.py"]}')
    (t.repo / "src" / "a.py").write_text("x_a = 2\n")
    done = t.run(t.base, _commit(t.repo, "exclude b, edit a"))
    assert done.returncode == 0, done.stdout + done.stderr
    assert "the python project config changed" in done.stdout
    assert t.indexed and not t.seen.exists() and not t.left_behind
    # the stub's index is empty: each tracked file it lacks is retired
    delta = json.loads(t.delta.read_text())
    assert delta["deleted_files"] == ["src/a.py", "src/b.py", "src/c.py"]


def test_a_failed_delta_removes_the_config_too(tmp_path: Path) -> None:
    t = _Tree(tmp_path)
    (t.repo / "src" / "a.py").write_text("x_a = 2\n")
    done = t.run(t.base, _commit(t.repo, "edit a"), INDEXER_EXIT="1")
    assert done.returncode == 1
    assert _window_config(t.seen.read_text())["include"] == ["src/a.py"]
    assert not t.left_behind and not t.delta.exists()


def test_a_first_run_reads_the_whole_tree(tmp_path: Path) -> None:
    t = _Tree(tmp_path)
    done = t.run("--full", t.base)
    assert done.returncode == 0, done.stdout + done.stderr
    assert t.indexed and not t.seen.exists() and not t.left_behind


@pytest.mark.parametrize("first_run", [True, False], ids=["first run", "delta"])
def test_a_window_config_a_killed_pass_left_is_removed_before_indexing(
    tmp_path: Path, first_run: bool
) -> None:
    """Read by the next pass, it would narrow that pass to the killed pass's window: a
    first run to those files alone."""
    t = _Tree(tmp_path)
    (t.repo / "src" / "a.py").write_text("x_a = 2\n")
    head = _commit(t.repo, "edit a")
    assert t.run(t.base, head).returncode == 0
    # what a pass over another window wrote, as a pass killed before its exit hook leaves it
    (t.repo / _WINDOW_CONFIG).write_text(t.seen.read_text().replace("src/a.py", "src/b.py"))
    t.seen.unlink()
    done = t.run("--full" if first_run else t.base, head)
    assert done.returncode == 0, done.stdout + done.stderr
    assert not t.left_behind
    if first_run:
        assert not t.seen.exists()
    else:
        assert _window_config(t.seen.read_text())["include"] == ["src/a.py"]


@pytest.mark.parametrize(
    ("name", "text", "said"),
    [
        (_WINDOW_CONFIG, '{"exclude": ["build"]}\n', f"has its own {_WINDOW_CONFIG}"),
        ("pyrightconfig.json", '{"include": ["src"]}\n', "names an include"),
        (
            "pyrightconfig.json",
            '// the checkout\'s settings\n{"exclude": ["build"]}\n',
            "is not a plain JSON object",
        ),
    ],
    ids=["own scip-pyrightconfig", "own include", "not plain JSON"],
)
def test_a_delta_whose_checkout_selects_its_files_reads_the_whole_tree(
    tmp_path: Path, name: str, text: str, said: str
) -> None:
    """A list of changed files cannot stand in for what the checkout's config selects:
    the pass reads its config untouched, as a first run does."""
    t = _Tree(tmp_path, {name: text})
    (t.repo / "src" / "a.py").write_text("x_a = 2\n")
    done = t.run(t.base, _commit(t.repo, "edit a"))
    assert done.returncode == 0, done.stdout + done.stderr
    assert f"{said}: indexing the whole tree" in done.stdout
    assert t.indexed and (t.repo / name).read_text() == text
    if name == _WINDOW_CONFIG:
        assert t.seen.read_text() == text
    else:
        assert not t.seen.exists() and not t.left_behind


@pytest.mark.parametrize(
    ("config", "changed"),
    [
        ('{"exclude": ["vendor"]}', "vendor/pkg/mod.py"),
        ('{"extraPaths": ["lib"]}', ".github/scripts/release.py"),
    ],
    ids=["own exclude", "no exclude"],
)
def test_a_delta_that_changes_an_excluded_file_keeps_the_checkouts_exclude(
    tmp_path: Path, config: str, changed: str
) -> None:
    """The window leaves out what a whole-tree pass leaves out: the checkout's `exclude`,
    or pyright's defaults, which drop `.github/`, when it names none. The excluded file stays
    in `include`, and scip-python indexes it when a window file imports it."""
    t = _Tree(tmp_path, {"pyrightconfig.json": config})
    path = t.repo / changed
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("x = 2\n")
    (t.repo / "src" / "a.py").write_text("x_a = 2\n")
    done = t.run(t.base, _commit(t.repo, f"edit a and {changed}"))
    assert done.returncode == 0, done.stdout + done.stderr
    assert t.indexed and not t.left_behind
    assert _window_config(t.seen.read_text()) == {
        **json.loads(config),
        "include": sorted(["src/a.py", changed]),
    }


def _venv(repo: Path, marker: str) -> None:
    """A committed virtual environment at venv/, as pyright tells one by `marker`."""
    path = repo / "venv" / marker
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("")


@pytest.mark.parametrize(
    ("config", "marker"),
    [
        ('{"extraPaths": ["lib"]}', "pyvenv.cfg"),
        ('{"extraPaths": ["lib"]}', "bin/activate"),
        ('{"extraPaths": ["lib"]}', "Scripts/activate"),
        ('{"exclude": ["/abs/build"]}', "pyvenv.cfg"),
    ],
    ids=["pyvenv.cfg", "bin/activate", "Scripts/activate", "only an absolute exclude"],
)
def test_a_window_leaves_out_a_changed_file_in_a_virtual_environment(
    tmp_path: Path, config: str, marker: str
) -> None:
    """With no `exclude` pyright reads, a whole-tree pass skips each virtual environment
    it walks into, but an `include` file inside one is indexed."""
    t = _Tree(tmp_path, {"pyrightconfig.json": config})
    _venv(t.repo, marker)
    (t.repo / "venv" / "lib").mkdir(exist_ok=True)
    (t.repo / "venv" / "lib" / "x.py").write_text("x = 2\n")
    (t.repo / "src" / "a.py").write_text("x_a = 2\n")
    done = t.run(t.base, _commit(t.repo, "edit a and the environment"))
    assert done.returncode == 0, done.stdout + done.stderr
    assert _window_config(t.seen.read_text()) == {**json.loads(config), "include": ["src/a.py"]}
    assert (
        "changed .py files in the window: 1, leaving out 1 in a virtual environment" in done.stdout
    )
    assert not t.left_behind


def test_a_window_of_virtual_environment_files_alone_indexes_none(tmp_path: Path) -> None:
    """An empty `include` would read as the whole tree: each file is excluded instead."""
    t = _Tree(tmp_path, {"pyrightconfig.json": '{"extraPaths": ["lib"]}'})
    _venv(t.repo, "pyvenv.cfg")
    (t.repo / "venv" / "lib").mkdir()
    for name in ("x", "y"):
        (t.repo / "venv" / "lib" / f"{name}.py").write_text("x = 2\n")
    done = t.run(t.base, _commit(t.repo, "update the environment"))
    assert done.returncode == 0, done.stdout + done.stderr
    assert "every changed .py file lies in a virtual environment: indexing none" in done.stdout
    changed = ["venv/lib/x.py", "venv/lib/y.py"]
    assert _window_config(t.seen.read_text()) == {
        "extraPaths": ["lib"],
        "include": changed,
        "exclude": changed,
    }


def test_a_checkout_exclude_keeps_a_virtual_environment_file_in_the_window(
    tmp_path: Path,
) -> None:
    """Any `exclude` entry turns pyright's own leaving out of virtual environments off, for
    a whole-tree pass as for a window."""
    t = _Tree(tmp_path, {"pyrightconfig.json": '{"exclude": ["build"]}'})
    _venv(t.repo, "pyvenv.cfg")
    (t.repo / "venv" / "x.py").write_text("x = 2\n")
    (t.repo / "src" / "a.py").write_text("x_a = 2\n")
    done = t.run(t.base, _commit(t.repo, "edit a and the environment"))
    assert done.returncode == 0, done.stdout + done.stderr
    assert _window_config(t.seen.read_text())["include"] == ["src/a.py", "venv/x.py"]
    assert "changed .py files in the window: 2\n" in done.stdout


@pytest.mark.parametrize(
    ("tracked", "says"),
    [
        # a root config the repository holds as a link counts as changed in every window
        (True, "or is a link — converting the whole index"),
        (False, "pyrightconfig.json is a link, unreadable or too large: indexing the whole tree"),
    ],
    ids=["tracked", "untracked"],
)
def test_a_linked_pyrightconfig_reads_the_whole_tree_and_says_why(
    tmp_path: Path, tracked: bool, says: str
) -> None:
    t = _Tree(tmp_path, {"pyright.json": '{"exclude": ["build"]}\n'})
    link = t.repo / "pyrightconfig.json"
    if tracked:
        link.symlink_to("pyright.json")
    (t.repo / "src" / "a.py").write_text("x_a = 2\n")
    head = _commit(t.repo, "link the config, edit a" if tracked else "edit a")
    if not tracked:
        link.symlink_to("pyright.json")
    done = t.run(t.base, head)
    assert done.returncode == 0, done.stdout + done.stderr
    assert says in done.stdout
    assert t.indexed and not t.seen.exists() and not t.left_behind


def test_an_unknown_action_is_refused_and_removes_nothing(tmp_path: Path) -> None:
    t = _Tree(tmp_path)
    (t.repo / "src" / "a.py").write_text("x_a = 2\n")
    assert t.run(t.base, _commit(t.repo, "edit a")).returncode == 0
    (t.repo / _WINDOW_CONFIG).write_text(t.seen.read_text())
    done = subprocess.run(
        [sys.executable, str(_HARNESS / "pyright_window.py"), "wrte", str(t.repo), str(t.seen)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert done.returncode == 2 and "usage" in done.stderr
    assert t.left_behind


def test_a_delete_only_window_writes_the_empty_index_and_no_config(tmp_path: Path) -> None:
    t = _Tree(tmp_path)
    (t.repo / "src" / "c.py").unlink()
    done = t.run(t.base, _commit(t.repo, "delete c"))
    assert done.returncode == 0, done.stdout + done.stderr
    assert not t.indexed and not t.left_behind
    delta = json.loads(t.delta.read_text())
    assert delta["files"] == [] and delta["deleted_files"] == ["src/c.py"]


@pytest.mark.parametrize(
    ("tracked", "says"),
    [
        (True, "or is a link — converting the whole index"),
        (False, "the checkout has its own scip-pyrightconfig.json: indexing the whole tree"),
    ],
    ids=["tracked", "untracked"],
)
def test_a_link_at_the_window_configs_name_is_left_alone(
    tmp_path: Path, tracked: bool, says: str
) -> None:
    """What is at the name is the checkout's own config: a link to a file yet to exist,
    whether the repository holds it or not, and nothing is written through it."""
    t = _Tree(tmp_path)
    outside = tmp_path / "outside.json"
    if tracked:
        (t.repo / _WINDOW_CONFIG).symlink_to(outside)
    (t.repo / "src" / "a.py").write_text("x_a = 2\n")
    head = _commit(t.repo, "edit a beside a link" if tracked else "edit a")
    if not tracked:
        (t.repo / _WINDOW_CONFIG).symlink_to(outside)
    done = t.run(t.base, head)
    assert done.returncode == 0, done.stdout + done.stderr
    assert says in done.stdout
    assert t.indexed and not outside.exists() and (t.repo / _WINDOW_CONFIG).is_symlink()
