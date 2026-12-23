"""The sources whose `reads_as` mapping names a bot's identity labels, as the bots listing
shows them: each by namespace and name, never the principals it maps, and only in the
namespaces and collections the reader's org-wide view reaches. A dry run of a mapping, a
source's or a bot's labels', adds each principal with how many of the source's copies hold
a list naming it, or why it admits none."""

from __future__ import annotations

from collections.abc import Awaitable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final

from server.auth.reader_identity import PersonCheck, check_persons
from server.core.background import bounded_gather
from server.core.ch import set_query_tag
from server.core.diagnostics import private_work
from server.knowledge.api.models_sources import ReadsAsRefusal, ReadsAsTarget
from server.knowledge.domain.sources import MappedSource, mapped_groups, mapped_users, user_of
from server.knowledge.store import source_access as access_store
from server.knowledge.store import sources as sources_store

# not a setting: bounds one org's mapping read, for the bots listing and a bot's dry run,
# and so the sources that dry run counts
READS_AS_SOURCES_MAX: Final = 1000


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
    rows, complete = await _mapping_rows(
        org,
        labels,
        hidden=hidden,
        scope=scope,
        scope_params=scope_params,
        with_principals=False,
    )
    wanted = set(labels)
    by_label: dict[str, list[tuple[str, str]]] = {}
    for row in rows:
        for label in wanted.intersection(row.labels):
            by_label.setdefault(label, []).append((row.namespace, row.name))
    return MappedSources(
        {label: tuple(found) for label, found in by_label.items()}, complete=complete
    )


async def _mapping_rows(
    org: str,
    labels: Sequence[str],
    *,
    hidden: Sequence[str],
    scope: str,
    scope_params: dict[str, Any],
    with_principals: bool,
) -> tuple[list[MappedSource], bool]:
    """The org's active sources mapping any of `labels` within the reader's view, at most
    READS_AS_SOURCES_MAX, each with its id and labels, and `with_principals` its mapping
    (`sources_store.reads_as_rows`), in one statement; and whether the read held them
    all."""
    set_query_tag("knowledge.source.reads_as")
    rows = await sources_store.reads_as_rows(
        org,
        labels,
        hidden=hidden,
        scope=scope,
        scope_params=scope_params,
        limit=READS_AS_SOURCES_MAX + 1,
        with_principals=with_principals,
    )
    return rows[:READS_AS_SOURCES_MAX], len(rows) <= READS_AS_SOURCES_MAX


# Why a stored user target admits nothing, so a dry run counts no copy for it: Loom knows
# it as a person, or could not look it up.
READS_AS_PERSON: Final = "reads_as_person"
READS_AS_UNCHECKED: Final = "unchecked"


def refusal(target: str, checked: PersonCheck) -> ReadsAsRefusal | None:
    """Why `target` admits nothing by `checked` (`check_persons` of the mapping's users);
    None for a group and a user that admits."""
    user = user_of(target)
    if user in checked.persons:
        return READS_AS_PERSON
    return READS_AS_UNCHECKED if user in checked.unread else None


def target_counts(
    targets: Iterable[str], checked: PersonCheck, counted: Mapping[str, int | None]
) -> list[ReadsAsTarget]:
    """Each of `targets` with the copies `counted` for it, or, for one that admits nothing
    by `checked`, no copy and its `refusal`."""
    return [
        ReadsAsTarget(target=t, items=0, refused=refused)
        if (refused := refusal(t, checked))
        else ReadsAsTarget(target=t, items=counted[t])
        for t in targets
    ]


# Mirrors one dry run counts at once, each in a statement of its own.
# not a setting: one dry run's fan-out; the ClickHouse pool bounds the total
_MIRROR_COUNTS_AT_ONCE: Final = 4
# Mirrors one dry run counts, the first by namespace of those with a target to count: each
# statement reads at most `knowledge_source_reads_as_count_max_rows_to_read` rows, so a run
# reads at most this many times that, however many namespaces map a bot's labels. A mirror
# past them answers None, as one past the row bound does.
# not a setting: it caps how many times one run spends the row bound, which is the setting
_MIRRORS_COUNTED_MAX: Final = 8


async def items_named(
    org: str, targets_of: Mapping[tuple[str, str], Collection[str]]
) -> dict[tuple[str, str], dict[str, int | None]]:
    """For each (namespace, source id) of `targets_of`, each of its targets with how many
    of the source's copies in the namespace's live mirror hold an access list naming it;
    0 where none does, and for every target of a namespace with no mirror, which holds no
    copy. One read of the mirrors, then one statement per mirror over its sources' copies
    (`access_store.count_named`), `_MIRROR_COUNTS_AT_ONCE` at a time, as private work: the
    counts leave it, never a copy or its list. None for each target of a mirror that holds
    more rows than one count reads, so a large mirror leaves the others counted, and of each
    mirror past the first `_MIRRORS_COUNTED_MAX`, which bounds what one run reads. A source
    with no target asks nothing, so its namespace takes none of those places."""
    from server.knowledge.app.mirrors import live_mirrors  # it imports the sources handler

    by_namespace: dict[str, dict[str, Collection[str]]] = {}
    for (ns, sid), targets in targets_of.items():
        if targets:
            by_namespace.setdefault(ns, {})[sid] = targets
    homes = await live_mirrors(org, sorted(by_namespace))
    counting = sorted(ns for ns in by_namespace if ns in homes)[:_MIRRORS_COUNTED_MAX]

    def count_in(ns: str) -> Awaitable[dict[str, dict[str, int]] | None]:
        named = by_namespace[ns]
        return access_store.count_named(
            org, homes[ns], sorted(named), sorted(mapped_users(named)), sorted(mapped_groups(named))
        )

    with private_work():
        found = await bounded_gather(_MIRROR_COUNTS_AT_ONCE, map(count_in, counting))
    counted = dict(zip(counting, found, strict=True))

    def count(ns: str, sid: str, target: str) -> int | None:
        if ns not in homes:
            return 0
        held = counted.get(ns)
        return None if held is None else held.get(sid, {}).get(target, 0)

    return {
        (ns, sid): {t: count(ns, sid, t) for t in targets}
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
    reader's view that maps it, and there each principal it maps to with how many of the
    source's copies hold a list naming it (`items_named`); a user Loom knows as a person, or
    could not look up, is marked with its `refusal` and no copy, since it admits none. The
    sources and their mappings come from the one statement `mapped_sources` reads, with
    whether it held them all."""
    rows, complete = await _mapping_rows(
        org,
        labels,
        hidden=hidden,
        scope=scope,
        scope_params=scope_params,
        with_principals=True,
    )
    targets_of = {
        (r.namespace, r.source_id): {t for label in labels for t in r.reads_as.get(label, ())}
        for r in rows
    }
    checked = await check_persons(org, mapped_users(targets_of))
    counts = await items_named(
        org,
        {key: [t for t in named if not refusal(t, checked)] for key, named in targets_of.items()},
    )

    def targets(row: MappedSource, label: str) -> list[dict[str, Any]]:
        counted = counts[(row.namespace, row.source_id)]
        return [t.model_dump() for t in target_counts(row.reads_as[label], checked, counted)]

    return [
        {
            "label": label,
            "sources": [
                {"namespace": r.namespace, "name": r.name, "targets": targets(r, label)}
                for r in rows
                if label in r.reads_as
            ],
        }
        for label in labels
    ], complete
