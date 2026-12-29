"""The glossary leg of a content search, Postgres mode only
(docs/architecture/content-shards.md#the-glossary-leg): ClickHouse-only and Loom Lite keep
knowledge.search's glossary pass (`glossary_search`), whose decision the leg shares."""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass
from typing import Any

from server.knowledge.api.models_knowledge import GlossaryResult
from server.knowledge.app import glossary_search
from server.knowledge.app.glossary_search import Decision
from server.knowledge.domain import content_glossary
from server.knowledge.domain.content_glossary import Synonyms
from server.memory.app.search.term_leg import NamedDefinitions
from server.settings import settings


@dataclass
class Match:
    """One search's match of its query against the governed definitions of the `compared`
    namespaces, a task for each; its decision once settled, and whether its wait was cut
    (`cut`)."""

    query: str
    compared: list[str]
    tasks: list[asyncio.Task[NamedDefinitions]]
    decision: Decision | None = None
    cut: bool = False

    def result(self) -> GlossaryResult | None:
        """The answer's `glossary` block, None while undecided."""
        if self.decision is None:
            return None
        return GlossaryResult(status=self.decision.status, definitions=self.decision.receipts)

    def withhold(self, reason: BaseException) -> None:
        """Add no name after all, as `reason` kept the names' term statistics from the
        search: past the cut-off (TimeoutError) the block says `timed_out` and the wait was
        cut, otherwise `failed`."""
        glossary_search.withheld(reason)
        late = isinstance(reason, TimeoutError)
        self.cut = self.cut or late
        self.decision = Decision("timed_out" if late else "failed")


@contextlib.asynccontextmanager
async def matching(
    org: str,
    namespaces: Sequence[str],
    query: str,
    *,
    glossary: bool | None,
    glossary_namespaces: Sequence[str],
) -> AsyncIterator[Match | None]:
    """The match of a search of `namespaces` (the addressed one first) for `query`, running
    until the block exits, or None when the leg does not run: `glossary` False, or None
    while `content_search_glossary` is off. Each compared namespace is checked as a read
    first: AuthInsufficientError (403) for the first the caller may not read."""
    on = settings.content_search_glossary if glossary is None else glossary
    if not on or not namespaces:
        yield None
        return
    compared = await glossary_search.compared(org, namespaces[0], list(glossary_namespaces) or None)
    tasks = glossary_search.start_match(org, compared, query)
    try:
        yield Match(query, compared, tasks)
    finally:
        for task in tasks:
            task.cancel()


async def settle(match: Match, embedded: asyncio.Future[Any], until: float) -> Synonyms | None:
    """The leg's names once `match` is done, `memory_term_leg_wait_ms` after the embeds
    (`embedded`) are, or at the monotonic `until`, whichever comes first; a match still
    running then decides `timed_out`. None when the decision adds no name. Decided once: a
    second pass of the search takes the first's decision."""
    if match.decision is None:
        await _wait(match.tasks, embedded, until)
        match.cut = not all(t.done() for t in match.tasks)
        matched = [glossary_search.outcome(t) for t in match.tasks]
        match.decision = glossary_search.decide(match.query, match.compared, matched)
    decision = match.decision
    if decision.status != "expanded":
        return None
    sought = decision.names[: settings.content_glossary_names_max]
    return content_glossary.synonyms(match.query, decision.kept, decision.held, sought)


async def _wait(
    tasks: Sequence[asyncio.Task[NamedDefinitions]], embedded: asyncio.Future[Any], until: float
) -> None:
    """Until every task of `tasks` is done, `memory_term_leg_wait_ms` after `embedded` is,
    or the monotonic `until`, whichever comes first."""

    async def bound() -> None:
        await asyncio.wait([embedded])
        await asyncio.sleep(settings.memory_term_leg_wait_ms / 1000)

    timer = asyncio.ensure_future(bound())
    pending: set[asyncio.Future[Any]] = {t for t in tasks if not t.done()}
    try:
        while pending and not timer.done() and (left := until - time.monotonic()) > 0:
            _, pending = await asyncio.wait(
                {*pending, timer}, timeout=left, return_when=asyncio.FIRST_COMPLETED
            )
            pending.discard(timer)
    finally:
        timer.cancel()


__all__ = ["Match", "matching", "settle"]
