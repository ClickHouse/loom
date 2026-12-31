"""`loom review`: list the decisions that wait for a person, read a decision with the
quote it was mined from, its people, its proposed revision, its confirmation and its
review history, and confirm, edit or mark it wrong, accept or decline its proposed
revision, or withdraw your confirmation or mark.

  loom review list --namespace eng --mine
  loom review list --namespace eng --origin email --all-dates
  loom review list --namespace eng --kind proposed_revision
  loom review list --namespace eng --marked-wrong
  loom review show 6b47c9b7-1f0e-4c51-9d2a-0d3c2f6e8a11 --namespace eng --save d.json
  loom review show 6b47c9b7-1f0e-4c51-9d2a-0d3c2f6e8a11 --namespace eng --history
  loom review confirm 6b47c9b7-1f0e-4c51-9d2a-0d3c2f6e8a11 --namespace eng --from d.json --apply
  loom review confirm 6b47c9b7-1f0e-4c51-9d2a-0d3c2f6e8a11 --namespace eng
  loom review withdraw 6b47c9b7-1f0e-4c51-9d2a-0d3c2f6e8a11 --namespace eng --apply
  loom review correct 6b47c9b7-1f0e-4c51-9d2a-0d3c2f6e8a11 --namespace eng \\
      --outcome "Keep the in-process cache at 80 MB" --sha256 <content_sha256> --apply
  loom review correct 6b47c9b7-1f0e-4c51-9d2a-0d3c2f6e8a11 --namespace eng \\
      --owner "Ana Diaz" --due 2026-12-01 --clear decision-maker --sha256 <content_sha256> --apply
  loom review reject 6b47c9b7-1f0e-4c51-9d2a-0d3c2f6e8a11 --namespace eng \\
      --reason "Not decided in this meeting" --sha256 <content_sha256> --apply
  loom review accept 6b47c9b7-1f0e-4c51-9d2a-0d3c2f6e8a11 --namespace eng \\
      --revision <proposed_revision_id> --sha256 <content_sha256> --apply
  loom review decline 6b47c9b7-1f0e-4c51-9d2a-0d3c2f6e8a11 --namespace eng \\
      --revision <proposed_revision_id> --apply
  loom review purge-orphaned --namespace eng

`list` sends decision.review_queue and prints a block per decision, newest said first.
Its first line holds seven fields separated by two spaces: the memory_id, the
confirmation state, the origin, the item's title and date, the speaker with where in the
recording, the open check flags, and what the decision waits for; an empty field prints
`-`, and so do a sensitive decision's check flags. What it waits for is one or more of
`proposed revision` (a later statement changed a decision a person confirmed),
`returned` (a kept version was re-derived from the collection's other sources when its
source stopped being read by the whole collection, and its kept text moved),
`unconfirmed` (no person confirmed a mined decision), `people lead` (no person confirmed
its owner or decision maker), `owner left` and `owner lost access` (the owner can no
longer read the private decision's source). The second line, indented, holds the
outcome, or for a sensitive decision the `show` command that reads it. A returned
decision adds a line saying whose kept version was re-derived. A decision whose people
wait adds a line with its decision maker, owner and due date and how each is known; a
proposed revision adds its id, its source and when it was said, then one line per field
it changes, `field: current -> proposed` (for a sensitive decision, the changed fields'
names only), and for one proposed before the decision changed again what to do.
Use `--kind K` to select proposed_revision, returned, unconfirmed or people_lead.
The default list includes all four. Use owner_inactive for open decisions whose owner
left or owner_unadmitted for private decisions whose owner lost access. Both owner
filters and returned cover all dates.
The first page of the default list includes commands to check ownership in the namespace.
Admins can also see how many decisions no one can read, with the `purge-orphaned` command.
`--key`, `--source-uri` and `--source` omit these namespace checks. A separate admin count
of private decisions with no eligible reviewer covers all dates and sources. It reveals
no decision text. A warning identifies checks that failed.
`--origin` keeps the decisions mined from one kind of source: meeting, chat,
email, issue or document; without it, and without `--source` or `--source-uri`, the list
also holds recorded decisions. `--mine` keeps the decisions from items you took part in,
those whose owner or decision maker is linked to you, and those you confirmed;
`--window-days D` (default 30) bounds when each decision was said and `--all-dates` lists
every date; `--source-uri` keeps one item, `--key` one decision. `--marked-wrong` lists
the decisions whose mark stands instead, newest mark first, at every date. The
content_sha256 a review names is printed by `show` and in `--json` only. When more rows
wait, the last line is the command for the next page; an empty page says above it that
this part of the list holds none.

`show` reads the decision with memory.get_by_id and prints it, its origin, what it waits
for, the quote with its speaker, offset and UTC time, its decision maker, owner and due
date with how each is known, its confirmation, one `Check …` line for each word of a
meeting decision no person checked yet (where to listen in which recording file, as the
server serves it), its proposed revision (its id, source, changes and quotes), and the
full content_sha256. `--save FILE` writes the ID, namespace, hash and the versions of
the row and assignment record when available. `--from FILE` checks each saved field.
A change to the owner, due date or decision maker can change just the record.
A hash alone checks the statement.
`--history` adds the review records, oldest first: who confirmed, corrected, marked it
wrong or withdrew, when, and for a correction the text before and after it. A reject's
reason and a reviewer's note are printed to writers of the namespace only. When the
server could not read the review records, the confirmation and the history say so; when
a review is closed to you, why. `--json` prints the server's answer.

`confirm` sends decision.review with the hash given by --sha256 or read from --from FILE.
Without --apply nothing is sent: the command prints the operation's arguments. At a
terminal you may leave the hash out: the command reads the decision, prints it with its
full content_sha256 and asks before it sends that hash. Off a terminal a hash is
required. A confirm of a decision mined from a discussion (a meeting, a chat
conversation, an email thread or an issue) says the discussion decided it, as written; it
does not say you agree. A confirm of a document or recorded decision says it is right, as
written. A confirm also confirms the owner and decision maker it names. `withdraw` undoes
your own confirmation; the text stays as it is. Writers of the namespace confirm any
decision; a person who took part in the item the decision was mined from, matched by a
verified email, a verified alias or a person key, confirms with read access.

`correct` writes the outcome, reasoning, alternatives (--alternative once per
alternative), owner, due date or decision maker you give as the decision's new version
and confirms it as written; --clear owner, due or decision-maker clears one, and its
category and scenario stay. Loom then stops changing it from its sources: a later change
waits as a proposed revision. An owner or decision maker given as an email a Loom account
holds verified, or as a person address you can read, links the person; other text is kept
as a name and is not linked. The command prints each people field it sent as stored, with
whether it is linked to a person. `reject`
marks it wrong: it leaves search and is not mined again from its quote; the reason is
kept on the review record only. `accept` makes the proposed revision --revision the
current version, confirmed as written; `decline` drops it and leaves the decision as it
is. A revision proposed before the decision changed again can only be declined. Writers
of the namespace correct, mark wrong, accept and decline; marking wrong a decision
another person confirmed or edited, or a pinned one, needs a namespace admin. `correct`,
`reject` and `accept` take the hash as `confirm` does, and at a terminal may leave it out
the same way: the command prints the decision with its full content_sha256 and asks.
`withdraw` also undoes your own mark, which reopens the decision; a namespace admin's
withdraw reopens a decision another person marked wrong.

`purge-orphaned` counts a collection's orphaned decisions with decision.purge_orphaned
and prints the hash a purge takes; with --sha256 HASH --apply it deletes that set in the
background (`loom review purge-orphaned --help`).

Exit codes for `list` are 0 for a list printed, even if empty, and 2 for a failed read.
For `show`, 0 means the decision was printed and any requested file saved. A missing
decision or a file that --save cannot write returns 1. A refused read or a server that
cannot be reached returns 2.
For `confirm`, `correct`, `reject`, `accept`, `decline` and `withdraw`, 0 means a review was
sent or its arguments printed without --apply. A refused review, missing decision or
unusable --from file returns 1. A failed read, a missing hash off a terminal or an
attempt to set and clear the same field returns 2.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from collections.abc import Mapping, Sequence
from datetime import UTC, date, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any
from uuid import UUID

from loom.cli_apply import APPLY_HINT, add_apply_flags
from loom.cli_curator import _session_options
from loom.cli_docs import _escaped, line
from loom.cli_output import option, print_notes, printed_command, session_words
from loom.cli_person import person_session, refusal, refused, require_op
from loom.cli_review_orphans import ACTION as PURGE_ORPHANED
from loom.cli_review_orphans import ORPHANED, footer_lines
from loom.cli_review_orphans import add_parser as add_purge_orphaned
from loom.cli_review_orphans import run as run_purge_orphaned
from loom.cli_text import actor_text
from loom.errors import LoomError

if TYPE_CHECKING:
    from loom.agent import Agent

OP = "memory.get_by_id"
REVIEW = "decision.review"
QUEUE = "decision.review_queue"
_DEFAULT_WINDOW_DAYS = 30
# The actions that send a review; those naming the text they review take its hash, and
# those settling a proposed revision name it.
REVIEWS = ("confirm", "correct", "reject", "withdraw", "accept", "decline")
HASHED = ("confirm", "correct", "reject", "accept")
REVISED = ("accept", "decline")
# decision.review_queue's origins and kinds.
ORIGINS = ("meeting", "chat", "email", "issue", "document")
KINDS = (
    "proposed_revision",
    "returned",
    "unconfirmed",
    "people_lead",
    "owner_inactive",
    "owner_unadmitted",
)
# The people fields `correct` takes, by flag, and those `--clear` names.
PEOPLE_FIELDS = ("owner", "due", "decision_maker")
CLEARABLE = ("owner", "due", "decision-maker")
# The worklist entries of the people who left owning open decisions, which the default
# list prints after its rows.
WORKLIST = "namespace.worklist"
OWNER_INACTIVE = "decision_owner_inactive"
OWNER_UNADMITTED = "decision_owner_unadmitted"
OWNERS_UNREAD = (
    "who left owning open decisions, the orphaned decisions, or the decisions whose owner "
    "lost access could not be read"
)
# The line of the `decision_owner_unadmitted` entry, by its `open_count`: one, or more.
UNADMITTED_LINES = (
    "1 private decision has an owner who can no longer read it; {command}",
    "{n} private decisions have an owner who can no longer read them; {command}",
)
# The line of a `capped` entry, whose count is a floor: one, or more.
UNADMITTED_CAPPED = (
    "at least 1 private decision has an owner who can no longer read it; {command}",
    "at least {n} private decisions have an owner who can no longer read them; {command}",
)
# An admin's line for the answer's `no_reviewer_count`, which the default view leaves out:
# one, or more.
_REVIEWER_ACCESS = (
    " This count includes all dates and sources. Check that a namespace writer, an admin"
    " or a verified participant in the original discussion can read both the source item"
    " and the namespace."
)
NO_REVIEWER_LINES = (
    "1 private decision has no eligible reviewer." + _REVIEWER_ACCESS,
    "{n} private decisions have no eligible reviewer." + _REVIEWER_ACCESS,
)
NO_REVIEWER_CAPPED = tuple("at least " + reason for reason in NO_REVIEWER_LINES)
_YES = ("y", "yes")
NOTHING_SENT = "Nothing was sent."
WITHDRAWN = "Confirmation withdrawn. The decision's text stays as it is."
ACCEPTED = "Accepted: the decision now reads as proposed."
DECLINED = "Declined: the decision stays as it is."
REOPENED_TEXT = "Decision reopened."
REOPENED_AS_ADMIN = "Decision reopened as namespace admin."
UNREAD_FIELD = "(could not be read)"
# Where a decision came from, as the dashboard's origin badge words it, but for a chat
# decision, named by its kind rather than its product.
ORIGIN_WORDS: Mapping[str, str] = {
    "meeting": "From a meeting transcript",
    "chat": "From a chat conversation",
    "email": "From an email thread",
    "issue": "From an issue thread",
    "document": "From a document",
    "recorded": "Recorded",
}
# A proposed revision's source when its title is not served, by its origin.
FROM_WORDS: Mapping[str, str] = {
    "meeting": "from a meeting",
    "chat": "from a chat conversation",
    "email": "from an email thread",
    "issue": "from an issue thread",
    "document": "from a document",
}
# What a decision waits for, by decision.review_queue's kind.
KIND_WORDS: Mapping[str, str] = {
    "proposed_revision": "proposed revision",
    "returned": "returned",
    "unconfirmed": "unconfirmed",
    "people_lead": "people lead",
    "owner_inactive": "owner left",
    "owner_unadmitted": "owner lost access",
}
# How a people field is known, by its basis, as the dashboard labels it.
BASIS_WORDS: Mapping[str, str] = {
    "stated": "From a quote",
    "field": "From a tracker field · not confirmed",
    "asserted": "Not confirmed",
    "reviewed": "Confirmed by a person",
    "self": "Recorded in the session that made it",
}
# The people fields in the order they print, each with its label.
PEOPLE_LABELS: Mapping[str, str] = {
    "decision_maker": "Decision maker",
    "owner": "Owner",
    "due": "Due",
}
STALE_REVISION = (
    "The decision changed after this was proposed: decline it (loom review decline),"
    " or make the change with loom review correct."
)
# What each review record did, as its history line words it.
# An accept is stored as a correction and a decline writes no record, so neither has words.
ACTION_WORDS: Mapping[str, str] = {
    "confirm": "confirmed",
    "correct": "corrected",
    "reject": "marked wrong",
    "withdraw": "withdrew",
    "cleared": "cleared",
    "process_checked": "checked",
    "needs_evidence": "asked for evidence",
}
# What a record's `fields` name, by its action: the fields a correction changed, and the
# people fields a confirm turned confirmed.
_FIELDS_WORDS: Mapping[str, str] = {"correct": "changed", "confirm": "people confirmed"}
# A withdraw of a reject reopens the decision.
REOPENED = "reopened"
FLAG_WORDS: Mapping[str, str] = {
    "number": "the number",
    "name": "the name",
    "term": "the term",
    "term_near": "the term",
}
NO_TEXT = "(text no longer kept)"
AS_ADMIN = "as_admin"
# Printed for a confirmation, or a history, the server did not read: never "unconfirmed"
# or no line at all, which read as a decision nobody reviewed.
REVIEWS_UNREAD = "reviews could not be read"
HISTORY_UNREAD = "The review history could not be read."
# The `degraded` notes of a read whose review records were not folded.
_OVER_CAP = "decision_trust: review_records_over_cap"
_UNREAD_NOTES = ("decision_trust: review_records_unread", _OVER_CAP)
# What `list` prints for an empty page, by --origin ('' for none, which any other falls
# back to); with --mine, for the caller's decisions.
EMPTY: Mapping[str, str] = {
    "": "No decisions wait for review.",
    "meeting": "No meeting decisions wait for review.",
    "chat": "No chat decisions wait for review.",
    "email": "No email decisions wait for review.",
    "issue": "No issue decisions wait for review.",
    "document": "No document decisions wait for review.",
}
EMPTY_MINE: Mapping[str, str] = {
    "": "Nothing you took part in, own or confirmed.",
    "meeting": "Nothing from meetings you attended, own or confirmed.",
    "chat": "Nothing from conversations you took part in, own or confirmed.",
    "email": "Nothing from email threads you took part in, own or confirmed.",
    "issue": "Nothing from issues you took part in, own or confirmed.",
    "document": "Nothing from documents you own or confirmed.",
}
# What `list --kind K` prints for an empty page, where the origin's words do not say it.
EMPTY_KIND: Mapping[str, str] = {
    "proposed_revision": "No proposed revision waits for review.",
    "returned": "No returned decision waits for review.",
    "people_lead": "No owner or decision maker waits for confirmation.",
    "owner_inactive": "No open decisions have an owner who left.",
    "owner_unadmitted": "No private decisions have an owner who lost access.",
}
NONE_MARKED = "No decision is marked wrong."
# What `list` prints for an empty page with a next one: the rows it read hold none to
# list, and more may follow.
EMPTY_PART = "None in this part of the list; the next page reads on."
# A sensitive decision's second line: the list leaves its text out, and `show` reads it.
SENSITIVE_OUTCOME = "(sensitive: {command} reads it)"
ACTIONS_UNREAD = (
    "Couldn't check which reviews you may make on some of these decisions; run it again."
)
# The `degraded` notes of a queue page whose rows were served without their actions.
_ACTIONS_UNREAD_NOTES = (
    "decision_trust: item_facts_unread",
    "decision_trust: roles_unread",
    "decision_trust: rederiving_unread",
)
_ACCESS_UNREAD_NOTES = (
    "decision_people: owners_unjudged",
    "decision_trust: owners_unread",
    "decision_trust: reviewers_unread",
    "decision_trust: reviewer_count_unread",
    *_ACTIONS_UNREAD_NOTES,
)
_ACCESS_UNREAD = "Some ownership and access checks are unavailable. Run the command again."
# A queue row's first line: fields separated by two spaces, so no field holds two.
_SEPARATOR = "  "
_EMPTY_FIELD = "-"


def add_parser(sub: Any) -> None:
    p = sub.add_parser(
        "review",
        help="list the decisions that wait for a person, read one with its quote, and"
        " confirm, edit or mark it wrong, accept or decline its proposed revision, or"
        " withdraw your confirmation or mark",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    actions = p.add_subparsers(dest="action", required=True)
    _add_list(actions)
    add_purge_orphaned(actions)
    show = actions.add_parser(
        "show",
        help="print a decision with its quote, people, check flags, proposed revision,"
        " confirmation and content_sha256",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    show.add_argument("memory_id", metavar="MEMORY_ID", help="the decision's memory_id")
    show.add_argument("--namespace", help="its namespace (default: the token's)")
    show.add_argument(
        "--save",
        metavar="FILE",
        help=(
            "save the decision ID, namespace, hash and versions of the row "
            "and record to FILE as JSON"
        ),
    )
    show.add_argument("--history", action="store_true", help="add the review records, oldest first")
    show.add_argument("--json", action="store_true", help="print the server's answer")
    _session_options(show)
    confirm = actions.add_parser(
        "confirm",
        help="confirm a decision as written, by the hash of the text you read",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    correct = actions.add_parser(
        "correct",
        help="edit a decision's outcome, reasoning, alternatives, owner, due date or decision"
        " maker, by the hash of the text you read; a correction confirms the decision as"
        " written, and Loom stops changing it from its sources: later changes wait as"
        " proposed revisions",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    correct.add_argument("--outcome", help="the decision's new outcome")
    correct.add_argument("--reasoning", help="the decision's new reasoning")
    correct.add_argument(
        "--alternative",
        dest="alternatives",
        action="append",
        metavar="TEXT",
        help="a rejected alternative; once per alternative, replacing the decision's list",
    )
    correct.add_argument(
        "--owner",
        type=_named,
        metavar="PERSON",
        help="who carries it out: an email a Loom account holds verified, or a person "
        "address you can read, links the person; other text is kept as a name and is not "
        "linked",
    )
    correct.add_argument("--due", type=_due, metavar="YYYY-MM-DD", help="the date it is due")
    correct.add_argument(
        "--decision-maker",
        dest="decision_maker",
        type=_named,
        metavar="PERSON",
        help="who decided, linked as --owner is",
    )
    correct.add_argument(
        "--clear",
        action="append",
        default=[],
        choices=CLEARABLE,
        help="clear the owner, due date or decision maker; once per field",
    )
    reject = actions.add_parser(
        "reject",
        help="mark a decision wrong, by the hash of the text you read; it leaves search and"
        " is not mined again from its quote",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    reject.add_argument("--reason", default="", help="why it is wrong, kept on the record")
    withdraw = actions.add_parser(
        "withdraw",
        help="withdraw your own confirmation of a decision, or your mark, which reopens it",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    accept = actions.add_parser(
        "accept",
        help="make a decision's proposed revision its current version, confirmed as written,"
        " by the hash of the text you read",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    decline = actions.add_parser(
        "decline",
        help="decline a decision's proposed revision; the decision stays as it is",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    for p_action in (confirm, correct, reject, withdraw, accept, decline):
        p_action.add_argument("memory_id", metavar="ID", help="the decision's memory_id")
        p_action.add_argument("--namespace", required=True, help="its namespace")
        if p_action in (accept, decline):
            p_action.add_argument(
                "--revision",
                required=True,
                metavar="ID",
                help="the proposed_revision_id (loom review list or show)",
            )
        if p_action not in (withdraw, decline):
            given = p_action.add_mutually_exclusive_group()
            given.add_argument(
                "--sha256", help="the content_sha256 of the text you read (loom review show)"
            )
            given.add_argument(
                "--from",
                dest="from_file",
                metavar="FILE",
                help="use the hash and versions saved by `loom review show --save`",
            )
        p_action.add_argument("--note", default="", help="a note kept with the review")
        add_apply_flags(p_action, sends="send decision.review")
        p_action.add_argument("--json", action="store_true", help="print the server's answer")
        _session_options(p_action)


def _add_list(actions: Any) -> None:
    ls = actions.add_parser(
        "list",
        help="list the decisions that wait for a person, newest first",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    ls.add_argument("--namespace", help="the namespace (default: the token's)")
    ls.add_argument("--origin", choices=ORIGINS, help="only decisions from that kind of source")
    ls.add_argument(
        "--kind",
        choices=KINDS,
        help="only the decisions that wait for this (default: proposed_revision, returned,"
        " unconfirmed and people_lead)",
    )
    ls.add_argument("--source", default="", metavar="NAME", help="only one source's items")
    ls.add_argument(
        "--source-uri", default="", metavar="URI", help="only the decisions of one item"
    )
    ls.add_argument(
        "--key", default="", metavar="KEY", help="only the decision with this memory_key"
    )
    ls.add_argument(
        "--mine", action="store_true", help="only decisions you took part in, own or confirmed"
    )
    ls.add_argument(
        "--with-check-flags", action="store_true", help="only decisions with words to check"
    )
    ls.add_argument(
        "--needs-evidence", action="store_true", help="only decisions a steward asked evidence for"
    )
    window = ls.add_mutually_exclusive_group()
    window.add_argument(
        "--window-days",
        type=int,
        default=_DEFAULT_WINDOW_DAYS,
        metavar="D",
        help="only items of the last D days (default 30)",
    )
    window.add_argument("--all-dates", action="store_true", help="items of every date")
    ls.add_argument(
        "--marked-wrong",
        action="store_true",
        help="list the decisions whose mark stands instead, newest mark first, at every date",
    )
    ls.add_argument("--quotes", action="store_true", help="ask for every supporting quote")
    ls.add_argument("--limit", type=int, default=20, metavar="N", help="rows a page (default 20)")
    ls.add_argument("--cursor", default="", help="the cursor a `Next page` line names")
    ls.add_argument("--json", action="store_true", help="print the server's answer")
    _session_options(ls)


def run(args: argparse.Namespace, base_url: str | None) -> int:
    """Run `loom review <action>`; its exit code."""
    if args.action == "list":
        return asyncio.run(_list(args, base_url))
    if args.action == PURGE_ORPHANED:
        return run_purge_orphaned(args, base_url)
    if args.action in REVIEWS:
        return _review(args, base_url)
    answer = asyncio.run(_read(args, base_url))
    return answer if isinstance(answer, int) else _show(args, answer)


def queue_body(args: argparse.Namespace) -> dict[str, Any]:
    """The decision.review_queue arguments `list` sends, without org and namespace. The
    marked-wrong view lists at every date: no window, which its cursor would hold."""
    body: dict[str, Any] = {"limit": args.limit}
    if not args.marked_wrong:
        body["window_days"] = 0 if args.all_dates else args.window_days
    given = {
        "origin": args.origin,
        "kind": args.kind,
        "source": args.source,
        "source_uri": args.source_uri,
        "memory_key": args.key,
        "participant_mine": args.mine,
        "has_check_flags": args.with_check_flags or None,
        "needs_evidence": args.needs_evidence or None,
        "marked_wrong": args.marked_wrong,
        "include_quotes": args.quotes,
        "cursor": args.cursor,
    }
    body.update({k: v for k, v in given.items() if v not in (None, "", False)})
    return body


async def _list(args: argparse.Namespace, base_url: str | None) -> int:
    try:
        async with person_session(args, base_url) as agent:
            if (code := await require_op(agent, "review", QUEUE)) is not None:
                return code
            body = queue_body(args)
            answer = dict(await agent.call(QUEUE, body))
            owners, warning, worklist = (
                await owners_left(agent) if default_view(args) and not args.json else ([], "", {})
            )
            others = None
            whole: dict[str, Any] = {}
            if args.mine and not answer.get("rows") and not args.cursor and not args.json:
                # A page of the caller's items counts only theirs: one row of the
                # list without --mine counts the rest.
                every = {k: v for k, v in body.items() if k != "participant_mine"}
                every["limit"] = 1
                whole = dict(await agent.call(QUEUE, every))
                others = int(whole.get("total") or 0) - int(whole.get("participant_items") or 0)
            namespace = args.namespace or agent.namespace
    except LoomError as e:
        return refused("review", e)
    if args.json:
        print(json.dumps(answer, indent=2, default=str))
    else:
        notes = tuple(
            str(note) for page in (answer, worklist, whole) for note in page.get("degraded") or ()
        )
        if not warning and any(n.startswith(_ACCESS_UNREAD_NOTES) for n in notes):
            warning = _ACCESS_UNREAD
        if not warning and any(n.startswith("decision_people: person_unread") for n in notes):
            warning = (
                "Loom couldn't check some names or contact details. Your list may be incomplete. "
                "Run the command again."
            )
        if any(n.startswith(_OVER_CAP) for n in notes):
            skipped = "Loom left out decisions with too many review records."
            warning = f"{warning}\n{skipped}" if warning else skipped
        lines = render_list(
            answer,
            args,
            namespace=namespace,
            others=others,
            owners=owners,
            checks_unavailable=bool(warning),
        )
        if lines:
            print(line("\n".join(lines)))
    print_notes(answer, worklist, whole)
    if warning:
        print(warning, file=sys.stderr)
    return 0


def default_view(args: argparse.Namespace) -> bool:
    """Only the first page of a general queue includes namespace-wide owner checks."""
    return not (
        args.kind or args.marked_wrong or args.cursor or args.key or args.source_uri or args.source
    )


async def owners_left(
    agent: Agent,
) -> tuple[list[Mapping[str, Any]], str, Mapping[str, Any]]:
    """The namespace's worklist entries of the people who left owning open decisions, of
    the private decisions whose owner can no longer read them and, to an admin, of its
    orphaned decisions, and a warning when a check failed."""
    kinds = (OWNER_INACTIVE, OWNER_UNADMITTED, ORPHANED)
    try:
        answer = await agent.call(WORKLIST, {"kinds": list(kinds)})
    except LoomError as e:
        return [], refusal(f"review: {OWNERS_UNREAD}", e), {}
    entries = answer.get("entries") or ()
    failed = any(
        isinstance(k, Mapping) and k.get("kind") in kinds and k.get("cause") == "unavailable"
        for k in answer.get("not_listed") or ()
    )
    owners = [e for e in entries if isinstance(e, Mapping) and e.get("kind") in kinds]
    return owners, _ACCESS_UNREAD if failed else "", answer


def render_list(
    answer: Mapping[str, Any],
    args: argparse.Namespace,
    *,
    namespace: str,
    others: int | None = None,
    owners: Sequence[Mapping[str, Any]] = (),
    checks_unavailable: bool = False,
) -> list[str]:
    """The lines `list` prints for a decision.review_queue answer: a block per row, then
    a line per person in `owners` who left owning open decisions, one for the private
    decisions whose owner can no longer read them, one for the collection's orphaned
    decisions and, to an admin, one counting the private decisions no one may review, then
    the next page's command; for an empty page, why it is empty and where the rest wait."""
    rows = [r for r in answer.get("rows") or () if isinstance(r, Mapping)]
    out: list[str] = []
    for row in rows:
        out.append(_SEPARATOR.join(_marked_fields(row) if args.marked_wrong else _fields(row)))
        out.append("    " + _outcome_text(row, args, namespace))
        if not args.marked_wrong:
            out.extend("    " + t for t in waiting_lines(row))
    if not rows:
        empty = _empty_line(
            answer,
            args,
            namespace=namespace,
            others=others,
            checks=bool(owners),
            incomplete=checks_unavailable,
        )
        if empty:
            out.append(empty)
    out.extend(owner_left_lines(owners, args, namespace))
    out.extend(unadmitted_lines(owners, args, namespace))
    out.extend(footer_lines(owners, namespace, session_words(args)))
    if (unreviewed := int(answer.get("no_reviewer_count") or 0)) > 0:
        lines = NO_REVIEWER_CAPPED if answer.get("no_reviewer_capped") else NO_REVIEWER_LINES
        out.append(lines[unreviewed > 1].format(n=unreviewed))
    if rows and any(str(n).startswith(_ACTIONS_UNREAD_NOTES) for n in answer.get("degraded") or ()):
        out.append(ACTIONS_UNREAD)
    if cursor := answer.get("next_cursor"):
        out.append(f"Next page: {list_command(args, namespace, cursor=str(cursor))}")
    return out


def owner_left_lines(
    owners: Sequence[Mapping[str, Any]], args: argparse.Namespace, namespace: str
) -> list[str]:
    """`Ana Diaz left: 3 open decisions need a new owner; <command>` per worklist entry,
    the command listing the decisions whose owner left."""
    owners = [e for e in owners if e.get("kind", OWNER_INACTIVE) == OWNER_INACTIVE]
    if not owners:
        return []
    words = ["loom", "review", "list", *option("--namespace", namespace), "--kind"]
    command = printed_command([*words, "owner_inactive"], session_words(args))
    out = []
    for entry in owners:
        n = int(entry.get("open_count") or 0)
        label = _one_line(str(entry.get("label") or "")) or "An owner"
        need = "decision needs" if n == 1 else "decisions need"
        out.append(f"{label} left: {n} open {need} a new owner; {command}")
    return out


def unadmitted_lines(
    entries: Sequence[Mapping[str, Any]], args: argparse.Namespace, namespace: str
) -> list[str]:
    """`<n> private decisions have an owner who can no longer read them; <command>` for
    the `decision_owner_unadmitted` entry, the command listing them; `at least <n> ...` for
    an entry whose read stopped at its bound (`state` `capped`)."""
    found = [e for e in entries if e.get("kind") == OWNER_UNADMITTED]
    if not found:
        return []
    words = ["loom", "review", "list", *option("--namespace", namespace), "--kind"]
    command = printed_command([*words, "owner_unadmitted"], session_words(args))
    return [_unadmitted_line(e, command) for e in found]


def _unadmitted_line(entry: Mapping[str, Any], command: str) -> str:
    """One `decision_owner_unadmitted` entry's line, by its count and state."""
    n = int(entry.get("open_count") or 0)
    lines = UNADMITTED_CAPPED if entry.get("state") == "capped" else UNADMITTED_LINES
    return lines[n != 1].format(n=n, command=command)


def _outcome_text(row: Mapping[str, Any], args: argparse.Namespace, namespace: str) -> str:
    """A row's second line: its outcome, or for a sensitive decision the `show` command
    that reads it, since the list leaves the text out."""
    if row.get("sensitivity") != "high":
        return _one_line(str(row.get("outcome") or ""))
    words = [
        "loom",
        "review",
        "show",
        str(row.get("memory_id") or ""),
        *option("--namespace", namespace),
    ]
    return SENSITIVE_OUTCOME.format(command=printed_command(words, session_words(args)))


def _correction_refusal(answer: Mapping[str, Any]) -> str:
    messages = answer.get("review_refusal_text")
    if isinstance(messages, Mapping) and messages.get("correct"):
        return str(messages["correct"])
    confirmation = answer.get("confirmation")
    if isinstance(confirmation, Mapping) and confirmation.get("marked_wrong"):
        return "This decision was marked wrong. Reopen it before correcting it."
    return ""


def waiting_lines(row: Mapping[str, Any]) -> list[str]:
    """A waiting row's lines after its outcome: its people when they wait, then its
    proposed revision's head and the fields it changes, by name alone for a sensitive
    decision, whose list serves none of their words, and what settles a stale one."""
    out = []
    refusals = row.get("review_refusals")
    if isinstance(refusals, Mapping) and "no_reviewer" in refusals.values():
        out.append(_correction_refusal(row) or "No eligible reviewer.")
    returned = row.get("returned")
    if "returned" in _kinds(row) and isinstance(returned, Mapping):
        out.append(returned_line(returned))
    owners = {"people_lead", "owner_inactive", "owner_unadmitted"}
    if owners & set(_kinds(row)) and (people := people_lines(row)):
        out.append("; ".join(people))
    revision = row.get("proposed_revision")
    if isinstance(revision, Mapping):
        head = revision_head(revision)
        if row.get("sensitivity") == "high":
            names = [str(c.get("field") or "") for c in _changes(revision)]
            out.append(f"{head}: changes {', '.join(names)}")
        else:
            out.append(f"{head}:")
            out.extend("  " + t for t in revision_changes(revision))
        if revision.get("stale"):
            out.append(STALE_REVISION)
    return out


def returned_line(returned: Mapping[str, Any]) -> str:
    """What a `returned` row says: a version kept by you, by the person named, or for
    another reason, was re-derived, and its kept text moved where only its document's
    readers see it."""
    rederived = "was re-derived from the collection's other sources."
    if returned.get("by_you"):
        return (
            f"A version you confirmed {rederived} Your confirmed text moved to a decision"
            " only its document's readers see."
        )
    if by := str(returned.get("confirmed_by") or ""):
        return (
            f"A version {actor_text(by)} confirmed {rederived} The confirmed text moved to a"
            " decision only its document's readers see."
        )
    return (
        f"A kept version {rederived} The kept text moved to a decision only its document's"
        " readers see."
    )


def _kinds(row: Mapping[str, Any]) -> list[str]:
    kinds = row.get("kinds") or row.get("review_kinds")
    return [str(k) for k in kinds] if isinstance(kinds, list) else []


def people_lines(row: Mapping[str, Any]) -> list[str]:
    """`Decision maker: Ben (Confirmed by a person)`, then the owner's and the due date's
    lines, for the people fields the decision holds, each with how it is known."""
    out = []
    for name, label in PEOPLE_LABELS.items():
        if value := _one_line(str(row.get(name) or "")):
            how = BASIS_WORDS.get(str(row.get(f"{name}_basis") or ""), "")
            out.append(f"{label}: {value}" + (f" ({how})" if how else ""))
    return out


def revision_head(revision: Mapping[str, Any]) -> str:
    """`Proposed revision <id> from <its source's title>, said <date>`, the source named
    by its kind when its title is not served."""
    source = revision.get("source")
    source = source if isinstance(source, Mapping) else {}
    title = _one_line(str(source.get("title") or ""))
    origin = str(source.get("origin") or "")
    head = f"Proposed revision {revision.get('proposed_revision_id') or ''}"
    head += f" from {title}" if title else f" {FROM_WORDS.get(origin, 'from a document')}"
    said = _date(revision.get("said_at"))
    return head + (f", said {said}" if said else "")


def _changes(revision: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    changes = revision.get("changes")
    return [c for c in changes if isinstance(c, Mapping)] if isinstance(changes, list) else []


def revision_changes(revision: Mapping[str, Any]) -> list[str]:
    """One `<field>: <current> -> <proposed>` line per field the revision changes."""
    return [
        f"{c.get('field') or ''}: {_field_text(_one_line(str(c.get('current') or '')))}"
        f" -> {_field_text(_one_line(str(c.get('proposed') or '')))}"
        for c in _changes(revision)
    ]


def _fields(row: Mapping[str, Any]) -> list[str]:
    """The seven fields of a waiting row's first line, the six of the confirmation state
    first and what the decision waits for last, so a script that reads the six keeps them;
    a sensitive decision's check flags, which the list leaves out, print `-`, and so does
    what it waits for from a server that serves no kinds."""
    confirmation = row.get("confirmation")
    state = confirmation.get("state") if isinstance(confirmation, Mapping) else ""
    quote = row.get("quote")
    said = ""
    if isinstance(quote, Mapping):
        said = f"{quote.get('speaker') or ''} {quote.get('offset_text') or ''}"
    high = row.get("sensitivity") == "high"
    return [
        _field(row.get("memory_id")),
        _field(state),
        _field(row.get("origin")),
        _field(_item_text(row.get("item"))),
        _field(said),
        _field("" if high else flags_text(row.get("check_flags"))),
        _field(", ".join(KIND_WORDS.get(k, k) for k in _kinds(row))),
    ]


def _marked_fields(row: Mapping[str, Any]) -> list[str]:
    """The four fields of a marked-wrong row's first line: who marked it and when, as one."""
    confirmation = row.get("confirmation")
    mark = confirmation.get("marked_wrong") if isinstance(confirmation, Mapping) else None
    mark = mark if isinstance(mark, Mapping) else {}
    marked = f"marked wrong by {actor_text(str(mark.get('actor') or ''))} {_date(mark.get('at'))}"
    item = row.get("item")
    title = item.get("title") if isinstance(item, Mapping) else ""
    return [
        _field(row.get("memory_id")),
        _field(marked),
        _field(row.get("origin")),
        _field(title),
    ]


def _item_text(item: object) -> str:
    if not isinstance(item, Mapping):
        return ""
    return " ".join(p for p in (str(item.get("title") or ""), _date(item.get("item_time"))) if p)


def flags_text(flags: object) -> str:
    """`check flags: 18(number) Russia(name, may be Rusk)` for the open flags, one entry
    per text as `check_lines` groups them; `check flags: none` without one."""
    words = []
    for group in open_flags(flags):
        lead = _lead(group)
        about = FLAG_WORDS.get(str(lead.get("category") or ""), "the word").removeprefix("the ")
        if near := _suggestion(group):
            about += f", may be {near}"
        words.append(f"{_one_line(str(lead.get('text') or ''))}({about})")
    return "check flags: " + (" ".join(words) if words else "none")


def open_flags(flags: object) -> list[list[Mapping[str, Any]]]:
    """The flags no person reviewed, grouped by their text (whitespace and case aside), in
    the order the server serves them."""
    groups: dict[str, list[Mapping[str, Any]]] = {}
    for f in flags if isinstance(flags, list) else ():
        if isinstance(f, Mapping) and not f.get("reviewed"):
            groups.setdefault(_one_line(str(f.get("text") or "")).casefold(), []).append(f)
    return list(groups.values())


def check_lines(flags: object) -> list[str]:
    """One line per text of the open flags, as agent text prints it: "Check the number 18
    at 0:05 into recording 2 of 2", ", it may be Rusk" when a flag on the text is close to
    a glossary term; the place in the recording is the first flag's served offset_text."""
    out = []
    for group in open_flags(flags):
        lead = _lead(group)
        line = f"Check {FLAG_WORDS.get(str(lead.get('category') or ''), 'the word')} "
        line += _one_line(str(lead.get("text") or ""))
        if at := str(group[0].get("offset_text") or ""):
            line += f" at {at}"
        if near := _suggestion(group):
            line += f", it may be {near}"
        out.append(line)
    return out


def _lead(group: Sequence[Mapping[str, Any]]) -> Mapping[str, Any]:
    """The flag that names a text's category: the first that is not a near-term flag."""
    return next((f for f in group if f.get("category") != "term_near"), group[0])


def _suggestion(group: Sequence[Mapping[str, Any]]) -> str:
    near = next((f.get("suggestion") for f in group if f.get("category") == "term_near"), "")
    return _one_line(str(near or ""))


def _field(value: object) -> str:
    """A first-line field: its whitespace runs as one space, `-` when empty."""
    return _one_line(str(value or "")) or _EMPTY_FIELD


def _one_line(text: str) -> str:
    return " ".join(text.split())


def _date(raw: object) -> str:
    """`YYYY-MM-DD` of an ISO-8601 time, UTC; '' for none."""
    return _utc(raw)[:10] if raw else ""


def _empty_line(
    answer: Mapping[str, Any],
    args: argparse.Namespace,
    *,
    namespace: str,
    others: int | None,
    checks: bool,
    incomplete: bool,
) -> str:
    """Keep links to results we can count when another check failed."""
    if answer.get("next_cursor"):
        return EMPTY_PART
    if args.marked_wrong:
        return "" if incomplete else NONE_MARKED
    origin = args.origin or ""
    older = int(answer.get("older_total") or 0)
    if args.mine:
        text = "" if incomplete else EMPTY_MINE.get(origin, EMPTY_MINE[""])
        if others:
            mine = list_command(args, namespace, mine=False)
            text = f"{text} {others} other{'s' if others != 1 else ''} wait: {mine}".lstrip()
        return text
    if older and not args.cursor:
        days = args.window_days
        wide = list_command(args, namespace, all_dates=True)
        noun = "older decision waits" if older == 1 else "older decisions wait"
        lead = "" if incomplete else f"None from the last {days} days. "
        return f"{lead}{older} {noun}: {wide}"
    if incomplete:
        return ""
    explained = checks or bool(answer.get("no_reviewer_count"))
    narrowed = (
        args.key
        or args.source_uri
        or args.source
        or args.with_check_flags
        or args.needs_evidence
        or args.window_days != _DEFAULT_WINDOW_DAYS
    )
    if not args.kind and (narrowed or (origin and explained)):
        return "No decisions match these filters."
    if not args.kind and explained:
        return ""
    return EMPTY_KIND.get(args.kind or "") or EMPTY.get(origin, EMPTY[""])


def list_command(
    args: argparse.Namespace,
    namespace: str,
    *,
    cursor: str = "",
    mine: bool | None = None,
    all_dates: bool = False,
) -> str:
    """The `loom review list` command of `args`, with `cursor`, without --mine when `mine`
    is False, and listing every date with `all_dates`, with the run's session options."""
    words = ["loom", "review", "list", *option("--namespace", namespace)]
    flags = (
        ("--origin", args.origin),
        ("--kind", args.kind),
        ("--source", args.source),
        ("--source-uri", args.source_uri),
        ("--key", args.key),
    )
    for flag, value in flags:
        if value:
            words += option(flag, value)
    if args.mine if mine is None else mine:
        words.append("--mine")
    if args.with_check_flags:
        words.append("--with-check-flags")
    if args.needs_evidence:
        words.append("--needs-evidence")
    if args.marked_wrong:
        words.append("--marked-wrong")
    elif args.all_dates or all_dates:
        words.append("--all-dates")
    elif args.window_days != _DEFAULT_WINDOW_DAYS:
        words += ["--window-days", str(args.window_days)]
    if args.quotes:
        words.append("--quotes")
    if args.limit != 20:
        words += ["--limit", str(args.limit)]
    if cursor:
        words += option("--cursor", cursor)
    return printed_command(words, session_words(args))


async def _read(args: argparse.Namespace, base_url: str | None) -> dict[str, Any] | int:
    """The decision as memory.get_by_id answers it, or the exit code of a refusal."""
    body: dict[str, Any] = {"memory_id": args.memory_id}
    if args.history:
        body["include_reviews"] = True
    if args.save:
        body["include_review_text"] = True
    try:
        async with person_session(args, base_url) as agent:
            if (code := await require_op(agent, "review", OP)) is not None:
                return code
            answer = dict(await agent.call(OP, body))
            if args.save:
                # The edit read pairs the version with its owner. Keep show's usual output.
                answer.pop("review_text", None)
            return answer
    except LoomError as e:
        return refused("review", e)


def _show(args: argparse.Namespace, answer: dict[str, Any]) -> int:
    stamp = answer.pop("review_record_version", None) if args.save else None
    if args.json:
        print(json.dumps(answer, indent=2, default=str))
        if not args.save:
            print_notes(answer)
            return 0 if answer.get("found") else 1
    if not answer.get("found") or answer.get("memory_type") != "decision":
        print(
            _escaped(f"loom review show: no decision {args.memory_id} that you can read"),
            file=sys.stderr,
        )
        return 1
    if not args.json:
        print(line("\n".join(render_show(answer, history=args.history))))
    if args.save:
        memory_id = str(answer.get("memory_id") or args.memory_id)
        namespace = str(answer.get("namespace") or "")
        saved = {
            "memory_id": memory_id,
            "namespace": namespace,
            "content_sha256": str(answer.get("content_sha256") or ""),
        }
        if answer.get("version_text") is not None:
            saved["version_text"] = str(answer["version_text"])
        if stamp is not None:
            saved["review_record_version"] = str(stamp)
        try:
            Path(args.save).write_text(json.dumps(saved, indent=2) + "\n", encoding="utf-8")
        except OSError as exc:
            print(_escaped(f"loom review: cannot save {args.save}: {exc}"), file=sys.stderr)
            return 1
        if not args.json:
            confirm = ["loom", "review", "confirm", memory_id, *option("--namespace", namespace)]
            then = printed_command(
                [*confirm, *option("--from", str(args.save)), "--apply"], session_words(args)
            )
            print(line(f"Saved {args.save}. Confirm with: {then}"))
    print_notes(answer)
    return 0


def _review(args: argparse.Namespace, base_url: str | None) -> int:
    """`loom review confirm|withdraw`: without --apply the arguments it would send; a
    confirm names the hash of the text reviewed, or at a terminal reads the decision and
    asks before it sends that hash."""
    body: dict[str, Any] = {"memory_id": args.memory_id, "action": args.action}
    if args.note:
        body["note"] = args.note
    if args.action in REVISED:
        body["proposed_revision_id"] = args.revision
    if args.action == "correct":
        if both := set_and_cleared(args):
            print(f"loom review: `correct` both sets and clears {', '.join(both)}", file=sys.stderr)
            return 2
        fields = corrected(args)
        if not fields:
            print(
                "loom review: `correct` needs --outcome, --reasoning, --alternative, --owner,"
                " --due, --decision-maker or --clear",
                file=sys.stderr,
            )
            return 2
        body["fields"] = fields
    if args.action == "reject" and args.reason:
        body["reason"] = args.reason
    if args.action in HASHED:
        given = _given_match(args)
        if isinstance(given, int):
            return given
        if not given and not sys.stdin.isatty():
            print(
                f"loom review: `{args.action}` needs --sha256 or --from FILE off a terminal: "
                "read the hash with loom review show.",
                file=sys.stderr,
            )
            return 2
        body.update(given)
    if "if_match_sha256" not in body and args.action in HASHED:
        return asyncio.run(_asked(args, base_url, body))
    if args.dry_run:
        _would_send(args, body)
        return 0
    return asyncio.run(_send(args, base_url, body))


def _cleared(args: argparse.Namespace) -> list[str]:
    """The people fields --clear names, by their field names."""
    return [name.replace("-", "_") for name in getattr(args, "clear", None) or ()]


def set_and_cleared(args: argparse.Namespace) -> list[str]:
    """The flags of the people fields a `correct` both sets and clears."""
    named = [n for n in _cleared(args) if getattr(args, n, None) is not None]
    return [f"--{n.replace('_', '-')}" for n in dict.fromkeys(named)]


def corrected(args: argparse.Namespace) -> dict[str, Any]:
    """The fields a `correct` sends: those its flags give, and '' for each people field
    --clear names, which clears it."""
    fields: dict[str, Any] = {}
    for name in ("outcome", "reasoning", "alternatives", *PEOPLE_FIELDS):
        value = getattr(args, name, None)
        if value is not None:
            fields[name] = value
    return fields | dict.fromkeys(_cleared(args), "")


def _named(text: str) -> str:
    """--owner's and --decision-maker's value: a name; an empty one is --clear's."""
    if not text.strip():
        raise argparse.ArgumentTypeError("an empty name: clear the field with --clear")
    return text


def _due(text: str) -> str:
    """--due's value: a YYYY-MM-DD date; an empty one is --clear's."""
    try:
        if len(text) != 10:
            raise ValueError(text)
        date.fromisoformat(text)
    except ValueError as e:
        raise argparse.ArgumentTypeError(f"not a YYYY-MM-DD date: {text!r}") from e
    return text


def _match(sha: str, read: Mapping[str, Any]) -> dict[str, Any]:
    """The text hash and, for a saved or interactive review, the version shown."""
    match: dict[str, Any] = {"if_match_sha256": sha}
    version = read.get("version_text", read.get("version"))
    if version is not None:
        match["if_version"] = version
    if read.get("review_record_version") is not None:
        match["if_record_version"] = read["review_record_version"]
    return match


def _same_decision(saved_id: object, asked_id: str) -> bool:
    """A read returns the canonical UUID even when the caller left out the dashes."""
    if not isinstance(saved_id, str):
        return False
    try:
        return UUID(saved_id) == UUID(asked_id)
    except ValueError:
        return False


def _given_match(args: argparse.Namespace) -> dict[str, Any] | int:
    """The preconditions given by --sha256 or --from FILE, or a file error."""
    if args.sha256:
        return _match(str(args.sha256), {})
    if not args.from_file:
        return {}
    try:
        saved = json.loads(Path(args.from_file).read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        print(_escaped(f"loom review: cannot read {args.from_file}: {e}"), file=sys.stderr)
        return 1
    if not isinstance(saved, dict) or not saved.get("content_sha256"):
        print(_escaped(f"loom review: {args.from_file} holds no content_sha256"), file=sys.stderr)
        return 1
    if "memory_id" in saved and not _same_decision(saved["memory_id"], args.memory_id):
        print("loom review: the saved file belongs to a different decision", file=sys.stderr)
        return 1
    if args.namespace and saved.get("namespace") and saved["namespace"] != args.namespace:
        print("loom review: the saved file belongs to a different namespace", file=sys.stderr)
        return 1
    return _match(str(saved["content_sha256"]), saved)


def _would_send(args: argparse.Namespace, body: Mapping[str, Any]) -> None:
    sent = {"namespace": args.namespace, **body}
    if args.json:
        # The hint goes to stderr, so stdout holds the JSON alone.
        print(json.dumps(sent, indent=2))
        print(APPLY_HINT, file=sys.stderr)
        return
    print(line(f"would send {REVIEW} {json.dumps(sent)}"))
    print(APPLY_HINT)


async def _asked(args: argparse.Namespace, base_url: str | None, body: dict[str, Any]) -> int:
    """The terminal path: read the decision, print it with its full hash, and send the
    review of that hash only when the person answers yes; the answer stands for --apply."""
    try:
        async with person_session(args, base_url) as agent:
            if (code := await require_op(agent, "review", OP, REVIEW)) is not None:
                return code
            read: dict[str, Any] = {"memory_id": args.memory_id, "include_review_text": True}
            answer = dict(await agent.call(OP, read))
            sha = str(answer.get("content_sha256") or "")
            if not answer.get("found") or answer.get("memory_type") != "decision" or not sha:
                print(
                    _escaped(f"loom review: no decision {args.memory_id} that you can read"),
                    file=sys.stderr,
                )
                return 1
            current = answer.get("review_text")
            if "fields" in body and not isinstance(current, Mapping):
                why = _correction_refusal(answer) or (
                    "cannot read this decision for editing. "
                    "Reload it and check your access to the source."
                )
                print(_escaped(f"loom review: {why}"), file=sys.stderr)
                print_notes(answer)
                return 1
            if args.json:
                print(json.dumps(answer, indent=2, default=str))
            else:
                print(line("\n".join(render_show(answer))))
            if "fields" in body:
                print(line("\n".join(change_lines(current, body["fields"], people=answer))))
            if not _yes(f"Send {args.action} for this text? [y/N] "):
                print(NOTHING_SENT, file=sys.stderr)
                return 1
            return await _sent(args, agent, {**body, **_match(sha, answer)})
    except LoomError as e:
        return refused("review", e)


def change_lines(
    current: Mapping[str, Any] | None,
    fields: Mapping[str, Any],
    *,
    people: Mapping[str, Any] | None = None,
) -> list[str]:
    """One `<field>: <old> -> <new>` line per field a correction sends: a text field's old
    value as `current` (the record) holds it, a people field's as `people` (the read of
    the decision) serves it, where an absent one is none."""
    out = []
    for name, new in fields.items():
        if name in PEOPLE_FIELDS and people is not None:
            old: object = people.get(name) or ""
        else:
            old = current.get(name) if current is not None else None
        out.append(f"{name}: {_field_text(old)} -> {_field_text(new)}")
    return out


def _field_text(value: object) -> str:
    if value is None:
        return UNREAD_FIELD
    if isinstance(value, list):
        return "; ".join(str(v) for v in value) or "(none)"
    return str(value) or "(none)"


def _yes(question: str) -> bool:
    print(question, end="", file=sys.stderr)
    sys.stderr.flush()
    return sys.stdin.readline().strip().lower() in _YES


async def _send(args: argparse.Namespace, base_url: str | None, body: dict[str, Any]) -> int:
    try:
        async with person_session(args, base_url) as agent:
            if (code := await require_op(agent, "review", REVIEW)) is not None:
                return code
            return await _sent(args, agent, body)
    except LoomError as e:
        return refused("review", e)


async def _sent(args: argparse.Namespace, agent: Agent, body: dict[str, Any]) -> int:
    """Send the review and print what it did; 1, with the server's message and reason
    printed, when it answered with an error."""
    try:
        answer = await agent.call(REVIEW, body)
    except LoomError as e:
        print(refusal("review", e), file=sys.stderr)
        if (
            "if_version" in body or "if_record_version" in body
        ) and e.code == "PRECONDITION_FAILED":
            print(
                "Read the decision again and check the current details before retrying.",
                file=sys.stderr,
            )
        return 1
    if args.json:
        print(json.dumps(dict(answer), indent=2, default=str))
    else:
        text = review_text(
            args.action, answer, namespace=args.namespace, session=session_words(args)
        )
        sent = people_sent_lines(body.get("fields") or {}, answer)
        print(line("\n".join([text, *sent])))
    print_notes(dict(answer))
    return 0


def review_text(
    action: str, answer: Mapping[str, Any], *, namespace: str = "", session: Sequence[str]
) -> str:
    """What a sent review did, in words: who the confirm, correction or accepted revision
    is recorded under and the check flags it marked as checked, that the decision was
    marked wrong and how to withdraw the mark (a command with the run's `session`
    options), that it was reopened, that the confirmation was withdrawn, or that the
    revision was declined."""
    if action == "decline":
        return DECLINED
    if action == "withdraw":
        if answer.get("reopened"):
            return REOPENED_AS_ADMIN if answer.get("as_admin") else REOPENED_TEXT
        return WITHDRAWN
    if action == "reject":
        mid = str(answer.get("memory_id") or "")
        ns = namespace or str(answer.get("namespace") or "")
        words = ["loom", "review", "withdraw", mid, *option("--namespace", ns), "--apply"]
        return f"Marked as wrong. Withdraw the mark with: {printed_command(words, session)}"
    actor = str(answer.get("actor") or "")
    if actor.startswith("process:"):
        return f"Checked by {actor_text(actor)}."
    who = actor_text(actor) + (" (participant)" if answer.get("participant") else "")
    if action in ("correct", "accept"):
        sha = str(answer.get("content_sha256") or "")
        if action == "accept":
            return f"{ACCEPTED} Confirmed by {who}. content_sha256 {sha}"
        return f"Edited and confirmed by {who}. content_sha256 {sha}"
    out = f"Confirmed by {who}." if actor else "Confirmed."
    flags = int(answer.get("check_flags_reviewed") or 0)
    if flags:
        out += f" {flags} check flag{'s' if flags != 1 else ''} marked as checked."
    return out


def people_sent_lines(fields: Mapping[str, Any], answer: Mapping[str, Any]) -> list[str]:
    """One line per people field a correction sent, as the answer's `stored_people` holds it:
    `Owner: Ana Diaz (not linked to a person)`, `(linked to entity:person/ana)` for a
    person the server linked whose address you can read, `(linked to a person)` for one
    whose address you cannot, the due date as stored, and `(none)` for one cleared."""
    people = answer.get("stored_people")
    if not isinstance(people, Mapping):
        return []
    unlinked = people.get("unlinked")
    unlinked = unlinked if isinstance(unlinked, list) else []
    out = []
    for name, label in PEOPLE_LABELS.items():
        if name not in fields:
            continue
        value = _one_line(str(people.get(name) or ""))
        if not value or name == "due":
            out.append(f"{label}: {value or '(none)'}")
        elif name in unlinked:
            out.append(f"{label}: {value} (not linked to a person)")
        else:
            address = _one_line(str(people.get(f"{name}_address") or ""))
            out.append(f"{label}: {value} (linked to {address or 'a person'})")
    return out


def render_show(answer: Mapping[str, Any], *, history: bool = False) -> list[str]:
    """The lines `show` prints for a decision as memory.get_by_id answers it."""
    out = [_statement(answer.get("value"))]
    origin = str(answer.get("origin") or "recorded")
    confirmation = REVIEWS_UNREAD if reviews_unread(answer) else confirmation_text(answer)
    out.append(" · ".join([ORIGIN_WORDS.get(origin, origin), confirmation]))
    # Why a review is closed to the caller, in the server's words: the CLI keeps none.
    refusals = answer.get("review_refusal_text")
    if isinstance(refusals, Mapping):
        out.extend(dict.fromkeys(str(t) for t in refusals.values() if t))
    if kinds := _kinds(answer):
        out.append("Waits for: " + ", ".join(KIND_WORDS.get(k, k) for k in kinds))
    quote = answer.get("quote")
    if isinstance(quote, Mapping):
        out.extend(_quote_lines(quote))
    out.extend(people_lines(answer))
    if answer.get("source_gone"):
        out.append("Its source was removed: the quote can no longer be checked.")
    out.extend(check_lines(answer.get("check_flags")))
    revision = answer.get("proposed_revision")
    if isinstance(revision, Mapping):
        out.extend(revision_lines(revision))
    if sha := answer.get("content_sha256"):
        out.append(f"content_sha256 {sha}")
    if history:
        # No list: the records went unread or past the cap, or a server a release behind
        # ignored include_reviews.
        reviews = answer.get("reviews")
        out.extend(history_lines(reviews) if isinstance(reviews, list) else [HISTORY_UNREAD])
    return out


def reviews_unread(answer: Mapping[str, Any]) -> bool:
    """The answer's confirmation is not the records': its `degraded` notes say they went
    unread or past the cap, or it serves none (a server a release behind)."""
    degraded = answer.get("degraded")
    notes = degraded if isinstance(degraded, list) else ()
    return not isinstance(answer.get("confirmation"), Mapping) or any(
        str(n).startswith(_UNREAD_NOTES) for n in notes
    )


def _statement(value: object) -> str:
    return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)


def confirmation_text(answer: Mapping[str, Any]) -> str:
    """The decision's confirmation, in words: its state, who stands behind it, and what
    else holds (a process's check, a request for evidence, a standing mark)."""
    c = answer.get("confirmation") or {}
    names = [_person(b) for b in c.get("by") or ()]
    state = str(c.get("state") or "unconfirmed")
    if state == "corrected" and names:
        parts = [f"corrected by {_joined(names)}"]
    elif state == "confirmed" and names:
        parts = [f"confirmed by {_joined(names)}"]
    else:
        parts = ["unconfirmed"]
        if c.get("stale_review"):
            parts.append("confirmed at an earlier text")
    if c.get("process_checked"):
        parts.append("checked by a process")
    if c.get("needs_evidence"):
        parts.append("a steward asked for evidence")
    if mark := c.get("marked_wrong"):
        parts.append(f"marked wrong by {actor_text(str(mark.get('actor') or ''))}")
    return " · ".join(parts)


def _person(by: Mapping[str, Any]) -> str:
    name = actor_text(str(by.get("actor") or ""))
    return f"{name} (participant)" if by.get("participant") else name


def _joined(names: Sequence[str]) -> str:
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]


def revision_lines(revision: Mapping[str, Any]) -> list[str]:
    """A proposed revision as `show` prints it: its id, source and date, a line per field
    it changes, what settles a stale one, its source's link, then each quote it rests
    on."""
    out = [f"{revision_head(revision)}:"]
    out.extend("  " + t for t in revision_changes(revision))
    if revision.get("stale"):
        out.append(STALE_REVISION)
    source = revision.get("source")
    if isinstance(source, Mapping) and source.get("link"):
        out.append(f"Source: {source['link']}")
    for quote in revision.get("quotes") or ():
        if isinstance(quote, Mapping):
            out.extend(_quote_lines(quote, label="Revision quote"))
    return out


def _quote_lines(quote: Mapping[str, Any], *, label: str = "Quote") -> list[str]:
    """The quote's heading (speaker, offset as served, UTC time), its words indented, and
    its link; a recording link opens the recording at its start."""
    head = [
        p
        for p in (
            str(quote.get("speaker") or ""),
            str(quote.get("offset_text") or ""),
            _utc(quote.get("said_at")),
        )
        if p
    ]
    out = [(f"{label}, " + " · ".join(head) if head else label) + ":"]
    out.extend(f"  {t}" for t in str(quote.get("text") or "").splitlines() or [""])
    if link := quote.get("link"):
        start = " (opens at the start)" if quote.get("link_kind") == "recording" else ""
        out.append(f"Open: {link}{start}")
    return out


def history_lines(reviews: Sequence[Mapping[str, Any]]) -> list[str]:
    """One line per review record, oldest first, with the fields a correction changed and
    the people fields a confirm turned confirmed, a correction's text before and after it,
    and a reason or note when the server served them."""
    actions = {str(r.get("review_id") or ""): str(r.get("action") or "") for r in reviews}
    out: list[str] = []
    for r in reviews:
        action = str(r.get("action") or "")
        word = ACTION_WORDS.get(action, action)
        withdraws = str(r.get("withdraws") or "")
        admin = AS_ADMIN in (r.get("fields") or ())
        if action == "withdraw" and (
            actions.get(withdraws) == "reject" or (admin and not withdraws)
        ):
            word = REOPENED
        who = actor_text(str(r.get("actor") or ""))
        if r.get("participant"):
            who += " (participant)"
        if admin:
            who += " (namespace admin)"
        head = f"{_utc(r.get('at'))}  {word:<14}  {who}"
        if action in _FIELDS_WORDS and r.get("fields"):
            head += f"  {_FIELDS_WORDS[action]}: {', '.join(r['fields'])}"
        if r.get("reason"):
            head += f"  reason: {r['reason']}"
        out.append(head)
        if action == "correct":
            out.append(f"    before: {_text(r.get('before'))}")
            out.append(f"    after:  {_text(r.get('after'))}")
        if r.get("note"):
            out.append(f"    note: {r['note']}")
    return out


def _text(value: object) -> str:
    return NO_TEXT if value is None else str(value)


def _utc(raw: object) -> str:
    """An ISO-8601 time or a datetime as `YYYY-MM-DD HH:MM UTC`; '' for none."""
    at = raw
    if isinstance(raw, str) and raw:
        try:
            at = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            return raw
    if not isinstance(at, datetime):
        return ""
    at = at if at.tzinfo else at.replace(tzinfo=UTC)
    return at.astimezone(UTC).strftime("%Y-%m-%d %H:%M UTC")
