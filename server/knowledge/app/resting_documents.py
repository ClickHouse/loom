"""The documents that rest on a decision (a live `rests_on` edge to its key), as the caller
may know of them: what decision.record and decision.outcome name when they change a
decision, and what memory.backlinks lists for a decision key."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Final

from server.knowledge.app import link_targets, links_read
from server.knowledge.store import document_links
from server.memory.api.models_decision import RestingDocumentOut

RESTING_LISTED: Final = 20  # not a setting: the documents an answer lists
# Not a setting: the resting documents an answer reads, readable or not.
RESTING_COUNTED: Final = 1000


@dataclass(frozen=True)
class RestingDocuments:
    listed: list[RestingDocumentOut]
    total: int

    def sentence(self, keys: Sequence[str]) -> str:
        """`3 documents rest on decision:<hex>, which this call changed: <titles>. Tell the
        user; update the ones you wrote with knowledge.upsert.`; one document `1 document
        rests on`, several keys `decision:a and decision:b`, the titles joined by `; ` with
        `and n more` past those listed."""
        rest = "1 document rests" if self.total == 1 else f"{self.total} documents rest"
        titles = "; ".join(d.title for d in self.listed)
        more = self.total - len(self.listed)
        if more > 0:
            titles += f" and {more} more"
        return (
            f"{rest} on {_joined(keys)}, which this call changed: {titles}. "
            "Tell the user; update the ones you wrote with knowledge.upsert."
        )


NONE_RESTING: Final = RestingDocuments([], 0)


def _joined(keys: Sequence[str]) -> str:
    """`a`, `a and b`, `a, b and c`: `sentence` is only called with the keys that changed."""
    *head, last = keys
    return f"{', '.join(head)} and {last}" if head else last


async def resting_documents(
    org: str, namespace: str, keys: Sequence[str], *, cap: int = RESTING_LISTED
) -> RestingDocuments:
    """Of the first RESTING_COUNTED documents in (namespace, source_uri) order that rest on
    any of the decisions `keys` of `namespace`, the live ones the caller may know of
    (`link_targets.readable`): at most `cap` listed, and their count. A document is its
    namespace's under any read scope, as `knowledge.*` reads it."""
    pages = await document_links.resting_pages(org, namespace, keys, limit=RESTING_COUNTED)
    if not pages:
        return NONE_RESTING
    known = await link_targets.readable(org, pages)
    # Liveness and the count from the heads, which follow the Postgres document authority
    # and read no title or text; titles only for the documents listed.
    heads = await link_targets.document_heads(org, [p for p in pages if p in known])
    live = [p for p in pages if p in heads]
    titles = await links_read.titles(org, live[:cap])
    listed = [
        # One the titles read misses (deleted since, or a commit ClickHouse lacks yet) is
        # named by its source_uri, so the list and the count agree.
        RestingDocumentOut(namespace=ns, source_uri=uri, title=titles.get((ns, uri)) or uri)
        for ns, uri in live[:cap]
    ]
    return RestingDocuments(listed, len(live))
