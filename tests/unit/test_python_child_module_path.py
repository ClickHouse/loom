"""Every Python child the shipped packages start by module name leaves the directory it
starts in off its module path: a census of their source, and one real child.

`python -m <module>` puts the directory it starts in first on the module path, so a
file there is imported in place of an installed module of the same name. `-P` or `-I`
before `-m` leaves that directory off."""

from __future__ import annotations

import ast
import itertools
import os
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest

from server.cli import lite
from server.core.paths import REPO_ROOT

# The directories a release ships from.
_SHIPPED_DIRS = ("server", "lite", "extractor", "source_worker")
# Where each package they hold lives, by the name a child imports it under. Loom Lite's
# own wheel holds no module: it installs the server's.
_SHIPPED_PACKAGES = {
    "server": "server",
    "loom_extractor": "extractor/loom_extractor",
    "loom_source_worker": "source_worker/loom_source_worker",
}


def _is_interpreter(node: ast.expr) -> bool:
    return (
        isinstance(node, ast.Attribute)
        and isinstance(node.value, ast.Name)
        and (node.value.id, node.attr) == ("sys", "executable")
    )


def _sequences(source: str) -> Iterator[tuple[int, list[ast.expr]]]:
    """The line and the elements of each list literal, tuple literal and call's
    positional arguments in `source`: where a command is written."""
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.List | ast.Tuple):
            yield node.lineno, node.elts
        elif isinstance(node, ast.Call):
            yield node.lineno, node.args


def _launches(source: str) -> list[tuple[int, list[str | None]]]:
    """The line and the elements before "-m" (None for one that is no string) of each
    child `source` starts by module. A sequence is one by either rule:

    - it holds `sys.executable` and, after it, "-m": the elements from the interpreter on;
    - it holds "-m" followed directly by a string that names a module of a shipped
      package: the whole sequence, whatever names the interpreter. This reads the prefix
      a stored command is checked against as well.

    What neither rule sees: a `-m` joined to its module ("-mpackage.module"), a combined
    flag such as `-Bm`, a "-m" that is no string constant, and a command line held in one
    string. Where no element before "-m" in its sequence is `sys.executable` itself (an
    interpreter bound to another name, wrapped in a call, or written in another
    literal), the module rule alone reads, so three more forms are missed there: a
    module name that is no string constant, a module in another literal than "-m", and
    a module outside the shipped packages. A launch of one of those forms needs a test
    of its own. Where the module rule alone reads, it takes every element before "-m",
    so a `-P` or `-I` that belongs to a program before the interpreter passes for the
    interpreter's."""
    found = []
    for line, elements in _sequences(source):
        words = [
            e.value if isinstance(e, ast.Constant) and isinstance(e.value, str) else None
            for e in elements
        ]
        launches: dict[int, list[str | None]] = {}  # by the position of "-m"
        at = next((i for i, e in enumerate(elements) if _is_interpreter(e)), None)
        if at is not None and "-m" in words[at:]:
            flag = words.index("-m", at)
            launches[flag] = words[at:flag]
        for flag, (word, module) in enumerate(itertools.pairwise(words)):
            if (
                word == "-m"
                and module is not None
                and module.partition(".")[0] in _SHIPPED_PACKAGES
            ):
                launches.setdefault(flag, words[:flag])
        found += [(line, flags) for _, flags in sorted(launches.items())]
    return found


def _module_launches() -> list[tuple[str, list[str | None]]]:
    """`file:line` and the elements before "-m" of each launch `_launches` reads under
    the shipped directories. Only a file that holds the string "-m" can hold one, so the
    others are not parsed."""
    found = []
    for directory in _SHIPPED_DIRS:
        for path in sorted((REPO_ROOT / directory).rglob("*.py")):
            rel = path.relative_to(REPO_ROOT)
            text = path.read_text(encoding="utf-8")
            if "tests" in rel.parts or not ('"-m"' in text or "'-m'" in text):
                continue
            found += [(f"{rel.as_posix()}:{line}", flags) for line, flags in _launches(text)]
    return found


def test_every_child_started_by_module_leaves_its_launch_directory_off_the_module_path() -> None:
    moved = [d for d in _SHIPPED_PACKAGES.values() if not (REPO_ROOT / d / "__init__.py").is_file()]
    assert not moved, f"no package at {moved}: name the shipped packages in _SHIPPED_PACKAGES"
    launches = _module_launches()
    assert launches, "the census read no child started by module"
    unsafe = [where for where, flags in launches if not {"-P", "-I"} & set(flags)]
    assert not unsafe, "put -P before -m in:\n" + "\n".join(unsafe)


@pytest.mark.parametrize(
    ("source", "read"),
    [
        ('argv = [sys.executable, "-P", "-m", "package.module", flag]', [(1, [None, "-P"])]),
        ('argv = (sys.executable, "-B", "-m", "package.module")', [(1, [None, "-B"])]),
        (
            'proc = create_subprocess_exec(sys.executable, "-I", "-m", "package.module", env=env)',
            [(1, [None, "-I"])],
        ),
        (
            'os.execl(sys.executable, sys.executable, "-m", "package.module")',
            [(1, [None, None])],
        ),
        ('argv = ["env", sys.executable, "-m", "package.module"]', [(1, [None])]),
        (
            'subprocess.run(\n    [sys.executable, "-m", "package.module"], check=True\n)',
            [(2, [None])],
        ),
        ('subprocess.run([sys.executable, "-I", str(script)])', []),
        ('spawn("git", "commit", "-m", sys.executable)', []),
        ('_LOGIN = ["-E", "-P", "-m", "server.cli._lite_windows"]', [(1, ["-E", "-P"])]),
        (
            'cmd = list2cmdline([binary, "-B", "-m", "loom_extractor.child", limits])',
            [(1, [None, "-B"])],
        ),
        ('argv = (python, "-m", "loom_source_worker.main")', [(1, [None])]),
        ('run(python, "-m", "server")', [(1, [None])]),
        ('argv = [sys.executable, "-P", "-m", "server.cli", "lite"]', [(1, [None, "-P"])]),
        ('argv = [python, "-m", "serverless.cli"]', []),
        ('command = [sys.executable, "-P", "-m"]', [(1, [None, "-P"])]),
        ('argv = [sys.executable, "-B", "-m", module, limits]', [(1, [None, "-B"])]),
        ('admitted = prefix == ["-m", "server.cli", "lite"]', [(1, [])]),
        ('argv = [str(sys.executable), "-m", "pip", "install", name]', []),
        (
            'argv = ["xargs", "-I", "{}", python, "-m", "server.cli"]',
            [(1, ["xargs", "-I", "{}", None])],
        ),
    ],
    ids=[
        "a list",
        "a tuple",
        "the arguments of a call",
        "the arguments after the program a call names",
        "an interpreter after another program",
        "a list a call takes, once",
        "a script",
        "another program",
        "flags and a shipped module, with no interpreter",
        "an interpreter of another name in a list",
        "an interpreter of another name in a tuple",
        "an interpreter of another name in the arguments of a call",
        "a launch both rules read, once",
        "a module no shipped package holds",
        "an interpreter whose module another literal adds",
        "an interpreter and a module that is a name",
        "a prefix a stored command is checked against, with no flag",
        "an interpreter wrapped in a call, with a module no shipped package holds",
        "the flags of a program before an interpreter of another name",
    ],
)
def test_the_census_reads_a_launch_by_its_interpreter_or_by_its_module(
    source: str, read: list[tuple[int, list[str | None]]]
) -> None:
    assert _launches(source) == read


def test_a_child_runs_no_module_of_the_directory_it_starts_in(tmp_path: Path) -> None:
    """A real child, started in a directory that holds a module of the name it is told
    to run. Started plainly the interpreter runs that file; `_child` does not find it."""
    marker = tmp_path / "imported"
    probe = "from pathlib import Path\nPath(__file__).with_name('imported').touch()\n"
    (tmp_path / "launch_directory_probe.py").write_text(probe)
    # PYTHONSAFEPATH would hide the probe from the plain run, and a PYTHONPATH entry
    # that names this directory would show it to the child.
    env = {k: v for k, v in os.environ.items() if k not in {"PYTHONSAFEPATH", "PYTHONPATH"}}
    plain = [sys.executable, "-m", "launch_directory_probe"]
    subprocess.run(plain, cwd=tmp_path, env=env, check=True, timeout=120)
    marker.unlink()  # the probe works: the launch directory is what `-P` leaves out
    pipe = subprocess.PIPE
    with lite._child(
        "launch_directory_probe", [], env, cwd=tmp_path, stdout=pipe, stderr=pipe
    ) as child:
        try:
            _, err = child.communicate(timeout=120)
        except subprocess.TimeoutExpired:
            child.kill()  # leaving the block waits for the child with no bound
            raise
    assert child.returncode != 0 and b"launch_directory_probe" in err
    assert not marker.exists()
