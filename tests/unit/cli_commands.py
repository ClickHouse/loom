"""A command line a `loom` command printed, read back as a shell and the SDK's parser
read it: the words a run of the printed line would be given, and the lines of a page's
code blocks that the SDK's parser refuses."""

from __future__ import annotations

import argparse
import re
import shlex
from pathlib import Path

from loom import cli

from server.cli.login import runs_sdk_command
from tests.unit.markdown_links import FENCE

# The shell words that end a command.
_END = {"|", ">", ">>", "<", ";", "&&", "\\"}
# The end of a line that goes on with the next, and the next line's indent.
CONTINUED = re.compile(r"\\\n[ \t]*")


def parsed(line: str) -> argparse.Namespace:
    """The arguments a run of `line` parses: the line split as a POSIX shell splits it,
    less its program words (`loom`, `python -m loom`). A line the parser refuses exits."""
    words = shlex.split(line)
    return cli.parse(cli.build_parser(), words[words.index("loom") + 1 :])


def session_of(line: str) -> tuple[str | None, str | None, str | None]:
    """The `--org`, `--server` and `--profile` the printed command carries."""
    args = parsed(line)
    return args.org, args.server, args.profile


def page_text(page: Path) -> str:
    """The page, each command that continues on the next line joined into one line."""
    return CONTINUED.sub("", page.read_text(encoding="utf-8"))


def command_words(command: str) -> list[str]:
    """The words of a command after `loom`, up to a comment, a pipe or a redirect."""
    try:
        words = shlex.split(command, comments=True)
    except ValueError:
        words = command.split()
    end = next((n for n, word in enumerate(words) if word in _END), len(words))
    return words[:end]


def console_faults(page: Path) -> list[str]:
    """The lines of a code block that run an SDK command other than `loom call` and
    that its parser refuses."""
    faults: list[str] = []
    for block in FENCE.finditer(page_text(page)):
        for line in block.group(0).splitlines():
            if not line.startswith(("loom ", "$ loom ")):
                continue
            words = command_words(line.split("loom ", 1)[1])
            if not runs_sdk_command(words) or words[0] == "call":
                continue
            try:
                parsed(shlex.join(["loom", *words]))
            except SystemExit as stop:
                # `--help` exits 0 after it prints: the parser took the line.
                if stop.code:
                    faults.append(f"{line}: refused by the parser")
    return faults
