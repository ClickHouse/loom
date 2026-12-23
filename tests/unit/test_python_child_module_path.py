"""A census of the Python children the shipped packages start by module name: each
leaves the directory it starts in off its module path.

`python -m <module>` puts the directory it starts in first on the module path, so a
file there is imported in place of an installed module of the same name. `-P` or `-I`
before `-m` leaves that directory off. The census reads source and starts no process;
`test_lite_ephemeral_process.py` runs a real child in such a directory."""

from __future__ import annotations

import ast
from collections.abc import Iterator

import pytest

from server.core.paths import REPO_ROOT

# The packages a release ships.
_PACKAGES = ("server", "lite", "extractor", "source_worker")


def _is_interpreter(node: ast.expr) -> bool:
    return ast.unparse(node) == "sys.executable"


def _commands(source: str) -> Iterator[tuple[int, list[ast.expr]]]:
    """The line and the elements of each command in `source` that names its interpreter
    as `sys.executable`: a list or tuple literal that starts with it, and the positional
    arguments of a call from it on."""
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.List | ast.Tuple):
            if node.elts and _is_interpreter(node.elts[0]):
                yield node.lineno, node.elts
        elif isinstance(node, ast.Call):
            at = next((i for i, arg in enumerate(node.args) if _is_interpreter(arg)), None)
            if at is not None:
                yield node.lineno, node.args[at:]


def _launches(source: str) -> list[tuple[int, list[str | None]]]:
    """The line and the elements before "-m" (None for one that is no string) of each
    command in `source` that holds "-m": a child started by module.

    What this cannot see: an interpreter bound to another name (`python = sys.executable`),
    a command put together from parts (a concatenation, a list unpacked into another), a
    command line held in one string, and a combined flag such as `-Bm`. A launch of one
    of those forms needs a test of its own."""
    found = []
    for line, command in _commands(source):
        words = [
            e.value if isinstance(e, ast.Constant) and isinstance(e.value, str) else None
            for e in command
        ]
        if "-m" in words:
            found.append((line, words[: words.index("-m")]))
    return found


def _module_launches() -> list[tuple[str, list[str | None]]]:
    """`file:line` and the elements before "-m" of each launch `_launches` reads in the
    shipped packages. Only a file that names `sys.executable` can hold one, so the
    others are not parsed."""
    found = []
    for package in _PACKAGES:
        for path in sorted((REPO_ROOT / package).rglob("*.py")):
            rel = path.relative_to(REPO_ROOT)
            text = path.read_text(encoding="utf-8")
            if "tests" in rel.parts or "sys.executable" not in text:
                continue
            found += [(f"{rel.as_posix()}:{line}", flags) for line, flags in _launches(text)]
    return found


def test_every_child_started_by_module_leaves_its_launch_directory_off_the_module_path() -> None:
    launches = _module_launches()
    assert launches, "the census read no command that starts with `sys.executable` and holds '-m'"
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
        (
            'subprocess.run(\n    [sys.executable, "-m", "package.module"], check=True\n)',
            [(2, [None])],
        ),
        ('subprocess.run([sys.executable, "-I", str(script)])', []),
        ('spawn("git", "commit", "-m", sys.executable)', []),
    ],
    ids=[
        "a list",
        "a tuple",
        "the arguments of a call",
        "the arguments after the program a call names",
        "a list a call takes, once",
        "a script",
        "another program",
    ],
)
def test_the_census_reads_lists_tuples_and_call_arguments(
    source: str, read: list[tuple[int, list[str | None]]]
) -> None:
    assert _launches(source) == read
