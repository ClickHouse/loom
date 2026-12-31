"""A `slack` source's workspace export, read: which members the export ZIP holds, its
channel and user lists, the workspace it belongs to, each channel's day files in day
order, a day file's messages reduced to the fields the renderer reads, each thread's
root day and reply days, and where a message falls against the channel's read floor and
an import's window. No I/O: `server/knowledge/app/archive_parts.py` reads the bytes.

The export holds `channels.json`, `users.json` and one folder per channel, named after
it, with one `YYYY-MM-DD.json` file per day that has a message. A reply sits in the file
of its own day, so a thread whose replies run over several days is found through the
thread index. When the export includes them, `groups.json`, `dms.json` and `mpims.json`
list the private, direct and multi-person conversations, whose folders no channel names:
those are counted and never read. Emails in `users.json` are dropped as it is parsed.

A list or day file that is no JSON list raises `ArchiveFormatError` with a code, never
the file's text.

The import leg (`server/knowledge/app/archive_leg.py`) plans its documents with the rest:
each thread whole at its root's day, gathering replies from other days through the
channel's thread index, which keeps only the threads that cross days once a channel's
members are all read (`cross_day`); a reply whose root the export lacks is an orphan
(`orphans_of`). Messages outside a thread are planned by their UTC day, as live sync's
channel-days hold them, whatever midnight the export cut its files at (`channel_days`).
A walk's progress in day files comes from its position (`days_done`), and a finished
preview's hash from the request and its counts (`preview_digest`). Every address an
import writes starts with its export's workspace (`job_prefix`), which bounds an undo's
reads to the job's own addresses.
"""

from __future__ import annotations

import json
import re
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, fields
from datetime import date, datetime
from typing import Any, Final, Literal

from server.core.datetimes import iso_utc_ms
from server.knowledge.domain.archive_jobs import JobRow
from server.knowledge.domain.slack import (
    ADDRESS_PREFIX,
    CONVERSATION_RE,
    MEMBER_RE,
    SLACKBOT,
    parse_ts,
    readable,
    ts_key,
    utc_day,
)
from server.knowledge.domain.source_controls import preview_sha256

ARCHIVE_KINDS: Final = ("slack",)  # the source kinds whose export format this reads
MAX_ARCHIVE_PARTS: Final = 1024  # not a setting: the wire bound on an import's upload parts
# One member's compressed and inflated size, and the JSON values (arrays, objects, keys and
# scalars) it may hold. While json.loads builds a member, its text takes up to
# PARSE_BYTE_FACTOR times its bytes (once decoded and once in its strings, at 4 bytes a
# character when one is past U+FFFF) and each value up to PARSE_VALUE_BYTES more
# (`archive_parts.parse_bound`): the two bound the reader's memory.
MEMBER_MAX_BYTES: Final = 64 * 2**20  # not a setting: the reader's stated memory bound
PARSE_BYTE_FACTOR: Final = 8  # not a setting: measured
PARSE_VALUE_BYTES: Final = 110  # not a setting: measured
# 2,000,000 values take about 0.2 GiB once parsed. users.json holds about 100 values a
# person and channels.json one for each channel member, so about 20,000 people or about
# 2,000,000 channel memberships in all reach it. A member at both bounds holds about
# 0.77 GiB while it is parsed: its 64 MiB, 0.5 GiB of text and 0.2 GiB of values.
MEMBER_VALUES_MAX: Final = 2_000_000  # not a setting: the reader's stated memory bound
BY_CHANNEL_MAX: Final = 500  # not a setting: the channels one answer lists
# What a person does about an export past knowledge_source_archive_max_bytes: every
# surface that refuses one prints these words.
TOO_LARGE_REMEDY: Final = (
    "export a shorter date range, or ask an operator to raise knowledge_source_archive_max_bytes"
)
# An undo walks the copies its job wrote in pages of addresses, and saves its progress on
# the job row after each batch of them, so a crash repeats at most one batch.
UNDO_PAGE: Final = 1_000  # not a setting: addresses one page of an undo reads
UNDO_BATCH: Final = 100  # not a setting: addresses between two saves of an undo

SkipReason = Literal[
    "live_window",
    "exists_live",
    "already_imported",
    "outside_request",
    "not_read_live",
    "channel_private",
    "channel_external",
    "channel_not_found",
    "archived",
    "not_in_channel",
    "channel_public",
    "not_a_channel",
    "state_unreadable",
    "conversation_not_read",
    "excluded",
    "rule",
    "opted_out",
    "retention",
    "answer_app_post",
    # A thread no person wrote in, which the source's bot thread rule leaves out.
    "bot_thread",
    "secret_refused",
    "member_too_large",
    "too_large",
    "root_not_in_archive",
    "source_full",
    "org_full",
    "write_refused",
    # The messages of a person with an active keep-out entry in the namespace, which the
    # write stores as the placeholder; the key names no person.
    "excluded: person",
]

_DAY_MEMBER = re.compile(r"(?P<folder>[^/]+)/(?P<day>\d{4}-\d{2}-\d{2})\.json")
CHANNELS_JSON: Final = "channels.json"
USERS_JSON: Final = "users.json"
CONVERSATION_LISTS: Final = ("groups.json", "dms.json", "mpims.json")
# The message fields kept from a day file: what the renderer and the sync's checks read.
KEEP_KEYS: Final = frozenset(
    {
        "type",
        "subtype",
        "user",
        "text",
        "ts",
        "thread_ts",
        "reply_count",
        "reply_users",
        "reply_users_count",
        "latest_reply",
        "bot_id",
        "username",
        "app_id",
        "files",
        "bot_profile",
        "reactions",
        "hidden",
        "edited",
        "parent_user_id",
        "metadata",
    }
)
# The keys kept of each nested object.
_FILE_KEYS = ("name", "title")
_BOT_KEYS = ("name", "app_id", "id")
_EDITED_KEYS = ("user", "ts")
_REACTION_KEYS = ("name", "users", "count")
_METADATA_KEYS = ("event_type",)  # marks an answer app's post (`slack.excluding_entries`)
_NAME_MAX = 80  # not a setting: the platform's channel name bound


class ArchiveFormatError(ValueError):
    """A list or day file that is no JSON list. `reason` is a code, never the file's text."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True, slots=True)
class MemberPlan:
    """The export's members by role, from their names alone."""

    prefix: str  # '' or the one folder the export was wrapped in, with its '/'
    channels_json: str | None
    users_json: str | None
    conversation_lists: tuple[str, ...]  # present, never read
    days: Mapping[str, tuple[tuple[date, str], ...]]  # folder -> (day, member), in day order
    ignored: int  # members matching no rule


@dataclass(frozen=True, slots=True)
class ArchiveChannel:
    channel_id: str
    name: str
    folder: str


@dataclass(frozen=True, slots=True)
class ArchiveUser:
    """A workspace member as `users.json` lists it, without the profile or its email.
    `display_name` is the name a member lookup shows (`slack.user_info`): the first not
    blank of the normalized display name, the display name, the real name and the
    handle."""

    user_id: str
    name: str
    display_name: str
    team_id: str
    is_bot: bool


@dataclass(frozen=True, slots=True)
class ArchiveLayout:
    channels: tuple[ArchiveChannel, ...]  # sorted by channel id
    days: Mapping[str, tuple[tuple[date, str], ...]]  # channel id -> (day, member)
    conversations_skipped: int  # day files of folders no channel names


@dataclass(frozen=True, slots=True)
class ThreadSpan:
    root_day: date | None  # the day file holding the root; None while the export shows none
    reply_days: tuple[date, ...]  # the day files holding its replies, ascending


ThreadIndex = Mapping[str, ThreadSpan]  # thread ts (the root's ts) -> its span
# A channel's day files whose messages outside a thread fall on UTC days other than the
# file's own (an export cut at another midnight than UTC's): file day -> those days.
DaySpread = Mapping[date, tuple[date, ...]]


# The fields `ChannelCount.from_dict` reads as ints.
_CHANNEL_INTS = frozenset({"messages", "documents", "days"})


@dataclass(slots=True)
class ChannelCount:
    name: str
    reason: str = ""
    messages: int = 0
    documents: int = 0
    days: int = 0  # day files of this channel never read
    live_status: str = ""  # for not_read_live: not_held, or the source's follow status
    extra: dict[str, Any] = field(default_factory=dict)  # keys a later build wrote, kept as read

    def to_dict(self) -> dict[str, Any]:
        own = {f.name: getattr(self, f.name) for f in fields(self) if f.name != "extra"}
        return {**self.extra, **own}

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> ChannelCount:
        count = cls(name=str(raw.get("name") or ""))
        for key, value in raw.items():
            if key in _CHANNEL_INTS:
                setattr(count, key, int(value))
            elif key in ("reason", "live_status"):
                setattr(count, key, str(value))
            elif key != "name":
                count.extra[key] = value
        return count


# The fields `ArchiveCounts.from_json` reads as ints.
_COUNT_INTS = frozenset(
    {
        "channels_found",
        "channels_importable",
        "messages",
        "threads",
        "documents",
        "documents_held_live",
        "days_total",
        "days_read",
    }
)


@dataclass(slots=True)
class ArchiveCounts:
    """An import's figures. `skipped` counts messages per reason, from the day files read;
    `not_read` counts day files per reason that are never opened, so that `messages` is
    the sum of `skipped` and the messages written, and a skipped channel costs no read."""

    channels_found: int = 0
    channels_importable: int = 0
    messages: int = 0
    threads: int = 0
    documents: int = 0
    documents_held_live: int = 0
    days_total: int = 0  # the day files of the export's channels
    days_read: int = 0  # those the walk is past
    skipped: dict[str, int] = field(default_factory=dict)
    not_read: dict[str, int] = field(default_factory=dict)
    by_channel: dict[str, ChannelCount] = field(default_factory=dict)
    oldest_at: str = ""
    newest_at: str = ""
    extra: dict[str, Any] = field(default_factory=dict)  # keys a later build wrote, kept as read

    def channel(self, channel_id: str, name: str, reason: str = "", live_status: str = "") -> None:
        """Names a channel, with the reason it is skipped whole and its live status."""
        count = self._count(channel_id)
        count.name = name
        count.reason = reason or count.reason
        count.live_status = live_status or count.live_status

    def add(
        self, channel_id: str, reason: SkipReason | None, messages: int, *, documents: int = 0
    ) -> None:
        """Counts `messages` read in a channel, skipped for `reason` or else planned or
        written in `documents`."""
        self.messages += messages
        self.documents += documents
        if reason:
            self.skipped[reason] = self.skipped.get(reason, 0) + messages
        if channel_id:
            count = self._count(channel_id)
            count.messages += messages
            count.documents += documents

    def not_read_days(self, channel_id: str, reason: SkipReason, days: int) -> None:
        """Counts `days` day files never read for `reason`; '' names no channel."""
        self.not_read[reason] = self.not_read.get(reason, 0) + days
        if channel_id:
            self._count(channel_id).days += days

    def seen(self, at: datetime) -> None:
        """Widens the time span of the messages counted to `at`."""
        stamp = iso_utc_ms(at)  # one fixed-width form, so the strings order as the times do
        if not self.oldest_at or stamp < self.oldest_at:
            self.oldest_at = stamp
        if stamp > self.newest_at:
            self.newest_at = stamp

    def changed_channels(self, preview: ArchiveCounts) -> list[str]:
        """The channels whose reason differs from `preview`'s, sorted."""
        ids = self.by_channel.keys() | preview.by_channel.keys()
        return sorted(c for c in ids if _reason_of(self, c) != _reason_of(preview, c))

    def to_json(self) -> str:
        own: dict[str, Any] = {
            f.name: getattr(self, f.name)
            for f in fields(self)
            if f.name not in ("by_channel", "extra")
        }
        own["by_channel"] = {cid: c.to_dict() for cid, c in self.by_channel.items()}
        return json.dumps({**self.extra, **own}, sort_keys=True, separators=(",", ":"))

    @classmethod
    def from_json(cls, raw: str) -> ArchiveCounts:
        """Counts as `to_json` wrote them; '' reads as none, and a key this build does not
        know is kept in `extra`."""
        body = json.loads(raw) if raw else {}
        if not isinstance(body, dict):
            raise ValueError("archive counts are not a JSON object")
        counts = cls()
        for key, value in body.items():
            if key in _COUNT_INTS:
                setattr(counts, key, int(value))
            elif key in ("oldest_at", "newest_at"):
                setattr(counts, key, str(value))
            elif key in ("skipped", "not_read"):
                setattr(counts, key, {str(k): int(v) for k, v in value.items()})
            elif key == "by_channel":
                counts.by_channel = {str(c): ChannelCount.from_dict(v) for c, v in value.items()}
            else:
                counts.extra[key] = value
        return counts

    def _count(self, channel_id: str) -> ChannelCount:
        count = self.by_channel.get(channel_id)
        if count is None:
            count = self.by_channel[channel_id] = ChannelCount(name="")
        return count


def _reason_of(counts: ArchiveCounts, channel_id: str) -> str:
    found = counts.by_channel.get(channel_id)
    return found.reason if found else ""


def gib(n: int) -> str:
    """`n` bytes in GiB with one decimal, as a refusal of an export's size words it."""
    return f"{n / 2**30:.1f}"


def plan_members(names: Sequence[str]) -> MemberPlan:
    """The members' roles from their names. The export may be wrapped in one top-level
    folder, found by its `channels.json`; with no `channels.json` at the root or in exactly
    one such folder, `channels_json` is None."""
    names_set = frozenset(names)
    prefix = ""
    if CHANNELS_JSON not in names_set:
        wrapped = [n for n in names if n.count("/") == 1 and n.endswith("/" + CHANNELS_JSON)]
        if len(wrapped) == 1:
            prefix = wrapped[0].removesuffix(CHANNELS_JSON)
    found: dict[str, list[tuple[date, str]]] = {}
    lists: list[str] = []
    ignored = 0
    for name in names:
        inner = name[len(prefix) :] if name.startswith(prefix) else ""
        if inner in (CHANNELS_JSON, USERS_JSON):
            continue
        if inner in CONVERSATION_LISTS:
            lists.append(name)
            continue
        matched = _DAY_MEMBER.fullmatch(inner)
        day = _day(matched.group("day")) if matched else None
        if matched is None or day is None:
            ignored += 1
            continue
        found.setdefault(matched.group("folder"), []).append((day, name))
    return MemberPlan(
        prefix=prefix,
        channels_json=_held(prefix + CHANNELS_JSON, names_set),
        users_json=_held(prefix + USERS_JSON, names_set),
        conversation_lists=tuple(sorted(lists)),
        days={folder: tuple(sorted(held)) for folder, held in found.items()},
        ignored=ignored,
    )


def _held(name: str, names: frozenset[str]) -> str | None:
    return name if name in names else None


def _day(text: str) -> date | None:
    try:
        return date.fromisoformat(text)
    except ValueError:
        return None


def _named(*values: Any) -> str:
    """The first of `values` that is text and not blank, as a member lookup picks a name;
    '' when none is."""
    return next((v for v in map(_text, values) if v.strip()), "")


def _json_list(raw: bytes) -> list[Any] | None:
    """`raw` as a JSON list, or None for anything else (bad UTF-8 and runaway nesting
    included)."""
    try:
        body = json.loads(raw)
    except (ValueError, RecursionError):
        return None
    return body if isinstance(body, list) else None


def _text(value: Any) -> str:
    return value if isinstance(value, str) else ""


def parse_channels(raw: bytes) -> list[ArchiveChannel]:
    """`channels.json`'s channels in file order. An entry whose id is no conversation id
    (`CONVERSATION_RE`, as live sync reads one) or whose name is not valid is left out, and
    a repeated id or name keeps its first entry, so each folder is one channel's."""
    entries = _json_list(raw)
    if entries is None:
        raise ArchiveFormatError("channels_not_a_list")
    out: list[ArchiveChannel] = []
    ids: set[str] = set()
    folders: set[str] = set()
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        cid, name = _text(entry.get("id")), _text(entry.get("name"))
        if not CONVERSATION_RE.fullmatch(cid) or not 0 < len(name) <= _NAME_MAX or "/" in name:
            continue
        if cid in ids or name in folders:
            continue
        ids.add(cid)
        folders.add(name)
        out.append(ArchiveChannel(channel_id=cid, name=name, folder=name))
    return out


def parse_users(raw: bytes) -> dict[str, ArchiveUser]:
    """`users.json`'s members by id, each id a member id (`MEMBER_RE`). Only the names, the
    workspace and the bot flag are read: the profile, and the email in it, never leave
    this function."""
    entries = _json_list(raw)
    if entries is None:
        raise ArchiveFormatError("users_not_a_list")
    out: dict[str, ArchiveUser] = {}
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        uid = _text(entry.get("id"))
        if not MEMBER_RE.fullmatch(uid) or uid in out:
            continue
        profile = entry.get("profile")
        profile = profile if isinstance(profile, dict) else {}
        name = _text(entry.get("name"))
        display = _named(
            profile.get("display_name_normalized"),
            profile.get("display_name"),
            entry.get("real_name"),
            name,
        )
        out[uid] = ArchiveUser(
            user_id=uid,
            name=name,
            display_name=display,
            team_id=_text(entry.get("team_id")) or _text(profile.get("team")),
            # users.json lists Slackbot as a person.
            is_bot=entry.get("is_bot") is True or uid == SLACKBOT,
        )
    return out


def archive_team(users: Mapping[str, ArchiveUser]) -> str:
    """The workspace the export belongs to: the one team most of its people name. '' on a
    tie or when none names one, which matches no source."""
    teams = Counter(u.team_id for u in users.values() if u.team_id and not u.is_bot)
    top = teams.most_common(2)
    if not top or (len(top) == 2 and top[0][1] == top[1][1]):
        return ""
    return top[0][0]


def layout(plan: MemberPlan, channels: Sequence[ArchiveChannel]) -> ArchiveLayout:
    """Each channel's day files. A folder no channel names (a direct, multi-person or
    private conversation's) counts in `conversations_skipped`."""
    named = {c.folder for c in channels}
    return ArchiveLayout(
        channels=tuple(sorted(channels, key=lambda c: c.channel_id)),
        days={c.channel_id: plan.days.get(c.folder, ()) for c in channels},
        conversations_skipped=sum(len(d) for f, d in plan.days.items() if f not in named),
    )


def parse_day(raw: bytes) -> list[dict[str, Any]]:
    """A day file's messages with only `KEEP_KEYS`, each nested object reduced to the keys
    the renderer and the sync's checks read. An entry that is no object or has no valid
    `ts` is left out. The text is kept as written: the renderer escapes it as it does a
    live message's."""
    entries = _json_list(raw)
    if entries is None:
        raise ArchiveFormatError("day_not_a_list")
    out: list[dict[str, Any]] = []
    for entry in entries:
        if not isinstance(entry, dict) or parse_ts(_text(entry.get("ts"))) is None:
            continue
        kept = {k: v for k, v in entry.items() if k in KEEP_KEYS}
        _reduce_list(kept, "files", _FILE_KEYS)
        _reduce_list(kept, "reactions", _REACTION_KEYS)
        _reduce_object(kept, "bot_profile", _BOT_KEYS)
        _reduce_object(kept, "edited", _EDITED_KEYS)
        _reduce_object(kept, "metadata", _METADATA_KEYS)
        out.append(kept)
    return out


def _only(value: Mapping[str, Any], keys: tuple[str, ...]) -> dict[str, Any]:
    return {k: value[k] for k in keys if k in value}


def _reduce_object(message: dict[str, Any], key: str, keys: tuple[str, ...]) -> None:
    if key not in message:
        return
    value = message[key]
    if isinstance(value, dict):
        message[key] = _only(value, keys)
    else:
        del message[key]


def _reduce_list(message: dict[str, Any], key: str, keys: tuple[str, ...]) -> None:
    if key not in message:
        return
    value = message[key]
    if isinstance(value, list):
        message[key] = [_only(v, keys) for v in value if isinstance(v, dict)]
    else:
        del message[key]


def thread_index(days: Iterable[tuple[date, Sequence[Mapping[str, Any]]]]) -> ThreadIndex:
    """For each thread the day files show, the day of its root and the days of its replies.
    The root's day stays apart from the reply days, so a thread whose root the export lacks
    reads `root_day` None."""
    roots: dict[str, date] = {}
    replies: dict[str, set[date]] = {}
    for day, messages in days:
        for m in messages:
            thread_ts = _text(m.get("thread_ts"))
            if not thread_ts:
                continue
            held = replies.setdefault(thread_ts, set())
            if thread_ts == m.get("ts"):
                roots[thread_ts] = min(day, roots.get(thread_ts, day))
            else:
                held.add(day)
    return {
        ts: ThreadSpan(root_day=roots.get(ts), reply_days=tuple(sorted(held)))
        for ts, held in replies.items()
    }


def plan_message(
    m: Mapping[str, Any], *, floor: datetime, since: datetime | None, until: datetime | None
) -> SkipReason | None:
    """Why an unthreaded message or a thread's root is not imported, or None.

    The floor's whole UTC day belongs to live sync, which holds that day's channel-day from
    the floor on, so an unthreaded message on it or later is `live_window`. A root before
    the floor imports whole with its replies; one at or after it is `live_window`. Then the
    request's window, half-open: before `since` or at or after `until` is `outside_request`.
    A reply is planned with its root, never alone, so passing one raises."""
    ts = _text(m.get("ts"))
    at = parse_ts(ts)
    if at is None:
        raise ValueError("a message with no valid ts")
    thread_ts = _text(m.get("thread_ts"))
    if thread_ts and thread_ts != ts:
        raise ValueError("a reply is planned with its thread's root")
    live = at >= floor if thread_ts else day_in_window(utc_day(at), floor)
    if live:
        return "live_window"
    if (since is not None and at < since) or (until is not None and at >= until):
        return "outside_request"
    return None


def day_in_window(d: date, floor: datetime) -> bool:
    """Whether a day is live sync's: the floor's UTC day and every later one."""
    return d >= utc_day(floor)


# ---- the import leg ---------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ArchiveItem:
    """One document an import plans: a thread at its root's address, or a day's messages
    outside any thread at the channel-day's address. `messages` are the readable ones,
    oldest first, each once."""

    uri: str
    kind: Literal["thread", "day"]
    day: date  # the root's day file, or the channel-day's UTC day
    thread_ts: str  # '' for a channel-day
    messages: tuple[Mapping[str, Any], ...]


@dataclass(slots=True)
class Judged:
    """What live sync's rules make of an item: `reason` keeps it out whole; otherwise the
    `kept` messages are written. `dropped` counts, per reason, the messages a rule left
    out of it either way. `kept_out` counts the messages the namespace's keep-out entries
    remove inside the write, which stores each as the placeholder: they stay in `kept`, so
    the address is written and held, and are never counted written. The secret screen
    runs after the entries, so an item it refuses keeps its `kept_out`. `cutoff` is the
    retention cut-off a written thread's `kept` and `dropped` were taken by, which its
    write renders from; None for a channel-day, for a thread kept out whole and for one no
    cut-off applies to."""

    reason: SkipReason | None
    kept: tuple[Mapping[str, Any], ...] = ()
    dropped: dict[SkipReason, int] = field(default_factory=dict)
    kept_out: int = 0
    cutoff: datetime | None = None

    @property
    def written(self) -> int:
        """The messages of `kept` the write stores as they are: none for an item kept out
        whole, whose `kept_out` alone counts."""
        return 0 if self.reason else len(self.kept) - self.kept_out


class ArchivePaused(Exception):
    """An import leg waits, unadvanced, for `reason` (its job's `paused_reason`) to pass."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


# The limit that takes no more of an import's documents: the source's document bound, or
# the org's documents limit (its own, else `org_default_max_documents`).
Full = Literal["source_full", "org_full"]
# What an import's write of one planned document did: written (or found written by the
# same job), else why nothing was written.
WriteOutcome = Literal[
    "written", "exists_live", "already_imported", "secret_refused", "write_refused", "org_full"
]


def _root(m: Mapping[str, Any]) -> bool:
    return bool(m.get("thread_ts")) and m.get("thread_ts") == m.get("ts")


def _reply_of(m: Mapping[str, Any]) -> str:
    """The thread ts of a reply; '' for a root or a message outside any thread."""
    thread_ts = _text(m.get("thread_ts"))
    return thread_ts if thread_ts and thread_ts != m.get("ts") else ""


def _oldest_first(messages: Iterable[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    return sorted(messages, key=lambda m: ts_key(_text(m.get("ts"))))


def roots_of(day: Sequence[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    """The thread roots a day file holds."""
    return [m for m in day if _root(m)]


def replies_by_thread(day: Sequence[Mapping[str, Any]]) -> dict[str, list[Mapping[str, Any]]]:
    """The replies a day file holds, by the thread ts each answers, in file order."""
    found: dict[str, list[Mapping[str, Any]]] = {}
    for m in day:
        if thread_ts := _reply_of(m):
            found.setdefault(thread_ts, []).append(m)
    return found


def thread_messages(
    root: Mapping[str, Any], replies: Iterable[Mapping[str, Any]]
) -> tuple[Mapping[str, Any], ...]:
    """A thread's readable messages, oldest first, each ts once: the root and the replies
    whose thread ts is the root's."""
    ts = _text(root.get("ts"))
    found = {_text(m.get("ts")): m for m in replies if _reply_of(m) == ts}
    found[ts] = root
    return tuple(_oldest_first(m for m in found.values() if readable(m)))


def flat_messages(day: Sequence[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    """A day's readable messages outside any thread, oldest first: what the live
    channel-day of that day holds."""
    return _oldest_first(m for m in day if not m.get("thread_ts") and readable(m))


def flat_by_day(day: Sequence[Mapping[str, Any]]) -> dict[date, list[Mapping[str, Any]]]:
    """A day file's readable messages outside any thread by their UTC day, oldest first:
    one UTC day, unless the export cuts its files at another midnight."""
    found: dict[date, list[Mapping[str, Any]]] = {}
    for m in flat_messages(day):
        if (at := parse_ts(_text(m.get("ts")))) is not None:
            found.setdefault(utc_day(at), []).append(m)
    return found


def channel_days(
    days: Iterable[date], spread: DaySpread
) -> dict[date, list[tuple[date, tuple[date, ...]]]]:
    """For each day file of a channel, the UTC channel-days it plans, each with the day
    files holding its messages outside a thread. A channel-day is planned once, at the
    first file holding it, so an export cut at another midnight than UTC's still gives one
    per UTC day, at the address live sync writes; with files cut at UTC midnight each file
    plans its own day alone."""
    holders: dict[date, set[date]] = {d: {d} for d in days}
    for file_day, others in spread.items():
        for d in others:
            holders.setdefault(d, set()).add(file_day)
    planned: dict[date, list[tuple[date, tuple[date, ...]]]] = {}
    for d in sorted(holders):
        files = tuple(sorted(holders[d]))
        planned.setdefault(files[0], []).append((d, files))
    return planned


def channel_day(parts: Iterable[Sequence[Mapping[str, Any]]]) -> list[Mapping[str, Any]]:
    """One UTC day's messages outside a thread, from each day file holding some, oldest
    first."""
    return _oldest_first(m for part in parts for m in part)


def add_day(index: dict[str, ThreadSpan], day: date, messages: Sequence[Mapping[str, Any]]) -> None:
    """Adds one day file's threads to `index`, in place: a root's earliest day, and every
    day a reply was seen on."""
    for ts, span in thread_index([(day, messages)]).items():
        held = index.get(ts)
        if held is None:
            index[ts] = span
            continue
        roots = [d for d in (held.root_day, span.root_day) if d is not None]
        index[ts] = ThreadSpan(
            root_day=min(roots) if roots else None,
            reply_days=tuple(sorted({*held.reply_days, *span.reply_days})),
        )


def cross_day(index: ThreadIndex) -> dict[str, ThreadSpan]:
    """The threads whose root the export holds and that have a reply on another day: the
    only ones a day file's own messages do not complete."""
    return {
        ts: s
        for ts, s in index.items()
        if s.root_day is not None and any(d != s.root_day for d in s.reply_days)
    }


def orphans_of(day: Sequence[Mapping[str, Any]], index: ThreadIndex) -> list[Mapping[str, Any]]:
    """A day's readable replies whose root is neither a message of the day nor recorded
    with its day in `index`: no item of the import holds them. A root in a day file past
    the reader's bounds is never recorded, so its replies on other days are orphans too."""
    roots = {m.get("ts") for m in roots_of(day)}
    out = []
    for m in day:
        thread_ts = _reply_of(m)
        if not thread_ts or thread_ts in roots or not readable(m):
            continue
        span = index.get(thread_ts)
        if span is None or span.root_day is None:
            out.append(m)
    return out


def index_to_json(index: ThreadIndex) -> dict[str, list[Any]]:
    """`index` as an import's index row holds it: thread ts -> [the root's day or '',
    the reply days], days in ISO form."""
    return {
        ts: [s.root_day.isoformat() if s.root_day else "", [d.isoformat() for d in s.reply_days]]
        for ts, s in index.items()
    }


def spread_to_json(spread: DaySpread) -> dict[str, list[str]]:
    """`spread` as an import's index row holds it, days in ISO form."""
    return {d.isoformat(): [o.isoformat() for o in others] for d, others in spread.items()}


def spread_from_json(raw: Any) -> dict[date, tuple[date, ...]]:
    """An index row's spread as `spread_to_json` wrote it; an entry of another shape is
    left out, which leaves its messages uncounted, never in a wrong channel-day."""
    out: dict[date, tuple[date, ...]] = {}
    for key, entry in (raw if isinstance(raw, dict) else {}).items():
        file_day = _day(key) if isinstance(key, str) else None
        if file_day is None or not isinstance(entry, list):
            continue
        others = [_day(d) for d in entry if isinstance(d, str)]
        out[file_day] = tuple(sorted(d for d in others if d is not None))
    return out


def index_from_json(raw: Any) -> dict[str, ThreadSpan]:
    """An index row's index as `index_to_json` wrote it; an entry of another shape is
    left out, which costs its thread's replies on other days, never a wrong one."""
    out: dict[str, ThreadSpan] = {}
    for ts, entry in (raw if isinstance(raw, dict) else {}).items():
        if not isinstance(entry, list) or len(entry) != 2 or not isinstance(entry[1], list):
            continue
        root = _day(entry[0]) if isinstance(entry[0], str) and entry[0] else None
        days = [_day(d) for d in entry[1] if isinstance(d, str)]
        out[str(ts)] = ThreadSpan(root, tuple(sorted(d for d in days if d is not None)))
    return out


def days_done(lay: ArchiveLayout, cp: Mapping[str, Any]) -> int:
    """The day files a walk at checkpoint `cp` is past: every day file of the channels
    before its channel, then that channel's members up to its member in phase `index`,
    or all of them in phase `items`. 0 for a walk that names no channel of the layout."""
    ids = [c.channel_id for c in lay.channels]
    channel = cp.get("channel")
    if channel not in ids:
        return 0
    i = ids.index(channel)
    done = sum(len(lay.days[c]) for c in ids[:i])
    days = lay.days[ids[i]]
    if cp.get("phase") == "items":
        return done + len(days)
    return done + index_after(days, cp.get("member"))


def index_after(days: Sequence[tuple[date, str]], member: Any) -> int:
    """The position just past `member` among a channel's day files (day, member name):
    where a walk that reached it goes on. 0 when it is none of them."""
    names = [name for _, name in days]
    return names.index(member) + 1 if member in names else 0


def job_prefix(team_id: str) -> str:
    """The start of every address an import of `team_id`'s export writes, `/`-ended as
    `slack.channel_prefix` is, so a workspace id that starts another's is never matched. A
    job that failed before it read its workspace has '', whose prefix no address holds."""
    return f"{ADDRESS_PREFIX}{team_id}/"


def preview_digest(job: JobRow, counts: ArchiveCounts, as_of: datetime) -> str:
    """The hash a confirm of the preview sends back: the job's request (its parts in
    upload order, which defines the archive) and the counts the person saw, at `as_of`."""
    values = {
        "op": "archive_import",
        "job_id": job.job_id,
        "source_id": job.source_id,
        "parts": list(job.part_sha256),
        "channels": sorted(job.channels),
        "since": iso_utc_ms(job.since),
        "until": iso_utc_ms(job.until),
        "counts": json.loads(counts.to_json()),
    }
    return preview_sha256(values, as_of, [])
