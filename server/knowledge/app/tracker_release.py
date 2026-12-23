"""What a released legal hold lets go of a `linear` source's documents
(docs/architecture/document-sources.md, "Tracker teams and workspaces";
docs/architecture/legal-holds.md, "The release leg").

Registered at import for the release leg of `knowledge_source_governance`
(`hold_release.EVALUATOR_MODULES`):

- `channel_change`: every record is removed. Each was written when the document's team,
  or the team its issue moved into, is private or no longer seen by the key, or when its
  customer requests left a namespace that is no longer restricted; a later full listing
  writes the document again if the source may read it by then.
"""

from __future__ import annotations

from collections.abc import Sequence

from server.knowledge.app import hold_release
from server.knowledge.app.hold_release import Verdict
from server.knowledge.domain.removals import Removal
from server.knowledge.domain.sources import KnowledgeSource


async def channel_change(
    src: KnowledgeSource | None, removals: Sequence[Removal]
) -> dict[str, Verdict]:
    """Remove every record: privacy first, and nothing is asked of the tracker."""
    return {r.removal_id: "remove" for r in removals}


hold_release.register("linear", "channel_change", channel_change)


__all__ = ["channel_change"]
