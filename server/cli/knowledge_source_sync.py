"""`loom knowledge source sync-now --qualify` and `--retry`, and the contract and sync
health lines `loom knowledge source list` prints on standard error.

`--qualify` asks the worker of a source assigned to a worker subject to qualify its spec,
or with `--profile-digest` a revision of it mounted beside the assigned one, then reads
`knowledge.source.inspect` every `QUALIFY_POLL_S` seconds, and once more at the end of
the wait, until the report lands and prints each declared capability word proven or
failed, the link pattern's fixture check and, for a revision, whether `assign
--profile-digest` would approve it. A native kind, whose words its release proves, is
answered from the first read and nothing is asked. `--retry` re-queues the items given up
with the failure classes it names and prints how many. The server, the token and every
refusal are `server.cli.knowledge_source`'s: `_ask`, or `_send` and `_refuse` for a read
of the wait."""

from __future__ import annotations

import argparse
import functools
import json
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from typing import Any, Final, get_args

from server.cli._client import (
    _shown,
    option,
    print_notes,
    printed_command,
    refuse_unapplied,
    session_words,
    unapplied,
)
from server.cli.knowledge_source import (
    _answer_time,
    _ask,
    _control_refusal,
    _minute,
    _refuse,
    _send,
    _show_sync_request,
    age_words,
)
from server.knowledge.domain.failures import FailureClass
from server.knowledge.domain.source_contract import DIGEST_RE, PERSON_LISTING, WORDS

# not a setting: one inspect read per 10 s while a person waits and one at the end of the
# wait, 360 at most in the longest wait.
QUALIFY_POLL_S: Final = 10
# not a setting: the wait of a run without `--wait`; the flag sets it for each run
QUALIFY_WAIT_DEFAULT_S: Final = 600
# not a setting: the longest `--wait` the command takes, which bounds its inspect reads
QUALIFY_WAIT_MAX_S: Final = 3600
# not a setting: a read of the wait is given the time left to its end, at least 5 s so
# the read at the end can answer and at most `post_op`'s own 90 s, after which a read
# that hangs is tried again at the next check.
QUALIFY_READ_MIN_S: Final = 5.0
QUALIFY_READ_MAX_S: Final = 90.0  # not a setting: `post_op`'s own timeout, as above
# The failure classes a given-up item is counted under, in the order lines name them.
RETRY_CLASSES: Final = get_args(FailureClass)
INSPECT: Final = "knowledge.source.inspect"
SYNC_NOW: Final = "knowledge.source.sync_now"
NATIVE_PROVEN: Final = (
    "A native kind's words are proven by the release's conformance run; nothing was requested."
)
# Printed once, after the line of the first read of the wait that may pass later.
READ_AGAIN: Final = (
    "still waiting; reads that fail like this one are tried again until the wait ends"
)
_FAILED: Final = "failed:"
# The inspect answer of a server that serves no contract, which still takes the request.
_MISSING: Final = object()


# --- argparse types ---


def retry_classes(text: str) -> list[str]:
    """`--retry`: `item`, `dependency` or both, comma-separated, each once."""
    classes = [part.strip() for part in text.split(",")]
    if not set(classes) <= set(RETRY_CLASSES) or len(set(classes)) < len(classes):
        raise argparse.ArgumentTypeError("takes item, dependency or both, separated by a comma")
    return classes


def wait_seconds(text: str) -> int:
    """`--wait`: whole seconds from 0 to `QUALIFY_WAIT_MAX_S`."""
    try:
        value = int(text)
    except ValueError:
        value = -1
    if not 0 <= value <= QUALIFY_WAIT_MAX_S:
        raise argparse.ArgumentTypeError(
            f"takes a whole number of seconds from 0 to {QUALIFY_WAIT_MAX_S}"
        )
    return value


def digest_hex(text: str) -> str:
    """`--profile-digest`: a SHA-256 as 64 lowercase hex characters."""
    if not DIGEST_RE.fullmatch(text):
        raise argparse.ArgumentTypeError(
            "takes the 64 lowercase hex characters of a profile digest"
        )
    return text


def flag_conflict(args: argparse.Namespace) -> str:
    """Why `sync-now` sends nothing as given; '' when it sends. `--wait` and
    `--profile-digest` go with `--qualify` alone: a server sent `profile_digest` without
    `qualify` refuses it, and one that does not read it records a plain sync. The server
    refuses `--full` beside `--qualify` or `--retry`."""
    if args.wait is not None and not args.qualify:
        return "--wait applies only with --qualify"
    if args.profile_digest and not args.qualify:
        return "--profile-digest applies only with --qualify"
    if args.full and args.qualify:
        return "--qualify runs alone; drop --full"
    if args.full and args.retry:
        return "--retry already lists every item again; drop --full"
    return ""


# --- --retry ---


def show_retry(out: Mapping[str, Any], classes: Sequence[str]) -> None:
    """After the request's lines: `requeued: <n> <class>, ...` for the classes sent, in
    `RETRY_CLASSES` order. A mirrored source's answer counts none. A server that did not
    apply `retry` gets no line here: the command ends with the not-applied line."""
    if unapplied(out, ["retry"]):
        return
    requeued = out.get("requeued")
    if not isinstance(requeued, Mapping):
        print("requeued: not counted for this source")
        return
    counts = [f"{_whole(requeued.get(c)):,} {c}" for c in RETRY_CLASSES if c in classes]
    print(f"requeued: {', '.join(counts)}")


# --- --qualify ---


def qualify(args: argparse.Namespace) -> int:
    """Read the source's contract, ask for its qualification and wait up to `--wait`
    seconds for the report, then print it: 0 once it is printed, or for a native kind
    with nothing asked; 1 for a refusal, a request the server did not apply, a timeout or
    Ctrl-C, after which the request stays recorded; 2 for a run with no principal. A
    report that fails words is a result, not a refusal. With `--json` the command ends
    with the last answer of each op it called, under the op's name."""
    first = _ask(args, INSPECT, {"name": args.name})
    if isinstance(first, int):
        return first
    contract = first.get("contract", _MISSING)
    if contract is None:
        if args.json:
            _print_json({INSPECT: first})
        print(
            f"{INSPECT} answered no contract for {_shown(args.name)}: its card could not be "
            "read; nothing was requested",
            file=sys.stderr,
        )
        if not args.json:
            print_notes(first)
        return 1
    if isinstance(contract, Mapping) and contract.get("engine") == "native":
        if args.json:
            _print_json({INSPECT: first})
        else:
            print("\n".join([*_report_lines(contract), NATIVE_PROVEN]))
            print_notes(first)
        return 0
    digest = args.profile_digest or ""
    assigned = contract.get("spec_digest", "") if isinstance(contract, Mapping) else ""
    # The assigned digest qualifies the assigned spec, as '' does.
    revision = bool(digest) and digest != assigned
    body: dict[str, Any] = {"name": args.name, "qualify": True}
    if digest:
        body["profile_digest"] = digest
    sent = [field for field in ("qualify", "profile_digest") if field in body]
    asked = _ask(args, SYNC_NOW, body, refused=_control_refusal)
    if isinstance(asked, int):
        if args.json:
            _print_json({INSPECT: first})
        return asked
    missed = unapplied(asked, sent)
    if not args.json:
        _show_sync_request(asked)
        print_notes(asked, reported=sent)
    elif missed or args.wait == 0:
        _print_json({SYNC_NOW: asked, INSPECT: first})
    if (code := refuse_unapplied(asked, sent)) is not None:
        return code
    if args.wait == 0:
        requested = f"Qualification requested; {_later(args)}."
        print(requested, file=sys.stderr if args.json else sys.stdout)
        return 0
    if revision:
        lines_of = functools.partial(_revision_lines, args)
        return _wait(args, asked, first, _report_of(digest), lines_of)
    return _wait(args, asked, first, _ran_at, _report_lines)


def _wait(
    args: argparse.Namespace,
    asked: dict[str, Any],
    first: dict[str, Any],
    report_of: Callable[[Mapping[str, Any]], object],
    lines_of: Callable[[Mapping[str, Any]], list[str]],
) -> int:
    """Read the source every `QUALIFY_POLL_S` seconds, and once more at the end of the
    wait, until `report_of` its contract names a report other than the one it named
    before the request, then print `lines_of` the contract. The first failed read that
    `_passes` at a later check prints its line and the wait goes on; any other refusal
    stops it as Ctrl-C does."""
    wait = QUALIFY_WAIT_DEFAULT_S if args.wait is None else args.wait
    held = first.get("contract")
    before = report_of(held) if isinstance(held, Mapping) else None
    last = first
    print(
        f"waiting up to {age_words(wait)} for the qualification report, checking every "
        f"{QUALIFY_POLL_S} s; Ctrl-C stops waiting and keeps the request",
        file=sys.stderr,
    )
    stopped = f"stopped waiting; the request stays recorded; {_later(args)}"
    deadline = time.monotonic() + wait
    told = False
    try:
        while (left := deadline - time.monotonic()) > 0:
            time.sleep(min(QUALIFY_POLL_S, left))
            sent = _send(args, INSPECT, {"name": args.name}, timeout=_read_timeout(deadline))
            if isinstance(sent, int):
                return _gave_up(args, asked, last, stopped)
            status, got, had_token = sent
            if status != 200:
                if not _passes(status):
                    # A retry cannot pass it; the request is recorded all the same.
                    _refuse(args, INSPECT, status, got, had_token)
                    return _gave_up(args, asked, last, stopped)
                if not told:
                    _refuse(args, INSPECT, status, got, had_token)
                    print(READ_AGAIN, file=sys.stderr)
                    told = True
                continue
            last = got
            now = got.get("contract")
            if isinstance(now, Mapping) and report_of(now) not in (None, before):
                if args.json:
                    _print_json({SYNC_NOW: asked, INSPECT: got})
                else:
                    print("\n".join(lines_of(now)))
                    print_notes(got)
                return 0
    except KeyboardInterrupt:
        return _gave_up(args, asked, last, stopped)
    ended = (
        f"qualification did not finish within {age_words(wait)}; the request stays "
        f"recorded; {_later(args)}"
    )
    return _gave_up(args, asked, last, ended)


def _passes(status: int) -> bool:
    """Whether a read that failed with `status` may pass at the next check: no Loom
    answer, a 429 or a 5xx, as while a replica restarts."""
    return status in (0, 429) or status >= 500


def _read_timeout(deadline: float) -> float:
    """A read's timeout: the time left to `deadline`, within the `QUALIFY_READ_*` bounds."""
    return min(max(deadline - time.monotonic(), QUALIFY_READ_MIN_S), QUALIFY_READ_MAX_S)


def _gave_up(
    args: argparse.Namespace, asked: Mapping[str, Any], last: Mapping[str, Any], line: str
) -> int:
    if args.json:
        _print_json({SYNC_NOW: asked, INSPECT: last})
    print(line, file=sys.stderr)
    return 1


def _later(args: argparse.Namespace) -> str:
    words = ["loom", "knowledge", "source", "inspect"]
    words += [*option("--namespace", args.namespace), *option("--name", args.name)]
    return f"{printed_command(words, session_words(args))} shows the report when it lands"


def _print_json(answers: Mapping[str, Any]) -> None:
    print(json.dumps(answers, indent=2, sort_keys=True))


def _ran_at(view: Mapping[str, Any]) -> object:
    """When the report a contract or revision view holds ran; None for no report."""
    held = view.get("qualification")
    return held.get("ran_at") if isinstance(held, Mapping) else None


def _report_of(digest: str) -> Callable[[Mapping[str, Any]], object]:
    """`_ran_at` of the contract's pending revision when it is `digest`'s: a revision of
    another digest, or none, never ends the wait."""

    def ran_at(contract: Mapping[str, Any]) -> object:
        pending = contract.get("revision")
        if isinstance(pending, Mapping) and pending.get("spec_digest") == digest:
            return _ran_at(pending)
        return None

    return ran_at


# --- the lines of a report ---


def _report_lines(contract: Mapping[str, Any]) -> list[str]:
    """The qualification report of the assigned spec, its word lines and the link
    pattern's check."""
    held = contract.get("qualification")
    lines = _qualification_lines(held) if isinstance(held, Mapping) else []
    return lines + _word_lines(_words(contract)) + _link_pattern_lines(contract)


def _revision_lines(args: argparse.Namespace, contract: Mapping[str, Any]) -> list[str]:
    """The contract's pending revision: its digest and request, its report, word lines
    and link pattern check, then whether `knowledge.source.worker_assign` would approve
    it now."""
    revision = contract["revision"]
    digest = _shown(revision.get("spec_digest") or "")
    lines = [f"revision {digest}: requested {_minute(revision.get('requested_at'))}"]
    held = revision.get("qualification")
    lines += (
        _qualification_lines(held) if isinstance(held, Mapping) else ["qualification: none yet"]
    )
    lines += _word_lines(_words(revision)) + _link_pattern_lines(revision)
    if revision.get("approvable") is True:
        words = ["loom", "knowledge", "source", "assign"]
        words += [*option("--namespace", args.namespace), *option("--name", args.name)]
        words += option("--profile-digest", args.profile_digest)
        lines.append(
            f"approvable: yes; approve it with `{printed_command(words, session_words(args))}` and "
            "the rest of the source's assignment, sent by the account that assigned the source "
            "(--dry-run previews it)"
        )
    else:
        lines.append(f"approvable: no ({_shown(revision.get('refusal') or 'no report yet')})")
    return lines


def _qualification_lines(view: Mapping[str, Any]) -> list[str]:
    line = f"qualification: {_shown(view.get('stage') or '')} at {_minute(view.get('ran_at'))}"
    if version := view.get("api_version"):
        line += f" (API version {_shown(version)})"
    lines = [line]
    if view.get("requalify") is True:
        lines.append("requalify: a run lost a word an earlier run proved; qualify again")
    return lines


def _words(view: Mapping[str, Any]) -> Mapping[str, Any]:
    words = view.get("words")
    return words if isinstance(words, Mapping) else {}


def _declared(words: Mapping[str, Any]) -> list[str]:
    """The declared words in the contract's order, then, sorted, any word a newer server
    names that this build does not know."""
    named = {w for w, view in words.items() if isinstance(view, Mapping) and view.get("declared")}
    return [w for w in WORDS if w in named] + sorted(named.difference(WORDS))


def _enumeration(word: str, view: Mapping[str, Any]) -> str:
    """`enumeration complete` or `enumeration incomplete` for a proven `person_listing`
    whose view carries the flag; '' for any other word."""
    flag = view.get("enumeration_complete")
    if word != PERSON_LISTING or view.get("proven") is not True or type(flag) is not bool:
        return ""
    return "enumeration complete" if flag else "enumeration incomplete"


def _word_state(view: Mapping[str, Any]) -> tuple[str, str, str]:
    """A declared word's state, `proven`, `failed` or `declared`, the day a proven one
    was proven, and its note: the limit it holds with, the rule it failed, or why it is
    not proven; '' for none."""
    reason = str(view.get("reason") or "")
    if view.get("proven") is True:
        return "proven", _day(view.get("proven_at")), _shown(reason)
    if reason.startswith(_FAILED):
        return "failed", "", _shown(reason.removeprefix(_FAILED))
    return "declared", "", _shown(reason)


def _word_lines(words: Mapping[str, Any]) -> list[str]:
    """`<word>: proven <day>`, `<word>: failed: <rule>`, `<word>: not proven: <reason>`
    or `<word>: declared, not proven yet`, one line per declared word. A proven
    `person_listing` adds ` · enumeration complete` or ` · enumeration incomplete`."""
    lines = []
    for word in _declared(words):
        view = words[word]
        state, day, note = _word_state(view)
        if state == "proven":
            said = " ".join(filter(None, ("proven", day)))
            said = " · ".join(filter(None, (said, _enumeration(word, view))))
            said += f" ({note})" if note else ""
        elif state == "failed":
            said = f"failed: {note}"
        else:
            said = f"not proven: {note}" if note else "declared, not proven yet"
        lines.append(f"{_shown(word)}: {said}")
    return lines


def _link_pattern_lines(view: Mapping[str, Any]) -> list[str]:
    """`link_pattern <pattern>: proven <day>`, or `failed: <reason>` naming the rule and
    the fixture; none when the spec declares no link pattern."""
    pattern = view.get("link_pattern")
    if not isinstance(pattern, Mapping):
        return []
    return [f"link_pattern {_shown(pattern.get('pattern') or '')}: {_pattern_state(pattern)}"]


def _pattern_state(pattern: Mapping[str, Any]) -> str:
    if pattern.get("proven") is True:
        return " ".join(filter(None, ("proven", _day(pattern.get("proven_at")))))
    if reason := pattern.get("reason"):
        return f"failed: {_shown(reason)}"
    return "declared, not proven yet"


def _day(raw: object) -> str:
    """The UTC day of an answer's ISO time; '' for none, as sent when it does not read."""
    return _answer_time(raw, "%Y-%m-%d") if raw else ""


# --- `loom knowledge source list` ---


def contract_lines(out: Mapping[str, Any]) -> list[str]:
    """One line per listed source whose entry carries a contract: `<name>: contract:
    proven listing (2026-12-01); failed removal_evidence (<rule>); declared live_ops`, then
    its link pattern's check, `requalify` when a run lost a word, and to a namespace admin
    whether the pending revision could be approved. An older server's entry, with no
    contract, gives no line."""
    lines = []
    for source in _sources(out):
        contract = source.get("contract")
        if not isinstance(contract, Mapping):
            continue
        parts = _word_groups(_words(contract)) or ["no capability word declared"]
        if isinstance(pattern := contract.get("link_pattern"), Mapping):
            parts.append(f"link pattern {_pattern_state(pattern)}")
        held = contract.get("qualification")
        if isinstance(held, Mapping) and held.get("requalify") is True:
            parts.append("requalify")
        if isinstance(pending := contract.get("revision"), Mapping):
            digest = _shown(str(pending.get("spec_digest") or "")[:12])
            if pending.get("approvable") is True:
                parts.append(f"revision {digest} approvable")
            else:
                why = _shown(pending.get("refusal") or "no report yet")
                parts.append(f"revision {digest} not approvable ({why})")
        lines.append(f"{_shown(source.get('name') or '')}: contract: {'; '.join(parts)}")
    return lines


def _word_groups(words: Mapping[str, Any]) -> list[str]:
    """The declared words as `proven ...`, `failed ...` and `declared ...` groups; a
    proven `person_listing` names whether enumeration is complete beside its day."""
    groups: dict[str, list[str]] = {"proven": [], "failed": [], "declared": []}
    for word in _declared(words):
        view = words[word]
        state, day, note = _word_state(view)
        said = ", ".join(filter(None, (day, _enumeration(word, view), note)))
        groups[state].append(f"{_shown(word)} ({said})" if said else _shown(word))
    return [f"{group} {', '.join(named)}" for group, named in groups.items() if named]


def health_lines(out: Mapping[str, Any]) -> list[str]:
    """One line per listed source whose sync state carries its health: `<name>: health
    behind; last synced <time>; success age 3 h 5 min (bound 2 h)`, then when its
    upstream budget is paused until, and to a caller who reads them its failed items as
    Health → Sources words them, ending `, behind in <container>` when one of its channels,
    projects or repositories is past the bound (a Linear project by its id). An older
    server's entry, with no health, gives no line."""
    lines = []
    for source in _sources(out):
        sync = source.get("sync")
        if not isinstance(sync, Mapping) or not sync.get("health"):
            continue
        synced = sync.get("last_synced_at")
        age, bound = sync.get("last_success_age_s"), sync.get("lag_bound_s")
        success = age_words(age) if isinstance(age, int) else "unknown"
        within = f"bound {age_words(bound)}" if isinstance(bound, int) and bound else "no bound"
        parts = [
            f"health {_shown(sync['health'])}",
            f"last synced {_minute(synced) if synced else 'never'}",
            f"success age {success} ({within})",
        ]
        rate = source.get("rate")
        if isinstance(rate, Mapping) and rate.get("paused_until"):
            parts.append(f"paused until {_minute(rate['paused_until'])}")
        if isinstance(counts := sync.get("failed_counts"), Mapping):
            parts.append(f"failures: {_failures(counts)}")
        line = f"{_shown(source.get('name') or '')}: {'; '.join(parts)}"
        if lagging := sync.get("lagging_container"):
            project = "project " if source.get("kind") == "linear" else ""
            line += f", behind in {project}{_shown(lagging)}"
        lines.append(line)
    return lines


def _failures(counts: Mapping[str, Any]) -> str:
    """`3 failed (item) · 12 failed (dependency) · 5 queued`, each part above 0, or
    `none`."""
    parts = [f"{n:,} failed ({c})" for c in RETRY_CLASSES if (n := _whole(counts.get(c))) > 0]
    if (queued := _whole(counts.get("queued"))) > 0:
        parts.append(f"{queued:,} queued")
    return " · ".join(parts) or "none"


def _sources(out: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    return [s for s in out.get("sources") or [] if isinstance(s, Mapping)]


def _whole(value: object) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) else 0
