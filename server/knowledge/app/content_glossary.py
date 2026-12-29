"""The glossary leg of a content search
(docs/architecture/content-shards.md#the-glossary-leg). Postgres mode only, with the content
search: ClickHouse-only and Loom Lite keep knowledge.search's glossary pass
(`glossary_search`).

A content search runs the leg when its request sends `glossary: true`, or sends none while
`content_search_glossary` is on. It compares the governed definitions of
`glossary_namespaces`, or of the addressed namespace, each checked as a read before anything
is read, and matches the query against them (`named_definitions`) from the search's start,
beside scope resolution and the query's embeds. The candidate statements wait for the match
at most `memory_term_leg_wait_ms` after the embeds are done: past that they go without the
names, the `glossary` block says `timed_out` and the coverage says the deadline cut it.
knowledge.search's own rules decide what the match adds (`glossary_search.decide`), so the
two searches cannot drift apart; the leg looks for at most `content_glossary_names_max` of
the other names, the first in the definition's order, in each shard's one candidate
statement (`content_glossary.synonyms`)."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Sequence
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
    """One search's match of its query against the compared namespaces' definitions, a task
    a namespace, and, once the candidate statements stop waiting for it, its decision and
    whether that wait cut it (`cut`)."""

    query: str
    compared: list[str]
    tasks: list[asyncio.Task[NamedDefinitions]]
    decision: Decision | None = None
    cut: bool = False

    def cancel(self) -> None:
        for task in self.tasks:
            task.cancel()

    def result(self) -> GlossaryResult | None:
        """The answer's `glossary` block, None while undecided."""
        if self.decision is None:
            return None
        return GlossaryResult(status=self.decision.status, definitions=self.decision.receipts)


async def begin(
    org: str,
    namespaces: Sequence[str],
    query: str,
    *,
    glossary: bool | None,
    glossary_namespaces: Sequence[str],
) -> Match | None:
    """The match of a search of `namespaces` (the first the addressed one) for `query`,
    started now, or None when the leg does not run: `glossary` False, or None while
    `content_search_glossary` is off. Each compared namespace is checked as a read first:
    AuthInsufficientError (403) for the first the caller may not read."""
    on = settings.content_search_glossary if glossary is None else glossary
    if not on or not namespaces:
        return None
    compared = await glossary_search.compared(org, namespaces[0], list(glossary_namespaces) or None)
    return Match(query, compared, glossary_search.start_match(org, compared, query))


async def settle(match: Match, embedded: asyncio.Future[Any], until: float) -> Synonyms | None:
    """The leg's names, once `match` is done, or `memory_term_leg_wait_ms` after the embeds
    (`embedded`) are done, or the monotonic `until`, whichever comes first; a match still
    running then is cancelled and decides `timed_out`. None when the decision adds no name.
    Decided once: a second pass of the search takes the first's decision."""
    if match.decision is None:
        await _wait(match.tasks, embedded, until)
        match.cut = not all(t.done() for t in match.tasks)
        matched = [glossary_search.outcome(t) for t in match.tasks]
        match.decision = glossary_search.decide(match.query, match.compared, matched)
    decision = match.decision
    if decision.status != "expanded":
        return None
    held = glossary_search.held_names(match.query, decision.kept)
    found = decision.names[: settings.content_glossary_names_max]
    return content_glossary.synonyms(match.query, decision.kept, held, found)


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


__all__ = ["Match", "begin", "settle"]
