"""One sync turn of a `slack` source: it checks the token and each channel, and reads no
message.

The token's scopes are checked before anything else (`slack.auth_test`), then its
workspace against the source's: the `team_id` of the row, else of the sync state's copy,
else of the documents stored. With none of them the token's workspace is recorded.

Each channel's status follows docs/architecture/document-sources.md: a stopped one
(private, shared with another organisation, deleted, or the app removed from it) is
never looked up again until it is read again; the others are found in the list of the
app's channels, else with one paced lookup each. A channel Slack no longer shows is
confirmed gone with one history read before it is recorded so. One channel's failure
fails the turn and leaves that channel's entry as it was. A `Retry-After` ends the turn
`rate_limited` and records when the next one may ask Slack again (`next_due_at`).

The channels' entries (`slack_channels`) and the copy of the config (`slack_config`) are
written however the turn ends.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from server.clients import slack
from server.core.datetimes import utc_now
from server.knowledge.app import slack_sources
from server.knowledge.app import source_sync as sync
from server.knowledge.app import sources as source_ops
from server.knowledge.domain import slack as slack_domain
from server.knowledge.domain.sources import KnowledgeSource, home, json_object
from server.knowledge.store import sources as store

APP_CHANNEL_PAGES = 5  # not a setting: users.conversations pages a channel check reads
MAX_WAIT_S = 3600  # not a setting: the longest Retry-After honoured


async def turn(src: KnowledgeSource, state: dict[str, str], run: sync.Pass) -> sync.TurnResult:
    """Check the token and each channel."""
    detail = json_object(state.get("detail", ""))
    result = sync.TurnResult()
    entries = _entries(detail, src)
    result.kind_state["slack_channels"] = entries
    now = utc_now()
    due = _stored_time(detail.get("next_due_at"))
    if due is not None and due > now:
        # Slack asked this token to wait: nothing is sent before then.
        result.fail("rate_limited", "rate_limited")
        return result
    result.kind_state["next_due_at"] = ""
    credential = source_ops.credential_of(src)
    if not credential:
        # Fail closed: a credential that no longer opens is never read as "no auth".
        result.fail("credential_invalid", "the stored credential no longer opens; rotate it")
        return result
    config = slack_sources.config_of(src, detail)
    result.kind_state["slack_config"] = _config_copy(config)
    try:
        token = slack.parse_credential(credential)
        auth = await slack.auth_test(token)
        team = str(config.get("team_id") or "") or await _team_of_documents(src)
        if team and team != auth.team_id:
            result.fail("credential_invalid", "the token belongs to another workspace; rotate it")
            return result
        result.kind_state["slack_config"] = _config_copy({**config, "team_id": auth.team_id})
        await _probe_channels(src, token, entries, result, config=config, now=now)
    except slack.Throttled as e:
        _limited(result, e, now)
    except slack.CredentialRefused as e:
        result.fail("credential_invalid", sync.client_error(e))
    except slack.VendorError as e:
        result.fail("failed", sync.client_error(e))
    return result


def _config_copy(config: dict[str, Any]) -> dict[str, Any]:
    return {"team_id": str(config.get("team_id") or ""), "backfill_days": config["backfill_days"]}


def _stored_time(value: Any) -> datetime | None:
    """A stored ISO time with its offset; None for anything else."""
    try:
        at = datetime.fromisoformat(str(value or ""))
    except ValueError:
        return None
    return at if at.tzinfo is not None else None


def _limited(result: sync.TurnResult, e: slack.Throttled, now: datetime) -> None:
    """End the turn rate-limited, recording when Slack lets the token ask again."""
    result.fail("rate_limited", "rate_limited")
    wait_s = min(max(e.retry_after_s, 1), MAX_WAIT_S)
    due = (now + timedelta(seconds=wait_s)).replace(microsecond=0)
    result.kind_state["next_due_at"] = due.isoformat()


def _entries(detail: dict[str, Any], src: KnowledgeSource) -> dict[str, dict[str, Any]]:
    """Each channel's entry for this turn, in item order. An entry made for another
    `read_from` (the channel was read again) starts over, keeping its name and when it
    was last seen stopped. An entry of a channel the source no longer holds is dropped,
    unless it is stopped and a later build has not finished removing its documents."""
    raw = detail.get("slack_channels")
    stored = raw if isinstance(raw, dict) else {}
    entries: dict[str, dict[str, Any]] = {}
    for item in src.items:
        channel, read_from = str(item.get("id") or ""), str(item.get("read_from") or "")
        prev = stored.get(channel)
        entry = slack_domain.channel_entry(prev if isinstance(prev, dict) else None)
        if entry["read_from"] != read_from:
            entry = slack_domain.channel_entry(
                read_from=read_from, name=entry["name"], stopped_at=entry["stopped_at"]
            )
        entries[channel] = entry
    for channel, prev in stored.items():
        if (
            channel not in entries
            and isinstance(prev, dict)
            and prev.get("status") in slack_domain.STOPPED
            and prev.get("removal") != "done"
        ):
            entries[channel] = slack_domain.channel_entry(prev)
    return entries


async def _team_of_documents(src: KnowledgeSource) -> str:
    """The workspace of the source's stored documents, '' when it holds none. Asked only
    when neither the row nor the sync state names one: a token of another workspace must
    not be recorded as the source's while documents of the first are stored."""
    for copy in await store.every_copy(src.org, *home(src)):
        found = slack_domain.parse_address(str(copy.get("source_uri") or ""))
        if found is not None:
            return found.team_id
    return ""


async def _app_channels(token: str) -> dict[str, slack.ChannelInfo]:
    """The public channels the app is in, by id, from at most APP_CHANNEL_PAGES pages."""
    found: dict[str, slack.ChannelInfo] = {}
    cursor = ""
    for _ in range(APP_CHANNEL_PAGES):
        page, cursor = await slack.app_channels(token, cursor=cursor)
        found.update((c.id, c) for c in page)
        if not cursor:
            break
    return found


async def _probe_channels(
    src: KnowledgeSource,
    token: str,
    entries: dict[str, dict[str, Any]],
    result: sync.TurnResult,
    *,
    config: dict[str, Any],
    now: datetime,
) -> None:
    """Each held channel's status, into its entry. A Retry-After or a refused token
    raises; one channel's other failure fails the turn, its entry unchanged."""
    channels = [str(i.get("id") or "") for i in src.items]
    looked_up = [c for c in channels if entries[c]["status"] not in slack_domain.STOPPED]
    listed: dict[str, slack.ChannelInfo] = {}
    if looked_up:
        try:
            listed = await _app_channels(token)
        except (slack.Throttled, slack.CredentialRefused):
            raise
        except slack.VendorError as e:
            # No channel is checked this turn: the state stays as it was.
            result.fail("failed", sync.client_error(e))
            return
    stopped_at = now.replace(microsecond=0).isoformat()
    for channel in channels:
        entry = entries[channel]
        if entry["status"] in slack_domain.STOPPED:
            if entry["status"] == "not_in_channel":
                result.fail("failed", f"not_in_channel: #{entry['name'] or channel}")
            continue
        try:
            status, name = await _status_of(token, channel, listed.get(channel), entry, config)
        except (slack.Throttled, slack.CredentialRefused):
            raise
        except slack.VendorError as e:
            result.fail("failed", sync.client_error(e))
            continue
        if status is None:
            result.fail("failed", f"#{entry['name'] or channel}: Slack no longer shows it")
            continue
        changes = {"status": status, "name": name or entry["name"]}
        if status in ("channel_private", "channel_external"):
            changes["stopped_at"] = stopped_at
        entries[channel] = slack_domain.channel_entry(entry, **changes)
        if status == "not_in_channel":
            result.fail("failed", f"not_in_channel: #{changes['name'] or channel}")


async def _status_of(
    token: str,
    channel: str,
    info: slack.ChannelInfo | None,
    entry: dict[str, Any],
    config: dict[str, Any],
) -> tuple[str | None, str]:
    """A channel's status and name; None when Slack's answers do not settle it."""
    try:
        if info is None:
            info = await slack.channel_info(token, channel)
    except slack.ChannelNotFound:
        return await _confirm_gone(token, channel, entry, config), ""
    except slack.MissingScope as e:
        if not e.needed.startswith("groups:"):
            raise
        return "channel_private", ""
    status = slack_domain.channel_status(
        private=info.is_private,
        external=info.is_external,
        archived=info.is_archived,
        member=info.is_member,
    )
    return status, info.name


async def _confirm_gone(
    token: str, channel: str, entry: dict[str, Any], config: dict[str, Any]
) -> str | None:
    """Whether a channel Slack's lookup did not find is deleted (`channel_not_found`)
    or turned private, by one history read; None for any other answer."""
    floor = slack_domain.read_floor(entry["read_from"], config["backfill_days"])
    oldest = slack_domain.ts_of(floor or utc_now())
    try:
        await slack.history(token, channel, oldest=oldest, limit=1)
    except slack.ChannelNotFound:
        return "channel_not_found"
    except slack.MissingScope as e:
        if not e.needed.startswith("groups:"):
            raise
        return "channel_private"
    except (slack.Throttled, slack.CredentialRefused):
        raise
    except slack.VendorError:
        return None
    # The history answers: the lookup's answer was not the channel's state.
    return None


__all__ = ["APP_CHANNEL_PAGES", "MAX_WAIT_S", "turn"]
