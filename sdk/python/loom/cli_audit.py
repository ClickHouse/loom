"""`loom audit document`: whether and why one document was deleted, from the audit log.
`loom audit term` prints a team vocabulary term's history (`loom audit term --help`).

  loom audit document https://docs.google.com/document/d/1AbC/edit --namespace legal
  loom audit document 'https://acme.slack.com/archives/C0123ABCD/p1701234567123456' --namespace eng
  loom audit document --source board-calls --day 2026-11-04 --namespace legal

Takes the document's address, or a Drive or Slack link to it. Prints one sentence (the
newest deletion, move, exclusion or restore recorded for it) and then each matching
audit row, newest first. Zoom links cannot be matched to a stored transcript: for a
recording source's transcripts give --source and --day (the meeting's start, a UTC day)
instead, and each transcript of that day deleted for good gets its own sentence, headed
by its meeting time. Needs a namespace admin.

Exit 0 when a row was found; 1 when none was ("No deletion recorded for this document.");
2 on a usage error, or when the server refused the call or does not check documents yet;
3 when your labels hide part of the namespace, so rows about the document may not be shown
to you and the check cannot answer: it says so, then prints what the rows shown say.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, date, datetime, timedelta
from types import MappingProxyType
from typing import Any, Final, NamedTuple
from urllib.parse import urlsplit

from loom import cli_audit_terms, cli_output
from loom.cli_curator import _line, _session, _session_options
from loom.cli_docs import EXIT_FAILED, EXIT_NEGATIVE, EXIT_OK
from loom.cli_docs_deleted import _parsed
from loom.cli_holds import cause_by, cause_words
from loom.cli_output import subject_of, utc_minute
from loom.cli_person import refused
from loom.cli_sources import TYPE_NOUNS
from loom.cli_text import actor_text
from loom.errors import LoomError, NotAppliedError

REMOVED: Final = "knowledge.document.removed"
DEFERRED: Final = "knowledge.document.deferred"
PURGED: Final = "knowledge.document.purged"
REWRITTEN: Final = "knowledge.document.rewritten"
HOLD_WAIT_FINISHED: Final = "erasure.hold_wait.finished"
EXCLUDE: Final = "knowledge.source.exclude"
RESTORE: Final = "knowledge.restore"
MOVE: Final = "knowledge.move"
# The actor of a source sync's own retirements (server.knowledge.domain.sources).
SYNC_ACTOR: Final = "worker:knowledge-source-sync"
PAGE: Final = 100
MAX_ROWS: Final = 500  # not a setting: five pages hold every row one document collects
MAX_DAY_DOCUMENTS: Final = 100  # the server's cap on one day's transcripts
# A restorable delete's window, from its time (server.knowledge.app.restore).
RESTORE_WINDOW: Final = timedelta(days=89)
NOT_YET: Final = "This server can't check documents yet. Try again after the upgrade."
NONE: Final = "No deletion recorded for this document."
# `audit.list`'s `withheld`: never read as no deletion recorded.
WITHHELD: Final = (
    "This check can't answer for your labels: they hide part of this namespace, so rows"
    " that record a deletion may not be shown to you."
)
EXIT_WITHHELD: Final = 3
ZOOM_MISS: Final = (
    "Zoom links can't be matched to a stored transcript. Check by meeting day instead: {command}"
)
FIRST_100: Final = "Showing the first 100 transcripts of that day."
# A timeline line's label, by event type; an exclusion and a refused restore read by row.
LABELS: Final[Mapping[str, str]] = {
    REMOVED: "Deleted for good",
    DEFERRED: "Deletion deferred by a legal hold",
    PURGED: "Purged",
    HOLD_WAIT_FINISHED: "Waiting erasure finished",
    "knowledge.delete": "Deleted",
    "knowledge.bulk_delete": "Deleted",
    MOVE: "Moved",
    RESTORE: "Restored",
}
# A rewrite's label, by its cause (server.knowledge.app.speaker_documents).
REWRITE_LABELS: Final[Mapping[str, str]] = {
    "erasure": "Rewritten by a speaker erasure",
    "retention": "Older messages removed for retention",
    "attribution_opt_out": f"Names removed {cause_by('attribution_opt_out')}",
}

Row = Mapping[str, Any]
When = Callable[[object], str]


class Known(NamedTuple):
    """What a check answered about the document's own address hashes: `hashes`, those
    `audit.list` matched rows on (`document_hmacs` and `document_sha256s`), or a day's
    transcript's, which tell which list of an exclusion row names it; and `sha256_of`
    (`document_sha256_of`), the sha256 of the address each keyed hash names."""

    hashes: frozenset[str] = frozenset()
    sha256_of: Mapping[str, str] = MappingProxyType({})

    def same(self, a: str, b: str) -> bool:
        """Whether two hashes name one address: equal, or paired through `sha256_of`."""
        return self.sha256_of.get(a, a) == self.sha256_of.get(b, b)


def add_parser(sub: Any) -> None:
    p = sub.add_parser(
        "audit",
        help="check why a document was deleted, or a vocabulary term's history",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    cmds = p.add_subparsers(dest="audit_cmd", required=True)
    doc = cmds.add_parser(
        "document",
        help="whether and why one document was deleted",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    doc.add_argument(
        "value",
        nargs="?",
        metavar="ADDRESS_OR_LINK",
        help="the document's address, or a Drive or Slack link to it",
    )
    doc.add_argument("--namespace", required=True, help="the namespace the document lives in")
    doc.add_argument(
        "--source", metavar="NAME", help="with --day: the recording source of the transcripts"
    )
    doc.add_argument(
        "--day",
        type=_day,
        metavar="YYYY-MM-DD",
        help="with --source: the UTC day the meetings started on",
    )
    doc.add_argument("--json", action="store_true", help="print the matching audit rows")
    _session_options(doc)
    cli_audit_terms.add_parser(cmds)


def _day(text: str) -> date:
    try:
        if len(text) != len("YYYY-MM-DD"):
            raise ValueError(text)
        return date.fromisoformat(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"a day as YYYY-MM-DD, got {text!r}") from None


# ---------------------------------------------------------------- the verdict


def _text(value: object) -> str:
    return value if isinstance(value, str) else ""


def _hashes(value: object) -> set[str]:
    return {h for h in value if isinstance(h, str)} if isinstance(value, list) else set()


def _address_of(s: Mapping[str, Any]) -> str:
    """The hash a per-document row names its document by: the keyed hash
    (`address_hmac`), or the sha256 a row of an earlier server holds; '' for none."""
    return _text(s.get("address_hmac")) or _text(s.get("address_sha256"))


def _released(s: Mapping[str, Any]) -> set[str]:
    """The hashes an exclusion row lets back in, in either form."""
    return _hashes(s.get("released_hmacs")) | _hashes(s.get("released_sha256s"))


def _named(s: Mapping[str, Any]) -> set[str]:
    """Every hash a row names a document by, in either form."""
    listed = _hashes(s.get("address_hmacs")) | _hashes(s.get("address_sha256s"))
    return {_address_of(s)} | listed | _released(s)


def is_preview(row: Row) -> bool:
    """A row that deleted nothing: a dry run or a preview."""
    s = subject_of(row)
    return s.get("dry_run") is True or s.get("action") == "preview"


def _is_zoom_link(value: str) -> bool:
    """A link to zoom.us or a subdomain of it, other than the address a recording source
    stores (`https://api.zoom.us/v2/meetings/<uuid>/recordings`)."""
    text = value.strip()
    parts = urlsplit(text if "://" in text else f"https://{text}")
    host = (parts.hostname or "").lower()
    if host != "zoom.us" and not host.endswith(".zoom.us"):
        return False
    return not (host == "api.zoom.us" and parts.path.startswith("/v2/meetings/"))


def _removal_of(row: Row, rows: Sequence[Row], known: Known) -> dict[str, Any]:
    """The subject that names the document's source, item type and time: a removal's or
    a deferral's own, a purge's from the `.removed` row of the same address (`known.same`,
    which pairs a purge row of one form with a removal row of the other); {} otherwise."""
    if row.get("event_type") in (REMOVED, DEFERRED):
        return subject_of(row)
    if row.get("event_type") != PURGED:
        return {}
    address = _address_of(subject_of(row))
    for other in rows:
        s = subject_of(other)
        its = _address_of(s)
        if other.get("event_type") == REMOVED and address and known.same(address, its):
            return s
    return {}


def _cause_of(row: Row) -> str:
    s = subject_of(row)
    if row.get("event_type") == PURGED:
        return _text(s.get("purge_cause"))
    if row.get("event_type") in (REMOVED, DEFERRED):
        return _text(s.get("cause"))
    return ""


def _older_versions_purge(row: Row) -> bool:
    """Whether a purge took only the versions below the document's head, which stays: its
    row says so (`older_versions`), or its cause is `attribution_opt_out`, which never
    purges a whole document and whose rows written before the key existed lack it."""
    if row.get("event_type") != PURGED:
        return False
    return subject_of(row).get("older_versions") is True or _cause_of(row) == "attribution_opt_out"


def _kind_of(row: Row, rows: Sequence[Row], kinds: Mapping[str, str], known: Known) -> str:
    """The kind of the row's source, from the name -> kind map; '' for a name the map
    lacks (a removed source) or no source."""
    return kinds.get(_text(_removal_of(row, rows, known).get("source")), "")


def _rewrite_counts(row: Row) -> tuple[int, int]:
    """(turns, participants) of a rewrite; a missing or non-integer
    value reads 0."""
    s = subject_of(row)

    def count(value: object) -> int:
        return value if isinstance(value, int) and not isinstance(value, bool) else 0

    return count(s.get("turns")), count(s.get("participants"))


def _let_back_in(row: Row, known: Known) -> bool:
    """Whether an exclusion row lets the document back in rather than excludes it: its
    `released_hmacs` (`released_sha256s` on a row of an earlier server) holds one of the
    document's hashes. One call may exclude one document and let another back in, and a
    check finds the row by one of its two lists."""
    return bool(known.hashes & _released(subject_of(row)))


def _changed_nothing(row: Row) -> bool:
    """A preview, or a restore that restored nothing."""
    return is_preview(row) or (
        row.get("event_type") == RESTORE and subject_of(row).get("restored") is False
    )


def _restorable(ts: object, now: datetime) -> str:
    """Whether a restorable delete at `ts` can still be undone: '; restorable until
    2027-03-02.' inside its window, '; no longer restorable.' after it, '.' for a time that
    does not parse."""
    at = _parsed(ts)
    if at is None:
        return "."
    until = at + RESTORE_WINDOW
    return f"; restorable until {until:%Y-%m-%d}." if now <= until else "; no longer restorable."


def _sentence(
    row: Row,
    rows: Sequence[Row],
    kinds: Mapping[str, str],
    known: Known,
    when: When,
    now: datetime,
) -> str:
    event, s, at = row.get("event_type"), subject_of(row), when(row.get("ts"))
    passed = f", pass {_line(s['pass_id'])}" if _text(s.get("pass_id")) else ""
    kind = _kind_of(row, rows, kinds, known)
    if _older_versions_purge(row):
        by = cause_by(_cause_of(row), kind)
        return f"Older versions of it were deleted for good {by} on {at}{passed}."
    if event in (PURGED, REMOVED):
        return f"Deleted for good {cause_by(_cause_of(row), kind)} on {at}{passed}."
    if event == DEFERRED:
        cause = _cause_of(row)
        noun = f" ({cause_words(cause, kind)})" if cause else ""
        return f"Deletion deferred by a legal hold on {at}{noun}{passed}."
    if event == REWRITTEN:
        turns, participants = _rewrite_counts(row)
        if s.get("cause") == "retention":
            return f"Older messages were removed from it by its source's retention on {at}{passed}."
        if s.get("cause") == "attribution_opt_out":
            listed = f"People on the {cause_words('attribution_opt_out')} list"
            if turns == 0 and participants > 0:
                return f"{listed} were removed from its participant list on {at}."
            return f"{listed} were renamed Participant in it on {at}; their words stay."
        if turns == 0 and participants > 0:
            return f"A person was removed from its participant list by a speaker erasure on {at}."
        return f"A person's words were removed from it by a speaker erasure on {at}."
    if event == HOLD_WAIT_FINISHED:
        return f"An erasure that waited for a legal hold finished on {at}."
    who = _line(actor_text(_text(row.get("actor"))))
    if event == MOVE:
        # The row filed where the document was names where it went, blank for a reader
        # who does not read that place; the row filed where it went names no other.
        if "to_namespace" in s:
            to = _text(s["to_namespace"]) or "another namespace"
        else:
            to = _text(row.get("namespace"))
        return f"Moved to {_line(to)} on {at} by {who}."
    if event == RESTORE:
        return f"Restored on {at} by {who}."
    restorable = _restorable(row.get("ts"), now)
    if event == EXCLUDE:
        if _let_back_in(row, known):
            return f"Let back in on {at} by {who}."
        return f"Excluded from {_line(s.get('name'))} on {at} by {who}{restorable}"
    return f"{_delete_sentence(row, s, at, passed, who)}{restorable}"


def _delete_sentence(row: Row, s: Mapping[str, Any], at: str, passed: str, who: str) -> str:
    """A `knowledge.delete` or `knowledge.bulk_delete` row, every one restorable: a
    retirement by its reason, else a person's delete."""
    reason = _text(s.get("reason"))
    if reason == "excluded":
        return f"Excluded from {_line(s.get('source_name'))} on {at}"
    if reason == "removed":
        return f"Retired {cause_by('source_removed')} on {at}"
    if reason == "legal_hold_released":
        return f"Deleted after its legal hold was released on {at}{passed}"
    if reason in ("expired", "revoked"):
        return f"Retired on {at} ({cause_words('copy_expired')})"
    if reason == "reported" or (not reason and row.get("actor") == SYNC_ACTOR):
        return f"Retired on {at} because the store no longer has it"
    if reason:
        return f"Retired on {at}"
    return f"Deleted on {at} by {who}"


def _verdict(
    rows: Sequence[Row],
    kinds: Mapping[str, str],
    known: Known,
    *,
    when: When = utc_minute,
    now: datetime | None = None,
) -> tuple[Row, str] | None:
    """The newest row that changed the document, and its sentence; None when no row did.
    `rows` are newest first, as `audit.list` answers; `now` (default the clock's) says
    whether a restorable delete can still be undone."""
    shown = [r for r in rows if not is_preview(r)]
    row = next((r for r in shown if not _changed_nothing(r)), None)
    if row is None:
        return None
    return row, _sentence(row, shown, kinds, known, when, now or datetime.now(UTC))


def _label(row: Row, known: Known) -> str:
    event = _text(row.get("event_type"))
    if event == EXCLUDE:
        return "Let back in" if _let_back_in(row, known) else "Excluded from its source"
    if event == RESTORE and subject_of(row).get("restored") is False:
        return "Restore refused"
    if event == REWRITTEN:
        return REWRITE_LABELS.get(_text(subject_of(row).get("cause")), REWRITE_LABELS["erasure"])
    return LABELS.get(event, event)


def timeline(rows: Sequence[Row], kinds: Mapping[str, str], known: Known) -> list[dict[str, str]]:
    """One entry per row that is not a preview, newest first: its time, label, actor (as
    `actor_text` words it), the cause's words, and the document's item type and time;
    never a title."""
    shown = [r for r in rows if not is_preview(r)]
    out = []
    for row in shown:
        cause, facts = _cause_of(row), _removal_of(row, shown, known)
        out.append(
            {
                "ts": _text(row.get("ts")),
                "label": _label(row, known),
                "actor": actor_text(_text(row.get("actor"))),
                "cause": cause_words(cause, _kind_of(row, shown, kinds, known)) if cause else "",
                "item_type": _text(facts.get("item_type")),
                "item_time": _text(facts.get("item_time")),
            }
        )
    return out


def _timeline_line(entry: Mapping[str, str]) -> str:
    parts = [
        utc_minute(entry["ts"]),
        entry["label"],
        entry["actor"],
        entry["cause"],
        TYPE_NOUNS.get(entry["item_type"], (entry["item_type"],))[0],
        utc_minute(entry["item_time"]) if entry["item_time"] else "",
    ]
    return "  " + " · ".join(_line(p) for p in parts if p)


def _day_groups(
    rows: Sequence[Row], sha256_of: Mapping[str, str] | None = None
) -> list[tuple[str, str, list[Row], Known]]:
    """(address hash, item time, rows, its `Known`: every hash they name it by) per
    transcript of the day, in item-time order: the day's hashes are those of the `.removed`
    and `.deferred` rows; a row joins the group of the hash it names its document by
    (`_address_of`), or of each of the day's hashes its lists name. `sha256_of`
    (`audit.list`'s `document_sha256_of`) maps a keyed hash to the sha256 a row of an
    earlier server names the same transcript by, so a transcript's rows of both forms make
    one group, under the sha256."""
    same = dict(sha256_of or {})
    shown = [r for r in rows if not is_preview(r)]
    started: dict[str, str] = {}
    for row in shown:
        s = subject_of(row)
        address = _address_of(s)
        address = same.get(address, address)
        if row.get("event_type") in (REMOVED, DEFERRED) and address:
            started[address] = started.get(address) or _text(s.get("item_time"))
    groups: dict[str, list[Row]] = {h: [] for h in started}
    for row in shown:
        named = {same.get(h, h) for h in _named(subject_of(row))}
        for address in sorted(named & started.keys()):
            groups[address].append(row)
    hashes = {h: {h} | {k for k, of in same.items() if of == h} for h in started}
    order = sorted(started, key=lambda h: (not started[h], started[h], h))
    pairs = MappingProxyType(same)
    return [(h, started[h], groups[h], Known(frozenset(hashes[h]), pairs)) for h in order]


# ---------------------------------------------------------------- the command


def _usage(message: str) -> int:
    print(f"loom audit document: {message}", file=sys.stderr)
    return EXIT_FAILED


def _request(args: argparse.Namespace) -> dict[str, Any] | str:
    """The check's `audit.list` fields, or the usage error that stops it before a request."""
    by_day = args.source is not None or args.day is not None
    if args.value is not None and by_day:
        return "give the address, or --source with --day, not both"
    if by_day and (args.source is None or args.day is None):
        return "--source and --day go together"
    if args.value is None and not by_day:
        return "give the document's address or a link to it, or --source with --day"
    # A blank value would ask for no document at all.
    if args.value is not None and not args.value.strip():
        return "the document's address or link is empty"
    if by_day and not args.source.strip():
        return "the source's name is empty"
    if args.value is not None:
        return {"document": args.value}
    return {"document_source": args.source, "document_day": args.day.isoformat()}


def run(args: argparse.Namespace, base_url: str | None) -> int:
    """Run `loom audit document` or `loom audit term`; its exit code."""
    if args.audit_cmd == "term":
        return cli_audit_terms.run(args, base_url)
    body = _request(args)
    if isinstance(body, str):
        return _usage(body)
    try:
        kinds, rows, known, notes, withheld = asyncio.run(_read(args, base_url, body))
    except NotAppliedError:
        # A server a release behind answers every row unfiltered: no verdict from them.
        print(NOT_YET, file=sys.stderr)
        return EXIT_FAILED
    except LoomError as e:
        return refused("audit document", e)
    found = EXIT_OK if _verdict(rows, kinds, known) is not None else EXIT_NEGATIVE
    if withheld:
        found = EXIT_WITHHELD
    if args.json:
        print(json.dumps(rows, indent=2, default=str))
        if withheld:
            print(WITHHELD, file=sys.stderr)
        cli_output.print_note_lines(notes)
        return found
    if len(rows) >= MAX_ROWS:
        print(f"Only the newest {MAX_ROWS} matching rows are listed.", file=sys.stderr)
    print("\n".join(_lines(args, rows, kinds, known, withheld=withheld)))
    cli_output.print_note_lines(notes)
    return found


def _lines(
    args: argparse.Namespace,
    rows: Sequence[Row],
    kinds: Mapping[str, str],
    known: Known,
    *,
    withheld: bool,
) -> list[str]:
    """What the check prints. One the caller's labels withhold rows of (`withheld`) says
    so first and never that no deletion was recorded: what the rows shown say follows it,
    when they say anything. A check by day then matched no row."""
    if withheld:
        if args.value is None or _verdict(rows, kinds, known) is None:
            return [WITHHELD]
        return [WITHHELD, "", *_of_document(args, rows, kinds, known)]
    if args.value is None:
        return _by_day(args, rows, kinds, known.sha256_of)
    return _of_document(args, rows, kinds, known)


async def _read(
    args: argparse.Namespace, base_url: str | None, body: dict[str, Any]
) -> tuple[dict[str, str], list[dict[str, Any]], Known, list[str], bool]:
    """(the name -> kind map, the matching rows newest first, what the server answered
    about the hashes it matched them on, the notes of the pages, whether the caller's
    labels withhold rows of the check (`withheld`)): one source list, then up to five
    pages of the audit log. The SDK raises `NotAppliedError` on a page that ignored the
    document fields."""
    async with _session(args, base_url) as agent:
        kinds = await _kinds(agent)
        rows: list[dict[str, Any]] = []
        notes: list[str] = []
        withheld = False
        cursor: str | None = None
        while True:
            page = await agent.call(
                "audit.list", {**body, "limit": PAGE, **({"cursor": cursor} if cursor else {})}
            )
            rows += [r for r in page.get("rows") or [] if isinstance(r, dict)]
            notes += cli_output.notes(page)
            withheld = withheld or page.get("withheld") is True
            cursor = page.get("next_cursor")
            if not cursor or len(rows) >= MAX_ROWS:
                return kinds, rows[:MAX_ROWS], _known(page), notes, withheld


def _known(page: Mapping[str, Any]) -> Known:
    """What a page answered about the hashes the check matched rows on."""
    hashes = frozenset(
        h
        for field in ("document_hmacs", "document_sha256s")
        for h in page.get(field) or ()
        if isinstance(h, str)
    )
    pairs = page.get("document_sha256_of")
    sha256_of = {
        k: v
        for k, v in (pairs.items() if isinstance(pairs, dict) else ())
        if isinstance(k, str) and isinstance(v, str)
    }
    return Known(hashes, MappingProxyType(sha256_of))


async def _kinds(agent: Any) -> dict[str, str]:
    """The namespace's sources, name -> kind; {} when the list is refused or fails, so a
    cause reads "the source" and the check still runs."""
    try:
        listed = await agent.call("knowledge.source.list", {})
    except LoomError:
        return {}
    return {
        str(s["name"]): str(s.get("kind") or "")
        for s in listed.get("sources") or []
        if isinstance(s, dict) and isinstance(s.get("name"), str)
    }


def _of_document(
    args: argparse.Namespace, rows: Sequence[Row], kinds: Mapping[str, str], known: Known
) -> list[str]:
    verdict = _verdict(rows, kinds, known)
    if verdict is None:
        if not _is_zoom_link(args.value):
            return [NONE]
        words = ["loom", "audit", "document", "--source", "NAME", "--day", "YYYY-MM-DD"]
        words += ["--namespace", "NS"]
        command = cli_output.printed_command(words, cli_output.session_words(args))
        return [ZOOM_MISS.format(command=command)]
    return [verdict[1], *(_timeline_line(e) for e in timeline(rows, kinds, known))]


def _by_day(
    args: argparse.Namespace,
    rows: Sequence[Row],
    kinds: Mapping[str, str],
    sha256_of: Mapping[str, str],
) -> list[str]:
    groups = _day_groups(rows, sha256_of)
    lines: list[str] = []
    for _, started, members, known in groups:
        verdict = _verdict(members, kinds, known)
        if verdict is None:
            continue
        if lines:
            lines.append("")
        lines += [f"Meeting at {utc_minute(started)}", verdict[1]]
        lines += [_timeline_line(e) for e in timeline(members, kinds, known)]
    if not lines:
        return [
            f"No deletion recorded for a transcript of {_line(args.source)} that started on "
            f"{args.day.isoformat()} (UTC)."
        ]
    if len(groups) >= MAX_DAY_DOCUMENTS:
        lines += ["", FIRST_100]
    return lines
