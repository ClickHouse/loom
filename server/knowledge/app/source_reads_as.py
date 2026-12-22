"""The sources whose `reads_as` mapping names a bot's identity labels, as the bots listing
shows them: each by namespace and name, never the principals it maps, and only in the
namespaces and collections the reader's org-wide view reaches."""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final

from server.core.ch import set_query_tag
from server.knowledge.store import sources as sources_store

READS_AS_SOURCES_MAX: Final = 1000  # not a setting: bounds one org's mapping read for a listing


@dataclass(frozen=True, slots=True)
class MappedSources:
    """The mapped sources of one org by label, and whether the read held them all."""

    by_label: Mapping[str, tuple[tuple[str, str], ...]]  # label -> ((namespace, name), ...)
    complete: bool

    def for_labels(self, labels: Iterable[str]) -> list[dict[str, Any]]:
        """Each of `labels`, in its order, with the sources mapping it."""
        return [
            {
                "label": label,
                "sources": [{"namespace": ns, "name": n} for ns, n in self.by_label.get(label, ())],
            }
            for label in labels
        ]


NO_MAPPINGS: Final = MappedSources({}, complete=True)


async def mapped_sources(
    org: str,
    labels: Sequence[str],
    *,
    hidden: Sequence[str],
    scope: str,
    scope_params: dict[str, Any],
) -> MappedSources:
    """The org's active sources mapping any of `labels`, at most READS_AS_SOURCES_MAX,
    each under the labels it maps. The reader's view cuts the read itself: the namespaces
    it hides (`hidden`) and the collections `scope` leaves out (`collection_clause`'s
    fragment and its `scope_params`), so a source the reader cannot see is never named and
    never decides `complete`. No label reads nothing."""
    if not labels:
        return NO_MAPPINGS
    set_query_tag("knowledge.source.reads_as")
    rows = await sources_store.reads_as_rows(
        org,
        labels,
        hidden=hidden,
        scope=scope,
        scope_params=scope_params,
        limit=READS_AS_SOURCES_MAX + 1,
    )
    wanted = set(labels)
    by_label: dict[str, list[tuple[str, str]]] = {}
    for ns, name, mapped in rows[:READS_AS_SOURCES_MAX]:
        for label in wanted.intersection(mapped):
            by_label.setdefault(label, []).append((ns, name))
    return MappedSources(
        {label: tuple(found) for label, found in by_label.items()},
        complete=len(rows) <= READS_AS_SOURCES_MAX,
    )
