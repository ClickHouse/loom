"""`loom knowledge source inspect|check`: one stored source read
(`knowledge.source.inspect`) or probed now (`knowledge.source.check`), as the token's
principal. Each prints the answer's own field names as text, or the answer whole with
`--json`. `inspect` names on standard error, in both forms, a held retirement and the
files a required regression suite holds, as `list` does, and each repository of a
github source whose listing is stuck at a page with the command that syncs it again,
which the text form's list of repositories marks `stuck`. The text form names on
standard error the fields the server did not apply and what the answer is missing.
`check` exits 0 only for an answer that says the source was reached. The server, the
token and every refusal are `server.cli.knowledge_source._call`'s."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Collection
from typing import Any

from server.cli.knowledge_source import (
    _NO_NOTICE,
    CONFIRM_CHANNELS,
    MINING_PENDING_NOTICE,
    _again,
    _call,
    _common,
    _governance_lines,
    _held_lines,
    _one_line,
    _projection_lines,
    _suite_held_lines,
    _tier_lines,
    unread_counts,
)
from server.core.hashing import sha256_text

# not a setting: the rows of a list the text form prints; `--json` prints every row.
SHOWN_ROWS = 50
SETTLE_UNREAD = (
    "Not to be read? Remove the app from the channel (it leaves this list after two syncs, "
    "nothing read), or add an exclude pattern."
)
SETTLE_UNOFFERED = (
    "Not to be read? Add an exclude pattern to the propose item: the channel leaves this "
    "list at once, nothing joined or read. Loom never joins a channel: after confirming "
    "one, add the app to it."
)
SETTLE_UNMINED = (
    "Not to be mined? Turn the source's mining off (update --no-mining): a channel waiting "
    "for the mining notice is read either way, and none of its documents is mined until it "
    "is confirmed."
)
STUCK_STEP = (
    "Loom retries this page every turn. If the code host reports an outage, wait for it to "
    "end, then run: {command}. Raising knowledge_page_retries only gives the page more "
    "time at the smallest size in each turn, which is knowledge_page_size_floor: lowering "
    "that lets a page stuck above size 1 be asked smaller."
)
# How the list of a github source's repositories words the status of one whose listing is
# stuck at a page: the wire's `no_access` there is an outage of the code host, not a refusal.
STUCK = "stuck"
# The states of a channel a confirmation takes: waiting for its notice, or offered by the
# propose item. A read channel waiting for the mining notice is taken too, by its status.
_CONFIRMABLE = ("pending_notice", "proposed")
# The `origin` of a channel the propose item offered, in any state: one back to its notice
# included, which no removal of the app settles.
_PROPOSE_ORIGIN = "propose"
# The most documents `knowledge.source.inspect` answers: `DOCUMENTS_LIMIT` of
# `server.knowledge.store.sources`. A test holds the two equal: importing the store here
# would load it at every start of `loom`.
DOCUMENTS_ANSWERED = 200

# The objects of an inspect answer printed as a block, in the order they print:
# `store_check` is a recording source's Zoom check (to an admin), `time_precision_counts`
# counts the source's transcripts and chats by how precisely their turns are placed (a line
# a precision, none for 0), `cascade` and `decisions` the decisions mined from its
# documents, the next two, to an admin, its declared upstream rate and its budget, then
# its tier against the deployment's, and the last the hosts its items' links are quoted
# from.
INSPECT_BLOCKS = (
    "access_rule",
    "follow",
    "propose",
    "sync",
    "effective_retention",
    "store_check",
    "assignment",
    "worker",
    "time_precision_counts",
    "cascade",
    "decisions",
    "rate_budget",
    "rate",
    "tier_check",
    "unfurl",
)
# The lists printed a row a line, in the order they print: the list's name, the block
# that holds it ("" for the answer itself) and the cells of a row, tab-separated. A
# section with no cell prints each row whole.
INSPECT_SECTIONS = (
    ("items", "", ()),
    (
        "channels",
        "",
        (
            "id",
            "name",
            "status",
            "read_from",
            "read_floor",
            "oldest_seen",
            "beyond_api_window",
            "follow",
            "documents",
            "listing_state",
            "acl_state",
        ),
    ),
    ("resources", "worker", ()),
    (
        "repositories",
        "sync",
        (
            "repository",
            "status",
            "reason",
            "reset_at",
            "last_synced_at",
            "stamp",
            "documents",
            "pulls_status",
            "pull_documents",
            "backfill_stamp",
        ),
    ),
    ("documents", "", ("source_uri", "title", "ingested_at", "time_precision", "item_time")),
    ("exclusions", "", ("source_uri", "title")),
    ("pending_changes", "", ("id", "cause", "deletes_at", "documents")),
    ("rules", "", ("rule_id", "kind", "note", "removed", "pending_change")),
    ("missing_scopes", "", ("feature", "scope")),
    # A chat source's archive import jobs, newest first, answered to a namespace admin.
    ("archive_imports", "", ("job_id", "state", "error", "paused_reason", "created_at")),
    ("mailboxes", "", ("address", "text", "scope_text")),
)
CHECK_SECTIONS = (
    ("sample", "", ()),
    ("channels", "", ("id", "name", "status")),
    ("missing_scopes", "", ("feature", "scope")),
)
# The transport's keys of an answer, never a line of the source: `_call` words them on
# standard error after the text.
NOTE_KEYS = ("ignored_args", "did_you_mean", "degraded")
# Never a line of the text form: the mark of private source text, which `_call` words on
# standard error, and for `inspect` the config, which says what the items say.
INSPECT_UNPRINTED = (
    "config",
    "mirrored",
    "deferred_deletions",
    "retirements",
    "counts_withheld",
    "profile",
    "profile_version",
    "unread",
    "mining",
    "overlaps",
    *NOTE_KEYS,
)
# And for `check`, `users_estimated`, which its summary words as "about", and the
# transcription projection, which prints as sentences after the text.
CHECK_UNPRINTED = (
    "mirrored",
    "users_estimated",
    "transcription",
    "transcription_unread",
    *NOTE_KEYS,
)
# The block whose `false` prints no line: `silent` is false for every source that is not
# silent, the empty block of a caller without the source's details included.
SYNC = "sync"
# The fields whose `false` prints no line either: `retention_unreadable` is false for
# every source whose retention settings Loom reads, `identity_stream` for every source
# whose worker reads no users and groups, `removal_purges` for every source a removal
# retires restorably, `public_grant` for every source no `public` grant opens.
QUIET_WHEN_FALSE = ("retention_unreadable", "identity_stream", "removal_purges", "public_grant")
# A recording source's own fields: every other kind answers them false, so they print only
# for a recording source, where `no` says its links are off or it does not follow the store.
RECORDING_ONLY = ("recording_links", "follow_store")
# The count of `sync` whose 0 is an answer: a withheld source that holds no copy. One
# that is not withheld answers null.
COUNTED_AT_ZERO = "copies_withheld"
# The cells of a section whose 0 is an answer: a channel counted with no copy its caller
# may read. One not counted, or shown by name alone, answers null and prints empty.
CELLS_COUNTED_AT_ZERO = {"channels": frozenset({"documents"})}
# not a setting: the hex characters of a digest the retirements block prints
DIGEST_SHOWN = 8
# The objects of `sync` printed in words: the purge a credential revocation started, and a
# page store source's unshare bound and id pass.
REVOCATION = "revocation"
UNSHARE = "unshare"
# What sets the smallest unshare bound a source holds, in words (`binds`).
_UNSHARE_BINDS = {"turns": "sync turns", "rate": "rate budget"}

_INSPECT_HELP = (
    "Print one source: its settings, who reads its copies, its sync state, its "
    "assignment, its items and documents, its exclusion list, its transcripts' turn "
    "times, its mined decisions, its link profile, the items it holds in common with "
    "other registrations of its upstream and, to an admin of its namespace, "
    "its recent retirements, its archive import jobs, its declared upstream rate and its "
    "budget "
    "(knowledge.source.inspect). "
    "A value that is empty or "
    "0 prints no line. A list prints "
    f"its first {SHOWN_ROWS} rows and how many more the answer holds; --json prints the "
    f"answer whole. The answer holds at most the {DOCUMENTS_ANSWERED} documents ingested "
    "last, and none for a worker source: an assigned source's uri_prefix starts the "
    "address of every copy."
)
_CHECK_HELP = (
    "Probe a stored source now with its own credential or its owner's connection and "
    "print what the probe found; nothing is written but the release of a source whose "
    "upstream API was turned off (knowledge.source.check). Exit 0 only "
    "when the source was reached: 1 when it was not, or when the server refused or did "
    "not answer; 2 when the command line is wrong."
)


def register_knowledge_source_inspect_cli(ssub: Any) -> None:
    for name, text, func in (
        ("inspect", _INSPECT_HELP, _cmd_inspect),
        ("check", _CHECK_HELP, _cmd_check),
    ):
        parser = ssub.add_parser(name, help=text, description=text)
        _common(parser)
        parser.add_argument("--name", required=True, help="The source's name in the namespace")
        parser.add_argument("--json", action="store_true", help="Print the answer as JSON")
        parser.set_defaults(func=func)


def _worded(value: Any, block: str, key: str) -> str:
    """How a value of an answer prints, '' for one that prints no line: yes or no, a
    number, text on one line (`_one_line`), a list of text joined by commas, an object
    as JSON. Nothing for an empty text, list or object, null, 0 and any other list; in
    `sync` and for QUIET_WHEN_FALSE nothing for `false` either, and 0 for the withheld
    count."""
    if block == SYNC and key == REVOCATION and isinstance(value, dict):
        return _revocation(value)
    if block == SYNC and key == UNSHARE and isinstance(value, dict):
        return _unshare(value)
    if value is True:
        return "yes"
    if value is False:
        return "" if block == SYNC or key in QUIET_WHEN_FALSE else "no"
    if isinstance(value, int | float):
        return str(value) if value or (block == SYNC and key == COUNTED_AT_ZERO) else ""
    if isinstance(value, str):
        return _one_line(value)
    if isinstance(value, dict):
        return json.dumps(value, sort_keys=True) if value else ""
    if isinstance(value, list) and all(isinstance(item, str) for item in value):
        return ", ".join(_one_line(item) for item in value)
    return ""


def _revocation(held: dict[str, Any]) -> str:
    """A revocation purge in words: `purging, due <time>`, `purged <time>`, `cancelled`,
    `not rolling`, or a state a newer server sends, as it sent it (nothing for none), then
    the copies a legal hold defers and the holds, or `counts withheld` for a done purge
    whose counts the server left out (no `removed`: a caller with a principal)."""
    state = held.get("state")
    if state == "pending":
        words = [f"purging, due {_one_line(str(held.get('due_by') or ''))}"]
    elif state == "done":
        words = [f"purged {_one_line(str(held.get('done_at') or ''))}"]
    elif state == "cancelled":
        words = ["cancelled"]
    elif state == "not_rolling":
        words = ["not rolling"]
    else:
        words = [_one_line(str(state))] if state is not None else []
    if state == "done" and held.get("removed") is None:
        words.append("counts withheld")
    deferred = held.get("deferred")
    if type(deferred) is int and deferred > 0:
        holds = [_one_line(str(h)) for h in held.get("hold_ids") or ()]
        words.append(f"{deferred} deferred" + (f" by {', '.join(holds)}" if holds else ""))
    return ", ".join(words)


def _unshare(held: dict[str, Any]) -> str:
    """A page store source's unshare bound in words: the bound, the last id pass's age and
    the smallest bound the source holds, in hours and minutes, with what sets it, then the
    pages left to a later pass and those retired past the bound when there are any; a value
    an older server leaves out is not said."""
    words = []
    if type(bound := held.get("bound_s")) is int:
        words.append(f"bound {_span(bound)}")
    age = held.get("pass_age_s")
    words.append(f"last id pass {_span(age)} ago" if type(age) is int else "no id pass yet")
    if type(smallest := held.get("smallest_bound_s")) is int and smallest > 0:
        by = _UNSHARE_BINDS.get(held.get("binds", ""))
        words.append(f"smallest it holds: {_span(smallest)}" + (f" ({by})" if by else ""))
    if type(deferred := held.get("deferred")) is int and deferred > 0:
        words.append(f"{deferred} left to a later pass")
    if type(missed := held.get("missed")) is int and missed > 0:
        words.append(f"{missed} retired past the bound")
    return " · ".join(words)


def _span(seconds: int) -> str:
    """`2 h 30 min`, `2 h`, `45 min` or `30 s`: whole hours and minutes, seconds under one."""
    if seconds < 60:
        return f"{max(seconds, 0)} s"
    hours, minutes = divmod(seconds // 60, 60)
    if not hours:
        return f"{minutes} min"
    return f"{hours} h {minutes} min" if minutes else f"{hours} h"


def _pairs(held: dict[str, Any], block: str, unprinted: Collection[str]) -> list[str]:
    """`<key>: <value>` for each key of `held` that prints, in the answer's own order, so
    a field this build does not name shows as the server sent it."""
    lines = []
    for key, value in held.items():
        if key not in unprinted and (text := _worded(value, block, key)):
            lines.append(f"{_one_line(str(key))}: {text}")
    return lines


def _row(row: Any, cells: tuple[str, ...], counted: Collection[str] = ()) -> str:
    """A row of a section on one line: its cells joined by tabs with the trailing empty
    ones dropped, a `counted` cell's 0 printed and its null empty, or, for a section with
    no cell, a text as it is and any other row as JSON."""
    if not cells:
        return _one_line(row) if isinstance(row, str) else json.dumps(row, sort_keys=True)
    values = [_cell(row.get(cell), cell in counted) for cell in cells]
    while values and not values[-1]:
        values.pop()
    return "\t".join(values)


def _cell(value: Any, counted: bool) -> str:
    """A cell of a row: empty for an empty value and for 0, except a `counted` cell's 0,
    which is an answer; null is empty either way."""
    if counted and value is not None:
        return str(value)
    return _one_line(str(value or ""))


def _section(name: str, held: list[Any], cells: tuple[str, ...]) -> list[str]:
    """A list's header with its count, its first `SHOWN_ROWS` rows and how many more it
    holds; no line for a list with no row. A row of a section with cells that is not an
    object is neither printed nor counted. `documents` at the op's bound says the source
    may hold more than the answer."""
    rows = [row for row in held if not cells or isinstance(row, dict)]
    if not rows:
        return []
    counted = CELLS_COUNTED_AT_ZERO.get(name, frozenset())
    lines = [
        f"{name}: {len(rows)}",
        *(f"  {_row(row, cells, counted)}" for row in rows[:SHOWN_ROWS]),
    ]
    if len(rows) > SHOWN_ROWS:
        lines.append(f"  and {len(rows) - SHOWN_ROWS} more")
    if name == "documents" and len(rows) >= DOCUMENTS_ANSWERED:
        lines.append(
            f"  the answer holds the {DOCUMENTS_ANSWERED} ingested last; the source may hold more"
        )
    return lines


def _text(
    out: dict[str, Any],
    blocks: tuple[str, ...],
    sections: tuple[tuple[str, str, tuple[str, ...]], ...],
    unprinted: tuple[str, ...],
) -> list[str]:
    """An answer in words: its own keys, then each block that prints a line under its
    header, then each section that holds a row."""
    listed = {name for name, block, _ in sections if not block}
    lines = _pairs(out, "", {*blocks, *listed, *unprinted})
    for block in blocks:
        held = out.get(block)
        if not isinstance(held, dict):
            continue
        inner = _pairs(held, block, {name for name, holder, _ in sections if holder == block})
        if inner:
            lines += [f"{block}:", *(f"  {line}" for line in inner)]
    for name, block, cells in sections:
        holder = out.get(block) if block else out
        rows = holder.get(name) if isinstance(holder, dict) else None
        lines += _section(name, rows if isinstance(rows, list) else [], cells)
    return lines


def _cmd_inspect(args: argparse.Namespace) -> int:
    def waiting(out: dict[str, Any]) -> list[str]:
        # The lines `list` prints for a source, worded once.
        listed = {"sources": [out]}
        return (
            _held_lines(args, listed)
            + _tier_lines(args, listed)
            + _suite_held_lines(args, listed)
            + _governance_lines(args, listed)
            + _waiting_lines(args, out)
            + _stuck_lines(args, out)
        )

    def show(out: dict[str, Any]) -> None:
        from server.knowledge.domain.sources import MIRROR_ACCESS

        recording = out.get("kind") == "recording"
        unprinted = INSPECT_UNPRINTED if recording else (*INSPECT_UNPRINTED, *RECORDING_ONLY)
        worded = _who_reads_worded(_stuck_worded(out))
        for line in _text(worded, INSPECT_BLOCKS, INSPECT_SECTIONS, unprinted):
            print(line)
        for line in (
            _history_fields(out)
            + _overlaps(out)
            + _deferred(out)
            + _uncounted(out)
            + _retirements(out)
            + _profile_block(out)
            + mining_lines(
                out.get("mining"),
                withheld=out.get("counts_withheld") is True,
                per_item=out.get("access") in MIRROR_ACCESS,
                unread=_labels_unread(out),
            )
            + _not_read(out)
        ):
            print(line)
        for line in waiting(out):
            print(line, file=sys.stderr)

    body = {"name": args.name}
    if args.json:
        return _call(args, "knowledge.source.inspect", body, notes=waiting)
    return _call(args, "knowledge.source.inspect", body, show=show)


def _history_fields(out: dict[str, Any]) -> list[str]:
    """The fields of an issue's history the source's documents show as History turns, as
    its `kind_options.issue_event_fields` answers them; nothing for a source that takes
    none or an answer without them."""
    options = out.get("kind_options")
    fields = options.get("issue_event_fields") if isinstance(options, dict) else None
    if not isinstance(fields, list):
        return []
    shown = ", ".join(_one_line(str(f)) for f in fields)
    return [f"History fields: {shown or 'none'}"]


def _overlaps(out: dict[str, Any]) -> list[str]:
    """The items the source and each other registration of its upstream both hold, as its
    last pass counted them, a line each in the answer's order (the most first): the
    registration's namespace and name, or `HIDDEN_REGISTRATION` for one in a namespace the
    caller does not read, then the count; the first `SHOWN_ROWS` and how many more."""
    rows = [o for o in out.get("overlaps") or () if isinstance(o, dict)]
    if not rows:
        return []
    from server.knowledge.domain.sources import HIDDEN_REGISTRATION

    lines = [f"overlaps: {len(rows)}"]
    for o in rows[:SHOWN_ROWS]:
        namespace, name = str(o.get("namespace") or ""), str(o.get("name") or "")
        who = _one_line(f"{namespace}/{name}") if namespace else HIDDEN_REGISTRATION
        items = o.get("items")
        lines.append(f"  {who}\t{items if type(items) is int else 0} items")
    if len(rows) > SHOWN_ROWS:
        lines.append(f"  and {len(rows) - SHOWN_ROWS} more")
    return lines


def _waiting_lines(args: argparse.Namespace, out: dict[str, Any]) -> list[str]:
    """A Slack source's channels a confirmation takes: the follow item's waiting for their
    notice, the propose item's offers and the read channels waiting for a notice that
    names mining (counted in the mining block, `mining_lines`), a line each for the first
    CONFIRM_CHANNELS (one confirm run's ids) and how many more, then the command that
    confirms those once the notice is posted in each, with the SHA-256 of the notice the
    answer holds, and how to settle a followed channel and an offered one without reading
    it, and a mining one without mining it, each when one waits (by the channel's origin,
    not its state); then each confirmed offer that waits for the app, with the step left.
    A source with more such channels is confirmed over several runs, each printed by the
    next inspect."""
    channels = [c for c in out.get("channels") or () if isinstance(c, dict)]
    unmined = [c for c in channels if c.get("status") == MINING_PENDING_NOTICE]
    waiting = [c for c in channels if c.get("follow") in _CONFIRMABLE] + unmined
    awaiting = [c for c in channels if c.get("follow") == "awaiting_member"]
    lines = []
    if waiting:
        shown = waiting[:CONFIRM_CHANNELS]
        lines += [_waiting_line(c) for c in shown]
        if len(waiting) > CONFIRM_CHANNELS:
            lines.append(f"and {len(waiting) - CONFIRM_CHANNELS} more")
        notice = str(out.get("notice") or "")
        if notice:
            ids = [word for c in shown for word in ("--confirm-channel", str(c.get("id") or ""))]
            command = _again(
                args,
                "update",
                ["--name", args.name],
                [*ids, "--notice-sha256", sha256_text(notice)],
            )
            lines.append(f"Post the notice in each, then run: {command}")
        else:
            lines.append(_NO_NOTICE)
        followed = [c for c in waiting if c.get("status") != MINING_PENDING_NOTICE]
        offers = [c.get("origin") == _PROPOSE_ORIGIN for c in followed]
        lines += [] if all(offers) else [SETTLE_UNREAD]
        lines += [SETTLE_UNOFFERED] if any(offers) else []
        lines += [SETTLE_UNMINED] if unmined else []
    lines += [
        f"#{_one_line(str(c.get('name') or ''))} ({_one_line(str(c.get('id') or ''))}) "
        f"confirmed; {_one_line(str(c.get('hint') or ''))}"
        for c in awaiting[:CONFIRM_CHANNELS]
    ]
    if len(awaiting) > CONFIRM_CHANNELS:
        lines.append(f"and {len(awaiting) - CONFIRM_CHANNELS} more confirmed")
    return lines


def _repositories(out: dict[str, Any]) -> list[Any]:
    """The rows of a github source's sync block that name its repositories; [] for none."""
    sync = out.get(SYNC)
    held = sync.get("repositories") if isinstance(sync, dict) else None
    return held if isinstance(held, list) else []


def _is_stuck(row: Any) -> bool:
    """Whether a repository's row says its listing is stuck at a page."""
    return isinstance(row, dict) and bool(row.get("stuck_since"))


def _stuck_repositories(out: dict[str, Any]) -> list[dict[str, Any]]:
    """The repositories of a github source's sync block whose listing is stuck at a page."""
    return [r for r in _repositories(out) if _is_stuck(r)]


def _who_reads_worded(out: dict[str, Any]) -> dict[str, Any]:
    """`out` with its `access_rule` led by `who_reads`, the label the source's card and the
    dashboard's Who reads give its `reader_policy` (`sources.WHO_READS`); `out` itself for
    a policy with no label."""
    # Imported here: the domain module would load at every start of `loom`.
    from server.knowledge.domain.sources import WHO_READS

    rule = out.get("access_rule")
    if not isinstance(rule, dict):
        return out
    label = WHO_READS.get(str(rule.get("reader_policy") or ""))
    if label is None:
        return out
    return {**out, "access_rule": {"who_reads": label, **rule}}


def _stuck_worded(out: dict[str, Any]) -> dict[str, Any]:
    """`out` with each stuck repository's status worded STUCK; `out` itself when none is."""
    rows = _repositories(out)
    if not any(map(_is_stuck, rows)):
        return out
    worded = [{**r, "status": STUCK} if _is_stuck(r) else r for r in rows]
    return {**out, SYNC: {**out[SYNC], "repositories": worded}}


def _stuck_lines(args: argparse.Namespace, out: dict[str, Any]) -> list[str]:
    """A line for each repository whose listing is stuck at a page: since when, and the
    size its next page failed at; then, once, the step to take with the command that syncs
    the source again."""
    stuck = _stuck_repositories(out)
    if not stuck:
        return []
    lines = []
    for row in stuck:
        name, since, size = (
            _one_line(str(row.get(key) or ""))
            for key in ("repository", "stuck_since", "stuck_size")
        )
        lines.append(f"{name} stuck since {since}: its next page fails at size {size}")
    command = _again(args, "sync-now", ["--name", args.name], notified=False)
    return [*lines, STUCK_STEP.format(command=command)]


def _waiting_line(channel: dict[str, Any]) -> str:
    """One channel a confirmation takes, and since when it waits."""
    label = (
        f"#{_one_line(str(channel.get('name') or ''))} ({_one_line(str(channel.get('id') or ''))})"
    )
    if channel.get("follow") == "proposed":
        return f"{label} proposed since {_one_line(str(channel.get('proposed_since') or ''))}"
    if channel.get("status") == MINING_PENDING_NOTICE:
        since = _one_line(str(channel.get("pending_since") or ""))
        return f"{label} waits for the mining notice since {since}"
    return (
        f"{label} waits for its notice since {_one_line(str(channel.get('pending_since') or ''))}"
    )


def _profile_block(out: dict[str, Any]) -> list[str]:
    """The link profile block of a source the server syncs: its version, a line per list
    key that holds rules with their count, whether a container rule is set or none, the
    edge switches, then where the whole profile is. Never a line of the profile's own
    text. Nothing for an answer that holds no profile."""
    profile = out.get("profile")
    if not isinstance(profile, dict):
        return []
    lines = [f"profile: version {out.get('profile_version') or 0}"]
    for key, rules in profile.items():
        if isinstance(rules, list) and rules:
            lines.append(
                f"  {_one_line(str(key))}: {len(rules)} rule{'' if len(rules) == 1 else 's'}"
            )
    if "container" in profile:  # an older server's answer names none
        lines.append(f"  container: {'set' if isinstance(profile['container'], dict) else 'none'}")
    for key in ("link_edges", "person_edges"):
        if isinstance(profile.get(key), bool):
            lines.append(f"  {key}: {'on' if profile[key] else 'off'}")
    return [*lines, "  full profile: --json"]


# The sentence after a source's switch, by the reason it holds (an unknown one says none).
MINING_REASONS = {
    "origin_listed": "On by default: {origin} sources pass the decision quality check.",
    "origin_not_listed": (
        "Off by default: {origin} sources are not mined until their decision quality check passes."
    ),
    "rolling": (
        "Off by default: this source keeps copies for a limited window, and decisions mined "
        "from it are removed with them."
    ),
    "set_by_admin": "Set by an admin.",
}
MINING_DISCOVERING = (
    "Starting: finding the source's documents. Mining starts once all are found, newest first."
)
MINING_PAUSED = "Paused: the daily budget is $0."
MINING_WITHHELD = (
    "Mining counts and today's spend are not shown: your labels may hide documents of this "
    "namespace."
)
MINING_PER_ITEM_WITHHELD = (
    "Mining counts and today's spend are not shown: each item's list decides who reads its "
    "documents."
)
MINING_WITHHELD_UNREAD = (
    "Mining counts and today's spend are not shown: your labels could not be read."
)


def mining_lines(
    view: Any, *, withheld: bool = False, per_item: bool = False, unread: bool = False
) -> list[str]:
    """A source's decision mining in the lines its source card prints too
    (sdk/testdata/mining_view_lines.json): whether it is mined and why, how far its
    documents are, how many of its channels wait for the notice that names mining, what it
    mines, its budget and its quiet period. Where the answer withheld the source's counts
    (`counts_withheld`), or the source is a per-item one (`per_item`, a mirrored or observed
    source, whose counts no caller is shown), the view's counts, spend and backfill read 0
    and false, which are no count: the day's spend and the queue are left out, and while
    mining is on one line says so, and why, in place of how far its documents are: a
    per-item source, else the caller's labels (`unread`: they could not be read). Nothing
    for an answer without the view: a caller not shown the source's sync block, or an older
    server."""
    withheld = withheld or per_item
    if not isinstance(view, dict):
        return []
    if not_mined := view.get("not_mined"):
        return [f"Decision mining: not mined. {_one_line(str(not_mined))}"]
    on = view.get("mine_decisions") is True
    head = f"Decision mining: {'on' if on else 'off'}."
    reason = MINING_REASONS.get(str(view.get("default_reason") or ""))
    origin = _one_line(str(view.get("origin") or "document"))
    lines = [f"{head} {reason.format(origin=origin)}" if reason else head]
    pending = _whole(view.get("pending"))
    if on and withheld:
        lines.append(
            MINING_PER_ITEM_WITHHELD
            if per_item
            else MINING_WITHHELD_UNREAD
            if unread
            else MINING_WITHHELD
        )
    elif on and view.get("discovering") is True:
        lines.append(MINING_DISCOVERING)
    elif on and pending:
        lines.append(
            f"{_documents(pending)} {'waits' if pending == 1 else 'wait'} to be mined; a "
            "thread waits for the quiet period after its last message."
        )
    held = view.get("pending_notice")
    if waiting := _whole(held.get("count") if isinstance(held, dict) else None):
        lines.append(
            f"Waiting for the mining notice: {waiting} channel{'' if waiting == 1 else 's'}"
        )
    lines.append(_mining_selection(view))
    budget = view.get("daily_budget_usd")
    if isinstance(budget, int | float) and budget > 0:
        default = " (deployment default)" if view.get("daily_budget_default") is not False else ""
        lines.append(f"Daily budget: {_usd(budget)}{default}")
        if not withheld:
            lines.append(f"Spent today (UTC): {_usd(view.get('spent_today_usd'))}")
    else:
        lines.append(MINING_PAUSED)
    if not withheld and (queued := _whole(view.get("queued"))):
        verb = "waits" if queued == 1 else "wait"
        lines.append(f"Queued: {_documents(queued)} {verb} for the next day's budget")
    quiet = view.get("quiet_period_s")
    words = _span(quiet) if type(quiet) is int and quiet > 0 else "none"
    default = " (deployment default)" if view.get("quiet_period_default") is not False else ""
    return [*lines, f"Quiet period: {words}{default}"]


def _mining_selection(view: dict[str, Any]) -> str:
    """`Mines: <field>: <name> (<id>), ...; ...` or `Mines everything`, then `; excludes
    <facet>: <values>` for each facet rule that keeps documents out."""
    fields = []
    for held in view.get("select") or ():
        if isinstance(held, dict) and (values := _mining_values(held.get("values"))):
            fields.append(f"{_one_line(str(held.get('field') or ''))}: {values}")
    words = [f"Mines: {'; '.join(fields)}" if fields else "Mines everything"]
    for held in view.get("exclude") or ():
        if not isinstance(held, dict):
            continue
        if kept := [_one_line(str(v)) for v in held.get("values") or () if v]:
            words.append(f"excludes {_one_line(str(held.get('facet') or ''))}: {', '.join(kept)}")
    return "; ".join(words)


def _mining_values(values: Any) -> str:
    """A selection's containers: each by the name the caller is shown with its id, or by
    its id alone when it has no other name."""
    words = []
    for value in values or ():
        if not isinstance(value, dict):
            continue
        held, name = _one_line(str(value.get("id") or "")), _one_line(str(value.get("name") or ""))
        words.append(f"{name} ({held})" if name and name != held else held)
    return ", ".join(word for word in words if word)


def _whole(value: Any) -> int:
    """A count of an answer, 0 for one it leaves out or sends as other than a whole number."""
    return value if type(value) is int and value > 0 else 0


def _usd(value: Any) -> str:
    """`$25` for whole dollars, else `$3.10`; `$0` for what is not a number."""
    amount = float(value) if isinstance(value, int | float) and not isinstance(value, bool) else 0.0
    return f"${int(amount)}" if amount == int(amount) else f"${amount:.2f}"


def _deferred(out: dict[str, Any]) -> list[str]:
    """`deferred_deletions: 3` and a line per cause in words, for an admin's answer."""
    held = out.get("deferred_deletions")
    if not isinstance(held, dict):
        return []
    counts = {str(k): n for k, n in held.items() if type(n) is int and n > 0}
    if not counts:
        return []
    from server.knowledge.domain.hold_causes import cause_words

    kind = str(out.get("kind") or "")
    return [
        f"deferred_deletions: {sum(counts.values())}",
        *(f"  {cause_words(cause, kind)}\t{n}" for cause, n in sorted(counts.items())),
    ]


# The causes of an answer's withheld counts (`counts_withheld`): the caller's labels may
# hide a document of the namespace, or could not be read, which the answer's `degraded`
# notes as `label_scope_unread`.
LABELS_MAY_HIDE = "your labels may hide a document of this namespace"
LABELS_UNREAD = "your labels could not be read"
_UNREAD_NOTE = "knowledge.source.inspect: label_scope_unread"


def _labels_unread(out: dict[str, Any]) -> bool:
    """Whether the answer's `degraded` notes that the caller's labels could not be read."""
    return any(str(n).startswith(_UNREAD_NOTE) for n in out.get("degraded") or ())


def _uncounted(out: dict[str, Any]) -> list[str]:
    """One line saying the answer showed no count over every document of the namespace
    (`counts_withheld`), with the cause; nothing otherwise. It names no block: which
    counts an answer carries depends on the caller's role."""
    if out.get("counts_withheld") is not True:
        return []
    cause = LABELS_UNREAD if _labels_unread(out) else LABELS_MAY_HIDE
    return [f"counts over every document of the namespace: not shown ({cause})"]


def _retirements(out: dict[str, Any]) -> list[str]:
    """An admin's retirements block: a line per mechanism (`-` for records that name
    none) and cause, the cause in words, with its count and newest time, then the newest
    listing decision with the first DIGEST_SHOWN characters of each digest (`profile -`
    for a source with no profile). Nothing for an answer that holds none."""
    held = out.get("retirements")
    if not isinstance(held, dict):
        return []
    from server.knowledge.domain.hold_causes import cause_words

    kind = str(out.get("kind") or "")
    counts = [c for c in held.get("counts") or () if isinstance(c, dict)]
    lines = [f"retirements ({held.get('days')} days):"]
    lines += [
        "  "
        + "\t".join(
            (
                _one_line(str(c.get("mechanism") or "-")),
                _one_line(cause_words(str(c.get("cause") or ""), kind)),
                str(c.get("count") or 0),
                f"last {_one_line(str(c.get('last_at') or ''))}",
            )
        )
        for c in counts
    ] or ["  none"]
    last = held.get("last_listing")
    if isinstance(last, dict):
        digest = _one_line(str(last.get("listing_digest") or ""))[:DIGEST_SHOWN]
        profile = _one_line(str(last.get("profile_digest") or ""))[:DIGEST_SHOWN] or "-"
        lines.append(
            f"last listing: {_one_line(str(last.get('at') or ''))},"
            f" {last.get('listing_count') or 0} items listed, digest {digest},"
            f" profile {profile}, {last.get('retired') or 0} retired"
        )
    return lines


def _not_read(out: dict[str, Any]) -> list[str]:
    """An admin's `unread` block under "Not read": when the listing was recorded and its
    counts (`unread_counts`), then a line per keep-out entry, the sampled items as a
    `sample` section (`_section`), each its reason, rule and address, and whether the
    sample leaves items out; one line for a record only platform admins are shown.
    Nothing for an answer that holds none."""
    unread = out.get("unread")
    if not isinstance(unread, dict):
        return []
    if unread.get("private_only") is True:
        return [f"Not read: {unread_counts(unread)}"]
    lines = [
        f"Not read (listing {_one_line(str(unread.get('listing_id') or ''))},"
        f" {_one_line(str(unread.get('at') or ''))}): {unread_counts(unread)}"
    ]
    items = [i for i in unread.get("items") or () if isinstance(i, dict)]
    kept = [i for i in items if i.get("entry_id")]
    sampled = [i for i in items if not i.get("entry_id")]
    lines += [
        f"  kept out by a person erasure: entry {_one_line(str(i['entry_id']))},"
        f" {_one_line(str(i.get('created_at') or '')) or 'date unknown'},"
        f" {_documents(i.get('count'))}"
        for i in kept
    ]
    lines += [f"  {line}" for line in _section("sample", sampled, ("reason", "rule_id", "address"))]
    if unread.get("truncated"):
        lines.append("  the sample leaves out some of the items not read")
    return lines


def _documents(count: Any) -> str:
    n = count if type(count) is int else 0
    return f"{n} document" if n == 1 else f"{n} documents"


def _cmd_check(args: argparse.Namespace) -> int:
    answered: dict[str, Any] = {}

    def show(out: dict[str, Any]) -> None:
        answered.update(out)
        for line in _text(out, (), CHECK_SECTIONS, CHECK_UNPRINTED):
            print(line)
        for line in _projection_lines(out):
            print(line)

    def keep(out: dict[str, Any]) -> list[str]:
        answered.update(out)
        return []

    body = {"name": args.name}
    if args.json:
        code = _call(args, "knowledge.source.check", body, notes=keep)
    else:
        code = _call(args, "knowledge.source.check", body, show=show)
    # An answer that does not say the source was reached is a failed probe.
    return 1 if code == 0 and answered.get("reachable") is not True else code


__all__ = ["register_knowledge_source_inspect_cli"]
