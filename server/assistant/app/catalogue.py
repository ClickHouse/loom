"""The catalogue an answer reads before it plans: the cards of the sources, registrations
and repository document sets its namespaces hold, as `knowledge.catalog` serves them to
the answer's token. The cards decide whether the answer runs in corpus mode
(`corpus_of`). The read is the answer's own and leaves no receipt; one that fails leaves
the answer outside corpus mode, never in a wider one."""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final

from server.assistant.app.tools import Tools
from server.assistant.domain import corpus
from server.core.ch import query_tag
from server.core.error_summary import error_summary
from server.knowledge.api.models_catalog import CATALOG_NAMESPACES_MAX

log = logging.getLogger(__name__)

# The optional card part an answer reads beside the base fields, with its items counted
# and not listed: the least request whose reply lists repository document sets beside
# the sources. Corpus mode reads only each card's type, so the request asks for no
# other part (`clocks`, `data_sets`) and no item list; a reader of those adds them here.
_FIELDS: Final = ("items",)
# Not a setting: a guard on a malformed reply, larger than any catalogue the op serves.
_MAX_BYTES: Final = 2_000_000


@dataclass(frozen=True)
class CatalogueRead:
    """What the catalogue read returned: every card as served, of every type (`source`,
    `registration`, `repository_set`), whether a reply was cut short (`more`), and whether
    the read failed, in which case it holds no card."""

    cards: tuple[Mapping[str, Any], ...]
    more: bool
    failed: bool


async def read(tools: Tools, namespaces: Sequence[str]) -> CatalogueRead:
    """The catalogue of `namespaces`, in set order, one `knowledge.catalog` request per
    1 + CATALOG_NAMESPACES_MAX names: the chunk's first name as `namespace` and the rest
    as `namespaces`. A failed request fails the whole read, so a partial catalogue never
    decides corpus mode."""
    step = 1 + CATALOG_NAMESPACES_MAX
    replies: list[dict[str, Any]] = []
    with query_tag("assistant.catalogue.read"):
        try:
            for start in range(0, len(namespaces), step):
                chunk = namespaces[start : start + step]
                body = {
                    "org": tools.org,
                    "namespace": chunk[0],
                    "namespaces": list(chunk[1:]),
                    "include_items": False,
                    "fields": list(_FIELDS),
                }
                replies.append(await tools.read_op("knowledge.catalog", body, max_bytes=_MAX_BYTES))
        except Exception as e:  # noqa: BLE001 — an unread catalogue runs the plan outside corpus mode, never a wider one
            log.info("assistant catalogue unread: %s", error_summary(e))
            return CatalogueRead((), more=False, failed=True)
    cards = tuple(
        card
        for reply in replies
        for key in ("sources", "repository_sets")
        if isinstance(listed := reply.get(key), list)
        for card in listed
        if isinstance(card, dict)
    )
    return CatalogueRead(cards, any(r.get("truncated") is True for r in replies), failed=False)


def corpus_of(catalogue: CatalogueRead) -> bool:
    """Whether the answer runs in corpus mode: its catalogue was read and holds a source
    card or a repository document set's."""
    if catalogue.failed:
        return False
    types = [card.get("type") for card in catalogue.cards]
    return corpus.is_corpus(
        sources=types.count("source"),
        repository_document_sets=types.count("repository_set"),
    )


__all__ = ["CatalogueRead", "corpus_of", "read"]
