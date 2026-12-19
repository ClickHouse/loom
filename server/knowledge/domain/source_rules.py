"""A served source's exclusion rules (docs/architecture/source-governance.md): parsing a
typed value into the keys the sync and governance compare, decoding a stored rule, and
matching a rule against what an item says of itself (`ItemMeta`). Pure: no I/O.

A rule keeps matching items out before they are fetched and deletes the stored items it
matches for good. A stored rule this build does not read is `RulesUnreadable`, never
"no rule": a reader taking it for none would fetch what an admin asked to keep out.

A participant key is exactly a `discussion_turns.speaker_keys` value, both built by
`discussion.speaker_key` with the one normalizer `discussion.normalize_name`; the `t:`,
`m:`, `o:`, `c:` and `a:` keys are the rules' own.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from functools import lru_cache
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from server.core.errors import BadConfigError
from server.knowledge.domain import slack
from server.knowledge.domain.discussion import ItemMeta, normalize_name, speaker_key
from server.knowledge.domain.source_controls import DISCUSSION_TYPES, kind_not_ready, utc_instant
from server.knowledge.domain.sources import meeting_id_of
from server.memory.domain.lineage import item_time_of, item_type_of

# The migration that creates the rules table; tests/unit/test_source_rules.py ties it to
# the file.
SOURCE_RULES_MIGRATION = 260
MAX_RULES = 100  # not a setting: the set_rules op's wire contract, per source
MAX_RULE_CHANGES = 20  # not a setting: the wire contract, per list per call
NOTE_CHARS = 200  # not a setting: the wire contract
TITLE_MIN, TITLE_MAX = 3, 64  # not a setting: the wire contract
SAMPLE = 20  # not a setting: the wire contract, samples per rule in a preview
MATCHED_CHARS = 200  # not a setting: the matched text a sample quotes
RULE_KINDS = ("title_contains", "participant", "meeting", "occurrence", "thread", "document")
# A source kind takes rules once its turn feeds every listed item to the gate.
KINDS_OF: dict[str, frozenset[str]] = {
    "recording": frozenset({"title_contains", "participant", "meeting", "occurrence", "document"}),
    "gdrive": frozenset({"title_contains", "participant", "document"}),
    "notion": frozenset({"title_contains", "document"}),
    "linear": frozenset({"title_contains", "document"}),
    "slack": frozenset({"title_contains", "participant", "thread", "document"}),
}
# The fields of each kind's value; a participant takes exactly one identifier and a thread
# one of two forms.
_VALUE_KEYS = {
    "title_contains": ({"text"},),
    "participant": ({"email"}, {"slack_user_id"}, {"speaker_name"}),
    "meeting": ({"meeting_id"},),
    "occurrence": ({"meeting_id", "date", "timezone"},),
    "thread": ({"permalink"}, {"channel_id", "thread_ts"}),
    "document": ({"address"},),
}
_IDENTIFIERS = {"email": "email", "slack_user_id": "slack_id", "speaker_name": "name"}
_MEETING_ID_RE = re.compile(r"\d{9,12}")  # the recording config's own rule (RECORDING_ID_RE)
_DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")
_TS_RE = re.compile(r"\d{10}\.\d{6}")  # a Slack ts, the typed {channel_id, thread_ts} form
_CHANNEL_RE = re.compile(r"C[A-Z0-9]{6,20}")  # public channels only, as parse_link refuses D…, G…
UNREADABLE_LABEL = "A rule Loom couldn't read"


class RulesUnreadable(ValueError):
    """A stored rule this build does not read, or a rules read that failed."""


def rule_number(rule_id: str) -> int:
    """The n of `r_<n>`; 0 for anything else."""
    tail = rule_id.removeprefix("r_")
    return int(tail) if tail.isdigit() and rule_id.startswith("r_") else 0


def asked_reason(kind: str, reason: str | None) -> str:
    """Why a person asked a rule's removals: a `document` rule's reason or privacy, the
    default a document rule takes when none is sent, which also stands for a row stored
    before reasons were recorded; '' for another kind, which carries no reason. A new rule
    is stored with it, and the removals metric and the admins' email name it."""
    return (reason or "privacy") if kind == "document" else ""


@dataclass(frozen=True, slots=True)
class Rule:
    rule_id: str
    kind: str
    value: Mapping[str, str]
    match_keys: tuple[str, ...]
    note: str
    created_by: str
    created_at: datetime
    # A `document` rule's: why it removed the document for good (REASONS) and who asked,
    # an email address or a principal; '' on other kinds.
    reason: str = ""
    requester: str = ""

    def label(self) -> str:
        """The rule in words, as the dashboard and the CLI list it."""
        v = self.value
        if self.kind == "title_contains":
            return f"Title contains '{v.get('text', '')}'"
        if self.kind == "participant":
            return f"Attended by {next(iter(v.values()), '')}"
        if self.kind == "meeting":
            return f"Meeting {v.get('meeting_id', '')}"
        if self.kind == "occurrence":
            meeting, day, zone = v.get("meeting_id", ""), v.get("date", ""), v.get("timezone", "")
            return f"Meeting {meeting} on {day} ({zone})"
        if self.kind == "thread":
            return f"Thread {v.get('channel_id', '')} {v.get('thread_ts', '')}"
        return "One document"


@dataclass(frozen=True, slots=True)
class Matched:
    # topic | title | first_line | participant | meeting_id | starts_at | thread | address
    field: str
    text: str  # the matched field's value, at most MATCHED_CHARS characters


@dataclass(frozen=True, slots=True)
class RuleSet:
    rules: tuple[Rule, ...]
    # (rule_id, version) of every row read: what an op planned on
    versions: tuple[tuple[str, int], ...] = ()
    kind: str = ""  # the source kind: which field a title rule reads

    def excludes(self, meta: ItemMeta) -> str | None:
        """The first rule (by number) that matches `meta`, or None."""
        return next((r.rule_id for r in self.rules if self.match(r, meta) is not None), None)

    def active(self, rule_id: str) -> bool:
        return any(r.rule_id == rule_id for r in self.rules)

    def unchecked(self, meta: ItemMeta) -> tuple[str, ...]:
        """The rules that cannot be decided on `meta`: it is written, and counted."""
        return tuple(r.rule_id for r in self.rules if self.why_unchecked(r, meta))

    def why_unchecked(self, rule: Rule, meta: ItemMeta) -> str:
        """'' when `rule` can be decided on `meta`, else why not: a participant rule on a
        meeting or chat item with no participant data (`no_participant_data`) or none of
        the rule's identifier type (`no_participant_emails`, `no_slack_ids`); a recording's
        title rule on an item with no topic (`no_topic`). A whole channel-day is judged by
        its parts, so '' for an `item_rules_only` meta."""
        if meta.item_rules_only:
            return ""
        if rule.kind == "title_contains":
            return "no_topic" if self.kind == "recording" and not meta.topic else ""
        if rule.kind != "participant" or meta.item_type not in DISCUSSION_TYPES:
            return ""
        if not meta.participants_known:
            return "no_participant_data"
        prefix = rule.match_keys[0].split(":", 1)[0]
        if prefix == "email" and not meta.participant_emails:
            return "no_participant_emails"
        if prefix == "slack_id" and not meta.participant_slack_ids:
            return "no_slack_ids"
        return ""

    def match(self, rule: Rule, meta: ItemMeta) -> Matched | None:
        """What of `meta` the rule matches, or None. A recording's title rule reads the
        meeting's topic alone: its title is Loom's `Meeting <id> <time>`, which would match
        by date, time or id. An `item_rules_only` meta is matched by item rules only."""
        if meta.item_rules_only and rule.kind in ("participant", "title_contains"):
            return None
        key = rule.match_keys[0]
        if rule.kind == "title_contains":
            field = _TITLE_FIELDS.get(self.kind, "title")
            text = getattr(meta, field)
            if text and key[2:] in normalize_name(text):
                return Matched(field, text[:MATCHED_CHARS])
            return None
        if rule.kind == "participant":
            return _participant(key, meta)
        if rule.kind == "meeting":
            return Matched("meeting_id", meta.meeting_id) if meta.meeting_id == key[2:] else None
        if rule.kind == "occurrence":
            return _occurrence(rule.value, meta)
        if rule.kind == "thread":
            _, channel, ts = key.split(":", 2)
            if meta.channel_id.lower() == channel and meta.thread_ts == ts:
                return Matched("thread", f"{meta.channel_id} {ts}")
            return None
        return Matched("address", meta.address[:MATCHED_CHARS]) if meta.address == key[2:] else None


_TITLE_FIELDS = {"recording": "topic", "slack": "first_line"}
_PARTICIPANT_FIELDS = {
    "email": "participant_emails",
    "slack_id": "participant_slack_ids",
    "name": "participant_names",
}


def _participant(key: str, meta: ItemMeta) -> Matched | None:
    kind = key.split(":", 1)[0]
    values: Iterable[str] = getattr(meta, _PARTICIPANT_FIELDS[kind])
    found = next((v for v in values if speaker_key(kind, v) == key), None)  # type: ignore[arg-type]
    return Matched("participant", found[:MATCHED_CHARS]) if found is not None else None


def _occurrence(value: Mapping[str, str], meta: ItemMeta) -> Matched | None:
    if meta.meeting_id != value.get("meeting_id") or meta.starts_at is None:
        return None
    start, end = occurrence_window(value.get("date", ""), value.get("timezone", ""))
    if start <= meta.starts_at.astimezone(UTC) < end:
        return Matched("starts_at", _z(meta.starts_at))
    return None


def _z(at: datetime) -> str:
    return at.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


@lru_cache(maxsize=256)
def occurrence_window(day: str, timezone: str) -> tuple[datetime, datetime]:
    """The UTC window [00:00 local, the next 00:00 local) of `day` in `timezone`: 23, 24
    or 25 hours across a daylight-saving change."""
    zone = ZoneInfo(timezone)
    d = date.fromisoformat(day)
    start = datetime.combine(d, time(0), tzinfo=zone)
    end = datetime.combine(d + timedelta(days=1), time(0), tzinfo=zone)
    return start.astimezone(UTC), end.astimezone(UTC)


def _refuse(message: str, reason: str) -> BadConfigError:
    return BadConfigError(message, reason=reason)


def _fields(kind: str, value: Mapping[str, str]) -> dict[str, str]:
    """The value trimmed, refused unless it is one of the kind's forms with no empty field."""
    if not isinstance(value, Mapping) or not all(
        isinstance(k, str) and isinstance(v, str) for k, v in value.items()
    ):
        raise _refuse("A rule's value is an object of strings.", "value")
    trimmed = {k: v.strip() for k, v in value.items()}
    if kind == "occurrence" and set(trimmed) == {"meeting_id", "date"}:
        raise _refuse(
            "Name the meeting's time zone, for example Europe/Berlin.", "timezone_required"
        )
    if set(trimmed) not in _VALUE_KEYS[kind] or not all(trimmed.values()):
        forms = " or ".join(
            "{" + ", ".join(sorted(f)) + "}" for f in sorted(_VALUE_KEYS[kind], key=sorted)
        )
        raise _refuse(f"A {kind} rule takes {forms}, each not empty.", "value")
    return trimmed


def parse_rule(
    source_kind: str, kind: str, value: Mapping[str, str], note: str
) -> tuple[str, dict[str, str], tuple[str, ...]]:
    """(kind, the value as stored, its match keys); BadConfigError with `detail.reason`."""
    if source_kind not in KINDS_OF:
        raise kind_not_ready(source_kind)
    if kind not in RULE_KINDS or kind not in KINDS_OF[source_kind]:
        raise _refuse(f"A {source_kind} source takes no {kind} rule.", "rule_kind")
    if len(note) > NOTE_CHARS:
        raise _refuse(f"A rule's note takes at most {NOTE_CHARS} characters.", "note_long")
    v = _fields(kind, value)
    if kind == "title_contains":
        text = v["text"]
        if len(text) < TITLE_MIN:
            raise _refuse("A title rule needs 3 to 64 characters.", "title_short")
        if len(text) > TITLE_MAX:
            raise _refuse("A title rule needs 3 to 64 characters.", "title_long")
        return kind, v, ("t:" + normalize_name(text),)
    if kind == "participant":
        ((field, ident),) = v.items()
        if field == "email" and "@" not in ident:
            raise _refuse("An email rule needs an email address.", "value")
        return kind, v, (speaker_key(_IDENTIFIERS[field], ident),)  # type: ignore[arg-type]
    if kind in ("meeting", "occurrence"):
        meeting = "".join(v["meeting_id"].split())
        if not _MEETING_ID_RE.fullmatch(meeting):
            raise _refuse("A meeting ID is the 9 to 12 digits of the Zoom invite.", "meeting_id")
        if kind == "meeting":
            return kind, {"meeting_id": meeting}, ("m:" + meeting,)
        start, end = _window(v["date"], v["timezone"])
        stored = {"meeting_id": meeting, "date": v["date"], "timezone": v["timezone"]}
        return kind, stored, (f"o:{meeting}:{_z(start)}:{_z(end)}",)
    if kind == "thread":
        stored = thread_value(v)
        return kind, stored, (f"c:{stored['channel_id'].lower()}:{stored['thread_ts']}",)
    return kind, v, ("a:" + v["address"],)


def _window(day: str, timezone: str) -> tuple[datetime, datetime]:
    if not _DATE_RE.fullmatch(day):
        raise _refuse("An occurrence's date reads YYYY-MM-DD.", "date")
    try:
        date.fromisoformat(day)
    except ValueError:
        raise _refuse("An occurrence's date reads YYYY-MM-DD.", "date") from None
    try:
        return occurrence_window(day, timezone)
    except (ZoneInfoNotFoundError, ValueError):
        raise _refuse(
            f"{timezone!r} is no time zone Loom knows; name one such as Europe/Berlin.",
            "timezone",
        ) from None


def thread_value(value: Mapping[str, str]) -> dict[str, str]:
    """A thread as stored, {channel_id, thread_ts}: from a permalink (a reply's names its
    thread through `thread_ts`), or from the typed form."""
    if "permalink" in value:
        link = slack.parse_link(value["permalink"])
        if isinstance(link, str) or not link.ts:
            why = link if isinstance(link, str) else "it names no message"
            raise _refuse(f"Not a Slack thread link: {why}.", "permalink")
        return {"channel_id": link.channel_id, "thread_ts": link.thread_ts or link.ts}
    channel, ts = value["channel_id"].upper(), value["thread_ts"]
    if not _CHANNEL_RE.fullmatch(channel) or not _TS_RE.fullmatch(ts):
        raise _refuse("A thread is a public channel id (C…) and a message ts.", "value")
    return {"channel_id": channel, "thread_ts": ts}


def canonical(kind: str, value: Mapping[str, str]) -> dict[str, Any]:
    """An added rule as the preview hash carries it."""
    return {"kind": kind, "value": dict(sorted(value.items()))}


def _same_keys(kind: str, stored: tuple[str, ...], parsed: tuple[str, ...]) -> bool:
    """Whether `stored` are the keys `parse_rule` writes for the value. An occurrence key's
    UTC window comes from the time-zone database, which an update or another build's copy
    can move, so only its meeting id is compared: the match computes the window from the
    value, and a rule never turns unreadable over data derived from it."""
    if kind != "occurrence":
        return stored == parsed
    return len(stored) == 1 and stored[0].split(":", 2)[:2] == parsed[0].split(":", 2)[:2]


def decode_rule(row: Mapping[str, Any], *, source_kind: str) -> Rule:
    """One active rule row, its keys as this build parses its value; RulesUnreadable for
    a kind this build does not read, a value that is no JSON object of strings, or keys
    `parse_rule` would not write (an occurrence's window aside, `_same_keys`)."""
    try:
        kind, note = str(row["kind"]), str(row.get("note") or "")
        raw = row["value"]
        value = json.loads(raw) if isinstance(raw, str | bytes) else raw
        keys = tuple(str(k) for k in row["match_keys"])
        created_at = row["created_at"]
    except (KeyError, TypeError, ValueError):
        raise RulesUnreadable("a column is missing or not its type") from None
    if not isinstance(created_at, datetime):
        raise RulesUnreadable("created_at is not a time")
    try:
        parsed_kind, stored, expected = parse_rule(source_kind, kind, value, note)
    except BadConfigError as e:
        raise RulesUnreadable(f"the rule does not parse: {e.extra.get('reason', '')}") from None
    if not _same_keys(parsed_kind, keys, expected) or stored != value:
        raise RulesUnreadable("the stored keys are not the value's")
    return Rule(
        rule_id=str(row["rule_id"]),
        kind=parsed_kind,
        value=stored,
        match_keys=expected,
        note=note,
        created_by=str(row.get("created_by") or ""),
        created_at=utc_instant(created_at),
        reason=str(row.get("reason") or ""),
        requester=str(row.get("requester") or ""),
    )


@dataclass(frozen=True, slots=True)
class TurnHeader:
    """A stored document's newest turn-map row, its header columns only."""

    topic: str
    participant_emails: tuple[str, ...]
    speaker_keys: tuple[str, ...]  # discussion.speaker_key values


def _keyed(keys: Iterable[str], prefix: str) -> tuple[str, ...]:
    return tuple(k.removeprefix(prefix) for k in keys if k.startswith(prefix))


def default_stored_item_meta(
    *, uri: str, title: str, metadata: Mapping[str, Any], header: TurnHeader | None
) -> ItemMeta:
    """A stored document as its rules read it, for a kind with no builder of its own: the
    topic and participants from its turn-map header alone (never from metadata), a
    recording's meeting id from its metadata or its pre-meeting-id title."""
    keys = header.speaker_keys if header is not None else ()
    when = item_time_of(metadata)
    transcript = metadata.get("ingested_format") == "transcript"
    return ItemMeta(
        item_id=str(metadata.get("ingested_from") or ""),
        address=uri,
        item_type=item_type_of(metadata),
        item_time=when,
        title=title,
        topic=header.topic if header is not None else "",
        participant_emails=tuple(
            dict.fromkeys([*(header.participant_emails if header else ()), *_keyed(keys, "email:")])
        ),
        participant_slack_ids=_keyed(keys, "slack_id:"),
        participant_names=_keyed(keys, "name:"),
        participants_known=bool(keys),
        meeting_id=meeting_id_of(metadata, title),
        starts_at=when if transcript else None,
    )


__all__ = [
    "KINDS_OF",
    "MATCHED_CHARS",
    "MAX_RULES",
    "MAX_RULE_CHANGES",
    "NOTE_CHARS",
    "RULE_KINDS",
    "SAMPLE",
    "SOURCE_RULES_MIGRATION",
    "TITLE_MAX",
    "TITLE_MIN",
    "UNREADABLE_LABEL",
    "Matched",
    "Rule",
    "RuleSet",
    "RulesUnreadable",
    "TurnHeader",
    "asked_reason",
    "canonical",
    "decode_rule",
    "default_stored_item_meta",
    "occurrence_window",
    "parse_rule",
    "rule_number",
    "thread_value",
]
