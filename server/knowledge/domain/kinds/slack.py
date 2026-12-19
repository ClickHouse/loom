"""The `slack` kind's spec: its threads and channel-days, their origin locator and when a
copy was last confirmed current. Pure: rendering stays in `server.knowledge.domain.slack`.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timedelta
from typing import Any

from server.core.datetimes import parse_iso_aware
from server.knowledge.domain import slack
from server.knowledge.domain.kinds.base import (
    AUTHOR_TAGS,
    FACET_PREFIXES,
    KindLag,
    KindSpec,
    capabilities,
)
from server.knowledge.domain.source_contract import FRESHNESS_TARGET_S, Terms
from server.knowledge.domain.sources import ITEM_FIELDS

_RELIST = timedelta(seconds=slack.RELIST_S)


def document_id(source_uri: str, metadata: Mapping[str, Any]) -> Mapping[str, str] | None:
    """`{team, channel, thread_ts}` of a thread, `{team, channel, day}` of a channel-day;
    None for an address that is neither."""
    a = slack.parse_address(source_uri)
    if a is None:
        return None
    where = {"thread_ts": a.thread_ts} if a.day is None else {"day": a.day.isoformat()}
    return {"team": a.team_id, "channel": a.channel_id, **where}


def synced_at(detail: Mapping[str, Any], source_uri: str) -> datetime | None:
    """The channel's last recent listing (its entry's `since`) for an item that listing
    reads again, one whose thread starts or day falls on its last `RELIST_S` of days;
    else the channel's last finished walk (`walked_at`). None without the channel's
    entry."""
    a = slack.parse_address(source_uri)
    channels = detail.get("slack_channels")
    if a is None or not isinstance(channels, Mapping):
        return None
    entry = channels.get(a.channel_id)
    if not isinstance(entry, Mapping):
        return None
    since = slack.parse_ts(str(entry.get("since") or ""))
    start = slack.day_start(a.day) if a.day is not None else slack.parse_ts(a.thread_ts)
    if since is not None and start is not None:
        if start >= slack.day_start(slack.utc_day(since - _RELIST)):
            return since
    return parse_iso_aware(entry.get("walked_at"))


SPEC = KindSpec(
    kind="slack",
    item_types=tuple(ITEM_FIELDS["slack"]),
    document_item_types=frozenset({"slack_thread", "slack_channel_day"}),
    options=(AUTHOR_TAGS,),
    author_tags_default=frozenset(),
    ceiling=Terms("allowed"),
    capabilities=capabilities(
        listing="Y",
        list_changes="Y",
        removal_evidence="Y",
        complete_enumeration="Y",
        document_permissions="Y",
        identities="Y",
        service_auth="Y",
        live_ops="Y",
        revisions="Y",
        subscriptions="N",
    ),
    # The words are its private channels' (`source_contract.NATIVE_WORDS`); the public
    # channels it reads are shown to the whole namespace, so it has no permission bound.
    lag=KindLag(
        freshness_target_s=FRESHNESS_TARGET_S["slack"], deletion_s=26 * 3600, permissions_s=None
    ),
    facet_prefixes=("channel:", *FACET_PREFIXES),
    kind_tag_prefixes=(),
    document_id=document_id,
    synced_at=synced_at,
)

__all__ = ["SPEC", "document_id", "synced_at"]
