"""Whether the people whose words a source's documents hold were told that a language model
reads them (docs/features/knowledge.md#a-sources-mining-state): the one answer every model
read of a source's words takes, the decision mining worker's and `loom decisions
extract`'s among them. A chat document is told once its channel was confirmed under a
notice that names mining (`mining.notice_hold`); a document of any other kind needs no
notice.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

from server.knowledge.app import slack_sources
from server.knowledge.domain import mining
from server.knowledge.domain.slack import MiningHold, channel_of
from server.knowledge.domain.sources import CHAT_KIND, KnowledgeSource
from server.knowledge.store import sources as store


async def notice_holds(
    org: str, src: KnowledgeSource, uris: Iterable[str]
) -> dict[str, MiningHold]:
    """`mining.notice_hold` of each document of `src` at `uris`, from one read of the
    source's sync state as it stands (`slack_sources.follow_states`, a read that takes no
    lease, under the namespace's mirror for a mirrored source); no read for a source of
    another kind. A failed read raises."""
    entries: Mapping[str, Any] = {}
    if src.kind == CHAT_KIND:
        states = await slack_sources.follow_states(org, src.namespace, [src])
        entries = mining.notice_entries(src, states.get(src.source_id, {}))
    return {uri: mining.notice_hold(src, uri, entries) for uri in uris}


async def notice_hold(org: str, src: KnowledgeSource, uri: str) -> MiningHold:
    """`notice_holds` of the one document of `src` at `uri`."""
    return (await notice_holds(org, src, (uri,)))[uri]


async def copy_mining_hold(
    org: str, namespace: str, source_uri: str, metadata: Mapping[str, Any]
) -> MiningHold:
    """`notice_hold` of a Slack copy in `namespace`, as the source its `source_name` names
    there holds it: `notice` while its channel's members were not told that a model reads
    it, `no_entry` when no such Slack source records an entry for its channel. '' for a
    document of another address. A failed read raises."""
    if not channel_of(source_uri):
        return ""
    name = str(metadata.get("source_name") or "")
    src = await store.get_source(org, namespace, name) if name else None
    if src is None or src.kind != CHAT_KIND:
        return "no_entry"
    return await notice_hold(org, src, source_uri)


async def told_of_model_reading(org: str, src: KnowledgeSource, uri: str) -> bool:
    """Whether the people whose words the document of `src` at `uri` holds were told that a
    language model reads them: False for a chat document whose channel waits for a notice
    that names mining, or that the source records no entry for; True once such a notice
    was confirmed in its channel, and for every kind without channel notices. A failed read
    raises, so a caller that cannot tell reads nothing."""
    return not await notice_hold(org, src, uri)


__all__ = ["copy_mining_hold", "notice_hold", "notice_holds", "told_of_model_reading"]
