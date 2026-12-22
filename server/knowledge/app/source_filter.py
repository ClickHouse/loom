"""A search's source filter: the registered sources `sources` and `kinds` name, resolved
under the caller's reach to where their documents live and the tags that mark them.

A source name is looked up among the active sources of the namespaces the search reads,
and nowhere else, so a name that does not exist and one in a namespace the caller cannot
read get the same refusal (`errors.unknown_source`), whose suggestions are ranked over
the readable names alone; an inactive source is refused as a missing one. A kind that no
readable source has selects nothing and is not refused. A source's documents carry
`source:<name>` in its own namespace and `source-id:<id>` in its namespace's live mirror
(`sources.home`). A registry row names no mirror, so the live mirrors of the selected
mirrored sources' namespaces are read once, as the sync reads them
(`mirrors.homed_all`). The filter keeps a row whose namespace and one of whose tags
make such a pair: a name is unique only in its namespace, so a tag alone would keep
another namespace's source of that name. No source name reaches a statement. A source a
worker paused is still selected: pausing stops its syncs, not its documents.
"""

from __future__ import annotations

import difflib
from collections.abc import Iterable, Sequence
from dataclasses import dataclass

from server.core.errors import NEAREST_SOURCES_MAX, unknown_source
from server.knowledge.app import mirrors
from server.knowledge.domain.sources import KnowledgeSource, has_home, home
from server.knowledge.store import sources as store


@dataclass(frozen=True)
class SourceSelection:
    """The sources a search keeps documents of: active, in namespaces the caller reads."""

    sources: tuple[KnowledgeSource, ...]
    # Where their documents live and the tag that marks them there, one (namespace, tag)
    # per source, sorted (`sources.home`); empty selects no document.
    homes: tuple[tuple[str, str], ...]
    # The namespaces they are registered on.
    namespaces: frozenset[str]

    @classmethod
    def of(cls, sources: Iterable[KnowledgeSource]) -> SourceSelection:
        """The selection of `sources`, with where each one's documents live."""
        chosen = tuple(sources)
        homes = sorted({home(s) for s in chosen if has_home(s)})
        return cls(chosen, tuple(homes), frozenset(s.namespace for s in chosen))

    def within(self, namespaces: Iterable[str]) -> SourceSelection:
        """The selection less its sources registered outside `namespaces`, the ones a
        search reads: a source past its namespace limit binds no home and is not judged
        in its coverage."""
        searched = set(namespaces)
        if self.namespaces <= searched:
            return self
        return SourceSelection.of(s for s in self.sources if s.namespace in searched)


async def resolve(
    org: str,
    readable: Sequence[str],
    *,
    sources: Sequence[str],
    kinds: Sequence[str],
    refuse: bool = True,
) -> SourceSelection | None:
    """The active sources of `readable` that `sources` and `kinds` name, both holding;
    None when neither is sent. Only the named sources are read, or with no name those of
    the kinds sent. The first name of `sources` that no readable active source has is
    refused, before any other read; with `refuse` off it selects nothing, as on a later
    page of a listing, which serves what is left and says the listing changed. A mirrored
    source keeps the copies in its namespace's live mirror; in a namespace with none it
    holds no copy to keep."""
    if not sources and not kinds:
        return None
    if not sources:
        found = await store.selectable_sources_in(org, readable, kinds=kinds)
        return SourceSelection.of(await mirrors.homed_all(org, found))
    # A name is judged whatever its kind, so the kinds narrow the named sources after.
    named = await store.selectable_sources_in(org, readable, names=sources)
    if refuse:
        await _refuse_unknown(org, readable, sources, {s.name for s in named})
    of_kind = set(kinds)
    kept = [s for s in named if not of_kind or s.kind in of_kind]
    return SourceSelection.of(await mirrors.homed_all(org, kept))


async def _refuse_unknown(
    org: str, readable: Sequence[str], sources: Sequence[str], known: set[str]
) -> None:
    """Refuse the first name of `sources` not in `known`, with the readable names close
    to it, which only a refusal reads."""
    for index, name in enumerate(sources):
        if name not in known:
            names = await store.active_names_in(org, readable)
            nearest = difflib.get_close_matches(name, names, n=NEAREST_SOURCES_MAX)
            raise unknown_source("sources", index, nearest)


async def selectable(org: str, readable: Sequence[str]) -> tuple[KnowledgeSource, ...]:
    """Every active source of `readable`, each mirrored one homed in its namespace's live
    mirror (`mirrors.homed_all`), for a caller that selects from them for several filters
    (`select`) and reads them once."""
    return await mirrors.homed_all(org, await store.selectable_sources_in(org, readable))


def select(
    found: Sequence[KnowledgeSource], *, sources: Sequence[str], kinds: Sequence[str]
) -> SourceSelection:
    """The sources of `found` (`selectable`) that `sources` and `kinds` name, as `resolve`
    selects them. The first name of `sources` that none of `found` has is refused, with
    the names close to it."""
    known = {s.name for s in found}
    for index, name in enumerate(sources):
        if name not in known:
            nearest = difflib.get_close_matches(name, sorted(known), n=NEAREST_SOURCES_MAX)
            raise unknown_source("sources", index, nearest)
    named, of_kind = set(sources), set(kinds)
    return SourceSelection.of(
        s for s in found if (not named or s.name in named) and (not of_kind or s.kind in of_kind)
    )


__all__ = ["SourceSelection", "resolve", "select", "selectable"]
