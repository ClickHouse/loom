"""The checks that confirm a dependency outage before a background pass holds on it
(`dependency_holds`).

A failure that names a dependency holds the pass only once the dependency is confirmed
down (`down`): one item that draws a 5xx every time must not hold every pass for good.
Each check asks the dependency once, and one that answers ends its hold.
"""

from __future__ import annotations

import asyncio
from collections.abc import Collection

import httpx

from server import embedding
from server.clients._http_errors import CredentialsRefused
from server.core import object_store, pg
from server.core.ch_errors import clickhouse_answers
from server.embedding.outage import Outage
from server.knowledge.app import dependency_holds, extractors, source_probes
from server.knowledge.app import sources as source_ops
from server.knowledge.domain import failures
from server.knowledge.domain.failures import Dependency
from server.knowledge.domain.sources import KnowledgeSource
from server.llm import customer

# How long the stores have to answer the check that confirms their outage.
_STORE_CHECK_S = 5.0  # not a setting: a trivial request; past this the store is not serving
# An embedder probe refused for one org (its model calls switched off or held, its identity
# unread, its key refused): the org's state, not an outage.
_ORG_REFUSED: tuple[type[Exception], ...] = (*customer.HOLDS, CredentialsRefused)


async def down(
    dep: Dependency, *, src: KnowledgeSource | None = None, services: Collection[str] = ()
) -> bool:
    """Whether `dep` does not answer now. The embedder: a probe of the deployment's
    embedder goes unanswered (`Outage.probe`). An extractor: one of `services`, the
    extractor services the failures came from (`ExtractorUnavailable.url`; every configured
    one when none is named), does not answer its capabilities, read past their cache. A
    store: ClickHouse, Postgres when it is the authority, or the document bucket when one
    is configured does not answer a trivial request within `_STORE_CHECK_S`, so a statement
    that fails on its own input (a write past its deadline) is the item's. The upstream:
    the kind's probe of `src` with its stored credential gets no answer (`_unanswered`); a
    source with no stored credential or no probe of its kind is not confirmed down.

    A check of the embedder, an extractor or a store that raises counts as down, except
    an embedder probe refused for one org (`_ORG_REFUSED`): that is the org's state, not
    an outage, so its item is charged as before and no other org's work is held. An
    upstream probe that raises does not count as down, so a probe that cannot run never
    keeps a source's failures from being charged. A dependency that answers ends its hold
    (`dependency_holds.answered`); the extractors' ends once no service it waits on is
    left (`dependency_holds.extractors_asked`)."""
    if dep == "upstream":
        return src is not None and await _upstream_down(src)
    try:
        if dep == "store":
            async with asyncio.timeout(_STORE_CHECK_S):
                is_down = not await _stores_answer()
        elif dep == "embedder":
            is_down = not await Outage().probe(embedding.get_embedder())
        else:
            asked = await extractors.answers(services)
            dependency_holds.extractors_asked(asked)
            return not all(asked.values())
    except _ORG_REFUSED:
        return False
    except Exception:  # noqa: BLE001 — a check that cannot answer holds; it never charges an item
        return True
    if not is_down:
        dependency_holds.answered(dep)
    return is_down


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
        return _unanswered(e)
    except Exception:  # noqa: BLE001 — the probe answered or could not run: the items carry their failures
        return False
    return False


def _unanswered(refusal: source_probes.SourceUnreachable) -> bool:
    """Whether a probe's refusal came from an upstream that did not answer: the failure it
    was raised from or while handling (the first of a group of checks run together) is a
    timeout, a connection that failed, or a 5xx or no answer (`failures.dependency_of`).
    A refusal that names an item (not found, not shared), or an answer the probe could not
    use, is the source's own and holds nothing."""
    cause = refusal.__cause__ or refusal.__context__
    while isinstance(cause, BaseExceptionGroup):
        cause = cause.exceptions[0]
    if cause is None:
        return False
    if isinstance(cause, TimeoutError | httpx.TransportError):
        return True
    return failures.dependency_of(cause) == "upstream"
