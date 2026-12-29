"""Every `loom cell move` command the org move prints, in the server's source and on the
docs pages, parses with the move's own parser (`cell_move.add_move_parser`, which
`loom cell` registers).

The rule has three parts. A backticked `loom cell move` span that carries an option is a
whole command, which the parser takes. A value its printer holds is printed, quoted for a
POSIX shell and each character that does not print written as its escape; a value it
cannot hold is a `<placeholder>` word, such as `<file>` for the source cell's env file. A
span without an option names a subcommand."""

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
from server.cli import _client, cell_move
from server.cli import cell_move_remove as remove
from server.cli import cell_restore_moves as restore_moves
from server.router import moves
from server.settings import settings
from tests.unit.cli_commands import CONTINUED, command_words
from tests.unit.sql_strings import literals

ROOT = Path(server.__file__).parent.parent
_SPAN = re.compile(r"`([^`]+)`")
# A code block, one in a list item included.
_FENCE = re.compile(r"^[ \t]*(```|~~~).*?^[ \t]*\1", re.MULTILINE | re.DOTALL)
_MOVE = ["loom", "cell", "move"]
_WORD_CELL, _WORD_MOVE = re.compile(r"\bcell\b"), re.compile(r"\bmove\b")

# `loom cell`'s parser with the move's commands alone, and the names of those commands.
_PARSER = argparse.ArgumentParser(prog="loom cell")
_CELL = _PARSER.add_subparsers(dest="cmd", required=True)
cell_move.add_move_parser(_CELL)
_SUBCOMMANDS = set(
    next(
        a for a in _CELL.choices["move"]._actions if isinstance(a, argparse._SubParsersAction)
    ).choices
)


def _parsed(words: list[str]) -> argparse.Namespace:
    """The arguments the move's parser takes from `loom cell move ...`; a line it refuses
    exits."""
    with contextlib.redirect_stderr(io.StringIO()):
        return _PARSER.parse_args(words[2:])


def _fault(words: list[str]) -> str:
    """Why `words`, a `loom cell move` command, is not one the move takes ('' when it is)."""
    rest = words[len(_MOVE) :]
    if not any(word.startswith("-") for word in rest):
        return "" if rest == [] or (len(rest) == 1 and rest[0] in _SUBCOMMANDS) else "no subcommand"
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


_STOPPED = moves.Move("m" * 32, "acme", "c1", "c2", "aborted", "o" * 32)
# Each line that sends the person to `recover` for a stopped move of `acme` into c2.
_PRINTERS: dict[str, Callable[[], str]] = {
    "remove": lambda: remove._stopped("acme"),
    "restore": lambda: restore_moves.recover_hint({"org": "acme", "to_cell": "c2"}),
    "router": lambda: moves._stopped_reason(_STOPPED),
}


@pytest.mark.parametrize("printer", list(_PRINTERS))
def test_each_recover_command_the_move_prints_parses(
    monkeypatch: pytest.MonkeyPatch, printer: str
) -> None:
    """Fails when a line that sends the person to `recover` leaves out an option the
    command requires: the parser refuses it."""
    # Removal runs with the target's configuration.
    monkeypatch.setattr(settings, "cell", "c2")
    (command,) = _commands(_PRINTERS[printer]())
    args = _parsed(shlex.split(command))
    assert (args.move_cmd, args.org, args.to, args.source_env) == (
        "recover",
        "acme",
        "c2",
        "<file>",
    )


def test_a_recover_command_gives_back_an_org_name_a_shell_would_split_as_one_word() -> None:
    """Fails when an org name a shell would split or unquote is printed as it is: the
    printed line parses with another org."""
    words = shlex.split(moves.recover_command("it's a b", "c2"))
    assert words[words.index("--org") + 1] == "it's a b"
    plain = moves.recover_command("acme", "c2")
    assert plain == "loom cell move recover --org acme --to c2 --source-env <file>"


@pytest.mark.parametrize("org", ["a\x1b[2Jb", "a\nb"], ids=["escape", "line feed"])
def test_a_recover_command_writes_what_does_not_print_as_its_escape(org: str) -> None:
    """Fails when a character of a stored org name that does not print reaches the line
    as it is, which breaks the line or drives the terminal, or is written other than the
    CLI's printer writes it."""
    printed = moves.recover_command(org, "c2")
    assert printed.isprintable()
    assert f" --org{_client.session_tail([org])} --to c2 " in printed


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
        for literal in literals(ast.parse(source)):
            where = f"{path.relative_to(ROOT)}:{literal.line}"
            faults.extend(_faults(where, _commands(literal.text)))
    assert faults == []


def _line(text: str, at: int) -> int:
    return text.count("\n", 0, at) + 1


def test_every_cell_move_command_on_a_docs_page_parses() -> None:
    """Fails when a page names a `loom cell move` command, in a code span or a code
    block's line, that the move's parser refuses."""
    faults = []
    for page in sorted((ROOT / "docs").rglob("*.md")):
        text = page.read_text(encoding="utf-8")
        name = page.relative_to(ROOT)
        # Each code block left as its line breaks, so every span keeps its line.
        prose = _FENCE.sub(lambda block: "\n" * block.group(0).count("\n"), text)
        for span in _SPAN.finditer(prose):
            # Counting lines is slow on a long page, so only a command's span counts them.
            if commands := _commands(span.group(0)):
                faults.extend(_faults(f"{name}:{_line(prose, span.start())}", commands))
        for block in _FENCE.finditer(text):
            lines = block.group(0).splitlines()
            for n, line in enumerate(lines):
                if line.strip().removeprefix("$ ").split()[:3] != _MOVE:
                    continue
                command = CONTINUED.sub("", "\n".join(lines[n:])).split("\n", 1)[0]
                where = f"{name}:{_line(text, block.start()) + n}"
                faults.extend(_faults(where, [command.strip().removeprefix("$ ")]))
    assert faults == []
