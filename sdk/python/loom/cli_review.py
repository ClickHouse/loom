"""`loom review`: read a decision with the quote it was mined from, its confirmation and
its review history.

  loom review show 6b47c9b7-1f0e-4c51-9d2a-0d3c2f6e8a11 --namespace eng --save d.json
  loom review show 6b47c9b7-1f0e-4c51-9d2a-0d3c2f6e8a11 --namespace eng --history

`show` reads the decision with memory.get_by_id and prints it, its origin, the quote with
its speaker, offset and UTC time, its check flags, its confirmation and the full
content_sha256. `--save FILE` writes {memory_id, namespace, content_sha256}.
`--history` adds the review records, oldest first: who confirmed, corrected, marked it
wrong or withdrew, when, and for a correction the text before and after it. A reject's
reason and a reviewer's note are printed to writers of the namespace only. When the
server could not read the review records, the confirmation and the history say so.
`--json` prints the server's answer.

Exit 0 for a decision printed, 1 when no decision with that id can be read, 2 when the
server refused the read or could not be reached.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from loom.cli_curator import _session_options
from loom.cli_docs import _escaped, line
from loom.cli_output import print_notes
from loom.cli_person import person_session, refused, require_op
from loom.cli_text import actor_text
from loom.errors import LoomError

OP = "memory.get_by_id"
# Where a decision came from, as the dashboard's origin badge words it.
ORIGIN_WORDS: Mapping[str, str] = {
    "meeting": "From a meeting transcript",
    "chat": "From Slack",
    "document": "From a document",
    "recorded": "Recorded",
}
# What each review record did, as its history line words it.
ACTION_WORDS: Mapping[str, str] = {
    "confirm": "confirmed",
    "correct": "corrected",
    "reject": "marked wrong",
    "withdraw": "withdrew",
    "cleared": "cleared",
    "process_checked": "checked",
    "needs_evidence": "asked for evidence",
}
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
_UNREAD_NOTES = ("decision_trust: review_records_unread", "decision_trust: review_records_over_cap")


def add_parser(sub: Any) -> None:
    p = sub.add_parser(
        "review",
        help="read a meeting or chat decision with its quote, confirmation and review history",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    actions = p.add_subparsers(dest="action", required=True)
    show = actions.add_parser(
        "show",
        help="print a decision with its quote, check flags, confirmation and content_sha256",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    show.add_argument("memory_id", metavar="MEMORY_ID", help="the decision's memory_id")
    show.add_argument("--namespace", help="its namespace (default: the token's)")
    show.add_argument(
        "--save",
        metavar="FILE",
        help="write the decision's memory_id, namespace and content_sha256 to FILE as JSON",
    )
    show.add_argument("--history", action="store_true", help="add the review records, oldest first")
    show.add_argument("--json", action="store_true", help="print the server's answer")
    _session_options(show)


def run(args: argparse.Namespace, base_url: str | None) -> int:
    """Run `loom review <action>`; its exit code."""
    answer = asyncio.run(_read(args, base_url))
    return answer if isinstance(answer, int) else _show(args, answer)


async def _read(args: argparse.Namespace, base_url: str | None) -> dict[str, Any] | int:
    """The decision as memory.get_by_id answers it, or the exit code of a refusal."""
    body: dict[str, Any] = {"memory_id": args.memory_id}
    if args.history:
        body["include_reviews"] = True
    try:
        async with person_session(args, base_url) as agent:
            if (code := await require_op(agent, "review", OP)) is not None:
                return code
            return dict(await agent.call(OP, body))
    except LoomError as e:
        return refused("review", e)


def _show(args: argparse.Namespace, answer: dict[str, Any]) -> int:
    if args.json:
        print(json.dumps(answer, indent=2, default=str))
        print_notes(answer)
        return 0 if answer.get("found") else 1
    if not answer.get("found") or answer.get("memory_type") != "decision":
        print(
            _escaped(f"loom review show: no decision {args.memory_id} that you can read"),
            file=sys.stderr,
        )
        return 1
    print(line("\n".join(render_show(answer, history=args.history))))
    if args.save:
        saved = {
            "memory_id": str(answer.get("memory_id") or args.memory_id),
            "namespace": str(answer.get("namespace") or ""),
            "content_sha256": str(answer.get("content_sha256") or ""),
        }
        Path(args.save).write_text(json.dumps(saved, indent=2) + "\n", encoding="utf-8")
        print(line(f"Saved {args.save}."))
    print_notes(answer)
    return 0


def render_show(answer: Mapping[str, Any], *, history: bool = False) -> list[str]:
    """The lines `show` prints for a decision as memory.get_by_id answers it."""
    out = [_statement(answer.get("value"))]
    origin = str(answer.get("origin") or "recorded")
    confirmation = REVIEWS_UNREAD if reviews_unread(answer) else confirmation_text(answer)
    out.append(" · ".join([ORIGIN_WORDS.get(origin, origin), confirmation]))
    quote = answer.get("quote")
    if isinstance(quote, Mapping):
        out.extend(_quote_lines(quote))
    if answer.get("source_gone"):
        out.append("Its source was removed: the quote can no longer be checked.")
    for flag in answer.get("check_flags") or ():
        out.append(_flag_line(flag, quote if isinstance(quote, Mapping) else None))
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


def _quote_lines(quote: Mapping[str, Any]) -> list[str]:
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
    out = [("Quote, " + " · ".join(head) if head else "Quote") + ":"]
    out.extend(f"  {t}" for t in str(quote.get("text") or "").splitlines() or [""])
    if link := quote.get("link"):
        start = " (opens at the start)" if quote.get("link_kind") == "recording" else ""
        out.append(f"Open: {link}{start}")
    return out


def _flag_line(flag: Mapping[str, Any], quote: Mapping[str, Any] | None) -> str:
    """A check flag: the word to check and, when its time is the outcome quote's, where
    in the recording, as the quote's offset is served."""
    category = str(flag.get("category") or "")
    text = f"Check {FLAG_WORDS.get(category, 'the word')} {flag.get('text') or ''}"
    if category == "term_near" and flag.get("suggestion"):
        text += f" (close to {flag['suggestion']})"
    at = flag.get("offset_ms")
    if quote and at is not None and at == quote.get("offset_start_ms") and quote.get("offset_text"):
        text += f" at {quote['offset_text']}"
    elif said := _utc(flag.get("said_at")):
        text += f", said {said}"
    return text


def history_lines(reviews: Sequence[Mapping[str, Any]]) -> list[str]:
    """One line per review record, oldest first, with a correction's text before and after
    it, and a reason or note when the server served them."""
    actions = {str(r.get("review_id") or ""): str(r.get("action") or "") for r in reviews}
    out: list[str] = []
    for r in reviews:
        action = str(r.get("action") or "")
        word = ACTION_WORDS.get(action, action)
        if action == "withdraw" and actions.get(str(r.get("withdraws") or "")) == "reject":
            word = REOPENED
        who = actor_text(str(r.get("actor") or ""))
        if r.get("participant"):
            who += " (participant)"
        if AS_ADMIN in (r.get("fields") or ()):
            who += " (namespace admin)"
        head = f"{_utc(r.get('at'))}  {word:<14}  {who}"
        if action == "correct" and r.get("fields"):
            head += f"  changed: {', '.join(r['fields'])}"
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
