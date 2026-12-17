"""`loom lookup`: where a name is defined, what calls it and what a file declares, read
from the code index and printed one place a line.

  loom lookup def parse_args --namespace code-api
  loom lookup callers Parser.parse_args --namespace code-api
  loom lookup outline src/cli/parser.py --namespace code-api

`def NAME` asks `code.symbol` for the definitions of NAME, without their source, and
prints each as `path:line  kind  name`. `callers NAME` asks `code.callers` for one hop and
prints each call site as `path:line  caller`. NAME is a bare or qualified name, or the
`path:line` of a line inside the definition. `outline PATH` asks `code.outline` for the
declarations of a file, by its path in the repository, and prints each as
`line-end  kind  signature`.

`--namespace` names the repository's code namespace; without it the server reads its
default one. `--json` prints the server's answer in place of the lines. Without it, what
the walk says of itself (`note`, a list cut short) and what the server did not apply or
could not read are printed on standard error, after the lines.

Exit 0 for an answer. Exit 3 for a name that several unrelated definitions hold: `def`
prints them, `callers` prints the qualified names to choose from on standard error.
Exit 4 when the index holds nothing to print: no definition of the name, no recorded
caller, or no declaration of the file. Recorded callers are a floor: a call bound at run
time is in no index. Exit 1 when the server refuses the request and 2 for a usage error.
"""

from __future__ import annotations

import argparse
import asyncio
import json
from collections.abc import Callable, Mapping
from typing import Any

from loom.cli_curator import _line, _session_options
from loom.cli_output import print_note_lines, print_notes
from loom.cli_repo_groups import _agent, _mappings

AMBIGUOUS, NOTHING = 3, 4
# `def` wants places: every block of code.symbol that costs a read is off.
_PLACES_ONLY = {
    "include_body": False,
    "include_history": False,
    "include_examples": False,
    "include_lessons": False,
    "lead": False,
}


def add_parser(sub: Any) -> None:
    p = sub.add_parser(
        "lookup",
        help="print where a name is defined, what calls it, or what a file declares",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    kinds = p.add_subparsers(dest="lookup", required=True, metavar="{def,callers,outline}")
    for name, target, text in (
        ("def", "NAME", "print where NAME is defined"),
        ("callers", "NAME", "print the call sites of NAME"),
        ("outline", "PATH", "print the declarations of the file at PATH"),
    ):
        k = kinds.add_parser(name, help=text, description=text)
        k.add_argument("target", metavar=target)
        k.add_argument(
            "--namespace", default="", metavar="NS", help="the repository's code namespace"
        )
        k.add_argument("--json", action="store_true", help="print the server's answer")
        _session_options(k)


def _definitions(answer: Mapping[str, Any]) -> tuple[list[str], list[str], int]:
    lines = [
        f"{d.get('path')}:{d.get('start_line') or 1}  {d.get('kind') or '-'}  "
        f"{d.get('symbol') or d.get('signature') or '-'}"
        for d in _mappings(answer.get("definitions"))
    ]
    if not lines:
        return [], ["no definition of that name in the index"], NOTHING
    return lines, [], AMBIGUOUS if answer.get("ambiguous") else 0


def _callers(answer: Mapping[str, Any]) -> tuple[list[str], list[str], int]:
    notes = [str(answer["note"])] if answer.get("note") else []
    if answer.get("ambiguous"):
        names = [str(c) for c in answer.get("candidates") or []]
        return [], [*notes, "ambiguous: name one of", *(f"  {n}" for n in names)], AMBIGUOUS
    lines = [
        f"{e.get('path')}:{e.get('line')}  {e.get('from_symbol') or '-'}"
        for e in _mappings(answer.get("edges"))
    ]
    if answer.get("truncated"):
        notes.append("the list was cut short: more callers are recorded")
    if lines:
        return lines, notes, 0
    found = "no caller recorded" if answer.get("seed_symbols") else "no definition of that name"
    return [], [*notes, f"{found} in the index"], NOTHING


def _outline(answer: Mapping[str, Any]) -> tuple[list[str], list[str], int]:
    lines = [
        f"{e.get('start_line')}-{e.get('end_line')}  {e.get('kind') or '-'}  "
        f"{e.get('signature') or e.get('qualified_name') or '-'}"
        for e in _mappings(answer.get("entries"))
    ]
    notes = [f"{answer['elided']} more not listed"] if answer.get("elided") else []
    if lines:
        return lines, notes, 0
    return [], [f"no declaration in the index: {answer.get('verdict') or 'not indexed'}"], NOTHING


# For each lookup: its op, the request it sends for a target, and how its answer prints.
_Render = Callable[[Mapping[str, Any]], tuple[list[str], list[str], int]]
_LOOKUPS: dict[str, tuple[str, Callable[[str], dict[str, Any]], _Render]] = {
    "def": ("code.symbol", lambda t: {"name": t, **_PLACES_ONLY}, _definitions),
    "callers": ("code.callers", lambda t: {"name": t, "include_lessons": False}, _callers),
    "outline": ("code.outline", lambda t: {"path": t, "include_lessons": False}, _outline),
}


async def _run(args: argparse.Namespace, base_url: str | None) -> int:
    op, request, render = _LOOKUPS[args.lookup]
    async with _agent(args, base_url) as agent:
        answer = await agent.call(op, {"namespace": args.namespace, **request(args.target)})
    lines, notes, code = render(answer)
    if args.json:
        print(json.dumps(answer, indent=2, default=str))
        return code
    for text in lines:
        print(_line(text))
    print_note_lines(_line(n) for n in notes)
    print_notes(answer)
    return code


def run(args: argparse.Namespace, base_url: str | None) -> int:
    """Run `loom lookup`; a request the server refuses raises and exits 1."""
    return asyncio.run(_run(args, base_url))
