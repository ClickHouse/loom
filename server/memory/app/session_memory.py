"""What a coding session was served of memory, for the reads of one session and of the list
of them. Nothing here checks a role. The reads of one session take the namespaces the caller
checked and keep to its own receipts outside those it administers; `served_namespaces` and
`served_counts` find namespaces, which the caller checks before it answers with them.

A receipt names a memory key, not a row the caller can be shown to read, so where the
caller's label scope may hide a row of a namespace (`judged_in`), a receipt there is served,
counted and listed only where the caller is served every row of its key, under the
namespace's own name and its derived shadow (`receipt_reads._EVERY_ROW_SERVED`). A caller
whose scope hides no row of a namespace is served its receipts as they are. A scope that
cannot be loaded raises, and nothing is served."""

from __future__ import annotations

from collections.abc import Collection, Iterable, Sequence
from datetime import datetime

from server.core import label_scope, request_work
from server.core.ch import op_named
from server.core.diagnostics import private_work
from server.core.label_scope import LabelScope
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


def judged_in(scope: LabelScope, namespaces: Iterable[str]) -> list[str]:
    """Of `namespaces`, those where `scope`, the caller's label scope over them, may hide a
    row of the namespace or of its derived shadow (`label_scope.keeps_every_row`), sorted:
    there a receipt is judged by the rows of its key. Decided by the label state, never by
    a row."""
    return sorted(ns for ns in set(namespaces) if not label_scope.keeps_every_row(scope, ns))


async def servings(rows: SessionRows) -> tuple[list[Serving], bool]:
    """The memories the session was served that the caller is served now, in time order,
    and whether there are more than the 5,000 answered: in a namespace where its label
    scope may hide a row, a memory whose key holds a row hidden from it, or no row, is left
    out before the cut. The scope is the one the request's receipt is cached under. Where
    it may hide a row, or the org may hold one, the request's store figures are held back
    (`request_work.withhold_store_parts_under`): the statement reads the receipts of
    memories hidden from the caller and tests the rows of their keys."""
    scope = label_scope.without_requested(await label_scope.scope(rows.org, rows.namespaces))
    await request_work.withhold_store_parts_under(rows.org, scope)
    return await receipt_reads.session_servings(rows, scope, judged_in(scope, rows.namespaces))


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
    org, unchecked and unjudged: the caller answers with the first count only where it is an
    administrator, with neither where it does not read, and with those `judged_counts`
    gives. The statement reads the receipts of memories a caller may not be served, so where
    the org may hold such a row the request's store figures are held back first
    (`request_work.withhold_store_parts_in`)."""
    await request_work.withhold_store_parts_in(org)
    return await receipt_reads.served_counts(
        org, session_ids, own_subjects=own_subjects, since=since
    )


async def judged_counts(
    org: str,
    session_ids: Sequence[str],
    counted: Sequence[tuple[str, str, int, int]],
    readable: Collection[str],
    *,
    own_subjects: Sequence[str],
    since: datetime,
) -> list[tuple[str, str, int, int]]:
    """The rows of `counted` (`served_counts`) of the namespaces in `readable`, those the
    caller reads, with each namespace where its label scope may hide a row (`judged_in`)
    counted again, a receipt there only where the caller is served every row of its key
    (`receipt_reads.judged_served_counts`). The scope is taken on the request, over
    `readable`. The second count runs as private work, so it counts in neither the
    request's statements nor its `Server-Timing`: whether it runs follows the receipts of
    the page, those of memories hidden from the caller too. A scope that cannot be loaded
    raises."""
    names = sorted({ns for _, ns, _, _ in counted if ns in readable})
    if not names:
        return []
    scope = label_scope.without_requested(await label_scope.scope(org, sorted(readable)))
    judged = judged_in(scope, names)
    kept = [row for row in counted if row[1] in names and row[1] not in judged]
    if not judged:
        return kept
    with private_work(logs_after=True), op_named():
        again = await receipt_reads.judged_served_counts(
            org, session_ids, judged, scope=scope, own_subjects=own_subjects, since=since
        )
    return kept + again
