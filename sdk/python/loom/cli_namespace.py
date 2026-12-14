"""`loom namespace list`: the namespaces you reach, and whether each is in your sessions.

  loom namespace list
  loom namespace list --org acme
  loom namespace list --json

The command prints one line for each row `namespace.list_mine` answers: the namespace,
your role on it, its kind, and whether it is in your sessions (`in_sessions`). A
namespace is in your sessions once you took it up: a session's context pack then reads a
memory namespace's guide and pinned memories at session start, and the coding plugins'
file hook offers a collection's or personal namespace's documents that cover the file
being edited. A grant alone does not take a namespace up.

The last column is `yes`, `no`, or `-` where the server states nothing: nothing reads
the row's take-up (a repository, a tracker, or a collection or personal namespace whose
kind the server's knowledge search does not span), its grant is a request that is not
approved yet, the state could not be read, or the server serves no such field.

When a row reads `no`, the output ends with the call that takes the first such
namespace up. A namespace a client token inherits from the person who made it is taken
up by that person, not by the token, so such a row is named in no call.

`--json` prints the rows as the server answered them.
"""

from __future__ import annotations

import argparse
import asyncio
import json
from collections.abc import Mapping
from typing import Any

from loom.cli_curator import _line, _session_options
from loom.cli_declaration import agent_options

OP = "namespace.list_mine"
_HEADER = ("NAMESPACE", "ROLE", "KIND", "IN YOUR SESSIONS")
# What the last column prints for the served `in_sessions`; anything else is a dash.
_SAYS = {True: "yes", False: "no"}


def add_parser(sub: Any) -> None:
    p = sub.add_parser(
        "namespace",
        help="list the namespaces you reach and whether each is in your sessions",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    actions = p.add_subparsers(dest="action", required=True)
    listing = actions.add_parser(
        "list",
        help="one line for each namespace you reach, with whether it is in your sessions",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    listing.add_argument("--json", action="store_true", help="print the rows as served")
    _session_options(listing)


async def _mine(args: argparse.Namespace, base_url: str | None) -> tuple[str, list[Any]]:
    """The org asked about and the rows `namespace.list_mine` answers for it."""
    from loom.agent import Agent

    agent = Agent(
        args.org or "",
        "",
        "loom-cli",
        base_url=base_url,
        profile=args.profile,
        **agent_options(),
    )
    try:
        # The identity an op needs, from the token unless given, as `loom call` reads it.
        claims = agent.transport.token_claims()
        agent.org = args.org or (claims.org if claims else None) or "dev"
        agent.namespace = claims.namespaces[0] if claims and claims.namespaces else "local"
        answer = await agent.call(OP, {})
        rows = answer.get("rows")
        return agent.org, rows if isinstance(rows, list) else []
    finally:
        await agent.close()


def _in_sessions(row: Mapping[str, Any]) -> str:
    """`yes` or `no` for a served true or false; a dash for null and for no field."""
    state = row.get("in_sessions")
    return _SAYS[state] if isinstance(state, bool) else "-"


def render(org: str, rows: list[Any]) -> str:
    """The table, then how to take up the first namespace that reads `no` and whose
    take-up is the caller's own act, then who takes up an inherited one."""
    served = [r for r in rows if isinstance(r, Mapping)]
    if not served:
        return f"You reach no namespace in {_line(org)}."
    cells = [
        _HEADER,
        *(
            (
                _line(r.get("namespace")),
                _line(r.get("role") or "-"),
                _line(r.get("kind") or "-"),
                _in_sessions(r),
            )
            for r in served
        ),
    ]
    widths = [max(len(line[i]) for line in cells) for i in range(len(_HEADER))]
    lines = [
        "  ".join(cell.ljust(width) for cell, width in zip(line, widths, strict=True)).rstrip()
        for line in cells
    ]
    missing = [r for r in served if r.get("in_sessions") is False]
    own = next((r for r in missing if not r.get("inherited")), None)
    if own is not None:
        name = _line(own.get("namespace"))
        lines.append(f"Take one up: loom call namespace.mark_seen namespace={name}")
    if any(r.get("inherited") for r in missing):
        lines.append(
            "A namespace this token inherits is taken up by the person who made the token."
        )
    return "\n".join(lines)


def run(args: argparse.Namespace, base_url: str | None) -> int:
    """Run `loom namespace list`: prints the rows; a request that fails raises, as every
    command's does."""
    org, rows = asyncio.run(_mine(args, base_url))
    print(json.dumps(rows, indent=2, default=str) if args.json else render(org, rows))
    return 0
