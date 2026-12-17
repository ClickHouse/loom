"""`loom lookup`: where a name is defined, what calls it and what a file declares, read
from the code index and printed one `path:line` a line.

  loom lookup def parse_args --namespace code-api
  loom lookup callers Parser.parse_args --namespace code-api
  loom lookup outline src/cli/parser.py --namespace code-api

`def NAME` asks `code.symbol` for the definitions of NAME, at most 10 and without their
source, and prints each as `path:line  name(parameters)`. `callers NAME` asks
`code.callers` for the calls one hop away and prints each call site as
`path:line  caller`, followed by `-> definition` where the call binds to another
definition than the one named (the base declaration an override stands for, a member of
a class) and where the walk started from more than one definition. NAME is a bare or
qualified name, or the `path:line` of a line inside the definition. `outline PATH` asks
`code.outline` for the declarations of a file that the operation lists by default
(functions, methods, classes and structs among them), by its path in the repository, and
prints each as `path:line  kind  name(parameters)`.

`--namespace` names the repository's code namespace; without it the server reads its
default one, and refuses the request when it has none. `--json` prints the server's
answer in place of the lines. Without it, what the server did not apply or could not read
is printed on standard error, after the lines, and so is what `code.callers` says of
its walk.

Exit 0 for an answer. Exit 3 for an ambiguous name. `def` prints each definition and
exits 3 when the server marks them ambiguous: they differ in name or parameters.
`callers` exits 3 when definitions of more than one qualified name hold the name: it
prints the call sites of all of them, each followed by the definition it calls, or, for
a name too many hold to walk, only the qualified names to choose from on standard error.
A `path:line` is never ambiguous: for a line inside a nested function the walk starts
from that function and the one around it, and each line names the one it calls. Exit 4
when the index holds nothing to print, whatever the name: no definition of it, no
recorded caller, or none of those declarations in the file. For a name no definition
holds, `callers` prints the server's refusal on standard error, with `--json` too.
Recorded callers are a floor: a call bound at run time is in no index. Exit 1 when the
server refuses the request, an unknown branch included, and 2 for a usage error and for
no stored session and no `--org`.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import sys
from collections.abc import Callable, Mapping
from typing import Any

from loom import cli_output
from loom.cli_curator import _line, _session_options
from loom.cli_repo_groups import _agent, _mappings
from loom.errors import NotFound

AMBIGUOUS, NOTHING = 3, 4
# A `path:line` target, as the server reads one: the path ends in a file extension.
_AT_LINE = re.compile(r"[\w./+@()\[\]-]+\.[A-Za-z0-9]+:\d+")
# `def` prints places: the source, the examples, the history, the linked memories and
# the lead block are not asked for.
_PLACES_ONLY = {
    "include_body": False,
    "include_history": False,
    "include_examples": False,
    "include_lessons": False,
    "lead": False,
}
# `callers` prints the calls of the definition named: no other edge kind, and no walk
# widened to the overrides of a base declaration.
_CALLS_ONLY = {"edge_kinds": ["calls"], "include_ambiguous": False, "include_lessons": False}


def add_parser(sub: Any) -> None:
    p = sub.add_parser(
        "lookup",
        help="print where a name is defined, what calls it, or what a file declares",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    kinds = p.add_subparsers(dest="lookup", required=True)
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


def _named(name: object, signature: object) -> str:
    """`name(parameters)`; a signature that is not parameter text (a SQL object's
    `table db.events`) follows the name after a space."""
    text = " ".join(str(signature or "").split())
    return f"{name or '-'}{'' if text[:1] in ('', '(', '[', '<') else ' '}{text}"


def _definitions(answer: Mapping[str, Any], _target: str) -> tuple[list[str], list[str], int]:
    lines = [
        f"{d.get('path')}:{d.get('start_line') or 1}  {_named(d.get('symbol'), d.get('signature'))}"
        for d in _mappings(answer.get("definitions"))
    ]
    if not lines:
        return [], ["no definition of that name in the index"], NOTHING
    return lines, [], AMBIGUOUS if answer.get("ambiguous") else 0


def _callers(answer: Mapping[str, Any], target: str) -> tuple[list[str], list[str], int]:
    if answer.get("ambiguous"):
        names = [str(c) for c in answer.get("candidates") or []]
        head = "ambiguous: name one of (at most 20 are listed)"
        return [], [head, *(f"  {n}" for n in names)], AMBIGUOUS
    seeds = list(dict.fromkeys(str(s) for s in answer.get("seed_symbols") or []))
    # A name bound through a registration seeds the methods of the one class behind it,
    # and a `path:line` seeds the innermost definition and the one around it.
    one = answer.get("resolved_by") == "registration" or _AT_LINE.fullmatch(target)
    several = len(seeds) > 1 and not one
    lines = [
        f"{e.get('path')}:{e.get('line')}  {e.get('from_symbol') or '-'}"
        + (f"  -> {e.get('to_symbol') or '-'}" if seeds != [e.get("to_symbol")] else "")
        for e in _mappings(answer.get("edges"))
    ]
    notes = [str(answer["note"])] if answer.get("note") else []
    if answer.get("truncated"):
        notes.append("the list was cut short: more callers are recorded")
    if several:
        notes += ["ambiguous: the callers of", *(f"  {s}" for s in seeds)]
    if not lines:
        return [], [*notes, "no caller recorded in the index"], NOTHING
    return lines, notes, AMBIGUOUS if several else 0


def _outline(answer: Mapping[str, Any], _target: str) -> tuple[list[str], list[str], int]:
    lines = [
        f"{answer.get('path')}:{e.get('start_line') or 1}  {e.get('kind') or '-'}  "
        f"{_named(e.get('qualified_name'), e.get('signature'))}"
        for e in _mappings(answer.get("entries"))
    ]
    if lines:
        return lines, [], 0
    why = f": {answer['verdict']}" if answer.get("verdict") else ""
    return [], [f"none of those declarations of that file in the index{why}"], NOTHING


_Render = Callable[[Mapping[str, Any], str], tuple[list[str], list[str], int]]
# For each lookup: its op, the request it sends for a target, and how its answer prints.
_LOOKUPS: dict[str, tuple[str, Callable[[str], dict[str, Any]], _Render]] = {
    "def": ("code.symbol", lambda t: {"name": t, **_PLACES_ONLY}, _definitions),
    "callers": ("code.callers", lambda t: {"name": t, **_CALLS_ONLY}, _callers),
    "outline": ("code.outline", lambda t: {"path": t, "include_lessons": False}, _outline),
}


async def _run(args: argparse.Namespace, base_url: str | None) -> int:
    op, request, render = _LOOKUPS[args.lookup]
    async with _agent(args, base_url) as agent:
        if not args.org and not agent.transport.has_credential:
            login = cli_output.printed_command(["loom", "login"], cli_output.login_words(args))
            print(f"loom lookup: not signed in; run `{login}`, or pass --org", file=sys.stderr)
            return 2
        try:
            answer = await agent.call(op, {"namespace": args.namespace, **request(args.target)})
        except NotFound as e:
            # code.callers refuses a name no definition holds, where code.symbol answers
            # an empty list: both are nothing to print. Any other 404 (an unknown branch,
            # an address that serves no op) is a refusal.
            if args.lookup != "callers" or e.detail.get("code") != "RESOURCE_NOT_FOUND":
                raise
            cli_output.report("lookup", e)
            return NOTHING
    lines, notes, code = render(answer, args.target)
    if args.json:
        print(json.dumps(answer, indent=2, default=str))
        return code
    for text in lines:
        print(_line(text))
    cli_output.print_note_lines(_line(n) for n in notes)
    cli_output.print_notes(answer)
    return code


def run(args: argparse.Namespace, base_url: str | None) -> int:
    """Run `loom lookup`; any other refusal of the server raises and exits 1."""
    return asyncio.run(_run(args, base_url))
