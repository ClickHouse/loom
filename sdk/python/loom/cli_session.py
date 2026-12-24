"""`loom session`: what a coding session cost and which memories it was served.

  loom session show
  loom session show 7f3a2c1e-5b0d-4e8f-9a61-2d7c40b19e55
  loom session show --cost
  loom session show --memory --json
  loom session list
  loom session list --namespace team --branch feat/oauth --limit 50

`show ID` prints one session. Without an ID it prints your latest session of the
repository the checkout's origin names: the latest on the checkout's branch, else the
latest on any branch.

It prints the cost in dollars and in input, output and embedding tokens: the agent's own
model, Loom's requests, and the work Loom did afterwards on what the session saved.
`estimate` marks a line that is partly estimated: a share of a batch, or a call whose
provider reported no usage. The total says `partial:` and why when it leaves something out,
and there is none when the client reports no turns. Then one line for each answer that
served a memory: the local time, what began it, how many memories it held and the first two
of their keys, each with `(used)`, `(likely used)` or `(misled)` where the session said so.
The last line counts the recalls the client considered and did not make. `--cost` prints the
cost alone and `--memory` the memories. The second line says when the session has more than
the server reads for one receipt.

`list` prints your sessions of the last 30 days, latest first, with the id `show` takes.
With `--namespace` it lists the sessions of that namespace: everyone's where you
administer it, your own elsewhere. `--branch` keeps the sessions of one branch. A session
whose client began no run is not listed; `show` prints it by its id.

`--json` prints the server's answer, with every page of a session's reads in one. What the
server did not apply or could not read is printed on standard error; `--json` holds it.

Exit 0 for an answer, an empty list included. Exit 1 when you see no such session, when no
session of yours is recorded for the repository, and when the server refuses the request
or does not serve session receipts. Exit 2 for a usage error, for `show` without an ID
outside a checkout with a remote, and with no stored session and no `--org`.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from collections.abc import Mapping
from datetime import datetime
from typing import Any

from loom import _checkout
from loom.cli_curator import _line, _plural, _session, _session_options
from loom.cli_output import (
    op_not_served,
    print_notes,
    printed_command,
    session_words,
    sign_in,
    utc_minute,
)
from loom.cli_person import table
from loom.cli_worklist import _between
from loom.errors import NotFound
from loom.session_words import (
    CLIENT_LABELS,
    KEPT_SINCE,
    NOTHING_SERVED,
    OUTCOME_WORDS,
    PARTIAL_WORDS,
    RECEIPTS_OFF,
    SESSION_CLIENT,
    SESSIONLESS,
    SILENT_OTHER,
    SILENT_RUNNING,
    SILENT_WORDS,
    STARTS_BEFORE,
    TRIGGER_WORDS,
    TRUNCATED,
    compact,
    display_cents,
    dollars,
)

RECEIPT_OP = "session.receipt"
LIST_OP = "session.list"
# The most reads one page of `session.receipt` holds, and the pages that hold the most
# memories one receipt reads (5,000).
PAGE_READS = 1000
PAGES_MAX = 5
# The furthest back `session.receipt` reads.
LONGEST_HOURS = 4320
# The most memory keys a step's line names.
KEYS_SHOWN = 2
_LIST_HEADER = ("SESSION", "CLIENT", "LAST ACTIVITY", "REPO @ BRANCH", "MEMORIES")
# What it was, its dollars, then its input, output and embedding tokens.
_COST_ROW = "{:<17}{:>13}{:>8}{:>9}{:>9}"


def add_parser(sub: Any) -> None:
    p = sub.add_parser(
        "session",
        help="print what one coding session cost and which memories it was served",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    actions = p.add_subparsers(dest="action", required=True)

    text = "print one session: what it cost and which memories it was served"
    show = actions.add_parser("show", help=text, description=text)
    show.set_defaults(namespace="")
    show.add_argument(
        "session_id",
        nargs="?",
        metavar="ID",
        help="the session (default: your latest in this checkout's repository)",
    )
    part = show.add_mutually_exclusive_group()
    part.add_argument("--cost", action="store_true", help="print what it cost alone")
    part.add_argument("--memory", action="store_true", help="print what it was served alone")

    text = "list your sessions, latest first"
    listing = actions.add_parser("list", help=text, description=text)
    listing.add_argument(
        "--namespace",
        default="",
        metavar="NS",
        help="this namespace's sessions: everyone's where you administer it",
    )
    listing.add_argument("--branch", default="", metavar="B", help="one branch's sessions")
    listing.add_argument(
        "--limit",
        type=_between(1, 100),
        default=20,
        metavar="N",
        help="at most N, 1 to 100 (default 20)",
    )
    for action in (show, listing):
        action.add_argument("--json", action="store_true", help="print the server's answer")
        _session_options(action)


def _head(answer: Mapping[str, Any]) -> str:
    """Which session: the start of its id, its client, how long it ran and where."""
    session = answer["session_id"]
    parts = [
        f"Session {session[:4]}…" if len(session) > 4 else f"Session {session}",
        CLIENT_LABELS.get(answer["client"], answer["client"]),
        _duration(answer["first_ts"], answer["last_ts"]),
        " @ ".join(filter(None, (answer["repo"], answer["branch"]))),
    ]
    return _line(" · ".join(filter(None, parts)))


def _duration(first: str | None, last: str | None) -> str:
    """The time between two times of an answer: `2h 14m`, `14m`; '' without both."""
    if not first or not last:
        return ""
    ran = datetime.fromisoformat(last) - datetime.fromisoformat(first)
    hours, minutes = divmod(int(ran.total_seconds()) // 60, 60)
    return f"{hours}h {minutes}m" if hours else f"{minutes}m" if minutes else "under 1m"


def _cost_row(name: str, line: Mapping[str, Any], cents: int, note: str) -> str:
    tokens = (line["input_tokens"], line["output_tokens"], line["embedding_tokens"])
    row = _COST_ROW.format(f"  {name}", dollars(line["usd"], cents), *map(compact, tokens))
    return f"{row}   {note}" if note else row


def _cost_lines(cost: Mapping[str, Any] | None) -> list[str]:
    """The table of the three lines and their total; without a total, when the client
    reports no turns, why it is missing."""
    if cost is None:
        return ["Cost could not be read."]
    named = [
        (name, cost[field])
        for name, field in (
            ("Agent model", "agent_model"),
            ("Loom requests", "loom_requests"),
            ("Loom background", "loom_background"),
        )
        if cost[field] is not None
    ]
    cents, sum_cents = display_cents([line["usd"] for _, line in named])
    lines = [
        _cost_row(name, line, shown, "estimate" if line["estimated"] else "")
        for (name, line), shown in zip(named, cents, strict=True)
    ]
    why = ", ".join(PARTIAL_WORDS.get(reason, reason) for reason in cost["partial"])
    partial = f"partial: {_line(why)}" if why else ""
    header = _COST_ROW.format("Cost", "USD", "input", "output", "embed")
    if cost["total"] is None:
        absent = _COST_ROW.format("  Agent model", "not reported", "", "", "").rstrip()
        return [header, absent, *lines, f"  {partial}"]
    return [header, *lines, _cost_row("Total", cost["total"], sum_cents, partial)]


def _step_lines(answer: Mapping[str, Any]) -> list[str]:
    """One line a read, its columns aligned; the day before the time in a session that
    spans two."""
    reads = answer["reads"]
    at = [datetime.fromisoformat(read["ts"]).astimezone() for read in reads]
    ends = [datetime.fromisoformat(answer[end]).astimezone() for end in ("first_ts", "last_ts")]
    clock = "%H:%M" if ends[0].date() == ends[1].date() else "%m-%d %H:%M"
    words = [TRIGGER_WORDS.get(read["trigger"], TRIGGER_WORDS["unknown"]) for read in reads]
    counts = [str(len(read["items"])) for read in reads]
    word_width, count_width = max(map(len, words)), max(map(len, counts))
    return [
        f"  {when.strftime(clock)}  {word:<{word_width}}   {count:>{count_width}}   "
        f"{_keys(read['items'])}"
        for when, word, count, read in zip(at, words, counts, reads, strict=True)
    ]


def _keys(items: list[Mapping[str, Any]]) -> str:
    """The first `KEYS_SHOWN` keys, each with what the session said of it."""
    shown = [_line(item["memory_key"]) + _outcome(item) for item in items[:KEYS_SHOWN]]
    return ", ".join(shown) + (" …" if len(items) > KEYS_SHOWN else "")


def _outcome(item: Mapping[str, Any]) -> str:
    for field in ("misled", "used", "likely_used"):
        if item[field]:
            return f" ({OUTCOME_WORDS[field]})"
    return ""


def _memory_lines(answer: Mapping[str, Any]) -> list[str]:
    """What the server could not keep or read, then the counts and the steps."""
    reads, totals, coverage = answer["reads"], answer["totals"], answer["coverage"]
    if reads is None:
        return ["Memory steps could not be read."]
    lines = []
    if not coverage["receipts_on"]:
        lines.append(RECEIPTS_OFF)
    if coverage["kept_since"]:
        day = datetime.fromisoformat(coverage["kept_since"])
        lines.append(KEPT_SINCE.format(day=f"{day.day} {day:%B}"))
    if coverage["starts_before"]:
        lines.append(STARTS_BEFORE)
    if answer["client"] != SESSION_CLIENT:
        lines.append(SESSIONLESS)
    if not reads:
        # Each line above, and `render`'s for a cut receipt, says why a read may be missing.
        return lines if lines or coverage["truncated"] else [NOTHING_SERVED]
    counts = [f"{words} {totals[field]}" for field, words in OUTCOME_WORDS.items()]
    served = f"Memory served: {totals['memories']} in {_plural(totals['reads'], 'read')}"
    return [*lines, " · ".join([served, *counts]), *_step_lines(answer)]


def _silent_lines(answer: Mapping[str, Any]) -> list[str]:
    """How often the client considered a recall and made none, the most frequent reason
    first; nothing when it did not count them or never stayed silent."""
    if answer["running"]:
        return [SILENT_RUNNING]
    silent = answer["silent"]
    if not answer["silent_known"] or not silent["total"]:
        return []
    counts = dict.fromkeys((*SILENT_WORDS.values(), SILENT_OTHER), 0)
    for reason, n in silent["by_reason"].items():
        counts[SILENT_WORDS.get(reason, SILENT_OTHER)] += n
    # The sort keeps the order of the words between equal counts.
    ordered = sorted(counts.items(), key=lambda part: -part[1])
    reasons = ", ".join(f"{n} {words}" for words, n in ordered if n)
    return [f"Silent {_plural(silent['total'], 'time')}: {reasons}"]


def render(answer: Mapping[str, Any], *, cost: bool = True, memory: bool = True) -> str:
    """One session as text: which it is and whether it was read whole, then what it `cost`
    and what `memory` it was served."""
    lines = [_head(answer)]
    if answer["coverage"]["truncated"]:
        # A run or namespace left out takes its spend with it, and `partial` does not say so.
        lines.append(TRUNCATED)
    if cost:
        lines += _cost_lines(answer["cost"])
    if memory:
        lines += [*_memory_lines(answer), *_silent_lines(answer)]
    return "\n".join(lines)


def render_list(answer: Mapping[str, Any]) -> str:
    """One line a session, whose id is whole; under them, whether more match."""
    rows = [
        (
            _line(row["session_id"]),
            _line(CLIENT_LABELS.get(row["client"], row["client"]) or "-"),
            utc_minute(row["last_ts"]),
            _line(" @ ".join(filter(None, (row["repo"], row["branch"]))) or "-"),
            str(row["memories_served"]).rjust(len(_LIST_HEADER[-1])),
        )
        for row in answer["sessions"]
    ]
    if not rows:
        return "No session matches."
    lines = table(_LIST_HEADER, rows)
    if answer["next_cursor"]:
        lines.append("More sessions match; raise --limit (at most 100) or name a --branch.")
    return "\n".join(lines)


def _here() -> tuple[str, str]:
    """The repository of the checkout the command runs in, as every command sends it, and
    its branch ('' for a detached HEAD); ('', '') when there is no repository to name."""
    checkout = _checkout.find()
    if checkout is None:
        return "", ""
    try:
        repo = _checkout.checkout_sent(checkout)
    except ValueError:
        return "", ""
    return repo, "" if checkout.branch == "HEAD" else checkout.branch


async def _latest(agent: Any, repo: str, branch: str) -> tuple[str, list[dict[str, Any]]]:
    """The caller's latest session of `repo`, on `branch` before any other, '' for none;
    and the answers read to find it."""
    answers = []
    for on in dict.fromkeys((branch, "")):
        answers.append(await agent.call(LIST_OP, {"repo": repo, "branch": on, "limit": 1}))
        if rows := answers[-1]["sessions"]:
            return rows[0]["session_id"], answers
    return "", answers


async def _receipt(agent: Any, session_id: str, include: list[str]) -> dict[str, Any]:
    """The session's receipt with every page of its reads."""
    body = {"session_id": session_id, "include": include, "limit": PAGE_READS}
    page: dict[str, Any] = await agent.call(RECEIPT_OP, body)
    if page["empty_reason"]:
        # A session whose client began no run is found only inside the hours asked for.
        body["since_hours"] = LONGEST_HOURS
        page = await agent.call(RECEIPT_OP, body)
    pages = [page]
    while pages[-1]["next_cursor"] and len(pages) < PAGES_MAX:
        pages.append(await agent.call(RECEIPT_OP, {**body, "cursor": pages[-1]["next_cursor"]}))
    steps = [p["reads"] for p in pages]
    # A page that could not be read leaves a hole, so the steps as a whole were not.
    lost = None in steps
    degraded = dict.fromkeys(note for p in pages for note in p.get("degraded") or [])
    return {
        **page,
        "reads": None if lost else [read for part in steps for read in part],
        "totals": None if lost else page["totals"],
        "next_cursor": pages[-1]["next_cursor"],
        **({"degraded": list(degraded)} if degraded else {}),
    }


async def _show(agent: Any, args: argparse.Namespace, repo: str, branch: str) -> int:
    session_id: str | None = args.session_id
    looked: list[dict[str, Any]] = []
    if session_id is None:
        session_id, looked = await _latest(agent, repo, branch)
        if not session_id:
            print("No session of yours is recorded for this repository.", file=sys.stderr)
            print_notes(*looked)
            return 1
    include = ["cost"] if args.cost else ["reads"] if args.memory else ["cost", "reads"]
    answer = await _receipt(agent, session_id, include)
    if args.json:
        print(json.dumps(answer, indent=2, default=str))
    elif not answer["empty_reason"]:
        print(render(answer, cost="cost" in include, memory="reads" in include))
    if answer["empty_reason"]:
        print("No such session.", file=sys.stderr)
    # The answer printed as JSON holds its own notes; those of the look-up are in none.
    print_notes(*looked, *([] if args.json else [answer]))
    return 1 if answer["empty_reason"] else 0


async def _list(agent: Any, args: argparse.Namespace) -> int:
    answer = await agent.call(LIST_OP, {"branch": args.branch, "limit": args.limit})
    print(json.dumps(answer, indent=2, default=str) if args.json else render_list(answer))
    if not args.json:
        print_notes(answer)
    return 0


async def _run(args: argparse.Namespace, base_url: str | None, repo: str, branch: str) -> int:
    async with _session(args, base_url) as agent:
        if not args.org and not agent.transport.has_credential:
            hint = f"not signed in; {sign_in(args)}, or pass --org"
            print(f"loom session {args.action}: {hint}", file=sys.stderr)
            return 2
        if args.action == "list":
            return await _list(agent, args)
        return await _show(agent, args, repo, branch)


def run(args: argparse.Namespace, base_url: str | None) -> int:
    """Run `loom session`; a request the server refuses raises, as every command's does,
    and exits 1."""
    repo = branch = ""
    if args.action == "show" and args.session_id is None:
        repo, branch = _here()
        if not repo:
            listing = printed_command(["loom", "session", "list"], session_words(args))
            print(
                f"loom session show: not in a checkout with a remote; name a session ({listing})",
                file=sys.stderr,
            )
            return 2
    try:
        return asyncio.run(_run(args, base_url, repo, branch))
    except NotFound as e:
        if not op_not_served(e):
            raise
        print(
            f"loom session {args.action}: this server has no session receipts yet", file=sys.stderr
        )
        return 1
