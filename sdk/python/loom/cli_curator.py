"""`loom curator status`: what in a namespace needs a person, from `curator.status`.

  loom curator status --namespace support
  loom curator status --namespace support --json

Prints one line per section and one per finding: why the fact is listed, its key and
the operation that fixes it. The primer line gives the tokens the guide and the pinned
facts spend of their startup budgets. No fact's value is printed. `--json` prints the
operation's answer, which holds each write's arguments. The caller is a namespace admin.
"""

from __future__ import annotations

import argparse
import json
from collections.abc import Mapping
from typing import Any

# The sections in the order they are printed; `proposals` and `primer` are counts, the
# others list findings.
_SECTIONS = ("proposals", "flagged", "stale", "primer", "pin", "unpin")


def add_parser(sub: Any) -> None:
    p = sub.add_parser(
        "curator",
        help="report what in a namespace needs a person",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    actions = p.add_subparsers(dest="action", required=True)
    status = actions.add_parser(
        "status",
        help="the proposal queue, the facts that need a second look and the startup budget",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    status.add_argument("--namespace", required=True, help="the namespace to report on")
    status.add_argument("--org", help="its org (default: the token's)")
    status.add_argument("--json", action="store_true", help="print the operation's answer")
    status.add_argument(
        "--server",
        help="server URL (default: LOOM_BASE_URL, else the one `loom login` signed in to)",
    )
    status.add_argument(
        "--profile", help="credentials profile (default: LOOM_PROFILE or 'default')"
    )
    # The command as it was run (`loom curator status`, `python -m loom curator status`),
    # for the hints the report prints.
    status.set_defaults(command=status.prog)


async def status(args: argparse.Namespace, base_url: str | None) -> dict[str, Any]:
    """The `curator.status` answer for `--namespace`, with the stored session."""
    from loom.agent import Agent

    agent = Agent(
        args.org or "", args.namespace, "loom-cli", base_url=base_url, profile=args.profile
    )
    try:
        if not args.org:
            # The org, from the token unless given, as `loom call` reads it.
            claims = agent.transport.token_claims()
            agent.org = (claims.org if claims else None) or "dev"
        return await agent.call("curator.status", {})
    finally:
        await agent.close()


def _line(text: object) -> str:
    """`text` on one terminal line: a key is its writer's text, so a line break or a
    control character in it is shown escaped."""
    return "".join(c if c.isprintable() else repr(c)[1:-1] for c in str(text))


def _proposals(section: Mapping[str, Any]) -> list[str]:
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


def _primer(section: Mapping[str, Any]) -> list[str]:
    """The guide's tokens, which the answer always holds, then the pinned facts' or why
    they were not computed."""
    pinned = (
        f"pinned facts not computed ({_line(section['unavailable'])})"
        if section.get("unavailable")
        else f"{section.get('pinned', 0)} pinned, {section.get('pinned_tokens', 0)} of "
        f"{section.get('pinned_budget_tokens', 0)} tokens"
    )
    over = "; over budget" if section.get("over") else ""
    return [
        f"primer: guide {section.get('guide_tokens', 0)} of "
        f"{section.get('guide_budget_tokens', 0)} tokens; {pinned}{over}"
    ]


def render(answer: Mapping[str, Any], command: str, namespace: str) -> str:
    """The report as lines: each section the answer holds, then its findings."""
    out: list[str] = []
    listed = 0
    for name in _SECTIONS:
        section = answer.get(name)
        if not isinstance(section, Mapping):
            continue
        if name == "primer":
            out += _primer(section)
            continue
        if section.get("unavailable"):
            out.append(f"{name}: not computed ({_line(section['unavailable'])})")
            continue
        if name == "proposals":
            out += _proposals(section)
            continue
        items = [i for i in section.get("items") or [] if isinstance(i, Mapping)]
        out.append(f"{name}: {len(items)}")
        out += [_finding(i) for i in items]
        listed += len(items)
    if listed:
        out.append(f"`{command} --namespace {namespace} --json` prints each write's arguments.")
    return "\n".join(out)


def run(args: argparse.Namespace, base_url: str | None) -> str:
    """What `loom curator status` prints."""
    import asyncio

    answer = asyncio.run(status(args, base_url))
    if args.json:
        return json.dumps(answer, indent=2, default=str)
    return render(answer, args.command, args.namespace)
