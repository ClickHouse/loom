"""A code read in process is gated on publication: a module outside `server/code/` and
`server/transport/` that imports a `handle_code_*` handler, or calls a `CodeIndexReads`
method that returns the rows a build from a base copies, also references
`require_published` (`server.code.app.common`), or is in `_ALLOWED` with the reason it
need not. A new caller that reads a namespace's code rows cannot reopen the gap the
transport gate (`gates.refuse_unpublished`) leaves for reads that do not pass it."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[2]
_GATE = "require_published"
# `CodeIndexReads` methods whose rows a build from a base copies (the file manifest,
# the chunks, the test facets). The rest of the protocol reads state, the PR ledger or
# the issue items, which a copy does not carry.
_ROW_READS = frozenset({"chunks_for_paths", "paths_by_stem", "sources_of_tests"})
_HANDLER_PREFIX = "handle_code_"
# Where the transport gate or the code plane's own handlers already stand in front of
# the read: no module outside them is excused by its place.
_INSIDE = ("server/code/", "server/transport/")
# module (repo-relative) -> why it reads code rows without `require_published`.
_ALLOWED: dict[str, str] = {}


def reads_code_rows(source: str) -> bool:
    """Whether the module imports a `handle_code_*` handler or calls a row-reading
    `CodeIndexReads` method."""
    for node in ast.walk(ast.parse(source)):
        if (
            isinstance(node, ast.ImportFrom)
            and node.module
            and node.module.startswith("server.code.")
        ):
            if any(a.name.startswith(_HANDLER_PREFIX) for a in node.names):
                return True
        if isinstance(node, ast.Attribute) and node.attr.startswith(_HANDLER_PREFIX):
            return True  # `symbol.handle_code_symbol(...)` through the module
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            if node.func.attr in _ROW_READS:
                return True
    return False


def names_the_gate(source: str) -> bool:
    """Whether the module imports or calls `require_published`."""
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.ImportFrom) and any(a.name == _GATE for a in node.names):
            return True
        if isinstance(node, ast.Attribute) and node.attr == _GATE:
            return True
        if isinstance(node, ast.Name) and node.id == _GATE:
            return True
    return False


def unguarded(source: str) -> bool:
    return reads_code_rows(source) and not names_the_gate(source)


def _outside_modules() -> list[Path]:
    return [
        p
        for p in sorted((_ROOT / "server").rglob("*.py"))
        if not p.relative_to(_ROOT).as_posix().startswith(_INSIDE)
    ]


def test_every_in_process_code_read_outside_the_plane_checks_publication() -> None:
    offenders = [
        p.relative_to(_ROOT).as_posix()
        for p in _outside_modules()
        if p.relative_to(_ROOT).as_posix() not in _ALLOWED
        and unguarded(p.read_text(encoding="utf-8"))
    ]
    assert offenders == [], (
        "these read a namespace's code rows without `require_published` "
        "(`server.code.app.common`); call it before the read, or list the module in "
        f"_ALLOWED with the reason it need not: {offenders}"
    )


def test_an_allowed_module_exists_reads_code_rows_and_says_why() -> None:
    for rel, why in _ALLOWED.items():
        path = _ROOT / rel
        assert path.is_file(), f"{rel} is allowed but gone"
        assert why.strip(), f"{rel} is allowed with no reason"
        assert unguarded(path.read_text(encoding="utf-8")), f"{rel} is allowed but is guarded"


@pytest.mark.parametrize(
    "source",
    [
        "from server.code.app.symbol import handle_code_symbol\n",
        "def f():\n    from server.code.app.search.handler import handle_code_search\n",
        "async def f(repo):\n    return await repo.chunks_for_paths('o', 'n', 'm', [])\n",
        "async def f(repo):\n    return await repo.paths_by_stem('o', 'n', [])\n",
        "async def f(repo):\n    return await repo.sources_of_tests('o', 'n', [])\n",
    ],
)
def test_the_guard_fails_a_module_that_reads_without_the_helper(source: str) -> None:
    assert unguarded(source)
    guarded = "from server.code.app.common import require_published\n" + source
    assert not unguarded(guarded)
    assert not unguarded(source + "\nawait common.require_published('o', ['n'])\n")


@pytest.mark.parametrize(
    "source",
    [
        "from server.code.app.reads import code_index\n",
        "async def f(repo):\n    return await repo.prs_by_number('o', 'n', [1])\n",
        "async def f(repo):\n    return await repo.get_state('o', 'n', 'k')\n",
        "def handle_code_symbol():\n    pass\n",
    ],
)
def test_the_guard_leaves_a_module_that_reads_no_copied_row(source: str) -> None:
    assert not unguarded(source)
