"""What a coding session was served of memory, for the reads of one session and of the list
of them. Nothing here checks a role. The reads of one session take the namespaces the caller
checked and keep to its own receipts outside those it administers; `served_namespaces` and
`served_counts` find namespaces, which the caller checks before it answers with them."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime

from server.core.naming import ANONYMOUS_IDS
from server.core.session_sql import SessionRows
from server.memory.app.search import pg_validation
from server.memory.domain.session_memory import ServedNow, Serving, served_now
from server.memory.store import reads, receipt_reads, usage
from server.observability import degradations


async def served_namespaces(
    org: str, session_id: str, runs: Sequence[str], *, since: datetime, until: datetime
) -> tuple[list[str], bool]:
    """The namespaces the session was served memories from, unchecked, and whether there are
    more than the 512 answered."""
    names = await receipt_reads.receipt_namespaces(org, session_id, runs, since=since, until=until)
    most = receipt_reads.NAMESPACES_MAX
    return names[:most], len(names) > most


async def servings(rows: SessionRows) -> tuple[list[Serving], bool]:
    """The memories the session was served, in time order, and whether there are more than
    the 5,000 answered."""
    return await receipt_reads.session_servings(rows)


async def memory_steps(rows: SessionRows, served: Sequence[Serving]) -> list[ServedNow]:
    """Each of `served` with what became of it: whether the memory still reads as it did, and
    what the session's runs reported of it."""
    if not served:
        return []
    namespaces = sorted({s.namespace for s in served})
    scope = await pg_validation.caller_scope(rows.org, namespaces)
    async with pg_validation.published_reads(rows.org, namespaces, skip=_unpublished, scope=scope):
        heads = await reads.heads_at_keys(rows.org, namespaces, [s.memory_key for s in served])
    ids = [head.memory_id for held in heads.values() for head in held]
    runs = {*rows.runs, *(run for s in served for run in s.runs)}.difference(ANONYMOUS_IDS)
    signals = await usage.session_signals(rows.org, namespaces, ids, sorted(runs)) if runs else []
    return served_now(served, heads, signals)


def _unpublished(why: str) -> None:
    degradations.partial("session", "heads_unpublished", why)


async def served_counts(
    org: str,
    session_ids: Sequence[str],
    *,
    own_subjects: Sequence[str],
    since: datetime,
) -> list[tuple[str, str, int, int]]:
    """(session, namespace, memories served to everyone, to `own_subjects`) of each of
    `session_ids`, a memory counted once for each answer it was in. In every namespace of the
    org, unchecked: the caller answers with the first count only where it is an
    administrator, and with neither where it does not read."""
    return await receipt_reads.served_counts(
        org, session_ids, own_subjects=own_subjects, since=since
    )
