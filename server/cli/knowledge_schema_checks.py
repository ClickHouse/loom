"""`loom knowledge schema-checks list|run`: a namespace's schema checks over a running
server's `knowledge.schema_checks.list` and `knowledge.schema_checks.run` ops, as the
token's principal. `run --all` reads the list once and runs each listed target, one call
at a time in the list's order, and the command exits with the code of the worst outcome,
so a scheduler runs one line. The server holds every rule: the command skips, sorts and
filters nothing of the list, and keeps nothing between two runs."""

from __future__ import annotations

import argparse
import sys
import time
from typing import Any

from server.cli._client import NOT_SIGNED_IN, detail_line, post_op
from server.cli.knowledge_source import _common, _phrase, _principal

_LIST = "knowledge.schema_checks.list"
_RUN = "knowledge.schema_checks.run"

# The run op's client timeout (`client_timeout_s`). A test holds the two equal:
# importing the op here would load its handlers.
RUN_TIMEOUT_S = 135  # not a setting: the op declares it
# The seconds one command sleeps on refusals in total. A wait that does not fit in what
# is left is not taken, so a refusal every target meets costs this once, not once a target.
WAIT_BUDGET_S = 120  # not a setting: a bound on one command's own sleeps, not on serving

# The exit code of each word a target's line starts with; the command exits with the
# highest any target gave. 2 is a wrong command line and is given before any request.
_EXIT_STOPPED = 1
_EXIT = {"passed": 0, "unable": 3, "not_run": 4, "drift": 5}
# A refusal about the one target: the loop reports it and goes on.
_TARGET_REFUSALS = (409, 422)
# A refusal that names a wait in `detail.retry_after_s`.
_WAIT_STATUSES = (429, 503)

_sleep = time.sleep

_EXIT_CODES = (
    "Exit codes, the highest any check gave: 0 every check passed, or none is attached; "
    "1 the command stopped before the end; 2 a wrong command line or no token; 3 a check "
    "answered unable; 4 a check was not run; 5 a check answered drift."
)


def register_knowledge_schema_checks_cli(ksub: Any) -> None:
    p = ksub.add_parser("schema-checks", help="A namespace's schema checks, over a running server.")
    csub = p.add_subparsers(dest="schema_checks_command", required=True)
    p_list = csub.add_parser(
        "list",
        help="Print every schema check attached in the namespace with its state, then "
        "the count of each state (knowledge.schema_checks.list).",
    )
    _common(p_list, "The namespace whose schema checks are listed")
    p_list.add_argument(
        "--state",
        action="append",
        default=[],
        help="Only checks in this state, such as drift or never_run; repeatable",
    )
    p_list.set_defaults(func=_cmd_list)
    run_help = (
        "Run one target's schema check against its source, or with --all every "
        "check the namespace lists, one at a time (knowledge.schema_checks.run). " + _EXIT_CODES
    )
    # The description puts the exit codes on the command's own help page.
    p_run = csub.add_parser("run", help=run_help, description=run_help)
    _common(p_run, "The namespace whose schema checks are run")
    p_run.add_argument(
        "target_key",
        nargs="?",
        default=None,
        help="The memory key or the document's source_uri; needs --kind",
    )
    p_run.add_argument("--kind", default=None, help="The target's kind, such as memory or document")
    p_run.add_argument(
        "--agent", default=None, help="The agent of a memory target, as list prints it"
    )
    p_run.add_argument(
        "--all", action="store_true", help="Run every check the namespace lists, in its order"
    )
    p_run.set_defaults(func=_cmd_run)


def _line(text: object) -> str:
    """`text` on one terminal line: a key and a live type are another party's text, so
    a line break or a control character in one is shown escaped."""
    return "".join(c if c.isprintable() else repr(c)[1:-1] for c in str(text))


def _say(*fields: object, indent: str = "") -> None:
    """One tab-separated line on stdout, flushed so a scheduler's log follows the loop."""
    print(indent + "\t".join(_line(f) for f in fields), flush=True)


def _named_wait(status: int, out: dict[str, Any]) -> int | None:
    """The seconds a refusal names, at least 1; None for an answer that names none. It
    reads the status and the field, never the code: 503 has more than one code."""
    detail = out.get("detail")
    if status not in _WAIT_STATUSES or not isinstance(detail, dict):
        return None
    seconds = detail.get("retry_after_s")
    if isinstance(seconds, bool) or not isinstance(seconds, int):
        return None
    return max(1, seconds)


def _failure(op: str, status: int, out: dict[str, Any]) -> str:
    """`<op> → <what was answered>` for an answer that is not a 200."""
    if status == 0:
        return f"{op} → no Loom answer: {_line(out.get('detail', ''))}"
    # A refusal's message can quote the key it was sent.
    return f"{op} → {_line(_refusal(status, out))}"


def _refusal(status: int, out: dict[str, Any]) -> str:
    detail = out.get("detail")
    # A string detail is another server's page (a proxy's), never printed.
    return detail_line(status, _phrase(status), None if isinstance(detail, str) else detail)


class _Calls:
    """One command's calls: its server, its principal and the seconds it may still wait."""

    def __init__(self, args: argparse.Namespace, token: str, org: str) -> None:
        self._url = args.server_url
        self._token = token
        self._scope = {"org": org, "namespace": args.namespace}
        self._wait_left_s = WAIT_BUDGET_S

    def send(
        self, op: str, body: dict[str, Any], timeout: float | None = None
    ) -> tuple[int, dict[str, Any]]:
        """Send `op`. A refusal that names a wait that fits in the budget is waited out
        and the call sent once more; the second answer stands. A 401 to a call sent
        without a token prints `NOT_SIGNED_IN`, ahead of the caller's refusal line."""
        request = {**self._scope, **body}
        status, out = self._post(op, request, timeout)
        if status == 401 and not self._token:
            print(NOT_SIGNED_IN, file=sys.stderr)
        wait_s = _named_wait(status, out)
        if wait_s is None or wait_s > self._wait_left_s:
            return status, out
        self._wait_left_s -= wait_s
        _sleep(wait_s)
        return self._post(op, request, timeout)

    def _post(
        self, op: str, request: dict[str, Any], timeout: float | None
    ) -> tuple[int, dict[str, Any]]:
        # Only `run` passes a timeout; `list` keeps `post_op`'s.
        if timeout is None:
            return post_op(self._url, op, request, self._token)
        return post_op(self._url, op, request, self._token, timeout)

    def listed(self, states: list[str]) -> tuple[list[dict[str, Any]], dict[str, Any]] | None:
        """The list's items and counts as served, or None once the failure is printed."""
        status, out = self.send(_LIST, {"state": states} if states else {})
        items = out.get("items")
        if status == 200 and isinstance(items, list) and all(isinstance(i, dict) for i in items):
            counts = out.get("counts")
            return items, counts if isinstance(counts, dict) else {}
        if status == 200:
            # A 200 whose `items` is not a list of objects is not the op's answer.
            status, out = 0, {"detail": "the answer holds no list of checks"}
        print(_failure(_LIST, status, out), file=sys.stderr)
        return None


def _calls(args: argparse.Namespace) -> _Calls | None:
    principal = _principal(args)
    return None if principal is None else _Calls(args, *principal)


def _cmd_list(args: argparse.Namespace) -> int:
    calls = _calls(args)
    if calls is None:
        return 2
    answer = calls.listed(args.state)
    if answer is None:
        return _EXIT_STOPPED
    items, counts = answer
    for item in items:
        last = item.get("last_result") or {}
        _say(
            item.get("state", ""),
            item.get("target_kind", ""),
            item.get("target_key", ""),
            item.get("agent", ""),
            item.get("source", ""),
            last.get("checked_at") or "-",
        )
    by_state = counts.get("by_state") or {}
    _say(f"total {counts.get('total', '')}", *(f"{s} {n}" for s, n in by_state.items()))
    return 0


def _wrong_run(args: argparse.Namespace) -> str:
    """Why `run`'s flags do not name one target or every target; '' when they do."""
    if (args.target_key is None) != args.all:
        return "give a target key with --kind, or --all, and not both"
    if args.all and (args.kind is not None or args.agent is not None):
        return "--all runs every listed check: it takes no --kind and no --agent"
    if not args.all and args.kind is None:
        return "a target key needs --kind, such as --kind memory"
    return ""


def _run_target(calls: _Calls, target: dict[str, Any]) -> tuple[str, str]:
    """Run one target and print its line. The word the line starts with, and '' or, for
    an answer that is not about this target, what was answered: nothing is printed for
    it and the loop stops."""
    status, out = calls.send(_RUN, target, RUN_TIMEOUT_S)
    address = (target["target_kind"], target["target_key"], target.get("agent", "-"))
    about_target = status in _TARGET_REFUSALS or _named_wait(status, out) is not None
    if status != 200 and not about_target:
        return "", _failure(_RUN, status, out)
    if status != 200:
        _say("not_run", *address, _refusal(status, out))
        return "not_run", ""
    result = out.get("result")
    result = result if isinstance(result, dict) else {}
    outcome = result.get("outcome")
    if outcome == "passed":
        _say("passed", *address, result.get("ok_count", ""))
        return "passed", ""
    findings = result.get("findings")
    findings = findings if isinstance(findings, list) else []
    if outcome == "unable":
        _say("unable", *address, result.get("reason") or "")
    elif outcome == "drift":
        _say("drift", *address, len(findings))
    else:
        # An outcome this build does not know is printed as served and never passes.
        _say("not_run", *address, "" if outcome is None else outcome)
        return "not_run", ""
    for f in findings:
        if not isinstance(f, dict):
            continue
        name = f"{f.get('database', '')}.{f.get('table', '')}.{f.get('column', '')}"
        _say(f.get("finding", ""), name, f.get("expected", ""), f.get("live_type", ""), indent="  ")
    return str(outcome), ""


def _stopped(failure: str, target: dict[str, Any], later: int | None = None) -> None:
    """Print the answer that stopped the command, the target it stopped at and, for a
    loop, how many targets after it were never called."""
    kind, key = _line(target["target_kind"]), _line(target["target_key"])
    line = f"{failure}; stopped at {kind} {key} (agent {_line(target.get('agent', '-'))})"
    if later is not None:
        line += f", {later} target{'' if later == 1 else 's'} not called"
    print(line, file=sys.stderr)


def _run_all(calls: _Calls, namespace: str) -> int:
    answer = calls.listed([])
    if answer is None:
        return _EXIT_STOPPED
    items, _counts = answer
    if not items:
        _say(f"No schema check is attached in {namespace}.")
        return 0
    tally = dict.fromkeys(_EXIT, 0)
    code = 0
    for n, item in enumerate(items):
        target = {k: item.get(k, "") for k in ("target_kind", "target_key", "agent")}
        word, failure = _run_target(calls, target)
        if failure:
            _stopped(failure, target, len(items) - n - 1)
            code = max(code, _EXIT_STOPPED)
            break
        tally[word] += 1
        code = max(code, _EXIT[word])
    # The command's own calls, which nothing else records: the five after the first
    # sum to the number listed.
    unanswered = len(items) - sum(tally.values())
    words = (f"{word} {count}" for word, count in tally.items())
    _say(f"listed {len(items)}", *words, f"unanswered {unanswered}")
    return code


def _cmd_run(args: argparse.Namespace) -> int:
    wrong = _wrong_run(args)
    if wrong:
        print(wrong, file=sys.stderr)
        return 2
    calls = _calls(args)
    if calls is None:
        return 2
    if args.all:
        return _run_all(calls, args.namespace)
    target = {"target_kind": args.kind, "target_key": args.target_key}
    if args.agent is not None:
        target["agent"] = args.agent
    word, failure = _run_target(calls, target)
    if failure:
        _stopped(failure, target)
        return _EXIT_STOPPED
    return _EXIT[word]
