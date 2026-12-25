"""`loom memory prune`: list the memories of a namespace to consider removing and why, then
expire one group of them or lower its confidence.

  loom memory prune --namespace team
  loom memory prune --namespace team --group misleading
  loom memory prune --namespace team --group misleading --apply
  loom memory prune --namespace team --group unused --demote --apply

A line has a memory's key, why it is listed, the last day it was served and what it was
written from. There are three groups, each with up to 50 memories:

  misleading   reported as misleading at least twice, and more often than used
  unused       served on 10 or more of the last 90 days to agents that report what they
               use, and never used
  not_served   written more than 90 days ago and not served for 90 days

Pinned, locked, verified and highly sensitive memories are never listed, and one with file
rules only under `misleading`. The server makes the report once every 10 minutes.

Nothing is changed without `--apply`, which takes one `--group`: it prints up to 50 memories
of the group and changes exactly those, each only while it is still at the version printed.
They expire, and each can be restored for 14 days. With `--demote` their confidence is
halved instead: a search ranks them lower, and they stay listed. A namespace that removes
memories by age takes `--demote` only.

`--namespace` left out reads the token's default. `--json` prints the answer of
`memory.clean_up` for each group and, with `--apply`, those of `memory.apply`.

Exit status: 0 when the groups were listed or memories were changed; 1 when a group could
not be read, when none of its memories could be changed, or when the server refused; 2 on
bad arguments.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from collections import defaultdict
from collections.abc import Mapping, Sequence
from datetime import date, timedelta
from typing import Any

from loom.cli_curator import _count, _line, _session, _session_options
from loom.cli_output import (
    _entries,
    option,
    print_notes,
    printed_command,
    refused_call,
    session_words,
)
from loom.errors import NotFound

COMMAND = "loom memory prune"
OP = "memory.clean_up"
APPLY_OP = "memory.apply"
# Each group and its heading, which is also the reason an expiry keeps.
GROUPS = {"misleading": "Misleading", "unused": "No use reported", "not_served": "Not served"}
PAGE = 50
# How long an expired memory can be restored (the server's restore window).
RESTORE_DAYS = 14

UNREAD = "could not be read. Try again in a minute."
ALL_CHANGED = (
    "Every memory the report listed has changed since. The next report is ready within 10 minutes."
)
NEEDS_GROUP = f"--apply changes one group: name it with --group ({', '.join(GROUPS)})"

# How `memory.apply` starts the refusal of a row that is gone or was written since.
MOVED = ("NOT_FOUND:", "PRECONDITION_FAILED:")

Answer = Mapping[str, Any]


def add_parser(commands: Any) -> None:
    p = commands.add_parser(
        "prune",
        help="list the memories to consider removing and why; with --apply, expire one group "
        "or lower its confidence",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument("--namespace", help="the namespace to read (default: the token's)")
    p.add_argument("--group", choices=GROUPS, help="only this group")
    p.add_argument("--demote", action="store_true", help="halve the confidence instead of expiring")
    p.add_argument(
        "--apply",
        action="store_true",
        help="change the memories printed (default: change nothing)",
    )
    p.add_argument("--json", action="store_true", help="print the operations' answers")
    _session_options(p)


def _day(day: date) -> str:
    """`12 August`, and with its year once that day has come round again, as the server's
    reasons write a day."""
    year = f" {day.year}" if (date.today() - day).days >= 365 else ""
    return f"{day.day} {day:%B}{year}"


def _rows(answer: Answer) -> list[Answer]:
    return [row for row in _entries(answer, "rows") if isinstance(row, Mapping)]


def _unread(group: str, answer: Answer) -> bool:
    return f"{OP}: {group}_unread" in _entries(answer, "degraded")


def _total(answer: Answer) -> int:
    """The memories in the one group asked for."""
    return sum(_count(entry.get("total")) for entry in _entries(answer, "groups"))


def _row_line(group: str, row: Answer) -> str:
    """One memory: its key, then the reason, the last day served and the source it names."""
    said = [str(row.get("reason"))]
    served = row.get("last_served_on")
    if served and group != "not_served":  # that group's reason names the day
        said.append(f"last served {_day(date.fromisoformat(served))}")
    if source := row.get("source_ref"):
        said.append(f"from {source}")
    return f"  {_line(row.get('memory_key'))}  {_line(' · '.join(said))}"


def _group_lines(group: str, answer: Answer) -> list[str]:
    """One group: its heading and size, then a line a memory, or why there is none."""
    if _unread(group, answer):
        return [f"{GROUPS[group]}: {UNREAD}"]
    since = answer.get("receipts_since")
    if since is not None:
        kept = f"has kept reads since {_day(date.fromisoformat(since))}" if since else "keeps none"
        return [f"{GROUPS[group]}: this needs 90 days of kept reads. Loom {kept}."]
    rows, total = _rows(answer), _total(answer)
    shown = f"{total}, the first {len(rows)} shown" if 0 < len(rows) < total else str(total)
    return [
        f"{GROUPS[group]} ({shown})",
        *(_row_line(group, row) for row in rows),
    ]


def _command(args: argparse.Namespace, group: str, *, demote: bool) -> str:
    """The command that changes `group`, read where this run read."""
    words = ["loom", "memory", "prune", "--group", group, *(["--demote"] if demote else [])]
    where = option("--namespace", args.namespace) if args.namespace else []
    return printed_command([*words, "--apply", *where], session_words(args))


def _next_lines(args: argparse.Namespace, answers: Mapping[str, Answer]) -> list[str]:
    """What a run that changed nothing ends with: the command for the first group that
    lists a memory. Nothing to clean up is said only of groups that were read and judged,
    and that hold no memory past those the report lists."""
    group = next((g for g, answer in answers.items() if _rows(answer)), None)
    if group is None:
        if any(_total(answer) for answer in answers.values()):
            return [ALL_CHANGED]
        unread = any(_unread(g, answer) for g, answer in answers.items())
        judged = any(answer.get("receipts_since") is None for answer in answers.values())
        return ["Nothing to clean up."] if judged and not unread else []
    may_expire = answers[group].get("may_expire") is not False
    demote = args.demote or not may_expire
    does = "lower the confidence of" if demote else "expire"
    return [
        *([] if may_expire else [_line(answers[group].get("why_not"))]),
        f"Nothing was changed. To {does} the memories of one group: "
        + _command(args, group, demote=demote),
    ]


async def _change(
    agent: Any, group: str, rows: Sequence[Answer], *, demote: bool, done: list[Answer]
) -> None:
    """Change the rows at the versions read, one call for each writer among them, and put
    each call's answer in `done`."""
    writers: dict[tuple[str, str, str], list[dict[str, str]]] = defaultdict(list)
    for row in rows:
        writers[row["agent"], row["user_id"], row["session_id"]].append(
            {"memory_key": row["memory_key"], "version": row["version_text"]}
        )
    action: dict[str, Any] = (
        {"action": "demote", "demote": {"confidence_factor": 0.5}}
        if demote
        else {"action": "expire", "expire": {"ttl_seconds": 1, "on_expire": "tombstone"}}
    )
    for (writer, user_id, session_id), targets in writers.items():
        body = {**action, "target": {"rows": targets}, "reason": GROUPS[group], "dry_run": False}
        done.append(
            await agent.call(
                APPLY_OP, body, agent_id=writer, user_id=user_id, session_id=session_id
            )
        )


def _changed_lines(args: argparse.Namespace, done: Sequence[Answer], more: int) -> list[str]:
    """What the calls of `done` did. `more`: the memories of the group past those printed."""
    applied = sum(_count(answer.get("applied")) for answer in done)
    what = f"{applied} {'memory' if applied == 1 else 'memories'}"
    if args.demote:
        lines = [f"Lowered the confidence of {what}."]
    elif applied:
        until = _day(date.today() + timedelta(days=RESTORE_DAYS))
        them = "it" if applied == 1 else "them"
        lines = [
            f"Expired {what}. You can restore {them} until {until} "
            "from Memories > Recently deleted."
        ]
    else:
        lines = [f"Expired {what}."]
    left = [r for a in done for r in _rows(a) if r.get("status") in ("refused", "failed")]
    details = [(r, str(r.get("detail") or r["status"])) for r in left]
    if moved := sum(detail.startswith(MOVED) for _, detail in details):
        lines.append(f"{moved} had changed and {'was' if moved == 1 else 'were'} left.")
    lines += [
        f"Not changed: {_line(row.get('memory_key'))}: {_line(detail)}"
        for row, detail in details
        if not detail.startswith(MOVED)
    ]
    # A demoted memory stays in its group, so another run would lower the same ones again.
    if more > 0 and not args.demote:
        lines.append(
            f"{more} more in this group. Run it again to see and expire the next {min(more, PAGE)}."
        )
    return lines


async def _run(args: argparse.Namespace, base_url: str | None) -> int:
    groups = [args.group] if args.group else list(GROUPS)
    done: list[Answer] = []
    async with _session(args, base_url, defaults_namespace=True) as agent:
        try:
            read = await asyncio.gather(
                *(agent.call(OP, {"group": group, "limit": PAGE}) for group in groups)
            )
        except NotFound as e:
            # A server a release behind serves no such op.
            return refused_call(COMMAND, OP, e, what="read", json_out=args.json)
        answers: dict[str, Answer] = dict(zip(groups, read, strict=True))
        if not args.json:
            print("\n".join(line for g in groups for line in _group_lines(g, answers[g])))
        first = answers[groups[0]]
        rows, more = _rows(first), _total(first) - len(_rows(first))
        change = args.apply and bool(rows) and (args.demote or first.get("may_expire") is not False)
        try:
            if change:
                await _change(agent, args.group, rows, demote=args.demote, done=done)
        finally:
            # A call that fails leaves what the calls before it did.
            if args.json:
                applied = {"applied": done} if args.apply else {}
                print(json.dumps({"groups": answers, **applied}, indent=2, default=str))
            elif done:
                print("\n".join(_changed_lines(args, done, more)))
    if not (args.json or change):
        for line in _next_lines(args, answers):
            print(line)
    print_notes(*read, *done)
    if change:
        return 0 if any(_count(a.get("applied")) or _count(a.get("noop")) for a in done) else 1
    refused = args.apply and bool(rows)
    return 1 if refused or any(_unread(g, answer) for g, answer in answers.items()) else 0


def run(args: argparse.Namespace, base_url: str | None) -> int:
    """Run `loom memory prune`; a request that fails raises, as every command's does."""
    if args.apply and not args.group:
        print(f"{COMMAND}: {NEEDS_GROUP}", file=sys.stderr)
        return 2
    return asyncio.run(_run(args, base_url))
