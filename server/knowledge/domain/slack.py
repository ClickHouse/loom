"""A `slack` source's pure rules: its addresses, Slack's message times, channel links,
the read floor, each channel's status and sync-state entry, and the notice its admin
posts in each channel. No I/O.

A document's address names the workspace (`team_id`), the channel and the thread's
first message (`slack://<team>/<channel>/<ts>`) or the UTC day of a channel's
unthreaded messages (`slack://<team>/<channel>/day/<YYYY-MM-DD>`). A Slack message time
(`ts`, `"1733234567.000100"`) is parsed exactly, never through a float.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any
from urllib.parse import parse_qs, urlsplit

ADDRESS_PREFIX = "slack://"
CHANNEL_STATUSES = (
    "ok",
    "channel_private",
    "channel_external",
    "archived",
    "not_in_channel",
    "channel_not_found",
)
# Statuses a turn never looks up again: only Read again starts the channel over.
STOPPED = frozenset({"channel_private", "channel_external", "not_in_channel", "channel_not_found"})
# The fields of a channel's sync-state entry, all strings: the item's `read_from` the
# entry was made for (another one makes it stale), the name and status the last check
# read, and when a turn last saw the channel turn private or shared.
ENTRY_DEFAULTS = {"read_from": "", "name": "", "status": "ok", "stopped_at": ""}

_TS_RE = re.compile(r"(\d{9,11})\.(\d{6})")
_PERMALINK_TS_RE = re.compile(r"p(\d{10})(\d{6})")
_TEAM_ID_RE = re.compile(r"T[A-Z0-9]{6,20}")
# The workspace (or Enterprise org) an app.slack.com link names.
_LINK_TEAM_RE = re.compile(r"[TE][A-Z0-9]{1,20}")
_CONVERSATION_RE = re.compile(r"[CDG][A-Z0-9]{6,20}")
_DAY_RE = re.compile(r"\d{4}-\d{2}-\d{2}")
_NOT_A_CHANNEL = "not a channel link; link the channel (…/archives/C…)"


@dataclass(frozen=True)
class SlackAddress:
    team_id: str
    channel_id: str
    # A thread's first message; '' for a channel-day.
    thread_ts: str = ""
    # A channel-day's UTC day; None for a thread.
    day: date | None = None


@dataclass(frozen=True)
class SlackLink:
    host: str
    channel_id: str
    # The workspace an app.slack.com link names; '' for a workspace host's link.
    team_id: str = ""
    # The linked message, and its thread's first message for a reply's link.
    ts: str = ""
    thread_ts: str = ""


def thread_address(team_id: str, channel_id: str, thread_ts: str) -> str:
    return f"{ADDRESS_PREFIX}{team_id}/{channel_id}/{thread_ts}"


def day_address(team_id: str, channel_id: str, day: date) -> str:
    return f"{ADDRESS_PREFIX}{team_id}/{channel_id}/day/{day.isoformat()}"


def parse_address(uri: str) -> SlackAddress | None:
    """The parts of a Slack document's address, or None for any other address."""
    if not uri.startswith(ADDRESS_PREFIX):
        return None
    parts = uri.removeprefix(ADDRESS_PREFIX).split("/")
    if len(parts) < 3 or not _TEAM_ID_RE.fullmatch(parts[0]):
        return None
    team, channel = parts[0], parts[1]
    if len(parts) == 3 and _TS_RE.fullmatch(parts[2]):
        return SlackAddress(team, channel, thread_ts=parts[2])
    if len(parts) == 4 and parts[2] == "day" and _DAY_RE.fullmatch(parts[3]):
        try:
            return SlackAddress(team, channel, day=date.fromisoformat(parts[3]))
        except ValueError:
            return None
    return None


def parse_ts(ts: str) -> datetime | None:
    """A Slack message time as a UTC datetime, to the microsecond; None when it is not one."""
    m = _TS_RE.fullmatch(ts)
    if m is None:
        return None
    seconds, micros = int(m.group(1)), int(m.group(2))
    return datetime.fromtimestamp(seconds, UTC) + timedelta(microseconds=micros)


def ts_of(at: datetime) -> str:
    """`at` as a Slack message time."""
    delta = at - datetime(1970, 1, 1, tzinfo=UTC)
    seconds = delta.days * 86400 + delta.seconds
    return f"{seconds}.{delta.microseconds:06d}"


def read_floor(read_from: str, backfill_days: int) -> datetime | None:
    """The earliest first-message time of a thread a channel reads: `backfill_days`
    before its `read_from`. None for a `read_from` that is no ISO time with an offset."""
    try:
        start = datetime.fromisoformat(read_from)
    except ValueError:
        return None
    if start.tzinfo is None:
        return None
    return start.astimezone(UTC) - timedelta(days=backfill_days)


def channel_status(*, private: bool, external: bool, archived: bool, member: bool) -> str:
    """A channel's status from what Slack answered, the first that holds."""
    if private:
        return "channel_private"
    if external:
        return "channel_external"
    if archived:
        return "archived"
    if not member:
        return "not_in_channel"
    return "ok"


def channel_entry(stored: Mapping[str, Any] | None = None, **fields: str) -> dict[str, Any]:
    """A channel's sync-state entry: `fields`, else the stored string values, else the
    defaults. A key this build does not know (a later build's) is kept as stored."""
    kept = dict(stored or {})
    base = {k: (v if isinstance(v := kept.get(k), str) else d) for k, d in ENTRY_DEFAULTS.items()}
    return {**kept, **base, **fields}


def parse_link(url: str) -> SlackLink | str:
    """The channel, and message, a Slack link names; a str saying why it names no public
    channel. A workspace's `https://<ws>.slack.com/archives/<C…>[/p<16 digits>]` (with a
    reply's `?thread_ts=&cid=`) and `https://app.slack.com/client/<T…>/<C…>`."""
    try:
        parts = urlsplit(url if "://" in url else f"https://{url}")
    except ValueError:
        return "not a link"
    host = (parts.hostname or "").lower()
    if parts.scheme not in ("https", "http"):
        return "not a web link"
    segments = [s for s in parts.path.split("/") if s]
    if host == "app.slack.com":
        if (
            len(segments) != 3
            or segments[0] != "client"
            or not _LINK_TEAM_RE.fullmatch(segments[1])
        ):
            return _NOT_A_CHANNEL
        return _conversation(host, segments[2], team_id=segments[1])
    if not host.endswith(".slack.com"):
        return f"{host or 'no host'}: not a Slack workspace"
    if len(segments) < 2 or segments[0] != "archives":
        return _NOT_A_CHANNEL
    found = _conversation(host, segments[1])
    if isinstance(found, str) or len(segments) == 2:
        return found
    m = _PERMALINK_TS_RE.fullmatch(segments[2])
    if len(segments) > 3 or m is None:
        return _NOT_A_CHANNEL
    ts = f"{m.group(1)}.{m.group(2)}"
    thread = parse_qs(parts.query).get("thread_ts", [""])[0]
    return SlackLink(
        host, found.channel_id, ts=ts, thread_ts=thread if _TS_RE.fullmatch(thread) else ""
    )


def _conversation(host: str, value: str, *, team_id: str = "") -> SlackLink | str:
    conversation = value.upper()
    if not _CONVERSATION_RE.fullmatch(conversation):
        return _NOT_A_CHANNEL
    if conversation.startswith("D"):
        return "a direct message is never read"
    if conversation.startswith("G"):
        return "a private channel is never read"
    return SlackLink(host, conversation, team_id=team_id)


def notice_text(
    *,
    backfill_days: int,
    namespace_title: str,
    retention_days: int = 0,
    optout_reaction: str = "",
    mining: bool = True,
) -> str:
    """The notice the person adding a channel posts in it before saying its members were
    told: what Loom reads and from when, who can search it, whether a language model
    reads it, how long it is kept, and how to have a thread excluded."""
    who = (
        f"so that people and agents with access to {namespace_title} in Loom can search "
        "and cite them."
    )
    if backfill_days == 0:
        sentences = [
            f"Loom now reads the public messages of this channel posted from now on, {who}"
        ]
    else:
        window = "the day" if backfill_days == 1 else f"the {backfill_days} days"
        sentences = [
            "Loom now reads the public messages of this channel, including threads started "
            f"in {window} before today, {who}"
        ]
    if mining:
        sentences.append("A language model reads them to find decisions.")
    if retention_days > 0:
        sentences.append(
            f"Loom keeps a thread for {retention_days} days after its last message, and "
            "removes any message deleted here."
        )
    else:
        sentences.append(
            "Loom keeps the messages while they are in Slack, and removes any message deleted here."
        )
    if optout_reaction:
        sentences.append(
            f"To exclude a thread from Loom, add the :{optout_reaction}: reaction to its "
            "first message."
        )
    sentences.append(
        "To have a thread excluded or your words removed, reply to the person who posted this."
    )
    return " ".join(sentences)


__all__ = [
    "ADDRESS_PREFIX",
    "CHANNEL_STATUSES",
    "ENTRY_DEFAULTS",
    "STOPPED",
    "SlackAddress",
    "SlackLink",
    "channel_entry",
    "channel_status",
    "day_address",
    "notice_text",
    "parse_address",
    "parse_link",
    "parse_ts",
    "read_floor",
    "thread_address",
    "ts_of",
]
