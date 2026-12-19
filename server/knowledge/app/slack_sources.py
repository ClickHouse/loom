"""knowledge.source.* for a `slack` source: its add options and attestation, the probe
of its channels, the notice to their members, its config and channel answers, the
scopes its exclusion rules need, and `update`, which adds, removes and reads again
channels and sets the backfill window and the opt-out reaction.

A slack source reads named public channels through an internal app's bot token. Each
channel is read from when it was added (`read_from`, stamped here, never a caller's),
and the threads started `backfill_days` before, never before the source retention's
cut-off (the read floor). The person adding a channel, or widening the window, says the
members were told (`members_notified`) after posting the notice `notice_for` builds;
without that, a call checks the channels and answers the notice, writing nothing.

Every write of a slack source waits until each live process knows the kind
(`source_gates`): an older build's sync would run its folder turn on the row. The
notice names the source's retention and opt-out reaction from its controls; when those
cannot be read it is '', never a notice that leaves either out.
"""

from __future__ import annotations

import dataclasses
import logging
import math
from collections.abc import Iterable, Sequence
from datetime import datetime
from typing import TYPE_CHECKING, Any, NamedTuple

from server.clients import slack
from server.core.ch import sequential_reads
from server.core.datetimes import utc_now
from server.core.errors import (
    BackendUnavailableError,
    BadConfigError,
    OverloadedError,
    PreconditionFailedError,
    RuleUncheckableError,
    SourceReplacedError,
    ValidationError,
)
from server.core.ttl_cache import TtlCache
from server.knowledge.api.models_sources import (
    KnowledgeSourceAddInput,
    KnowledgeSourceChannel,
    KnowledgeSourceProbe,
    KnowledgeSourceUpdateInput,
    KnowledgeSourceUpdateOutput,
)
from server.knowledge.app import source_controls, source_gates, source_probes
from server.knowledge.app import sources as source_ops
from server.knowledge.domain import kinds
from server.knowledge.domain import slack as slack_domain
from server.knowledge.domain import sources as domain
from server.knowledge.domain.source_controls import (
    RETENTION_UNREADABLE,
    SOURCE_CONTROLS_MIGRATION,
    Controls,
    ControlsUnreadable,
    StoredControls,
    retention_cutoff,
)
from server.knowledge.domain.sources import (
    DEFAULT_BACKFILL_DAYS,
    MAX_BACKFILL_DAYS,
    MAX_SLACK_CHANNELS,
    KnowledgeSource,
)
from server.knowledge.store import sources as store
from server.memory.app.provenance import writer_actor

if TYPE_CHECKING:
    from server.knowledge.app.source_controls import GovernanceView
    from server.knowledge.domain.source_rules import Rule

log = logging.getLogger("loom.knowledge.sources")

MEMBERS_NOT_NOTIFIED = (
    "members_notified: true is required: post the notice (detail.notice) in each channel, "
    "then try again with members_notified true"
)
OPTOUT_NAME = "optout_reaction: an emoji name, such as no_entry_sign"
OPTOUT_SCOPE = (
    "optout_reaction: the token lacks reactions:read; add the scope, reinstall the app and "
    "rotate the credential"
)
# Why a channel cannot be added, by its status: what a refusal says of it.
_REFUSED_WORDS = {
    "channel_private": "Loom reads public channels only",
    "channel_external": "Loom does not read channels shared with another organisation",
    "not_in_channel": "invite the app to the channel, then try again",
    "channel_not_found": "no such channel in this workspace",
    "archived": "an archived channel has nothing new to read",
}
# A channel's status in the words a check's summary uses.
_STATUS_WORDS = {
    "ok": "readable",
    "channel_private": "private",
    "channel_external": "shared with another organisation",
    "archived": "archived",
    "not_in_channel": "the app is not in it",
    "channel_not_found": "deleted in Slack",
}
_NAMED = 10  # not a setting: channels one message names
# The sources whose lost config was logged by this process, by source id: once each.
_CONFIG_LOST: TtlCache[str, bool] = TtlCache(math.inf, name="slack.config_lost", maxsize=10_000)


def require_add_fields(input: KnowledgeSourceAddInput, kind: str) -> int:
    """The `backfill_days` a slack add reads with (DEFAULT_BACKFILL_DAYS unless given);
    0 for another kind, which takes neither of the slack options."""
    if kind != "slack":
        if input.backfill_days is not None or input.members_notified:
            raise BadConfigError("backfill_days and members_notified: a slack source's options")
        return 0
    if input.credential_mode != "shared":
        raise BadConfigError(
            "a slack source reads with a shared credential: an internal app's bot token"
        )
    return DEFAULT_BACKFILL_DAYS if input.backfill_days is None else input.backfill_days


async def require_attested(
    input: KnowledgeSourceAddInput, kind: str, backfill_days: int, *, retention_days: int = 0
) -> None:
    """A slack add that writes needs `members_notified`: BAD_CONFIG
    `members_not_notified` with the notice to post, before any Slack request. A dry run
    passes: it answers the notice itself. Another kind takes no attestation."""
    if kind != "slack" or input.dry_run or input.members_notified:
        return
    notice = await notice_for(
        input.org,
        input.namespace,
        backfill_days=backfill_days,
        mining=input.mine_decisions,
        retention_days=retention_days,
    )
    raise BadConfigError(MEMBERS_NOT_NOTIFIED, reason="members_not_notified", notice=notice)


async def require_rule_scopes(credential: str, rules: Sequence[Rule]) -> None:
    """A participant rule by email needs users:read and users:read.email, one by name
    users:read: RULE_UNCHECKABLE naming the first scope the token lacks, so no saved rule
    counts every thread unchecked. One auth.test; none for rules by Slack id."""
    need = slack_domain.rule_scopes(rules)
    if not need:
        return
    auth = await _auth(credential)
    if missing := [s for s in need if s not in auth.scopes]:
        raise RuleUncheckableError(
            f"This source cannot check people by {_by(rules)}: its Slack app lacks the "
            f"{missing[0]} scope. Add the scope, reinstall the app, then rotate the credential.",
            missing_scope=missing[0],
        )


def _by(rules: Sequence[Rule]) -> str:
    keys = {k.partition(":")[0] for r in rules if r.kind == "participant" for k in r.match_keys}
    return "email address" if "email" in keys else "name"


async def _auth(credential: str) -> slack.SlackAuth:
    """The token's auth.test, a refusal answered as a probe's (CREDENTIAL_REFUSED,
    SOURCE_UNREACHABLE)."""
    with source_ops._store_refusals():
        try:
            return await slack.auth_test(slack.parse_credential(credential))
        except slack.VendorError as e:
            raise source_probes._slack_refusal(e) from None


async def _title(org: str, namespace: str) -> str | None:
    """The namespace's title as a notice names it; None when it could not be read."""
    # Imported here: server.identity.app.namespace imports server.knowledge.app.sources.
    from server.identity.app.namespace import namespace_title

    try:
        return await namespace_title(org, namespace)
    except Exception as e:  # noqa: BLE001 — an unread title answers no notice, never a guessed one
        log.warning("slack notice of %s: the namespace title was not read: %s", namespace, e)
        return None


def _notice(
    title: str | None,
    *,
    backfill_days: int,
    mining: bool,
    retention_days: int = 0,
    optout_reaction: str = "",
) -> str:
    if title is None:
        return ""
    return slack_domain.notice_text(
        backfill_days=backfill_days,
        namespace_title=title,
        retention_days=retention_days,
        optout_reaction=optout_reaction,
        mining=mining,
    )


async def notice_for(
    org: str,
    namespace: str,
    *,
    backfill_days: int,
    mining: bool,
    retention_days: int = 0,
    optout_reaction: str = "",
) -> str:
    """The notice the person adding channels posts in each, for a source of `namespace`
    with these options; '' when a read it needs failed, so a client offers no
    attestation of a notice it could not show."""
    return _notice(
        await _title(org, namespace),
        backfill_days=backfill_days,
        mining=mining,
        retention_days=retention_days,
        optout_reaction=optout_reaction,
    )


async def _controls(src: KnowledgeSource) -> Controls | None:
    """The source's controls a notice names; None when they cannot be read."""
    try:
        return await source_controls.controls_of(src)
    except ControlsUnreadable:
        return None


def _source_notice(
    title: str | None, controls: Controls | None, *, backfill_days: int, mining: bool
) -> str:
    """A stored source's notice, with its retention and reaction; '' without its controls."""
    if controls is None:
        return ""
    return _notice(
        title,
        backfill_days=backfill_days,
        mining=mining,
        retention_days=controls.retention_days,
        optout_reaction=controls.optout_reaction,
    )


async def _attested_title(org: str, namespace: str, attested: bool) -> str | None:
    """The namespace title a notice names. A write the caller attests is refused, before
    it writes, when the title was not read: its audit row records which notice the
    members were shown, and an empty one names none."""
    title = await _title(org, namespace)
    if title is None and attested:
        raise BackendUnavailableError(
            "the namespace title was not read, so the notice to channel members could not be "
            "built and nothing was written; retry"
        )
    return title


def _label(channel: str, name: str) -> str:
    return f"#{name}" if name else channel


def _status(found: source_probes.Probe, channel: str) -> str:
    # The probe answers every channel it was given; one it did not is not found.
    return found.statuses.get(channel, "channel_not_found")


def require_channels_readable(found: source_probes.Probe, ids: Iterable[str]) -> None:
    """SOURCE_UNREACHABLE naming each of the channels `ids` that is not readable, with
    the first one's status as `reason`, every one in `channels` and the app's bot name,
    so a client can say whom to invite."""
    failing = [(i, found.names.get(i, ""), s) for i in ids if (s := _status(found, i)) != "ok"]
    if not failing:
        return
    words = "; ".join(
        f"{_label(i, name)}: {s}, {_REFUSED_WORDS.get(s, s)}" for i, name, s in failing[:_NAMED]
    )
    more = f"; and {len(failing) - _NAMED} more" if len(failing) > _NAMED else ""
    raise ValidationError(
        f"the source could not be listed: {words}{more}",
        code="SOURCE_UNREACHABLE",
        reason=failing[0][2],
        channels=[{"id": i, "name": name, "reason": s} for i, name, s in failing],
        bot_name=found.bot_name,
    )


async def probe_for_add(
    items: list[dict[str, Any]], backfill_days: int, credential: str
) -> tuple[KnowledgeSourceProbe, dict[str, Any], source_probes.Probe]:
    """Probe the token and every channel of a new source, refusing a channel that is not
    readable; the probe's answer, the config the source stores and the probe."""
    with source_ops._store_refusals():
        found = await source_probes.probe("slack", {}, credential, items=items)
    require_channels_readable(found, [i["id"] for i in items])
    config = {"backfill_days": backfill_days, "team_id": found.found_config["team_id"]}
    return source_ops._probe_answer(found, len(items), len(items)), config, found


async def add_answer(
    input: KnowledgeSourceAddInput,
    src: KnowledgeSource,
    probe: KnowledgeSourceProbe,
    initial: dict[str, Any],
    backfill_days: int,
    *,
    retention_days: int = 0,
) -> dict[str, Any]:
    """What an add answers of a slack source beside every kind's fields: its channels
    (a dry run's as probed), `backfill_days` and the notice, with the retention the add
    sets; {} for another kind."""
    if src.kind != "slack":
        return {}
    # A real add carries the attestation: `require_attested` refused one without it.
    title = await _attested_title(input.org, input.namespace, not input.dry_run)
    notice = _notice(
        title,
        backfill_days=backfill_days,
        mining=input.mine_decisions,
        retention_days=retention_days,
    )
    channels = (
        probe.channels
        if input.dry_run
        else channels_answer(
            src, initial, backfill_days=backfill_days, retention_days=retention_days
        )
    )
    return {"channels": channels, "backfill_days": backfill_days, "notice": notice}


def stamp(items: list[dict[str, Any]], now: datetime) -> list[dict[str, Any]]:
    """Channel items as stored: each read from `now`, ISO UTC to the second. A caller's
    `read_from` is never kept."""
    at = slack_domain.iso_second(now)
    return [{"type": "channel", "id": i["id"], "read_from": at} for i in items]


def initial_state(
    items: list[dict[str, Any]], found: source_probes.Probe, config: dict[str, Any]
) -> dict[str, Any]:
    """The sync-state keys an add writes for its stamped channels `items`: an entry per
    channel with the name the probe read, and the copy of the config."""
    return {"slack_channels": _entries(items, found), "slack_config": config_copy(config)}


def config_copy(config: dict[str, Any]) -> dict[str, Any]:
    """The copy of a source's config its sync state keeps (`slack_config`), which an older
    build's rewrite of the row does not touch."""
    return {"team_id": str(config.get("team_id") or ""), "backfill_days": config["backfill_days"]}


def _entries(items: list[dict[str, Any]], found: source_probes.Probe) -> dict[str, Any]:
    return {
        i["id"]: slack_domain.channel_entry(
            read_from=i["read_from"], name=found.names.get(i["id"], "")
        )
        for i in items
    }


def _read_again(
    items: list[dict[str, Any]], found: source_probes.Probe, prior: dict[str, Any]
) -> dict[str, Any]:
    """The entries of channels read again: started over from their new `read_from`, as
    the next turn would start them, keeping when each was last seen stopped."""
    out = {}
    for i in items:
        prev = prior.get(i["id"])
        entry = slack_domain.channel_entry(prev if isinstance(prev, dict) else None)
        out[i["id"]] = slack_domain.channel_entry(
            read_from=i["read_from"],
            name=found.names.get(i["id"], "") or entry["name"],
            stopped_at=entry["stopped_at"],
        )
    return out


def _backfill(value: Any) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool) and 0 <= value <= MAX_BACKFILL_DAYS:
        return value
    return None


def config_of(src: KnowledgeSource, detail: dict[str, Any]) -> dict[str, Any]:
    """A slack source's `backfill_days` and, when known, `team_id`: the row's values,
    else the copy in its sync state (`slack_config`), which an older build's rewrite of
    the row does not touch. A `backfill_days` neither holds is 0, never the default: the
    members were told of a window Loom no longer knows, so nothing before each
    channel's `read_from` is read."""
    copy = detail.get("slack_config")
    places = [src.config, copy if isinstance(copy, dict) else {}]
    backfill = next(
        (b for p in places if (b := _backfill(p.get("backfill_days"))) is not None), None
    )
    team = next((t for p in places if isinstance(t := p.get("team_id"), str) and t), "")
    if backfill is None:
        backfill = 0
        if src.source_id not in _CONFIG_LOST:
            _CONFIG_LOST.put(src.source_id, True)
            log.warning(
                "slack source %s/%s: backfill_days unknown (row and sync-state copy lost); "
                "reading from each channel's read_from",
                src.namespace,
                src.name,
            )
    config: dict[str, Any] = {"backfill_days": backfill}
    if team:
        config["team_id"] = team
    return config


def channels_answer(
    src: KnowledgeSource, detail: dict[str, Any], *, backfill_days: int, retention_days: int
) -> list[KnowledgeSourceChannel]:
    """The source's channels in item order, each with its read floor, and the name, status
    and last completed walk of its sync entry while that entry is the item's (the same
    `read_from`), else its name and `ok`."""
    entries = _stored_entries(detail)
    cutoff = retention_cutoff(retention_days, utc_now())
    answer = []
    for item in src.items:
        channel, read_from = str(item.get("id") or ""), str(item.get("read_from") or "")
        entry, current = _entry_of(entries, item)
        floor = slack_domain.channel_floor(read_from, backfill_days, cutoff)
        seen = slack_domain.parse_ts(entry["oldest_seen"]) if current else None
        beyond = entry["beyond_api_window"] if current else ""
        answer.append(
            KnowledgeSourceChannel(
                id=channel,
                name=entry["name"],
                status=_shown_status(entry, current),
                read_from=read_from,
                read_floor=floor.isoformat() if floor is not None else "",
                oldest_seen=slack_domain.utc_day(seen).isoformat() if seen is not None else "",
                beyond_api_window=int(beyond) if beyond.isdecimal() else 0,
            )
        )
    return answer


def _stored_entries(detail: dict[str, Any]) -> dict[str, Any]:
    stored = detail.get("slack_channels")
    return stored if isinstance(stored, dict) else {}


def _entry_of(entries: dict[str, Any], item: dict[str, Any]) -> tuple[dict[str, str], bool]:
    """A channel item's sync entry, defaults filled, and whether it is the item's (made for
    the same `read_from`): another one shows only its name."""
    raw = entries.get(str(item.get("id") or ""))
    entry = slack_domain.channel_entry(raw if isinstance(raw, dict) else None)
    return entry, entry["read_from"] == str(item.get("read_from") or "")


def _shown_status(entry: dict[str, str], current: bool) -> str:
    """The status a channel shows: its entry's while that entry is the item's, else `ok`."""
    status = entry["status"] if current else "ok"
    return status if status in slack_domain.CHANNEL_STATUSES else "ok"


def check_summary(found: source_probes.Probe) -> str:
    """A check's line: how many channels are readable, and why the first others are
    not, in words."""
    n = len(found.statuses)
    unread = [(i, s) for i, s in found.statuses.items() if s != "ok"]
    channels = "1 channel" if n == 1 else f"{n} channels"
    if not unread:
        return f"{channels}, all readable"
    named = "; ".join(
        f"#{found.names.get(i) or i}: {_STATUS_WORDS.get(s, s)}" for i, s in unread[:_NAMED]
    )
    more = f"; and {len(unread) - _NAMED} more" if len(unread) > _NAMED else ""
    return f"{channels}, {n - len(unread)} readable; {named}{more}"


async def listed(
    src: KnowledgeSource,
    state: dict[str, str] | None,
    titles: dict[str, str | None],
    view: GovernanceView | None,
) -> dict[str, Any]:
    """`channels`, `backfill_days`, `read_floor_days` and `notice` of a slack source as
    list and inspect answer them to a caller shown its items; {} for another kind.
    `titles` keeps the namespace titles one answer read, so a page reads each once;
    `view` is the source's governance as the answer read it (its retention and
    reaction): the notice is '' without it or when its controls did not decode, and the
    read floor is the window alone."""
    if src.kind != "slack":
        return {}
    detail = domain.json_object((state or {}).get("detail", ""))
    backfill = config_of(src, detail)["backfill_days"]
    if src.namespace not in titles:
        titles[src.namespace] = await _title(src.org, src.namespace)
    notice, retention = "", 0
    if view is not None and not view.controls_unreadable:
        retention = view.retention_days
        notice = _notice(
            titles[src.namespace],
            backfill_days=backfill,
            mining=domain.mines(src),
            retention_days=retention,
            optout_reaction=view.optout_reaction,
        )
    return {
        "channels": channels_answer(src, detail, backfill_days=backfill, retention_days=retention),
        "backfill_days": backfill,
        "read_floor_days": slack_domain.read_floor_days(backfill, retention),
        "notice": notice,
    }


class _Change(NamedTuple):
    """An update's change of a slack source, checked and its new and read-again channels
    probed before the lease."""

    new: list[dict[str, Any]]
    # The held channels to read again from now.
    again: list[str]
    # Whether it names a channel to add, held or not, or to read again: without the
    # attestation it is the update's check, which writes nothing.
    adds: bool
    removed: list[dict[str, Any]]
    kept: list[dict[str, Any]]
    repo: str | None
    config: dict[str, Any]
    found: source_probes.Probe | None
    probe: KnowledgeSourceProbe
    # The kind options the update sets, parsed; the write lays them over the stored ones.
    options: dict[str, Any]
    # The source's sync-state detail as the change read it.
    detail: dict[str, Any]
    # The source's controls, read once for the floors a wider window moves and the notice
    # a check answers; None when unreadable, and left unread when the update neither
    # widens the window nor may answer the notice.
    controls: Controls | None
    # The backfill window before the update, and whether the new one moves a channel's
    # read floor down: the write then asks for a full pass.
    held_backfill: int
    deepens: bool

    @property
    def backfill(self) -> int:
        """The backfill window after the update."""
        days: int = self.config["backfill_days"]
        return days

    @property
    def backfill_changed(self) -> bool:
        return self.backfill != self.held_backfill

    @property
    def widens(self) -> bool:
        """Whether it sets a wider window. The notice names the window, so without the
        attestation the update is a check, even while a shorter retention bounds every
        channel's reading."""
        return self.backfill > self.held_backfill


async def _change(
    src: KnowledgeSource,
    input: KnowledgeSourceUpdateInput,
    added: list[dict[str, Any]],
    options: dict[str, Any],
) -> _Change:
    """What `input` changes of `src`, `added` its channels to add and `options` its kind
    options, parsed: refused before any probe when it cannot be made, and every added
    channel probed and found readable."""
    if input.include is not None:
        raise BadConfigError("include: not an option of a slack source")
    removed = source_ops._items_of("slack", input.remove_items, input.remove_links, "remove_")
    held = {i["id"]: i for i in src.items}
    gone = {i["id"] for i in removed}
    both = [i["id"] for i in added if i["id"] in gone]
    if both:
        raise BadConfigError(f"a channel both added and removed: {both[0]}")
    absent = [i["id"] for i in removed if i["id"] not in held]
    if absent:
        raise BadConfigError(f"not a channel of the source: {absent[0]}")
    again = domain.channel_ids(input.read_again)
    if unknown := [i for i in again if i not in held]:
        raise BadConfigError(f"read_again: {unknown[0]} is not a channel of this source")
    if both := [i for i in again if i in gone]:
        raise BadConfigError(f"read_again: {both[0]} is also removed by this call")
    # A held channel sent again changes nothing.
    new = [i for i in added if i["id"] not in held]
    switches = (
        input.mine_decisions,
        input.repo,
        input.optout_reaction,
        input.kind_options,
        input.backfill_days,
    )
    if not (new or removed or again) and all(v is None for v in switches):
        raise BadConfigError(
            "name a channel to add, remove or read again, optout_reaction, mine_decisions, "
            "repo, backfill_days or a kind option"
        )
    await source_ops._require_source_namespace(src.org, src.namespace)
    await source_ops._require_no_erasure(src.org, src.namespace)
    repo = await source_ops._source_repo(src.org, input.repo) if input.repo is not None else None
    kept = [i for i in src.items if i["id"] not in gone]
    if not kept and not new:
        raise BadConfigError("that removes every channel; knowledge.source.remove ends a source")
    if len(kept) + len(new) > MAX_SLACK_CHANNELS:
        raise BadConfigError(f"at most {MAX_SLACK_CHANNELS} channels for a slack source")
    detail = domain.json_object((await source_ops._read_state(src)).get("detail", ""))
    config = config_of(src, detail)
    held_days: int = config["backfill_days"]
    days = held_days if input.backfill_days is None else input.backfill_days
    # Each channel keeps its read_from: a new window moves its floor by the difference.
    config["backfill_days"] = days
    checks = input.members_notified is not True and bool(added or again)
    controls = await _controls(src) if days > held_days or checks else None
    change = _Change(
        new=new,
        again=again,
        adds=bool(added),
        removed=[held[i["id"]] for i in removed],
        kept=kept,
        repo=repo,
        config=config,
        found=None,
        probe=KnowledgeSourceProbe(),
        options=options,
        detail=detail,
        controls=controls,
        held_backfill=held_days,
        deepens=_deepens(kept, held_days, days, controls),
    )
    if not new and not again:
        return change
    probed = new + [{"type": "channel", "id": i} for i in again]
    credential = source_ops._stored_credential(src)
    with source_ops._store_refusals():
        found = await source_probes.probe("slack", config, credential, items=probed)
    require_channels_readable(found, [i["id"] for i in probed])
    probe = source_ops._probe_answer(found, len(probed), len(probed))
    return change._replace(adds=True, found=found, probe=probe)


def _deepens(items: list[dict[str, Any]], held: int, days: int, controls: Controls | None) -> bool:
    """Whether a window of `days` moves the read floor (`channel_floor`) of one of `items`
    below where `held` put it: a wider one does, unless the retention's cut-off holds
    each floor under both windows. Unreadable controls count as no retention."""
    if days <= held:
        return False
    cutoff = controls.cutoff(utc_now()) if controls is not None else None
    floor = slack_domain.channel_floor
    starts = (str(i.get("read_from") or "") for i in items)
    return any(floor(start, days, cutoff) != floor(start, held, cutoff) for start in starts)


async def _require_attested_update(
    src: KnowledgeSource, input: KnowledgeSourceUpdateInput, change: _Change
) -> None:
    """An update naming channels to add or read again, or widening the backfill window,
    needs `members_notified` true: without it, BAD_CONFIG `members_not_notified` with the
    notice to post (with the new window) and the channels to post it in: each such channel
    as probed, and with a wider window every kept channel being read. One whose channels
    are all held is refused alike, so the check never writes the removals or switches sent
    with it."""
    if not (change.adds or change.widens) or input.members_notified is True:
        return
    mining = domain.mines(src) if input.mine_decisions is None else input.mine_decisions
    notice = _source_notice(
        await _title(src.org, src.namespace),
        change.controls,
        backfill_days=change.backfill,
        mining=mining,
    )
    channels = [{"id": c.id, "name": c.name, "status": c.status} for c in change.probe.channels]
    if change.widens:
        # A wider window reads further back in every kept channel: its members are told too.
        named = {c["id"] for c in channels}
        entries = _stored_entries(change.detail)
        reading = []
        for item in change.kept:
            entry, current = _entry_of(entries, item)
            if item["id"] not in named and _shown_status(entry, current) == "ok":
                reading.append({"id": item["id"], "name": entry["name"], "status": "ok"})
        channels = reading + channels
    raise BadConfigError(
        MEMBERS_NOT_NOTIFIED, reason="members_not_notified", notice=notice, channels=channels
    )


def optout_asked(input: KnowledgeSourceUpdateInput) -> str | None:
    """The opt-out reaction an update sets, as stored ('' clears it); None when it sends
    none. BAD_CONFIG for a name that is not an emoji's."""
    if input.optout_reaction is None:
        return None
    name = slack_domain.optout_name(input.optout_reaction)
    if name and not slack_domain.valid_optout(name):
        raise BadConfigError(OPTOUT_NAME, reason="optout_reaction")
    return name


async def _optout_change(
    src: KnowledgeSource, input: KnowledgeSourceUpdateInput, name: str
) -> bool:
    """Whether the update writes `name`, refused before the lease: unreadable controls;
    a new non-empty name without `confirm` = the source's name (CONFIRM_REQUIRED, with the
    source's document count: Loom cannot count the threads that carry the reaction before
    it reads Slack); a token without reactions:read. Clearing needs neither."""
    stored = (await _stored_controls(src)).controls
    if name == stored.optout_reaction:
        return False
    if not name:
        return True
    if domain.normalize_name(input.confirm) != domain.normalize_name(src.name):
        documents = await store.count_documents(src.org, *domain.home(src))
        raise ValidationError(
            _optout_confirm_message(name, documents), code="CONFIRM_REQUIRED", documents=documents
        )
    auth = await _auth(source_ops._stored_credential(src))
    if "reactions:read" not in auth.scopes:
        raise BadConfigError(OPTOUT_SCOPE, reason="scope_missing", scope="reactions:read")
    return True


def _optout_confirm_message(name: str, documents: int) -> str:
    return (
        f"Setting an opt-out reaction removes from Loom every stored thread whose first "
        f"message carries :{name}:, and every unthreaded message that carries it, the next "
        f"time Loom reads its channel (within a day). This source holds {documents:,} "
        "documents. Loom cannot count the ones that carry the reaction before it reads "
        "Slack. Send confirm with the source name to set it."
    )


async def _stored_controls(src: KnowledgeSource) -> StoredControls:
    """The source's stored controls; unreadable ones refuse the reaction, retryable."""
    try:
        return await source_controls.stored_controls(src)
    except ControlsUnreadable:
        raise PreconditionFailedError(
            "Loom couldn't read this source's controls: save its retention again with "
            "knowledge.source.set_retention, then set its opt-out reaction.",
            reason=RETENTION_UNREADABLE,
        ) from None


async def _write_optout(fresh: KnowledgeSource, stored: StoredControls, name: str) -> None:
    """Write the reaction into the source's controls as `stored` (read under the sources
    lease the caller holds) has them, its retention and scope carried forward."""
    if stored.controls.optout_reaction != name:
        await source_controls.write_controls(
            fresh,
            dataclasses.replace(stored.controls, optout_reaction=name),
            actor=writer_actor(),
            raw_scope=stored.raw_scope,
        )


async def _write(
    src: KnowledgeSource,
    input: KnowledgeSourceUpdateInput,
    change: _Change,
    items: list[dict[str, Any]],
    stamped: list[dict[str, Any]],
    optout: str | None,
) -> tuple[KnowledgeSource, dict[str, Any]]:
    """Store the change under the sources lease; the source as updated and its sync
    state's detail. Added channels start with their entries and a sync request; a
    channel read again keeps its entry, which its new `read_from` makes the next turn
    start over (keeping when it was last seen stopped). A new opt-out reaction (`optout`,
    None when unchanged) asks for a turn too, so stored threads that carry it leave. A new
    backfill window writes its config copy, and asks for a full pass when it moves a
    channel's read floor down."""
    async with source_ops.sources_lease(src.org, src.namespace):
        # The probe ran outside the lease: what it checked holds only for the source as
        # it was read, so a source another change moved meanwhile is retried.
        with sequential_reads():
            fresh = await source_ops._source_or_404(src.org, src.namespace, src.name)
            await source_ops._require_source_namespace(src.org, src.namespace)
            await source_ops._require_no_erasure(src.org, src.namespace)
        if fresh.source_id != src.source_id:
            raise SourceReplacedError(
                f"source {src.name!r} was removed and added again while its new items were "
                "probed; update the current source"
            )
        if source_ops._moved(fresh, src):
            raise OverloadedError("the source changed during the probe; retry", retry_after_s=1)
        # Read before any write, so controls turned unreadable refuse with nothing written.
        controls = await _stored_controls(fresh) if optout is not None else None
        # The config is written back whole: a row an older build rewrote lost it.
        updated = dataclasses.replace(fresh, items=items, config={**fresh.config, **change.config})
        if input.mine_decisions is not None:
            updated = dataclasses.replace(updated, mine_decisions=input.mine_decisions)
        if change.repo is not None:
            updated = dataclasses.replace(updated, repo=change.repo)
        if change.options:
            # Set on the options as they are now, as a switch is.
            options = {**fresh.kind_options, **change.options}
            updated = dataclasses.replace(updated, kind_options=options)
        columns = ("items", "config", "mine_decisions", "repo", "kind_options")
        if any(getattr(updated, c) != getattr(fresh, c) for c in columns):
            # A slack source's credential never moves column: every other one is carried.
            await store.insert_source(updated)
        if optout is not None and controls is not None:
            await _write_optout(fresh, controls, optout)
        state = await source_ops._read_state(updated)
        detail = domain.json_object(state.get("detail", ""))
        keys: dict[str, Any] = {}
        if change.found is not None:
            stored = detail.get("slack_channels")
            prior = stored if isinstance(stored, dict) else {}
            again = [i for i in items if i["id"] in change.again]
            keys["slack_channels"] = {
                **prior,
                **_entries(stamped, change.found),
                **_read_again(again, change.found, prior),
            }
            detail["slack_channels"] = keys["slack_channels"]
        if change.backfill_changed:
            keys["slack_config"] = config_copy(updated.config)
        asked = change.found is not None or bool(optout) or change.deepens
        if asked:
            # A full pass when a floor moved down: each channel's walk lists down to it. A
            # full request that waits stays full.
            full = change.deepens or source_ops._full_request_waiting(state)
            keys |= source_ops._asked(full=full)
        if keys:
            await source_ops._update_state(updated, state, keys)
        if asked:
            await source_ops.start_soon(updated, state)
    return updated, detail


async def update(
    src: KnowledgeSource, input: KnowledgeSourceUpdateInput
) -> KnowledgeSourceUpdateOutput:
    """Add, remove and read again a slack source's channels, set its switches, its backfill
    window and its opt-out reaction. Every refusal runs and every added or read-again
    channel is found readable before the attestation is asked: without
    `members_notified` true, an update naming channels to add or read again, or widening
    the window, answers the notice and writes nothing."""
    name = optout_asked(input)
    sent = source_ops.sent_options(input.kind_options)
    # Refused before the gate; only the sent keys, which the write lays over the stored ones.
    options = kinds.parse_kind_options("slack", sent, prior={})
    # The shapes the call writes: the channels it adds, the options it sends and the window.
    added = source_ops._items_of("slack", input.add_items, input.add_links, "add_")
    config = src.config
    if input.backfill_days is not None:
        config = {**config, "backfill_days": input.backfill_days}
    gate = source_gates.gate_of("slack", [*src.items, *added], sent, config)
    controls = SOURCE_CONTROLS_MIGRATION if name is not None else 0
    await source_gates.require_fleet(max(gate, controls))
    change = await _change(src, input, added, options)
    await _require_attested_update(src, input, change)
    optout = name if name is not None and await _optout_change(src, input, name) else None
    title = await _attested_title(src.org, src.namespace, input.members_notified is True)
    now = utc_now()
    stamped = stamp(change.new, now)
    at = slack_domain.iso_second(now)
    items = [{**i, "read_from": at} if i["id"] in change.again else i for i in change.kept]
    items += stamped
    updated, detail = await _write(src, input, change, items, stamped, optout)
    # The notice as it reads now, so a client can tell when the update changed it.
    in_force = await _controls(updated)
    backfill = change.backfill
    notice = _source_notice(title, in_force, backfill_days=backfill, mining=domain.mines(updated))
    retention = in_force.retention_days if in_force is not None else 0
    return KnowledgeSourceUpdateOutput(
        name=updated.name,
        items=updated.items,
        include=[],
        config={},
        added=stamped,
        removed=change.removed,
        probe=change.probe,
        repo=updated.repo,
        **source_ops.options_shown(updated),
        channels=channels_answer(updated, detail, backfill_days=backfill, retention_days=retention),
        backfill_days=backfill,
        read_floor_days=slack_domain.read_floor_days(backfill, retention),
        notice=notice,
        optout_reaction=optout,
    )


__all__ = [
    "MEMBERS_NOT_NOTIFIED",
    "OPTOUT_NAME",
    "OPTOUT_SCOPE",
    "add_answer",
    "channels_answer",
    "check_summary",
    "config_copy",
    "config_of",
    "initial_state",
    "listed",
    "notice_for",
    "optout_asked",
    "probe_for_add",
    "require_add_fields",
    "require_attested",
    "require_channels_readable",
    "require_rule_scopes",
    "stamp",
    "update",
]
