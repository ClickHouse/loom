"""Whether the people whose words a source's documents hold were told that a language model
reads them (docs/features/knowledge.md#a-sources-mining-state): the one answer every model
read of a source's words takes, the decision mining worker's and `loom decisions
extract`'s among them. A chat document is told once its channel was confirmed under a
notice that names mining (`mining.notice_hold`); a document of any other kind needs no
notice. A copy in a namespace's mirror is read only for a source that may mine at all
(`copy_refusal`): never for a person's connected account.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from typing import Any, Final

from server.knowledge.app import mirrors, slack_sources
from server.knowledge.domain import mining
from server.knowledge.domain.document_access import source_id
from server.knowledge.domain.slack import MiningHold, channel_of
from server.knowledge.domain.sources import CHAT_KIND, MIRROR_ACCESS, KnowledgeSource
from server.knowledge.store import sources as store

# Why a mirror's copy whose source no longer keeps copies there, or is gone, is not mined.
NO_SOURCE: Final = (
    "No active source of its namespace keeps this copy in the namespace's mirror, so it is "
    "not mined for decisions."
)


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


async def copy_refusal(org: str, mirror: str, namespace: str, uri: str, tags: Sequence[str]) -> str:
    """Why the copy at `uri` with `tags` in `mirror`, a mirror of `namespace`, is never
    mined, as a sentence: the `mining.refusal` of its source, the active source of
    `namespace` its ownership tag names (`document_access.source_id`) that keeps its
    copies in a mirror, such as a person's connected account; `NO_SOURCE` with no such
    source, or one whose copies live in another mirror than `mirror` (`mirrors.homed`),
    which no read of the namespace serves; '' when it may be mined. The decision mining
    worker mines only a source that may mine, at its home, and an operator's run takes the
    same answer. One read of the source registry, none for a copy that names no source,
    then one of the namespace's live mirror for a source that may mine. A failed read
    raises."""
    sid = source_id(uri, tags)
    found = await store.latest_by_id(org, [sid]) if sid else []
    src = next((s for s in found if (s.source_id, s.namespace) == (sid, namespace)), None)
    if src is None or not src.active or src.access not in MIRROR_ACCESS:
        return NO_SOURCE
    if why := mining.refusal(src):
        return why
    return "" if (await mirrors.homed(src)).mirror == mirror else NO_SOURCE


async def told_of_model_reading(org: str, src: KnowledgeSource, uri: str) -> bool:
    """Whether the people whose words the document of `src` at `uri` holds were told that a
    language model reads them: False for a chat document whose channel waits for a notice
    that names mining, or that the source records no entry for; True once such a notice
    was confirmed in its channel, and for every kind without channel notices. A failed read
    raises, so a caller that cannot tell reads nothing."""
    return not await notice_hold(org, src, uri)


__all__ = [
    "NO_SOURCE",
    "copy_mining_hold",
    "copy_refusal",
    "notice_hold",
    "notice_holds",
    "told_of_model_reading",
]
