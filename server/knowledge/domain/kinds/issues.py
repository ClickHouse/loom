"""One issue as one document, for every tracker: five head lines, the body, then each
comment oldest first under its author and time, with Markdown hygiene outside code, then
under one `History` line each field change (a status, resolution or assignee changed)
oldest first, and a turn map whose turns are the body, each comment and each change.
Pure: no I/O.

Hygiene removes what a reader of the rendered issue never sees: HTML comments (the
prompts of an issue template), and images and `<img>` tags, each replaced by its alt text
unless that is empty or the placeholder `image`. Fenced and indented code and inline code
spans are left as they are, and every other character is kept byte for byte: no
whitespace is stripped and no Unicode normalization is applied.
"""

from __future__ import annotations

import functools
import re
from bisect import bisect_left
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from types import MappingProxyType
from typing import Any, Final, Literal

from server.core.errors import BadConfigError
from server.knowledge.domain.discussion import (
    DOCUMENT_MAX_BYTES,
    Participant,
    Turn,
    TurnMap,
    block_spans,
    fit_blocks,
)
from server.knowledge.domain.kinds.base import OptionSpec
from server.knowledge.domain.sources import ISSUE_EVENTS_MIGRATION
from server.settings import settings

# Why a comment is left out of the text, each counted in `ComposedIssue.dropped`.
DROP_REASONS = ("ignored_author", "hidden", "empty")
# The fields each tracker's history reports, which a source's `issue_event_fields` picks
# from, and those picked when it names none, each where the kind reports it
# (tests/fixtures/event_fields.json holds both, for the dashboard's copy).
EVENT_FIELDS: Final[Mapping[str, tuple[str, ...]]] = MappingProxyType(
    {
        "github": ("status", "resolution", "assignee", "labels", "title", "milestone"),
        "linear": ("status", "assignee", "priority", "project", "cycle", "title", "labels"),
    }
)
DEFAULT_EVENT_FIELDS: Final = ("status", "resolution", "assignee")
EVENT_FIELDS_KEY: Final = "issue_event_fields"  # the kinds' option
EVENT_VALUE_MAX_CHARS: Final = 1000  # not a setting: a field value as an event shows it
HISTORY_LINE: Final = "History"
# Alt texts that name nothing, compared case-folded after stripping: an image or tag with
# one of them is removed rather than replaced.
_PLACEHOLDER_ALTS = frozenset({"", "image"})


@dataclass(frozen=True, slots=True)
class IssueComment:
    author: str  # the display name or login; '' when the tracker names none
    author_id: str  # the tracker's user id; '' when none
    non_human: bool  # a bot, app or integration account
    created_at: datetime  # UTC
    url: str  # the comment's own link; '' when the tracker gives none
    body: str
    hidden: bool  # hidden or minimized upstream: left out and counted
    author_email: str = ""  # lower-cased; '' when the record names none


@dataclass(frozen=True, slots=True)
class IssueEvent:
    field: str  # the changed field: one of the kind's EVENT_FIELDS, or any a worker's record names
    from_value: str  # as shown upstream; '' for none
    to_value: str
    actor: str  # the display name or login; '' when the tracker names none
    actor_id: str  # the tracker's user id; '' when none
    actor_non_human: bool  # a bot, app or integration account
    at: datetime  # UTC
    url: str  # the event's own link; the issue's when the tracker has no event anchor
    event_id: str = ""  # the upstream id, for a stable order
    actor_email: str = ""  # lower-cased; '' when the record names none


@dataclass(frozen=True, slots=True)
class IssueHistory:
    """An issue's field changes as a turn read them: the first and the latest at least,
    with how many the history holds (`total`, None: as many as `events`), a floor when
    `more` is set (a history past its read bound)."""

    events: tuple[IssueEvent, ...] = ()
    total: int | None = None
    more: bool = False


NO_HISTORY: Final = IssueHistory()


@dataclass(frozen=True, slots=True)
class IssueRecord:
    number: str  # as the tracker shows it: "#12", "ENG-12"
    title: str
    url: str  # the issue's own link, which the body's turn cites
    container_label: Literal["Repository", "Team", "Project"]
    container: str
    state: str  # as shown: "open", "closed (completed)"
    labels: tuple[str, ...]
    author: str
    author_id: str
    author_non_human: bool
    opened_at: datetime  # UTC
    body: str
    comments: tuple[IssueComment, ...]  # any order; composed oldest first
    extra_head: tuple[tuple[str, str], ...] = ()  # more head lines, each `key: value`
    events: tuple[IssueEvent, ...] = ()  # any order; composed oldest first
    # The history's event count; None: as many as `events`.
    events_total: int | None = None
    events_more: bool = False  # the count is a floor: a history past its read bound
    author_email: str = ""  # lower-cased; '' when the record names none


@dataclass(frozen=True, slots=True)
class IgnoreLists:
    labels: frozenset[str] = frozenset()
    issue_authors: frozenset[str] = frozenset()  # their issues are not composed
    # Each account whose comments are left out, as `(author, non_human)`: a bot and a
    # person that share a name stay apart.
    comment_authors: frozenset[tuple[str, bool]] = frozenset()


@dataclass(frozen=True, slots=True)
class ComposedIssue:
    text: str
    # The body, each comment, then each field change the text holds; sorted, disjoint.
    turns: tuple[Turn, ...]
    participants: tuple[Participant, ...]
    dropped: Mapping[str, int]  # comments left out, by each of DROP_REASONS
    cut_comments: int  # the oldest comments the size bound left out
    # The history's events the text leaves out: its total less those kept.
    events_folded: int = 0

    def turn_map(self, *, topic: str, item_time: datetime) -> TurnMap:
        """The document's turn map; `item_time` is the issue's last update."""
        return TurnMap(
            "chat",
            "issue_thread",
            item_time,
            "turn",
            None,
            "",
            topic,
            self.participants,
            self.turns,
            (),
            False,
        )


def default_event_fields(kind: str) -> tuple[str, ...]:
    """DEFAULT_EVENT_FIELDS that the kind's history reports."""
    reported = EVENT_FIELDS.get(kind, ())
    return tuple(f for f in DEFAULT_EVENT_FIELDS if f in reported)


def event_fields_form(kind: str) -> str:
    """What the kind's `issue_event_fields` takes, as its refusal names it."""
    return f"a list of fields the {kind} history reports: {', '.join(EVENT_FIELDS[kind])}"


def parse_event_fields(kind: str, raw: Any) -> tuple[str, ...]:
    """A source's `issue_event_fields` as stored: fields of the kind's history, each once,
    in the kind's order; [] reads no history. ValueError for a value that is no list of
    strings, BadConfigError naming a field the kind's history does not report."""
    reported = EVENT_FIELDS[kind]
    if not isinstance(raw, list) or not all(isinstance(f, str) for f in raw):
        raise ValueError(event_fields_form(kind))
    for f in raw:
        if f not in reported:
            raise BadConfigError(
                f"kind_options.issue_event_fields: {f[:64]} is not a field the {kind} history "
                f"reports; fields: {', '.join(reported)}",
                reason="kind_options",
            )
    return tuple(f for f in reported if f in raw)


def event_fields_option(
    kind: str, *, for_items: Callable[[Sequence[Mapping[str, Any]]], bool] | None = None
) -> OptionSpec:
    """The kind's `issue_event_fields`: the fields of its history a source's issues show as
    History turns, the kind's default when unset, which a source's entry answers then; []
    reads no history. No history is read before every live replica stores event turns
    (`ISSUE_EVENTS_MIGRATION`), whatever the entry answers."""
    return OptionSpec(
        key=EVENT_FIELDS_KEY,
        default=default_event_fields(kind),
        parse=functools.partial(parse_event_fields, kind),
        expects=event_fields_form(kind),
        gate=ISSUE_EVENTS_MIGRATION,
        answer=list,
        for_items=for_items,
    )


def _omitted(count: int) -> str:
    return f"{count} earlier comment{' is' if count == 1 else 's are'} not included."


def _folded(count: int, more: bool, first: datetime, after: datetime | None) -> str:
    """The line after the first kept event that counts the events left out, dated by the
    kept events on each side of the gap."""
    if after is None:
        span = f"after {first:%Y-%m-%d}"
    else:
        span = f"between {first:%Y-%m-%d} and {after:%Y-%m-%d}"
    if more and not count:
        return f"Changes {span} are not included."
    noun = "change" if count == 1 and not more else "changes"
    verb = "is" if count == 1 and not more else "are"
    return f"{'More than ' if more else ''}{count} {noun} {span} {verb} not included."


def _value(text: str) -> str:
    if not text:
        return "(none)"
    if len(text) <= EVENT_VALUE_MAX_CHARS:
        return text
    return text[:EVENT_VALUE_MAX_CHARS] + "…"


def _event_text(e: IssueEvent) -> str:
    """An event's block, built from its field values: no Markdown hygiene runs over it."""
    when = f"{e.at:%Y-%m-%dT%H:%M:%SZ}"
    return (
        f"{e.actor or 'unknown'} changed {e.field} at {when}: "
        f"{_value(e.from_value)} → {_value(e.to_value)}"
    )


def _history(
    record: IssueRecord, events_max: int, room: int
) -> tuple[list[tuple[str, IssueEvent | None]], list[IssueEvent], int]:
    """The `History` parts of the text within `room` bytes, the events they keep and how
    many the history holds past those: the first event and the latest `events_max - 1`,
    oldest first, with one line after the first counting the ones between. Latest events
    that would pass `room` join that count, the oldest of them first; a room too small for
    the first event and that line keeps none."""
    events = sorted(record.events, key=lambda e: (e.at, e.event_id))
    total = record.events_total if record.events_total is not None else len(events)
    if not events:
        return [], [], max(total, 0)
    first, latest = events[0], events[max(1, len(events) - max(events_max - 1, 0)) :]
    lead = _event_text(first)
    texts = [_event_text(e) for e in latest]
    costs = [len(t.encode()) + 2 for t in texts]
    spent = len(HISTORY_LINE) + 2 + len(lead.encode()) + sum(costs)
    start = 0
    while True:
        folded = max(total - 1 - len(latest) + start, 0)
        line = ""
        if folded or record.events_more:
            after = latest[start].at if start < len(latest) else None
            line = _folded(folded, record.events_more, first.at, after)
        need = spent + (len(line.encode()) + 2 if line else 0)
        if need <= room or start == len(latest):
            break
        spent -= costs[start]
        start += 1
    if need > room:
        return [], [], max(total, 0)
    parts: list[tuple[str, IssueEvent | None]] = [(HISTORY_LINE, None), (lead, first)]
    if line:
        parts.append((line, None))
    parts += zip(texts[start:], latest[start:], strict=True)
    return parts, [first, *latest[start:]], folded


def _head(record: IssueRecord) -> str:
    """The issue's head lines. A value the record leaves empty, as a worker's record may
    its number, container or state, writes no line, or no part of one."""
    state = [f"State: {record.state}"] if record.state else []
    if record.labels:
        state.append(f"Labels: {', '.join(record.labels)}")
    lines = [
        " ".join(filter(None, (record.number, record.title))),
        f"{record.container_label}: {record.container}" if record.container else "",
        " · ".join(state),
        f"Author: {record.author or 'unknown'}",
        f"Opened: {record.opened_at:%Y-%m-%d}",
        *(f"{key}: {value}" for key, value in record.extra_head),
    ]
    return "\n".join(line for line in lines if line)


def _writer(by: IssueComment | IssueEvent) -> tuple[str, str, str, bool, datetime]:
    """Who wrote a comment or made a change, and when: name, the tracker's id, the email,
    whether a bot, and the time."""
    if isinstance(by, IssueEvent):
        return by.actor, by.actor_id, by.actor_email, by.actor_non_human, by.at
    return by.author, by.author_id, by.author_email, by.non_human, by.created_at


def _key(user_id: str, email: str, name: str) -> str:
    """The participant a writer is: by the tracker's id, else the email, else the name."""
    return user_id or email or name


def _participant(by: IssueComment | IssueEvent, store_kind: str) -> tuple[str, Participant]:
    """The key of who wrote `by` and their participant, with its email and `store_kind`,
    the source kind its id is an upstream author id of."""
    name, user_id, email, non_human, _ = _writer(by)
    return _key(user_id, email, name), Participant(name, email, user_id, non_human, store_kind)


def _participants(
    opener: IssueComment, said: Sequence[IssueComment | IssueEvent], store_kind: str
) -> tuple[tuple[Participant, ...], dict[str, int]]:
    """The issue's author first, then one participant per other distinct author or actor
    of `said`, keyed by the tracker's id, else the email, else the name, in the order they
    first write, with each key's index. The author holds index 0 even when the record
    names them by nothing, as a participant no key or turn names, so a first turn by
    anyone else, as an empty body leaves, is never read as the issue's
    (`speaker_match._body_turn`)."""
    key, author = _participant(opener, store_kind)
    index = {key: 0} if key else {}
    people = [author]
    for by in said:
        key, person = _participant(by, store_kind)
        if key and key not in index:
            index[key] = len(people)
            people.append(person)
    return tuple(people), index


def _turn(
    n: int, start: int, end: int, by: IssueComment | IssueEvent, index: Mapping[str, int]
) -> Turn:
    """The turn of a comment's or a change's block at [start, end) of the text."""
    name, user_id, email, non_human, at = _writer(by)
    return Turn(
        n,
        name,
        index.get(_key(user_id, email, name), -1),
        None,
        None,
        at,
        start,
        end,
        by.url,
        None,
        author_kind="bot" if non_human else "person",
        turn_kind="event" if isinstance(by, IssueEvent) else "",
    )


def compose_issue(
    record: IssueRecord,
    ignore: IgnoreLists,
    *,
    store_kind: str = "",
    max_bytes: int = DOCUMENT_MAX_BYTES,
    events_max: int | None = None,
) -> ComposedIssue | None:
    """The issue's document, or None when its author or one of its labels is ignored.
    Each participant carries `store_kind`: the source kind whose upstream author ids the
    record's ids are (a source's sync names its kind), '' for none (the tracker feed).

    The text is the head lines, the cleaned body when it holds text, then, oldest first,
    each comment that is not hidden, not by an ignored author and not empty once cleaned,
    as `<author> commented at <time>:` over its cleaned body, then under a `History` line
    each field change, oldest first, as `<actor> changed <field> at <time>: <from> → <to>`,
    one turn each; a change by an ignored commenter is kept, as it carries no words of
    theirs. Past `events_max` changes (`knowledge_issue_events_max` when the caller passes
    none) the first and the latest stay and one line after the first counts the others. Past
    `max_bytes` the head, the body and the changes stay, the oldest comments leave first and
    one line counts them; changes that alone would pass it fold more of their middle into
    that count, so the text stays within it whenever the head and the body do. A label or an
    author matches whole and in its stored case, a commenter together with whether it is a
    bot."""
    if record.author in ignore.issue_authors or not ignore.labels.isdisjoint(record.labels):
        return None
    dropped = dict.fromkeys(DROP_REASONS, 0)
    said: list[tuple[str, IssueComment]] = []
    for c in sorted(record.comments, key=lambda c: (c.created_at, c.url)):
        if c.hidden:
            dropped["hidden"] += 1
        elif (c.author, c.non_human) in ignore.comment_authors:
            dropped["ignored_author"] += 1
        elif not (text := clean_markdown(c.body)).strip():
            dropped["empty"] += 1  # a template's prompts and nothing else
        else:
            when = f"{c.created_at:%Y-%m-%dT%H:%M:%SZ}"
            said.append((f"{c.author or 'unknown'} commented at {when}:\n{text}", c))
    head = _head(record)
    body = clean_markdown(record.body)
    # The body is the issue author's first turn, cited by the issue's own link.
    opener = IssueComment(
        author=record.author,
        author_id=record.author_id,
        non_human=record.author_non_human,
        created_at=record.opened_at,
        url=record.url,
        body=body,
        hidden=False,
        author_email=record.author_email,
    )
    fixed: list[tuple[str, IssueComment | None]] = [(head, None)]
    if body.strip():
        fixed.append((body, opener))
    # The changes are paid for before the comments, which leave first past the bound, the
    # line that counts the comments left out set aside.
    fixed_bytes = len("\n\n".join(t for t, _ in fixed).encode())
    counted = len(_omitted(len(said)).encode()) + 2 if said else 0
    if events_max is None:
        events_max = settings.knowledge_issue_events_max
    history, kept, folded = _history(record, events_max, max_bytes - fixed_bytes - 2 - counted)
    room = max_bytes - (len("\n\n".join(t for t, _ in history).encode()) + 2 if history else 0)
    fitted, cut = fit_blocks(fixed, said, _omitted, room)
    parts: list[tuple[str, IssueComment | IssueEvent | None]] = [*fitted, *history]
    people, index = _participants(opener, [*(c for _, c in said[cut:]), *kept], store_kind)
    spans: Iterator[tuple[int, int, IssueComment | IssueEvent]] = block_spans(parts)
    turns = tuple(_turn(n, start, end, by, index) for n, (start, end, by) in enumerate(spans, 1))
    text = "\n\n".join(t for t, _ in parts)
    return ComposedIssue(text, turns, people, dropped, cut, folded)


# A fence opens at a line whose stripped start is a run of three or more backticks or
# tildes; a backtick fence's info string holds no backtick (CommonMark).
_FENCE = re.compile(r"\s*(`{3,}|~{3,})(.*)")
# Where a construct hygiene reads may start: a backtick run (an inline code span), an HTML
# comment, an image or an `<img>` tag.
_START = re.compile(r"`+|<!--|!\[|<img\b", re.IGNORECASE)
_TICKS = re.compile(r"`+")
_BLANK_LINE = re.compile(r"^[ \t\r]*$", re.MULTILINE)
# `![alt](destination "title")` or `![alt][ref]`, on one line.
_IMAGE = re.compile(r"!\[([^\]\n]*)\](?:\((?:[^()\n]|\([^()\n]*\))*\)|\[[^\]\n]*\])")
_ALT = re.compile(r"""\salt\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s"'=<>`]+))""", re.IGNORECASE)


def clean_markdown(text: str) -> str:
    """`text` with its HTML comments removed and its images and `<img>` tags replaced by
    their alt text, or removed when that is empty or `image`, outside fenced code,
    indented code and inline code spans. A line that held text and is blank only because
    of a removal is dropped; every other character is kept as it is. A fence that never
    closes stops the hygiene: every line from it on is kept as it is."""
    lines = text.split("\n")
    out: list[str] = []
    start = 0  # the first line of the run of prose being read
    i = 0
    code_before = False  # the line before was indented code
    while i < len(lines):
        line = lines[i]
        fence = _fence(line)
        # Indented code follows a blank line, the start of the text or more indented code,
        # so a line indented under a list item is not code.
        indented = line.startswith(("    ", "\t")) and (
            code_before or i == 0 or not lines[i - 1].strip()
        )
        if not (fence or indented):
            code_before = False
            i += 1
            continue
        out += _prose(lines[start:i])
        if fence:
            close = next((j for j in range(i + 1, len(lines)) if _closes(lines[j], fence)), None)
            if close is None:
                return "\n".join(out + lines[i:])
            out += lines[i : close + 1]
            i, code_before = close + 1, False
        else:
            out.append(line)
            i, code_before = i + 1, True
        start = i
    return "\n".join(out + _prose(lines[start:]))


def _fence(line: str) -> str:
    """The backtick or tilde run that opens a fence at `line`; '' when it opens none."""
    m = _FENCE.match(line)
    if m is None or (m.group(1)[0] == "`" and "`" in m.group(2)):
        return ""
    return m.group(1)


def _closes(line: str, fence: str) -> bool:
    """Whether `line` closes `fence`: a run of its character at least as long, and nothing
    after it but whitespace."""
    s = line.lstrip()
    run = len(s) - len(s.lstrip(fence[0]))
    return run >= len(fence) and not s[run:].strip()


def _prose(lines: Sequence[str]) -> list[str]:
    """A run of prose lines with each edit of `_edits` applied, less the lines an edit
    left blank."""
    if not lines:
        return []
    run = "\n".join(lines)
    pieces: list[tuple[str, bool]] = []  # (text, whether an edit put it there)
    at = 0
    for start, end, shown in _edits(run):
        pieces += [(run[at:start], False), (shown, True)]
        at = end
    pieces.append((run[at:], False))
    out: list[str] = []
    line, edited = "", False
    for text, edit in pieces:
        if edit:
            line, edited = line + text, True
            continue
        first, *rest = text.split("\n")
        line += first
        for part in rest:
            if line.strip() or not edited:
                out.append(line)
            line, edited = part, False
    if line.strip() or not edited:
        out.append(line)
    return out


def _edits(run: str) -> Iterator[tuple[int, int, str]]:
    """Each HTML comment, image and `<img>` tag of a run of prose outside its inline code
    spans, in order, as (start, end, the text shown in its place). Constructs are read
    left to right and the first to start wins, so a code span inside a comment is part of
    the comment, and a comment inside a code span is code."""
    ticks = [m.span() for m in _TICKS.finditer(run)]
    tick_at = {start: k for k, (start, _) in enumerate(ticks)}
    closer = _next_same_length(ticks)
    blanks = [m.start() for m in _BLANK_LINE.finditer(run)]
    # Once one opening finds no end after it, no later one can: each is looked for once.
    comment_ends = tag_ends = True
    at = 0
    while m := _START.search(run, at):
        start, token, at = m.start(), m.group(), m.end()
        if token[0] == "`":
            # A backtick run opens a code span closed by the next run of as many backticks
            # in the same paragraph; a run with none is text (CommonMark).
            k = tick_at[start]
            j = closer[k]
            if j is not None and not _blank_between(blanks, ticks[k][1], ticks[j][0]):
                at = ticks[j][1]
        elif token == "<!--":
            end = run.find("-->", at) if comment_ends else -1
            comment_ends = end >= 0
            if comment_ends:
                at = end + 3
                yield start, at, ""
        elif token == "![":
            if image := _IMAGE.match(run, start):
                at = image.end()
                yield start, at, _shown(image.group(1))
        else:
            end = run.find(">", at) if tag_ends else -1
            tag_ends = end >= 0
            if tag_ends:
                alt = _ALT.search(run, at, end)
                value = next((v for v in alt.groups() if v is not None), "") if alt else ""
                at = end + 1
                yield start, at, _shown(value)


def _next_same_length(runs: Sequence[tuple[int, int]]) -> list[int | None]:
    """For each run, the index of the next run of the same length; None when none."""
    found: list[int | None] = [None] * len(runs)
    last: dict[int, int] = {}
    for k in range(len(runs) - 1, -1, -1):
        length = runs[k][1] - runs[k][0]
        found[k] = last.get(length)
        last[length] = k
    return found


def _blank_between(blanks: Sequence[int], lo: int, hi: int) -> bool:
    i = bisect_left(blanks, lo)
    return i < len(blanks) and blanks[i] < hi


def _shown(alt: str) -> str:
    return "" if alt.strip().casefold() in _PLACEHOLDER_ALTS else alt


__all__ = [
    "DEFAULT_EVENT_FIELDS",
    "DROP_REASONS",
    "EVENT_FIELDS",
    "EVENT_FIELDS_KEY",
    "HISTORY_LINE",
    "NO_HISTORY",
    "ComposedIssue",
    "IgnoreLists",
    "IssueComment",
    "IssueEvent",
    "IssueHistory",
    "IssueRecord",
    "clean_markdown",
    "compose_issue",
    "default_event_fields",
    "event_fields_form",
    "event_fields_option",
    "parse_event_fields",
]
