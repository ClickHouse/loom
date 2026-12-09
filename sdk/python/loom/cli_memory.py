"""`loom memory apply`: preview one change over a set of memories, save the rows that
would change as a plan file, and apply exactly that file.

  loom memory apply --namespace team --agent bot --tag old --pinned no --verified no \\
      --action expire --expire-ttl-seconds 86400 --reason "old notes" --out plan.jsonl
  loom memory apply --namespace team --from plan.jsonl --apply

The preview form (no `--from`) sends `memory.apply` as a dry run: the server selects the
rows and writes nothing. The first line printed is the totals: how many rows match and
how many of them are pinned, verified (attested for their current content) or carry file
rules. Then one line a row: its status, its key, its marks in brackets and, for a
refused or failed row, why. No memory's text is printed. It needs `--agent`, `--action`,
`--reason` and one target:

- the selecting flags, at least one: `--tag` (repeat it: every tag named), `--any-tag`
  (repeat it: one of the tags named), `--type`, `--key-prefix`, `--created-before`,
  `--created-after`, `--confidence-lte`, `--source-trace`. The flags given all hold. The
  narrowing flags `--pinned`, `--verified` and `--has-files` take `yes` or `no`: `no`
  leaves the rows that carry the mark out, `yes` keeps only them, and a flag left out
  tests nothing. They select nothing alone;
- `--key`, repeated for each memory, at most 500;
- `--query`, the memories a search finds, with `--min-score` for the least similarity.

`--limit` caps the rows of a filter or a query (default 100, at most 1000); when more
match, the totals line says so and the totals cover the rows listed.

The action's block: `--expire-ttl-seconds` or `--expire-until` for `expire`; `--spec`
with a JSON object for `lock`, `label` and `demote`, and for `expire` in place of its
two flags; `delete` takes none.

`--out FILE` also writes the plan: JSON lines in UTF-8, replacing a file of that name.
The first line is the head: `plan`, `preview_id` (an id drawn for this preview), `org`,
`namespace`, `agent`, `user_id`, `session_id`, `action`, `reason` and the action's
block. Each line after it is one row that would apply: `memory_key`, `version` as
decimal text, and the marks `pinned`, `verified` and `has_files`, which are for the
reader. The file holds no memory's text. Delete a row's line to leave that memory as it
is.

The apply form (`--from FILE`, `-` for standard input) takes the action, the identity,
the reason and the rows from the file, so it takes no other such flag. `--namespace`,
and `--org` or the token's org, must be the file's. Without `--apply` it prints what it
would send and sends nothing. With `--apply` it sends one `memory.apply` that names the
file's rows, each at its version: a row written, pinned, verified or locked since the
preview is refused, not written over. The same file sends the same request, so a
second run within the server's idempotency window prints the first answer, and a later
one reports the rows already changed as refused or unchanged. A new preview is a new
file and a new request, even over rows that did not change.

`--apply` sends a plan file only: the command writes nothing it did not read from one.
`--json` prints the operation's answer and nothing else; with `--from` and no `--apply`
it prints the request `--apply` would send.

Exit 0 when a preview was printed, when `--from` printed what it would send, and when
`--apply` changed every row or left it unchanged. Exit 1 when `--apply` answers a row
refused or failed, when the call is refused or does not answer, and when the flags or
the plan file are refused before a request.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import sys
import uuid
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from loom.cli_apply import APPLY_HINT, add_apply_flags
from loom.cli_curator import _line, _session, _session_options
from loom.errors import NETWORK_ERROR_CODE, BackendUnavailable

OP = "memory.apply"
ACTIONS = ("delete", "expire", "lock", "label", "demote")
# The operation's own bounds on a `keys` and a `rows` target.
MAX_KEYS = 500
MAX_ROWS = 1000
# The flag of each selecting predicate, in the order the help names them.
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
# The flags `--from` takes none of: what the plan file carries, and the preview's row
# cap and output file.
_FROM_THE_FILE = (
    "agent",
    "action",
    "reason",
    "limit",
    "out",
    "key",
    "query",
    "min_score",
    "user_id",
    "session_id",
    "expire_ttl_seconds",
    "expire_until",
    "spec",
    *(dest for _, dest, _ in _SELECTING),
    *(name for name, _ in _MARKS),
)
ONE_TARGET = "name one target: --key, the filter flags, or --query"
APPLY_NEEDS_FROM = (
    "--apply sends a plan file: preview with --out <file>, then run --from <file> --apply"
)
FROM_ALONE = (
    "--from takes the action, the identity, the reason and the rows from the file: name no other"
)
NO_VERSIONS = "this server's preview carries no versions: a plan cannot be written"
NO_ANSWER = (
    "the call did not answer; run the same command again: it sends the same request, "
    "and rows already changed are reported, not changed twice"
)
EMPTY_PLAN = "the plan holds no row: nothing to send"
# The preview sends its request, so it says what was not written, not what was not sent.
SAVE_HINT = "dry run: nothing was written; add --out <file> to save the plan"


def _limit(text: str) -> int:
    """`--limit`: the row cap of one call, inside the operation's bounds."""
    try:
        limit = int(text)
    except ValueError:
        limit = 0
    if not 1 <= limit <= 1000:
        raise argparse.ArgumentTypeError("takes a whole number from 1 to 1000")
    return limit


def _score(text: str) -> float:
    """`--min-score`: a similarity, inside the operation's bounds."""
    try:
        score = float(text)
    except ValueError:
        score = -1.0
    if not 0 <= score <= 1:
        raise argparse.ArgumentTypeError("takes a number from 0 to 1")
    return score


def _target_flags(apply: argparse.ArgumentParser) -> None:
    """The flags of the three kinds of target and the row cap."""
    apply.add_argument(
        "--key", action="append", metavar="MEMORY_KEY", help="this memory (repeat: at most 500)"
    )
    apply.add_argument("--query", metavar="TEXT", help="the memories a search for TEXT finds")
    apply.add_argument(
        "--min-score", type=_score, metavar="X", help="with --query: similarity at least X (0..1)"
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
        "--limit",
        type=_limit,
        metavar="N",
        help="at most N rows of a filter or a query (default 100)",
    )


def add_parser(sub: Any) -> None:
    summary = "preview one change over a set of memories to a plan file, or apply a plan file"
    p = sub.add_parser(
        "memory",
        help=summary,
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    commands = p.add_subparsers(dest="memory_command", required=True)
    apply = commands.add_parser(
        "apply",
        help=summary,
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    apply.add_argument("--namespace", required=True, help="the namespace that holds the memories")
    apply.add_argument("--agent", help="the agent whose memories to select")
    apply.add_argument("--action", choices=ACTIONS, help="what to do to each row")
    apply.add_argument("--reason", help="why; stored with a lock or an expiry")
    _target_flags(apply)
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
    apply.add_argument(
        "--out", metavar="FILE", help="also write the rows that would apply to FILE, as a plan"
    )
    apply.add_argument(
        "--from",
        dest="plan",
        metavar="FILE",
        help="the plan to apply (`-` reads standard input), in place of every flag it carries",
    )
    apply.add_argument("--json", action="store_true", help="print the operation's answer")
    add_apply_flags(
        apply,
        sends="with --from: send the plan's rows, each at its version",
        dry_run="ask the server which rows the target selects and write nothing; with "
        "--from, print what --apply would send and send nothing",
    )
    _session_options(apply)


def _target(args: argparse.Namespace) -> dict[str, Any]:
    """The one target the flags name; a command that names none, two kinds, or a
    narrowing flag with no selecting flag fails here, before a request."""
    given = {name: getattr(args, dest) for _, dest, name in _SELECTING}
    selected = {name: value for name, value in given.items() if value not in (None, [], "")}
    narrowing = {
        name: getattr(args, name) == "yes" for name, _ in _MARKS if getattr(args, name) is not None
    }
    kinds = (bool(args.key), bool(selected or narrowing), bool(args.query))
    if sum(kinds) != 1 or (narrowing and not selected):
        raise ValueError(ONE_TARGET)
    if args.min_score is not None and not args.query:
        raise ValueError("--min-score applies to --query")
    if args.key:
        if args.limit is not None:
            raise ValueError("--limit applies to the filter flags and --query")
        if len(args.key) > MAX_KEYS:
            raise ValueError(f"--key names at most {MAX_KEYS} memories")
        return {"keys": args.key}
    if args.query:
        scored = {} if args.min_score is None else {"min_score": args.min_score}
        return {"search": {"query": args.query, **scored}}
    return {"filter": {**selected, **narrowing}}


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
    """The dry run the preview form sends."""
    for flag in ("agent", "action", "reason"):
        if not getattr(args, flag):
            raise ValueError(f"a preview needs --{flag}")
    target = _target(args)
    out: dict[str, Any] = {
        "agent": args.agent,
        "target": target,
        "action": args.action,
        "reason": args.reason,
        "dry_run": True,
    }
    if "keys" not in target:
        out["limit"] = args.limit or 100
    block = _block(args)
    if block is not None:
        out[args.action] = block
    return out


def plan_text(
    args: argparse.Namespace, org: str, request: Mapping[str, Any], answer: Mapping[str, Any]
) -> tuple[str, int]:
    """The plan file of a preview and how many rows it holds: the head, then each row
    the preview answered as `would_apply`, in the answer's order, at its `version_text`.
    Raises ValueError when such a row carries none."""
    head: dict[str, Any] = {
        "plan": OP,
        # Drawn for each preview: the apply's idempotency key is the hash of the file, so
        # a second preview of rows that did not change is another request.
        "preview_id": uuid.uuid4().hex,
        "org": org,
        "namespace": args.namespace,
        "agent": request["agent"],
        "user_id": args.user_id or "-",
        "session_id": args.session_id or "-",
        "action": request["action"],
        "reason": request["reason"],
    }
    if request["action"] in request:
        head[request["action"]] = request[request["action"]]
    lines = [head]
    for row in answer.get("rows") or []:
        if not isinstance(row, Mapping) or row.get("status") != "would_apply":
            continue
        if not row.get("version_text"):
            raise ValueError(NO_VERSIONS)
        marks = {field: bool(row.get(field)) for field, _ in _MARKS}
        lines.append({"memory_key": row["memory_key"], "version": row["version_text"], **marks})
    text = "".join(json.dumps(line, ensure_ascii=False) + "\n" for line in lines)
    return text, len(lines) - 1


def _head(where: str, entry: Mapping[str, Any]) -> dict[str, Any]:
    """The fields of a plan's head line that are sent; raises ValueError that starts
    with `where` and says what the line lacks."""
    if entry.get("plan") != OP:
        raise ValueError(f'{where}: not a plan\'s head: it has no "plan": "{OP}"')
    required = ("org", "namespace", "agent", "action", "reason")
    for name in required:
        if not (isinstance(entry.get(name), str) and entry[name]):
            raise ValueError(f"{where}: the head has no `{name}`")
    head = {name: entry[name] for name in required}
    for name in ("user_id", "session_id"):
        value = entry.get(name, "-")
        if not isinstance(value, str):
            raise ValueError(f"{where}: the head's `{name}` is not text")
        head[name] = value or "-"
    action = head["action"]
    if action not in ACTIONS:
        raise ValueError(f"{where}: the head's action is not one of {', '.join(ACTIONS)}")
    if action != "delete":
        if not isinstance(entry.get(action), dict):
            raise ValueError(f"{where}: the head has no `{action}` block")
        head[action] = entry[action]
    return head


def read_plan(name: str, data: bytes) -> tuple[dict[str, Any], list[dict[str, str]]]:
    """The head and the rows of a plan file, each row {"memory_key", "version"}. Raises
    ValueError that names the file, and the line at fault, for a file that is not a
    plan or holds more rows than one call takes."""
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise ValueError(f"{name} is not UTF-8 text") from None
    head: dict[str, Any] | None = None
    rows: dict[str, str] = {}
    # A line ends at a line feed only: JSON takes U+0085, U+2028 and U+2029, where
    # `str.splitlines` also breaks, unescaped inside a key.
    for number, line in enumerate(text.split("\n"), start=1):
        if not line.strip():
            continue
        where = f"{name}, line {number}"
        try:
            entry = json.loads(line)
        except ValueError:
            entry = None
        if not isinstance(entry, dict):
            raise ValueError(f"{where}: not a JSON object")
        if head is None:
            head = _head(where, entry)
            continue
        key, version = entry.get("memory_key"), entry.get("version")
        if not (isinstance(key, str) and key):
            raise ValueError(f"{where}: a row needs a `memory_key` as text")
        if not (isinstance(version, str) and version.isascii() and version.isdigit()):
            raise ValueError(f"{where}: a row's `version` is decimal digits in a string")
        if key in rows:
            raise ValueError(f"{where}: its key is on an earlier line")
        rows[key] = version
    if head is None:
        raise ValueError(f"{name} has no head line")
    if len(rows) > MAX_ROWS:
        raise ValueError(f"{name} holds {len(rows)} rows: a plan holds at most {MAX_ROWS}")
    return head, [{"memory_key": key, "version": version} for key, version in rows.items()]


def plan_body(head: Mapping[str, Any], rows: list[dict[str, str]]) -> dict[str, Any]:
    """The one call of `--from FILE --apply`: the head's agent, action, block and reason
    over the file's rows."""
    out: dict[str, Any] = {
        "agent": head["agent"],
        "target": {"rows": rows},
        "action": head["action"],
        "reason": head["reason"],
        "dry_run": False,
    }
    if head["action"] in head:
        out[head["action"]] = head[head["action"]]
    return out


def _row_line(row: Mapping[str, Any]) -> str:
    """One row: its status, its key, its marks in brackets and why it was refused or
    failed. A key and a detail are their writer's text, printed on one line."""
    marks = [word for field, word in _MARKS if row.get(field)]
    line = f"  {_line(row.get('status'))} {_line(row.get('memory_key'))}"
    if marks:
        line += f" [{', '.join(marks)}]"
    return line + (f": {_line(row['detail'])}" if row.get("detail") else "")


def _row_lines(answer: Mapping[str, Any]) -> list[str]:
    return [_row_line(row) for row in answer.get("rows") or [] if isinstance(row, Mapping)]


def render(answer: Mapping[str, Any], limit: int) -> list[str]:
    """A preview's answer as lines: the totals, then each row."""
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
    return [head, *_row_lines(answer)]


def render_written(answer: Mapping[str, Any]) -> list[str]:
    """What an enforcing call did, as lines: each row, then the counts."""
    counts = (("applied", "applied"), ("refused", "refused"), ("unchanged", "noop"))
    did = ", ".join(f"{word} {_line(answer.get(field, 0))}" for word, field in counts)
    return [*_row_lines(answer), f"{did}, failed {_line(answer.get('failed', 0))}"]


def would_send(org: str, head: Mapping[str, Any], rows: list[dict[str, str]]) -> list[str]:
    """What `--from FILE --apply` would send, as lines; the head and the keys are the
    file's text, printed on one line each."""
    first = (
        f"would send: {_line(head['action'])} of {len(rows)} rows in "
        f"{_line(org)}/{_line(head['namespace'])} as agent {_line(head['agent'])} "
        f"(user {_line(head['user_id'])}, session {_line(head['session_id'])}); "
        f"reason: {_line(head['reason'])}"
    )
    return [first, *(f"  {_line(r['memory_key'])} @ {_line(r['version'])}" for r in rows)]


async def _preview(
    args: argparse.Namespace, base_url: str | None, request: dict[str, Any]
) -> tuple[dict[str, Any], str]:
    """The dry run's answer and the org it was sent under."""
    async with _session(args, base_url) as agent:
        answer: dict[str, Any] = await agent.call(
            OP, request, user_id=args.user_id, session_id=args.session_id
        )
        return answer, agent.org


def _run_preview(args: argparse.Namespace, base_url: str | None) -> int:
    """The preview form: one dry run, printed, and with `--out` saved as a plan."""
    if not args.dry_run:
        raise ValueError(APPLY_NEEDS_FROM)
    if args.out == "-":
        raise ValueError("--out takes a file name: the preview's lines go to standard output")
    request = body(args)
    answer, org = asyncio.run(_preview(args, base_url, request))
    lines = render(answer, request.get("limit", 0))
    if args.out is None:
        lines.append(SAVE_HINT)
    else:
        text, count = plan_text(args, org, request, answer)
        Path(args.out).write_bytes(text.encode("utf-8"))
        lines.append(f"wrote {count} rows to {_line(args.out)}")
        lines.append(
            "dry run: nothing was written; apply this plan with `loom memory apply "
            f"--namespace {_line(args.namespace)} --from {_line(args.out)} --apply`"
        )
    print(json.dumps(answer, indent=2, default=str) if args.json else "\n".join(lines))
    return 0


async def _apply(args: argparse.Namespace, base_url: str | None, name: str, data: bytes) -> int:
    """The apply form over a plan file's bytes: every check, then what would be sent or,
    with `--apply`, the one call and what it did."""
    head, rows = read_plan(name, data)
    async with _session(args, base_url) as agent:
        theirs, ours = (head["org"], head["namespace"]), (agent.org, args.namespace)
        if theirs != ours:
            raise ValueError(
                f"this plan is for {_line(theirs[0])}/{_line(theirs[1])}, "
                f"not {_line(ours[0])}/{_line(ours[1])}"
            )
        if not rows:
            # With --json, standard output holds JSON or nothing.
            print(EMPTY_PLAN, file=sys.stderr if args.json else sys.stdout)
            return 0
        request = plan_body(head, rows)
        if args.dry_run:
            if args.json:
                print(json.dumps(request, indent=2))
                print(APPLY_HINT, file=sys.stderr)
            else:
                print("\n".join([*would_send(agent.org, head, rows), APPLY_HINT]))
            return 0
        try:
            answer: dict[str, Any] = await agent.call(
                OP,
                request,
                user_id=head["user_id"],
                session_id=head["session_id"],
                # The same file is the same request; an edited file is another.
                idempotency_key=f"plan-{hashlib.sha256(data).hexdigest()}",
            )
        except BackendUnavailable as e:
            if e.code != NETWORK_ERROR_CODE:
                raise
            # The server may have changed rows: the rerun's answer says which.
            print(f"loom memory: {NO_ANSWER}", file=sys.stderr)
            raise
    lines = render_written(answer)
    print(json.dumps(answer, indent=2, default=str) if args.json else "\n".join(lines))
    return 1 if answer.get("refused") or answer.get("failed") else 0


def run(args: argparse.Namespace, base_url: str | None) -> int:
    """Run `loom memory apply`; a request that fails raises, as every command's does."""
    if args.plan is None:
        return _run_preview(args, base_url)
    if any(getattr(args, dest) not in (None, []) for dest in _FROM_THE_FILE):
        raise ValueError(FROM_ALONE)
    if args.plan == "-":
        name, data = "standard input", sys.stdin.buffer.read()
    else:
        name, data = args.plan, Path(args.plan).read_bytes()
    return asyncio.run(_apply(args, base_url, name, data))
