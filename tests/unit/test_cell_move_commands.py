"""Every `loom cell move` command the org move prints, in the server's source and on the
docs pages, parses with the move's own parser (`cell_move.add_move_parser`, which
`loom cell` registers).

The rule has three parts. A backticked `loom cell move` span that carries an option is a
whole command, which the parser takes. A value its printer holds is printed, quoted for a
POSIX shell; a value it cannot hold is a `<placeholder>` word, such as `<file>` for the
source cell's env file. A span without an option names a subcommand."""

from __future__ import annotations

import argparse
import ast
import contextlib
import io
import re
import shlex
from collections.abc import Callable
from pathlib import Path

import pytest

import server
from server.cli import cell_move
from server.cli import cell_move_remove as remove
from server.cli import cell_restore_moves as restore_moves
from server.router import moves
from server.settings import settings
from tests.unit.cli_commands import command_words, page_text

ROOT = Path(server.__file__).parent.parent
_SPAN = re.compile(r"`([^`]+)`")
# A code block, one in a list item included.
_FENCE = re.compile(r"^[ \t]*(```|~~~).*?^[ \t]*\1", re.MULTILINE | re.DOTALL)
_MOVE = ["loom", "cell", "move"]
_WORD_CELL, _WORD_MOVE = re.compile(r"\bcell\b"), re.compile(r"\bmove\b")


def _parser() -> tuple[argparse.ArgumentParser, set[str]]:
    """`loom cell`'s parser with the move's commands alone, and their names."""
    parser = argparse.ArgumentParser(prog="loom cell")
    sub = parser.add_subparsers(dest="cmd", required=True)
    cell_move.add_move_parser(sub)
    move = sub.choices["move"]
    group = next(a for a in move._actions if isinstance(a, argparse._SubParsersAction))
    return parser, set(group.choices)


def _parsed(words: list[str]) -> argparse.Namespace:
    """The arguments the move's parser takes from `loom cell move ...`; a line it refuses
    exits."""
    parser, _ = _parser()
    with contextlib.redirect_stderr(io.StringIO()):
        return parser.parse_args(words[2:])


def _fault(words: list[str]) -> str:
    """Why `words`, a `loom cell move` command, is not one the move takes ('' when it is)."""
    rest = words[len(_MOVE) :]
    if not any(word.startswith("-") for word in rest):
        _, names = _parser()
        return "" if rest == [] or (len(rest) == 1 and rest[0] in names) else "no subcommand"
    try:
        _parsed(words)
    except SystemExit:
        return "refused by the parser"
    return ""


def _commands(text: str) -> list[str]:
    """The backticked spans of `text` that start `loom cell move`, each on one line."""
    spans = (" ".join(span.split()) for span in _SPAN.findall(text))
    return [span for span in spans if span.split()[:3] == _MOVE]


def _faults(where: str, commands: list[str]) -> list[str]:
    faults = []
    for command in commands:
        if reason := _fault(command_words(command)):
            faults.append(f"{where}: {command} ({reason})")
    return faults


def _stopped_at_removal(monkeypatch: pytest.MonkeyPatch) -> str:
    monkeypatch.setattr(settings, "cell", "c2")
    return remove._stopped("acme")


def _stopped_at_restore(_monkeypatch: pytest.MonkeyPatch) -> str:
    found = {"org": "acme", "move_id": "m" * 32, "state": "open", "to_cell": "c2"}
    return restore_moves.recover_hint(found)


def _stopped_at_router(_monkeypatch: pytest.MonkeyPatch) -> str:
    return moves._stopped_reason(moves.Move("m" * 32, "acme", "c1", "c2", "aborted", "o" * 32))


@pytest.mark.parametrize(
    "printed",
    [_stopped_at_removal, _stopped_at_restore, _stopped_at_router],
    ids=["remove", "restore", "router"],
)
def test_each_recover_command_the_move_prints_parses(
    monkeypatch: pytest.MonkeyPatch, printed: Callable[[pytest.MonkeyPatch], str]
) -> None:
    """Fails when a line that sends the person to `recover` leaves out an option the
    command requires: run as printed, the parser refuses it."""
    (command,) = _commands(printed(monkeypatch))
    args = _parsed(shlex.split(command))
    assert (args.move_cmd, args.org, args.to, args.source_env) == (
        "recover",
        "acme",
        "c2",
        "<file>",
    )


def test_a_recover_command_runs_as_printed_for_any_org_name() -> None:
    """Fails when an org name a shell would split or unquote is printed as it is: the
    command, run as printed, names another org."""
    words = shlex.split(moves.recover_command("it's a b", "c2"))
    assert words[words.index("--org") + 1] == "it's a b"
    plain = moves.recover_command("acme", "c2")
    assert plain == "loom cell move recover --org acme --to c2 --source-env <file>"


def _text(node: ast.JoinedStr) -> str:
    """An f-string's text, each replacement field written as the word `x`."""
    return "".join(part.value if isinstance(part, ast.Constant) else "x" for part in node.values)


def _strings(tree: ast.Module) -> list[tuple[int, str]]:
    """Each string constant and f-string of `tree` with its line, less the docstrings: the
    first statement of a module, class or function. An f-string's parts are read only as
    its text."""
    skipped: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Module | ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef):
            first = node.body[0] if node.body else None
            if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant):
                skipped.add(id(first.value))
        if isinstance(node, ast.JoinedStr):
            skipped.update(id(part) for part in ast.walk(node) if part is not node)
    found = []
    for node in ast.walk(tree):
        if id(node) in skipped:
            continue
        if isinstance(node, ast.JoinedStr):
            found.append((node.lineno, _text(node)))
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            found.append((node.lineno, node.value))
    return found


def test_every_cell_move_command_in_the_server_source_parses() -> None:
    """Fails when a message of the server names a `loom cell move` command with an option
    that the move's parser refuses, or a span without one that names no subcommand: the
    person who runs the line as printed is refused.

    Only a module that holds the words `cell` and `move` is parsed: a string split over
    lines splits between words, never inside one."""
    faults = []
    for path in sorted((ROOT / "server").rglob("*.py")):
        source = path.read_text(encoding="utf-8")
        if not (_WORD_CELL.search(source) and _WORD_MOVE.search(source)):
            continue
        for line, text in _strings(ast.parse(source)):
            where = f"{path.relative_to(ROOT)}:{line}"
            faults.extend(_faults(where, _commands(text)))
    assert faults == []


def test_every_cell_move_command_on_a_docs_page_parses() -> None:
    """Fails when a page names a `loom cell move` command, in a code span or a code
    block's line, that the move's parser refuses."""
    faults = []
    for page in sorted((ROOT / "docs").rglob("*.md")):
        text = page_text(page)
        where = str(page.relative_to(ROOT))
        faults.extend(_faults(where, _commands(_FENCE.sub("", text))))
        for block in _FENCE.finditer(text):
            lines = (line.strip().removeprefix("$ ") for line in block.group(0).splitlines())
            faults.extend(_faults(where, [ln for ln in lines if ln.split()[:3] == _MOVE]))
    assert faults == []
