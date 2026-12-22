"""The sources whose `reads_as` mapping names a bot's identity labels, as the bots listing
shows them: each by namespace and name, never the principals it maps, and only in the
namespaces and collections the reader's org-wide view reaches. A dry run of a mapping, a
source's or a bot's labels', adds each principal with how many of the source's copies hold
a list naming it."""

from __future__ import annotations

from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final

from server.auth.reader_identity import persons_among
from server.core.ch import set_query_tag
from server.core.diagnostics import private_work
from server.knowledge.store import source_access as access_store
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


# How a mapping names a user and a group (`sources.parse_reads_as`).
_USER, _GROUP = "user:", "group:"
# The refusal a stored target Loom now knows as a person carries: it admits nothing.
READS_AS_PERSON: Final = "reads_as_person"


def user_of(target: str) -> str:
    """The email a `user:` target names; '' for a group."""
    return target.removeprefix(_USER) if target.startswith(_USER) else ""


async def items_named(
    org: str, targets_of: Mapping[tuple[str, str], Collection[str]]
) -> dict[tuple[str, str], dict[str, int]]:
    """For each (namespace, source id) of `targets_of`, each of its targets with how many
    of the source's copies in the namespace's live mirror hold an access list naming it;
    0 where none does, and for every target of a namespace with no mirror, which holds no
    copy. One read of the mirrors and one statement over their copies, as private work:
    the counts leave it, never a copy or its list."""
    from server.knowledge.app.mirrors import live_mirrors  # it imports the sources handler

    homes = await live_mirrors(org, sorted({ns for ns, _ in targets_of}))
    named = {t for targets in targets_of.values() for t in targets}
    with private_work():
        counted = await access_store.count_named(
            org,
            sorted((homes[ns], sid) for ns, sid in targets_of if ns in homes),
            sorted({e for t in named if (e := user_of(t))}),
            sorted({t.removeprefix(_GROUP) for t in named if t.startswith(_GROUP)}),
        )
    return {
        (ns, sid): {t: counted.get((homes.get(ns, ""), sid), {}).get(t, 0) for t in targets}
        for (ns, sid), targets in targets_of.items()
    }


async def preview(
    org: str,
    labels: Sequence[str],
    *,
    hidden: Sequence[str],
    scope: str,
    scope_params: dict[str, Any],
) -> tuple[list[dict[str, Any]], bool]:
    """The dry run of a bot's `labels`: each, in its order, with each source within the
    view that maps it (`mapped_sources`), and there each principal it maps to with how
    many of the source's copies hold a list naming it (`items_named`); a user Loom knows
    as a person is marked `reads_as_person` with no copy, since it admits none. Whether
    every mapping source was read, as `mapped_sources` tells it."""
    mapped = await mapped_sources(
        org, labels, hidden=hidden, scope=scope, scope_params=scope_params
    )
    wanted = {pair for found in mapped.by_label.values() for pair in found}
    found = {
        (s.namespace, s.name): s
        for s in await sources_store.active_sources_in(org, sorted({ns for ns, _ in wanted}))
        if (s.namespace, s.name) in wanted
    }
    targets_of = {
        (s.namespace, s.source_id): {t for label in labels for t in s.reads_as.get(label, ())}
        for s in found.values()
    }
    persons = await persons_among(
        org, (e for targets in targets_of.values() for t in targets if (e := user_of(t)))
    )
    counts = await items_named(
        org,
        {key: [t for t in named if user_of(t) not in persons] for key, named in targets_of.items()},
    )

    def targets(ns: str, name: str, label: str) -> list[dict[str, Any]]:
        src = found.get((ns, name))
        if src is None:  # removed since the mapping read
            return []
        counted = counts[(ns, src.source_id)]
        return [
            {"target": t, "items": 0, "refused": READS_AS_PERSON}
            if t not in counted
            else {"target": t, "items": counted[t]}
            for t in src.reads_as.get(label, ())
        ]

    return [
        {
            "label": label,
            "sources": [
                {"namespace": ns, "name": name, "targets": targets(ns, name, label)}
                for ns, name in mapped.by_label.get(label, ())
            ],
        }
        for label in labels
    ], mapped.complete
