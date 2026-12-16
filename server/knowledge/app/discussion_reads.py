"""What another plane reads of a meeting or chat document beside its text: its turn maps,
the facts a decision mined from it shows, and where its words were said.

The one app-layer wrapper of the turn-map store (`server.memory.app` and
`server.erasure.app` never import a knowledge store). No role is checked here: a caller
passes a namespace it has authorized.
"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from server.knowledge.app import copy_freshness, document_state
from server.knowledge.domain import source_fields
from server.knowledge.domain.discussion import TurnMap
from server.knowledge.domain.sources import json_object
from server.knowledge.store import discussion_turns
from server.knowledge.store import documents as documents_repo
from server.memory.domain.lineage import item_time_of, item_type_of, origin_of, source_name_of


async def turn_maps(
    org: str, namespace: str, pairs: Sequence[tuple[str, int]]
) -> dict[tuple[str, int], TurnMap]:
    """The map of each `(source_uri, revision)` pair that has one, turns included, as the
    store answers it."""
    return await discussion_turns.turn_maps(org, namespace, pairs)


@dataclass(frozen=True, slots=True)
class ItemFacts:
    """A live meeting, chat or document as a decision mined from it shows it."""

    source_uri: str
    revision: int  # the live head's
    title: str
    topic: str  # the newest turn map's; '' without one
    item_time: datetime | None
    source_name: str  # the first `source:<name>` tag; '' without one
    source_link: str  # the document's own link, as knowledge.get serves it
    recording_link: str  # the newest turn map's; '' when off or absent
    participant_emails: frozenset[str]  # lower-cased; for matching a caller, never served
    # The newest turn map's recording files: more than 1 for a meeting stopped and
    # started, 1 for one recording, 0 for chat, a Meet export or no map.
    recording_files: int


def _facts(uri: str, head: dict[str, Any], turn: dict[str, Any] | None) -> ItemFacts:
    raw = head.get("metadata")
    metadata = raw if isinstance(raw, dict) else json_object(str(raw or ""))
    link, _date = source_fields.served(metadata.get(source_fields.LINK_KEY), None)
    turn = turn or {}
    return ItemFacts(
        source_uri=uri,
        revision=int(head.get("revision") or 0),
        title=str(head.get("title") or ""),
        topic=str(turn.get("topic") or ""),
        item_time=item_time_of(metadata),
        source_name=source_name_of(list(head.get("tags") or ())),
        source_link=link or "",
        recording_link=str(turn.get("recording_link") or ""),
        participant_emails=frozenset(str(e).lower() for e in turn.get("participant_emails") or ()),
        recording_files=int(turn.get("recording_files") or 0),
    )


async def item_facts(org: str, namespace: str, uris: Sequence[str]) -> dict[str, ItemFacts]:
    """The facts of each live document among `uris` (at most 1,000 a call); a uri with no
    live head, or a copy the namespace's reads withhold, is absent. Two statements side by
    side: the newest turn maps' headers and the heads' labels."""
    wanted = await copy_freshness.served(org, namespace, sorted(set(uris)))
    if not wanted:
        return {}
    turns, heads = await asyncio.gather(
        discussion_turns.item_rows(org, namespace, wanted),
        documents_repo.head_labels(org, namespace, wanted),
    )
    return {uri: _facts(uri, head, turns.get(uri)) for uri, head in heads.items()}


async def document_origins(
    org: str, namespace: str, uris: Sequence[str]
) -> dict[str, tuple[str, str, datetime | None]]:
    """uri -> (origin, item type, item time) of every head among `uris`, a deleted one
    included: the read the lineage worker's edge backfill makes, so a decision reads the
    same origin before and after its edge is written."""
    heads = await document_state.head_facts(org, namespace, uris)
    return {
        uri: (origin_of(h.metadata), item_type_of(h.metadata), item_time_of(h.metadata))
        for uri, h in heads.items()
    }


__all__ = ["ItemFacts", "document_origins", "item_facts", "turn_maps"]
