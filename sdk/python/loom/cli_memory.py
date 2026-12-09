"""`loom memory apply`: preview one change over the memories a filter selects, with
the pinned and verified rows counted, and write it with `--apply`.

  loom memory apply --namespace team --agent bot --tag old --action expire \\
      --expire-ttl-seconds 86400 --reason "old notes"
  loom memory apply --namespace team --agent bot --tag old --pinned no --verified no \\
      --action expire --expire-ttl-seconds 86400 --reason "old notes" --apply
  loom memory apply --namespace team --agent bot --key-prefix runbook/ --action label \\
      --spec '{"tags": ["ops"]}' --reason "tag the runbooks"

The command sends `memory.apply` with a `filter` target over one agent's memories.
Without `--apply` it is a dry run: the server selects the rows and writes nothing. The
first line printed is the totals: how many rows match and how many of them are pinned,
verified (attested for their current content) or carry file rules. Then one line a row:
its status, its key, its marks in brackets and, for a refused or failed row, why. No
memory's text is printed.

Selecting flags, at least one: `--tag` (repeat it: every tag named), `--any-tag`
(repeat it: one of the tags named), `--type`, `--key-prefix`, `--created-before`,
`--created-after`, `--confidence-lte`, `--source-trace`. The flags given all hold.

Narrowing flags: `--pinned`, `--verified` and `--has-files` take `yes` or `no`. `no`
leaves the rows that carry the mark out, `yes` keeps only them, and a flag left out
tests nothing. They select nothing alone. `--pinned no --verified no` leaves pinned and
verified rows out of a bulk change.

The action's block: `--expire-ttl-seconds` or `--expire-until` for `expire`; `--spec`
with a JSON object for `lock`, `label` and `demote`, and for `expire` in place of its
two flags; `delete` takes none.

`--apply` sends the same request with `dry_run: false`. The server selects the rows
again, so a row pinned or verified after the preview is left out by `--pinned no` or
`--verified no`, and a row that matches since is taken in. `--limit` caps the rows of
one call (default 100, at most 1000); when more match, the totals line says so and the
totals cover the rows listed.

A `keys` or `search` target is `loom call memory.apply`. `--json` prints the
operation's answer.

Exit 0 when the answer was printed. Exit 1 when the server refuses the call, when a
flag combination is refused before a request, and when `--apply` wrote and a row
failed.
"""

from __future__ import annotations

import argparse
import asyncio
import json
from collections.abc import Mapping
from typing import Any

from loom.cli_apply import add_apply_flags
from loom.cli_curator import _line, _session, _session_options

OP = "memory.apply"
# The flag of each selecting predicate, in the order the refusal names them.
_SELECTING = (
    ("--tag", "tag", "tags_all"),
    ("--any-tag", "any_tag", "tags_any"),
    ("--type", "type", "memory_type"),
    ("--key-prefix", "key_prefix", "key_prefix"),
    ("--created-before", "created_before", "created_before"),
    ("--created-after", "created_after", "created_after"),
    ("--confidence-lte", "confidence_lte", "confidence_lte"),
    ("--source-trace", "source_trace", "source_trace"),
)
# Each mark of a row: its field, which is also its predicate, and its word in a row's
# brackets.
_MARKS = (("pinned", "pinned"), ("verified", "verified"), ("has_files", "files"))
# The dry run sends its request, so it says what was not written, not what was not sent.
DRY_RUN_HINT = "dry run: nothing was written; re-run with --apply to write it"


def _limit(text: str) -> int:
    """`--limit`: the row cap of one call, inside the operation's bounds."""
    try:
        limit = int(text)
    except ValueError:
        limit = 0
    if not 1 <= limit <= 1000:
        raise argparse.ArgumentTypeError("takes a whole number from 1 to 1000")
    return limit


def add_parser(sub: Any) -> None:
    p = sub.add_parser(
        "memory",
        help="preview one change over the memories a filter selects, or write it with --apply",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    commands = p.add_subparsers(dest="memory_command", required=True)
    apply = commands.add_parser(
        "apply",
        help="preview one change over the memories a filter selects, or write it with --apply",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    apply.add_argument("--namespace", required=True, help="the namespace that holds the memories")
    apply.add_argument("--agent", required=True, help="the agent whose memories to select")
    apply.add_argument(
        "--action",
        required=True,
        choices=("delete", "expire", "lock", "label", "demote"),
        help="what to do to each row",
    )
    apply.add_argument("--reason", required=True, help="why; stored with a lock or an expiry")
    apply.add_argument(
        "--limit", type=_limit, default=100, metavar="N", help="at most N rows (default 100)"
    )
    apply.add_argument(
        "--tag", action="append", metavar="T", help="rows with this tag (repeat: every tag)"
    )
    apply.add_argument(
        "--any-tag", action="append", metavar="T", help="rows with one of these tags (repeat)"
    )
    apply.add_argument("--type", metavar="MEMORY_TYPE", help="rows of this memory type")
    apply.add_argument("--key-prefix", metavar="P", help="rows whose key starts with P")
    apply.add_argument("--created-before", metavar="TIME", help="rows created before TIME")
    apply.add_argument("--created-after", metavar="TIME", help="rows created at or after TIME")
    apply.add_argument(
        "--confidence-lte", type=float, metavar="X", help="rows whose confidence is at most X"
    )
    apply.add_argument("--source-trace", metavar="TEXT", help="rows with this source trace")
    for flag, what in (
        ("--pinned", "pinned rows"),
        ("--verified", "rows verified for their current content"),
        ("--has-files", "rows that carry file rules"),
    ):
        apply.add_argument(
            flag,
            choices=("yes", "no"),
            help=f"yes: only {what}; no: leave them out (default: not tested)",
        )
    apply.add_argument(
        "--expire-ttl-seconds", type=int, metavar="N", help="for expire: expire in N seconds"
    )
    apply.add_argument("--expire-until", metavar="TIME", help="for expire: expire at TIME")
    apply.add_argument(
        "--spec",
        metavar="JSON",
        help="the block of lock, label or demote as a JSON object; for expire, in place of "
        "its two flags",
    )
    apply.add_argument("--user-id", help="the end user whose memories to select (default: none)")
    apply.add_argument("--session-id", help="the session whose memories to select (default: none)")
    apply.add_argument("--json", action="store_true", help="print the operation's answer")
    add_apply_flags(
        apply,
        sends="write the change to the rows the filter selects",
        dry_run="ask the server which rows the filter selects, write nothing",
    )
    _session_options(apply)


def _filter(args: argparse.Namespace) -> dict[str, Any]:
    """The `filter` target the flags name; a command with no selecting flag fails here,
    before a request."""
    given = {name: getattr(args, dest) for _, dest, name in _SELECTING}
    selected = {name: value for name, value in given.items() if value not in (None, [], "")}
    if not selected:
        raise ValueError("name at least one of " + ", ".join(flag for flag, _, _ in _SELECTING))
    for name, _ in _MARKS:
        if (answer := getattr(args, name)) is not None:
            selected[name] = answer == "yes"
    return selected


def _block(args: argparse.Namespace) -> dict[str, Any] | None:
    """The action's block, None for `delete`; an action with no usable block fails here,
    before a request."""
    spec: dict[str, Any] | None = None
    if args.spec is not None:
        try:
            given = json.loads(args.spec)
        except ValueError:
            given = None
        if not isinstance(given, dict):
            raise ValueError("--spec takes a JSON object")
        spec = given
    expire = {"ttl_seconds": args.expire_ttl_seconds, "until": args.expire_until}
    expire = {name: value for name, value in expire.items() if value is not None}
    if args.action != "expire":
        if expire:
            raise ValueError("--expire-ttl-seconds and --expire-until apply to --action expire")
        if args.action == "delete":
            if spec is not None:
                raise ValueError("--action delete takes no --spec")
            return None
        if spec is None:
            raise ValueError(f"--action {args.action} needs --spec with its block as JSON")
        return spec
    if len(expire) == 2:
        raise ValueError("pass one of --expire-ttl-seconds and --expire-until, not both")
    if spec is not None and expire:
        raise ValueError("--spec replaces --expire-ttl-seconds and --expire-until: pass one form")
    if spec is None and not expire:
        raise ValueError("--action expire needs --expire-ttl-seconds, --expire-until or --spec")
    return expire if spec is None else spec


def body(args: argparse.Namespace) -> dict[str, Any]:
    """The request `loom memory apply` sends: the same for a dry run and for `--apply`,
    but for `dry_run`."""
    out: dict[str, Any] = {
        "agent": args.agent,
        "target": {"filter": _filter(args)},
        "action": args.action,
        "reason": args.reason,
        "limit": args.limit,
        "dry_run": args.dry_run,
    }
    block = _block(args)
    if block is not None:
        out[args.action] = block
    return out


def _row_line(row: Mapping[str, Any]) -> str:
    """One row: its status, its key, its marks in brackets and why it was refused or
    failed. A key and a detail are their writer's text, printed on one line."""
    marks = [word for field, word in _MARKS if row.get(field)]
    line = f"  {_line(row.get('status'))} {_line(row.get('memory_key'))}"
    if marks:
        line += f" [{', '.join(marks)}]"
    return line + (f": {_line(row['detail'])}" if row.get("detail") else "")


def render(answer: Mapping[str, Any], limit: int) -> str:
    """The answer as lines: the totals, each row, then what a dry run left unwritten or
    what the write did."""
    matched = _line(answer.get("matched", 0))
    protected = answer.get("protected")
    if isinstance(protected, Mapping):
        head = (
            f"{matched} match: {_line(protected.get('pinned', 0))} pinned, "
            f"{_line(protected.get('verified', 0))} verified, "
            f"{_line(protected.get('has_files', 0))} with file rules"
        )
    else:
        # No totals means the marks are not stated, not that no row carries one.
        head = f"{matched} match; this server does not mark protected rows"
    if answer.get("truncated"):
        head += f"; more match than --limit {limit}"
    rows = answer.get("rows")
    lines = [head, *(_row_line(r) for r in rows or [] if isinstance(r, Mapping))]
    if answer.get("dry_run") is not False:
        return "\n".join([*lines, DRY_RUN_HINT])
    counts = (("applied", "applied"), ("refused", "refused"), ("unchanged", "noop"))
    did = ", ".join(f"{word} {_line(answer.get(field, 0))}" for word, field in counts)
    return "\n".join([*lines, f"{did}, failed {_line(answer.get('failed', 0))}"])


async def _call(
    args: argparse.Namespace, base_url: str | None, request: dict[str, Any]
) -> dict[str, Any]:
    async with _session(args, base_url) as agent:
        answer: dict[str, Any] = await agent.call(
            OP, request, user_id=args.user_id, session_id=args.session_id
        )
        return answer


def run(args: argparse.Namespace, base_url: str | None) -> int:
    """Run `loom memory apply`; a request that fails raises, as every command's does."""
    answer = asyncio.run(_call(args, base_url, body(args)))
    if args.json:
        print(json.dumps(answer, indent=2, default=str))
    else:
        print(render(answer, args.limit))
    # A dry run writes nothing, so only a write can leave a row failed.
    return 1 if answer.get("dry_run") is False and answer.get("failed") else 0
