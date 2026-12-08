"""`loom history get` and `loom history list`: read what one memory key, or a whole
namespace, held at another time.

  loom history get deploy_window --namespace team --known-as-of 2030-01-01T09:00:00Z
  loom history get deploy_window --namespace team --as-of 2029-06-01
  loom history get deploy_window --namespace team --version 1893456000000000000
  loom history get 6f1c0c1e-5d0b-4d5e-9a57-2a1c8a3f7b11 --id --known-as-of 2030-01-01
  loom history get deploy_window --namespace team --as-of 2029-06-01 --json --fail-incomplete
  loom history list --namespace team --known-as-of 2030-01-01T09:00:00Z --prefix deploy/
  loom history list --namespace team --as-of 2029-06-01 --all --json --fail-incomplete

`--known-as-of` is a record time: the answer is what a read at that instant would have
returned. `--as-of` is a world time: the answer is what memory says held on that date.
Send both to ask what was believed at one about the other. `--version` names one
revision by its version stamp and takes neither. A time with no zone is read as UTC.
`--stated-only` makes an `--as-of` read count only versions whose writer stated a date.

The key is read under `--agent`, `--user-id` and `--session-id`; the default agent `*`
reads the key under whichever agent wrote it. With `--id` the argument is a memory id,
read with `memory.get_by_id`, and `--namespace` is not needed.

`loom history get` prints the coverage sentence first: which clock was read, whether
the answer is complete and what it leaves out. Then the verdict, and for a served
version its times and its text. `--json` prints the operation's answer instead.

`loom history list` lists the keys the namespace held then, in key order, with
`memory.list`: one line an entry (the key, when its version was recorded, what happened
to the key since, the start of its text) and the coverage sentence last. The default
lists the keys under no user and no session; `--user-id '*'` and `--session-id '*'`
list every user's and every session's. A page holds up to `--limit` keys; while the
list has not ended, the line before the coverage sentence gives the `--cursor` of the
next page, which is sent with the same times and filters. `--all` follows the cursor to
the end: every page reads the record time of the first, and each is printed as it
arrives, so a page the server refuses leaves those before it printed and the cursor to
resume from.
`--json` prints each page's answer on one line.

Exit 0 when the server answered for the time asked, whatever the verdict. Exit 1 when
the server refuses the call or its answer carries no coverage, which means it did not
answer for the time asked. Exit 2 when no time is named: `loom call memory.get` and
`loom call memory.list` read today's state. Exit 3 with `--fail-incomplete` when the
coverage of the answer, or of any page of a list, is not complete, or it carries none.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from collections.abc import Mapping
from typing import Any

from loom.cli_curator import _line, _session, _session_options
from loom.cli_skill import _text
from loom.errors import PastTimeNotAnswered

GET_OP = "memory.get"
GET_BY_ID_OP = "memory.get_by_id"
LIST_OP = "memory.list"
# The characters of an entry's text one line of `loom history list` shows.
_TEXT_CHARS = 80

# The item fields printed for a served version, in order, with their labels.
_TIMES = (
    ("recorded_at", "recorded"),
    ("superseded_at", "superseded"),
    ("valid_from", "holds from"),
    ("redacted_at", "redacted"),
)


def add_parser(sub: Any) -> None:
    p = sub.add_parser(
        "history",
        help="read what a memory key or a namespace held at another time, with what the "
        "answer covers",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    actions = p.add_subparsers(dest="action", required=True)
    get = actions.add_parser(
        "get",
        help="one key at a record time, about a world time, or at one version",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    get.add_argument("key", metavar="MEMORY_KEY", help="the key, or with --id the memory id")
    get.add_argument("--namespace", help="the key's namespace (not needed with --id)")
    get.add_argument("--agent", default="*", help="the agent the key is under (default: any)")
    get.add_argument("--user-id", help="the user the key is under (default: none)")
    get.add_argument("--session-id", help="the session the key is under (default: none)")
    get.add_argument("--id", action="store_true", help="MEMORY_KEY is a memory id")
    get.add_argument(
        "--version", type=int, metavar="STAMP", help="the revision with this version stamp"
    )
    _shared_options(get)
    listed = actions.add_parser(
        "list",
        help="the keys a namespace held at a record time or about a world time",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    listed.add_argument("--namespace", required=True, help="the namespace to list")
    listed.add_argument("--agent", default="*", help="only this agent's keys (default: any)")
    listed.add_argument(
        "--user-id",
        help="only this user's keys, or '*' for every user's (default: keys under no user)",
    )
    listed.add_argument(
        "--session-id",
        help="only this session's keys, or '*' for every session's "
        "(default: keys under no session)",
    )
    listed.add_argument("--prefix", help="only keys that start with this text")
    listed.add_argument("--type", dest="memory_type", help="only this memory type")
    listed.add_argument(
        "--tag", action="append", default=[], help="only entries with this tag (repeatable)"
    )
    listed.add_argument("--limit", type=int, default=100, help="keys a page (default: 100)")
    listed.add_argument("--cursor", help="the next-page cursor a previous page printed")
    listed.add_argument("--all", action="store_true", help="follow the cursor to the last page")
    _shared_options(listed)


def _shared_options(p: argparse.ArgumentParser) -> None:
    """The flags `get` and `list` share: the times, the output and the session."""
    p.add_argument(
        "--known-as-of", metavar="TIME", help="record time: answer as a read then would have"
    )
    p.add_argument("--as-of", metavar="TIME", help="world time: answer what held on that date")
    p.add_argument(
        "--stated-only",
        action="store_true",
        help="with --as-of, count only versions whose writer stated a date",
    )
    p.add_argument("--json", action="store_true", help="print the operation's answer")
    p.add_argument(
        "--fail-incomplete",
        action="store_true",
        help="exit 3 when the answer's coverage is not complete, or it carries none",
    )
    _session_options(p)


def request(args: argparse.Namespace) -> tuple[str, dict[str, Any]]:
    """The operation and its arguments for `loom history get`."""
    body: dict[str, Any] = {}
    if args.id:
        op = GET_BY_ID_OP
        body["memory_id"] = args.key
    else:
        op = GET_OP
        body.update(memory_key=args.key, agent=args.agent)
        if args.user_id:
            body["user_id"] = args.user_id
        if args.session_id:
            body["session_id"] = args.session_id
        if args.version is not None:
            body["version"] = args.version
    if args.known_as_of:
        body["known_as_of"] = args.known_as_of
    if args.as_of:
        body["as_of"] = args.as_of
    if args.stated_only:
        body["stated_dates_only"] = True
    return op, body


def _gap_lines(coverage: Mapping[str, Any]) -> list[str]:
    lines = []
    for gap in coverage.get("gaps") or []:
        count = f" ({gap['count']})" if gap.get("count") is not None else ""
        lines.append(f"  not covered: {_line(gap.get('reason'))}{count}")
    return lines


def render(answer: Mapping[str, Any]) -> str:
    """The answer as lines: the coverage sentence, each gap, the verdict, the served
    version's times and its text."""
    coverage = answer.get("coverage") or {}
    lines = [_line(coverage.get("summary") or ""), *_gap_lines(coverage)]
    verdict = str(answer.get("verdict") or "")
    head = f"verdict: {_line(verdict)}"
    if answer.get("version") is not None:
        head += f"  version {answer['version']}"
    if answer.get("since"):
        head += f"  since: {_line(answer['since'])}"
    if answer.get("status") and verdict == "withdrawn":
        head += f"  status: {_line(answer['status'])}"
    lines.append(head)
    for field, label in _TIMES:
        if answer.get(field):
            basis = f" ({_line(answer['valid_basis'])})" if field == "valid_from" else ""
            lines.append(f"  {label}: {_line(answer[field])}{basis}")
    if answer.get("redaction_reason"):
        lines.append(f"  redaction reason: {_line(answer['redaction_reason'])}")
    if answer.get("withheld"):
        lines.append(f"  text withheld: {_line(answer['withheld'])}")
    elif verdict == "value" and answer.get("value") is not None:
        value = answer["value"]
        text = value if isinstance(value, str) else json.dumps(value, default=str)
        lines += ["", _text(text)]
    return "\n".join(lines)


async def _read(args: argparse.Namespace, base_url: str | None) -> dict[str, Any]:
    op, body = request(args)
    args.namespace = args.namespace or ""
    async with _session(args, base_url) as agent:
        answer: dict[str, Any] = await agent.call(op, body)
        return answer


def list_request(args: argparse.Namespace, cursor: str | None) -> dict[str, Any]:
    """The arguments of one page of `loom history list`."""
    body: dict[str, Any] = {"agent": args.agent, "limit": args.limit}
    for name in ("user_id", "session_id", "prefix", "memory_type", "known_as_of", "as_of"):
        if getattr(args, name):
            body[name] = getattr(args, name)
    if args.tag:
        body["tags"] = list(args.tag)
    if args.stated_only:
        body["stated_dates_only"] = True
    if cursor:
        body["cursor"] = cursor
    return body


def render_entry(entry: Mapping[str, Any]) -> str:
    """One entry on one line: the key, when its version was recorded, what happened to
    the key since, and the start of its text or why it has none."""
    if entry.get("withheld"):
        text = f"(text withheld: {_line(entry['withheld'])})"
    elif entry.get("verdict") == "redacted":
        text = "(redacted)"
    elif entry.get("value") is None:
        text = "(no text listed)"
    else:
        value = entry["value"]
        whole = value if isinstance(value, str) else json.dumps(value, default=str)
        text = _line(whole[:_TEXT_CHARS]) + ("…" if len(whole) > _TEXT_CHARS else "")
    parts = (entry.get("memory_key"), entry.get("recorded_at") or "", entry.get("since") or "")
    return "  ".join((*(_line(part) for part in parts), text))


async def _list(args: argparse.Namespace, base_url: str | None) -> tuple[bool, str]:
    """Prints the page asked for, or with `--all` every page to the last, each as it
    arrives: its entries and its gaps, or with `--json` its answer on one line. Returns
    whether any page was incomplete, and the coverage sentence to end on: that of the
    last page that is not complete, else of the last page. Nothing is kept of a page
    once it is printed, and a page that fails leaves the cursor it was asked with."""
    incomplete, sentence = False, ""
    cursor = args.cursor
    async with _session(args, base_url) as agent:
        while True:
            try:
                page: dict[str, Any] = await agent.call(LIST_OP, list_request(args, cursor))
            except Exception:
                if cursor != args.cursor and not args.json:
                    print(f"more: --cursor {cursor}", flush=True)
                raise
            coverage = page["coverage"]
            cursor = page.get("next_cursor")
            more = bool(args.all and cursor)
            if args.json:
                print(json.dumps(page, default=str), flush=True)
            else:
                for entry in page.get("entries") or []:
                    print(render_entry(entry))
                if not coverage.get("complete"):
                    print("\n".join(_gap_lines(coverage)), flush=True)
                if cursor and not more:
                    print(f"more: --cursor {cursor}")
            if not coverage.get("complete"):
                incomplete, sentence = True, str(coverage.get("summary") or "")
            elif not incomplete:
                sentence = str(coverage.get("summary") or "")
            if not more:
                return incomplete, sentence


def _not_answered(action: str, fail_incomplete: bool) -> int:
    print(
        f"loom history {action}: the server's answer carries no coverage, so it is not an "
        "answer for the time asked (a server that does not read memory at another "
        "time answers today's state)",
        file=sys.stderr,
    )
    return 3 if fail_incomplete else 1


def run_list(args: argparse.Namespace, base_url: str | None) -> int:
    """Run `loom history list`."""
    if not args.known_as_of and not args.as_of:
        print(
            "loom history list: name a time with --known-as-of or --as-of "
            "(`loom call memory.list` reads today's state)",
            file=sys.stderr,
        )
        return 2
    try:
        incomplete, sentence = asyncio.run(_list(args, base_url))
    except PastTimeNotAnswered:
        return _not_answered("list", args.fail_incomplete)
    if not args.json:
        print(_line(sentence))
    return 3 if args.fail_incomplete and incomplete else 0


def run(args: argparse.Namespace, base_url: str | None) -> int:
    """Run `loom history get` or `loom history list`; a request the server refuses
    raises, as every command's does, and the caller exits 1."""
    if args.action == "list":
        return run_list(args, base_url)
    if args.version is None and not args.known_as_of and not args.as_of:
        print(
            "loom history get: name a time with --known-as-of, --as-of or --version "
            "(`loom call memory.get` reads today's state)",
            file=sys.stderr,
        )
        return 2
    if args.id and args.version is not None:
        print("loom history get: --version reads a key, not an id", file=sys.stderr)
        return 2
    if not args.id and not args.namespace:
        print("loom history get: --namespace is needed to read a key", file=sys.stderr)
        return 2
    try:
        answer = asyncio.run(_read(args, base_url))
    except PastTimeNotAnswered:
        return _not_answered("get", args.fail_incomplete)
    print(json.dumps(answer, indent=2, default=str) if args.json else render(answer))
    if args.fail_incomplete and not answer["coverage"].get("complete"):
        return 3
    return 0
