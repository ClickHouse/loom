"""`loom worklist`: what waits for a person's decision in a namespace, by kind.

  loom worklist --namespace team
  loom worklist --namespace team --kind conflict --limit 20
  loom worklist --namespace team --kind upstream_changed
  loom worklist --namespace team --upstream runbooks/deploy
  loom worklist --namespace team --json

Without `--kind` the command prints each kind `namespace.worklist` read for you, in the
server's fixed order: its name, how many things of it wait (`at least N` when the read
stopped at a scan cap) and, for `upstream_changed`, on how many changed upstream keys,
the role and the operation that settle it, and under it why its rows wait. Nothing is
listed.

A kind that was not read is printed under `not listed` with its cause and never with a
number: `not shown to your role` names the role that lists it, and `could not be read`
names the error code. Nothing there says whether anything of the kind waits.

`--kind K` also lists that kind: at most `--limit` rows (default: the operation's),
with how many of the kind's total they are. A memory row prints its key, its writer, how
often its key was served to agents in the window and how long ago it was written; it
never prints a value. A row of `evidence_changed` prints after its key whether the
document it cites changed (`source_changed`) or is gone (`source_gone`). Anything else
that waits prints its label, its state, what it names and for how long it has waited.

`--kind upstream_changed` lists the memories resting on an upstream key that changed
after they were written or confirmed, under one header per upstream key: the key, how it
changed, when and by whom, how many memories rest on it and the key that replaced it.
Each memory prints its key, the relation of its link, its writer and how many rows of
other writers at its key the same settle covers. Under a memory whose upstream was
retired or expired, a `remove:` line is a ready `loom call memory.link` that removes the
link, for when the memory no longer rests on that upstream; it names the namespace and
each of `--org`, `--server` and `--profile` given here, each argument shell-quoted.
`--upstream KEY` lists the memories resting on that one key.

`--json` prints the operation's answer.

Exit 0 when the worklist was printed, also when nothing waits. Exit 1 when the server
does not know the kind `--kind` names, and when the server refuses the call.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import shlex
import sys
from collections.abc import Mapping
from typing import Any

from loom.cli_curator import _line, _session, _session_options
from loom.cli_proposals import _age

OP = "namespace.worklist"
UPSTREAM = "upstream_changed"
# An upstream that left, or whose claim ended, may no longer hold what rests on it.
_REMOVABLE = ("retired", "expired")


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
        "--upstream", metavar="KEY", help=f"list the {UPSTREAM} rows resting on this key"
    )
    p.add_argument(
        "--limit", type=int, metavar="N", help="list at most N rows (default: the operation's)"
    )
    p.add_argument("--json", action="store_true", help="print the operation's answer")
    _session_options(p)


def _mappings(value: object) -> list[Mapping[str, Any]]:
    return [v for v in value if isinstance(v, Mapping)] if isinstance(value, list) else []


def _upstreams(count: object) -> str:
    """`count` changed upstream keys, in words."""
    return f"{_line(count)} changed upstream{'' if count == 1 else 's'}"


def _kind_lines(kind: Mapping[str, Any]) -> list[str]:
    """One kind: its name, its total, who settles it with which operation, then why."""
    floor = "at least " if kind.get("capped") else ""
    total = f"{floor}{_line(kind.get('total', 0))} waiting"
    if kind.get("groups_total") is not None:
        total += f" on {floor}{_upstreams(kind['groups_total'])}"
    return [
        f"{_line(kind.get('kind'))}: {total},"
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


def _link_command(args: argparse.Namespace, fields: Mapping[str, str | bool]) -> str:
    """A `loom call memory.link` that runs in the namespace read here: each argument
    shell-quoted, and a text that starts with `@` sent as JSON, which `loom call` would
    read as a file."""
    words = ["loom", "call", "memory.link", "--namespace", args.namespace]
    for flag in ("org", "server", "profile"):
        if value := getattr(args, flag):
            words += [f"--{flag}", value]
    for name, value in fields.items():
        as_json = isinstance(value, bool) or value.startswith("@")
        words.append(f"{name}:={json.dumps(value)}" if as_json else f"{name}={value}")
    return " ".join(shlex.quote(w) for w in words)


def _upstream_lines(
    args: argparse.Namespace, read: Mapping[str, Any], entries: list[Mapping[str, Any]]
) -> list[str]:
    """The `upstream_changed` entries under one header per upstream key, in the
    server's order, each memory with its relation and writer, and a `remove:` command
    under a memory whose upstream left or expired."""
    groups: dict[str, list[Mapping[str, Any]]] = {}
    for e in entries:
        groups.setdefault(str(e["upstream"]["key"]), []).append(e)
    # A capped read's counts are floors.
    floor = "at least " if read.get("capped") else ""
    lines = [f"{UPSTREAM}: {len(groups)} of {floor}{_upstreams(read.get('groups_total') or 0)}"]
    for key, members in groups.items():
        first = members[0]
        up = max((e["upstream"] for e in members), key=lambda u: str(u.get("changed_at")))
        head = f"  {_line(key)} {_line(up.get('change'))} {str(up.get('changed_at'))[:10]}"
        # A retired or expired upstream names no writer.
        if up.get("changed_by"):
            head += f" by {_line(up['changed_by'])}"
        resting = first.get("upstream_dependents_flagged")
        rest = "memory rests" if resting == 1 else "memories rest"
        head += f": {floor}{_line(resting)} {rest} on it"
        if successor := up.get("successor"):
            head += f"; replaced by {_line(successor.get('key'))}"
        lines.append(head)
        for e in members:
            change = e["upstream"]
            line = f"    {_line(e.get('target_key'))}  {_line(change.get('relation'))}"
            line += f"  by {_line(e.get('agent') or '-')}"
            # Two users' copies at one key are two entries, told apart by the user.
            if e.get("user_id") not in (None, "", "-"):
                line += f" user {_line(e['user_id'])}"
            if others := change.get("also_settles_other_writers"):
                line += f"  (+{_line(others)} rows of other writers at this key)"
            lines.append(line)
            if change.get("change") in _REMOVABLE:
                fields: dict[str, str | bool] = {
                    "from_key": str(e.get("target_key")),
                    "to_key": key,
                    "relation": str(change.get("relation")),
                    "tombstone": True,
                }
                lines.append(f"      remove: {_link_command(args, fields)}")
    return lines


def render(answer: Mapping[str, Any], kind: str | None, args: argparse.Namespace) -> str:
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
    if kind == UPSTREAM:
        return "\n".join(lines + _upstream_lines(args, read, entries))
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
    # An upstream key names its kind; with another `--kind` the server refuses the call.
    kind = args.kind or (UPSTREAM if args.upstream else None)
    # An empty list counts every kind and lists none.
    body: dict[str, Any] = {"kinds": [kind] if kind else []}
    if args.upstream:
        body["upstream_key"] = args.upstream
    if args.limit is not None:
        body["limit"] = args.limit
    answer = asyncio.run(_call(args, base_url, body))
    print(json.dumps(answer, indent=2, default=str) if args.json else render(answer, kind, args))
    if kind and kind in (answer.get("unknown_kinds") or []):
        print(f"loom worklist: the server does not know the kind {kind!r}", file=sys.stderr)
        return 1
    return 0
