"""A `recording` source read by scope: whose meetings it reads, the windows a walk lists
them in, its position in sync state, and the participant notice the scope needs. Pure:
no I/O.

An `ids` source lists the meetings it names, as every build before the scope did, and
stores exactly `{provider, ids}`. A `users` source reads every completed transcript of
the store users it names, and an `account` source those of every active user of the
store account but the excluded ones, over its last `backfill_days`: a full listing walks
windows of at most WINDOW_DAYS days, newest first, each for every user in `user_key`
order before the next window (window-major), so the newest month of every user lands
first. The windows hang from the phase's start, so a resumed phase walks the same ones.
Once a full listing completes, incremental listings reach back SETTLE_S before the last
complete one.

The position (`WindowCursor`) names a user by `user_key`, a digest of the source id and
the user, never the user, and never holds a page token. A scope other than `ids` reads
meetings of people who did not choose the source, so writing one needs a person's
statement that the notice (`notice_text`) was given to them (`participants_notified`,
never stored). Any scope names who reads its copies (`audience`), and an account scope
must: every reader of the namespace, or each meeting's attendees, its copies then kept in
the namespace's mirror under lists that also name the source's groups. Every config key a
build before its marker migration does not read waits for the whole fleet (`gate_of`).

Three options apply to every scope: `transcripts` (`all` reads the store's meeting
transcript of an instance with no cloud transcript, `cloud` reads cloud transcripts
alone), `summaries` (the store's summary of each meeting is copied beside its
transcript) and `transcribe` (a meeting that still has no transcript once it settled is
transcribed from its audio). A build before RECORDING_CONTENT_MIGRATION reads neither of
the first two, and one before SOURCE_MEDIA_MIGRATION does not read `transcribe`.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any, Literal, cast, get_args

from server.core.errors import BadConfigError
from server.knowledge.domain.media import SOURCE_MEDIA_MIGRATION
from server.knowledge.domain.refusal_text import shown, unknown_keys

WINDOW_DAYS = 30  # not a setting: the store lists at most one month a request
# How long after a meeting the store may still finish its transcript: an incremental
# listing reaches this far back, and a meeting with no transcript after it is given up.
SETTLE_S = 172_800  # not a setting: the stores' processing delay, the same on every deployment
MAX_USERS = 500  # not a setting: the wire bound of config.users
MAX_EXCLUDED = 500  # not a setting: the wire bound of config.exclude_users
MAX_GROUPS = 20  # not a setting: the wire bound of config.audience_groups
MAX_BACKFILL_DAYS = 3_650  # not a setting: the wire bound of config.backfill_days
DEFAULT_BACKFILL_DAYS = 30  # not a setting: the wire default of config.backfill_days
MAX_WINDOW_PAGES = 34  # not a setting: about 10,000 meetings of one user in one window
PAGE_RESTARTS = 3  # not a setting: expired-token restarts of one window in one turn
# The most listing a crash repeats; it bounds the state rows a turn inserts.
CHECKPOINT_EVERY_S = 30.0  # not a setting: a bound on one turn's writes
# The users an incremental listing lists before it reads their stored copies and writes
# their meetings: a pass bound reached while it lists costs at most one batch's listing.
INCREMENTAL_BATCH = 50  # not a setting: sized to the store's listing pace, on every deployment
# The marker migration whose build first reads a recording source by scope: every key
# below is accepted only once every live process runs it (`machines.fleet_at`), since an
# older build would read such a source as an id list.
RECORDING_SCOPE_MIGRATION = 334
# The marker migration whose build first reads the `transcripts` and `summaries` options.
RECORDING_CONTENT_MIGRATION = 397
# The marker migration whose build first reads an account scope and a source's audience:
# an older build refuses such a config, and would never write a participants audience's
# copies into the mirror.
RECORDING_AUDIENCE_MIGRATION = 402
# Each config key's marker migration, which an add or update that sends the key with a
# value other than its default waits for; `scope: account` waits for
# RECORDING_AUDIENCE_MIGRATION.
GATES: Mapping[str, int] = {
    "scope": RECORDING_SCOPE_MIGRATION,
    "users": RECORDING_SCOPE_MIGRATION,
    "exclude_users": RECORDING_SCOPE_MIGRATION,
    "backfill_days": RECORDING_SCOPE_MIGRATION,
    "participants_notified": RECORDING_SCOPE_MIGRATION,
    "transcripts": RECORDING_CONTENT_MIGRATION,
    "summaries": RECORDING_CONTENT_MIGRATION,
    "audience": RECORDING_AUDIENCE_MIGRATION,
    "audience_groups": RECORDING_AUDIENCE_MIGRATION,
    "transcribe": SOURCE_MEDIA_MIGRATION,
}
# The config keys this build reads.
KEYS = frozenset({"provider", "ids", *GATES})
# The config keys that name people: an audit row keeps each as a count and a digest, list
# and inspect answer them only to an administrator of the source's namespace, and an update
# narrowed to an audience answers them only as the call sent them. A group is any
# well-formed email, so a person's address may stand where a group's should.
PEOPLE_KEYS = frozenset({"users", "exclude_users", "audience_groups"})
# The sync-state keys a walk by scope keeps (`recording_discovery`), which a source that
# lists meeting ids holds none of.
WALK_KEYS = (
    "window_cursor",
    "days_listed",
    "days_total",
    "users_walked",
    "users_total",
    "window_advanced_at",
    "page_token_expired",
    "users_gone",
    "users_not_found",
    "config_sha256",
    "full_walked_from",
)
# What a walk records of its progress: days, users counted and a time, never a user or a
# meeting, so a namespace's readers are shown them for a source whose copies they may not
# read, beside the cursor's phase and window end (`window_shown`).
PROGRESS_KEYS = (
    "window_advanced_at",
    "days_listed",
    "days_total",
    "users_walked",
    "users_total",
    "users_not_found",
)
# The cursor's phase and the newest day of its window, as a reader sees them
# (`window_shown`).
WINDOW_KEYS = ("window_phase", "window_end")
# What a mirrored source's namespace row keeps of its walk, the cursor staying under the
# mirror.
SHOWN_KEYS = (*PROGRESS_KEYS, *WINDOW_KEYS)
# A meeting id per provider, as an `ids` scope names one.
ID_RE: Mapping[str, re.Pattern[str]] = {"zoom": re.compile(r"[0-9]{9,12}")}
MAX_IDS = 20  # not a setting: the add op's wire contract (1 to 20 ids)
# A store user id; anything else with one `@` is an email.
_USER_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")
_EMAIL_MAX = 254  # not a setting: the longest address the mail standards allow

Scope = Literal["ids", "users", "account"]
SCOPES: tuple[Scope, ...] = get_args(Scope)
# Which transcripts a source reads: `all` adds the meeting transcript of an instance with
# no cloud transcript, `cloud` reads cloud transcripts alone.
Transcripts = Literal["all", "cloud"]
TRANSCRIPTS: tuple[Transcripts, ...] = get_args(Transcripts)
# Who reads a source's copies: every reader of the namespace, or each meeting's attendees,
# through the copy's access list in the namespace's mirror, which also names the source's
# groups.
Audience = Literal["namespace", "participants"]
AUDIENCES: tuple[Audience, ...] = get_args(Audience)
Phase = Literal["full", "incremental"]
WindowPhase = Literal["backfill", "full", "incremental"]


@dataclass(frozen=True, slots=True)
class RecordingScope:
    """A recording source's config, parsed."""

    provider: str
    scope: Scope = "ids"
    ids: tuple[str, ...] = ()
    # Store user ids or lower-cased emails, each once, in the order sent.
    users: tuple[str, ...] = ()
    exclude_users: frozenset[str] = frozenset()
    backfill_days: int = DEFAULT_BACKFILL_DAYS
    transcripts: Transcripts = "all"
    summaries: bool = False
    audience: Audience = "namespace"
    # Lower-cased group emails, sorted, each once, on every copy's list: a group admits
    # its members only once Loom holds their membership, which the meeting store does not
    # report.
    audience_groups: tuple[str, ...] = ()
    # A settled meeting with no transcript is transcribed from its audio or video.
    transcribe: bool = False


# A participants audience's copies live where only each meeting's attendees read them: the
# controls that need copies in the namespace do not apply. The add form shows this
# sentence word for word, and a refused control answers it.
ATTENDEES_ONLY_TEXT = (
    "Only attendees: this source keeps each copy where only that meeting's attendees read it, "
    "so retention, following the meeting store's deletions and recording links do not apply "
    "to it (exclusion rules and legal holds do), and its audience cannot change once it is added."
)
# An account with more active users than a source may read: the add, the check and every
# turn answer it before anything is listed.
TOO_MANY_USERS_TEXT = (
    "The account has more than {bound} active users, the most "
    "knowledge_recording_account_max_users lets a source read; nothing was listed, written "
    "or retired. Ask a platform admin to raise knowledge_recording_account_max_users, or "
    "name the users with scope users."
)
# A credential that cannot list the account's users, which an account scope reads first:
# the add, the check and every turn name the scope it lacks.
USERS_SCOPE_TEXT = (
    "config.scope: an account scope needs the {scope} scope, which lists the account's "
    "active users; add it to the meeting store app"
)
AUDIENCE_CHANGE_TEXT = (
    "config.audience cannot change on a recording source: remove the source and add it again "
    "with the other audience. The new source writes again only the meetings within its "
    "backfill_days that the meeting store still holds, and the removed source's copies retire "
    "with it. Decisions a person confirmed, pinned or edited from those copies stay where they "
    "are, so after a narrowing the namespace still reads them until a writer deletes them."
)


@dataclass(frozen=True, slots=True)
class WindowCursor:
    """Where a walk stands (sync state `window_cursor`): never a page token or a user."""

    phase: Phase
    # When the phase started: a full phase's windows hang from it.
    started_at: datetime
    # The window being walked, an index into the phase's windows, 0 the newest.
    window: int
    # The last user whose listing of that window completed; '' for none yet.
    user_key: str
    # The end of the last complete listing; None until the first full listing completes,
    # and again after a config change.
    listed_to: datetime | None

    def encoded(self) -> dict[str, Any]:
        return {
            "phase": self.phase,
            "started_at": self.started_at.isoformat(),
            "window": self.window,
            "user_key": self.user_key,
            "listed_to": self.listed_to.isoformat() if self.listed_to else "",
        }


def decoded(raw: object) -> WindowCursor | None:
    """The cursor a sync state holds; None when absent or unreadable."""
    if not isinstance(raw, Mapping):
        return None
    phase, window, key = raw.get("phase"), raw.get("window"), raw.get("user_key")
    started = _time(raw.get("started_at"))
    listed = raw.get("listed_to")
    listed_to = _time(listed) if listed else None
    if (
        phase not in get_args(Phase)
        or started is None
        or not isinstance(window, int)
        or isinstance(window, bool)
        or window < 0
        or not isinstance(key, str)
        or (listed and listed_to is None)
    ):
        return None
    return WindowCursor(cast("Phase", phase), started, window, key, listed_to)


def _time(raw: object) -> datetime | None:
    if not isinstance(raw, str):
        return None
    try:
        at = datetime.fromisoformat(raw)
    except ValueError:
        return None
    return at if at.tzinfo is not None else None


def parse(config: Mapping[str, Any]) -> tuple[RecordingScope, bool]:
    """The scope a recording config asks for, and whether it states that the notice was
    given (`participants_notified`). BadConfigError naming the field, in this order: an
    unknown key, the provider, the scope, the ids, the users, the excluded users, the
    backfill window, the statement, the transcripts, the summaries, the audience and its
    groups, the transcription. An account scope without an audience is refused with reason
    `audience_required`."""
    if unknown := sorted(set(config) - KEYS):
        raise BadConfigError(f"unknown config {unknown_keys(unknown)}")
    provider = config.get("provider")
    if not isinstance(provider, str) or provider not in ID_RE:
        raise BadConfigError("config.provider: one of " + ", ".join(ID_RE))
    scope = config.get("scope", "ids")
    if scope not in SCOPES:
        raise BadConfigError("config.scope: one of " + ", ".join(SCOPES))
    if scope != "ids" and "ids" in config:
        raise BadConfigError("config.ids: only an ids scope takes it")
    if scope != "users" and "users" in config:
        raise BadConfigError("config.users: only a users scope takes it")
    ids = _ids(provider, config.get("ids")) if scope == "ids" else ()
    users = _users(config.get("users")) if scope == "users" else ()
    excluded = config.get("exclude_users", [])
    if scope == "ids" and "exclude_users" in config:
        raise BadConfigError("config.exclude_users: only a users or account scope takes it")
    exclude = frozenset(_people(excluded, "config.exclude_users", MAX_EXCLUDED, least=0))
    if users and exclude.issuperset(users):
        raise BadConfigError("config.exclude_users: it leaves out every user in config.users")
    days = config.get("backfill_days", DEFAULT_BACKFILL_DAYS)
    if scope == "ids" and "backfill_days" in config:
        raise BadConfigError("config.backfill_days: an ids scope lists its last 30 days")
    if not isinstance(days, int) or isinstance(days, bool) or not 1 <= days <= MAX_BACKFILL_DAYS:
        raise BadConfigError(
            f"config.backfill_days: a whole number of days, 1 to {MAX_BACKFILL_DAYS}"
        )
    notified = config.get("participants_notified", False)
    if not isinstance(notified, bool):
        raise BadConfigError("config.participants_notified: true or false")
    transcripts = config.get("transcripts", "all")
    if transcripts not in TRANSCRIPTS:
        raise BadConfigError("config.transcripts: one of " + ", ".join(TRANSCRIPTS))
    summaries = config.get("summaries", False)
    if not isinstance(summaries, bool):
        raise BadConfigError("config.summaries: true or false")
    audience, groups = _audience(config, cast("Scope", scope))
    transcribe = config.get("transcribe", False)
    if not isinstance(transcribe, bool):
        raise BadConfigError("config.transcribe: true or false")
    scoped = RecordingScope(
        provider,
        scope,
        ids,
        users,
        exclude,
        days,
        transcripts,
        summaries,
        audience,
        groups,
        transcribe,
    )
    return scoped, notified


def _audience(config: Mapping[str, Any], scope: Scope) -> tuple[Audience, tuple[str, ...]]:
    """Who reads the copies, and the groups each copy's list names beside its meeting's
    attendees."""
    if scope == "account" and "audience" not in config:
        raise BadConfigError(
            "config.audience: an account scope names who reads its copies: namespace or "
            "participants",
            reason="audience_required",
        )
    audience = config.get("audience", "namespace")
    if audience not in AUDIENCES:
        raise BadConfigError("config.audience: one of " + ", ".join(AUDIENCES))
    if "audience_groups" not in config:
        return audience, ()
    if audience != "participants":
        raise BadConfigError("config.audience_groups: only a participants audience takes it")
    raw = config["audience_groups"]
    if not isinstance(raw, list) or len(raw) > MAX_GROUPS:
        raise BadConfigError(f"config.audience_groups: a list of at most {MAX_GROUPS} group emails")
    groups: set[str] = set()
    for n, one in enumerate(raw):
        if not isinstance(one, str) or not _is_email(one):
            raise BadConfigError(f"config.audience_groups[{n}]: not a group email")
        groups.add(one.lower())
    return audience, tuple(sorted(groups))


def _ids(provider: str, raw: object) -> tuple[str, ...]:
    if not isinstance(raw, list) or not raw:
        raise BadConfigError(f"config.ids: a list of 1 to {MAX_IDS} ids")
    ids: list[str] = []
    for one in raw:
        # A meeting id may come as a JSON number; a bool is no id.
        value = str(one) if isinstance(one, int) and not isinstance(one, bool) else one
        if not isinstance(value, str) or not ID_RE[provider].fullmatch(value):
            raise BadConfigError(f"config.ids: {shown(one)} is not a meeting id (digits)")
        if value not in ids:
            ids.append(value)
    if len(ids) > MAX_IDS:
        raise BadConfigError(f"config.ids: at most {MAX_IDS} ids")
    return tuple(ids)


def _users(raw: object) -> tuple[str, ...]:
    return _people(raw, "config.users", MAX_USERS, least=1)


def _people(raw: object, where: str, most: int, *, least: int) -> tuple[str, ...]:
    """Store user ids or emails, each once in the order sent, an email lower-cased."""
    if not isinstance(raw, list) or not least <= len(raw) <= most:
        raise BadConfigError(f"{where}: a list of {least} to {most} store user ids or emails")
    people: dict[str, None] = {}
    for n, one in enumerate(raw):
        value = _person(one)
        if value is None:
            raise BadConfigError(f"{where}[{n}]: not a store user id or an email")
        people.setdefault(value, None)
    return tuple(people)


def _person(raw: object) -> str | None:
    if not isinstance(raw, str):
        return None
    if _USER_ID_RE.fullmatch(raw):
        return raw
    return raw.lower() if _is_email(raw) else None


def _is_email(raw: str) -> bool:
    local, at, domain = raw.partition("@")
    return bool(
        at
        and local
        and domain
        and "@" not in domain
        and len(raw) <= _EMAIL_MAX
        and not any(c.isspace() for c in raw)
    )


def stored(rs: RecordingScope) -> dict[str, Any]:
    """The config a row keeps: every key at its default left out, the people sorted, so the
    same people sent in another order change nothing, and the statement never kept. An ids
    scope with every option at its default is exactly `{provider, ids}`, which a build
    before the scope reads. An account scope keeps its audience, which it must name."""
    out: dict[str, Any] = {"provider": rs.provider}
    if rs.scope == "ids":
        out["ids"] = list(rs.ids)
    else:
        out["scope"] = rs.scope
        if rs.scope == "users":
            out["users"] = sorted(rs.users)
        if rs.exclude_users:
            out["exclude_users"] = sorted(rs.exclude_users)
        if rs.backfill_days != DEFAULT_BACKFILL_DAYS:
            out["backfill_days"] = rs.backfill_days
    if rs.transcripts != "all":
        out["transcripts"] = rs.transcripts
    if rs.summaries:
        out["summaries"] = True
    if rs.audience != "namespace" or rs.scope == "account":
        out["audience"] = rs.audience
    if rs.audience_groups:
        out["audience_groups"] = list(rs.audience_groups)
    if rs.transcribe:
        out["transcribe"] = True
    return out


def stored_or_none(config: Mapping[str, Any]) -> RecordingScope | None:
    """A stored config's scope; None for one this build does not read (a later build's)."""
    try:
        return parse(config)[0]
    except BadConfigError:
        return None


def is_id_list(config: Mapping[str, Any]) -> bool:
    """Whether a config is exactly the id list a build before the scope reads."""
    return set(config) == {"provider", "ids"}


def gate_of(config: Mapping[str, Any]) -> int:
    """The highest marker migration of the keys `config` sends with a value other than
    the default, an account scope's RECORDING_AUDIENCE_MIGRATION; 0 for an id list."""
    defaults = {
        "scope": "ids",
        "backfill_days": DEFAULT_BACKFILL_DAYS,
        "transcripts": "all",
        "audience": "namespace",
    }
    sent = [k for k, v in config.items() if k in GATES and v not in (defaults.get(k), [], False)]
    account = RECORDING_AUDIENCE_MIGRATION if config.get("scope") == "account" else 0
    return max((account, *(GATES[k] for k in sent)))


def widens(before: RecordingScope | None, after: RecordingScope) -> bool:
    """Whether `after` reads meetings of people, or more of them, or shows them to more
    readers, than the notice of `before` said: a scope wider than ids, named users to the
    whole account, a user added, an excluded user taken back, a longer window, summaries
    or transcription turned on, or a group added. Asked only when `after` is not an ids
    scope, and never across audiences, which a source cannot change
    (`AUDIENCE_CHANGE_TEXT`)."""
    if before is None or before.scope == "ids":
        return True
    if before.scope == "users" and after.scope == "account":
        return True
    if before.scope == "account" and after.scope == "users":
        # The account read every user but the excluded ones.
        added = bool((set(after.users) - after.exclude_users) & before.exclude_users)
    else:
        added = bool(set(after.users) - set(before.users)) or bool(
            before.exclude_users - after.exclude_users
        )
    return (
        added
        or after.backfill_days > before.backfill_days
        or (after.summaries and not before.summaries)
        or (after.transcribe and not before.transcribe)
        or bool(set(after.audience_groups) - set(before.audience_groups))
    )


def user_key(source_id: str, user: str) -> str:
    """A user's name in sync state: the first 16 hex digits of a digest of the source id
    and the user, so the state never holds the user."""
    return hashlib.sha256(f"{source_id}\n{user}".encode()).hexdigest()[:16]


def first_named(config: Mapping[str, Any], rs: RecordingScope) -> list[tuple[int, str]]:
    """The users `rs` reads, in the order `config` (the config it was parsed from) names
    them, each with the index in `config.users` it is first named at: excluded users left
    out."""
    first: dict[str, int] = {}
    for n, raw in enumerate(config.get("users") or ()):
        if (person := _person(raw)) is not None:
            first.setdefault(person, n)
    return [(n, user) for user, n in first.items() if user not in rs.exclude_users]


def walk_order(
    source_id: str, users: Iterable[str], excluded: frozenset[str]
) -> list[tuple[str, str]]:
    """The users a walk reads, each as (user_key, user), by key: excluded users left out,
    an exclusion matching a user named the same way (an id excludes no user named by
    email)."""
    keep = (u for u in users if u not in excluded)
    return sorted(((user_key(source_id, u), u) for u in keep), key=lambda p: p[0])


def plan_windows(started_at: datetime, backfill_days: int) -> list[tuple[date, date]]:
    """The inclusive (from, to) day pairs of a full listing, newest first: the newest ends
    on `started_at`'s UTC day, each spans at most WINDOW_DAYS days and ends the day before
    the one after it starts, and together they cover exactly `backfill_days` days, today
    included."""
    newest = started_at.astimezone(UTC).date()
    oldest = newest - timedelta(days=backfill_days - 1)
    windows: list[tuple[date, date]] = []
    end = newest
    while end >= oldest:
        start = max(end - timedelta(days=WINDOW_DAYS - 1), oldest)
        windows.append((start, end))
        end = start - timedelta(days=1)
    return windows


def window_days(window: tuple[date, date]) -> int:
    return (window[1] - window[0]).days + 1


def incremental_window(listed_to: datetime, now: datetime) -> tuple[date, date] | None:
    """The window an incremental listing reads: from SETTLE_S before the last complete
    listing to today; None when that spans more than WINDOW_DAYS days, so a source paused
    past a month lists in full instead."""
    start = (listed_to - timedelta(seconds=SETTLE_S)).astimezone(UTC).date()
    end = now.astimezone(UTC).date()
    window = (min(start, end), end)
    return window if window_days(window) <= WINDOW_DAYS else None


def settled(start: datetime, now: datetime) -> bool:
    """Whether a meeting that started at `start` is old enough that a transcript still
    missing is given up."""
    return (now - start).total_seconds() >= SETTLE_S


def window_shown(raw: object) -> dict[str, str]:
    """What a reader sees of a stored cursor: `window_phase` (`backfill` for a full phase
    before any full listing completed) and `window_end`, the newest day of the window
    being walked; {} for an absent or unreadable cursor. The cursor alone gives that day:
    every window of a full listing but its oldest spans WINDOW_DAYS days (`plan_windows`)."""
    cursor = decoded(raw)
    if cursor is None:
        return {}
    phase: WindowPhase = cursor.phase
    if cursor.phase == "full" and cursor.listed_to is None:
        phase = "backfill"
    if cursor.phase == "incremental":
        # An incremental listing ends on the day it started (`incremental_window`).
        end = cursor.started_at.astimezone(UTC).date()
        return {"window_phase": phase, "window_end": end.isoformat()}
    newest = cursor.started_at.astimezone(UTC).date()
    end_day = newest - timedelta(days=cursor.window * WINDOW_DAYS)
    return {"window_phase": phase, "window_end": end_day.isoformat()}


def audit_config(config: Mapping[str, Any]) -> dict[str, Any]:
    """`config` as an audit row keeps it: each of `PEOPLE_KEYS` as its count and a digest
    of the sorted list, so no person's id or email enters the row."""
    out = dict(config)
    for key in PEOPLE_KEYS:
        if isinstance(people := config.get(key), list):
            joined = "\n".join(sorted(str(p) for p in people))
            out[key] = {"count": len(people), "sha256": hashlib.sha256(joined.encode()).hexdigest()}
    return out


def without_people(config: Mapping[str, Any]) -> dict[str, Any]:
    """`config` without `PEOPLE_KEYS`, as an answer holds it for a caller who is not shown
    the people a source names."""
    return {k: v for k, v in config.items() if k not in PEOPLE_KEYS}


def config_sha256(rs: RecordingScope) -> str:
    """The digest of the config a row keeps: a phase started from another starts again."""
    return hashlib.sha256(json.dumps(stored(rs), sort_keys=True).encode()).hexdigest()


def people(n: int) -> str:
    """`n` people, as a sentence counts them."""
    return "1 person" if n == 1 else f"{n} people"


# The notice's clause for a source that transcribes meetings with no transcript.
TRANSCRIBE_NOTICE = (
    "A meeting with no transcript is transcribed from its audio by a speech-to-text service"
    " this deployment runs or calls."
)


def notice_text(rs: RecordingScope, *, namespace_title: str) -> str:
    """The notice the people whose meetings a source reads are given before it reads them,
    built from fixed clauses: it names no person, and counts only the people it reads."""
    if rs.scope == "account":
        who = "everyone in the account"
    else:
        who = f"the {people(sum(u not in rs.exclude_users for u in rs.users))} this source names"
    readers = "Every reader of the namespace can read the copies."
    if rs.audience == "participants":
        # A group admits its members only once Loom holds who they are, which the meeting
        # store does not report.
        groups = (
            ", and the members of the groups this source names once Loom holds their membership"
            if rs.audience_groups
            else ""
        )
        readers = f"Only each meeting's attendees can read its copy{groups}."
    return " ".join(
        (
            f"Meetings recorded or transcribed in the meeting store by {who} are copied into "
            f'the Loom namespace "{namespace_title}": their transcripts from the last '
            f"{rs.backfill_days} days and from now on, with each speaker's name as the meeting "
            "store gives it.",
            *(
                ("The meeting store's AI-written summary of each meeting is copied too.",)
                if rs.summaries
                else ()
            ),
            *((TRANSCRIBE_NOTICE,) if rs.transcribe else ()),
            readers,
            "To leave a meeting out or stop being named, ask the namespace's administrators.",
        )
    )


__all__ = [
    "ATTENDEES_ONLY_TEXT",
    "AUDIENCES",
    "AUDIENCE_CHANGE_TEXT",
    "CHECKPOINT_EVERY_S",
    "DEFAULT_BACKFILL_DAYS",
    "GATES",
    "ID_RE",
    "INCREMENTAL_BATCH",
    "KEYS",
    "MAX_BACKFILL_DAYS",
    "MAX_EXCLUDED",
    "MAX_GROUPS",
    "MAX_IDS",
    "MAX_USERS",
    "MAX_WINDOW_PAGES",
    "PAGE_RESTARTS",
    "PEOPLE_KEYS",
    "PROGRESS_KEYS",
    "RECORDING_AUDIENCE_MIGRATION",
    "RECORDING_CONTENT_MIGRATION",
    "RECORDING_SCOPE_MIGRATION",
    "SCOPES",
    "SETTLE_S",
    "SHOWN_KEYS",
    "TOO_MANY_USERS_TEXT",
    "TRANSCRIBE_NOTICE",
    "TRANSCRIPTS",
    "USERS_SCOPE_TEXT",
    "WALK_KEYS",
    "WINDOW_DAYS",
    "WINDOW_KEYS",
    "Audience",
    "RecordingScope",
    "Scope",
    "Transcripts",
    "WindowCursor",
    "audit_config",
    "config_sha256",
    "decoded",
    "first_named",
    "gate_of",
    "incremental_window",
    "is_id_list",
    "notice_text",
    "parse",
    "people",
    "plan_windows",
    "settled",
    "stored",
    "stored_or_none",
    "user_key",
    "walk_order",
    "widens",
    "window_days",
    "window_shown",
    "without_people",
]
