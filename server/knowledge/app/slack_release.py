"""What a released legal hold lets go of a `slack` source's documents
(docs/architecture/document-sources.md, "A Slack source"; docs/architecture/legal-holds.md,
"The release leg").

Registered at import for the release leg of `knowledge_source_governance`
(`hold_release.EVALUATOR_MODULES`):

- `store_deleted`: every record is removed. Each was written on two Slack answers that
  the message, thread or channel is gone, and Slack never brings one back.
- `channel_change`: a document kept while its channel was private or shared with another
  organisation is removed, unless the channel was read again after the change was seen
  (its `read_from` later than the entry's `stopped_at`): the Read again probe answers
  only for a public, unshared channel whose members were told again, so the document is
  kept and the next walk rewrites it. Without that proof it is removed: consent first.
- `optout`: a thread whose first message carried the opt-out reaction, or a channel-day
  whose every message was dropped (the first for the reaction), whose removal a hold
  deferred, is removed unless the source is still active and has since cleared the
  reaction; a removed source removes it (removing a source is no privacy removal, and an
  opted-out thread must not stay readable).
- `credential_revoked`: a document kept while the source's token stayed revoked past the
  admin-set period is removed while the clock that decided it still runs, or when the
  source is gone (the duty to delete outlives the source). Once that clock stopped (a
  rotation, a token that passed, a refusal with another word), it is kept (`cancel`),
  even when a newer clock runs: that one's purge hands the document again once it is due.
- `excluded_author`: a thread every message of which an author the source leaves out
  wrote (`exclude_authors`) is removed while the source's list still names every entry
  that left its messages out (the record's `rule_id`, `slack_domain.excluded_by`), and
  when the source is gone; once the list drops one of them the thread is kept (`cancel`),
  as the next pass writes it again. A thread the bot thread rule left out
  (`slack_domain.BOT_THREAD_MARK`) is removed while the rule is on and does not keep its
  channel, by its id or by the name the source's own sync state holds for it (a mirrored
  source's under its mirror), and kept (`cancel`) once either changes; the next pass
  decides it again. Until every live process runs the migration that stores the rule it
  stays deferred (`keep`): a build that copies such threads may still take the source's
  turns. The channel name prefixes count once every live process runs theirs, as the sync
  applies them, and while no channel map of that state can be read the thread stays
  deferred.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from dataclasses import replace
from datetime import datetime
from typing import Any

from server.core.ch import sequential_reads
from server.core.datetimes import as_aware_utc, parse_iso_aware
from server.core.instances import fleet_at_cached
from server.knowledge.app import document_state, hold_release, source_controls
from server.knowledge.app.hold_release import Verdict
from server.knowledge.domain import slack as slack_domain
from server.knowledge.domain.removals import Removal
from server.knowledge.domain.source_controls import (
    BOT_THREAD_PREFIXES_MIGRATION,
    BOT_THREADS_MIGRATION,
    BotThreads,
    ControlsUnreadable,
)
from server.knowledge.domain.sources import (
    KnowledgeSource,
    channel_items,
    json_object,
    slack_mirrored,
)
from server.knowledge.store import sources as sources_store

log = logging.getLogger(__name__)

_STILL_STOPPED = ("channel_private", "channel_external")


async def store_deleted(
    src: KnowledgeSource | None, removals: Sequence[Removal]
) -> dict[str, Verdict]:
    """Remove every record: Slack answered twice that each item is gone. No request."""
    return {r.removal_id: "remove" for r in removals}


async def channel_change(
    src: KnowledgeSource | None, removals: Sequence[Removal]
) -> dict[str, Verdict]:
    """Remove each record's document, or keep it (`cancel`) when its channel was read
    again after the change; `keep` (asked next pass) when the state cannot be read."""
    if src is None or not src.active or src.kind != "slack":
        return {r.removal_id: "remove" for r in removals}
    detail = await _sync_detail(src, "channel_change")
    if detail is None:
        return {r.removal_id: "keep" for r in removals}
    raw = detail.get("slack_channels")
    entries: dict[str, Any] = raw if isinstance(raw, dict) else {}
    items = {i["id"]: i for i in channel_items(src.items)}
    verdicts = {r.removal_id: _verdict(r, items, entries) for r in removals}
    return await _heads_checked(src, removals, verdicts)


def _verdict(r: Removal, items: dict[str, Any], entries: dict[str, Any]) -> Verdict:
    a = slack_domain.parse_address(r.source_uri)
    item = items.get(a.channel_id) if a is not None else None
    if a is None or item is None:
        return "remove"  # the channel left the source
    raw = entries.get(a.channel_id)
    entry = raw if isinstance(raw, dict) else {}
    read_from = str(item.get("read_from") or "")
    if entry.get("read_from") == read_from and entry.get("status") in _STILL_STOPPED:
        return "remove"  # still stopped
    again, stopped = parse_iso_aware(read_from), parse_iso_aware(entry.get("stopped_at"))
    if again is not None and stopped is not None and again > stopped:
        return "cancel"  # read again, and probed public and unshared, after the change
    return "remove"  # no proof: consent first


async def _heads_checked(
    src: KnowledgeSource, removals: Sequence[Removal], verdicts: dict[str, Verdict]
) -> dict[str, Verdict]:
    """A would-be cancel whose document is no longer live is removed instead; all of
    them are kept when the heads cannot be read."""
    cancels = [r for r in removals if verdicts[r.removal_id] == "cancel"]
    if not cancels:
        return verdicts
    try:
        heads = await document_state.head_facts(
            src.org, src.namespace, [r.source_uri for r in cancels]
        )
    except Exception as e:  # noqa: BLE001 — an unread head decides nothing; the leg asks again next pass
        log.warning("slack channel_change release: heads unread: %s", type(e).__name__)
        return {**verdicts, **{r.removal_id: "keep" for r in cancels}}
    for r in cancels:
        head = heads.get(r.source_uri)
        if head is None or head.deleted:
            verdicts[r.removal_id] = "remove"
    return verdicts


async def optout(src: KnowledgeSource | None, removals: Sequence[Removal]) -> dict[str, Verdict]:
    """Remove each record unless an active Slack source has since cleared its opt-out
    reaction (`cancel`: the next listing removes again once one is set); `keep` (asked
    next pass) when the controls cannot be read. No Slack request."""
    if src is None or not src.active or src.kind != "slack":
        return {r.removal_id: "remove" for r in removals}
    try:
        controls = await source_controls.controls_of(src)
    except ControlsUnreadable:
        return {r.removal_id: "keep" for r in removals}
    verdict: Verdict = "remove" if controls.optout_reaction else "cancel"
    return {r.removal_id: verdict for r in removals}


async def credential_revoked(
    src: KnowledgeSource | None, removals: Sequence[Removal]
) -> dict[str, Verdict]:
    """Remove each record while the source is gone or the revoked-token clock that wrote
    it still runs: one started no later than the record (`changed_at`). Keep each
    document (`cancel`) once that clock stopped, a newer one running or none; `keep`
    (asked next pass) when the sync state cannot be read. No Slack request."""
    if src is None or not src.active or src.kind != "slack":
        return {r.removal_id: "remove" for r in removals}
    detail = await _sync_detail(src, "credential_revoked")
    if detail is None:
        return {r.removal_id: "keep" for r in removals}
    since = parse_iso_aware(detail.get("revoked_since"))
    return {r.removal_id: _revoked_verdict(r, since) for r in removals}


def _revoked_verdict(r: Removal, since: datetime | None) -> Verdict:
    if since is None:
        return "cancel"  # the clock stopped
    written = as_aware_utc(r.changed_at)
    if written is not None and since > written:
        return "cancel"  # a newer clock: its purge hands the document again once due
    return "remove"


async def excluded_author(
    src: KnowledgeSource | None, removals: Sequence[Removal]
) -> dict[str, Verdict]:
    """Remove each record while an active Slack source's `exclude_authors` still names
    every entry that left the thread's messages out (the record's `rule_id`), so the
    next pass would leave it empty again, or for a thread the bot thread rule left out,
    while the rule is on and does not keep the thread's channel (`BotThreads.keeps_channel`,
    by the name the source's own sync state holds for it: a channel its map holds no name
    for matches no prefix); `cancel` once that no longer holds, as the next pass writes the
    thread again. `keep` (asked next pass) when the controls cannot be read, for a bot
    thread until every live process runs the migration that stores the rule, so a build
    that copies the thread and one that removes it never take turns, and for a bot thread
    under a rule with prefixes while no channel map of that state can be read
    (`_channel_names`). The prefixes count only once every live process runs their
    migration, as the sync applies them (`_bot_threads`). No Slack request."""
    if src is None or not src.active or src.kind != "slack":
        return {r.removal_id: "remove" for r in removals}
    try:
        controls = await source_controls.controls_of(src)
    except ControlsUnreadable:
        return {r.removal_id: "keep" for r in removals}
    listed = {slack_domain.excluded_mark(e) for e in controls.exclude_authors}
    rule = controls.bot_threads
    names: Mapping[str, str] | None = {}
    if any(slack_domain.BOT_THREAD_MARK in _named(r) for r in removals):
        rule_live = await fleet_at_cached(BOT_THREADS_MIGRATION)
        if rule.keep_channel_prefixes and not await fleet_at_cached(BOT_THREAD_PREFIXES_MIGRATION):
            rule = replace(rule, keep_channel_prefixes=())
        if rule_live and rule.exclude and rule.keep_channel_prefixes:
            names = await _channel_names(src)
    else:
        rule_live = True  # no record asks
    return {r.removal_id: _excluded_verdict(r, listed, rule, rule_live, names) for r in removals}


async def _sync_detail(
    src: KnowledgeSource, cause: str, *, mirror: str = ""
) -> dict[str, Any] | None:
    """The detail of the source's sync state in its namespace's row, or with `mirror` of
    its own state under that mirror and its id (`source_sync.mirror_state`), read at
    sequential consistency; None when the state cannot be read, which decides nothing
    (`cause` names the evaluator in the log)."""
    where, key = (mirror, src.source_id) if mirror else (src.namespace, src.name)
    try:
        with sequential_reads():
            states = await sources_store.read_states(src.org, where, {key: src.source_id})
    except Exception as e:  # noqa: BLE001 — an unread sync state decides nothing; the leg asks again next pass
        log.warning("slack %s release: sync state unread: %s", cause, type(e).__name__)
        return None
    return json_object((states.get(key) or {}).get("detail", ""))


async def _channel_names(src: KnowledgeSource) -> dict[str, str] | None:
    """{channel id: name} as the source's own sync state holds them, the names its last
    turn's channel lookups read: a mirrored source's under the mirror that holds its copies
    (`src.mirror`, which the release leg names), where its turns keep its channels, any
    other's in its namespace's row. None when that state cannot be read or holds no channel
    map, and for a mirrored source that names no mirror: no name is then known, and the
    records wait rather than match no prefix."""
    mirrored = slack_mirrored(src)
    if mirrored and not src.mirror:
        return None
    detail = await _sync_detail(src, "excluded_author", mirror=src.mirror if mirrored else "")
    raw = detail.get("slack_channels") if detail is not None else None
    if not isinstance(raw, dict):
        return None
    return {cid: str(e.get("name") or "") for cid, e in raw.items() if isinstance(e, dict)}


def _named(r: Removal) -> set[str]:
    """The entries a record's `rule_id` names (`slack_domain.excluded_by`)."""
    return set(filter(None, r.rule_id.split(",")))


def _excluded_verdict(
    r: Removal,
    listed: set[str],
    rule: BotThreads,
    rule_live: bool,
    names: Mapping[str, str] | None,
) -> Verdict:
    """`remove` while `listed` (the source's entries, each as `excluded_mark` records it)
    holds every entry the record names, the bot thread mark counting as listed while
    `rule` leaves out threads of the record's channel, named as `names` holds it; else
    `cancel`. A bot thread record is `keep` until the rule is live on every process
    (`rule_live`), and while the channel names it needs are unread (`names` None)."""
    named = _named(r)
    if slack_domain.BOT_THREAD_MARK in named:
        if not rule_live or names is None:
            return "keep"
        channel = slack_domain.channel_of(r.source_uri)
        if not rule.keeps_channel(channel, names.get(channel, "")):
            listed = listed | {slack_domain.BOT_THREAD_MARK}
    return "remove" if named and named <= listed else "cancel"


hold_release.register("slack", "store_deleted", store_deleted)
hold_release.register("slack", "channel_change", channel_change)
hold_release.register("slack", "optout", optout)
hold_release.register("slack", "credential_revoked", credential_revoked)
hold_release.register("slack", "excluded_author", excluded_author)


__all__ = ["channel_change", "credential_revoked", "excluded_author", "optout", "store_deleted"]
