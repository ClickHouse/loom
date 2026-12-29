"""`loom review purge-orphaned`: count a collection's orphaned decisions, the per-item
decisions no one can read since the item each came from is no longer listed, and delete
them with the count's hash. `loom review` registers it; the texts live here."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from collections.abc import Mapping, Sequence
from typing import Any, Final

from loom.cli_apply import APPLY_HINT, add_apply_flags
from loom.cli_curator import _session_options
from loom.cli_docs import line
from loom.cli_output import option, print_notes, printed_command, session_words
from loom.cli_person import person_session, refusal
from loom.errors import LoomError

PURGE: Final = "decision.purge_orphaned"
ACTION: Final = "purge-orphaned"
ORPHANED: Final = "decision_orphaned"
# not a setting: the server's cap on one count and one purge
ORPHANS_MAX: Final = 10_000
EXIT_OK, EXIT_REFUSED = 0, 1
CASCADE_OFF: Final = (
    "Decisions are deleted by the decision cascade, which does not run on this deployment; "
    "ask an operator to set LOOM_DECISION_CASCADE_ENABLED=true and run background workers "
    "(LOOM_BACKGROUND_WORKERS)."
)
CHANGED: Final = "The number of decisions changed; run it again without --sha256 to count them."
NONE_LEFT: Final = "No orphaned decisions in {ns}."
COUNTED: Final = "{n} decisions in {ns} can't be served to anyone."
COUNTED_CAPPED: Final = f"More than {ORPHANS_MAX:,} decisions in {{ns}} can't be served to anyone."
TO_DELETE: Final = "To delete them, run it again with {command}; this cannot be undone."
FIRST_ONLY: Final = f"The first {ORPHANS_MAX:,} are deleted; run it again for the rest."
DELETING: Final = "Deleting {n} orphaned decisions in the background."
LEFT: Final = "{n} changed and were left; run it again."
FOOTER: Final = "{n} orphaned decisions can't be served to anyone; {command}"
FOOTER_CAPPED: Final = (
    f"More than {ORPHANS_MAX:,} orphaned decisions can't be served to anyone; {{command}}"
)
DESCRIPTION: Final = f"""\
loom review purge-orphaned --namespace NS [--sha256 HASH --apply] [--json]

A per-item decision is orphaned when the item it came from is no longer listed: no list
admits anyone to it, so it is served to nobody. Without --sha256 the command sends
decision.purge_orphaned as a dry run: it prints how many of the collection's decisions
are orphaned and the hash a purge takes, and deletes nothing. With --sha256 HASH --apply
it sends the purge of that set: the decision cascade deletes each decision with every
version and copy in the background. A set that changed since the dry run is refused: run
it again without --sha256. One call takes at most the first {ORPHANS_MAX:,}. Without --apply a
purge prints the arguments it would send. Needs the admin role on the collection, and a
decision cascade running on the deployment.

Exit 0 on an answer, 1 when the server refuses, the cascade does not run or the set
changed, 2 on a usage error.
"""


def add_parser(actions: Any) -> None:
    """`purge-orphaned` under `loom review`."""
    p = actions.add_parser(
        ACTION,
        help="count a collection's orphaned decisions, which no one can read, and delete them"
        " with the count's hash",
        description=DESCRIPTION,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument("--namespace", required=True, help="the collection")
    p.add_argument("--sha256", default="", metavar="HASH", help="the hash the dry run printed")
    add_apply_flags(p, sends=f"send {PURGE} with --sha256")
    p.add_argument("--json", action="store_true", help="print the server's answer")
    _session_options(p)


def purge_command(namespace: str, session: Sequence[str]) -> str:
    """The dry run's command for `namespace`, as a footer or a worklist entry prints it."""
    return printed_command(["loom", "review", ACTION, *option("--namespace", namespace)], session)


def run(args: argparse.Namespace, base_url: str | None) -> int:
    """Run `loom review purge-orphaned`; its exit code."""
    body: dict[str, Any] = {}
    if args.sha256:
        body["preview_sha256"] = args.sha256
        if args.dry_run:
            sent = {"namespace": args.namespace, **body}
            if args.json:
                print(json.dumps(sent, indent=2))
                print(APPLY_HINT, file=sys.stderr)
            else:
                print(line(f"would send {PURGE} {json.dumps(sent)}"))
                print(APPLY_HINT)
            return EXIT_OK
    return asyncio.run(_call(args, base_url, body))


async def _call(args: argparse.Namespace, base_url: str | None, body: dict[str, Any]) -> int:
    try:
        async with person_session(args, base_url) as agent:
            answer = dict(await agent.call(PURGE, body))
    except LoomError as e:
        print(_refused_text(e), file=sys.stderr)
        return EXIT_REFUSED
    if args.json:
        print(json.dumps(answer, indent=2, default=str))
        print_notes(answer)
        return EXIT_OK if "preview_sha256" not in body or _queued(answer) else EXIT_REFUSED
    lines = (
        purged_lines(answer)
        if "preview_sha256" in body
        else counted_lines(answer, args.namespace, session_words(args))
    )
    if lines is None:
        print(CHANGED, file=sys.stderr)
        return EXIT_REFUSED
    print(line("\n".join(lines)))
    print_notes(answer)
    return EXIT_OK


def _refused_text(e: LoomError) -> str:
    """A refusal in words: the cascade's and the changed set's own, else the server's."""
    reason = e.detail.get("reason")
    if reason == "cascade_off":
        return CASCADE_OFF
    if reason == "preview_changed":
        return CHANGED
    return refusal(f"review {ACTION}", e)


def _queued(answer: Mapping[str, Any]) -> int:
    return int(answer.get("queued") or 0)


def counted_lines(answer: Mapping[str, Any], namespace: str, session: Sequence[str]) -> list[str]:
    """What a dry run prints: none left, or the count and the command that purges it."""
    n = int(answer.get("count") or 0)
    if not n:
        return [NONE_LEFT.format(ns=namespace)]
    words = ["loom", "review", ACTION, *option("--namespace", namespace)]
    words += ["--sha256", str(answer.get("preview_sha256") or ""), "--apply"]
    command = printed_command(words, session)
    if answer.get("capped"):
        head = COUNTED_CAPPED.format(ns=namespace)
        return [f"{head} {TO_DELETE.format(command=command)} {FIRST_ONLY}"]
    return [f"{COUNTED.format(n=n, ns=namespace)} {TO_DELETE.format(command=command)}"]


def purged_lines(answer: Mapping[str, Any]) -> list[str] | None:
    """What a purge prints: the decisions queued and those left; None when none was
    queued, which reads as a changed set."""
    queued = _queued(answer)
    if not queued:
        return None
    out = [DELETING.format(n=queued)]
    if (left := int(answer.get("count") or 0) - queued) > 0:
        out.append(LEFT.format(n=left))
    return out


def footer_lines(
    entries: Sequence[Mapping[str, Any]], namespace: str, session: Sequence[str]
) -> list[str]:
    """`loom review list`'s line for the collection's `decision_orphaned` entry, from its
    `open_count`, with the dry run's command."""
    out = []
    for entry in entries:
        if entry.get("kind") != ORPHANED:
            continue
        command = purge_command(namespace, session)
        if entry.get("state") == "capped":
            out.append(FOOTER_CAPPED.format(command=command))
        else:
            out.append(FOOTER.format(n=int(entry.get("open_count") or 0), command=command))
    return out


__all__ = [
    "ACTION",
    "ORPHANED",
    "PURGE",
    "add_parser",
    "counted_lines",
    "footer_lines",
    "purge_command",
    "purged_lines",
    "run",
]
