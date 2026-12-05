"""`loom curator status`: what in a namespace needs a person, from `curator.status`.

  loom curator status --namespace support
  loom curator status --namespace support --json

Prints one line per section and one per finding: why the fact is listed, its key and
the operation that fixes it. No fact's value is printed. `--json` prints the
operation's answer, which holds each write's arguments. The caller is a namespace admin.

`loom curator mode`: whether the curator's scheduled pass reads a namespace.

  loom curator mode --namespace support findings
  loom curator mode --namespace support findings --apply
"""

from __future__ import annotations

import argparse
import contextlib
import json
from collections.abc import AsyncIterator, Mapping
from typing import Any

from loom.cli_apply import APPLY_HINT, add_apply_flags

_FINDINGS = ("flagged", "stale")
# The modes `namespace.register` takes in `curator_mode`.
MODES = ("off", "findings")

_MODE_DOC = """Set whether the curator's scheduled pass reads a namespace.

  loom curator mode --namespace support findings
  loom curator mode --namespace support findings --apply

`findings` lets the pass report what `loom curator status` reports; it calls no model.
`off` stops it. The mode records the namespace's choice: a pass also needs the
deployment's own switch. A person's own namespace takes only `off`.

Reads the namespace with `namespace.get` and prints the row it would send. With
`--apply` it sends that row with `namespace.register`: the stored owner and tags and
the new mode, so every other setting keeps its stored value. The caller is a namespace
admin.
"""


def add_parser(sub: Any) -> None:
    p = sub.add_parser(
        "curator",
        help="report what in a namespace needs a person, and set its curator mode",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    actions = p.add_subparsers(dest="action", required=True)
    status = actions.add_parser(
        "status",
        help="the proposal queue and the facts that need a second look",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    status.add_argument("--namespace", required=True, help="the namespace to report on")
    status.add_argument("--json", action="store_true", help="print the operation's answer")
    _session_options(status)
    # The command as it was run (`loom curator status`, `python -m loom curator status`),
    # for the hints the report prints.
    status.set_defaults(command=status.prog)
    mode = actions.add_parser(
        "mode",
        help="set whether the curator's scheduled pass reads the namespace",
        description=_MODE_DOC,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    mode.add_argument("mode", choices=MODES, help="the mode to set")
    mode.add_argument("--namespace", required=True, help="the namespace to set it on")
    add_apply_flags(mode, sends="send the row with namespace.register")
    _session_options(mode)


def _session_options(p: argparse.ArgumentParser) -> None:
    p.add_argument("--org", help="its org (default: the token's)")
    p.add_argument(
        "--server",
        help="server URL (default: LOOM_BASE_URL, else the one `loom login` signed in to)",
    )
    p.add_argument("--profile", help="credentials profile (default: LOOM_PROFILE or 'default')")


@contextlib.asynccontextmanager
async def _session(args: argparse.Namespace, base_url: str | None) -> AsyncIterator[Any]:
    """An agent on `--namespace` with the stored session, closed on the way out."""
    from loom.agent import Agent

    agent = Agent(
        args.org or "", args.namespace, "loom-cli", base_url=base_url, profile=args.profile
    )
    try:
        if not args.org:
            # The org, from the token unless given, as `loom call` reads it.
            claims = agent.transport.token_claims()
            agent.org = (claims.org if claims else None) or "dev"
        yield agent
    finally:
        await agent.close()


async def status(args: argparse.Namespace, base_url: str | None) -> dict[str, Any]:
    """The `curator.status` answer for `--namespace`, with the stored session."""
    async with _session(args, base_url) as agent:
        answer: dict[str, Any] = await agent.call("curator.status", {})
        return answer


async def set_mode(args: argparse.Namespace, base_url: str | None) -> dict[str, Any]:
    """The `namespace.register` row that sets the mode on `--namespace`: the stored owner
    and tags, which a register replaces, and the mode. Sent unless the run is a dry run."""
    async with _session(args, base_url) as agent:
        stored = await agent.call("namespace.get", {})
        if not stored.get("found"):
            raise ValueError(f"namespace {args.namespace!r} is not registered")
        row = {
            "org": agent.org,
            "namespace": args.namespace,
            "owner_email": stored["owner_email"],
            "tags": list(stored.get("tags") or []),
            "curator_mode": args.mode,
        }
        if not args.dry_run:
            await agent.call("namespace.register", row)
        return row


def _line(text: object) -> str:
    """`text` on one terminal line: a key is its writer's text, so a line break or a
    control character in it is shown escaped."""
    return "".join(c if c.isprintable() else repr(c)[1:-1] for c in str(text))


def _proposals(section: Mapping[str, Any]) -> list[str]:
    if section.get("unavailable"):
        return [f"proposals: not computed ({_line(section['unavailable'])})"]
    out = [
        f"proposals: {section.get('pending', 0)} pending, oldest "
        f"{section.get('oldest_days', 0)} days; {section.get('filed_7d', 0)} filed and "
        f"{section.get('decided_7d', 0)} decided in the last 7 days"
    ]
    if section.get("over_scan_cap"):
        out.append("  more are pending than memory.proposals lists at once")
    return out


def _finding(item: Mapping[str, Any]) -> str:
    count = f" ({item['count']})" if item.get("count") else ""
    ref = f" ({_line(item['ref'])})" if item.get("ref") else ""
    apply = item.get("apply") or {}
    fix = f"fix with {_line(apply['op'])}" if apply.get("op") else "no guarded write"
    return f"  {_line(item.get('title') or item.get('code'))}{count}: " + (
        f"{_line(item.get('memory_key'))}{ref}  {fix}"
    )


def render(answer: Mapping[str, Any], command: str, namespace: str) -> str:
    """The report as lines: each section the answer holds, then its findings."""
    out: list[str] = []
    if isinstance(answer.get("proposals"), Mapping):
        out += _proposals(answer["proposals"])
    listed = 0
    for name in _FINDINGS:
        section = answer.get(name)
        if not isinstance(section, Mapping):
            continue
        if section.get("unavailable"):
            out.append(f"{name}: not computed ({_line(section['unavailable'])})")
            continue
        items = [i for i in section.get("items") or [] if isinstance(i, Mapping)]
        out.append(f"{name}: {len(items)}")
        out += [_finding(i) for i in items]
        listed += len(items)
    if listed:
        out.append(f"`{command} --namespace {namespace} --json` prints each write's arguments.")
    return "\n".join(out)


def run(args: argparse.Namespace, base_url: str | None) -> str:
    """What `loom curator status` and `loom curator mode` print."""
    import asyncio

    if args.action == "mode":
        row = asyncio.run(set_mode(args, base_url))
        said = APPLY_HINT if args.dry_run else f"sent: the curator mode is {args.mode}"
        return f"{json.dumps(row, indent=2)}\n{said}"
    answer = asyncio.run(status(args, base_url))
    if args.json:
        return json.dumps(answer, indent=2, default=str)
    return render(answer, args.command, args.namespace)
