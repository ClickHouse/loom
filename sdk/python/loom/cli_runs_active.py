"""`loom runs` with no action: the active runs of the namespaces a person reads, with
their state, worktree, branch and checks; the runs of a pull request; a pane that polls
again until Ctrl-C; and the run `loom runs show` opens by its id, the start of its id or
its worktree."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import PurePath
from typing import TYPE_CHECKING, Any

from loom import _checkout
from loom.cli_docs import EXIT_FAILED, EXIT_NEGATIVE, Stop, _escaped, line, refuse_not_applied
from loom.cli_output import login_words, print_note_lines, print_notes, printed_command
from loom.cli_person import TEXT as PERSON_TEXT
from loom.cli_person import (
    _seconds,
    person_session,
    refused,
    require_op,
    table,
    terminal_width,
)
from loom.cli_run_words import (
    checks_text,
    person,
    short_home,
    short_run_ids,
    state_text,
    state_words,
)
from loom.errors import (
    AuthInsufficient,
    AuthInvalid,
    BackendUnavailable,
    LoomError,
    NotAppliedError,
    NotFound,
)
from loom.fleet import Fleet, read_fleet

if TYPE_CHECKING:
    from loom.agent import Agent

CMD = "runs"
OP = "run.active"
GET_OP = "run.get"
# The most runs one read lists.
LISTED = 200
CLOSED_STATES = ("completed", "failed", "cancelled")
# What `--state` takes: the states as the server names them, and the words a person
# types for them.
STATES: Mapping[str, tuple[str, ...]] = {
    "waiting": ("waiting_on_person",),
    "stuck": ("stuck",),
    "working": ("working",),
    "unknown": ("unknown",),
    "closed": CLOSED_STATES,
    "waiting_on_person": ("waiting_on_person",),
    **{state: (state,) for state in CLOSED_STATES},
}
# How long ago a closed run may have closed and still be listed: the dashboard's window
# for `--state closed`, the op's longest for a pull request's runs, and a day for the
# runs `show` matches the start of an id against.
CLOSED_WINDOW_S = 3600
PR_WINDOW_S = 2_592_000
SHOW_WINDOW_S = 86_400
# The largest pull request number the op takes.
PR_NUMBER_MAX = 2_147_483_647
# `--watch`: the seconds between polls by default, the fewest and the most; after
# failed polls the wait doubles up to BACKOFF_MAX_S, or `--interval` when it is longer.
INTERVAL_S, INTERVAL_MIN_S, INTERVAL_MAX_S = 10, 5, 3600
BACKOFF_MAX_S = 60
# The terminal width below which the CLIENT column is left out.
CLIENT_WIDTH = 100
# The fewest characters of a run id `show` matches as its start.
SHORTEST_ID = 4
# How many namespaces `show` reads a full run id in at once.
READ_AT_ONCE = 5
# Clears a terminal and puts the cursor at its top: a watched frame is drawn in place.
REDRAW = "\x1b[H\x1b[2J"
# Every sentence the command prints of its own, once.
TEXT: Mapping[str, str] = {
    "none": "No active runs in the namespaces you read.",
    "none_yours": "You have no active runs.",
    "none_match": "No active runs match these filters.",
    "others": "{n} {runs} by others {where}: --all shows them",
    "other_repos": "Other repositories",
    "details_hidden": "Details hidden",
    "more": "More runs match than the {n} read: --namespace, --repo or --state narrows them.",
    "unread": "Could not read {name}",
    "watching": "Loom runs at {at}, every {interval} s (Ctrl-C stops)",
    "unreachable": "Could not reach Loom at {at}; retrying in {wait} s",
    "unreachable_kept": (
        "Could not reach Loom at {at}; showing the list from {last}; retrying in {wait} s"
    ),
    "token_refused": "Loom refused the token; run {login}",
    "interval_alone": "--interval goes with --watch",
    "no_run_here": "No active run of yours in {dir}.",
    "ambiguous": "Pass more characters of the id.",
}


def _pr_number(text: str) -> int:
    value = int(text) if text.isascii() and text.isdecimal() else 0
    if not 1 <= value <= PR_NUMBER_MAX:
        raise argparse.ArgumentTypeError(f"a pull request number, got {text!r}")
    return value


def _interval(text: str) -> int:
    value = int(text) if text.isascii() and text.isdecimal() else 0
    if not INTERVAL_MIN_S <= value <= INTERVAL_MAX_S:
        raise argparse.ArgumentTypeError(
            f"seconds from {INTERVAL_MIN_S} to {INTERVAL_MAX_S}, got {text!r}"
        )
    return value


def add_options(p: argparse.ArgumentParser) -> None:
    """The options of `loom runs` with no action."""
    p.add_argument(
        "--repo",
        metavar="R",
        help="only the runs in this repository: owner/name, host/owner/name, a remote URL or "
        "a code namespace (with --pr, default: the checkout's origin)",
    )
    p.add_argument(
        "--state",
        action="append",
        choices=list(STATES),
        metavar="S",
        help="only the runs in this state, repeatable: waiting, stuck, working, unknown, "
        "closed (the runs closed in the last hour), or a state as the server names it",
    )
    p.add_argument(
        "--all", action="store_true", help="also list other people's runs, each with its person"
    )
    p.add_argument(
        "--pr",
        type=_pr_number,
        metavar="N",
        help="the runs linked to this pull request of the repository, open or merged, closed "
        "in the last 30 days included",
    )
    p.add_argument(
        "--watch",
        action="store_true",
        help="list again every --interval seconds until Ctrl-C, through a server out of reach",
    )
    p.add_argument(
        "--interval",
        type=_interval,
        metavar="SECONDS",
        help=f"with --watch: the seconds between polls, {INTERVAL_MIN_S} to {INTERVAL_MAX_S} "
        f"(default {INTERVAL_S})",
    )


@dataclass(frozen=True, slots=True)
class _Ask:
    """What a listing asks `run.active` for: the repository (`--repo`, or the checkout's
    for `--pr`), the states, and the pull request."""

    repo: str = ""
    states: tuple[str, ...] = ()
    pr: int = 0

    def body(self, fleet: Fleet) -> dict[str, Any]:
        """The keywords of `RunClient.active` for the listing of `fleet`. A closed state
        lists the runs closed in the last hour, and a pull request those of 30 days."""
        closed = any(state in CLOSED_STATES for state in self.states)
        within = PR_WINDOW_S if self.pr else CLOSED_WINDOW_S if closed else 0
        return {
            "namespaces": list(fleet.namespaces),
            "repos": [self.repo] if self.repo else None,
            "states": list(self.states) or None,
            "pr_number": self.pr,
            "closed_within_seconds": within,
            "limit": LISTED,
        }


@dataclass(slots=True)
class _Poll:
    """One listing, read as often as a watch asks. `start` checks that the server serves
    `run.active` and reads the fleet (`only`, `--namespace`, names it instead) once. A
    server that does not apply `my_repos` (one without presence) is asked without it
    from then on."""

    agent: Agent
    ask: _Ask
    only: Sequence[str] = ()
    fleet: Fleet | None = field(default=None, init=False)
    my_repos: bool = field(init=False)

    def __post_init__(self) -> None:
        # A pull request's runs carry no presence.
        self.my_repos = not self.ask.pr

    async def start(self) -> int | None:
        """2, said, when the server does not serve `run.active`; else None, the fleet
        read. Raises when the server could not be asked."""
        if (code := await require_op(self.agent, CMD, OP)) is not None:
            return code
        self.fleet = await read_fleet(self.agent, self.agent.namespace, only=self.only)
        if self.fleet.namespaces:
            # `run.active` reads its body's namespace beside `namespaces`: the fleet's
            # first, so it reads the fleet and no other.
            self.agent.namespace = self.fleet.namespaces[0]
        return None

    async def read(self) -> dict[str, Any]:
        fleet = self.fleet
        if fleet is None or not fleet.namespaces:
            # No namespace the rule keeps: nothing is read.
            return {"runs": [], "truncated": False, "namespaces_read": []}
        body = self.ask.body(fleet)
        if self.my_repos:
            try:
                return await self.agent.run.active(**body, my_repos=True)
            except NotAppliedError as e:
                if "my_repos" not in e.fields:
                    raise
                self.my_repos = False
        return await self.agent.run.active(**body)


def _clock() -> datetime:
    """Now, on this machine's clock and in its zone."""
    return datetime.now().astimezone()


async def _sleep(seconds: float) -> None:
    await asyncio.sleep(seconds)


def _usage(message: str) -> int:
    print(_escaped(f"loom {CMD}: {message}"), file=sys.stderr)
    return EXIT_FAILED


def _repo(args: argparse.Namespace) -> str | int:
    """The repository the listing names, never a URL `--repo` named, which can hold a
    credential: `--repo`, else for `--pr` the checkout's origin. The exit code of a usage
    error instead, for `--pr` with neither."""
    if args.repo:
        if canonical := _checkout.canonical_remote(args.repo):
            return canonical
        if "://" in args.repo or "@" in args.repo:
            # A URL that names no repository; its user info may be a credential.
            return _usage("--repo names no repository: owner/name, host/owner/name or a URL")
        return str(args.repo)
    if not args.pr:
        return ""
    checkout = _checkout.find()
    if checkout is not None and checkout.remote:
        return checkout.remote
    where = (
        "this checkout has no origin that names a repository"
        if checkout is not None
        else "this directory is not a checkout of a repository"
    )
    return _usage(f"pass --repo; {where}")


def run(args: argparse.Namespace, base_url: str | None) -> int:
    """Run `loom runs` with no action; its exit code."""
    if args.interval is not None and not args.watch:
        return _usage(TEXT["interval_alone"])
    repo = _repo(args)
    if isinstance(repo, int):
        return repo
    states = tuple(dict.fromkeys(s for given in args.state or () for s in STATES[given]))
    ask = _Ask(repo, states, args.pr or 0)
    try:
        return asyncio.run(_run(args, base_url, ask))
    except KeyboardInterrupt:
        return 0


async def _run(args: argparse.Namespace, base_url: str | None, ask: _Ask) -> int:
    # The session's namespace is the token's first: `--namespace` names what is read.
    session = argparse.Namespace(**{**vars(args), "namespace": None})
    try:
        async with person_session(session, base_url) as agent:
            poll = _Poll(agent, ask, args.namespace or ())
            if args.watch:
                return await _watch(args, poll)
            if (code := await poll.start()) is not None:
                return code
            answer = await poll.read()
    except NotAppliedError as e:
        return refuse_not_applied(e.fields, what="listed")
    except LoomError as e:
        return refused(CMD, e)
    if args.json:
        print(json.dumps(answer, indent=2, default=str))
        return 0
    fleet = poll.fleet or Fleet((), 0)
    for text in render(answer, fleet, args, now=_clock().timestamp(), width=terminal_width()):
        print(line(text))
    print_note_lines(_unread(answer, fleet))
    print_notes(answer)
    return 0


def _unread(answer: Mapping[str, Any], fleet: Fleet) -> list[str]:
    """A sentence for each namespace of the fleet the answer did not read."""
    if not fleet.namespaces:
        return []
    read = set(answer.get("namespaces_read") or ())
    return [_escaped(TEXT["unread"].format(name=ns)) for ns in fleet.namespaces if ns not in read]


# ---------------------------------------------------------------- the listing


def render(
    answer: Mapping[str, Any], fleet: Fleet, args: argparse.Namespace, *, now: float, width: int
) -> list[str]:
    """The listing: your runs (with `--all` or `--pr`, every run) grouped by repository,
    a table each, cut to `width` (0: never cut); without `--all`, how many runs of others
    each repository holds; then how many namespaces were read. One sentence when there
    is no run to list."""
    rows = [r for r in answer.get("runs") or [] if isinstance(r, Mapping)]
    every = bool(args.all or args.pr)
    listed = rows if every else [r for r in rows if r.get("own") is True]
    if not rows:
        if args.pr:
            lines = [PERSON_TEXT["no_readable_run"]]
        else:
            lines = [TEXT["none_match" if args.state or args.repo else "none"]]
    else:
        lines = _groups(listed, every=every, now=now, width=width) or [TEXT["none_yours"]]
        if not every:
            lines += _footers([r for r in rows if r.get("own") is not True])
        if answer.get("truncated"):
            lines.append(TEXT["more"].format(n=len(rows)))
    if note := fleet.note():
        lines.append(note)
    return lines


def _groups(rows: Sequence[Mapping[str, Any]], *, every: bool, now: float, width: int) -> list[str]:
    """`rows` by repository, in the order the server lists them: a line naming the
    repository, then its table; a blank line between two."""
    shorts = short_run_ids(str(r.get("run_id") or "") for r in rows)
    by_repo: dict[str, list[Mapping[str, Any]]] = {}
    for r in rows:
        by_repo.setdefault(str(r.get("repo") or ""), []).append(r)
    lines: list[str] = []
    for repo, group in by_repo.items():
        if lines:
            lines.append("")
        lines.append(_escaped(repo) if repo else TEXT["other_repos"])
        lines += _table(group, shorts, every=every, now=now, width=width)
    return lines


def _table(
    rows: Sequence[Mapping[str, Any]],
    shorts: Mapping[str, str],
    *,
    every: bool,
    now: float,
    width: int,
) -> list[str]:
    """One group's table. Below CLIENT_WIDTH columns CLIENT is left out; then CHECKS,
    BRANCH, WORKTREE and STATE are cut, in that order, STATE no shorter than the longest
    lead and "…", the words a person scans for."""
    header = ["RUN", *(["PERSON"] if every else []), "WORKTREE", "STATE", "CLIENT", "BRANCH"]
    header.append("CHECKS")
    at = {name: i for i, name in enumerate(header)}
    leads = [state_words(r, own=r.get("own") is True, now=now)[0] for r in rows]
    lead_floor = 1 + max(map(len, leads))
    return table(
        header,
        [_cells(r, shorts, every=every, now=now) for r in rows],
        width=width,
        drop={at["CLIENT"]: CLIENT_WIDTH},
        shrink=(at["CHECKS"], at["BRANCH"], at["WORKTREE"], (at["STATE"], lead_floor)),
    )


def _cells(
    row: Mapping[str, Any], shorts: Mapping[str, str], *, every: bool, now: float
) -> list[str]:
    own = row.get("own") is True
    if row.get("presence_only"):
        worktree = TEXT["details_hidden"]
    else:
        worktree = short_home(str(row["cwd"])) if own and row.get("cwd") else "-"
    checks = [c for c in row.get("checks") or [] if isinstance(c, Mapping)]
    cells = [
        shorts[str(row.get("run_id") or "")],
        *([person(str(row.get("actor") or ""), own=own) or "-"] if every else []),
        worktree,
        state_text(row, own=own, now=now),
        str(row.get("client") or "-"),
        str(row.get("branch") or "-"),
        checks_text(checks) or "-",
    ]
    return [_escaped(cell) for cell in cells]


def _footers(others: Sequence[Mapping[str, Any]]) -> list[str]:
    """How many runs of others each repository holds, in the order the server lists them."""
    counts = Counter(str(r.get("repo") or "") for r in others)
    return [
        _escaped(
            TEXT["others"].format(
                n=n,
                runs="run" if n == 1 else "runs",
                where=f"on {repo}" if repo else "on other repositories",
            )
        )
        for repo, n in counts.items()
    ]


# ---------------------------------------------------------------- --watch


def _passing(err: LoomError) -> bool:
    """Whether a poll's failure can pass by itself: no answer, a timeout, a 429 or a
    5xx. A refusal a retry cannot fix ends the watch."""
    return isinstance(err, BackendUnavailable) or err.status in (408, 429) or err.status >= 500


async def _watch(args: argparse.Namespace, poll: _Poll) -> int:
    """Poll every `--interval` seconds and draw each listing until Ctrl-C. A poll that
    fails, the first one's check of the server and read of the fleet included, keeps the
    last listing and says so; the wait doubles after each failure in a row and is
    `--interval` again after the next listing."""
    interval = args.interval or INTERVAL_S
    wait, kept, kept_at = interval, None, ""
    while True:
        at = _clock()
        try:
            if poll.fleet is None and (code := await poll.start()) is not None:
                return code
            answer = await poll.read()
        except NotAppliedError as e:
            return refuse_not_applied(e.fields, what="listed")
        except LoomError as e:
            if not _passing(e):
                return _watch_refused(args, e)
            wait = min(wait * 2, max(BACKOFF_MAX_S, interval))
            _failed_frame(args, e, at, kept, kept_at, wait)
        else:
            wait = interval
            fleet = poll.fleet or Fleet((), 0)
            kept = render(answer, fleet, args, now=at.timestamp(), width=terminal_width())
            kept_at = f"{at:%H:%M:%S}"
            _frame(args, answer, kept, at, interval)
        sys.stdout.flush()
        await _sleep(wait)


def _watch_refused(args: argparse.Namespace, err: LoomError) -> int:
    """End a watch on a refusal a retry cannot fix; 2."""
    if isinstance(err, (AuthInvalid, AuthInsufficient)) or err.status in (401, 403):
        login = printed_command(["loom", "login"], login_words(args))
        print(f"loom {CMD}: {TEXT['token_refused'].format(login=login)}", file=sys.stderr)
        return EXIT_FAILED
    return refused(CMD, err)


def _frame(
    args: argparse.Namespace, answer: Mapping[str, Any], lines: list[str], at: datetime, every: int
) -> None:
    """One listing: with `--json` the answer on one line; on a terminal drawn in place
    under the status line; piped, after a line with its time. Then, on standard error,
    what the server did not apply or could not read."""
    if args.json:
        print(json.dumps(answer, separators=(",", ":"), default=str))
        return
    if sys.stdout.isatty():
        status = TEXT["watching"].format(at=f"{at:%H:%M:%S}", interval=every)
        print(REDRAW + status)
    else:
        print(f"--- {at:%H:%M:%S}")
    for text in lines:
        print(line(text))
    sys.stdout.flush()
    print_notes(answer)


def _failed_frame(
    args: argparse.Namespace,
    err: LoomError,
    at: datetime,
    kept: list[str] | None,
    kept_at: str,
    wait: int,
) -> None:
    """A poll that failed: with `--json` the error on one line; on a terminal the last
    listing drawn again under the sentence; piped, the sentence after `---`."""
    if args.json:
        message = str(err.detail.get("message") or err)
        when = at.astimezone(UTC).isoformat()
        print(json.dumps({"error": message, "at": when, "retry_in_s": wait}))
        return
    now = f"{at:%H:%M:%S}"
    if kept is None:
        said = TEXT["unreachable"].format(at=now, wait=wait)
    else:
        said = TEXT["unreachable_kept"].format(at=now, last=kept_at, wait=wait)
    if not sys.stdout.isatty():
        print(f"--- {said}")
        return
    print(REDRAW + said)
    for text in kept or ():
        print(line(text))


# ---------------------------------------------------------------- the run `show` opens


async def resolve_run(
    agent: Agent, fleet: Fleet, ref: str, order: Sequence[str]
) -> tuple[str, dict[str, Any]] | None:
    """The namespace and the `run.get` answer of the run `ref` names; None when no run
    the caller reads has that id. `.` or a directory names your active run there; a
    value of SHORTEST_ID characters or more, the one run of the fleet, active or closed
    in the last day, whose id starts with it; any other value, the run with that id in
    the first namespace of `order` that holds one. Raises `Stop` after saying why there is
    none: 1 for no run of yours in the directory, 2 for a start that names several or a
    server that does not serve `run.active` for a directory."""
    served = (await agent.capabilities()).has(OP)
    if (directory := directory_of(ref)) is not None:
        if not served:
            print(_escaped(PERSON_TEXT["not_served"].format(cmd=CMD, op=OP)), file=sys.stderr)
            raise Stop(EXIT_FAILED)
        return await _get(agent, *await _run_here(agent, fleet, directory))
    if len(ref) >= SHORTEST_ID and served and fleet.namespaces:
        if (hit := await _starting(agent, fleet, ref)) is not None:
            return await _get(agent, *hit)
    for at in range(0, len(order), READ_AT_ONCE):
        reads = [_get(agent, ns, ref, missing=True) for ns in order[at : at + READ_AT_ONCE]]
        if found := next((hit for hit in await asyncio.gather(*reads) if hit), None):
            return found
    return None


async def _get(
    agent: Agent, namespace: str, run_id: str, *, missing: bool = False
) -> tuple[str, dict[str, Any]] | None:
    """`run.get` of the run in `namespace`, None when it holds none. With `missing`, a
    namespace the caller cannot read holds none too."""
    try:
        answer: dict[str, Any] = await agent.call(
            GET_OP, {"namespace": namespace, "run_id": run_id}
        )
    except (AuthInsufficient, NotFound):
        if not missing:
            raise
        return None
    found = answer.get("found") and isinstance(answer.get("run"), Mapping)
    return (namespace, answer) if found else None


def directory_of(ref: str) -> PurePath | None:
    """The real path of the directory `ref` names, `.` or another; None for a run id."""
    if ref == "." or os.path.isdir(ref):
        return PurePath(os.path.realpath(ref))
    return None


async def _run_here(agent: Agent, fleet: Fleet, directory: PurePath) -> tuple[str, str]:
    """The namespace and id of your active run whose worktree is `directory` or the
    nearest directory above it. `Stop(1)` for none."""
    answer = await agent.run.active(namespaces=list(fleet.namespaces), mine=True, limit=LISTED)
    found = run_at([r for r in answer.get("runs") or [] if isinstance(r, Mapping)], directory)
    if found is None:
        print(_escaped(TEXT["no_run_here"].format(dir=short_home(str(directory)))), file=sys.stderr)
        raise Stop(EXIT_NEGATIVE)
    return found


def run_at(rows: Sequence[Mapping[str, Any]], directory: PurePath) -> tuple[str, str] | None:
    """The namespace and id of the run of yours among `rows` whose worktree is `directory`
    or the nearest directory above it, the most recently active of several there; None
    for none. Worktrees are compared part by part: ~/wt/api holds ~/wt/api/server, never
    ~/wt/api-2."""
    # (the worktree's depth, the last activity) of the best run so far, and the run.
    best: tuple[tuple[int, float], tuple[str, str]] | None = None
    for row in rows:
        if row.get("own") is not True or not row.get("cwd"):
            continue
        worktree = PurePath(os.path.realpath(str(row["cwd"])))
        if not directory.is_relative_to(worktree):
            continue
        rank = (len(worktree.parts), _seconds(row.get("last_activity_at")) or 0.0)
        if best is None or rank > best[0]:
            best = rank, (str(row["namespace"]), str(row["run_id"]))
    return None if best is None else best[1]


async def _starting(agent: Agent, fleet: Fleet, ref: str) -> tuple[str, str] | None:
    """The namespace and id of the one run of the fleet, active or closed in the last day,
    whose id is `ref` or starts with it; None for none. Runs you see only the presence of
    are left out: they cannot be opened. `Stop(2)` after naming them when several match."""
    answer = await agent.run.active(
        namespaces=list(fleet.namespaces), closed_within_seconds=SHOW_WINDOW_S, limit=LISTED
    )
    rows = [
        r for r in answer.get("runs") or [] if isinstance(r, Mapping) and not r.get("presence_only")
    ]
    exact = [r for r in rows if r.get("run_id") == ref]
    found = exact or [r for r in rows if str(r.get("run_id") or "").startswith(ref)]
    if len(found) == 1:
        return str(found[0]["namespace"]), str(found[0]["run_id"])
    if not found:
        return None
    now = _clock().timestamp()
    shorts = short_run_ids(str(r["run_id"]) for r in found)
    matches = [
        [shorts[str(r["run_id"])], state_text(r, own=r.get("own") is True, now=now)]
        + [str(r.get("branch") or "-")]
        for r in found
    ]
    for text in table(("RUN", "STATE", "BRANCH"), [list(map(_escaped, m)) for m in matches]):
        print(text, file=sys.stderr)
    print(TEXT["ambiguous"], file=sys.stderr)
    raise Stop(EXIT_FAILED)
