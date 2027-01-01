"""A source's retention controls and the changes that delete its stored documents
(docs/architecture/source-governance.md): decoding, the partial-update merge, the preview
hash, the blocked reasons and the governance row's merge. Pure: no I/O.

A stored row that does not decode is `ControlsUnreadable`, never the defaults: a reader
taking it for "no retention" would fetch and keep what an admin asked to delete.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import Any, Final, NamedTuple, TypeGuard

from server.core.datetimes import as_aware_utc, iso_utc_ms
from server.core.errors import BadConfigError, ValidationError
from server.knowledge.domain import recording_scope
from server.knowledge.domain.screen import ALLOW_PATTERN_CHARS_MAX, ALLOW_PATTERNS_MAX, POLICIES
from server.knowledge.domain.slack import (
    ANSWER_APP_AUTHOR,
    BOT_THREAD_KEEPS_MAX,
    EXCLUDE_AUTHOR_RE,
    EXCLUDE_AUTHORS_MAX,
    bot_thread_prefix,
    excluding_entries,
)
from server.knowledge.domain.sources import (
    PRIVATE_CHANNEL_ID_RE,
    WORKER_KIND,
    KnowledgeSource,
    recording_mirrored,
)
from server.memory.domain.lineage import ITEM_TYPES

# The migration that creates the controls tables; tests/unit/test_source_controls.py ties
# it to the file.
SOURCE_CONTROLS_MIGRATION = 254
# The migration that adds the document screen's table and the controls' secret policy:
# the screen's hidden reasons, held rows and a source's policy are written only once every
# live replica runs it (schemas/migrations/309_document_screening.sql).
SCREEN_MIGRATION = 306
# The first build whose purge of a document's older versions keeps a held value's
# released or purged row: `knowledge.source.held` stores a decision only once every live
# replica runs it, since an older build's purge deletes it
# (schemas/migrations/312_held_decisions_gate.sql).
HELD_DECISIONS_MIGRATION = 312
# The first build whose `github` turn feeds each listed issue to the gate: retention above 0
# on a `github` source is written only once every live replica runs it, since an older
# build reads such a controls row as unreadable and blocks the source's turns
# (schemas/migrations/376_github_retention_gate.sql).
GITHUB_RETENTION_MIGRATION = 376
# The migration that adds a chat source's bot thread rule (`Controls.bot_threads`): the
# rule is written only once every live replica runs it, since an older build's controls
# write leaves its columns to their defaults (schemas/migrations/415_bot_thread_controls.sql).
BOT_THREADS_MIGRATION = 415
# The migration that adds the rule's channel name prefixes (`BotThreads.keep_channel_prefixes`):
# they are written, and a turn keeps a channel by its name, only once every live process
# runs it, since an older build's controls write leaves the column to its default and its
# turns leave those channels' bot-only threads out
# (schemas/migrations/561_bot_thread_channel_prefixes.sql).
BOT_THREAD_PREFIXES_MIGRATION = 561
# The migration that adds the first-run backfill window: retention and a window on a source
# assigned to a worker subject are written only once every live replica runs it, since an
# older build applies neither (schemas/migrations/421_source_controls_backfill.sql).
SOURCE_BACKFILL_MIGRATION = 421
# The migration that adds a source's disclosure option: `off` is stored only once every live
# replica runs it, since an older build rewrites a controls row without the column, which
# would turn disclosure back on (schemas/migrations/483_source_disclosure.sql).
DISCLOSURE_MIGRATION = 483
# A source's disclosure option: whether a person who holds the declassify role on its
# collection, and whom an item's list admits, may publish a row drawn from its items to
# readers the list does not admit. '' stores the default, `declassify_role`.
DISCLOSURE_OPTIONS = ("declassify_role", "off")
MAX_RETENTION_DAYS = 36500  # not a setting: the wire contract, as namespace and org retention
PENDING_DELAY = timedelta(hours=1)  # not a setting: the wire contract (a person may cancel)
PREVIEW_TTL = timedelta(hours=1)  # not a setting: the wire contract
PREVIEW_BUCKET = timedelta(minutes=5)  # not a setting: how finely a preview's as_of is kept
SCOPES = ("discussions", "all")
# The kinds whose sync leaves the authors of `Controls.exclude_authors` out of its copies,
# and applies `Controls.bot_threads`: the chat kind. Another kind neither takes nor shows
# either.
AUTHORED_KINDS = frozenset({"slack"})
DISCUSSION_TYPES = frozenset({"meeting_transcript", "slack_thread", "slack_channel_day"})
ALL_DISCUSSIONS = frozenset({"recording", "slack"})  # every item of these is a discussion
NO_TRANSCRIPTS = frozenset({"notion", "linear", "github"})  # retention names `all` there
# The kinds that retire on evidence anyway.
FOLLOWS_ALWAYS = frozenset({"gdrive", "notion", "linear", "slack", "github"})
# The kinds whose turn feeds every listed item to the gate before its fetch; the uploads
# of a source assigned to a worker subject (`sources.is_assigned`), of kind WORKER_KIND,
# pass the gate at the put.
RETENTION_KINDS = frozenset(
    {"recording", "gdrive", "notion", "linear", "slack", "github", WORKER_KIND}
)
# The kinds whose retention above 0 waits for the fleet, and the migration it waits for.
RETENTION_GATES: Final[Mapping[str, int]] = {"github": GITHUB_RETENTION_MIGRATION}
# The kinds whose turn applies `optout_reaction`.
REACTION_KINDS = frozenset({"slack"})
# What a change's `next` sets; any other key (a later build's) is not a control.
APPLIED_FIELDS = ("retention_days", "retention_scope", "follow_store")
# `source_removed`: a source removed with its documents, written applied; it deletes
# nothing itself and records who asked (`reason`, `requester`).
CHANGE_CAUSES = ("retention", "rule", "store_check", "source_removed")
CHANGE_STATES = ("pending", "cancelled", "applied")
RETENTION_CAUSES = frozenset({"retention", "store_check"})  # "the" retention entry of a source
ACTING_STATES = ("pending", "applied")  # the change rows a sync turn or a pass acts on
# not a setting: applied rows the pass and the gate read; one day past the governance
# worker's SETTLE_AFTER, so an applied change settles with its row.
CHANGES_WINDOW = timedelta(days=9)
KIND_NAMES = {
    "slack": "Slack",
    "gdrive": "Google Drive",
    "notion": "Notion",
    "linear": "Linear",
    "recording": "Zoom",
    "github": "GitHub",
}

RETENTION_UNREADABLE = "retention_unreadable"
RULES_UNREADABLE = "exclusion_rules_unreadable"
HOLDS_UNREADABLE = "holds_unreadable"
SUPPRESSION_UNREADABLE = "suppression_unreadable"
OPTOUT_UNREADABLE = "optout_unreadable"  # the namespace's attribution opt-out list
# The source's environment tier differs from the deployment's with no override for the
# pair (`server.core.environment_tier`): no turn of it runs until an admin resolves it.
TIER_MISMATCH = "tier_mismatch"
# Display priority: the first present is the one shown.
BLOCK_REASONS = (
    TIER_MISMATCH,
    RETENTION_UNREADABLE,
    RULES_UNREADABLE,
    HOLDS_UNREADABLE,
    SUPPRESSION_UNREADABLE,
    OPTOUT_UNREADABLE,
)

_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


class ControlsUnreadable(ValueError):
    """A stored controls or change row this build does not read. `row` is the controls row
    as stored, set by the read that found it does not decode; None for any other cause."""

    row: Mapping[str, Any] | None = None


class ControlsReadFailed(ControlsUnreadable):
    """The read of a controls row failed, so what it stores is not known: the same read
    can succeed later."""


def utc_instant(at: datetime) -> datetime:
    """`at` as an aware UTC time cut to the millisecond, the precision of a DateTime64(3)
    column: a naive value is UTC (Loom's convention, server/core/ch.py marks naive times
    UTC on insert), so one instant compares equal however it was read or built."""
    at = at.replace(tzinfo=UTC) if at.tzinfo is None else at.astimezone(UTC)
    return at.replace(microsecond=at.microsecond // 1000 * 1000)


def not_governable(name: str) -> BadConfigError:
    return BadConfigError(
        "Retention, rules and legal holds apply to a source whose copies live in the "
        f"namespace; source {name!r} keeps its copies elsewhere.",
        reason="not_governable",
    )


def retention_not_governable(src: KnowledgeSource) -> BadConfigError:
    """The refusal of retention, the store check or recording links on a source whose
    copies do not live in the namespace. A recording source kept for each meeting's
    attendees answers with the sentence its add form shows, since exclusion rules and
    legal holds do apply to it."""
    if recording_mirrored(src):
        return BadConfigError(recording_scope.ATTENDEES_ONLY_TEXT, reason="not_governable")
    return not_governable(src.name)


def kind_not_ready(kind: str) -> BadConfigError:
    """Retention or a rule on a kind whose turn does not feed the gate yet."""
    return BadConfigError(
        f"This Loom version does not apply retention or exclusion rules to "
        f"{KIND_NAMES.get(kind, kind)} sources yet.",
        reason="kind_not_ready",
    )


def window_anchor(created_at: datetime | None, now: datetime) -> datetime:
    """Where a source's first-run window counts back from: when the source was added, or
    `now` for one whose creation time is not known."""
    return as_aware_utc(created_at) or now


def retention_cutoff(retention_days: int, now: datetime) -> datetime | None:
    """Item times strictly before it are past a retention of `retention_days`; None
    without retention (0)."""
    return now - timedelta(days=retention_days) if retention_days > 0 else None


@dataclass(frozen=True, slots=True)
class BotThreads:
    """A chat source's rule for threads no person wrote in. With `exclude`, a thread whose
    every message a bot, app, integration or webhook wrote is not copied, unless its
    channel is one of `keep_channels`, its channel's current name starts with one of
    `keep_channel_prefixes` (casefolded), or one of its messages is by an author of
    `keep_authors` (the entry forms of `Controls.exclude_authors`)."""

    exclude: bool = False
    keep_channels: tuple[str, ...] = ()
    keep_authors: tuple[str, ...] = ()
    keep_channel_prefixes: tuple[str, ...] = ()

    def keeps_channel(self, channel_id: str, channel_name: str) -> bool:
        """Whether the rule keeps every thread of the channel `channel_id`: it is off, the
        channel is one it keeps, or `channel_name`, the name the sync last read for the
        channel, starts with a prefix it keeps, both casefolded. A name the sync does not
        know ('') matches no prefix."""
        return (
            not self.exclude
            or channel_id in self.keep_channels
            or (
                bool(channel_name)
                and channel_name.casefold().startswith(self.keep_channel_prefixes)
            )
        )

    def keeps(
        self, channel_id: str, channel_name: str, messages: Iterable[Mapping[str, Any]]
    ) -> bool:
        """Whether the rule keeps a thread of the channel whoever wrote it: it keeps the
        channel (`keeps_channel`), or one of `messages` is by an author it keeps
        (`slack.excluding_entries`)."""
        return self.keeps_channel(channel_id, channel_name) or any(
            excluding_entries(m, self.keep_authors) for m in messages
        )


@dataclass(frozen=True, slots=True)
class Controls:
    source_id: str
    retention_days: int = 0
    retention_scope: str = "all"  # resolved: never '' (`resolve_scope`)
    follow_store: bool = False
    recording_links: bool = False
    optout_reaction: str = ""
    # What a document write does with a credential-shaped value: '' the deployment's
    # default, else one of `screen.POLICIES`.
    secret_policy: str = ""
    # RE2 patterns of identifiers that look like credentials and are not.
    secret_allow_patterns: tuple[str, ...] = ()
    # The authors a chat source leaves out of its copies: member and bot ids, and the posts
    # whose metadata event type is `loom_answer` (`slack.excluded_author`), which the
    # default leaves out.
    exclude_authors: tuple[str, ...] = (ANSWER_APP_AUTHOR,)
    bot_threads: BotThreads = BotThreads()
    # An assigned source's first-run backfill window: how many days before the source was
    # added an item with no stored copy is still read; None reads every item.
    backfill_days: int | None = None
    # The source's unfurl option as stored (`server.knowledge.domain.unfurl.StoredUnfurl`),
    # '' for off: carried as it is, never decoded here, so a value this build cannot read
    # unfurls nothing and blocks nothing else.
    unfurl_json: str = ""
    # Whether rows drawn from the source's items may be disclosed: `declassify_role`
    # (the default) or `off`.
    disclosure: str = "declassify_role"
    # The source's mining options as stored (`mining_options`), '' for none: carried as it
    # is, so a write of another control keeps them.
    mining_json: str = ""

    @property
    def discloses(self) -> bool:
        """Whether a row drawn from the source's items may be disclosed."""
        return self.disclosure != "off"

    def cutoff(self, now: datetime) -> datetime | None:
        """Item times strictly before it are past retention; None without retention."""
        return retention_cutoff(self.retention_days, now)

    def item_floor(self, anchor: datetime) -> datetime | None:
        """Item times strictly before it are outside the first-run window that counts back
        from `anchor`, the source's creation; None without a window."""
        return None if self.backfill_days is None else anchor - timedelta(days=self.backfill_days)

    def upload_floor(self, anchor: datetime, now: datetime) -> datetime | None:
        """The earliest item time a new copy of the source is stored at: the later of the
        retention cut-off and the first-run window's floor; None with neither."""
        floors = [f for f in (self.cutoff(now), self.item_floor(anchor)) if f is not None]
        return max(floors, default=None)

    def past_retention(self, at: datetime, now: datetime) -> bool:
        """Whether item time `at` is past retention: an upload of it stores nothing, and a
        held copy of it is the governance pass's."""
        cut = self.cutoff(now)
        return cut is not None and at < cut

    def before_window(self, at: datetime, anchor: datetime) -> bool:
        """Whether item time `at` is before the first-run window that counts back from
        `anchor`: an upload of it stores nothing unless a copy is stored, since backfill
        never deletes a copy."""
        floor = self.item_floor(anchor)
        return floor is not None and at < floor

    def in_scope(self, kind: str, item_type: str) -> bool:
        """An empty item type (a Drive file not fetched yet) is in scope only under `all`."""
        if self.retention_scope == "all" or kind in ALL_DISCUSSIONS:
            return True
        return item_type in DISCUSSION_TYPES

    def rewrites_threads(self, kind: str) -> bool:
        """Whether retention removes the messages past it from a thread it keeps: Slack's
        alone, whose threads (`slack_thread`) carry each message's time in their maps."""
        return kind == "slack" and self.retention_days > 0

    def retention_values(self) -> dict[str, Any]:
        """A pending change's `previous` and `next`."""
        return {
            "retention_days": self.retention_days,
            "retention_scope": self.retention_scope,
            "follow_store": self.follow_store,
        }


def resolve_scope(kind: str, raw: str) -> str:
    """The stored scope, else the kind's default (`discussions` for gdrive, `all` elsewhere)."""
    return raw or ("discussions" if kind == "gdrive" else "all")


def defaults(kind: str, source_id: str) -> Controls:
    return Controls(source_id=source_id, retention_scope=resolve_scope(kind, ""))


def stored_disclosure(row: Mapping[str, Any] | None, source_id: str) -> str | None:
    """The disclosure option a controls row stores for the source `source_id`: the default
    with no row or a row of another source id, and None for a value this build does not
    write."""
    if row is None or str(row.get("source_id") or "") != source_id:
        return "declassify_role"
    value = str(row.get("disclosure") or "") or "declassify_role"
    return value if value in DISCLOSURE_OPTIONS else None


def disclosure_of(row: Mapping[str, Any] | None, source_id: str) -> str:
    """The disclosure option in force for the source `source_id`: the one its controls row
    stores (`stored_disclosure`), and `off` for a value this build does not write, so an
    unreadable option discloses nothing."""
    return stored_disclosure(row, source_id) or "off"


class StoredControls(NamedTuple):
    controls: Controls
    raw_scope: str  # '' when no call sent a scope: NO_TRANSCRIPTS kinds need an explicit `all`
    version: int = 0  # the row's version; 0 with no row of the live source id


def decode_controls(row: Mapping[str, Any], *, kind: str, source_id: str) -> StoredControls:
    """A row of another source id answers the defaults. ControlsUnreadable for a value this
    build does not write or a control it does not apply to the kind."""
    if str(row.get("source_id") or "") != source_id:
        return StoredControls(defaults(kind, source_id), "")
    try:
        days = int(row["retention_days"])
        raw = str(row["retention_scope"] or "")
        follow = int(row["follow_store"])
        links = int(row["recording_links"])
        reaction = str(row["optout_reaction"] or "")
        version = int(row["version"])
        policy = str(row["secret_policy"] or "")
        patterns = row["secret_allow_patterns"]
        disclosure = str(row["disclosure"] or "") or "declassify_role"
        if not isinstance(patterns, list | tuple) or not all(isinstance(p, str) for p in patterns):
            raise TypeError("secret_allow_patterns")
        authors = _strings_of(row["exclude_authors"])
        bot_threads = BotThreads(
            _switch(row["bot_threads_exclude"]),
            _strings_of(row["bot_threads_keep_channels"]),
            _strings_of(row["bot_threads_keep_authors"]),
            _strings_of(row["bot_threads_keep_channel_prefixes"]),
        )
        raw_backfill = row["backfill_days"]
        backfill = None if raw_backfill is None else int(raw_backfill)
    except (KeyError, TypeError, ValueError):
        raise ControlsUnreadable("a column is missing or not its type") from None
    if not 0 <= days <= MAX_RETENTION_DAYS or raw not in ("", *SCOPES):
        raise ControlsUnreadable("retention out of range")
    if days > 0 and kind not in RETENTION_KINDS:
        raise ControlsUnreadable("retention on a kind this build does not gate")
    if follow not in (0, 1) or links not in (0, 1) or (follow and kind in FOLLOWS_ALWAYS):
        raise ControlsUnreadable("a switch out of range")
    if len(reaction) > 100:
        raise ControlsUnreadable("a reaction name past its bound")
    if reaction and kind not in REACTION_KINDS:
        raise ControlsUnreadable("an opt-out reaction on a kind this build does not apply")
    if policy not in ("", *POLICIES) or len(patterns) > ALLOW_PATTERNS_MAX:
        raise ControlsUnreadable("a secret policy this build does not write")
    if any(len(p) > ALLOW_PATTERN_CHARS_MAX for p in patterns):
        raise ControlsUnreadable("an allow pattern past its bound")
    if len(authors) > EXCLUDE_AUTHORS_MAX or not all(
        EXCLUDE_AUTHOR_RE.fullmatch(a) for a in authors
    ):
        raise ControlsUnreadable("an excluded author this build does not write")
    _check_bot_threads(bot_threads, kind)
    if backfill is not None and (not 0 <= backfill <= MAX_RETENTION_DAYS or kind != WORKER_KIND):
        raise ControlsUnreadable("a backfill window out of range")
    if disclosure not in DISCLOSURE_OPTIONS:
        raise ControlsUnreadable("a disclosure option this build does not write")
    controls = Controls(
        source_id,
        days,
        resolve_scope(kind, raw),
        bool(follow),
        bool(links),
        reaction,
        policy,
        tuple(patterns),
        authors,
        bot_threads,
        backfill,
        str(row.get("unfurl_json") or ""),
        disclosure,
        str(row.get("mining_json") or ""),
    )
    return StoredControls(controls, raw, version)


def mining_options(raw: str) -> dict[str, Any]:
    """A source's stored mining options (`Controls.mining_json`): {} for none, and for a
    value this build cannot read, which mines nothing."""
    if not raw:
        return {}
    try:
        value = json.loads(raw)
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def mining_switch(raw: str) -> bool:
    """Whether the stored mining options `raw` turn mining on: off when absent or
    unreadable."""
    return mining_options(raw).get("mine_decisions") is True


def mining_json_of(row: Mapping[str, Any] | None, *, kind: str, source_id: str) -> str:
    """The mining options a source's stored controls `row` holds, as stored: '' with no
    row, and for a row that does not decode, whose source reads as having none."""
    if row is None:
        return ""
    try:
        return decode_controls(row, kind=kind, source_id=source_id).controls.mining_json
    except ControlsUnreadable:
        return ""


# The container fields a selection names (`mining.SELECT_FIELDS` says how each matches).
MINING_SELECT_FIELDS: Final = frozenset({"channels", "projects", "labels"})


@dataclass(frozen=True)
class MiningOptions:
    """A source's mining options as stored (`Controls.mining_json`): its daily budget and
    quiet period (None takes the deployment's), the containers mined, by field (none
    named mines every one), and the facet rules that keep a document out, each a facet
    with the values that match it. A field a build cannot read reads as unset, a
    selection's field outside MINING_SELECT_FIELDS included: only an update the wire
    model checked writes one."""

    daily_budget_usd: float | None = None
    quiet_period_s: int | None = None
    select: Mapping[str, frozenset[str]] = field(default_factory=dict)
    exclude: tuple[tuple[str, frozenset[str]], ...] = ()

    @classmethod
    def parse(cls, raw: str) -> MiningOptions:
        return cls.of(mining_options(raw))

    @classmethod
    def of(cls, stored: Mapping[str, Any]) -> MiningOptions:
        """The options a source's decoded mining options (`mining_options`) hold."""
        budget, quiet = stored.get("daily_budget_usd"), stored.get("quiet_period_s")
        return cls(
            float(budget) if _non_negative(budget) else None,
            quiet if _non_negative(quiet) and isinstance(quiet, int) else None,
            _selection(stored.get("select")),
            _exclusions(stored.get("exclude")),
        )

    def budget_usd(self, default: float) -> float:
        """What the source may spend mining in a UTC day: its own budget, else `default`
        (the deployment's). 0 pauses its mining."""
        return default if self.daily_budget_usd is None else self.daily_budget_usd

    def quiet_s(self, default: int) -> int:
        """The seconds a thread of the source waits after its last message before it is
        mined: its own quiet period, else `default` (the deployment's)."""
        return default if self.quiet_period_s is None else self.quiet_period_s


def _non_negative(value: Any) -> TypeGuard[int | float]:
    return isinstance(value, int | float) and not isinstance(value, bool) and value >= 0


def _texts_of(value: Any) -> frozenset[str] | None:
    """A stored list of texts as a set; None for anything else or an empty list."""
    if not isinstance(value, list) or not value or not all(isinstance(v, str) for v in value):
        return None
    return frozenset(value)


def _selection(value: Any) -> dict[str, frozenset[str]]:
    if not isinstance(value, dict):
        return {}
    return {
        f: texts
        for f, v in value.items()
        if f in MINING_SELECT_FIELDS and (texts := _texts_of(v)) is not None
    }


def _exclusions(value: Any) -> tuple[tuple[str, frozenset[str]], ...]:
    if not isinstance(value, list):
        return ()
    return tuple(
        (r["facet"], texts)
        for r in value
        if isinstance(r, dict)
        and isinstance(r.get("facet"), str)
        and (texts := _texts_of(r.get("values"))) is not None
    )


def merge_mining(
    stored: Mapping[str, Any], sent: Mapping[str, Any], reset: Iterable[str]
) -> dict[str, Any]:
    """The mining options an update stores: `stored` with each field of `sent` replacing
    its value (a selection and the exclusions whole) and each field named in `reset`
    dropped, so it reads as the deployment's default (a budget, a quiet period) or as none
    (a selection mines every container, and nothing is excluded). Every other stored key,
    the switch and any a later build wrote included, is kept. A field both sent and reset
    is refused (`require_unconflicted`)."""
    require_unconflicted(sent, reset)
    dropped = set(reset)
    return {**{k: v for k, v in stored.items() if k not in dropped}, **sent}


def require_unconflicted(sent: Mapping[str, Any], reset: Iterable[str]) -> None:
    """Refuse mining options that name a field both in `sent` and in `reset` (422
    `mining_reset_conflict`): whether to set it or go back to the default is unsaid."""
    if both := sorted(set(reset) & set(sent)):
        raise ValidationError(
            f"mining: {', '.join(both)} is both sent and named in reset; send a value to "
            "set it, or name it in reset to go back to the default",
            reason="mining_reset_conflict",
        )


def _strings_of(raw: Any) -> tuple[str, ...]:
    """A stored list of strings; TypeError for anything else."""
    if not isinstance(raw, list | tuple) or not all(isinstance(v, str) for v in raw):
        raise TypeError("not a list of strings")
    return tuple(raw)


def _switch(raw: Any) -> bool:
    """A stored UInt8 switch; ValueError for any value but 0 and 1."""
    value = int(raw)
    if value not in (0, 1):
        raise ValueError("a switch out of range")
    return bool(value)


def _check_bot_threads(rule: BotThreads, kind: str) -> None:
    """ControlsUnreadable for a bot thread rule this build does not write: on a kind it
    does not apply to, or a list past its bound or holding an id or a prefix of another
    form."""
    if rule != BotThreads() and kind not in AUTHORED_KINDS:
        raise ControlsUnreadable("a bot thread rule on a kind this build does not apply")
    channels, authors, prefixes = rule.keep_channels, rule.keep_authors, rule.keep_channel_prefixes
    if max(len(channels), len(authors), len(prefixes)) > BOT_THREAD_KEEPS_MAX:
        raise ControlsUnreadable("a bot thread list past its bound")
    if (
        not all(PRIVATE_CHANNEL_ID_RE.fullmatch(c) for c in channels)
        or not all(EXCLUDE_AUTHOR_RE.fullmatch(a) for a in authors)
        or not all(bot_thread_prefix(p) for p in prefixes)
    ):
        raise ControlsUnreadable("a bot thread entry this build does not write")


def store_kind_refused(kind: str, field: str) -> BadConfigError:
    """`follow_store` or `start_store_check` on a kind other than `recording`."""
    if field == "follow_store" and kind in FOLLOWS_ALWAYS:
        return BadConfigError(
            f"Documents deleted in {KIND_NAMES.get(kind, kind)} are always removed from Loom; "
            f"{field} applies to Zoom recording sources only.",
            reason="follow_store_fixed",
        )
    return BadConfigError(
        f"{field} applies to Zoom recording sources only.", reason="store_check_kind"
    )


@dataclass(frozen=True, slots=True)
class RetentionRequest:
    retention_days: int | None = None
    retention_scope: str | None = None
    follow_store: bool | None = None
    backfill_days: int | None = None
    backfill_all: bool = False  # clears the window: every item is read


def merge(kind: str, stored: StoredControls, request: RetentionRequest) -> Controls:
    """Partial update: an omitted field keeps its value, `backfill_all` clears the window.
    BadConfigError (`detail.reason`)."""
    before = stored.controls
    if request.follow_store is not None and kind != "recording":
        raise store_kind_refused(kind, "follow_store")
    days = before.retention_days if request.retention_days is None else request.retention_days
    explicit = request.retention_scope or stored.raw_scope
    scope = request.retention_scope or before.retention_scope
    if not 0 <= days <= MAX_RETENTION_DAYS:  # the model bounds it too; kept for add's path
        raise BadConfigError(f"retention_days: 0 to {MAX_RETENTION_DAYS}", reason="out_of_range")
    if kind in NO_TRANSCRIPTS and days > 0 and explicit != "all":
        raise BadConfigError(
            "This source holds no meeting transcripts: send retention_scope 'all' to apply "
            "retention to every document.",
            reason="scope_required",
        )
    follow = before.follow_store if request.follow_store is None else request.follow_store
    if request.backfill_all:
        backfill = None
    elif request.backfill_days is not None:
        backfill = request.backfill_days
    else:
        backfill = before.backfill_days
    return replace(
        before,
        retention_days=days,
        retention_scope=scope,
        follow_store=follow,
        backfill_days=backfill,
    )


@dataclass(frozen=True, slots=True)
class Change:
    change_id: str
    source_id: str
    cause: str  # CHANGE_CAUSES
    rule_id: str
    state: str  # CHANGE_STATES
    deletes_at: datetime
    documents: int
    by_type: Mapping[str, int]  # every key of ITEM_TYPES present
    previous: Mapping[str, Any]
    next: Mapping[str, Any]
    confirmed_by: str
    created_at: datetime
    changed_at: datetime
    reason: str = ""  # a source removal's: REASONS
    requester: str = ""  # a source removal's: an email address or a principal

    def wire_cause(self, *, admin: bool) -> str:
        """retention, store_check, or rule:<id> (`rule` alone for a non-admin)."""
        if self.cause != "rule":
            return self.cause
        return f"rule:{self.rule_id}" if admin else "rule"


def _object(raw: Any) -> dict[str, Any]:
    value = json.loads(raw) if isinstance(raw, str | bytes) else raw
    if not isinstance(value, dict):
        raise ControlsUnreadable("a JSON column is not an object")
    return value


def _time(raw: Any) -> datetime:
    if not isinstance(raw, datetime):
        raise ControlsUnreadable("a time column is not a time")
    return utc_instant(raw)


def _check_values(values: Mapping[str, Any]) -> None:
    """The APPLIED_FIELDS of a change's `previous` or `next` that decode_controls would
    refuse; other keys are kept as stored and never applied."""
    days = values.get("retention_days")
    if "retention_days" in values and (
        isinstance(days, bool) or not isinstance(days, int) or not 0 <= days <= MAX_RETENTION_DAYS
    ):
        raise ControlsUnreadable("retention_days out of range")
    if "retention_scope" in values and values["retention_scope"] not in SCOPES:
        raise ControlsUnreadable("retention_scope out of range")
    if "follow_store" in values and not isinstance(values["follow_store"], bool):
        raise ControlsUnreadable("follow_store is not a switch")


def decode_change(row: Mapping[str, Any]) -> Change:
    """One change row; ControlsUnreadable for an unknown cause or state, a JSON column that
    is not an object, a `by_type` key outside ITEM_TYPES or a count that is not one, or a
    value of APPLIED_FIELDS this build would not store."""
    try:
        cause, state = str(row["cause"]), str(row["state"])
        by_type = _object(row["by_type"])
        previous, next_ = _object(row["previous"]), _object(row["next"])
        documents = int(row["documents"])
        times = (_time(row["deletes_at"]), _time(row["created_at"]), _time(row["changed_at"]))
        change_id, source_id = str(row["change_id"]), str(row["source_id"])
        rule_id, confirmed_by = str(row.get("rule_id") or ""), str(row.get("confirmed_by") or "")
        reason, requester = str(row.get("reason") or ""), str(row.get("requester") or "")
    except (KeyError, TypeError, ValueError):
        raise ControlsUnreadable("a column is missing or not its type") from None
    if cause not in CHANGE_CAUSES or state not in CHANGE_STATES:
        raise ControlsUnreadable("an unknown cause or state")
    if any(
        k not in ITEM_TYPES or isinstance(v, bool) or not isinstance(v, int)
        for k, v in by_type.items()
    ):
        raise ControlsUnreadable("by_type names an unknown item type or a count that is not one")
    _check_values(previous)
    _check_values(next_)
    return Change(
        change_id=change_id,
        source_id=source_id,
        cause=cause,
        rule_id=rule_id,
        state=state,
        deletes_at=times[0],
        documents=documents,
        by_type={t: int(by_type.get(t, 0)) for t in ITEM_TYPES},
        previous=previous,
        next=next_,
        confirmed_by=confirmed_by,
        created_at=times[1],
        changed_at=times[2],
        reason=reason,
        requester=requester,
    )


def removal_change(
    source_id: str,
    change_id: str,
    *,
    documents: int,
    reason: str,
    requester: str,
    confirmed_by: str,
    now: datetime,
) -> Change:
    """The applied change a removal with its documents records: how many copies it found,
    why, for whom and who confirmed it. It deletes nothing itself: the retirement reads it
    to remove every copy for good."""
    return Change(
        change_id=change_id,
        source_id=source_id,
        cause="source_removed",
        rule_id="",
        state="applied",
        deletes_at=now,
        documents=documents,
        by_type={},
        previous={},
        next={},
        confirmed_by=confirmed_by,
        created_at=now,
        changed_at=now,
        reason=reason,
        requester=requester,
    )


def decode_acting(rows: Iterable[Mapping[str, Any]], source_id: str) -> list[Change]:
    """The rows of `source_id` (others ignored) through decode_change; ControlsUnreadable at
    the first that does not decode. The one judge of `retention_unreadable` for both of its
    writers: the sync gate (on the acting rows it reads) and governance step 1."""
    return [decode_change(r) for r in rows if str(r.get("source_id") or "") == source_id]


def applied(now: StoredControls, change: Change) -> Controls:
    """The stored controls with the APPLIED_FIELDS of `change.next` replaced; the switches
    a later build applies keep what is stored (a build applies a change a later one
    opened)."""
    return replace(now.controls, **{k: v for k, v in change.next.items() if k in APPLIED_FIELDS})


def by_type_of(item_types: Iterable[str]) -> dict[str, int]:
    """Counts over ITEM_TYPES, zeros included, in order."""
    counts = dict.fromkeys(ITEM_TYPES, 0)
    for t in item_types:
        if t in counts:
            counts[t] += 1
    return counts


def _days(n: int) -> str:
    return "1 day" if n == 1 else f"{n} days"


def rule_removed_sentence(label: str) -> str:
    """What removing a rule says: its label in quotes, none when its row is gone."""
    return f'The rule "{label}" is removed.' if label else "The rule is removed."


def restored_sentence(change: Change, *, rule_label: str = "") -> str:
    """What a cancel of `change` keeps, as a sentence."""
    if change.cause == "store_check":
        return "Loom keeps transcripts Zoom deleted, as before."
    if change.cause == "rule":
        return rule_removed_sentence(rule_label)
    days = change.previous.get("retention_days")
    if isinstance(days, int) and not isinstance(days, bool) and days > 0:
        return f"Retention goes back to {_days(days)}."
    return "Retention goes back to none."


UNREADABLE_RESTORED = (
    "A change Loom couldn't read was cancelled; nothing it would have deleted is deleted."
)


def bucket_of(at: datetime) -> datetime:
    """`at` rounded down to PREVIEW_BUCKET (UTC): a preview's as_of."""
    step = int(PREVIEW_BUCKET.total_seconds())
    return _EPOCH + timedelta(seconds=int(utc_instant(at).timestamp()) // step * step)


def live_buckets(now: datetime) -> list[datetime]:
    """Newest first: bucket_of(now) and each earlier bucket whose preview has not expired."""
    out: list[datetime] = []
    b = bucket_of(now)
    while b + PREVIEW_TTL > now:
        out.append(b)
        b -= PREVIEW_BUCKET
    return out


def digest_head(values: Mapping[str, Any], as_of: datetime) -> bytes:
    """What every preview hash starts with: the format tag, the change's values and the
    preview's as_of, each line-ended. The addresses follow it, so a statement that sorts
    them can compute the rest of the hash itself."""
    body = json.dumps(values, sort_keys=True, separators=(",", ":")).encode()
    return b"".join((b"loom-source-preview:v1\n", body, b"\n", iso_utc_ms(as_of).encode(), b"\n"))


def digest_sorted(values: Mapping[str, Any], as_of: datetime, sorted_uris: Sequence[bytes]) -> str:
    """The preview hash over presorted, unique, encoded addresses: one join, one digest."""
    head = digest_head(values, as_of)
    return hashlib.sha256(head + b"\n".join(sorted_uris) + b"\n").hexdigest()


def may_delete(before: Controls, after: Controls, kind: str) -> bool:
    """Whether a retention change from `before` to `after` may delete a document, or cut
    a thread, that `before` keeps, told by the values alone: a cut-off where none was, an
    earlier one, or one reaching an item type `before` leaves out. Clearing, lengthening
    and narrowing reach nothing new, since what `before` put past its cut-off is left out
    of what a change deletes."""
    if after.retention_days <= 0:
        return False
    if before.retention_days <= 0 or after.retention_days < before.retention_days:
        return True
    return any(after.in_scope(kind, t) and not before.in_scope(kind, t) for t in ITEM_TYPES)


def withheld_sha256(values: Mapping[str, Any], as_of: datetime) -> str:
    """The preview hash of a caller whose counts are withheld: the change's values and the
    preview's as_of alone, marked so it never equals a hash over addresses. Neither the
    hash nor whether it confirms moves with a document that caller is not served."""
    return digest_sorted({**values, "counts_withheld": True}, as_of, [])


def withheld_bucket(values: Mapping[str, Any], now: datetime, sha: str) -> datetime | None:
    """The live bucket whose withheld preview of `values` is `sha`, newest first; None
    when none is."""
    return next((b for b in live_buckets(now) if withheld_sha256(values, b) == sha), None)


def preview_sha256(values: Mapping[str, Any], as_of: datetime, uris: Sequence[str]) -> str:
    """The hash a confirming call sends: the change's values, the preview's as_of and the
    addresses it deletes, in any order and with duplicates."""
    return digest_sorted(values, as_of, [u.encode() for u in sorted(set(uris))])


class Item(NamedTuple):
    uri: str
    item_time: datetime | None
    item_type: str


def newly_eligible(item: Item, kind: str, before: Controls, after: Controls, at: datetime) -> bool:
    """Past `after`'s retention at `at` and in its scope, and not already past `before`'s;
    an item with no item time never counts."""
    if item.item_time is None:
        return False
    after_cut, before_cut = after.cutoff(at), before.cutoff(at)
    if after_cut is None or not after.in_scope(kind, item.item_type) or item.item_time >= after_cut:
        return False
    return not (
        before_cut is not None
        and before.in_scope(kind, item.item_type)
        and item.item_time < before_cut
    )


class Thread(NamedTuple):
    """A stored chat thread: its first and last messages' times (its item time), and the
    tags a hold's coverage tests when the read gives them."""

    uri: str
    first_at: datetime
    item_time: datetime
    tags: tuple[str, ...] = ()


def shortened(
    threads: Iterable[Thread], kind: str, before: Controls, after: Controls, at: datetime
) -> list[Thread]:
    """The threads the change from `before` to `after` removes messages from at `at`:
    each whose first message is past `after`'s retention and whose last is within it;
    none when `before` rewrote threads at a cut-off as late or later. In input order."""
    after_cut, before_cut = after.cutoff(at), before.cutoff(at)
    if after_cut is None or not after.rewrites_threads(kind):
        return []
    if before_cut is not None and before.rewrites_threads(kind) and after_cut <= before_cut:
        return []
    return [t for t in threads if t.first_at < after_cut <= t.item_time]


def would_delete(
    items: Iterable[Item], kind: str, before: Controls, after: Controls, at: datetime
) -> list[Item]:
    """The items the change from `before` to `after` deletes at `at`, in address order."""
    return sorted(
        (i for i in items if newly_eligible(i, kind, before, after, at)), key=lambda i: i.uri
    )


def merge_blocked(stored: object, *, checked: Iterable[str], found: Iterable[str]) -> list[str]:
    """Checked-and-readable reasons leave, found ones stay or join, unchecked ones are
    kept as stored. Unknown stored values are dropped."""
    before = {r for r in stored if r in BLOCK_REASONS} if isinstance(stored, list) else set()
    after = (before - set(checked)) | set(found)
    return [r for r in BLOCK_REASONS if r in after]


def new_pass_id() -> str:
    return "p_" + uuid.uuid4().hex[:12]


# ---------------------------------------------------------------------------------------
# The governance row: one `loom.code_index_state` row per source,
# `knowledge_source_governance:<name>`, its `state_value` the source id it was written for.
# ---------------------------------------------------------------------------------------

GOVERNANCE_KEY_PREFIX = "knowledge_source_governance:"
# The governance row's counts: the retention counts every recount writes, and the follow
# candidates the store leg holds, which only a governance pass writes.
COUNT_KEYS = (
    "retention_pending",
    "retention_pending_held",
    "retention_unknown_time",
    "store_deleted_held",
)


@dataclass(frozen=True, slots=True)
class StateDelta:
    """What one writer changes in a governance row; the defaults change nothing."""

    add_unsettled: tuple[str, ...] = ()
    drop_unsettled: tuple[str, ...] = ()
    counts: Mapping[str, int] | None = None  # each given count replaces the stored one
    pass_at: datetime | None = None
    more: bool | None = None
    blocked: tuple[str, ...] | None = None  # governance's finding, replaced when given
    swept_add: tuple[str, ...] = ()
    swept_drop: tuple[str, ...] = ()  # rules no longer active
    cursor_set: Mapping[str, str] = field(default_factory=dict)
    cursor_drop: tuple[str, ...] = ()
    rule_removed_add: Mapping[str, int] = field(default_factory=dict)  # added to stored counts
    retention_after: Mapping[str, Any] | None = None  # replaces when given; {} drops
    thread_after: Mapping[str, Any] | None = None  # the same, for the thread leg
    # Thread purges owed, address -> the revision below which its versions go: an address
    # keeps the higher of the stored and the added one, and leaves once a purge at or
    # above its stored one is dropped.
    owed_add: Mapping[str, int] = field(default_factory=dict)
    owed_drop: Mapping[str, int] = field(default_factory=dict)
    reset: bool = False  # a source's removal: every field but `unsettled` emptied

    def __post_init__(self) -> None:
        for name in ("add_unsettled", "drop_unsettled", "swept_add", "swept_drop", "cursor_drop"):
            if isinstance(getattr(self, name), str):
                raise TypeError(f"{name} takes a sequence of ids, not one string")


def _strings(raw: Any) -> list[str]:
    return [x for x in raw if isinstance(x, str)] if isinstance(raw, list) else []


def unsettled_of(detail: Mapping[str, Any]) -> list[str]:
    return _strings(detail.get("unsettled"))


def swept_of(detail: Mapping[str, Any]) -> list[str]:
    """The rules whose stored matches a sweep removed (`swept_rules`)."""
    return _strings(detail.get("swept_rules"))


def sweep_cursors_of(detail: Mapping[str, Any]) -> dict[str, str]:
    """Where each rule's sweep goes on (`sweep_cursor`): rule id -> the address after
    which it scans. An entry that does not read is left out, and the row's next cursor
    write drops it."""
    raw = detail.get("sweep_cursor")
    return {r: c for r, c in raw.items() if isinstance(c, str)} if isinstance(raw, dict) else {}


def purge_owed(detail: Mapping[str, Any]) -> dict[str, int]:
    """The purges thread rewrites still owe (`purge_owed`): address -> the revision below
    which its versions go. An entry that does not read is left out, and the row's next
    write drops it."""
    raw = detail.get("purge_owed")
    if not isinstance(raw, dict):
        return {}
    return {
        uri: rev
        for uri, rev in raw.items()
        if uri and isinstance(rev, int) and not isinstance(rev, bool) and rev > 0
    }


def apply_state_delta(
    stored: Mapping[str, Any] | None, stored_id: str, source_id: str, delta: StateDelta
) -> dict[str, Any]:
    """The governance row `delta` leaves. A row of another source id (or one that does not
    decode) starts empty except its `unsettled` ids; unsettled = stored + added - dropped,
    in first-seen order."""
    row = stored if isinstance(stored, Mapping) else {}
    own = dict(row) if stored_id == source_id and not delta.reset else {}
    dropped = set(delta.drop_unsettled)
    unsettled = list(
        dict.fromkeys(x for x in [*unsettled_of(row), *delta.add_unsettled] if x not in dropped)
    )
    out = {k: v for k, v in own.items() if k not in ("v", "unsettled")}
    if delta.counts is not None:
        stored_counts = out.get("counts")
        kept = stored_counts if isinstance(stored_counts, dict) else {}
        out["counts"] = {**kept, **{k: int(v) for k, v in delta.counts.items()}}
    if delta.pass_at is not None:
        out["pass_at"] = utc_instant(delta.pass_at).isoformat()
    if delta.more is not None:
        out["more"] = delta.more
    if delta.blocked is not None:
        out["blocked"] = list(delta.blocked)
    if delta.swept_add or delta.swept_drop:
        swept = [r for r in _strings(out.get("swept_rules")) if r not in delta.swept_drop]
        out["swept_rules"] = list(dict.fromkeys([*swept, *delta.swept_add]))
    if delta.cursor_set or delta.cursor_drop:
        cursor = {k: v for k, v in sweep_cursors_of(out).items() if k not in delta.cursor_drop}
        out["sweep_cursor"] = {**cursor, **delta.cursor_set}
    if delta.rule_removed_add:
        removed = out.get("rule_removed")
        counted: dict[str, Any] = removed if isinstance(removed, dict) else {}
        counted = {k: v for k, v in counted.items() if isinstance(v, int)}
        for rule, n in delta.rule_removed_add.items():
            counted[rule] = counted.get(rule, 0) + n
        out["rule_removed"] = counted
    for key, after in (
        ("retention_after", delta.retention_after),
        ("thread_after", delta.thread_after),
    ):
        if after is not None:
            out.pop(key, None)
            if after:
                out[key] = dict(after)
    owed = purge_owed(out)  # an entry that does not read leaves at any write
    for uri, rev in delta.owed_add.items():
        owed[uri] = max(rev, owed.get(uri, 0))
    for uri, rev in delta.owed_drop.items():
        if owed.get(uri, rev + 1) <= rev:
            del owed[uri]
    out.pop("purge_owed", None)
    if owed:
        out["purge_owed"] = owed
    return {"v": 1, **out, "unsettled": unsettled}


def counts_of(detail: Mapping[str, Any]) -> dict[str, int]:
    """The governance row's counts, each 0 when absent or not a count."""
    raw = detail.get("counts")
    raw = raw if isinstance(raw, dict) else {}
    return {
        k: v if isinstance(v := raw.get(k), int) and not isinstance(v, bool) else 0
        for k in COUNT_KEYS
    }


def retention_after_of(detail: Mapping[str, Any], version: int) -> tuple[datetime, str] | None:
    """Where the retention leg stopped, when it read under the controls `version`; None
    when the row holds none, or one of other controls."""
    return _after_of(detail.get("retention_after"), version)


def thread_after_of(detail: Mapping[str, Any], version: int) -> tuple[datetime, str] | None:
    """Where the thread leg stopped, as `retention_after_of` reads the retention leg's."""
    return _after_of(detail.get("thread_after"), version)


def _after_of(raw: Any, version: int) -> tuple[datetime, str] | None:
    if not isinstance(raw, dict) or raw.get("version") != version:
        return None
    try:
        at = datetime.fromisoformat(str(raw["time"]))
    except (KeyError, ValueError):
        return None
    uri = raw.get("uri")
    return (utc_instant(at), uri) if isinstance(uri, str) else None


def after_value(after: tuple[datetime, str], version: int) -> dict[str, Any]:
    """A leg's keyset (`retention_after`, `thread_after`) as a governance row stores it."""
    return {"time": utc_instant(after[0]).isoformat(), "uri": after[1], "version": version}


def epoch_after() -> tuple[datetime, str]:
    return _EPOCH, ""
