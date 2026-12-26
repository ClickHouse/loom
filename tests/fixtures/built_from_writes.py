"""The document write funnel over documents in memory (`DocumentWrites`), with
`derived_from` lists that resolve: every source of a list resolves at revision 2 in
namespace `n`, and each write's effects are recorded, each answering one cleared source
mark (CLEARED).

    world = BuiltFromWrites(monkeypatch)
    await writes.handle_knowledge_upsert(body)
    world.documents["doc-a"].source_class
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

import pytest

from server.knowledge.api.models_anchors import MarkRef
from server.knowledge.app import document_effects, link_targets
from server.knowledge.app.anchoring import AnchorOutcome
from server.knowledge.app.document_effects import WriteContext
from server.knowledge.app.link_targets import LinkEntry, LinkPlan, ResolvedSource
from server.knowledge.domain.document_links import TargetHead, target_key
from tests.unit.document_store_fake import DocumentWrites

SOURCE = "kb/source.md"
CLEARED = MarkRef(mark_id="m1", section="", cause="source", parts=[f"knowledge:n/{SOURCE}"])


def plan(sent: Sequence[Any] | None) -> LinkPlan | None:
    """The link plan of a `derived_from` list as sent: each source at revision 2."""
    if sent is None:
        return None
    head = TargetHead(2, "h2", "-", False)
    return LinkPlan(
        tuple(
            ResolvedSource(i, "n", s.source_uri, target_key("o", "n", s.source_uri), 2, head)
            for i, s in enumerate(sent)
        )
    )


class BuiltFromWrites(DocumentWrites):
    """`DocumentWrites` whose `derived_from` lists resolve to their sources at revision 2,
    and whose effects are recorded, each answering one cleared source mark."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        super().__init__(monkeypatch)
        self.effects: list[WriteContext] = []

        async def resolve(
            org: str, ns: str, uri: str, *, derived_from: Any, **_: Any
        ) -> LinkPlan | None:
            return plan(derived_from)

        async def resolve_many(
            org: str, ns: str, entries: Sequence[LinkEntry]
        ) -> list[LinkPlan | None]:
            return [plan(e.derived_from) for e in entries]

        async def effects(ctxs: Sequence[WriteContext]) -> list[AnchorOutcome]:
            self.effects += ctxs
            return [AnchorOutcome(marks_cleared=[CLEARED]) for _ in ctxs]

        monkeypatch.setattr(link_targets, "resolve", resolve)
        monkeypatch.setattr(link_targets, "resolve_many", resolve_many)
        monkeypatch.setattr(document_effects, "after_publish_many", effects)
