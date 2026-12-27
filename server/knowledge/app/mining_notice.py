"""Whether the people whose words a source's documents hold were told that a language model
reads them (docs/features/knowledge.md#a-sources-mining-state): the one answer every model
read of a source's words takes, the decision mining worker's and `loom decisions
extract`'s among them. A chat document is told once its channel was confirmed under a
notice that names mining (`mining.notice_hold`); a document of any other kind needs no
notice.
"""

from __future__ import annotations

from server.knowledge.app import slack_sources
from server.knowledge.domain import mining
from server.knowledge.domain.slack import MiningHold
from server.knowledge.domain.sources import CHAT_KIND, KnowledgeSource


async def notice_hold(org: str, src: KnowledgeSource, uri: str) -> MiningHold:
    """`mining.notice_hold` of the document of `src` at `uri`, from the source's sync state
    as it stands (`slack_sources.follow_states`, a read that takes no lease, under the
    namespace's mirror for a mirrored source); no read for a source of another kind. A
    failed read raises."""
    if src.kind != CHAT_KIND:
        return ""
    states = await slack_sources.follow_states(org, src.namespace, [src])
    return mining.notice_hold(src, uri, mining.notice_entries(src, states.get(src.source_id, {})))


async def told_of_model_reading(org: str, src: KnowledgeSource, uri: str) -> bool:
    """Whether the people whose words the document of `src` at `uri` holds were told that a
    language model reads them: False for a chat document whose channel waits for a notice
    that names mining, or that the source records no entry for; True once such a notice
    was confirmed in its channel, and for every kind without channel notices. A failed read
    raises, so a caller that cannot tell reads nothing."""
    return not await notice_hold(org, src, uri)


__all__ = ["notice_hold", "told_of_model_reading"]
