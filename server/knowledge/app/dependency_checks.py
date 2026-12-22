"""The checks that confirm a dependency outage before a background pass holds on it
(`dependency_holds`).

A failure that names a dependency holds the pass only once the dependency is confirmed
down (`down`): one item that draws a 5xx every time must not hold every pass for good.
Each check asks the dependency once, and one that answers ends its hold.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Collection

from server import embedding
from server.clients._http_errors import CredentialsRefused
from server.core import object_store, pg
from server.core.ch_errors import clickhouse_answers
from server.embedding.outage import Outage
from server.knowledge.app import dependency_holds, extractors, source_probes
from server.knowledge.app import sources as source_ops
from server.knowledge.domain.failures import Dependency
from server.knowledge.domain.sources import KnowledgeSource
from server.llm import customer

log = logging.getLogger(__name__)

# How long the stores have to answer the check that confirms their outage.
_STORE_CHECK_S = 5.0  # not a setting: a trivial request; past this the store is not serving
# How long an extractor service has to answer its capabilities in that check, as a store
# has: not the extraction timeout, which bounds a whole document's call.
_SERVICE_CHECK_S = 5.0  # not a setting: a short GET; past this the service is not serving
# An embedder probe refused for one org (its model calls switched off or held, its identity
# unread, its key refused): the org's state, not an outage.
_ORG_REFUSED: tuple[type[Exception], ...] = (*customer.HOLDS, CredentialsRefused)


async def down(dep: Dependency, *, src: KnowledgeSource | None = None) -> bool:
    """Whether `dep`, the embedder, the stores or the upstream, does not answer now (an
    extractor service is asked by its URL: `services_down`; `extractor` here raises
    ValueError). The embedder: a probe of the deployment's embedder goes unanswered
    (`Outage.probe`). A store: ClickHouse, Postgres when it is the authority, or the
    document bucket when one is configured does not answer a trivial request within
    `_STORE_CHECK_S`, so a statement that fails on its own input (a write past its
    deadline) is the item's. The upstream: the kind's probe of `src` with its stored
    credential gets no answer (`SourceUnreachable.unanswered`); a source with no stored
    credential or no probe of its kind is not confirmed down.

    A check of the embedder or a store that raises counts as down, its type logged,
    except an embedder probe refused for one org (`_ORG_REFUSED`): that is the org's
    state, not an outage, so its item is charged as before and no other org's work is
    held. An upstream probe that raises does not count as down, so a probe that cannot
    run never keeps a source's failures from being charged. A dependency that answers
    ends its hold (`dependency_holds.answered`)."""
    if dep == "upstream":
        return src is not None and await _upstream_down(src)
    if dep not in ("store", "embedder"):  # outside the try: a wrong call must not read as down
        raise ValueError(f"no check of {dep!r} here: an extractor is asked by its URL")
    try:
        if dep == "store":
            async with asyncio.timeout(_STORE_CHECK_S):
                is_down = not await _stores_answer()
        elif dep == "embedder":
            is_down = not await Outage().probe(embedding.get_embedder())
    except _ORG_REFUSED:
        return False
    except Exception as e:  # noqa: BLE001 — a check that cannot answer holds; it never charges an item
        log.warning("knowledge passes: the %s check raised %s; counted down", dep, type(e).__name__)
        return True
    if not is_down:
        dependency_holds.answered(dep)
    return is_down


async def services_down(urls: Collection[str]) -> frozenset[str]:
    """The extractor services among `urls`, the ones failures came from
    (`ExtractorUnavailable.url`), that do not answer their capabilities within
    `_SERVICE_CHECK_S` now, each read past their cache (`extractors.answers`), so one route
    down never makes another's failures an outage; nothing is asked for '' or when none is
    named. One that answers ends its hold (`dependency_holds.service_answered`). A check
    that raises counts every service named as down, its type logged."""
    named = {u for u in urls if u}
    if not named:
        return frozenset()
    try:
        asked = await extractors.answers(named, timeout_s=_SERVICE_CHECK_S)
    except Exception as e:  # noqa: BLE001 — a check that cannot answer holds; it never charges an item
        log.warning(
            "knowledge passes: the extractor check raised %s; counted down", type(e).__name__
        )
        return frozenset(named)
    for url, answered in asked.items():
        if answered:
            dependency_holds.service_answered(url)
    return frozenset(u for u, answered in asked.items() if not answered)


async def _stores_answer() -> bool:
    """Whether every store a knowledge write reaches answers: ClickHouse, Postgres when it
    is the authority, and the document bucket when one is configured."""
    return (
        await clickhouse_answers()
        and (not pg.enabled() or await pg.answers())
        and await object_store.answers()
    )


async def _upstream_down(src: KnowledgeSource) -> bool:
    try:
        credential = source_ops.credential_of(src, warn=False)
        if not credential or src.kind not in source_probes.PROBES:
            return False  # nothing to probe with: the failure is the item's to carry
        await source_probes.probe(
            src.kind,
            await source_ops.probe_config(src),
            credential,
            items=source_probes.sample(src.items, src.kind),
        )
    except source_probes.SourceUnreachable as e:
        return e.unanswered
    except Exception:  # noqa: BLE001 — the probe answered or could not run: the items carry their failures
        return False
    return False
