"""`loom worklist`: what waits for a person's decision in a namespace, by kind.

  loom worklist --namespace team
  loom worklist --namespace team --kind conflict --limit 20
  loom worklist --namespace team --json

Without `--kind` the command prints each kind `namespace.worklist` read for you, in the
server's fixed order: its name, how many things of it wait (`at least N` when the read
stopped at a scan cap), the role and the operation that settle it, and under it why its
rows wait. Nothing is listed.

A kind that was not read is printed under `not listed` with its cause and never with a
number: `not shown to your role` names the role that lists it, and `could not be read`
names the error code. Nothing there says whether anything of the kind waits.

`--kind K` also lists that kind: at most `--limit` rows (default: the operation's),
with how many of the kind's total they are. A memory row prints its key, its writer, how
often its key was served to agents in the window and how long ago it was written; it
never prints a value. A row of `evidence_changed` prints after its key whether the
document it cites changed (`source_changed`) or is gone (`source_gone`). Anything else
that waits prints its label, its state, what it names and for how long it has waited.

`--json` prints the operation's answer.

Exit 0 when the worklist was printed, also when nothing waits. Exit 1 when the server
does not know the kind `--kind` names, and when the server refuses the call.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from collections.abc import Mapping
from typing import Any

from loom.cli_curator import _line, _session, _session_options
from loom.cli_proposals import _age

OP = "namespace.worklist"


def add_parser(sub: Any) -> None:
    p = sub.add_parser(
        "worklist",
        help="what waits for a person's decision in a namespace, by kind",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument("--namespace", required=True, help="the namespace to read")
    p.add_argument("--kind", metavar="K", help="also list this kind's rows")
    p.add_argument(
        "--limit", type=int, metavar="N", help="list at most N rows (default: the operation's)"
    )
    p.add_argument("--json", action="store_true", help="print the operation's answer")
    _session_options(p)


def _mappings(value: object) -> list[Mapping[str, Any]]:
    return [v for v in value if isinstance(v, Mapping)] if isinstance(value, list) else []


def _kind_lines(kind: Mapping[str, Any]) -> list[str]:
    """One kind: its name, its total, who settles it with which operation, then why."""
    total = _line(kind.get("total", 0))
    return [
        f"{_line(kind.get('kind'))}: {'at least ' if kind.get('capped') else ''}{total} waiting,"
        f" settled by {_line(kind.get('settle_role') or '-')}"
        f" ({_line(kind.get('settle_op') or '-')})",
        f"  {_line(kind.get('reason') or '-')}",
    ]


def _not_listed_line(kind: Mapping[str, Any]) -> str:
    """A kind that was not read, with its cause and no number."""
    name = _line(kind.get("kind"))
    if kind.get("cause") == "role":
        return f"  {name}: not shown to your role (listed for {_line(kind.get('listing_role'))})"
    return f"  {name}: could not be read ({_line(kind.get('code') or kind.get('cause'))})"


def _item_line(item: Mapping[str, Any], served_recorded: bool) -> str:
    """One memory row: its key, the state its kind gives it, its writer, its key's
    served reads and its age."""
    writer = _line(item.get("agent") or "-")
    for name, label in (("user_id", "user"), ("session_id", "session")):
        if item.get(name) not in (None, "", "-"):
            writer += f", {label} {_line(item[name])}"
    cells = [_line(item.get("memory_key"))]
    # Only a row of changed evidence carries one: what happened to the document it cites.
    if item.get("state"):
        cells.append(_line(item["state"]))
    cells.append(f"by {writer}")
    # With no served read recorded in the window, a count of 0 is not the row's own.
    if served_recorded:
        cells.append(
            f"served {_line(item.get('served_count', 0))} times to"
            f" {_line(item.get('served_agents', 0))} agents"
        )
    cells.append(f"written {_age(item.get('updated_at'))} ago")
    return "  " + "  ".join(cells)


def _entry_line(entry: Mapping[str, Any]) -> str:
    """One waiting thing that is not a memory row: its label, its state, what it names
    and for how long it has waited."""
    target = f"{_line(entry.get('target_kind') or '-')} {_line(entry.get('target_key') or '-')}"
    if entry.get("revision") is not None:
        target += f" revision {_line(entry['revision'])}"
    cells = [
        _line(entry.get("label") or "-"),
        _line(entry.get("state") or "-"),
        target,
        f"waiting {_age(entry.get('waiting_since'))}",
    ]
    return "  " + "  ".join(cells)


def render(answer: Mapping[str, Any], kind: str | None) -> str:
    """The worklist as lines: every kind that was read, the kinds that were not, then
    the rows of `kind` when one was named."""
    kinds = _mappings(answer.get("kinds"))
    lines = [line for k in kinds for line in _kind_lines(k)]
    not_listed = _mappings(answer.get("not_listed"))
    if not_listed:
        lines += ["not listed", *(_not_listed_line(k) for k in not_listed)]
    # A kind that was not read, or that the server does not know, has no rows to print.
    read = next((k for k in kinds if kind and k.get("kind") == kind), None)
    if read is None:
        return "\n".join(lines)
    items = [i for i in _mappings(answer.get("items")) if i.get("kind") == kind]
    entries = [e for e in _mappings(answer.get("entries")) if e.get("kind") == kind]
    listed = len(items) + len(entries)
    lines.append(f"{_line(kind)}: {listed} of {_line(read.get('total', 0))} listed")
    recorded = answer.get("served_recorded") is not False
    if items and not recorded:
        window = _line(answer.get("window_days", "-"))
        lines.append(
            f"  no served read is recorded in the last {window} days; the order is by last write"
        )
    lines += [_item_line(i, recorded) for i in items]
    lines += [_entry_line(e) for e in entries]
    return "\n".join(lines)


async def _call(
    args: argparse.Namespace, base_url: str | None, body: dict[str, Any]
) -> dict[str, Any]:
    async with _session(args, base_url) as agent:
        answer: dict[str, Any] = await agent.call(OP, body)
        return answer


def run(args: argparse.Namespace, base_url: str | None) -> int:
    """Run `loom worklist`; a request that fails raises, as every command's does."""
    # An empty list counts every kind and lists none.
    body: dict[str, Any] = {"kinds": [args.kind] if args.kind else []}
    if args.limit is not None:
        body["limit"] = args.limit
    answer = asyncio.run(_call(args, base_url, body))
    print(json.dumps(answer, indent=2, default=str) if args.json else render(answer, args.kind))
    if args.kind and args.kind in (answer.get("unknown_kinds") or []):
        print(f"loom worklist: the server does not know the kind {args.kind!r}", file=sys.stderr)
        return 1
    return 0
