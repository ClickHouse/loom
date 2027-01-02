"""knowledge.source.* for a `slack` source: its add options and attestation, the probe
of its channels, the notice to their members, its config and channel answers, the
scopes its exclusion rules need, and `update`, which adds, removes and reads again
channels, sets the follow item, the backfill window and the opt-out reaction, and
confirms the notice of the follow item's waiting channels.

A slack source reads named public channels through an internal app's bot token. Each
channel is read from when it was added (`read_from`, stamped here, never a caller's),
and the threads started `backfill_days` before, never before the source retention's
cut-off (the read floor). The person adding a channel, or widening the window, says the
members were told (`members_notified`) after posting the notice `notice_for` builds;
without that, a call checks the channels and answers the notice, writing nothing. A
follow item reads the joined public channels its patterns match: each waits for its
notice until a person confirms it was posted there (`confirm_channels`, with
`members_notified`), and is read from that confirmation, so adding or changing the item
needs no attestation. A propose item offers the workspace's public channels its patterns
match, joining and reading none: an admin confirms each the same way, and it is read from
that confirmation once a person adds the app to it.

Each read channel records whether the notice its members were last told named decision
mining (`mining_notice`). Turning a source's mining on leaves every read channel whose
notice did not name it read and unmined until an admin confirms, the same way, a notice
that names it (`mining_pending_notice`); its documents wait in the decision mining
worker (`mining.notice_hold`).

A source of private channels (`private_channels`, behind
`knowledge_slack_private_channels_enabled`) goes only to a restricted namespace, never
beside a public source of the same workspace (`require_private_allowed`,
`require_one_audience`). Its access is fixed when it is added: `members` keeps each copy
in the namespace's mirror for the channel's current members, with its channels' sync
state there too (`state_of`); `namespace` shows the copies to every reader of the
namespace, which a person attests (`audience_attested`). Its notice names who can find
the copies.

Every write of a slack source waits until each live process knows the kind
(`source_gates`): an older build's sync would run its folder turn on the row. The
notice names the source's retention and opt-out reaction from its controls; when those
cannot be read it is '', never a notice that leaves either out.
"""

from __future__ import annotations

import dataclasses
import logging
import math
from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime
from typing import TYPE_CHECKING, Any, NamedTuple

from server.auth.directory import ClassificationUnavailable
from server.clients import slack
from server.core.ch import sequential_reads
from server.core.datetimes import utc_now
from server.core.diagnostics import private_work
from server.core.errors import (
    BackendUnavailableError,
    BadConfigError,
    OverloadedError,
    PreconditionFailedError,
    RuleUncheckableError,
    SourceReplacedError,
    ValidationError,
)
from server.core.listed_names import quoted_name
from server.core.ttl_cache import TtlCache
from server.identity.app import namespace_classification, registration
from server.knowledge.api.models_sources import (
    KnowledgeSourceAddInput,
    KnowledgeSourceChannel,
    KnowledgeSourceFollow,
    KnowledgeSourceProbe,
    KnowledgeSourcePropose,
    KnowledgeSourceUpdateInput,
    KnowledgeSourceUpdateOutput,
)
from server.knowledge.app import (
    collection_wide_ack,
    mirrors,
    source_controls,
    source_gates,
    source_items_view,
    source_notices,
    source_passes,
    source_probes,
)
from server.knowledge.app import source_sync as sync
from server.knowledge.app import sources as source_ops
from server.knowledge.domain import kinds, slack_follow
from server.knowledge.domain import slack as slack_domain
from server.knowledge.domain import sources as domain
from server.knowledge.domain.mining import mines, served_mines, switch_in_controls
from server.knowledge.domain.source_controls import (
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
    PRIVATE_CHANNEL_ID_RE,
    SLACK_CHANNEL_ID_RE,
    SLACK_FOLLOW_MIGRATION,
    SLACK_MINING_NOTICE_MIGRATION,
    SLACK_NAME_RULES_MIGRATION,
    SLACK_PRIVATE_MIGRATION,
    KnowledgeSource,
    channel_items,
    follow_item,
    propose_item,
    single_item,
)
from server.knowledge.store import sources as store
from server.memory.app.provenance import writer_actor
from server.observability import degradations
from server.settings import settings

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
PRIVATE_OFF = (
    "private channels are off on this deployment: an operator sets "
    "knowledge_slack_private_channels_enabled"
)
ACCESS_FIXED = "a source's access is set when it is added; add a new source for another access"
# Why a channel cannot be added, by its status: what a refusal says of it.
_REFUSED_WORDS = {
    "channel_private": "Loom reads public channels only",
    "channel_public": "this source reads private channels only",
    "not_a_channel": "a group direct message is never read",
    "channel_external": "Loom does not read channels shared with another organisation",
    "not_in_channel": "invite the app to the channel, then try again",
    "channel_not_found": "no such channel in this workspace",
    "archived": "an archived channel has nothing new to read",
}
# A channel's status in the words a check's summary uses.
_STATUS_WORDS = {
    "ok": "readable",
    "channel_private": "private",
    "channel_public": "public",
    "not_a_channel": "a group direct message",
    "channel_external": "shared with another organisation",
    "archived": "archived",
    "not_in_channel": "the app is not in it",
    "channel_not_found": "deleted in Slack",
}
_NAMED = 10  # not a setting: channels one message names
# The follow fields of a channel neither the follow nor the propose item found: none shows.
_NOT_FOLLOWED: dict[str, str] = dict.fromkeys(
    ("follow", "followed_since", "pending_since", "confirmed_at", "proposed_since"), ""
)
# The next step of an offered channel an admin confirmed: a person adds the app, since
# nothing joins a channel; with the app's handle once a sync pass read it. One the app is
# already in is read at the next sync pass when a place under the follow limit is free,
# and waits for a place once a sync pass found none.
ADD_THE_APP = "add the app to the channel"
READ_AT_NEXT_SYNC = (
    "the app is in it: the next sync pass reads it if the follow limit leaves a place"
)
WAITS_FOR_A_PLACE = (
    "the app is in it: read once the follow limit (knowledge_source_follow_max_channels) "
    "leaves a place"
)
CONFIRM_ALONE = "confirm_channels goes alone: send the other changes in their own call"
# An update that turned mining on, to the admin, when read channels wait for the notice.
MINING_NOTICE_HINT = (
    "Post this notice in each listed channel, then confirm them; until then they sync "
    "without being mined."
)
NOTICE_CHANGED = "the source's notice changed; post the new notice, then confirm"
# The sources whose lost config was logged by this process, by source id: once each.
_CONFIG_LOST: TtlCache[str, bool] = TtlCache(math.inf, name="slack.config_lost", maxsize=10_000)


def require_add_fields(input: KnowledgeSourceAddInput, kind: str) -> int:
    """The `backfill_days` a slack add reads with (DEFAULT_BACKFILL_DAYS unless given);
    0 for another kind, which takes neither of the slack options."""
    if kind != "slack":
        if input.backfill_days is not None or input.members_notified:
            raise BadConfigError(
                "a recording source takes backfill_days and participants_notified in config"
                if kind == "recording"
                else "backfill_days and members_notified: a slack source's options"
            )
        return 0
    if input.credential_mode != "shared":
        raise BadConfigError(
            "a slack source reads with a shared credential: an internal app's bot token"
        )
    return DEFAULT_BACKFILL_DAYS if input.backfill_days is None else input.backfill_days


async def require_attested(
    input: KnowledgeSourceAddInput,
    kind: str,
    backfill_days: int,
    items: list[dict[str, Any]],
    *,
    mining: bool,
    retention_days: int = 0,
) -> None:
    """A slack add that writes a channel item needs `members_notified`: BAD_CONFIG
    `members_not_notified` with the notice to post, naming decision mining when the new
    source mines (`mining`), before any Slack request. A dry run passes: it answers the
    notice itself. A follow item reads nothing before each channel's notice is confirmed,
    so it asks none. Another kind takes no attestation."""
    if kind != "slack" or input.dry_run or input.members_notified or not channel_items(items):
        return
    notice = await notice_for(
        input.org,
        input.namespace,
        backfill_days=backfill_days,
        mining=mining,
        retention_days=retention_days,
        audience=audience_of(source_ops.sent_options(input.kind_options)),
    )
    raise source_notices.notice_required(
        notice, message=MEMBERS_NOT_NOTIFIED, reason="members_not_notified"
    )


def audience_of(options: Mapping[str, Any]) -> str:
    """Who can find a slack source's copies, as its notice names them
    (`slack_domain.NOTICE_AUDIENCES`): its private access, else `public`."""
    return domain.private_access("slack", options) or "public"


# The namespace kinds whose classification another op writes, which can make the
# namespace standard again (`namespace.admit_restrict` refuses restricting them for that
# reason): what a private-channel add's refusal names, and its reason.
_RECLASSIFIED = {
    "code": ("a repository's namespace, which code.repo.set_access", "restrict_repository"),
    "tracker": ("a tracker namespace, which its tracker source's mapping", "restrict_tracker"),
}


async def require_private_allowed(
    input: KnowledgeSourceAddInput, options: Mapping[str, Any]
) -> None:
    """A slack add of private channels (`options`, parsed), before any Slack request:
    refused unless the deployment's switch is on, every live process reads such a source
    (not on a dry run, which writes nothing), the namespace is restricted (its
    classification unread refuses, never a guess) and only `namespace.register` writes
    its classification, which never widens it again, member access runs with sign-in and
    mirrored sources on, since its copies live in the namespace's mirror
    (`source_ops.mirror_refusal`), and namespace access carries a person's attestation.
    Nothing for an add without either option."""
    access = domain.private_access("slack", options)
    if not access and "audience_attested" not in options:
        return
    if not settings.knowledge_slack_private_channels_enabled:
        raise BadConfigError(PRIVATE_OFF, reason="private_channels_disabled")
    if not input.dry_run:
        await source_gates.require_fleet(SLACK_PRIVATE_MIGRATION)
    try:
        restricted = await namespace_classification.is_restricted(input.org, input.namespace)
    except ClassificationUnavailable:
        raise BackendUnavailableError(
            "the namespace's classification cannot be read; nothing is added"
        ) from None
    if not restricted:
        raise BadConfigError(
            "private channels go only to a restricted namespace; "
            f"{quoted_name(input.namespace)} is not restricted",
            reason="namespace_not_restricted",
        )
    row = await registration.namespace_row(input.org, input.namespace)
    if found := _RECLASSIFIED.get(str((row or {}).get("kind") or "")):
        what, reason = found
        raise BadConfigError(
            "private channels go only to a namespace that stays restricted; "
            f"{quoted_name(input.namespace)} is {what} can make standard again",
            reason=reason,
        )
    if access != "namespace" and "audience_attested" in options:
        raise BadConfigError(
            "audience_attested goes with private_channels access namespace",
            reason="audience_attested",
        )
    if access == "members" and (
        refused := source_ops.mirror_refusal(
            "member access to private channels", without_sign_in=source_ops.MEMBERS_NEED_AUTH
        )
    ):
        raise refused
    if access == "namespace" and "audience_attested" not in options:
        raise BadConfigError(
            "namespace access shows each channel's threads to every reader of "
            f"{quoted_name(input.namespace)}: a person states that they are the channels' "
            "intended audience (audience_attested)",
            reason="audience_not_attested",
        )


def require_private_unchanged(input: KnowledgeSourceUpdateInput) -> None:
    """A slack update never sets a private option: the access is fixed at add."""
    sent = input.kind_options
    if sent is None or (sent.private_channels is None and sent.audience_attested is None):
        return
    if not settings.knowledge_slack_private_channels_enabled:
        raise BadConfigError(PRIVATE_OFF, reason="private_channels_disabled")
    raise BadConfigError(ACCESS_FIXED, reason="access_fixed")


async def require_one_audience(
    org: str, namespace: str, team_id: str, *, private: bool, name: str
) -> None:
    """A namespace reads either the public or the private channels of one workspace: an
    add of `name` is refused beside another active slack source of `team_id` that reads
    the other kind. The caller runs it again under the sources lease, so two adds cannot
    both pass."""
    with sequential_reads():
        others = [
            s
            for s in await store.list_sources(org, namespace)
            if s.kind == "slack" and s.name != name and domain.private_slack(s) != private
        ]
        if not others:
            return
        states = await store.read_states(org, namespace, {s.name: s.source_id for s in others})
    for s in others:
        detail = domain.json_object((states.get(s.name) or {}).get("detail", ""))
        if config_of(s, detail).get("team_id") != team_id:
            continue
        reads = "private" if domain.private_slack(s) else "public"
        raise BadConfigError(
            f"{s.name} reads this workspace's {reads} channels here; a namespace reads either "
            "the public or the private channels of one workspace",
            reason="workspace_audience_mixed",
        )


async def state_of(src: KnowledgeSource) -> dict[str, str]:
    """The sync state that holds a slack source's channels, with its maps: a mirrored
    source's own under its namespace's mirror (the turn's, `source_sync.mirror_state`),
    {} while the namespace has none; any other's namespace row."""
    if not domain.slack_mirrored(src):
        return await source_ops._read_state(src)
    mirror = await mirrors.live_mirror(src.org, src.namespace)
    if not mirror:
        return {}
    with sequential_reads():
        return await sync.mirror_state(src, mirror)


async def channel_entries(src: KnowledgeSource) -> dict[str, dict[str, str]]:
    """Each channel a slack source's sync state holds an entry for, by id, its defaults
    filled (`slack_domain.channel_entry`): an explicit channel item once a turn read it,
    and a followed channel."""
    return entries_of(domain.json_object((await state_of(src)).get("detail", "")))


def entries_of(detail: dict[str, Any]) -> dict[str, dict[str, str]]:
    """`channel_entries` of a sync state's `detail`, read already."""
    return {
        str(cid): slack_domain.channel_entry(raw if isinstance(raw, dict) else None)
        for cid, raw in _stored_entries(detail).items()
    }


async def follow_states(
    org: str, namespace: str, sources: Sequence[KnowledgeSource]
) -> dict[str, dict[str, Any]]:
    """{source id: the follow members of its sync state (`store.read_follow_states`)} of
    the namespace's slack `sources`, each read where `state_of` reads it, without the maps
    by document: a mirrored source's under the namespace's mirror, none while there is
    none; any other's namespace row. A source with no state is left out."""
    shared = {s.name: s.source_id for s in sources if not domain.slack_mirrored(s)}
    mirrored = {s.source_id: s.source_id for s in sources if domain.slack_mirrored(s)}
    rows = await store.read_follow_states(org, namespace, shared)
    states = {shared[name]: members for name, members in rows.items()}
    if mirrored and (mirror := await mirrors.live_mirror(org, namespace)):
        # A mirrored source's own row is keyed by its id (`sync.mirror_state`).
        states |= await store.read_follow_states(org, mirror, mirrored)
    return states


async def write_own(
    src: KnowledgeSource,
    state: dict[str, str],
    keys: dict[str, Any],
    *,
    ask: bool = False,
    full: bool = False,
) -> dict[str, Any]:
    """Merge `keys` into the sync state `state_of` read under the lease and, with `ask`,
    a sync request, full with `full`, merged over the one waiting
    (`sources.request_for_change`): the request written, {} without one. A mirrored
    source keeps its channels under its mirror and its request in its namespace row,
    which the turn reads it from, and where a waiting one is read."""
    request: dict[str, Any] = {}
    if not domain.slack_mirrored(src):
        if ask:
            request = source_ops.request_for_change(
                domain.json_object(state.get("detail", "")), full=full
            )
        if keys or request:
            await source_ops._update_state(src, state, {**keys, **request})
        return request
    if keys:
        mirror = await mirrors.live_mirror(src.org, src.namespace)
        if not mirror:
            raise BackendUnavailableError("the namespace's mirror was not found; retry")
        detail = domain.json_object(state.get("detail", "")) | keys
        await store.write_state(
            src.org,
            mirror,
            src.source_id,
            source_id=src.source_id,
            state_value=state.get("state_value", ""),
            detail=detail,
        )
    if ask:
        row = await source_ops._read_state(src)
        request = source_ops.request_for_change(
            domain.json_object(row.get("detail", "")), full=full
        )
        await source_ops._update_state(src, row, request)
    return request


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
    with source_ops.store_refusals():
        try:
            return await slack.auth_test(slack.parse_credential(credential))
        except slack.VendorError as e:
            raise source_probes._slack_refusal(e) from None


def _notice(
    title: str | None,
    *,
    backfill_days: int,
    mining: bool,
    retention_days: int = 0,
    optout_reaction: str = "",
    audience: str = "public",
) -> str:
    if title is None:
        return ""
    return slack_domain.notice_text(
        backfill_days=backfill_days,
        namespace_title=title,
        retention_days=retention_days,
        optout_reaction=optout_reaction,
        mining=mining,
        audience=audience,
    )


async def notice_for(
    org: str,
    namespace: str,
    *,
    backfill_days: int,
    mining: bool,
    retention_days: int = 0,
    optout_reaction: str = "",
    audience: str = "public",
) -> str:
    """The notice the person adding channels posts in each, for a source of `namespace`
    with these options; '' when a read it needs failed, so a client offers no
    attestation of a notice it could not show."""
    return _notice(
        await source_notices.namespace_title(org, namespace),
        backfill_days=backfill_days,
        mining=mining,
        retention_days=retention_days,
        optout_reaction=optout_reaction,
        audience=audience,
    )


async def _controls(src: KnowledgeSource) -> Controls | None:
    """The source's controls a notice names; None when they cannot be read."""
    try:
        return await source_controls.controls_of(src)
    except ControlsUnreadable:
        return None


def notice_mines(src: KnowledgeSource, controls: Controls | None) -> bool:
    """Whether `src` mines, as its notice names it: by its row's switch, or, for a
    per-item source, whose switch is in its controls, by that of `controls` (off when
    they were not read)."""
    return mines(src, controls.mining_json if controls is not None else "")


async def source_mines(src: KnowledgeSource) -> bool:
    """`notice_mines` of `src` now: its controls are read only when its switch is there."""
    if not switch_in_controls(src):
        return served_mines(src)
    return notice_mines(src, await _controls(src))


def _source_notice(
    title: str | None,
    controls: Controls | None,
    *,
    backfill_days: int,
    mining: bool,
    audience: str = "public",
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
        audience=audience,
    )


async def follow_notice(src: KnowledgeSource, controls: Controls | None, backfill_days: int) -> str:
    """The notice a followed channel's confirmation names: the source's, with its
    retention, reaction, window and mining; '' when the namespace title or the controls
    were not read. `confirm_channels` stores its hash per channel, and a sync turn starts
    reading a waiting or rejoined channel only while it matches, so reading starts under
    the notice its members were shown."""
    return _source_notice(
        await source_notices.namespace_title(src.org, src.namespace),
        controls,
        backfill_days=backfill_days,
        mining=notice_mines(src, controls),
        audience=audience_of(src.kind_options),
    )


async def follow_notice_sha256(src: KnowledgeSource, detail: dict[str, Any]) -> str:
    """The SHA-256 of the notice a confirmation of `src`'s followed channels names now, as
    `confirm_channels` hashes it, `detail` being its sync state's (`config_of` reads the
    window there); '' when the notice was not built."""
    backfill: int = config_of(src, detail)["backfill_days"]
    return source_notices.notice_sha256(await follow_notice(src, await _controls(src), backfill))


def _label(channel: str, name: str) -> str:
    return f"#{name}" if name else channel


def _status(found: source_probes.Probe, channel: str) -> str:
    # The probe answers every channel it was given; one it did not is not found.
    return found.statuses.get(channel, "channel_not_found")


def require_channels_readable(
    found: source_probes.Probe, ids: Iterable[str], *, for_update: bool = False
) -> None:
    """SOURCE_UNREACHABLE naming each of the channels `ids` that is not readable, with
    the first one's status as `reason`, every one in `channels` and the app's bot name,
    so a client can say whom to invite. An update's (`for_update`), on a request narrowed
    to an audience, names each channel by the id the call sent, in `channels` and in the
    message."""
    failing = [
        {"id": i, "name": found.names.get(i, ""), "reason": s}
        for i in ids
        if (s := _status(found, i)) != "ok"
    ]
    if not failing:
        return
    named = source_items_view.refusal_channels(failing) if for_update else failing
    words = "; ".join(
        f"{_label(c['id'], c.get('name', ''))}: {c['reason']}, "
        f"{_REFUSED_WORDS.get(c['reason'], c['reason'])}"
        for c in named[:_NAMED]
    )
    more = f"; and {len(named) - _NAMED} more" if len(named) > _NAMED else ""
    raise ValidationError(
        f"the source could not be listed: {words}{more}",
        code="SOURCE_UNREACHABLE",
        reason=failing[0]["reason"],
        channels=named,
        bot_name=found.bot_name,
    )


async def probe_for_add(
    items: list[dict[str, Any]], backfill_days: int, credential: str, *, private: bool = False
) -> tuple[KnowledgeSourceProbe, dict[str, Any], source_probes.Probe]:
    """Probe the token and every channel item of a new source, refusing a channel that is
    not readable; the probe's answer, the config the source stores and the probe. A
    follow-only source's probe checks the token and reads its workspace. A source of
    private channels (`private`) checks its token's private scopes and refuses a channel
    that is not private."""
    channels = channel_items(items)
    with source_ops.store_refusals():
        found = await source_probes.probe("slack", {}, credential, items=channels, private=private)
    require_channels_readable(found, [i["id"] for i in channels])
    config = {"backfill_days": backfill_days, "team_id": found.found_config["team_id"]}
    return source_ops._probe_answer(found, len(channels), len(channels)), config, found


async def add_answer(
    input: KnowledgeSourceAddInput,
    src: KnowledgeSource,
    probe: KnowledgeSourceProbe,
    initial: dict[str, Any],
    backfill_days: int,
    *,
    mining: bool,
    retention_days: int = 0,
) -> dict[str, Any]:
    """What an add answers of a slack source beside every kind's fields: its channels
    (a dry run's as probed), `backfill_days` and the notice, naming decision mining when
    the new source mines (`mining`, the switch the add stores), with the retention the
    add sets; {} for another kind."""
    if src.kind != "slack":
        return {}
    # A real add with a channel carries the attestation: `require_attested` refused one
    # without it.
    title = await source_notices.attested_title(
        input.org, input.namespace, input.members_notified and not input.dry_run
    )
    notice = _notice(
        title,
        backfill_days=backfill_days,
        mining=mining,
        retention_days=retention_days,
        audience=audience_of(src.kind_options),
    )
    # An add writes no followed channel's entry, so no notice starts one's reading.
    channels = (
        probe.channels
        if input.dry_run
        else channels_answer(
            src,
            initial,
            mines=mining,
            backfill_days=backfill_days,
            retention_days=retention_days,
            notice="",
        )
    )
    return {"channels": channels, "backfill_days": backfill_days, "notice": notice}


def stamp(items: list[dict[str, Any]], now: datetime) -> list[dict[str, Any]]:
    """Items as stored: each channel read from `now`, ISO UTC to the second, and the
    follow item as sent. A caller's `read_from` is never kept."""
    at = slack_domain.iso_second(now)
    return [
        {"type": "channel", "id": i["id"], "read_from": at} if i["type"] == "channel" else i
        for i in items
    ]


def initial_state(
    items: list[dict[str, Any]],
    found: source_probes.Probe,
    config: dict[str, Any],
    *,
    mining: bool,
) -> dict[str, Any]:
    """The sync-state keys an add writes for its stamped `items`: an entry per channel
    item with the name the probe read and whether the add's notice named mining
    (`mining`), and the copy of the config. The follow item's channels get theirs at the
    first sync turn."""
    entries = _entries(channel_items(items), found, mining=mining)
    return {"slack_channels": entries, "slack_config": config_copy(config)}


def config_copy(config: dict[str, Any]) -> dict[str, Any]:
    """The copy of a source's config its sync state keeps (`slack_config`), which an older
    build's rewrite of the row does not touch."""
    return {"team_id": str(config.get("team_id") or ""), "backfill_days": config["backfill_days"]}


def _mining_notice(mining: bool) -> str:
    """The `mining_notice` of a channel whose members were told the notice a call built,
    which named mining or not (`mining`)."""
    return "named" if mining else "not_named"


def _entries(
    items: list[dict[str, Any]], found: source_probes.Probe, *, mining: bool
) -> dict[str, Any]:
    return {
        i["id"]: slack_domain.stored_entry(
            slack_domain.channel_entry(
                read_from=i["read_from"],
                name=found.names.get(i["id"], ""),
                mining_notice=_mining_notice(mining),
            )
        )
        for i in items
    }


def _read_again(
    items: list[dict[str, Any]], found: source_probes.Probe, prior: dict[str, Any], *, mining: bool
) -> dict[str, Any]:
    """The entries of channels read again: started over from their new `read_from`, as
    the next turn would start them, keeping when each was last seen stopped, and told the
    call's notice, which named mining or not (`mining`)."""
    out = {}
    for i in items:
        prev = prior.get(i["id"])
        entry = slack_domain.channel_entry(prev if isinstance(prev, dict) else None)
        started = slack_domain.channel_entry(
            read_from=i["read_from"],
            name=found.names.get(i["id"], "") or entry["name"],
            stopped_at=entry["stopped_at"],
            mining_notice=_mining_notice(mining),
        )
        out[i["id"]] = slack_domain.stored_entry(started)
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
    src: KnowledgeSource,
    detail: dict[str, Any],
    *,
    mines: bool,
    backfill_days: int,
    retention_days: int,
    notice: str,
    every_follow: bool = True,
) -> list[KnowledgeSourceChannel]:
    """The source's channel items in item order, each with its read floor, and the name,
    status and last completed walk of its sync entry while that entry is the item's (the
    same `read_from`), else its name and `ok`; then the follow and propose items' channels
    by state and name, each while the source holds its item. A waiting one whose
    confirmation of the current `notice` ('' when it was not built) starts its reading is
    shown `reading` from it, and an offered one it settles `awaiting_member`, with the
    step that is left (`hint`, `_awaiting_step`); an offered one whose confirmation the
    notice outlived is shown back to its notice, as the next sync pass sends it; one its
    patterns no longer match is left out (`slack_follow.waits`,
    `slack_follow.awaits_confirmation`). A read channel of a source that mines (`mines`)
    that waits for a notice that names mining (`mining_waiting`) shows status
    `mining_pending_notice`. Without `every_follow`, only the followed and offered channels
    read: the others are counted in `follow` and `propose`."""
    entries = _stored_entries(detail)
    cutoff = retention_cutoff(retention_days, utc_now())
    unmined = mining_waiting(src, detail, mines=mines)
    answer = []
    for item in channel_items(src.items):
        read_from = str(item.get("read_from") or "")
        entry, current = _entry_of(entries, item)
        answer.append(
            _channel(
                item["id"],
                entry,
                read_from,
                backfill_days,
                cutoff,
                current=current,
                unmined=unmined.get(item["id"]),
            )
        )
    rules = slack_follow.rules_by_origin(src.items)
    if not rules:
        return answer
    confirmed = slack_follow.confirmations(detail.get("follow_confirmed"))
    digest = source_notices.notice_sha256(notice)
    hint = f"{ADD_THE_APP}: /invite @{bot}" if (bot := str(detail.get("bot_name") or "")) else ""
    followed = []
    for cid, raw in entries.items():
        entry = slack_domain.channel_entry(raw if isinstance(raw, dict) else None)
        rule = rules.get(entry["origin"])
        if entry["follow"] not in slack_domain.FOLLOW_STATES or rule is None:
            continue
        shown = _followed_shown(entry, confirmed.get(cid), rule, digest)
        if shown is None or (not every_follow and shown["follow"] != "reading"):
            continue
        read_from = shown["read_from"] if shown["follow"] == "reading" else ""
        step = _awaiting_step(entry, hint) if shown["follow"] == "awaiting_member" else ""
        followed.append(
            _channel(
                cid,
                shown,
                read_from,
                backfill_days,
                cutoff,
                current=True,
                followed=True,
                hint=step,
                unmined=unmined.get(cid),
            )
        )
    order = {state: n for n, state in enumerate(slack_domain.FOLLOW_STATES)}
    return answer + sorted(followed, key=lambda c: (order[c.follow], c.name, c.id))


class MiningWait(NamedTuple):
    """A read channel waiting for a notice that names mining: since when, and its name."""

    since: str
    name: str


def mining_waiting(
    src: KnowledgeSource, detail: dict[str, Any], *, mines: bool
) -> dict[str, MiningWait]:
    """The read channels of `src` that wait for a notice that names mining
    (`slack_domain.waits_for_mining_notice`) by id, from its sync state's `detail`; {}
    while the source does not mine (`mines`, `source_mines`). A channel item's entry
    counts while it is the item's (the same `read_from`), and a followed or offered
    channel's while the source holds its item. A confirmation no sync turn has taken yet
    (`slack_domain.MINING_CONFIRMED`) settles a channel at once."""
    if not mines:
        return {}
    items = {i["id"]: str(i.get("read_from") or "") for i in channel_items(src.items)}
    rules = slack_follow.rules_by_origin(src.items)
    confirmed = slack_follow.confirmations(detail.get(slack_domain.MINING_CONFIRMED))
    on_at = str(detail.get(slack_domain.MINING_ON_AT) or "")
    waiting = {}
    for cid, raw in _stored_entries(detail).items():
        if not isinstance(raw, dict):
            continue
        entry = slack_domain.channel_entry(raw)
        own = entry["origin"] in rules if entry["follow"] else items.get(cid) == entry["read_from"]
        conf = confirmed.get(cid)
        at = conf.at if conf is not None else ""
        if own and slack_domain.waits_for_mining_notice(entry, confirmed_at=at):
            waiting[cid] = MiningWait(slack_domain.mining_since(entry, on_at), entry["name"])
    return waiting


def _awaiting_step(entry: dict[str, Any], add_the_app: str) -> str:
    """The step left before a confirmed offer is read, by what the last sync pass recorded
    on its stored `entry`: a place under the follow limit when that pass left it waiting
    for one (`slack_follow.waits_for_a_place`), the next sync pass when the app is in it
    and no pass took its confirmation yet, else adding the app (`add_the_app`, with the
    app's handle once a pass read it)."""
    if slack_follow.waits_for_a_place(entry):
        return WAITS_FOR_A_PLACE
    return READ_AT_NEXT_SYNC if entry["in_channel"] else add_the_app or ADD_THE_APP


def _followed_shown(
    entry: dict[str, Any],
    confirmation: slack_follow.Confirmation | None,
    rule: slack_follow.FollowItem,
    digest: str,
) -> dict[str, Any] | None:
    """A followed or offered channel's entry as an answer shows it, a confirmation that a
    sync pass has not taken yet applied (`digest`, the current notice's hash); None for
    one its patterns no longer match before it was read, which a resolution drops,
    nothing of it read."""
    state = entry["follow"]
    if entry["origin"] == slack_follow.PROPOSE:
        if state in slack_follow.UNREAD_OFFER_STATES:
            if not slack_follow.still_matches(entry, rule):
                return None
            if slack_follow.awaits_member(entry, confirmation, rule, digest):
                at = confirmation.at if confirmation is not None else ""
                return entry | {"follow": "awaiting_member", "confirmed_at": at}
            if state == "awaiting_member":
                # Its confirmation no longer names the notice: it waits for it again.
                since = entry["pending_since"] or entry["proposed_since"]
                return entry | {"follow": "pending_notice", "pending_since": since}
        return entry
    if state == "pending_notice":
        if not slack_follow.still_matches(entry, rule):
            return None
        if conf := slack_follow.starting(entry, confirmation, digest):
            return entry | {"follow": "reading", "read_from": conf.at, "confirmed_at": conf.at}
    return entry


def _channel(
    cid: str,
    entry: dict[str, str],
    read_from: str,
    backfill_days: int,
    cutoff: datetime | None,
    *,
    current: bool,
    followed: bool = False,
    hint: str = "",
    unmined: MiningWait | None = None,
) -> KnowledgeSourceChannel:
    """One channel as an answer shows it, from its entry; `current`: the entry is the
    item's, so its status, walk and members read show; `followed`: the follow or propose
    item's, so its follow state and origin show; `unmined`: it waits for a notice that
    names mining, shown as its status, since when in `pending_since`."""
    floor = slack_domain.channel_floor(read_from, backfill_days, cutoff) if read_from else None
    seen = slack_domain.parse_ts(entry["oldest_seen"]) if current else None
    beyond = entry["beyond_api_window"] if current else ""
    shown = entry if followed else _NOT_FOLLOWED
    status = _shown_status(entry, current)
    since = shown["pending_since"]
    if unmined is not None:
        status, since = slack_domain.MINING_PENDING_NOTICE, unmined.since
    return KnowledgeSourceChannel(
        id=cid,
        name=entry["name"],
        status=status,
        read_from=read_from,
        read_floor=floor.isoformat() if floor is not None else "",
        oldest_seen=slack_domain.utc_day(seen).isoformat() if seen is not None else "",
        beyond_api_window=int(beyond) if beyond.isdecimal() else 0,
        follow=shown["follow"],
        followed_since=shown["followed_since"],
        pending_since=since,
        confirmed_at=shown["confirmed_at"],
        acl_state=entry["acl_state"] if current else "",
        origin=(entry["origin"] or "follow") if followed else "",
        proposed_since=shown["proposed_since"],
        hint=hint,
    )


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
    seen: source_items_view.Seen,
    *,
    whole: bool = False,
) -> dict[str, Any]:
    """`items`, `channels`, `backfill_days`, `read_floor_days`, `notice`, `follow` and
    `propose` of a slack source as list and inspect answer them to a caller shown its
    details, its items, channels, follow block and offers as far as `seen` shows them
    (`source_items_view`); {} for another kind. `titles` keeps the namespace titles one
    answer read, so a page reads each once; `view` is the source's governance as the answer
    read it (its retention and reaction): the notice is '' without it or when its controls
    did not decode, and the read floor is the window alone. `whole` (inspect): `channels`
    holds every followed channel and `follow` names the ones past the follow limit; else
    (list, whose page holds many sources) only the followed and offered channels read, and
    the rest are counted. A mirrored source's state that cannot be read is answered as
    empty, so its channels show as its items name them, with no followed channel, and
    `seen.op` names it."""
    if src.kind != "slack":
        return {}
    if domain.slack_mirrored(src):
        try:
            with private_work():
                state = await state_of(src)
        except Exception:  # noqa: BLE001 — a mirror state read must not fail the source answer
            # No error text: it may name the mirror.
            degradations.partial(seen.op, "container_state_unread")
            state = {}
    detail = domain.json_object((state or {}).get("detail", ""))
    backfill = config_of(src, detail)["backfill_days"]
    if src.namespace not in titles:
        titles[src.namespace] = await source_notices.namespace_title(src.org, src.namespace)
    notice, retention, mining = "", 0, served_mines(src)
    if view is None and not domain.served(src):
        # A mirrored source takes no governance view: its notice names the controls'
        # defaults, as its confirmation does, and its switch, which they hold.
        controls = await _controls(src)
        mining = notice_mines(src, controls)
        notice = _source_notice(
            titles[src.namespace],
            controls,
            backfill_days=backfill,
            mining=mining,
            audience=audience_of(src.kind_options),
        )
    elif view is not None and not view.controls_unreadable:
        retention = view.retention_days
        notice = _notice(
            titles[src.namespace],
            backfill_days=backfill,
            mining=mining,
            retention_days=retention,
            optout_reaction=view.optout_reaction,
            audience=audience_of(src.kind_options),
        )
    channels = channels_answer(
        src,
        detail,
        mines=mining,
        backfill_days=backfill,
        retention_days=retention,
        notice=notice,
        every_follow=whole,
    )
    shown = seen.view(src, channels)
    return {
        "items": source_items_view.apply_items(src.items, shown),
        "channels": source_items_view.apply_channels(channels, shown),
        "backfill_days": backfill,
        "read_floor_days": slack_domain.read_floor_days(backfill, retention),
        "notice": notice,
        "follow": follow_answer(
            src, detail, notice=notice, skipped_names=whole, names=shown.shows_follow_names
        ),
        "propose": propose_answer(src, detail, notice=notice, offers=shown.proposals),
    }


def follow_answer(
    src: KnowledgeSource,
    detail: dict[str, Any],
    *,
    notice: str,
    skipped_names: bool,
    names: bool,
) -> KnowledgeSourceFollow | None:
    """A slack source's follow item and its last resolution as its sync state holds them,
    the channels waiting for their notice counted as `channels_answer` shows them
    (`slack_follow.waits`): one a confirmation of the current `notice` ('' when it was not
    built) started is read, and one the patterns no longer match waits for nothing. A
    caller not shown the channels' names (`names`, a private source's viewer who is not
    an admin) gets the counts alone, with no pattern and no skipped or overlapping
    channel named. None without a follow item."""
    item = follow_item(src.items)
    if item is None:
        return None
    entries = {cid: e for cid, e in _stored_entries(detail).items() if isinstance(e, dict)}
    confirmed = slack_follow.confirmations(detail.get("follow_confirmed"))
    follow = slack_follow.FollowItem.of(item)
    waiting, oldest = slack_follow.pending_summary(
        entries, confirmed, follow, source_notices.notice_sha256(notice)
    )
    skipped = detail.get("follow_skipped")
    named = [str(n) for n in skipped] if skipped_names and isinstance(skipped, list) else []
    overlap = sorted(
        str(e.get("name") or cid) for cid, e in entries.items() if e.get("follow") == "overlap"
    )
    return KnowledgeSourceFollow(
        include=(item.get("include") or []) if names else [],
        exclude=(item.get("exclude") or []) if names else [],
        resolved_at=str(detail.get("follow_resolved_at") or ""),
        read=str(detail.get("follow_read") or ""),
        pending=waiting,
        oldest_pending_since=oldest.get("since", ""),
        skipped_count=_count(detail.get("follow_skipped_count")),
        skipped=named if names else [],
        overlap=overlap if names else [],
    )


def propose_answer(
    src: KnowledgeSource, detail: dict[str, Any], *, notice: str, offers: bool
) -> KnowledgeSourcePropose | None:
    """A slack source's propose item and its last listing as its sync state holds them,
    and to a caller shown its offers (`offers`, an admin), how many wait for a
    confirmation (`slack_follow.awaits_confirmation`), and how many confirmed ones
    (`slack_follow.awaits_member`) wait for the app or, a sync pass having found no
    place, for a place under the follow limit (`slack_follow.waits_for_a_place`), a
    confirmation of the current `notice` ('' when it was not built) applied as
    `channels_answer` applies it. A confirmed one the app is in that no sync pass took
    yet is in neither count: the next pass reads it or counts it waiting for a place. A
    caller below sees the patterns alone. None without a propose item."""
    item = propose_item(src.items)
    if item is None:
        return None
    rules = slack_follow.FollowItem.of(item)
    counts = {"proposed": 0, "awaiting": 0, "awaiting_place": 0}
    if offers:
        confirmed = slack_follow.confirmations(detail.get("follow_confirmed"))
        digest = source_notices.notice_sha256(notice)
        for cid, e in _stored_entries(detail).items():
            if not isinstance(e, dict):
                continue
            if slack_follow.awaits_confirmation(e, confirmed.get(cid), rules, digest):
                counts["proposed"] += 1
            elif slack_follow.awaits_member(e, confirmed.get(cid), rules, digest):
                if slack_follow.waits_for_a_place(e):
                    counts["awaiting_place"] += 1
                elif not e.get("in_channel"):
                    counts["awaiting"] += 1
    return KnowledgeSourcePropose(
        include=list(rules.include),
        exclude=list(rules.exclude),
        listed_at=str(detail.get("propose_listed_at") or ""),
        read=str(detail.get("propose_read") or ""),
        skipped_count=_count(detail.get("propose_skipped_count")) if offers else 0,
        **counts,
    )


def _count(value: Any) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 0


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
    # The follow item after the update, and whether the update adds, replaces or removes it.
    follow: dict[str, Any] | None
    follow_changed: bool
    # The propose item after the update, and whether the update adds, replaces or removes it.
    propose: dict[str, Any] | None
    propose_changed: bool
    # The followed and offered channels read, entries by id in name order, while the
    # update keeps the follow or propose item: a wider window reads further back in them.
    followed: dict[str, dict[str, str]]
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
    removed_all: list[dict[str, Any]],
    options: dict[str, Any],
) -> _Change:
    """What `input` changes of `src`, `added` and `removed_all` its items to add and
    remove and `options` its kind options, parsed: refused before any probe when it cannot
    be made, and every added channel probed and found readable."""
    removed, held, gone = _channel_changes(src, input, added, removed_all)
    follow, follow_changed = _single_change(src, added, removed_all, "follow")
    propose, propose_changed = _single_change(src, added, removed_all, "propose")
    again = domain.channel_ids(input.read_again)
    if unknown := [i for i in again if i not in held]:
        raise BadConfigError(f"read_again: {unknown[0]} is not a channel of this source")
    if both := [i for i in again if i in gone]:
        raise BadConfigError(f"read_again: {both[0]} is also removed by this call")
    # A held channel sent again changes nothing.
    new = [i for i in channel_items(added) if i["id"] not in held]
    switches = (
        input.mine_decisions,
        input.repo,
        input.optout_reaction,
        input.kind_options,
        input.backfill_days,
    )
    changed = new or removed or again or follow_changed or propose_changed
    if not changed and all(v is None for v in switches):
        raise BadConfigError(
            "name a channel to add, remove or read again, the follow or propose item, "
            "optout_reaction, mine_decisions, repo, backfill_days or a kind option"
        )
    await source_ops._require_source_namespace(src.org, src.namespace)
    await source_ops._require_no_erasure(src.org, src.namespace)
    repo = await source_ops._source_repo(src.org, input.repo) if input.repo is not None else None
    kept = [i for i in held.values() if i["id"] not in gone]
    singles = (follow is not None) + (propose is not None)
    if not kept and not new and not singles:
        raise BadConfigError(
            "that removes every channel and the follow and propose items; "
            "knowledge.source.remove ends a source"
        )
    if len(kept) + len(new) + singles > MAX_SLACK_CHANNELS:
        raise BadConfigError(
            f"at most {MAX_SLACK_CHANNELS} items, channels and the follow and propose items "
            "together, for a slack source"
        )
    detail = domain.json_object((await state_of(src)).get("detail", ""))
    config = config_of(src, detail)
    held_days: int = config["backfill_days"]
    days = held_days if input.backfill_days is None else input.backfill_days
    # Each channel keeps its read_from: a new window moves its floor by the difference.
    config["backfill_days"] = days
    checks = input.members_notified is not True and bool(channel_items(added) or again)
    controls = await _controls(src) if days > held_days or checks else None
    followed = _followed_read(detail) if follow is not None or propose is not None else {}
    change = _Change(
        new=new,
        again=again,
        adds=bool(channel_items(added)),
        removed=[
            *(held[i["id"]] for i in removed),
            *_single_removed(src, follow, follow_changed, "follow"),
            *_single_removed(src, propose, propose_changed, "propose"),
        ],
        kept=kept,
        follow=follow,
        follow_changed=follow_changed,
        propose=propose,
        propose_changed=propose_changed,
        followed=followed,
        repo=repo,
        config=config,
        found=None,
        probe=KnowledgeSourceProbe(),
        options=options,
        detail=detail,
        controls=controls,
        held_backfill=held_days,
        deepens=_deepens([*kept, *followed.values()], held_days, days, controls),
    )
    if not new and not again:
        return change
    probed = new + [{"type": "channel", "id": i} for i in again]
    credential = source_ops._stored_credential(src)
    with source_ops.store_refusals():
        found = await source_probes.probe(
            "slack", config, credential, items=probed, private=domain.private_slack(src)
        )
    require_channels_readable(found, [i["id"] for i in probed], for_update=True)
    probe = source_ops._probe_answer(found, len(probed), len(probed))
    return change._replace(adds=True, found=found, probe=probe)


def _channel_changes(
    src: KnowledgeSource,
    input: KnowledgeSourceUpdateInput,
    added: list[dict[str, Any]],
    removed_all: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]], set[str]]:
    """The channel items an update removes, the source's channel items by id and the ids
    removed; BAD_CONFIG for a field a slack update does not take, a channel both added and
    removed, and a removed one the source does not hold."""
    if input.include is not None:
        raise BadConfigError("include: not an option of a slack source")
    if input.expected_notice_sha256:
        raise BadConfigError("expected_notice_sha256 goes with confirm_channels")
    removed = channel_items(removed_all)
    held = {i["id"]: i for i in channel_items(src.items)}
    gone = {i["id"] for i in removed}
    if both := [i["id"] for i in channel_items(added) if i["id"] in gone]:
        raise BadConfigError(f"a channel both added and removed: {both[0]}")
    if absent := [i["id"] for i in removed if i["id"] not in held]:
        raise BadConfigError(f"not a channel of the source: {absent[0]}")
    return removed, held, gone


def _single_change(
    src: KnowledgeSource, added: list[dict[str, Any]], removed: list[dict[str, Any]], kind: str
) -> tuple[dict[str, Any] | None, bool]:
    """The follow or propose item (`kind`) after an update and whether the update changes
    it: one in `added` replaces the held one (its patterns change), one in `removed`,
    whatever its patterns, removes it. Neither needs a probe or the attestation: nothing
    of a channel either item finds is read before its notice is confirmed."""
    held, sent, dropped = (single_item(i, kind) for i in (src.items, added, removed))
    if sent is not None and dropped is not None:
        raise BadConfigError(f"the {kind} item both added and removed")
    if dropped is not None:
        if held is None:
            raise BadConfigError(f"the source holds no {kind} item")
        return None, True
    if sent is not None:
        return sent, sent != held
    return held, False


def _single_removed(
    src: KnowledgeSource, after: dict[str, Any] | None, changed: bool, kind: str
) -> list[dict[str, Any]]:
    """The follow or propose item (`kind`) an update removes, as the source held it."""
    held = single_item(src.items, kind)
    return [held] if held is not None and changed and after is None else []


def _followed_read(detail: dict[str, Any]) -> dict[str, dict[str, str]]:
    """The follow and propose items' channels read, their entries (defaults filled) by id,
    in name order."""
    read = {}
    for cid, raw in _stored_entries(detail).items():
        entry = slack_domain.channel_entry(raw if isinstance(raw, dict) else None)
        if entry["follow"] == "reading":
            read[cid] = entry
    return dict(sorted(read.items(), key=lambda kv: (kv[1]["name"], kv[0])))


def _deepens(items: list[dict[str, Any]], held: int, days: int, controls: Controls | None) -> bool:
    """Whether a window of `days` moves the read floor (`channel_floor`) of one of `items`
    (channel items and followed channels' entries) below where `held` put it: a wider one
    does, unless the retention's cut-off holds each floor under both windows. Unreadable
    controls count as no retention."""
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
    as probed, and with a wider window every kept channel item and followed channel being
    read. One whose channels are all held is refused alike, so the check never writes the
    removals or switches sent with it. On a request narrowed to an audience the refusal
    names each channel by the id the call sent."""
    if not (change.adds or change.widens) or input.members_notified is True:
        return
    sent = input.mine_decisions
    mining = notice_mines(src, change.controls) if sent is None else sent
    notice = _source_notice(
        await source_notices.namespace_title(src.org, src.namespace),
        change.controls,
        backfill_days=change.backfill,
        mining=mining,
        audience=audience_of(src.kind_options),
    )
    probed = [{"id": c.id, "name": c.name, "status": c.status} for c in change.probe.channels]
    reading: list[dict[str, Any]] = []
    if change.widens:
        # A wider window reads further back in every channel read: its members are told too.
        named = {c["id"] for c in probed}
        entries = _stored_entries(change.detail)
        shown = [(item["id"], *_entry_of(entries, item)) for item in change.kept]
        # A followed channel's entry is always its own.
        shown += [(cid, entry, True) for cid, entry in change.followed.items()]
        for cid, entry, current in shown:
            if cid not in named and _shown_status(entry, current) == "ok":
                reading.append({"id": cid, "name": entry["name"], "status": "ok"})
    raise BadConfigError(
        MEMBERS_NOT_NOTIFIED,
        reason="members_not_notified",
        notice=notice,
        channels=source_items_view.refusal_channels(probed, beside=reading),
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
    source's document count where its caller is shown it: Loom cannot count the threads
    that carry the reaction before it reads Slack); a token without reactions:read.
    Clearing needs neither."""
    stored = (await _stored_controls(src)).controls
    if name == stored.optout_reaction:
        return False
    if not name:
        return True
    if domain.normalize_name(input.confirm) != domain.normalize_name(src.name):
        documents = await _documents_shown(src)
        counted = {} if documents is None else {"documents": documents}
        raise ValidationError(
            _optout_confirm_message(name, documents), code="CONFIRM_REQUIRED", **counted
        )
    auth = await _auth(source_ops._stored_credential(src))
    if "reactions:read" not in auth.scopes:
        raise BadConfigError(OPTOUT_SCOPE, reason="scope_missing", scope="reactions:read")
    return True


async def _documents_shown(src: KnowledgeSource) -> int | None:
    """How many documents `src` holds, for the opt-out's confirm: None, with no count read,
    to a caller not shown what the source's passes count (`source_passes.counts_shown_to`),
    since the count takes every copy, those the caller's labels hide and, of a source whose
    copies live in the mirror, those its access lists keep from the caller too."""
    counted = await source_passes.counts_decided(
        src.org, src.namespace, [src], op="knowledge.source.update"
    )
    if not source_passes.counts_shown_to(src, counted=counted):
        return None
    return await store.count_documents(src.org, *domain.home(src))


def _optout_confirm_message(name: str, documents: int | None) -> str:
    held = "" if documents is None else f"This source holds {documents:,} documents. "
    return (
        f"Setting an opt-out reaction removes from Loom every stored thread whose first "
        f"message carries :{name}:, and every unthreaded message that carries it, the next "
        f"time Loom reads its channel (within a day). {held}Loom cannot count the ones that "
        "carry the reaction before it reads Slack. Send confirm with the source name to set it."
    )


async def _stored_controls(src: KnowledgeSource) -> StoredControls:
    """The source's stored controls; ones this build cannot read refuse the reaction
    (`stored_for_change`)."""
    return await source_controls.stored_for_change(src, "its opt-out reaction is unchanged")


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
    probed_mining: bool,
) -> tuple[KnowledgeSource, dict[str, Any]]:
    """Store the change under the sources lease, unless the source's mining changed since
    `probed_mining` (`source_mines` of `src` before the probe) was read; the source as
    updated and its sync state's detail. Added channels start with their entries and a sync
    request; a channel read again keeps its entry, which its new `read_from` makes the next
    turn start over (keeping when it was last seen stopped). A new opt-out reaction
    (`optout`, None when unchanged) asks for a turn too, so stored threads that carry it
    leave, and so does a changed follow item, so its channels are resolved; a removed one
    clears its state, and the next turn retires its channels' copies. A new backfill window
    writes its config copy, and asks for a full pass when it moves a channel's read floor
    down. A changed propose item asks for a turn as the follow item does, and a removed one
    clears its state; the follow keys the propose item reads too stay while it is held
    (`slack_follow.cleared_state`). An acknowledged source whose added channels name a new
    root is stamped due (`collection_wide_ack.regrown`)."""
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
        # The fleet gate and the notice the call attested were judged on `src`'s mining,
        # read before the probe: a per-item source's switch is in its controls.
        if source_ops._moved(fresh, src) or await source_mines(fresh) != probed_mining:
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
        # A channel added to an acknowledged source widens what every reader reads.
        updated = await collection_wide_ack.regrown(fresh, updated)
        columns = ("items", "config", "mine_decisions", "repo", "kind_options")
        if any(getattr(updated, c) != getattr(fresh, c) for c in columns):
            # A slack source's credential never moves column: every other one is carried.
            await store.insert_source(updated)
        if optout is not None and controls is not None:
            await _write_optout(fresh, controls, optout)
        state = await state_of(updated)
        detail = domain.json_object(state.get("detail", ""))
        keys: dict[str, Any] = {}
        prior = _stored_entries(detail)
        if _turns_on(fresh, input):
            # A turn running now writes its channels back as it read them: one marked
            # here still waits, as every read channel that does not show `named` does.
            prior = slack_domain.mining_turned_on(prior)
            keys["slack_channels"] = prior
            keys[slack_domain.MINING_ON_AT] = slack_domain.iso_second(utc_now())
        if change.found is not None:
            # The call's notice named mining as the source now does.
            mining = await source_mines(updated)
            again = [i for i in channel_items(items) if i["id"] in change.again]
            keys["slack_channels"] = {
                **prior,
                **_entries(stamped, change.found, mining=mining),
                **_read_again(again, change.found, prior, mining=mining),
            }
        for key in ("slack_channels", slack_domain.MINING_ON_AT):
            if key in keys:
                detail[key] = keys[key]
        if change.backfill_changed:
            keys["slack_config"] = config_copy(updated.config)
        if change.follow_changed and change.follow is None:
            keys |= slack_follow.cleared_state(proposing=change.propose is not None)
        if change.propose_changed and change.propose is None:
            keys |= slack_follow.cleared_propose_state()
        asked = (
            change.found is not None
            or bool(optout)
            or change.deepens
            or change.follow_changed
            or change.propose_changed
        )
        # A full pass when a floor moved down: each channel's walk lists down to it. A
        # request that waits is never narrowed, and a turn already running never clears
        # this one (`request_for_change`).
        await write_own(updated, state, keys, ask=asked, full=change.deepens)
        if asked:
            await source_ops.start_soon(updated, state)
    return updated, detail


async def mining_turned_on(src: KnowledgeSource) -> dict[str, Any]:
    """Hold unmined, once the mining of `src` was turned on in its controls (a per-item
    source's switch), every read channel whose members were not told that a model reads
    it, as an update that turns a source's mining on does (`_write`), under the sources
    lease the caller holds; and what that update answers of it: its channels, the notice
    that names mining and, while a channel waits for it, the hint to post it; on a
    request narrowed to an audience, only while a channel its view shows waits."""
    state = await state_of(src)
    detail = domain.json_object(state.get("detail", ""))
    keys = {
        # A turn running now writes its channels back as it read them: one marked here
        # still waits, as every read channel that does not show `named` does.
        "slack_channels": slack_domain.mining_turned_on(_stored_entries(detail)),
        slack_domain.MINING_ON_AT: slack_domain.iso_second(utc_now()),
    }
    await write_own(src, state, keys)
    detail |= keys
    controls = await _controls(src)
    backfill: int = config_of(src, detail)["backfill_days"]
    notice = _source_notice(
        await source_notices.namespace_title(src.org, src.namespace),
        controls,
        backfill_days=backfill,
        mining=True,
        audience=audience_of(src.kind_options),
    )
    retention = controls.retention_days if controls is not None else 0
    channels = channels_answer(
        src, detail, mines=True, backfill_days=backfill, retention_days=retention, notice=notice
    )
    view = await source_items_view.update_view(src, channels)
    counted = source_items_view.audience_channels(channels, view)
    unmined = any(c.status == slack_domain.MINING_PENDING_NOTICE for c in counted)
    return {
        "channels": source_items_view.apply_channels(channels, view),
        "backfill_days": backfill,
        "read_floor_days": slack_domain.read_floor_days(backfill, retention),
        "notice": notice,
        "hint": MINING_NOTICE_HINT if unmined else "",
    }


def _turns_on(src: KnowledgeSource, input: KnowledgeSourceUpdateInput) -> bool:
    """Whether an update turns the decision mining of `src` (as stored) on."""
    return input.mine_decisions is True and not src.mine_decisions


async def _confirm(
    src: KnowledgeSource, input: KnowledgeSourceUpdateInput
) -> KnowledgeSourceUpdateOutput:
    """Start reading follow channels waiting for their notice, confirm the channels a
    propose item offered, and let the read channels waiting for a notice that names mining
    be mined, after a person posted the source's notice in each: `confirm_channels`, with
    `members_notified` true and nothing else in the call. Each confirmation is stored with
    the hash of the notice it was given for (`follow_confirmed`, and for a channel waiting
    for the mining notice `slack_domain.MINING_CONFIRMED`; no sync turn writes either), and
    the next turn reads each waiting channel from it, an offered one once a person adds the
    app to it, and marks each mining one `named`, keeping its walk. Refused with nothing
    written when the notice cannot be built or changed since the one the person posted
    (`expected_notice_sha256`), without the attestation (with the notice to post), and
    when a channel no longer waits: another admin confirmed it, a pattern no longer
    matches it or the app left it. A source that holds a propose item waits for its gate
    too: an older build's turn would clear an offer's confirmation. The answer of a request
    narrowed to an audience names in `confirmed` and `proposed_channels` the channels its
    view shows."""
    proposing = propose_item(src.items) is not None
    await source_gates.require_fleet(
        SLACK_NAME_RULES_MIGRATION if proposing else SLACK_FOLLOW_MIGRATION
    )
    ids = _confirmed_ids(src, input)
    detail = domain.json_object((await state_of(src)).get("detail", ""))
    backfill: int = config_of(src, detail)["backfill_days"]
    controls = await _controls(src)
    notice = await follow_notice(src, controls, backfill)
    if not notice:
        raise PreconditionFailedError(
            "Loom couldn't build this source's notice; retry", reason="notice_unread"
        )
    digest = source_notices.notice_sha256(notice)
    expected = input.expected_notice_sha256.strip().lower()
    if expected and expected != digest:
        raise BadConfigError(NOTICE_CHANGED, reason="notice_changed", notice=notice)
    mining = notice_mines(src, controls)
    if input.members_notified is not True:
        raise _not_notified(src, detail, ids, notice, mines=mining)
    async with source_ops.sources_lease(src.org, src.namespace):
        with sequential_reads():
            fresh = await source_ops._source_or_404(src.org, src.namespace, src.name)
            await source_ops._require_source_namespace(src.org, src.namespace)
            await source_ops._require_no_erasure(src.org, src.namespace)
        if fresh.source_id != src.source_id:
            raise SourceReplacedError(
                f"source {src.name!r} was removed and added again; confirm the current "
                "source's channels"
            )
        # The notice and its hash were built on `src`'s mining: one turned on meanwhile
        # would store a notice without mining as the one that names it.
        if await source_mines(fresh) != mining:
            raise OverloadedError(
                "the source changed during the confirmation; retry", retry_after_s=1
            )
        state = await state_of(fresh)
        detail = domain.json_object(state.get("detail", ""))
        rules = slack_follow.rules_by_origin(fresh.items)
        # A removed item's entries wait for nothing, though no turn dropped them yet.
        entries = {
            cid: e
            for cid, e in _stored_entries(detail).items()
            if isinstance(e, dict) and str(e.get("origin") or "") in rules
        }
        follow = rules.get("", slack_follow.FollowItem())
        confirmed = slack_follow.confirmations(detail.get("follow_confirmed"))
        unmined = mining_waiting(fresh, detail, mines=mining)
        for_mining = [cid for cid in ids if cid in unmined]
        followed = [cid for cid in ids if cid not in unmined]
        proposed = _require_waiting(followed, entries, confirmed, rules, digest)
        now = slack_domain.iso_second(utc_now())
        kept = {
            cid: {"at": c.at, "notice_sha256": c.notice_sha256}
            for cid, c in confirmed.items()
            if cid in entries
        }
        kept |= {cid: {"at": now, "notice_sha256": digest} for cid in followed}
        waiting, oldest = slack_follow.pending_summary(
            entries,
            slack_follow.confirmations(kept),
            follow,
            digest,
            named=not domain.private_slack(fresh),
        )
        keys: dict[str, Any] = {
            "follow_confirmed": kept,
            "follow_pending_count": waiting,
            "follow_pending_oldest": oldest,
        }
        if for_mining or slack_domain.MINING_CONFIRMED in detail:
            # An entry with no notice, which only an older build wrote, reads as that
            # build mined its source: never a per-item one, whose switch is in its controls.
            keys[slack_domain.MINING_CONFIRMED] = _mining_confirmed(
                detail, for_mining, now, digest, source_mines=served_mines(fresh)
            )
        request = await write_own(fresh, state, keys, ask=True)
        await source_ops.start_soon(fresh, state)
        keys |= request
    detail |= keys
    retention = controls.retention_days if controls is not None else 0
    stored = channels_answer(
        fresh, detail, mines=mining, backfill_days=backfill, retention_days=retention, notice=notice
    )
    view = await source_items_view.update_view(fresh, stored)
    return KnowledgeSourceUpdateOutput(
        name=fresh.name,
        items=source_items_view.apply_items(fresh.items, view),
        include=[],
        config={},
        repo=fresh.repo,
        **source_ops.options_shown(fresh),
        # A request narrowed to an audience is told of the channels its view shows.
        confirmed=source_items_view.audience_ids(ids, view),
        proposed_channels=source_items_view.audience_ids(proposed, view),
        channels=source_items_view.apply_channels(stored, view),
        counts_withheld=source_items_view.walk_withheld(view),
        backfill_days=backfill,
        read_floor_days=slack_domain.read_floor_days(backfill, retention),
        notice=notice,
    )


def _not_notified(
    src: KnowledgeSource, detail: dict[str, Any], ids: list[str], notice: str, *, mines: bool
) -> BadConfigError:
    """A confirmation's refusal without the attestation: the `notice` to post and each of
    `ids` with its name and status, from the sync state's `detail`, of a source that
    mines or not (`mines`). On a request narrowed to an audience it names each channel by
    the id the call sent."""
    entries = _stored_entries(detail)
    unmined = mining_waiting(src, detail, mines=mines)
    channels = [
        {
            "id": i,
            "name": str((entries.get(i) or {}).get("name") or ""),
            # Waiting for its notice or the mining one, or offered by the propose item.
            "status": slack_domain.MINING_PENDING_NOTICE
            if i in unmined
            else str((entries.get(i) or {}).get("follow") or "pending_notice"),
        }
        for i in ids
    ]
    return BadConfigError(
        MEMBERS_NOT_NOTIFIED,
        reason="members_not_notified",
        notice=notice,
        channels=source_items_view.refusal_channels(channels),
    )


def _mining_confirmed(
    detail: dict[str, Any], for_mining: list[str], now: str, digest: str, *, source_mines: bool
) -> dict[str, Any]:
    """The mining confirmations a confirmation writes: the stored ones no sync turn took
    yet (the channel's entry is not `named`, read as a source that mines when
    `source_mines`; a turn that takes one names it), and one per id of `for_mining`, given
    `now` for the notice of hash `digest`."""
    entries = _stored_entries(detail)
    held = slack_follow.confirmations(detail.get(slack_domain.MINING_CONFIRMED))
    kept = {
        cid: {"at": c.at, "notice_sha256": c.notice_sha256}
        for cid, c in held.items()
        if slack_domain.mining_hold(entries, cid, source_mines=source_mines) == "notice"
    }
    return kept | {cid: {"at": now, "notice_sha256": digest} for cid in for_mining}


def _confirmed_ids(src: KnowledgeSource, input: KnowledgeSourceUpdateInput) -> list[str]:
    """The channel ids a confirmation names, refused unless it is alone in its call and
    each is a channel id of this source: a private source's may start with G."""
    changes = (input.add_items, input.add_links, input.remove_items, input.remove_links)
    switches = (input.mine_decisions, input.repo, input.include, input.backfill_days)
    if any(changes) or input.read_again or input.optout_reaction is not None:
        raise BadConfigError(CONFIRM_ALONE)
    if input.kind_options is not None or any(v is not None for v in switches):
        raise BadConfigError(CONFIRM_ALONE)
    ids = domain.channel_ids(input.confirm_channels)
    pattern = PRIVATE_CHANNEL_ID_RE if domain.private_slack(src) else SLACK_CHANNEL_ID_RE
    if bad := next((i for i in ids if not pattern.fullmatch(i)), None):
        raise BadConfigError(
            f"confirm_channels: {domain.shown(bad)} is not a channel id of this source"
        )
    return ids


def _require_waiting(
    ids: list[str],
    entries: dict[str, Any],
    confirmed: dict[str, slack_follow.Confirmation],
    rules: Mapping[str, slack_follow.FollowItem],
    digest: str,
) -> list[str]:
    """The ones of `ids` a propose item offered; BAD_CONFIG `not_pending` naming every one
    that no longer waits for its notice (`slack_follow.waits`) or for an admin's
    confirmation (`slack_follow.awaits_confirmation`), so a client confirms the others
    again without them. One confirmed for a notice that changed since (`digest` is the
    current one's hash) still waits, a confirmed offer that waits for the app included;
    one its item's patterns (`rules`, by the entry's origin) no longer match does not.
    On a request narrowed to an audience the refusal names each channel by the id the
    call sent."""
    stale = []
    proposed = []
    for cid in ids:
        raw = entries.get(cid)
        entry = raw if isinstance(raw, dict) else {}
        conf, rule = confirmed.get(cid), rules.get(str(entry.get("origin") or ""))
        if rule is not None and entry.get("origin") == slack_follow.PROPOSE:
            if slack_follow.awaits_confirmation(entry, conf, rule, digest):
                proposed.append(cid)
                continue
        elif rule is not None and slack_follow.waits(entry, conf, rule, digest):
            continue
        stale.append(
            {
                "id": cid,
                "name": str(entry.get("name") or ""),
                "follow": str(entry.get("follow") or ""),
            }
        )
    if stale:
        raise BadConfigError(
            f"confirm_channels: {len(stale)} of the channels are no longer waiting for their "
            f"notice or proposed ({stale[0]['id']}, ...); confirm the others again without them",
            reason="not_pending",
            channels=source_items_view.refusal_channels(stale),
        )
    return proposed


async def update(
    src: KnowledgeSource, input: KnowledgeSourceUpdateInput
) -> KnowledgeSourceUpdateOutput:
    """Add, remove and read again a slack source's channels, set its follow and propose
    items, its switches, its backfill window and its opt-out reaction, or confirm the
    notice of its waiting and offered channels (`_confirm`). Every refusal runs and every
    added or read-again channel is found readable before the attestation is asked: without
    `members_notified` true, an update naming channels to add or read again, or widening
    the window, answers the notice and writes nothing. Turning mining on waits for every
    live process to hold unmined the read channels whose members were not told of it; its
    answer lists them with the notice to post, and says so (`hint`). On a request narrowed
    to an audience the probe names and counts, a confirmation names, and the hint is
    decided over, the channels its view shows."""
    if input.confirm_channels:
        return await _confirm(src, input)
    require_private_unchanged(input)
    name = optout_asked(input)
    sent = source_ops.sent_options(input.kind_options)
    # Refused before the gate; only the sent keys, which the write lays over the stored ones.
    options = kinds.parse_kind_options("slack", sent, prior={})
    # The shapes the call writes: the items after it, the options it sends and the window.
    # A follow or propose item it removes opens no gate.
    private = domain.private_slack(src)
    added = source_ops._items_of("slack", input.add_items, input.add_links, "add_", private=private)
    domain.require_propose_patterns(added, "add_items")
    removed = source_ops._items_of(
        "slack", input.remove_items, input.remove_links, "remove_", private=private
    )
    dropped = {i["type"] for i in removed if i["type"] != "channel"}
    held = [i for i in src.items if i["type"] not in dropped]
    config = src.config
    if input.backfill_days is not None:
        config = {**config, "backfill_days": input.backfill_days}
    gate = source_gates.gate_of("slack", [*held, *added], sent, config)
    controls = SOURCE_CONTROLS_MIGRATION if name is not None else 0
    # An older build's mining leg would mine every read channel, whatever its notice said.
    mining = SLACK_MINING_NOTICE_MIGRATION if _turns_on(src, input) else 0
    await source_gates.require_fleet(max(gate, controls, mining))
    # The mining the attested notice names: one turned on during the probe refuses the write.
    probed_mining = await source_mines(src)
    change = await _change(src, input, added, removed, options)
    await _require_attested_update(src, input, change)
    optout = name if name is not None and await _optout_change(src, input, name) else None
    title = await source_notices.attested_title(
        src.org, src.namespace, input.members_notified is True
    )
    now = utc_now()
    stamped = stamp(change.new, now)
    at = slack_domain.iso_second(now)
    items = [{**i, "read_from": at} if i["id"] in change.again else i for i in change.kept]
    items += stamped
    singles = [
        (change.follow, change.follow_changed),
        (change.propose, change.propose_changed),
    ]
    shown = stamped + [i for i, changed in singles if changed and i is not None]
    items += [i for i, _ in singles if i is not None]
    updated, detail = await _write(src, input, change, items, stamped, optout, probed_mining)
    # The notice as it reads now, so a client can tell when the update changed it.
    in_force = await _controls(updated)
    backfill = change.backfill
    mining = notice_mines(updated, in_force)
    notice = _source_notice(
        title,
        in_force,
        backfill_days=backfill,
        mining=mining,
        audience=audience_of(updated.kind_options),
    )
    retention = in_force.retention_days if in_force is not None else 0
    channels = channels_answer(
        updated,
        detail,
        mines=mining,
        backfill_days=backfill,
        retention_days=retention,
        notice=notice,
    )
    # The channels the call removed are judged as their items were, by id.
    judged = [*channels, *source_items_view.item_channels(change.removed)]
    view = await source_items_view.update_view(updated, judged)
    # A request narrowed to an audience is told of the channels its view shows.
    probed = source_items_view.audience_channels(change.probe.channels, view)
    unshown = len(change.probe.channels) - len(probed)
    counted = source_items_view.audience_channels(channels, view)
    unmined = any(c.status == slack_domain.MINING_PENDING_NOTICE for c in counted)
    return KnowledgeSourceUpdateOutput(
        name=updated.name,
        items=source_items_view.apply_items(updated.items, view),
        include=[],
        config={},
        added=source_items_view.apply_items(shown, view),
        removed=source_items_view.apply_items(change.removed, view),
        probe=change.probe.model_copy(
            update={"channels": probed, "checked": change.probe.checked - unshown}
        ),
        repo=updated.repo,
        **source_ops.options_shown(updated),
        channels=source_items_view.apply_channels(channels, view),
        counts_withheld=source_items_view.walk_withheld(view),
        backfill_days=backfill,
        read_floor_days=slack_domain.read_floor_days(backfill, retention),
        notice=notice,
        optout_reaction=optout,
        hint=MINING_NOTICE_HINT if _turns_on(src, input) and unmined else "",
    )


__all__ = [
    "ACCESS_FIXED",
    "ADD_THE_APP",
    "CONFIRM_ALONE",
    "MEMBERS_NOT_NOTIFIED",
    "MINING_NOTICE_HINT",
    "NOTICE_CHANGED",
    "OPTOUT_NAME",
    "OPTOUT_SCOPE",
    "PRIVATE_OFF",
    "READ_AT_NEXT_SYNC",
    "WAITS_FOR_A_PLACE",
    "MiningWait",
    "add_answer",
    "audience_of",
    "channels_answer",
    "check_summary",
    "config_copy",
    "config_of",
    "follow_answer",
    "follow_notice",
    "follow_notice_sha256",
    "follow_states",
    "initial_state",
    "listed",
    "mining_waiting",
    "notice_for",
    "optout_asked",
    "probe_for_add",
    "propose_answer",
    "require_add_fields",
    "require_attested",
    "require_channels_readable",
    "require_one_audience",
    "require_private_allowed",
    "require_private_unchanged",
    "require_rule_scopes",
    "stamp",
    "state_of",
    "update",
    "write_own",
]
